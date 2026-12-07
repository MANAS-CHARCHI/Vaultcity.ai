"""
Pure Vector & Metadata Vault File Search (Zero External LLM/AI Calls).

Uses local 384-dim dense semantic embeddings (BAAI/bge-small-en-v1.5 via FastEmbed)
stored in PostgreSQL pgvector + word-boundary metadata/chunk alignment +
owner identity tie-breaking. Returns ONLY the single most similar file when
calibrated similarity is strictly > 80.0%; otherwise returns "No result found".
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
from app.models.user import User
from app.services.embedding_service import embedding_service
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
    "most", "similar", "only", "mine",
})

_GENERIC_NOUNS = frozenset({
    "card", "slip", "form", "report", "letter", "certificate", "copy",
    "image", "photo", "pdf", "scan", "page", "bill", "statement", "record",
    "proof",
})

_KINSHIP_WORDS = frozenset({
    "father", "dad", "papa", "mother", "mom", "mama", "wife", "husband",
    "spouse", "brother", "sister", "son", "daughter", "parent", "parents",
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
    "father": ["dad", "papa", "s/o", "father name"],
    "mother": ["mom", "mama", "d/o", "mother name"],
}


def _norm_tokens(text: str) -> List[str]:
    """Split camelCase and punctuation into lowercase alphanumeric tokens >= 2 chars."""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "")
    spaced = re.sub(r"([A-Za-z])([0-9])", r"\1 \2", spaced)
    spaced = re.sub(r"([0-9])([A-Za-z])", r"\1 \2", spaced)
    return [t.lower() for t in re.findall(r"[a-zA-Z0-9]+", spaced) if len(t) >= 2]


def _extract_query_tokens(query: str) -> Tuple[List[str], str]:
    """Return distinctive evaluation tokens and clean keyword query string."""
    raw_tokens = _norm_tokens(query)
    non_stop = [t for t in raw_tokens if t not in _STOPWORDS]
    if not non_stop:
        return [], ""
    specific = [t for t in non_stop if t not in _GENERIC_NOUNS]
    eval_tokens = specific if specific else non_stop
    return eval_tokens, " ".join(eval_tokens)


def _phrase_matches_tokens(phrase: str, token_set: set[str], joined_tokens: str) -> bool:
    """Strict whole-word / whole-phrase match (prevents substring traps like 'pan' in 'company')."""
    if " " in phrase:
        return bool(re.search(r"\b" + re.escape(phrase) + r"\b", joined_tokens))
    return phrase in token_set


def _score_file_candidate(
    *,
    query_lower: str,
    eval_tokens: List[str],
    file_doc: FileDocument,
    best_vec_sim: float,
    chunk_texts: List[str],
    owner_first: str,
    dense_active: bool,
) -> float:
    """
    Compute a calibrated 0.0-99.5 similarity percentage combining pgvector
    dense semantic cosine similarity, strict word-boundary alignment, and owner context.
    """
    if not eval_tokens:
        return 0.0

    meta_only_name = " ".join(
        filter(None, [file_doc.filename, file_doc.original_filename])
    )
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
    fname_tokens = set(_norm_tokens(meta_only_name))
    meta_tokens = set(_norm_tokens(meta_text))
    meta_joined = " ".join(_norm_tokens(meta_text))

    combined_chunks = " ".join(chunk_texts)
    chunk_tokens = set(_norm_tokens(combined_chunks))
    all_tokens = meta_tokens | chunk_tokens
    all_joined = " ".join(sorted(all_tokens)) if not combined_chunks else (
        f"{meta_joined} " + " ".join(_norm_tokens(combined_chunks))
    )

    matched_score = 0.0
    meta_hits = 0
    for qt in eval_tokens:
        candidates = [qt] + _SYNONYMS.get(qt, [])
        in_meta = any(
            _phrase_matches_tokens(cand, meta_tokens, meta_joined)
            for cand in candidates
        )
        in_any = in_meta or any(
            _phrase_matches_tokens(cand, all_tokens, all_joined)
            for cand in candidates
        )
        if in_meta:
            matched_score += 1.0
            meta_hits += 1
        elif in_any:
            matched_score += 0.9

    coverage = matched_score / max(1, len(eval_tokens))

    # Identity tie-breaking for personal vs family documents
    asks_mine = bool(re.search(r"\b(my|mine|me|i)\b", query_lower))
    asked_kinship = {k for k in _KINSHIP_WORDS if re.search(rf"\b{k}\b", query_lower)}
    identity_adj = 0.0
    if owner_first and len(owner_first) >= 3 and asks_mine and not asked_kinship:
        if owner_first in fname_tokens:
            identity_adj += 4.0
        elif owner_first in all_tokens:
            identity_adj += 2.0
        if any(k in fname_tokens for k in _KINSHIP_WORDS):
            identity_adj -= 6.0
    elif asked_kinship:
        if any(k in all_tokens for k in asked_kinship):
            identity_adj += 3.0
        elif owner_first and owner_first in fname_tokens:
            identity_adj -= 3.0

    min_cov = 0.5 if len(eval_tokens) == 1 else (0.5 if best_vec_sim >= 0.35 else 0.65)

    if dense_active:
        # Calibrated for BAAI/bge-small-en-v1.5 normalized cosine similarity:
        # Strong semantic matches typically sit at 0.62..0.88; unrelated noise sits at 0.30..0.52.
        dense_base = max(0.0, (best_vec_sim - 0.32) / 0.52) * 86.0
        if coverage >= min_cov:
            lex_boost = coverage * 14.0 + (4.0 if meta_hits > 0 else 0.0)
            sim_pct = max(dense_base + lex_boost * 0.65, 74.0 + coverage * 14.0 + max(0.0, best_vec_sim - 0.40) * 18.0 + (2.0 if meta_hits > 0 else 0.0))
        elif best_vec_sim >= 0.70:
            # High pure semantic similarity (e.g. "income tax proof" -> PanCard without literal word overlap)
            sim_pct = 81.0 + (best_vec_sim - 0.70) * 80.0
        else:
            sim_pct = dense_base + coverage * 20.0
    else:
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

    sim_pct = max(0.0, min(99.5, sim_pct + identity_adj))
    return round(sim_pct, 1)


async def search_best_matching_vault_file(
    *,
    query: str,
    user_id: str,
    db: AsyncSession,
    owner_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Search strictly inside the authenticated user's indexed vault files using
    local BGE pgvector cosine similarity + word-boundary chunk/metadata alignment.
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

    # Resolve owner's first name for personal vs family tie-breaking
    owner_first = ""
    if owner_name and owner_name.strip():
        owner_first = owner_name.strip().lower().split()[0]
    else:
        try:
            u_res = await db.execute(select(User.username).where(User.id == uid))
            uname = u_res.scalar_one_or_none()
            if uname and uname.strip():
                owner_first = uname.strip().lower().split()[0]
        except Exception:
            owner_first = ""

    # Upgrade any legacy SHA-256 hash vectors for this user before searching
    try:
        await embedding_service.reembed_outdated_chunks(db, user_id=uid, batch_limit=200)
    except Exception as exc:
        logger.debug("On-demand chunk vector upgrade skipped: %s", exc)

    file_by_id: Dict[str, FileDocument] = {str(f.id): f for f in indexed_files}
    indexed_ids = [f.id for f in indexed_files]
    dense_active = embedding_service.is_dense_model_active

    # 1. pgvector dense semantic search on full natural query AND cleaned keywords
    dim = settings.VECTOR_DIMENSION
    raw_vec = embedding_service.embed_text(query, dim, is_query=True)
    clean_vec = (
        embedding_service.embed_text(clean_query, dim, is_query=True)
        if clean_query.lower() != query.strip().lower()
        else raw_vec
    )

    vec_hits_raw = await vector_service.search_similar(
        db=db, user_id=uid, query_embedding=raw_vec, top_k=25, file_ids=indexed_ids
    )
    vec_hits_clean = (
        await vector_service.search_similar(
            db=db, user_id=uid, query_embedding=clean_vec, top_k=20, file_ids=indexed_ids
        )
        if clean_vec is not raw_vec
        else []
    )

    best_vec_by_file: Dict[str, float] = {}
    best_page_by_file: Dict[str, int] = {}
    chunks_by_file: Dict[str, List[str]] = {}

    for hit in vec_hits_raw + vec_hits_clean:
        fid = str(hit.get("file_id") or "")
        if fid not in file_by_id:
            continue
        sim = float(hit.get("similarity", 0.0))
        if sim > best_vec_by_file.get(fid, -1.0):
            best_vec_by_file[fid] = sim
            best_page_by_file[fid] = int(hit.get("page_number") or 1)
        txt = (hit.get("content") or "").strip()
        if txt and txt not in chunks_by_file.get(fid, []):
            chunks_by_file.setdefault(fid, []).append(txt)

    # 2. Fetch leading / keyword-matching chunks from indexed files so small text clues are never missed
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
            .limit(40)
        )
        for ch in (await db.execute(kw_stmt)).scalars().all():
            fid = str(ch.file_id)
            if ch.content and ch.content not in chunks_by_file.get(fid, []):
                chunks_by_file.setdefault(fid, []).append(ch.content)
            best_page_by_file.setdefault(fid, int(ch.page_number or 1))

    # 3. Rank all indexed files and pick strictly the single highest-scoring file
    query_lower = query.lower()
    best_doc: Optional[FileDocument] = None
    best_score = 0.0

    for fid, fdoc in file_by_id.items():
        score = _score_file_candidate(
            query_lower=query_lower,
            eval_tokens=eval_tokens,
            file_doc=fdoc,
            best_vec_sim=best_vec_by_file.get(fid, 0.0),
            chunk_texts=chunks_by_file.get(fid, []),
            owner_first=owner_first,
            dense_active=dense_active,
        )
        if score > best_score:
            best_score = score
            best_doc = fdoc

    if not best_doc or best_score <= SIMILARITY_THRESHOLD:
        logger.info(
            "Vector file search found no match > %.1f%% for query '%s' (best=%.1f%%, dense=%s).",
            SIMILARITY_THRESHOLD,
            query[:80],
            best_score,
            dense_active,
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
        "Vector file search matched '%s' (similarity=%.1f%%, dense=%s) for query '%s'.",
        best_doc.filename,
        best_score,
        dense_active,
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
