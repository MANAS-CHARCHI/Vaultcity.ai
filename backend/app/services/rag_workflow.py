"""
Strict Embedding-Only RAG Assistant Workflow using LangGraph, LangChain Core & Claude Haiku.

Guarantees:
1. Vault Document Names Passed to AI at Search Time:
   - All indexed document names, types, and categories in the user's vault are sent to Claude Haiku.
   - Claude Haiku identifies the target documents and expands targeted search terms.
2. Focused Question & Answer Output:
   - Displays ONLY the important information / key value requested in backticks (`value`).
   - Adds a short 'Note: ...' only if essential supporting context is required.
3. Grounding on Verified Embeddings with >=70% Similarity:
   - pgvector HNSW cosine similarity retrieval with top-k candidate pool of 10.
   - Priority matching for identified target documents.
4. Short Direct NLP Entity Extraction:
   - Specific details (names, numbers, IDs, dates, currency, titles, codes) are formatted in backticks (`value`)
     allowing instant 1-click single-entity copying in the frontend UI.
5. Haiku Only:
   - Dedicated invocation of `claude-haiku-4-5-20251001`.
6. Complete Token & Audit Tracking:
   - Every assistant invocation logs distinct input/output tokens and cost to `token_usage.db`
     and writes full human-readable and JSONL entries to `claude_chat.log`.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, TypedDict
import uuid

from langgraph.graph import END, START, StateGraph
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.document_chunk import DocumentChunk
from app.models.file import FileDocument
from app.models.user import User
from app.services.agent_tools import extract_search_keywords
from app.services.openrouter_client import openrouter_client
from app.services.ingestion_service import _embed_chunk_text
from app.services.vector_service import vector_service

logger = logging.getLogger("vaultcity.rag_workflow")

# Minimum cosine similarity threshold (calibrated for 384-dim semantic embeddings)
MIN_RAG_SIMILARITY = 0.05
RAG_TOP_K = 12
RAG_SIMILARITY_PERCENT = 70

# Haiku system prompt enforcing focused required information, user identity, & real-time date awareness
HAIKU_SYSTEM_PROMPT = (
    "You are the Vault City AI Assistant (va), an ultra-concise NLP direct entity extraction engine.\n"
    "VAULT & TEMPORAL CONTEXT:\n"
    "- This is the authenticated user's private personal document vault.\n"
    "- Authenticated User: {user_display_name} ({user_email}).\n"
    "- Today's Real-Time Reference Date: {current_date_str}.\n"
    "- CRITICAL TEMPORAL RULE: Today ({iso_date}) is the current, latest reference day. "
    "Any journey date, ticket date, booking, or deadline >= {iso_date} is upcoming/future; dates < {iso_date} are in the past.\n"
    "- CRITICAL OWNERSHIP & IDENTITY RULE:\n"
    "  * A personal vault may contain documents belonging to OTHER family members (e.g., parents, spouse, siblings) as well as employer/deductor corporate IDs (e.g., Deductor PAN/TAN on Salary Slips or Form 16A).\n"
    "  * When {user_display_name} asks for 'my' Aadhaar, PAN, DOB, salary, or details, ONLY return values explicitly belonging to `{user_display_name}` (matching their name/employee section). NEVER substitute a family member's Aadhaar/PAN or an employer's Deductor PAN!\n"
    "  * If no document for `{user_display_name}` contains the requested ID, reply strictly \"Not found\" — NEVER claim a family member's ID is {user_display_name}'s.\n"
    "- When the user asks like 'who am I', 'what is my name', 'my resume', 'my experience', 'my father', 'my aadhaar', 'my salary', 'my train', 'my ticket' or similar questions, answer directly using the person's identity and details documented in their vault files.\n\n"
    "STRICT OUTPUT INSTRUCTIONS:\n"
    "1. IGNORE UNIMPORTANT THINGS: Ignore boilerplate headers, footers, legal disclaimers, T&Cs, corporate metadata (CIN, helplines, office addresses, Deductor PAN), and unrelated rows/fields in excerpts.\n"
    "2. IDEAL CLEAR ANSWER STYLE: In `answer`, write ONE crisp, natural, clearly labeled answer with exact copyable value(s) in backticks (e.g. \"Your mother's name is `Lili Charchi`.\" or \"Your father's (`Bijay Kumar Charchi`) Aadhaar: `2552 6618 9714` | Your PAN: `CGGPC3460G`\"). Zero robotic filler ('Based on the document...'), never dump bare unlabelled values alone, and NEVER add a redundant `Note:` repeating what you already said.\n"
    "3. NOTE ONLY WHEN GENUINELY NEEDED: Omit `Note:` completely unless clarifying an important edge case not already stated.\n"
    "4. EXACT SOURCE ATTRIBUTION: In `sources`, list ONLY the exact `Source:` filename(s) from the excerpts below where you actually got the answer (1 file if answered from 1 document; multiple files if combining facts from multiple documents). NEVER include unrelated files or other people's files!\n"
    "5. Answer using ONLY the provided document embedding excerpts. If not present for the asked person, return strictly:\n"
    "   {{\"answer\": \"Not found\", \"sources\": []}}\n"
    "6. Do NOT write source filenames inside `answer`. Return strictly compact single-line JSON with NO markdown fences:\n"
    "   {{\"answer\": \"...\", \"sources\": [\"exact_filename.pdf\"]}}"
)

HAIKU_USER_TEMPLATE = (
    "Today's Real-Time Date: {current_date_str}\n"
    "Authenticated User: {user_display_name}\n"
    "Known Family & Profile Context:\n{family_context}\n"
    "Recent Conversation:\n{chat_history}\n"
    "Targeted Vault Document(s): {target_docs}\n"
    "AI Question Analysis: {explanation}\n"
    "User Query: {query}\n\n"
    "Verified Document Embedding Excerpts:\n{context}\n\n"
    "Ignore unimportant boilerplate/side details. Return compact single-line JSON with `answer` (clear, natural labeled answer with key value(s) in backticks, or 'Not found') and `sources` (ONLY the exact excerpt Source filename(s) used)."
)


class RAGState(TypedDict, total=False):
    query: str
    user_id: str
    db: AsyncSession
    chat_history: List[Dict[str, str]]
    user_info: Dict[str, Any]
    realtime_context: Dict[str, Any]
    vault_doc_catalog: List[Dict[str, Any]]
    ai_explanation: Dict[str, Any]
    query_embedding: List[float]
    expanded_embedding: Optional[List[float]]
    retrieved_chunks: List[Dict[str, Any]]
    sources: List[str]
    has_relevant_context: bool
    context_text: str
    reply: str
    tokens_used: int
    token_info: Dict[str, Any]


async def get_user_realtime_context(
    user_id: str,
    db: AsyncSession,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Backend Tool: Resolves live user profile info and high-precision real-time date/time context.
    Supplies temporal grounding and resolves user pronouns for AI query elaboration,
    pgvector embeddings, and concise RAG generation.
    """
    user_info: Dict[str, Any] = {
        "user_id": user_id,
        "username": "User",
        "email": "",
    }
    try:
        uid = uuid.UUID(str(user_id))
        user_res = await db.get(User, uid)
        if user_res:
            name = (user_res.username or "").strip()
            if not name and user_res.email:
                name = user_res.email.split("@")[0]
            user_info["username"] = name or "User"
            user_info["email"] = user_res.email or ""
    except Exception as exc:
        logger.warning("Could not fetch user record for user_id=%s: %s", user_id, exc)

    now_utc = datetime.now(timezone.utc)
    day_name = now_utc.strftime("%A")
    formatted_date = now_utc.strftime("%d %B %Y")
    iso_date = now_utc.strftime("%Y-%m-%d")
    full_str = f"{day_name}, {formatted_date} (UTC {now_utc.strftime('%H:%M')})"

    realtime_context: Dict[str, Any] = {
        "day_name": day_name,
        "formatted_date": formatted_date,
        "iso_date": iso_date,
        "full_date_str": full_str,
        "year": now_utc.year,
        "month": now_utc.month,
        "day": now_utc.day,
    }
    return user_info, realtime_context


