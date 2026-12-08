"""
Pure Vector & Metadata Vault File Search (Zero External LLM/AI Calls).

Uses local 384-dim dense semantic embeddings (BAAI/bge-small-en-v1.5 via FastEmbed)
stored in PostgreSQL pgvector + identity-weighted whole-word alignment +
owner/kinship & recency tie-breaking. Returns ONLY the single most similar file
when calibrated similarity is strictly > 80.0%; otherwise returns a clear
fallback instructing the user to search in the Vault manually.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.file import FileDocument
from app.models.user import User
from app.services.embedding_service import embedding_service
from app.services.vector_service import vector_service

logger = logging.getLogger("vaultcity.vector_file_search")

SIMILARITY_THRESHOLD = 80.0
NO_RESULT_REPLY = "No result found. Please search in the Vault tab manually."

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

_FORM_LABEL_STRIP_RE = re.compile(
    r"\b(?:father|mother|husband|wife)(?:'s|s)?\s+name\b|\b[sdwc]/o\b",
    re.IGNORECASE,
)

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
    "father": ["dad", "papa"],
    "mother": ["mom", "mama"],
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


def _count_phrase_hits(phrase: str, token_list: List[str], token_set: set[str], joined_tokens: str) -> int:
    """Count strict whole-word or whole-phrase occurrences (never substring collisions)."""
    if " " in phrase:
        return len(re.findall(r"\b" + re.escape(phrase) + r"\b", joined_tokens))
    if phrase not in token_set:
        return 0
    return sum(1 for tok in token_list if tok == phrase)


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
    Compute a calibrated 0.0-99.5 similarity percentage combining:
    - pgvector dense cosine similarity (`BAAI/bge-small-en-v1.5`),
    - document identity (`filename`, `original_filename`, `document_type`, `category`),
    - whole-word body chunk term frequency, and
    - owner vs relative tie-breaking (ignoring generic form field labels).
    """
    if not eval_tokens:
        return 0.0

    fname_only = " ".join(filter(None, [file_doc.filename, file_doc.original_filename]))
    identity_text = " ".join(
        filter(
            None,
            [
                file_doc.filename,
                file_doc.original_filename,
                file_doc.document_type,
                file_doc.category,
            ],
        )
    )
    body_text = " ".join(filter(None, [file_doc.description or "", *chunk_texts]))

    fname_tokens = set(_norm_tokens(fname_only))
    id_tok_list = _norm_tokens(identity_text)
    id_tok_set = set(id_tok_list)
    id_joined = " ".join(id_tok_list)

    body_tok_list = _norm_tokens(body_text)
    body_tok_set = set(body_tok_list)
    body_joined = " ".join(body_tok_list)

    id_matched = 0
    body_matched = 0
    body_total_hits = 0

    for qt in eval_tokens:
        candidates = [qt] + _SYNONYMS.get(qt, [])
        in_id = any(
            _count_phrase_hits(cand, id_tok_list, id_tok_set, id_joined) > 0
            for cand in candidates
        )
        b_hits = sum(
            _count_phrase_hits(cand, body_tok_list, body_tok_set, body_joined)
            for cand in candidates
        )
        if in_id:
            id_matched += 1
        if b_hits > 0:
            body_matched += 1
            body_total_hits += b_hits

    any_matched = 0
    for qt in eval_tokens:
        candidates = [qt] + _SYNONYMS.get(qt, [])
        if any(
            _count_phrase_hits(cand, id_tok_list, id_tok_set, id_joined) > 0
            or _count_phrase_hits(cand, body_tok_list, body_tok_set, body_joined) > 0
            for cand in candidates
        ):
            any_matched += 1

    n_tok = max(1, len(eval_tokens))
    identity_cov = id_matched / n_tok
    combined_cov = any_matched / n_tok

    # Owner vs family tie-breaking (strip 'Father's Name' / 'Mother's Name' form labels in body text)
    cleaned_body_for_kinship = _FORM_LABEL_STRIP_RE.sub(" ", body_text)
    kinship_tokens = fname_tokens | set(_norm_tokens(cleaned_body_for_kinship))

    asks_mine = bool(re.search(r"\b(my|mine|me|i)\b", query_lower))
    asked_kinship = {k for k in _KINSHIP_WORDS if re.search(rf"\b{k}\b", query_lower)}
    identity_adj = 0.0
    if owner_first and len(owner_first) >= 3 and asks_mine and not asked_kinship:
        if owner_first in fname_tokens:
            identity_adj += 4.5
        elif owner_first in body_tok_set:
            identity_adj += 2.0
        if any(k in fname_tokens for k in _KINSHIP_WORDS):
            identity_adj -= 7.0
    elif asked_kinship:
        if any(k in kinship_tokens for k in asked_kinship):
            identity_adj += 5.0
        elif owner_first and owner_first in fname_tokens:
            identity_adj -= 4.0

    min_cov = 0.5 if len(eval_tokens) == 1 else (0.5 if best_vec_sim >= 0.40 else 0.65)

    if dense_active:
        dense_base = max(0.0, (best_vec_sim - 0.35) / 0.50) * 78.0
        if identity_cov >= min_cov:
            # File identity (name/document_type) directly answers the query
            sim_pct = (
                78.5
                + identity_cov * 11.0
                + min(4.0, body_total_hits * 1.0)
                + min(6.0, max(0.0, best_vec_sim) * 7.5)
            )
        elif combined_cov >= min_cov and (body_total_hits >= 2 or best_vec_sim >= 0.58):
            # Body chunks strongly verify the document even if filename is generic (e.g. scan_01.pdf)
            sim_pct = (
                75.5
                + combined_cov * 9.0
                + min(5.0, body_total_hits * 1.2)
                + min(8.0, max(0.0, best_vec_sim - 0.30) * 14.0)
            )
        elif combined_cov == 0 and best_vec_sim >= 0.78:
            # High pure semantic similarity (e.g. "income tax proof" -> PanCard without literal overlap)
            sim_pct = 80.5 + (best_vec_sim - 0.78) * 85.0
        else:
            # Single passing body mention (e.g. "PAN" printed once on a Salary Slip) stays <= 80
            sim_pct = min(79.5, dense_base + combined_cov * 22.0 + min(6.0, body_total_hits * 2.0))
    else:
        if identity_cov >= min_cov:
            sim_pct = (
                78.5
                + identity_cov * 12.0
                + min(7.0, max(0.0, best_vec_sim) * 18.0)
                + min(2.0, body_total_hits * 0.8)
            )
        elif combined_cov >= min_cov and (body_total_hits >= 2 or best_vec_sim >= 0.22):
            sim_pct = (
                75.0
                + combined_cov * 10.0
                + min(8.0, max(0.0, best_vec_sim) * 18.0)
                + min(4.0, body_total_hits * 1.5)
            )
        elif combined_cov == 0 and best_vec_sim >= 0.45:
            sim_pct = 72.0 + best_vec_sim * 28.0
        else:
            sim_pct = min(79.5, max(0.0, best_vec_sim) * 70.0 + combined_cov * 28.0)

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
    local BGE pgvector cosine similarity + identity/whole-word chunk alignment.
    Returns only the single most similar file if similarity > 80.0; else NO_RESULT_REPLY.
    """
    uid = uuid.UUID(user_id)
    files_stmt = select(FileDocument).where(
        FileDocument.user_id == uid,
        FileDocument.scan_status == "indexed",
    )
    indexed_files = (await db.execute(files_stmt)).scalars().all()

    if not indexed_files:
        return {
            "reply": NO_RESULT_REPLY,
            "sources": [],
            "matched_file": None,
            "interactive_options": [],
            "tokens_used": 0,
            "strategy_used": "vector_file_search",
        }

    eval_tokens, clean_query = _extract_query_tokens(query)
    if not eval_tokens:
        return {
            "reply": NO_RESULT_REPLY,
            "sources": [],
            "matched_file": None,
            "interactive_options": [],
            "tokens_used": 0,
            "strategy_used": "vector_file_search",
        }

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

    # Upgrade any legacy SHA-256 hash vectors for this user cleanly before searching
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
        db=db, user_id=uid, query_embedding=raw_vec, top_k=30, file_ids=indexed_ids
    )
    vec_hits_clean = (
        await vector_service.search_similar(
            db=db, user_id=uid, query_embedding=clean_vec, top_k=25, file_ids=indexed_ids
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

    # 2. Always load leading chunks (chunk_index <= 2) of user's indexed files so no file is blind
    #    and avoid SQL ILIKE substring traps like '%pan%' matching 'company'.
    lead_stmt = (
        select(DocumentChunk)
        .where(
            DocumentChunk.user_id == uid,
            DocumentChunk.file_id.in_(indexed_ids),
            DocumentChunk.chunk_index <= 2,
        )
        .order_by(DocumentChunk.chunk_index.asc())
        .limit(min(150, 3 * len(indexed_ids)))
    )
    for ch in (await db.execute(lead_stmt)).scalars().all():
        fid = str(ch.file_id)
        if ch.content and ch.content not in chunks_by_file.get(fid, []):
            chunks_by_file.setdefault(fid, []).append(ch.content)
        best_page_by_file.setdefault(fid, int(ch.page_number or 1))

    # 3. Rank all indexed files and pick strictly the single highest-scoring file
    query_lower = query.lower()
    best_doc: Optional[FileDocument] = None
    best_key: Tuple[float, float] = (-1.0, -1.0)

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
        created_dt = getattr(fdoc, "created_at", None)
        created_ts = created_dt.timestamp() if created_dt else 0.0
        cand_key = (score, created_ts)
        if cand_key > best_key:
            best_key = cand_key
            best_doc = fdoc

    best_score = max(0.0, best_key[0])
    if not best_doc or best_score <= SIMILARITY_THRESHOLD:
        logger.info(
            "Vector file search found no match > %.1f%% for query '%s' (best=%.1f%%, dense=%s).",
            SIMILARITY_THRESHOLD,
            query[:80],
            best_score,
            dense_active,
        )
        return {
            "reply": NO_RESULT_REPLY,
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
