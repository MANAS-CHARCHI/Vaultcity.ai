"""
Personal Memory Vault API (`user_memory.md`).

Provides secure, user-isolated management of each user's markdown knowledge sheet
stored in MinIO (`s3://vault-secured/vault/{user_id}/profile/user_memory.md`)
and hot-cached in Redis (`vault:memory:{user_id}`).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models.user import User
from app.services.memory_service import (
    _get_s3_key,
    memory_service,
    parse_memory_summary,
)

router = APIRouter(prefix="/memory", tags=["Personal Memory Vault"])


class MemoryUpdateRequest(BaseModel):
    content: str = Field(..., min_length=10, max_length=65536)


class MemoryFactRequest(BaseModel):
    section: str = Field("5", description="Section number (1-5) or full heading")
    key: str = Field(..., min_length=1, max_length=120)
    value: str = Field(..., min_length=1, max_length=500)


class MemorySection(BaseModel):
    title: str
    items: List[str]


class MemoryResponse(BaseModel):
    user_id: str
    s3_uri: str
    content: str
    fact_count: int
    last_updated: str
    sections: List[MemorySection]


def _serialize_memory(user_id: str, content: str) -> MemoryResponse:
    parsed = parse_memory_summary(content)
    s3_key = _get_s3_key(user_id)
    return MemoryResponse(
        user_id=user_id,
        s3_uri=f"s3://{settings.S3_SECURED_BUCKET}/{s3_key}",
        content=content,
        fact_count=parsed["fact_count"],
        last_updated=parsed["last_updated"],
        sections=[MemorySection(**s) for s in parsed["sections"]],
    )


@router.get("", response_model=MemoryResponse)
async def get_my_memory(
    current_user: User = Depends(get_current_user),
):
    """Fetch the authenticated user's `user_memory.md` (Redis hot-cache -> MinIO)."""
    content = await memory_service.load_user_memory(
        current_user.id,
        username=current_user.username,
        email=current_user.email,
    )
    return _serialize_memory(str(current_user.id), content)


@router.put("", response_model=MemoryResponse)
async def update_my_memory(
    payload: MemoryUpdateRequest,
    current_user: User = Depends(get_current_user),
):
    """Save edited markdown content directly to MinIO and refresh Redis cache."""
    clean_content = payload.content.strip()
    if not clean_content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Memory content cannot be empty.",
        )
    saved = await memory_service.save_user_memory(current_user.id, clean_content)
    return _serialize_memory(str(current_user.id), saved)


@router.post("/fact", response_model=MemoryResponse)
async def add_or_update_memory_fact(
    payload: MemoryFactRequest,
    current_user: User = Depends(get_current_user),
):
    """Add or update a single verified key/value fact inside `user_memory.md`."""
    await memory_service.load_user_memory(
        current_user.id,
        username=current_user.username,
        email=current_user.email,
    )
    saved = await memory_service.upsert_single_fact(
        current_user.id,
        section=payload.section,
        key=payload.key,
        value=payload.value,
    )
    return _serialize_memory(str(current_user.id), saved)


@router.post("/sync")
async def sync_memory_from_vault(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Scan all indexed files and entities in the user's vault using Qwen 3 32B + deterministic rules
    to populate/refresh `user_memory.md` in MinIO and Redis.
    """
    result = await memory_service.rebuild_memory_from_vault(current_user.id, db)
    s3_key = _get_s3_key(str(current_user.id))
    return {
        "status": "synced",
        "s3_uri": f"s3://{settings.S3_SECURED_BUCKET}/{s3_key}",
        "files_scanned": result["files_scanned"],
        "facts_processed": result["facts_processed"],
        "total_facts": result["total_facts"],
        "content": result["content"],
    }


@router.delete("", response_model=MemoryResponse)
async def reset_my_memory(
    current_user: User = Depends(get_current_user),
):
    """Reset `user_memory.md` back to a clean blank template."""
    reset_md = await memory_service.reset_user_memory(
        current_user.id,
        username=current_user.username,
        email=current_user.email,
    )
    return _serialize_memory(str(current_user.id), reset_md)