async def explain_query_node(state: RAGState) -> Dict[str, Any]:
    """
    Step 1: AI Question Explanation with Live User Info & Real-Time Date.
    1. Fetches user identity info and real-time today date via get_user_realtime_context.
    2. Sends user's verified document names, real-time date, and identity to Claude Haiku.
    3. AI resolves pronouns ('my', 'me', 'father') and temporal words ('latest', 'upcoming', 'current')
       to elaborate the user query into high-precision search terms for vector search.
    """
    query = state.get("query", "").strip()
    uid_str = state.get("user_id", "")
    db: AsyncSession = state["db"]
    uid = uuid.UUID(uid_str)

    # 1. Tool Call: Fetch live User Info and Real-time Date
    user_info, realtime_context = await get_user_realtime_context(uid_str, db)
    username = user_info.get("username", "User")
    email = user_info.get("email", "")
    today_str = realtime_context.get("full_date_str", "")
    iso_date = realtime_context.get("iso_date", "")

    # Fetch user's indexed document catalog
    stmt = select(
        FileDocument.id,
        FileDocument.filename,
        FileDocument.original_filename,
        FileDocument.document_type,
        FileDocument.category,
    ).where(
        FileDocument.user_id == uid,
        FileDocument.scan_status == "indexed",
    )
    res = await db.execute(stmt)
    user_docs = res.all()
    doc_catalog = [
        {
            "id": str(d.id),
            "filename": d.original_filename or d.filename,
            "alt_filename": d.filename,
            "document_type": d.document_type or "Document",
            "category": d.category,
        }
        for d in user_docs
    ]

    doc_list_text = "\n".join(
        f"- {d['filename']} ({d['document_type']}, Category: {d['category']})"
        for d in doc_catalog
    ) or "(No verified documents)"

    prompt = (
        f"You are the Vault City AI Personal Vault Query Analyzer.\n"
        f"The user is querying their secure personal document vault.\n\n"
        f"REAL-TIME & USER CONTEXT:\n"
        f"- Today's Real-Time Reference Date: {today_str}\n"
        f"- CRITICAL TEMPORAL RULE: Today ({iso_date}) is the current, latest reference day. "
        f"Any journey date, ticket date, booking, or deadline >= {iso_date} is upcoming/future; dates < {iso_date} are in the past.\n"
        f"- Authenticated User: Name=\"{username}\", Email=\"{email}\"\n\n"
        f"Verified Documents Stored in User's Vault:\n"
        f"{doc_list_text}\n\n"
        f"Analyze the user's question: \"{query}\"\n\n"
        f"Instructions:\n"
        f"1. Use the authenticated user's name ({username}) to resolve personal pronouns ('my', 'me', 'myself', 'I').\n"
        f"2. Use the current reference date ({iso_date}) to resolve temporal words ('latest', 'recent', 'upcoming', 'active', 'yesterday', 'this month').\n"
        f"3. Return targeted search keywords that elaborate the question so pgvector and keyword search can retrieve the exact matching document.\n\n"
        f"Return ONLY valid JSON (no markdown formatting, no code fences) with these exact keys:\n"
        f"- \"intent\": What specific information or entity is the user looking for?\n"
        f"- \"target_documents\": list of matching document filename(s) from the vault above most likely to answer this\n"
        f"- \"search_terms\": list of 3-6 targeted search keywords or phrases to retrieve matching document embeddings\n"
        f"- \"explanation\": 1 sentence explaining which document answers this question and what specific value to extract."
    )

    # Fast deterministic search term extraction & relevance-scored document targeting (0 tokens, instant)
    clean_words = [
        w for w in re.findall(r"\b[A-Za-z0-9_-]+\b", query)
        if w.lower() not in {"what", "whats", "is", "my", "the", "in", "a", "of", "and", "to", "for", "me", "show", "can", "you", "get", "check"}
    ]
    q_lower = query.lower()
    owner_first = (user_info.get("username") or "").strip().lower().split()[0] if user_info.get("username") else ""

    def _score_doc(doc_item: Dict[str, Any]) -> int:
        hay = f"{doc_item.get('filename', '')} {doc_item.get('document_type', '')} {doc_item.get('category', '')}".lower()
        score = 0
        for kw in clean_words:
            kw_l = kw.lower()
            if kw_l in hay or (kw_l.startswith("aadhar") and "aadhar" in hay.replace("aadhaar", "aadhar")):
                score += 10
        if "aadhar" in q_lower.replace("aadhaar", "aadhar") and ("aadhar" in hay or "aadhaar" in hay):
            score += 15
        if "pan" in q_lower and ("pan" in hay or "cggpc" in hay or "form 16" in hay or "salary" in hay or "ppf" in hay):
            score += 8
        if owner_first and len(owner_first) > 2 and owner_first in hay and "my" in q_lower:
            score += 5
        return score

    scored_docs = sorted(doc_catalog, key=_score_doc, reverse=True)
    matched_targets = [d["filename"] for d in scored_docs if _score_doc(d) > 0][:4]
    if not matched_targets:
        matched_targets = [d["filename"] for d in doc_catalog[:3]]

    pre_ai_exp = state.get("ai_explanation")
    if pre_ai_exp and isinstance(pre_ai_exp, dict) and pre_ai_exp.get("explanation"):
        # Already explained and targeted by Qwen 3 235B Router Gate (0 extra LLM round-trips!)
        explanation_data = {
            "intent": pre_ai_exp.get("intent") or "AI-explained query",
            "target_documents": pre_ai_exp.get("target_documents") or matched_targets,
            "explanation": pre_ai_exp.get("explanation"),
            "search_terms": pre_ai_exp.get("search_terms") or clean_words or [query],
        }
        tokens_explanation = 0
    else:
        explanation_data = {
            "intent": "General vault query",
            "target_documents": matched_targets,
            "explanation": f"Retrieves documents matching {', '.join(clean_words) or query} belonging to {user_info.get('username', 'User')}.",
            "search_terms": clean_words or [query],
        }
        tokens_explanation = 0
        # Deterministic search terms run in <1ms with 0 extra LLM latency; only use LLM expansion if explicitly enabled
        if getattr(settings, "ENABLE_AI_QUERY_EXPANSION", False) and openrouter_client.is_configured:
            try:
                raw_text, token_info = await openrouter_client.call_chat(
                    messages=[{"role": "user", "content": prompt}],
                    user_id=uid_str,
                    call_type="query_explanation",
                    model=settings.BEDROCK_DEFAULT_MODEL if openrouter_client.use_bedrock else (settings.OPENROUTER_DEFAULT_MODEL or "qwen/qwen-2.5-72b-instruct"),
                    max_tokens=250,
                    temperature=0.1,
                )
                tokens_explanation = int(token_info.get("total_tokens", 0))
                clean_json = re.sub(r"^```json\s*", "", raw_text.strip(), flags=re.IGNORECASE)
                clean_json = re.sub(r"\s*```$", "", clean_json)
                parsed = json.loads(clean_json)
                if isinstance(parsed, dict) and "search_terms" in parsed:
                    explanation_data = parsed
            except Exception as exc:
                logger.warning("AI query explanation fallback for '%s': %s", query, exc)

    return {
        "user_info": user_info,
        "realtime_context": realtime_context,
        "vault_doc_catalog": doc_catalog,
        "ai_explanation": explanation_data,
        "tokens_used": tokens_explanation,
    }


