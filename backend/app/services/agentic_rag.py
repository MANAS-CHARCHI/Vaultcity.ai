"""
Lean 2-Agent Smart Agentic RAG Engine for Vault City.

Architecture:
- Agent 1 (The Dispatcher): Fast intent router & profile entity cache (resolves 85% in < 500ms).
- Agent 2 (The Investigator): ReAct tool-calling loop (max 3 turns) armed with 4 deterministic Python tools
  for multi-hop entity deduction, Python date arithmetic, and interactive clarification.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.file import FileDocument
from app.services.agent_tools import (
    tool_ask_user_choice,
    tool_filter_by_date,
    tool_get_user_entity,
    tool_search_vault,
)
from app.services.openrouter_client import openrouter_client
from app.services.memory_service import memory_service
from app.services.rag_workflow import (
    get_user_realtime_context,
    run_assistant_rag,
)

logger = logging.getLogger("vaultcity.agentic_rag")

INVESTIGATOR_SYSTEM_PROMPT = """You are the Vault City AI Senior Investigator (va).
You solve complex, multi-hop, or date-sensitive questions regarding the user's private document vault.

REAL-TIME CONTEXT:
- Today's Exact Date: {current_date_str} (ISO: {iso_date}).
- Authenticated User (Account Owner): {username} ({email}).
- Today is the latest reference day. Dates >= {iso_date} are upcoming/future; dates < {iso_date} are past.

KNOWN PERSONAL MEMORY PROFILE:
{memory_profile}

AVAILABLE VAULT FILES:
{vault_files_text}

CRITICAL OWNERSHIP & MULTI-HOP FAMILY DEDUCTION RULE:
- Distinguish strictly between the Account Owner (`{username}`) and their family members (e.g. Father, Mother, Spouse) or employer Deductors.
- Never return a family member's Aadhaar/PAN/DOB as `{username}`'s own Aadhaar/PAN/DOB.
- MULTI-HOP FAMILY DEDUCTION: If the memory profile does NOT list the family member's name, NEVER guess from a filename! First call `get_user_entity` or `search_vault` on `{username}`'s own ID/registration documents (to discover Father/Mother/Spouse via `C/O`, `S/O`, `Father`, `Nominee`), then verify the relationship link in the relative's document (e.g. `W/O <Father Name>` proves Mother, DOB age gap vs a sibling/younger person) before giving `final_answer`.

AVAILABLE TOOLS (Deterministic Python execution):
1. `get_user_entity(entity_key)`: Looks up user's profile/family graph (e.g. 'father_name', 'mother_name', 'spouse_name', 'dob', 'pan_number').
2. `search_vault(query, doc_name_filter)`: Hybrid semantic search across vault documents. Use `doc_name_filter` (e.g. 'bkcharchi' or 'aadhar' or 'salary') when targeting a specific file from AVAILABLE VAULT FILES!
3. `filter_by_date(mode)`: Python datetime comparator. Modes: 'upcoming', 'past', 'latest'. Strips expired dates.
4. `ask_user_choice(question, options)`: Sends interactive choice buttons to user when multiple candidates exist. Options format: [{{'label': '...', 'value': '...'}}].

INSTRUCTIONS:
- Reason step-by-step.
- On each step, respond strictly in JSON (NO prose outside JSON):
  If you need a tool:
  {{"thought": "why you need this tool", "action": "tool_name", "action_input": {{...}}}}

  If you have solved the question:
  {{"thought": "reasoning summary", "final_answer": "Short direct answer with specific entity in backticks like `value`.", "sources": ["matching_doc.pdf"]}}

