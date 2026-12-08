"""
Local 384-dim Dense Semantic Embedding Service (FastEmbed: BAAI/bge-small-en-v1.5).

Runs 100% locally on CPU with zero external AI/API calls, producing normalized
384-dimensional vectors compatible with PostgreSQL pgvector (`VECTOR_DIMENSION=384`).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.file import FileDocument

logger = logging.getLogger("vaultcity.embeddings")

EMBEDDING_MODEL_NAME = "BAAI/bge-small-en-v1.5"
_HASH_FALLBACK_TAG = "sha256-hash-384"


def _humanize_filename(name: str) -> str:
    """Turn 'PanCard_Manas.jpg' into 'PanCard_Manas.jpg Pan Card Manas' for better semantic matching."""
    raw = (name or "").strip()
    if not raw:
        return ""
    stem = os.path.splitext(raw)[0]
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", stem)
    spaced = re.sub(r"([A-Za-z])([0-9])", r"\1 \2", spaced)
    spaced = re.sub(r"([0-9])([A-Za-z])", r"\1 \2", spaced)
    spaced = re.sub(r"[_\-.]+", " ", spaced)
    spaced = re.sub(r"\s+", " ", spaced).strip()
    return f"{raw} ({spaced})" if spaced and spaced.lower() != raw.lower() else raw


def build_chunk_embed_text(
    *,
    filename: str,
    original_filename: Optional[str],
    category: Optional[str],
    document_type: Optional[str],
    description: Optional[str],
    chunk_index: int,
    content: str,
) -> str:
    """Compose semantic passage text combining document identity metadata and chunk content."""
    clean_content = (content or "").replace("\x00", "").strip()
    fn_label = _humanize_filename(filename)
    orig_label = (
        _humanize_filename(original_filename)
        if original_filename and original_filename != filename
        else ""
    )

    header_parts = [p for p in [fn_label, orig_label, document_type, category] if p]
    header = " | ".join(header_parts)

    if chunk_index == 0:
        desc = (description or "").replace("\x00", "").strip()
        desc_part = f"Summary: {desc[:300]}" if desc else ""
        parts = [f"Document: {header}" if header else "", desc_part, clean_content]
        return "\n".join(p for p in parts if p).strip()

    prefix = f"[Document: {header}] " if header else ""
    return f"{prefix}{clean_content}".strip()


def _hash_embed_fallback(text: str, dim: int) -> List[float]:
    """Lightweight deterministic fallback used only if fastembed cannot be loaded."""
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9]{2,}", (text or "").lower())
    if not tokens:
        digest = hashlib.sha256((text or "").encode("utf-8")).digest()
        raw = [((digest[i % len(digest)] / 255.0) * 2.0 - 1.0) for i in range(dim)]
        norm = sum(x * x for x in raw) ** 0.5 or 1.0
        return [round(x / norm, 6) for x in raw]

    for tok in tokens:
        h = hashlib.sha256(tok.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "big") % dim
        sign = 1.0 if (h[4] % 2 == 0) else -1.0
        vec[idx] += sign

    norm = sum(x * x for x in vec) ** 0.5 or 1.0
    return [round(x / norm, 6) for x in vec]


def _normalize_vec(raw_vec: Any, dim: int) -> List[float]:
    vals = [float(x) for x in list(raw_vec)[:dim]]
    if len(vals) < dim:
        vals.extend([0.0] * (dim - len(vals)))
    norm = sum(x * x for x in vals) ** 0.5 or 1.0
    return [round(x / norm, 6) for x in vals]


class LocalEmbeddingService:
    """Thread-safe FastEmbed wrapper for local 384-dim semantic vectors."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._load_failed = False

    def _get_model(self):
        if self._model is not None:
            return self._model
        if self._load_failed:
            return None
        with self._lock:
            if self._model is not None:
                return self._model
            if self._load_failed:
                return None
            try:
                from fastembed import TextEmbedding

                cache_dir = (
                    os.environ.get("FASTEMBED_CACHE_PATH")
                    or "/opt/fastembed_cache"
                )
                self._model = TextEmbedding(
                    model_name=EMBEDDING_MODEL_NAME,
                    cache_dir=cache_dir if os.path.isdir(cache_dir) else None,
                )
                logger.info("Loaded local semantic embedding model: %s", EMBEDDING_MODEL_NAME)
                return self._model
            except Exception as exc:
                self._load_failed = True
                logger.warning(
                    "FastEmbed unavailable (%s); falling back to hash vectors.",
                    exc,
                )
                return None

    @property
    def is_dense_model_active(self) -> bool:
        return self._get_model() is not None

    @property
    def active_model_tag(self) -> str:
        return EMBEDDING_MODEL_NAME if self.is_dense_model_active else _HASH_FALLBACK_TAG

    def embed_text(
        self,
        text: str,
        dim: int = settings.VECTOR_DIMENSION,
        *,
        is_query: bool = False,
    ) -> List[float]:
        clean = (text or "").replace("\x00", "").strip()
        if not clean:
            return [0.0] * dim

        model = self._get_model()
        if model is not None:
            try:
                if is_query and hasattr(model, "query_embed"):
                    vec = next(iter(model.query_embed([clean])))
                else:
                    vec = next(iter(model.embed([clean])))
                return _normalize_vec(vec, dim)
            except Exception as exc:
                logger.warning("FastEmbed single embed failed (%s); using fallback.", exc)

        return _hash_embed_fallback(clean, dim)

    def embed_passages(
        self,
        texts: List[str],
        dim: int = settings.VECTOR_DIMENSION,
    ) -> Tuple[List[List[float]], bool]:
        if not texts:
            return [], self.is_dense_model_active

        cleaned = [(t or "").replace("\x00", "").strip() or "document" for t in texts]
        model = self._get_model()
        if model is not None:
            try:
                vecs = [_normalize_vec(v, dim) for v in model.embed(cleaned)]
                return vecs, True
            except Exception as exc:
                logger.warning("FastEmbed batch embed failed (%s); using fallback.", exc)

        return [_hash_embed_fallback(t, dim) for t in cleaned], False

    async def reembed_outdated_chunks(
        self,
        db: AsyncSession,
        user_id: Optional[uuid.UUID] = None,
        batch_limit: int = 200,
    ) -> int:
        """
        Upgrade existing PostgreSQL pgvector chunks created with legacy hash vectors
        to real dense BAAI/bge-small-en-v1.5 embeddings (with filename/type context).
        Filters outdated chunks directly in SQL WHERE so later rows are never starved.
        """
        if not self.is_dense_model_active:
            return 0

        stmt = (
            select(DocumentChunk, FileDocument)
            .join(FileDocument, FileDocument.id == DocumentChunk.file_id)
            .where(
                FileDocument.scan_status == "indexed",
                or_(
                    DocumentChunk.metadata_json.is_(None),
                    func.coalesce(DocumentChunk.metadata_json["embed_model"].astext, "") != EMBEDDING_MODEL_NAME,
                ),
            )
            .limit(batch_limit)
        )
        if user_id is not None:
            stmt = stmt.where(DocumentChunk.user_id == user_id)

        rows = (await db.execute(stmt)).all()
        pending: List[Tuple[DocumentChunk, FileDocument]] = []
        for chunk, fdoc in rows:
            meta = chunk.metadata_json if isinstance(chunk.metadata_json, dict) else {}
            if meta.get("embed_model") != EMBEDDING_MODEL_NAME:
                pending.append((chunk, fdoc))

        if not pending:
            return 0

        texts = [
            build_chunk_embed_text(
                filename=fdoc.filename,
                original_filename=fdoc.original_filename,
                category=fdoc.category,
                document_type=fdoc.document_type,
                description=fdoc.description,
                chunk_index=chunk.chunk_index,
                content=chunk.content,
            )
            for chunk, fdoc in pending
        ]
        vectors, used_dense = self.embed_passages(texts, settings.VECTOR_DIMENSION)
        if not used_dense or len(vectors) != len(pending):
            return 0

        for (chunk, _), vec in zip(pending, vectors):
            chunk.embedding = vec
            new_meta: Dict[str, Any] = dict(chunk.metadata_json or {})
            new_meta["embed_model"] = EMBEDDING_MODEL_NAME
            chunk.metadata_json = new_meta

        await db.commit()
        logger.info(
            "Upgraded %d existing pgvector chunk(s) to %s.",
            len(pending),
            EMBEDDING_MODEL_NAME,
        )
        return len(pending)

    async def reembed_all_outdated_chunks(
        self,
        db: AsyncSession,
        user_id: Optional[uuid.UUID] = None,
        batch_size: int = 200,
        max_batches: int = 10,
    ) -> int:
        """Loop batches cleanly at startup until outdated pgvector chunks are upgraded."""
        total = 0
        for _ in range(max_batches):
            count = await self.reembed_outdated_chunks(
                db, user_id=user_id, batch_limit=batch_size
            )
            total += count
            if count < batch_size:
                break
        return total


embedding_service = LocalEmbeddingService()
