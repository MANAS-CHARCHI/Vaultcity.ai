"""
Vault Assistant Chat API (RAG with Claude Haiku & pgvector).

Retrieves verified document context from PostgreSQL pgvector and sends grounded prompts
to Anthropic Claude Haiku.
Every single conversation call is:
1. Logged to `<FILE_LOG_DIR>/claude_chat.log` & `claude_chat.jsonl` with full details.
2. Tracked in dedicated SQLite metrics database `<FILE_LOG_DIR>/token_usage.db`
   with separate input and output token counts per user and per model.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models.conversation import ChatMessageModel, Conversation
from app.models.user import User
from app.schemas.conversation import ChatMessageCreate, ChatMessageResponse, ConversationResponse
from app.services.vector_file_search import search_best_matching_vault_file

logger = logging.getLogger("vaultcity.chat")

router = APIRouter(prefix="/chat", tags=["Chat & Vault Assistant"])


@router.post("/message", response_model=ChatMessageResponse)
async def send_chat_message(
    payload: ChatMessageCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Search user's indexed vault files via pgvector + metadata similarity (> 80%)
    and return only the single most similar file (or 'No result found').
    """
    query_text = (payload.content or "").strip()
    if not query_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Message content cannot be empty.",
        )

    # 1. Resolve or create active Conversation
    conv = None
    if payload.conversation_id:
        conv = await db.get(Conversation, payload.conversation_id)
        if conv and conv.user_id != current_user.id:
            conv = None

    if not conv:
        stmt = (
            select(Conversation)
            .where(Conversation.user_id == current_user.id)
            .order_by(desc(Conversation.updated_at))
            .limit(1)
        )
        res = await db.execute(stmt)
        conv = res.scalar_one_or_none()

    if not conv:
        conv = Conversation(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Vault Assistant",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db.add(conv)
        await db.flush()

    # 2. Vector-only file search across user's indexed vault files (strictly top-1 with similarity > 80%)
    rag_result = await search_best_matching_vault_file(
        query=query_text,
        user_id=str(current_user.id),
        db=db,
        owner_name=current_user.username,
    )

    reply_text = rag_result["reply"]
    sources = rag_result.get("sources", [])
    matched_file = rag_result.get("matched_file")
    tokens_used = int(rag_result.get("tokens_used", 0))
    interactive_opts = rag_result.get("interactive_options") or []
    strategy_used = rag_result.get("strategy_used")

    # 3. Save messages in chat_messages table
    user_msg_id = uuid.uuid4()
    asst_msg_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    user_msg = ChatMessageModel(
        id=user_msg_id,
        conversation_id=conv.id,
        sender="user",
        content=query_text,
        sources=None,
        tokens_used=0,
        created_at=now,
    )
    db.add(user_msg)

    asst_msg = ChatMessageModel(
        id=asst_msg_id,
        conversation_id=conv.id,
        sender="assistant",
        content=reply_text,
        sources=sources[:1],
        tokens_used=tokens_used,
        created_at=now,
    )
    db.add(asst_msg)

    conv.updated_at = now
    await db.commit()

    return ChatMessageResponse(
        id=asst_msg_id,
        conversation_id=conv.id,
        sender="assistant",
        content=reply_text,
        sources=sources[:1],
        matched_file=matched_file,
        interactive_options=interactive_opts,
        strategy_used=strategy_used,
        tokens_used=tokens_used,
        created_at=now,
    )


@router.get("/history", response_model=List[ChatMessageResponse])
async def get_chat_history(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve chat message history for the current user."""
    stmt = (
        select(Conversation)
        .where(Conversation.user_id == current_user.id)
        .order_by(desc(Conversation.updated_at))
        .limit(1)
    )
    res = await db.execute(stmt)
    conv = res.scalar_one_or_none()
    if not conv:
        return []

    msg_stmt = (
        select(ChatMessageModel)
        .where(ChatMessageModel.conversation_id == conv.id)
        .order_by(ChatMessageModel.created_at.asc())
        .limit(100)
    )
    msg_res = await db.execute(msg_stmt)
    return msg_res.scalars().all()


@router.delete("/history", status_code=status.HTTP_204_NO_CONTENT)
async def clear_chat_history(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Clear chat messages and conversations for the current user."""
    stmt = select(Conversation).where(Conversation.user_id == current_user.id)
    res = await db.execute(stmt)
    convs = res.scalars().all()
    for c in convs:
        await db.delete(c)
    await db.commit()
    return None