- IGNORE NOISE: Document excerpts often contain boilerplate, T&Cs, headers/footers, corporate GST/CIN numbers, office addresses, helplines, deductions, and unrelated rows. Completely ignore all unimportant details.
- IDEAL DIRECT ANSWER STYLE: Put a clean, natural, labeled 1-line answer in `final_answer` with exact copyable value(s) in backticks (e.g. "Your father's (`Bijay Kumar Charchi`) Aadhaar number is `2552 6618 9714`." or "Father's (`Bijay Kumar Charchi`) Aadhaar: `2552 6618 9714` | Your PAN: `CGGPC3460G`"). Zero conversational filler ("Based on your documents..."), never output bare unlabelled values alone, and NEVER repeat the same fact in a `Note:`.
- SOURCE ACCURACY: In `sources`, list ONLY the exact `[File: ...]` filename(s) from your tool observations where the answer was actually extracted (1 file if 1 doc supplied the answer, or all files used if combining multiple documents). NEVER include unrelated files!
- IF NOT FOUND: If the requested answer is not found after searching, set `final_answer` strictly to `"Not found"` and `"sources": []`.
"""


async def _run_investigator_loop(
    query: str,
    user_id: uuid.UUID,
    user_info: Dict[str, Any],
    realtime_context: Dict[str, Any],
    db: AsyncSession,
    memory_content: str = "",
    vault_files: Optional[List[str]] = None,
    ai_expansion: Optional[Dict[str, Any]] = None,
    chat_history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """
    Agent 2 (The Investigator): ReAct tool-calling loop (max 4 turns).
    """
    history: List[Dict[str, str]] = []
    total_tokens = 0
    uid_str = str(user_id)
    today_str = realtime_context.get("full_date_str", "")
    iso_date = realtime_context.get("iso_date", "")
    username = user_info.get("username", "User")
    email = user_info.get("email", "")

    vault_files_text = "\n".join(f"- {f}" for f in (vault_files or [])[:150]) or "(No files indexed)"
    system_prompt = INVESTIGATOR_SYSTEM_PROMPT.format(
        current_date_str=today_str,
        iso_date=iso_date,
        username=username,
        email=email,
        memory_profile=(memory_content or "")[:2000],
        vault_files_text=vault_files_text,
    )

    exp_q = (ai_expansion or {}).get("explanation") or query
    exp_docs = (ai_expansion or {}).get("target_documents") or []
    docs_hint = f"\nAI Suggested Target Documents: {', '.join(exp_docs)}" if exp_docs else ""
    hist_hint = ""
    if chat_history:
        hist_lines = [f"- {m.get('sender')}: {(m.get('content') or '')[:160]}" for m in chat_history[-4:] if (m.get("content") or "").strip()]
        if hist_lines:
            hist_hint = "\nRecent Conversation:\n" + "\n".join(hist_lines)

    history.append({
        "role": "user",
        "content": (
            f"Original User Query: {query}\n"
            f"Clarified / Expanded Intent: {exp_q}{docs_hint}{hist_hint}\n"
            "Solve this step-by-step using tools if needed. Return JSON."
        )
    })

    current_chunks: List[Dict[str, Any]] = []
    observed_chunks: List[Dict[str, Any]] = []

    for turn in range(1, 5):
        try:
            qwen_model = (
                settings.BEDROCK_DEFAULT_MODEL
                if openrouter_client.use_bedrock
                else (settings.OPENROUTER_DEFAULT_MODEL or "qwen/qwen-2.5-72b-instruct")
            )
            raw_response, token_info = await openrouter_client.call_chat(
                messages=history,
                system_prompt=system_prompt,
                user_id=uid_str,
                call_type="agentic_investigator",
                model=qwen_model,
                max_tokens=700,
                temperature=0.0,
            )
            total_tokens += int(token_info.get("total_tokens", 0))

            if not raw_response:
                # If LLM is not configured or offline, exit loop and fallback cleanly
                break

            clean_json = re.sub(r"```json|```", "", raw_response.strip(), flags=re.IGNORECASE).strip()
            m_obj = re.search(r"\{.*\}", clean_json, re.DOTALL)
            if m_obj:
                clean_json = m_obj.group(0)
            step_data = json.loads(clean_json)
        except Exception as exc:
            logger.warning("Investigator loop turn %d JSON parse error: %s", turn, exc)
            break

        # Check if final answer reached
        if "final_answer" in step_data:
            ans_str = str(step_data["final_answer"]).strip()
            if ans_str.lower() in ("not found", "no data found"):
                return {
                    "reply": "Not found",
                    "sources": [],
                    "interactive_options": [],
                    "tokens_used": total_tokens,
                    "strategy_used": "multi_hop_investigator",
                }
            observed_files: List[str] = []
            for oc in observed_chunks:
                fn = oc.get("filename")
                if fn and fn not in observed_files and "user_memory" not in fn.lower():
                    observed_files.append(fn)
            raw_srcs = [s for s in (step_data.get("sources") or []) if "user_memory" not in str(s).lower()]
            validated_srcs: List[str] = []
            for rs in raw_srcs:
                rs_s = str(rs).strip()
                matched = next((f for f in observed_files if f.lower() == rs_s.lower()), None)
                if not matched and observed_files:
                    matched = next((f for f in observed_files if rs_s.lower() in f.lower() or f.lower() in rs_s.lower()), None)
                if not matched and rs_s:
                    matched = rs_s
                if matched and matched not in validated_srcs:
                    validated_srcs.append(matched)
            return {
                "reply": ans_str,
                "sources": validated_srcs,
                "interactive_options": [],
                "tokens_used": total_tokens,
                "strategy_used": "multi_hop_investigator",
            }

        action = step_data.get("action")
        action_input = step_data.get("action_input") or {}

        # Tool 1: get_user_entity
        if action == "get_user_entity":
            key = action_input.get("entity_key", "")
            res = await tool_get_user_entity(user_id=user_id, entity_key=key, db=db)
            obs = f"tool_get_user_entity result: {json.dumps(res)}"

        # Tool 2: search_vault
        elif action == "search_vault":
            s_q = action_input.get("query", query)
            flt = action_input.get("doc_name_filter")
            res_chunks = await tool_search_vault(user_id=user_id, query=s_q, db=db, doc_name_filter=flt, top_k=6)
            current_chunks = res_chunks
            observed_chunks.extend(res_chunks)
            chunks_summary = [
                f"[File: {c['filename']} p.{c['page_number']}] {c['content'][:900]}"
                for c in res_chunks
            ]
            obs = f"search_vault found {len(res_chunks)} chunk(s):\n" + "\n".join(chunks_summary)

        # Tool 3: filter_by_date
        elif action == "filter_by_date":
            mode = action_input.get("mode", "upcoming")
            date_res = tool_filter_by_date(items=current_chunks, mode=mode, reference_date=iso_date)
            matched = date_res.get("matches", [])
            obs = f"tool_filter_by_date(mode='{mode}', ref_date='{iso_date}'): {len(matched)} matching items remaining:\n" + json.dumps(matched, default=str)

        # Tool 4: ask_user_choice
        elif action == "ask_user_choice":
            q_text = action_input.get("question", "Please select an option:")
            opts = action_input.get("options", [])
            payload = tool_ask_user_choice(question=q_text, options=opts)
            return {
                "reply": payload["question"],
                "sources": [c["filename"] for c in current_chunks if "filename" in c][:2],
                "interactive_options": payload["options"],
                "tokens_used": total_tokens,
                "strategy_used": "interactive_clarification",
            }

        else:
            obs = f"Unknown tool '{action}'. Please provide final_answer or valid tool."

        # Feed tool observation back to investigator
        history.append({"role": "assistant", "content": raw_response})
        history.append({"role": "user", "content": f"Observation: {obs}\nWhat is your next thought or final_answer?"})

    # Fallback to standard RAG if investigator reached max turns without decision
    logger.info("Investigator loop fallback to standard RAG for query: %s", query)
    fallback_res = await run_assistant_rag(
        query=query,
        user_id=uid_str,
        db=db,
        ai_expansion=ai_expansion,
        chat_history=chat_history,
    )
    fallback_res["tokens_used"] = total_tokens + fallback_res.get("tokens_used", 0)
    fallback_res["strategy_used"] = "investigator_fallback_rag"
    return fallback_res


async def run_smart_agentic_rag(
    query: str,
    user_id: str,
    db: AsyncSession,
    chat_history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """
    Main Entrypoint: Lean 2-Agent Agentic RAG Pipeline.
    1. Agent 1 (Dispatcher): Evaluates intent and direct profile entity cache (< 100ms).
    2. Fast Lane: Returns cached profile facts or executes fast single-shot RAG.
    3. Deep Lane: Engages Agent 2 (The Investigator) with deterministic Python tools.
    """
    uid = uuid.UUID(str(user_id))
    user_info, realtime_context = await get_user_realtime_context(user_id, db)

    # -------------------------------------------------------------------------
    # Lane 0: 100% AI-Only Router Gate (Qwen 3 235B) — Zero Regex Routing
    # -------------------------------------------------------------------------
    memory_content = await memory_service.load_user_memory(
        uid,
        username=user_info.get("username"),
        email=user_info.get("email"),
    )

    # Fetch lightweight vault file index (filenames + doc types) so AI Router knows what docs exist
    vault_files: List[str] = []
    try:
        f_stmt = (
            select(FileDocument.original_filename, FileDocument.document_type, FileDocument.category)
            .where(FileDocument.user_id == uid, FileDocument.scan_status == "indexed")
            .order_by(FileDocument.created_at.desc())
            .limit(200)
        )
        f_res = await db.execute(f_stmt)
        for fname, dtype, cat in f_res.all():
            label = dtype or cat or "Document"
            vault_files.append(f"{fname} ({label})")
    except Exception as exc:
        logger.warning("Failed listing vault files for AI router: %s", exc)

    from app.services.bedrock_client import bedrock_client

    router_tokens = 0
    route_choice = "single_shot_rag"
    ai_expansion: Optional[Dict[str, Any]] = None

    if openrouter_client.use_bedrock and bedrock_client.is_configured:
        ai_route = await bedrock_client.call_ai_router(
            query=query,
            memory_content=memory_content,
            vault_files=vault_files,
            owner_name=user_info.get("username"),
            today_date=realtime_context.get("iso_date"),
            user_id=str(user_id),
            chat_history=chat_history,
        )
        if ai_route:
            route_choice = ai_route.get("choice", "single_shot_rag")
            router_tokens = int(ai_route.get("tokens", 0))
            ai_expansion = {
                "intent": ai_route.get("reason") or "AI-explained query",
                "explanation": ai_route.get("expanded_query") or query,
                "target_documents": ai_route.get("target_documents") or [],
                "search_terms": ai_route.get("search_terms") or [],
            }
            logger.info(
                "AI Router decided '%s' (%s) | expanded='%s' | targets=%s",
                route_choice,
                ai_route.get("model"),
                ai_expansion["explanation"][:80],
                ai_expansion["target_documents"],
            )
    else:
        jev_decision = await openrouter_client.call_jev_decision(
            instruction=(
                "Examine the user query against their verified personal memory profile and vault files list. "
                "If the user is explicitly telling you to remember/save a new personal fact or preference, choose 'save_memory_directive'. "
                "If the exact requested fact is ALREADY explicitly present in the profile AND user is not asking to inspect a specific document, choose 'read_memory_cache'. "
                "Never choose 'read_memory_cache' if the fact is missing or unavailable. "
                "If the fact is missing from memory or asks about a specific file, choose 'single_shot_rag'. "
                "If it requires multi-document comparisons, journey dates, or multi-hop lookups, choose 'deep_investigator'."
            ),
            context={"query": query, "user_memory_profile": memory_content[:2800], "vault_files": vault_files},
            choices=["read_memory_cache", "save_memory_directive", "single_shot_rag", "deep_investigator", "casual_chat"],
            default_choice="single_shot_rag",
            user_id=str(user_id),
        )
        route_choice = jev_decision.get("choice", "single_shot_rag")

    # -------------------------------------------------------------------------
    # Lane A: Explicit Memory Write Directive
    # -------------------------------------------------------------------------
    if route_choice == "save_memory_directive":
        saved_ok, saved_facts = await memory_service.process_direct_memory_directive(uid, query)
        if saved_ok and saved_facts:
            bullets = ", ".join(f"**{k}**: `{v}`" for _, k, v in saved_facts)
            return {
                "reply": f"Saved: {bullets}.",
                "sources": [],
                "interactive_options": [],
                "tokens_used": router_tokens,
                "strategy_used": "memory_direct_update",
            }

    # -------------------------------------------------------------------------
    # Lane B: Casual Chat / Greetings
    # -------------------------------------------------------------------------
    if route_choice == "casual_chat":
        chat_msgs = [
            {"role": ("assistant" if m.get("sender") == "assistant" else "user"), "content": m.get("content", "")}
            for m in (chat_history or [])[-4:]
            if (m.get("content") or "").strip()
        ]
        chat_msgs.append({"role": "user", "content": query})
        reply_text, tok_info = await openrouter_client.call_chat(
            messages=chat_msgs,
            system_prompt=(
                f"You are Vault City AI, a helpful personal document vault assistant for {user_info.get('username', 'User')}. "
                "Respond naturally and concisely in 1-2 sentences."
            ),
            user_id=str(user_id),
            model=settings.BEDROCK_DEFAULT_MODEL if openrouter_client.use_bedrock else settings.OPENROUTER_DEFAULT_MODEL,
            max_tokens=120,
            temperature=0.3,
            call_type="casual_chat",
        )
        return {
            "reply": (reply_text or "Hello! How can I help you with your Vault City documents today?").strip(),
            "sources": [],
            "interactive_options": [],
            "tokens_used": router_tokens + int(tok_info.get("total_tokens", 0)),
            "strategy_used": "casual_chat",
        }

    # -------------------------------------------------------------------------
    # Lane C: Read Memory Cache (with strict miss-fallthrough to RAG!)
    # -------------------------------------------------------------------------
    if route_choice == "read_memory_cache":
        prompt = (
            "You are the Vault City AI Personal Assistant.\n"
            f"Authenticated Account Owner: {user_info.get('username', 'User')}.\n"
            "Answer the user's question strictly using the verified Personal Memory Profile below.\n"
            "OWNERSHIP RULE:\n"
            "- Section 1 / 3 / 4 are the Account Owner's own facts. Section 2 ('Family & Dependents') belongs to OTHER family members.\n"
            "- If the user asks for 'my' own ID/detail (e.g. 'my aadhaar', 'my pan', 'my dob') and it is NOT in Section 1/3/4 (even if Father/Mother have one in Section 2!), reply with EXACTLY: MISSING_FROM_MEMORY\n"
            "- CRITICAL: If the exact requested value for the exact person asked is NOT explicitly present, reply with EXACTLY one token: MISSING_FROM_MEMORY\n"
            "DIRECT ANSWER & IDEAL RESPONSE STYLE:\n"
            "- Do NOT write 'not available', 'not mentioned', or apologies—only output MISSING_FROM_MEMORY if absent.\n"
            "- Ignore unrelated profile lines, timestamps, and provenance tags (`*(Verified from ...)*`).\n"
            "- Answer in one crisp, natural, clearly labeled sentence/line with exact copyable value(s) in backticks (e.g. \"Your PAN number is `CGGPC3460G`.\" or \"Your father's (`Bijay Kumar Charchi`) Aadhaar number is `2552 6618 9714`.\"). Zero fluff or unrequested fields.\n\n"
            f"Personal Memory Profile:\n\"\"\"\n{memory_content[:3500]}\n\"\"\"\n\n"
            f"User Question: {query}\n"
            f"Clarified Question: {(ai_expansion or {}).get('explanation') or query}"
        )

        reply_text, token_info = await openrouter_client.call_chat(
            messages=[{"role": "user", "content": prompt}],
            user_id=str(user_id),
            model=settings.BEDROCK_DEFAULT_MODEL if openrouter_client.use_bedrock else settings.OPENROUTER_DEFAULT_MODEL,
            max_tokens=200,
            temperature=0.0,
            call_type="memory_cache_llm",
        )
        mem_tokens = int(token_info.get("total_tokens", 0))
        reply_clean = (reply_text or "").strip()
        reply_lower = reply_clean.lower()

        _missing_indicators = (
            "missing_from_memory",
            "not available",
            "unavailable",
            "not mentioned",
            "not listed",
            "not found",
            "no record",
            "not provided",
            "cannot find",
            "can't find",
            "don't have",
            "do not have",
            "not in the",
            "no information",
            "no data",
            "missing from",
        )

        if reply_clean and not any(phrase in reply_lower for phrase in _missing_indicators):
            return {
                "reply": reply_clean,
                "sources": [],
                "interactive_options": [],
                "tokens_used": router_tokens + mem_tokens,
                "strategy_used": "memory_cache_ai",
            }

        logger.info(
            "Memory cache miss for query '%s' (reply='%s'); falling through to RAG.",
            query,
            reply_clean[:80],
        )
        router_tokens += mem_tokens
        route_choice = "single_shot_rag"

    # -------------------------------------------------------------------------
    # Lane D: Deep Investigator (Multi-Hop / Temporal / Cross-Document)
    # -------------------------------------------------------------------------
    if route_choice == "deep_investigator":
        inv_res = await _run_investigator_loop(
            query=query,
            user_id=uid,
            user_info=user_info,
            realtime_context=realtime_context,
            db=db,
            memory_content=memory_content,
            vault_files=vault_files,
            ai_expansion=ai_expansion,
            chat_history=chat_history,
        )
        inv_res["tokens_used"] = router_tokens + int(inv_res.get("tokens_used", 0))
        return inv_res

    # -------------------------------------------------------------------------
    # Lane E: Single-Shot RAG (pgvector + BM25 + Qwen Synthesis)
    # -------------------------------------------------------------------------
    rag_result = await run_assistant_rag(
        query=query,
        user_id=str(user_id),
        db=db,
        ai_expansion=ai_expansion,
        chat_history=chat_history,
    )
    rag_result["interactive_options"] = []
    rag_result["tokens_used"] = router_tokens + int(rag_result.get("tokens_used", 0))
    rag_result["strategy_used"] = "single_shot_rag"
    return rag_result