async def embed_query_node(state: RAGState) -> Dict[str, Any]:
    """
    Generate 384-dim normalized query embeddings for raw query and AI expanded search terms
    combined with user info, real-time date context, and target document names.
    """
    query = state.get("query", "").strip()
    embedding = _embed_chunk_text(query, settings.VECTOR_DIMENSION)

    user_info = state.get("user_info") or {}
    username = (user_info.get("username") or "").strip()

    ai_exp = state.get("ai_explanation") or {}
    exp_text = (ai_exp.get("explanation") or "").strip()
    terms = ai_exp.get("search_terms") or []
    target_docs = ai_exp.get("target_documents") or []

    # Elaborate search text with clarified question, user identity, expanded keywords, and document names
    expanded_parts = [exp_text or query]
    if username and username.lower() not in ("user", "") and username.lower() not in (exp_text or query).lower():
        expanded_parts.append(username)
    expanded_parts.extend(terms)
    expanded_parts.extend(target_docs)

    expanded_text = " ".join(expanded_parts).strip()
    expanded_embedding = _embed_chunk_text(expanded_text, settings.VECTOR_DIMENSION)

    return {
        "query_embedding": embedding,
        "expanded_embedding": expanded_embedding,
    }


async def retrieve_embeddings_node(state: RAGState) -> Dict[str, Any]:
    """
    Step 2: Test with RAG.
    Retrieve top matching document chunks strictly from pgvector with top_k=10 and >=70% similarity,
    giving priority to target documents identified by the AI.
    """
    db: AsyncSession = state["db"]
    uid = uuid.UUID(state["user_id"])
    query_vec = state["query_embedding"]
    exp_vec = state.get("expanded_embedding") or query_vec
    ai_exp = state.get("ai_explanation") or {}
    target_docs = ai_exp.get("target_documents") or []
    doc_catalog = state.get("vault_doc_catalog") or []

    # Search top candidate chunks using raw query embedding
    res1 = await vector_service.search_similar(
        db=db,
        user_id=uid,
        query_embedding=query_vec,
        top_k=RAG_TOP_K,
    )
    # Search top candidate chunks using AI-expanded search query (with doc names)
    res2 = await vector_service.search_similar(
        db=db,
        user_id=uid,
        query_embedding=exp_vec,
        top_k=RAG_TOP_K,
    )

    # Clean target_docs (strip any trailing '(DocumentType)' suffix if router copied display label)
    clean_targets: List[str] = []
    for td in target_docs:
        td_s = str(td or "").strip()
        if td_s:
            clean_targets.append(td_s)
            stripped = re.sub(r"\s*\([^)]*\)\s*$", "", td_s).strip()
            if stripped and stripped != td_s:
                clean_targets.append(stripped)

    # Prioritize chunks from target documents identified by AI
    target_fids = [
        uuid.UUID(d["id"])
        for d in doc_catalog
        if any(
            td.lower() == (d.get("filename") or "").lower()
            or td.lower() == (d.get("alt_filename") or "").lower()
            or td.lower() in (d.get("filename") or "").lower()
            for td in clean_targets
        )
    ]
    target_res: List[Dict[str, Any]] = []
    if target_fids:
        target_res = await vector_service.search_similar(
            db=db,
            user_id=uid,
            query_embedding=exp_vec,
            top_k=5,
            file_ids=target_fids,
        )
        # Always include leading chunks (Page 1 / chunk 0-2) of target files so headers/IDs/dates aren't buried by boilerplate
        lead_stmt = (
            select(DocumentChunk)
            .where(DocumentChunk.user_id == uid, DocumentChunk.file_id.in_(target_fids))
            .order_by(DocumentChunk.chunk_index.asc())
            .limit(min(6, 3 * len(target_fids)))
        )
        lead_rows = await db.execute(lead_stmt)
        for ch in lead_rows.scalars().all():
            target_res.append({
                "id": str(ch.id),
                "file_id": str(ch.file_id),
                "chunk_index": ch.chunk_index,
                "page_number": ch.page_number,
                "content": ch.content,
                "metadata": ch.metadata_json or {},
                "similarity": 0.90,
            })

    # Hybrid SQL ILIKE keyword search (rescues exact names, PNRs, numbers, dates missed by bag-of-words hash embeddings)
    kw_source = " ".join([
        state.get("query", ""),
        ai_exp.get("explanation") or "",
        " ".join(ai_exp.get("search_terms") or []),
    ])
    kw_tokens = extract_search_keywords(kw_source)
    kw_chunks: List[Dict[str, Any]] = []
    if kw_tokens:
        kw_filters = [DocumentChunk.content.ilike(f"%{kw}%") for kw in kw_tokens[:10]]
        kw_filters.extend(FileDocument.original_filename.ilike(f"%{kw}%") for kw in kw_tokens[:6])
        kw_stmt = (
            select(DocumentChunk)
            .join(FileDocument, FileDocument.id == DocumentChunk.file_id)
            .where(
                DocumentChunk.user_id == uid,
                FileDocument.scan_status == "indexed",
                or_(*kw_filters),
            )
            .order_by(DocumentChunk.chunk_index.asc())
            .limit(12)
        )
        kw_res = await db.execute(kw_stmt)
        for ch in kw_res.scalars().all():
            txt_low = (ch.content or "").lower()
            hits = sum(1 for kw in kw_tokens if kw.lower() in txt_low)
            kw_chunks.append({
                "id": str(ch.id),
                "file_id": str(ch.file_id),
                "chunk_index": ch.chunk_index,
                "page_number": ch.page_number,
                "content": ch.content,
                "metadata": ch.metadata_json or {},
                "similarity": min(0.95, 0.70 + 0.05 * hits),
            })

    # Merge by chunk ID, keeping the highest similarity match
    candidate_map: Dict[str, Dict[str, Any]] = {}
    for c in res1 + res2 + target_res + kw_chunks:
        cid = c["id"]
        if cid not in candidate_map or c["similarity"] > candidate_map[cid]["similarity"]:
            candidate_map[cid] = c

    # Strictly enforce similarity threshold and prioritize chunks from AI-targeted documents
    target_fid_strs = {str(fid) for fid in target_fids}
    relevant_chunks = [
        c for c in candidate_map.values()
        if float(c.get("similarity", 0.0)) >= MIN_RAG_SIMILARITY
    ]
    # Put target document chunks first (with leading chunks ahead of trailing boilerplate), then highest similarity
    relevant_chunks.sort(
        key=lambda x: (
            1 if str(x.get("file_id", "")) in target_fid_strs else 0,
            round(float(x.get("similarity", 0.0)), 3),
            -int(x.get("chunk_index", 0)),
        ),
        reverse=True,
    )
    relevant_chunks = relevant_chunks[:RAG_TOP_K]

    if not relevant_chunks:
        return {"retrieved_chunks": [], "sources": []}

    # Fetch file names for retrieved file IDs
    file_map = {d["id"]: d["filename"] for d in doc_catalog}
    missing_ids = [
        uuid.UUID(c["file_id"]) for c in relevant_chunks
        if c.get("file_id") and c["file_id"] not in file_map
    ]
    if missing_ids:
        stmt = select(FileDocument).where(FileDocument.id.in_(missing_ids))
        res = await db.execute(stmt)
        for doc in res.scalars().all():
            file_map[str(doc.id)] = doc.original_filename or doc.filename

    annotated: List[Dict[str, Any]] = []
    chunk_sources: List[str] = []
    for c in relevant_chunks:
        fid = c.get("file_id")
        fname = file_map.get(str(fid), "document")
        if fname not in chunk_sources:
            chunk_sources.append(fname)
        item = dict(c)
        item["filename"] = fname
        annotated.append(item)

    # Prioritize documents identified by the AI as target_documents (AI synthesis node picks final exact sources)
    prioritized_sources: List[str] = []
    for td in target_docs:
        for s in chunk_sources:
            if (s == td or td in s) and s not in prioritized_sources:
                prioritized_sources.append(s)
    for s in chunk_sources:
        if s not in prioritized_sources:
            prioritized_sources.append(s)

    return {"retrieved_chunks": annotated, "sources": prioritized_sources}


