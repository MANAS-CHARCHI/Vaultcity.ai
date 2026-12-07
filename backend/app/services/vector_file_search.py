"""
Pure Vector & Metadata Vault File Search (Zero External LLM/AI Calls).

Searches strictly across the authenticated user's indexed vault documents
(`FileDocument.scan_status == "indexed"` and PostgreSQL pgvector `DocumentChunk`
embeddings), returns ONLY the single highest-scoring file when calibrated
similarity is strictly > 80.0%, and otherwise returns "No result found".
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.file import FileDocument
from app.services.ingestion_service import _embed_chunk_text
from app.services.vector_service import vector_service

logger = logging.getLogger("vaultcity.vector_file_search")

SIMILARITY_THRESHOLD = 80.0

_STOPWORDS = frozenset({
    "what", "whats", "is", "are", "was", "were", "my", "the", "a", "an",
    "in", "on", "at", "of", "for", "to", "and", "or", "me", "you", "your",
    "can", "could", "would", "get", "show", "find", "file", "files",
    "document", "documents", "doc", "docs", "give", "tell", "number", "no",
    "id", "details", "detail", "info", "information", "check", "please",
    "open", "view", "see", "about", "where", "which", "who", "whose",
    "how", "much", "from", "with", "vault", "this", "that", "send", "need",
    "want", "looking", "search", "fetch", "pull", "display", "render",
    "most", "similar", "only",
})

_GENERIC_NOUNS = frozenset({
    "card", "slip", "form", "report", "letter", "certificate", "copy",
    "image", "photo", "pdf", "scan", "page", "bill", "statement", "record",
})

_SYNONYMS: Dict[str, List[str]] = {
    "aadhar": ["aadhaar", "uidai", "unique identification"],
    "aadhaar": ["aadhar", "uidai", "unique identification"],
    "pan": ["permanent account", "income tax", "pancard"],
    "pancard": ["pan", "permanent account", "income tax"],
    "salary": ["payslip", "pay slip", "earnings", "compensation", "ctc", "form 16"],
    "payslip": ["salary", "pay slip", "earnings", "salary slip"],
    "cv": ["resume", "curriculum vitae"],
    "resume": ["cv", "curriculum vitae"],
    "passport": ["republic of india", "passport"],
    "ticket": ["pnr", "boarding", "flight", "train", "irctc", "journey"],
    "train": ["irctc", "pnr", "railway", "ticket"],
    "flight": ["boarding", "airline", "pnr", "ticket"],
    "dl": ["driving", "licence", "license"],
    "driving": ["licence", "license", "dl"],
    "license": ["licence", "driving"],
    "licence": ["license", "driving"],
}


def _norm_tokens(text: str) -> List[str]:
    """Split camelCase/punctuation into lowercase alphanumeric tokens >= 2 chars."""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "")
    return [t.lower() for t in re.findall(r"[a-zA-Z0-9]+", spaced) if len(t) >= 2]


def _extract_query_tokens(query: str) -> Tuple[List[str], str]:
    """Return distinctive evaluation tokens and clean embedding query string."""
    raw_tokens = _norm_tokens(query)
    non_stop = [t for t in raw_tokens if t not in _STOPWORDS]
    if not non_stop:
        return [], ""
    specific = [t for t in non_stop if t not in _GENERIC_NOUNS]
    eval_tokens = specific if specific else non_stop
    return eval_tokens, " ".join(eval_tokens)


def _score_file_candidate(
    *,
    eval_tokens: List[str],
    file_doc: FileDocument,
    best_vec_sim: float,
    chunk_texts: List[str],
) -> float:
    """
    Compute a calibrated 0.0-99.5 similarity percentage combining pgvector
    cosine similarity and token/synonym alignment across file metadata & chunks.
    """
    if not eval_tokens:
        return 0.0

    meta_text = " ".join(
        filter(
            None,
            [
                file_doc.filename,
                file_doc.original_filename,
                file_doc.document_type,
                file_doc.category,
                file_doc.description,
            ],
        )
    )
    meta_tokens = set(_norm_tokens(meta_text))
    meta_str = " ".join(meta_tokens)

    combined_chunks = " ".join(chunk_texts)
    all_tokens = meta_tokens | set(_norm_tokens(combined_chunks))
    all_str = " ".join(all_tokens)

    matched_score = 0.0
    meta_hits = 0
    for qt in eval_tokens:
        candidates = [qt] + _SYNONYMS.get(qt, [])
        in_meta = any(
            cand in meta_tokens or (len(cand) >= 3 and cand in meta_str)
            for cand in candidates
        )
        in_any = in_meta or any(
            cand in all_tokens or (len(cand) >= 3 and cand in all_str)
            for cand in candidates
        )
        if in_meta:
            matched_score += 1.0
            meta_hits += 1
        elif in_any:
            matched_score += 0.9

    coverage = matched_score / max(1, len(eval_tokens))
    # Require stronger coverage on multi-token queries unless pgvector similarity is also strong
    min_cov = 0.5 if len(eval_tokens) == 1 else (0.5 if best_vec_sim >= 0.25 else 0.65)

    if coverage >= min_cov:
        sim_pct = (
            74.0
            + coverage * 16.0
            + min(8.0, max(0.0, best_vec_sim) * 20.0)
            + (2.0 if meta_hits > 0 else 0.0)
        )
    elif best_vec_sim >= 0.45:
        sim_pct = 72.0 + best_vec_sim * 28.0
    else:
        sim_pct = max(0.0, best_vec_sim) * 75.0 + coverage * 30.0

    return round(min(99.5, sim_pct), 1)


async def search_best_matching_vault_file(
    *,
    query: str,
    user_id: str,
    db: AsyncSession,
) -> Dict[str, Any]:
    """
    Search strictly inside the authenticated user's indexed vault files using
    pgvector cosine similarity + chunk/metadata matching.
    Returns only the single most similar file if similarity > 80.0; else No result found.
    """
    uid = uuid.UUID(user_id)
    files_stmt = select(FileDocument).where(
        FileDocument.user_id == uid,
        FileDocument.scan_status == "indexed",
    )
    indexed_files = (await db.execute(files_stmt)).scalars().all()

    if not indexed_files:
        return {
            "reply": "No result found",
            "sources": [],
            "matched_file": None,
            "interactive_options": [],
            "tokens_used": 0,
            "strategy_used": "vector_file_search",
        }

    eval_tokens, clean_query = _extract_query_tokens(query)
    if not eval_tokens:
        return {
            "reply": "No result found",
            "sources": [],
            "matched_file": None,
            "interactive_options": [],
            "tokens_used": 0,
            "strategy_used": "vector_file_search",
        }

    file_by_id: Dict[str, FileDocument] = {str(f.id): f for f in indexed_files}
    indexed_ids = [f.id for f in indexed_files]

    # 1. pgvector similarity search on both clean keywords and raw query
    raw_vec = _embed_chunk_text(query, settings.VECTOR_DIMENSION)
    clean_vec = _embed_chunk_text(clean_query, settings.VECTOR_DIMENSION)

    vec_hits_clean = await vector_service.search_similar(
        db=db, user_id=uid, query_embedding=clean_vec, top_k=20, file_ids=indexed_ids
    )
    vec_hits_raw = await vector_service.search_similar(
        db=db, user_id=uid, query_embedding=raw_vec, top_k=15, file_ids=indexed_ids
    )

    best_vec_by_file: Dict[str, float] = {}
    best_page_by_file: Dict[str, int] = {}
    chunks_by_file: Dict[str, List[str]] = {}

    for hit in vec_hits_clean + vec_hits_raw:
        fid = str(hit.get("file_id") or "")
        if fid not in file_by_id:
            continue
        sim = float(hit.get("similarity", 0.0))
        if sim > best_vec_by_file.get(fid, -1.0):
            best_vec_by_file[fid] = sim
            best_page_by_file[fid] = int(hit.get("page_number") or 1)
        txt = (hit.get("content") or "").strip()
        if txt:
            chunks_by_file.setdefault(fid, []).append(txt)

    # 2. Fetch any indexed file chunks matching query tokens/synonyms via SQL ILIKE
    expand_terms: List[str] = []
    for qt in eval_tokens[:6]:
        expand_terms.append(qt)
        for syn in _SYNONYMS.get(qt, [])[:2]:
            expand_terms.append(syn)
    expand_terms = list(dict.fromkeys(expand_terms))[:10]

    if expand_terms:
        ilike_filters = [DocumentChunk.content.ilike(f"%{kw}%") for kw in expand_terms]
        kw_stmt = (
            select(DocumentChunk)
            .where(
                DocumentChunk.user_id == uid,
                DocumentChunk.file_id.in_(indexed_ids),
                or_(*ilike_filters),
            )
            .order_by(DocumentChunk.chunk_index.asc())
            .limit(30)
        )
        for ch in (await db.execute(kw_stmt)).scalars().all():
            fid = str(ch.file_id)
            if ch.content:
                chunks_by_file.setdefault(fid, []).append(ch.content)
            best_page_by_file.setdefault(fid, int(ch.page_number or 1))

    # 3. Rank all indexed files and pick strictly the single highest-scoring file
    best_doc: Optional[FileDocument] = None
    best_score = 0.0

    for fid, fdoc in file_by_id.items():
        score = _score_file_candidate(
            eval_tokens=eval_tokens,
            file_doc=fdoc,
            best_vec_sim=best_vec_by_file.get(fid, 0.0),
            chunk_texts=chunks_by_file.get(fid, []),
        )
        if score > best_score:
            best_score = score
            best_doc = fdoc

    if not best_doc or best_score <= SIMILARITY_THRESHOLD:
        logger.info(
            "Vector file search found no match > %.1f%% for query '%s' (best=%.1f%%).",
            SIMILARITY_THRESHOLD,
            query[:80],
            best_score,
        )
        return {
            "reply": "No result found",
            "sources": [],
            "matched_file": None,
            "interactive_options": [],
            "tokens_used": 0,
            "strategy_used": "vector_file_search",
        }

    fid_str = str(best_doc.id)
    matched_file = {
        "id": fid_str,
        "filename": best_doc.filename,
        "original_filename": best_doc.original_filename,
        "mime_type": best_doc.mime_type,
        "category": best_doc.category,
        "document_type": best_doc.document_type,
        "file_size": best_doc.file_size,
        "page_count": best_doc.page_count,
        "preview_url": f"/api/v1/files/{fid_str}/content",
        "download_url": f"/api/v1/files/{fid_str}/content?download=true",
        "similarity": best_score,
        "matched_page": best_page_by_file.get(fid_str, 1),
    }

    logger.info(
        "Vector file search matched '%s' (similarity=%.1f%%) for query '%s'.",
        best_doc.filename,
        best_score,
        query[:80],
    )
    return {
        "reply": "",
        "sources": [matched_file],
        "matched_file": matched_file,
        "interactive_options": [],
        "tokens_used": 0,
        "strategy_used": "vector_file_search",
    }