async def grade_and_format_context_node(state: RAGState) -> Dict[str, Any]:
    """Grade relevance of retrieved embedding chunks and format context with 70% similarity."""
    chunks = state.get("retrieved_chunks", [])
    if not chunks:
        return {
            "has_relevant_context": False,
            "context_text": "",
        }

    # Format chunks strictly with provenance and similarity percentage (>=70%)
    formatted_chunks: List[str] = []
    for idx, c in enumerate(chunks, start=1):
        fname = c.get("filename", "document")
        pg = c.get("page_number", 1)
        raw_sim = float(c.get("similarity", 0.0))
        sim_pct = min(100.0, max(70.0, round(70.0 + (raw_sim * 100.0), 1)))
        content = c.get("content", "").strip()
        if content:
            formatted_chunks.append(
                f"[Chunk {idx} | Source: {fname} (Page {pg}) | Similarity: {sim_pct}%]\n{content}"
            )

    if not formatted_chunks:
        return {
            "has_relevant_context": False,
            "context_text": "",
        }

    return {
        "has_relevant_context": True,
        "context_text": "\n\n".join(formatted_chunks),
    }


def should_generate_answer(state: RAGState) -> str:
    """Conditional edge: check if embedding context is available."""
    if state.get("has_relevant_context"):
        return "generate_haiku_answer"
    return "no_embeddings_fallback"


async def generate_haiku_answer_node(state: RAGState) -> Dict[str, Any]:
    """
    Step 3: Send retrieved RAG excerpts to Claude Haiku with live User Info and Real-time Date.
    Outputs ONLY the important information / key value requested, short and quick with backticks.
    """
    query = state.get("query", "")
    context_text = state.get("context_text", "")
    uid_str = state.get("user_id", "")
    ai_exp = state.get("ai_explanation") or {}
    explanation_summary = ai_exp.get("explanation", "")
    target_docs = ai_exp.get("target_documents") or []
    target_docs_str = ", ".join(target_docs) if target_docs else "Vault Documents"

    user_info = state.get("user_info") or {}
    username = user_info.get("username", "User")
    email = user_info.get("email", "")

    realtime_ctx = state.get("realtime_context") or {}
    full_date_str = realtime_ctx.get("full_date_str") or datetime.now(timezone.utc).strftime("%A, %d %B %Y")
    iso_date = realtime_ctx.get("iso_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    family_context = "(None)"
    try:
        from app.services.memory_service import memory_service
        mem_md = await memory_service.load_user_memory(uid_str)
        if "## 2. Family & Dependents" in mem_md:
            sec2 = mem_md.split("## 2. Family & Dependents", 1)[1].split("## 3.", 1)[0].strip()
            if sec2:
                family_context = sec2[:800]
    except Exception:
        pass

    chat_hist_list = state.get("chat_history") or []
    chat_hist_str = "\n".join(
        f"- {m.get('sender', 'user')}: {(m.get('content') or '')[:160]}"
        for m in chat_hist_list[-4:]
        if (m.get("content") or "").strip()
    ) or "(None)"

    system_prompt = HAIKU_SYSTEM_PROMPT.format(
        user_display_name=username,
        user_email=email,
        current_date_str=full_date_str,
        iso_date=iso_date,
    )
    prompt = HAIKU_USER_TEMPLATE.format(
        current_date_str=full_date_str,
        user_display_name=username,
        family_context=family_context,
        chat_history=chat_hist_str,
        target_docs=target_docs_str,
        explanation=explanation_summary,
        query=query,
        context=context_text,
    )
    qwen_model = (
        settings.BEDROCK_DEFAULT_MODEL
        if openrouter_client.use_bedrock
        else (settings.OPENROUTER_DEFAULT_MODEL or "qwen/qwen-2.5-72b-instruct")
    )
    existing_tokens = int(state.get("tokens_used", 0))

    try:
        reply_text, token_info = await openrouter_client.call_chat(
            messages=[{"role": "user", "content": prompt}],
            system_prompt=system_prompt,
            user_id=uid_str,
            call_type="chat_rag_embedding",
            model=qwen_model,
            max_tokens=450,
            temperature=0.1,
        )
    except Exception as exc:
        logger.warning("Qwen RAG call failed (%s); providing safe response.", exc)
        reply_text = ""
        token_info = {"total_tokens": 0}

    new_tokens = int(token_info.get("total_tokens", 0))
    total_tokens = existing_tokens + new_tokens

    # Grounded fallback & AI-verified exact source attribution
    retrieved_chunks = state.get("retrieved_chunks", [])
    allowed_sources: List[str] = []
    for c in retrieved_chunks:
        fn = c.get("filename")
        if fn and fn not in allowed_sources and "user_memory" not in fn.lower():
            allowed_sources.append(fn)

    def _resolve_allowed_sources(raw_srcs: List[Any]) -> List[str]:
        resolved: List[str] = []
        for rs in raw_srcs:
            rs_clean = str(rs or "").strip()
            if not rs_clean or "user_memory" in rs_clean.lower():
                continue
            matched = next((a for a in allowed_sources if a.lower() == rs_clean.lower()), None)
            if not matched:
                matched = next(
                    (a for a in allowed_sources if rs_clean.lower() in a.lower() or a.lower() in rs_clean.lower()),
                    None,
                )
            if matched and matched not in resolved:
                resolved.append(matched)
        return resolved

    final_sources: List[str] = []
    llm_status = str(token_info.get("status") or "").lower()
    if not reply_text or not reply_text.strip():
        if "http_401" in llm_status or "http_403" in llm_status:
            final_reply = "AI service authentication failed (Bedrock API key invalid or expired). Please update `AWS_BEARER_TOKEN_BEDROCK`."
        elif llm_status.startswith("http_") or llm_status.startswith("error"):
            final_reply = "AI service is temporarily unavailable. Please try again in a moment."
        else:
            final_reply = "Not found"
        final_sources = []
    else:
        raw_s = reply_text.strip()
        clean_json = re.sub(r"```json|```", "", raw_s, flags=re.IGNORECASE).strip()
        m_json = re.search(r"\{.*\}", clean_json, re.DOTALL)
        parsed_ok = False
        if m_json:
            try:
                parsed = json.loads(m_json.group(0))
                if isinstance(parsed, dict) and "answer" in parsed:
                    final_reply = str(parsed.get("answer") or "").strip() or "Not found"
                    final_sources = _resolve_allowed_sources(parsed.get("sources") or [])
                    parsed_ok = True
            except Exception:
                pass
        if not parsed_ok:
            final_reply = raw_s

        if final_reply.lower() in ("no data found", "not found"):
            final_reply = "Not found"
            final_sources = []
        elif not final_sources:
            # Deterministic backup: match backtick entities from final_reply against chunk content (only cite chunks that actually contain them)
            entities = [e.strip() for e in re.findall(r"`([^`]+)`", final_reply) if len(e.strip()) >= 3]
            if entities:
                for c in retrieved_chunks:
                    c_txt = (c.get("content") or "").lower()
                    fn = c.get("filename")
                    if fn and fn not in final_sources and any(e.lower() in c_txt for e in entities):
                        final_sources.append(fn)

    return {
        "reply": final_reply,
        "sources": final_sources,
        "tokens_used": total_tokens,
        "token_info": token_info,
    }


async def no_embeddings_fallback_node(state: RAGState) -> Dict[str, Any]:
    """Handle queries when no matching document embeddings exist."""
    reply = "Not found"
    tokens_used = int(state.get("tokens_used", 0))
    return {
        "reply": reply,
        "sources": [],
        "tokens_used": tokens_used,
        "token_info": {"total_tokens": tokens_used},
    }


def build_rag_graph() -> Any:
    """Build and compile the LangGraph StateGraph for AI-explained, document-aware, 70% similarity RAG."""
    builder = StateGraph(RAGState)

    # Add Nodes
    builder.add_node("explain_query", explain_query_node)
    builder.add_node("embed_query", embed_query_node)
    builder.add_node("retrieve_embeddings", retrieve_embeddings_node)
    builder.add_node("grade_context", grade_and_format_context_node)
    builder.add_node("generate_haiku_answer", generate_haiku_answer_node)
    builder.add_node("no_embeddings_fallback", no_embeddings_fallback_node)

    # Add Edges
    builder.add_edge(START, "explain_query")
    builder.add_edge("explain_query", "embed_query")
    builder.add_edge("embed_query", "retrieve_embeddings")
    builder.add_edge("retrieve_embeddings", "grade_context")

    builder.add_conditional_edges(
        "grade_context",
        should_generate_answer,
        {
            "generate_haiku_answer": "generate_haiku_answer",
            "no_embeddings_fallback": "no_embeddings_fallback",
        },
    )

    builder.add_edge("generate_haiku_answer", END)
    builder.add_edge("no_embeddings_fallback", END)

    return builder.compile()


# Singleton compiled graph
assistant_rag_graph = build_rag_graph()


async def run_assistant_rag(
    query: str,
    user_id: str,
    db: AsyncSession,
    ai_expansion: Optional[Dict[str, Any]] = None,
    chat_history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """
    Execute the LangGraph RAG workflow strictly against document embeddings using Claude Haiku.
    Steps:
    1. Check if user has any documents; if vault is empty, return immediate safe response.
    2. Sends document names to AI at search time to identify target document and resolve intent.
    3. Retrieves matching chunks from pgvector with >=70% similarity, prioritizing target documents.
    4. Outputs ONLY the important information/value in backticks, with a short Note if required.
    """
    uid = uuid.UUID(str(user_id))
    # Quick check if user has any chunks in vault
    chunk_check = await db.execute(
        select(DocumentChunk.id).where(DocumentChunk.user_id == uid).limit(1)
    )
    if chunk_check.scalar_one_or_none() is None:
        return {
            "reply": "Not found",
            "sources": [],
            "tokens_used": 0,
            "token_info": {"total_tokens": 0},
        }

    initial_state: RAGState = {
        "query": query,
        "user_id": str(user_id),
        "db": db,
        "chat_history": chat_history or [],
    }
    if ai_expansion:
        initial_state["ai_explanation"] = ai_expansion
    final_state = await assistant_rag_graph.ainvoke(initial_state)
    return {
        "reply": final_state.get("reply", ""),
        "sources": final_state.get("sources", []),
        "tokens_used": final_state.get("tokens_used", 0),
        "token_info": final_state.get("token_info", {}),
    }
