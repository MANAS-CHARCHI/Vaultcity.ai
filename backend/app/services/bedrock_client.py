"""
Amazon Bedrock Converse API Client (Bearer Token Authentication - Qwen Only).

Supports AWS_BEARER_TOKEN_BEDROCK against `bedrock-runtime.<region>.amazonaws.com`:
1. Unified Chat & RAG Synthesis: Qwen 3 Next 80B (`qwen.qwen3-next-80b-a3b`) & Qwen 3 32B (`qwen.qwen3-32b-v1:0`).
2. Sub-Second Typed Decision Router: Uses Qwen 3 32B (`qwen.qwen3-32b-v1:0`) for JSON routing.
3. Multimodal Vision OCR & Analysis: Qwen 3 VL 235B (`qwen.qwen3-vl-235b-a22b`) via Converse API.
4. Cascading Resilience: Cascades across Qwen models only (never calls Claude).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import weakref
from typing import Any, Dict, List, Optional, Tuple

import httpx
from app.core.config import settings

logger = logging.getLogger("vaultcity.bedrock")

_QWEN_BEDROCK_PREFIX = "qwen."


def _strip_thinking_tags(text: str) -> str:
    """Remove <think>...</think> reasoning traces emitted by reasoning models."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def _extract_converse_text(data: Dict[str, Any]) -> str:
    """Extract concatenated assistant text blocks from Bedrock Converse JSON response."""
    content_blocks = data.get("output", {}).get("message", {}).get("content", [])
    parts: List[str] = []
    for block in content_blocks:
        if isinstance(block, dict) and "text" in block and block["text"]:
            parts.append(str(block["text"]))
    return _strip_thinking_tags("\n".join(parts))


def _normalize_converse_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Convert OpenAI-style chat messages to strict Bedrock Converse format:
    - Only 'user' and 'assistant' roles in messages array
    - Must begin with 'user'
    - Consecutive messages of the same role are merged
    """
    normalized: List[Dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role", "user")).lower()
        if role not in ("user", "assistant"):
            role = "user"
        raw_content = msg.get("content", "")
        if isinstance(raw_content, list):
            text_val = "\n".join(
                str(item.get("text", item)) if isinstance(item, dict) else str(item)
                for item in raw_content
            ).strip()
        else:
            text_val = str(raw_content or "").strip()

        if not text_val:
            continue

        if not normalized and role == "assistant":
            normalized.append({"role": "user", "content": [{"text": "Context continuation:"}]})

        if normalized and normalized[-1]["role"] == role:
            normalized[-1]["content"].append({"text": text_val})
        else:
            normalized.append({"role": role, "content": [{"text": text_val}]})

    if not normalized:
        normalized.append({"role": "user", "content": [{"text": "Hello"}]})
    return normalized


class BedrockClient:
    """Async HTTP client for Amazon Bedrock Converse API using Bearer Token authentication."""

    def __init__(self):
        self._loop_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
            weakref.WeakKeyDictionary()
        )

    def _get_http_client(self, timeout_sec: float = 45.0) -> httpx.AsyncClient:
        """Return a persistent keep-alive AsyncClient bound to the active event loop."""
        loop = asyncio.get_running_loop()
        client = self._loop_clients.get(loop)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                timeout=timeout_sec,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=120.0),
            )
            self._loop_clients[loop] = client
        return client

    @property
    def bearer_token(self) -> str:
        tok = (settings.AWS_BEARER_TOKEN_BEDROCK or os.environ.get("AWS_BEARER_TOKEN_BEDROCK") or "").strip()
        return tok

    @property
    def region(self) -> str:
        return (settings.AWS_BEDROCK_REGION or os.environ.get("AWS_DEFAULT_REGION") or "ap-southeast-2").strip()

    @property
    def base_url(self) -> str:
        return f"https://bedrock-runtime.{self.region}.amazonaws.com"

    @property
    def is_configured(self) -> bool:
        return bool(self.bearer_token)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.bearer_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _resolve_model_cascade(self, requested_model: Optional[str], call_type: str = "chat") -> List[str]:
        """Resolve a requested model name or tier into active Bedrock Qwen 235B first (never Claude)."""
        default_heavy = settings.BEDROCK_DEFAULT_MODEL or "qwen.qwen3-235b-a22b-2507-v1:0"
        backup_heavy = getattr(settings, "BEDROCK_BACKUP_MODEL", None) or "qwen.qwen3-next-80b-a3b"
        default_fast = settings.BEDROCK_FAST_MODEL or "qwen.qwen3-32b-v1:0"

        if requested_model:
            req = requested_model.strip()
            if req.startswith(_QWEN_BEDROCK_PREFIX):
                # Upgrade explicit 32b requests to 235B flagship for unified high-accuracy Qwen 235B chat
                primary = default_heavy if req == "qwen.qwen3-32b-v1:0" else req
                cascade = [primary]
                for m in (default_heavy, backup_heavy, default_fast):
                    if m not in cascade:
                        cascade.append(m)
                return cascade

        # All chat, RAG synthesis, memory cache, router, query explanation, and OCR text calls use Qwen 3 235B first
        cascade: List[str] = []
        for m in (default_heavy, backup_heavy, default_fast):
            if m and m not in cascade:
                cascade.append(m)
        return cascade

    def _record_metrics(
        self,
        *,
        user_id: Optional[str],
        model: str,
        call_type: str,
        input_tokens: int,
        output_tokens: int,
        duration_ms: float,
        status: str,
        prompt_preview: str,
        response_preview: str,
        error_message: Optional[str] = None,
    ) -> None:
        """Persist token usage into token_usage.db if claude_tracker is available."""
        try:
            from app.services.claude_tracker import log_and_record_claude_call

            log_and_record_claude_call(
                user_id=user_id,
                model=f"bedrock:{model}",
                call_type=call_type,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                duration_ms=duration_ms,
                status=status,
                prompt=prompt_preview,
                response=response_preview,
                error_message=error_message,
            )
        except Exception as exc:
            logger.debug("Token tracker log skipped: %s", exc)

    async def call_chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        max_tokens: int = 1000,
        temperature: float = 0.2,
        user_id: Optional[str] = None,
        call_type: str = "chat",
        timeout_sec: float = 45.0,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Invoke Amazon Bedrock Converse API with cascading model fallback.
        Returns (reply_text, token_info_dict).
        """
        candidate_models = self._resolve_model_cascade(model, call_type=call_type)

        if not self.is_configured:
            logger.info("AWS_BEARER_TOKEN_BEDROCK not set; using local fallback for %s.", call_type)
            return "", {"status": "no_api_key", "total_tokens": 0, "model": candidate_models[0]}

        converse_messages = _normalize_converse_messages(messages)
        prompt_preview = converse_messages[-1]["content"][0].get("text", "")[:1000]

        t0 = time.perf_counter()
        token_info: Dict[str, Any] = {
            "model": candidate_models[0],
            "provider": "bedrock",
            "region": self.region,
            "call_type": call_type,
            "user_id": user_id,
            "status": "pending",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "duration_ms": 0.0,
        }

        payload_base: Dict[str, Any] = {
            "messages": converse_messages,
            "inferenceConfig": {
                "maxTokens": max(1, int(max_tokens)),
                "temperature": float(temperature),
            },
        }
        if system_prompt and system_prompt.strip():
            payload_base["system"] = [{"text": system_prompt.strip()}]

        try:
            client = self._get_http_client(timeout_sec)
            for cand_model in candidate_models:
                url = f"{self.base_url}/model/{cand_model}/converse"
                try:
                    resp = await client.post(url, headers=self._headers(), json=payload_base, timeout=timeout_sec)
                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    token_info["duration_ms"] = round(duration_ms, 1)

                    if resp.status_code == 200:
                        data = resp.json()
                        reply_text = _extract_converse_text(data)
                        usage = data.get("usage", {})
                        in_tok = int(usage.get("inputTokens", 0))
                        out_tok = int(usage.get("outputTokens", 0))
                        tot_tok = int(usage.get("totalTokens", in_tok + out_tok))

                        token_info["model"] = cand_model
                        token_info["input_tokens"] = in_tok
                        token_info["output_tokens"] = out_tok
                        token_info["total_tokens"] = tot_tok
                        token_info["status"] = "success"

                        logger.info(
                            "Bedrock Converse succeeded (%s, region=%s, type=%s, tokens=%d, %.1fms).",
                            cand_model,
                            self.region,
                            call_type,
                            tot_tok,
                            duration_ms,
                        )
                        self._record_metrics(
                            user_id=user_id,
                            model=cand_model,
                            call_type=call_type,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            duration_ms=duration_ms,
                            status="success",
                            prompt_preview=prompt_preview,
                            response_preview=reply_text,
                        )
                        return reply_text, token_info

                    elif resp.status_code in (429, 500, 502, 503, 504):
                        logger.warning(
                            "Bedrock model %s transient/throttled HTTP %d; cascading...",
                            cand_model,
                            resp.status_code,
                        )
                        token_info["status"] = f"http_{resp.status_code}_cascading"
                        continue
                    else:
                        logger.warning(
                            "Bedrock model %s failed HTTP %d: %s",
                            cand_model,
                            resp.status_code,
                            resp.text[:250],
                        )
                        token_info["status"] = f"http_{resp.status_code}"
                        if resp.status_code in (401, 403):
                            break
                        continue
                except httpx.TimeoutException:
                    logger.warning("Bedrock model %s timed out after %ss; cascading...", cand_model, timeout_sec)
                    continue
                except Exception as model_exc:
                    logger.warning("Bedrock exception on %s: %s; cascading...", cand_model, model_exc)
                    continue

            return "", token_info
        except Exception as exc:
            token_info["status"] = f"error: {exc}"
            logger.warning("Bedrock client exception during %s: %s", call_type, exc)
            return "", token_info

    def _get_router_model(self) -> str:
        """Always use Qwen 3 235B Instruct (22B active MoE) for high-accuracy routing decisions."""
        configured = (settings.BEDROCK_ROUTER_MODEL or "").strip()
        if not configured or configured == "qwen.qwen3-32b-v1:0" or not configured.startswith(_QWEN_BEDROCK_PREFIX):
            return "qwen.qwen3-235b-a22b-2507-v1:0"
        return configured

    async def call_ai_router(
        self,
        *,
        query: str,
        memory_content: str,
        vault_files: Optional[List[str]] = None,
        owner_name: Optional[str] = None,
        today_date: Optional[str] = None,
        user_id: Optional[str] = None,
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Pure AI-only Router + Question Explainer Gate using Qwen 3 235B A22B Instruct on Amazon Bedrock.
        In ONE fast call, decides the execution route AND expands/clarifies the user's raw question
        (fixing typos, resolving 'my'/'my father' pronouns, and picking target vault documents) so downstream
        RAG, Investigator, and Memory synthesis answer accurately.
        """
        if not self.is_configured:
            return None

        router_model = self._get_router_model()
        files_text = ", ".join(vault_files[:150]) if vault_files else "(No indexed files yet)"
        compact_mem = (memory_content or "")[:2800]
        owner_label = (owner_name or "Account Owner").strip()
        date_label = (today_date or "").strip()
        history_block = ""
        if chat_history:
            hist_lines = [
                f"- {m.get('sender', 'user')}: {(m.get('content') or '')[:160]}"
                for m in chat_history[-4:]
                if (m.get("content") or "").strip()
            ]
            if hist_lines:
                history_block = "Recent Conversation Context:\n" + "\n".join(hist_lines) + "\n\n"

        prompt = (
            "You are the Vault City AI Router & Query Explainer Gate.\n"
            "Do TWO tasks in one JSON response (do NOT answer the user's question):\n"
            "TASK A — ROUTE (`choice`): Pick the single best route:\n"
            "1. 'read_memory_cache': Use ONLY when BOTH conditions are true:\n"
            "   (a) The exact requested value for the EXACT person asked is EXPLICITLY written in Personal Memory Profile below:\n"
            "       - When user asks for 'my' own fact ('my aadhaar', 'my pan', 'my dob'), it MUST exist in Section 1 ('## 1. Identity & Government Records') or Section 3/4. Facts under Section 2 ('## 2. Family & Dependents') belong to OTHER people—NEVER treat them as 'my' own ID!\n"
            "       - When user asks for a family member's fact ('my father's aadhaar'), that exact family member's fact must be explicitly written in Section 2.\n"
            "   (b) The user is NOT asking to inspect/check a specific vault file (e.g. 'check my aadhaar card', 'look at my salary slip').\n"
            "   NEVER choose 'read_memory_cache' if the fact is missing from the matching person's section!\n"
            "2. 'single_shot_rag': The requested fact for the exact person asked is NOT in Personal Memory Profile, OR the user asks about a specific document, ID card, bill, or salary slip.\n"
            "3. 'deep_investigator': Multi-hop questions (e.g. asking for a family member's ID like 'father's aadhaar' or 'mother's pan' when not already explicitly listed under that family member in Personal Memory Profile), multi-document comparisons (compare/vs/between), or date/timeline queries (upcoming/latest/past ticket/PNR/flight/train).\n"
            "4. 'save_memory_directive': User explicitly asks to remember, save, note, or update a personal fact or preference.\n"
            "5. 'casual_chat': Pure greeting or thanks requiring neither memory nor document search.\n\n"
            "TASK B — EXPLAIN & EXPAND FOR AI SEARCH (`expanded_query`, `target_documents`, `search_terms`):\n"
            f"- Account Owner: `{owner_label}`" + (f" | Today's Date: `{date_label}`" if date_label else "") + "\n"
            "- Rewrite the raw user message into `expanded_query` as a direct, focused lookup instruction asking ONLY for the exact requested fact/answer (ignore unimportant background or unrequested fields), fix spelling typos (e.g. 'aadhara' -> 'Aadhaar', 'salry' -> 'salary'), and clarify temporal words ('upcoming', 'latest').\n"
            "- PRONOUN / FAMILY RULE: Replace 'my' with the Account Owner name. For 'my father'/'my mother'/'my spouse', ONLY insert a specific name if that relationship is EXPLICITLY stated in Personal Memory Profile above; NEVER guess a person's name from filenames! If unknown, keep the relationship generic (e.g. 'Identify Manas Charchi's mother and retrieve her Aadhaar number') and list all candidate family files in `target_documents`.\n"
            "- Select up to 3 exact matching filenames from Vault Documents Available for `target_documents` (or [] if none match).\n"
            "- Provide 3-6 clean, typo-free `search_terms` for vector + keyword search.\n\n"
            f"Vault Documents Available:\n{files_text}\n\n"
            f"Personal Memory Profile (user_memory.md):\n\"\"\"\n{compact_mem}\n\"\"\"\n\n"
            f"{history_block}"
            f"User Message: {query}\n"
            "Return strictly compact single-line JSON with keys in THIS EXACT ORDER (reason BEFORE choice!) and NO markdown fences:\n"
            '{"reason": "<1-sentence check of memory profile & vault docs>", "expanded_query": "...", "target_documents": ["..."], "search_terms": ["..."], "choice": "read_memory_cache|single_shot_rag|deep_investigator|save_memory_directive|casual_chat"}'
        )

        reply_text, token_info = await self.call_chat(
            messages=[{"role": "user", "content": prompt}],
            model=router_model,
            max_tokens=320,
            temperature=0.0,
            user_id=user_id,
            call_type="bedrock_router_decision",
            timeout_sec=12.0,
        )

        valid_choices = {
            "read_memory_cache",
            "single_shot_rag",
            "deep_investigator",
            "save_memory_directive",
            "casual_chat",
        }
        if reply_text and token_info.get("status") == "success":
            try:
                clean = re.sub(r"```json|```", "", reply_text).strip()
                match = re.search(r"\{.*\}", clean, re.DOTALL)
                if match:
                    clean = match.group(0)
                parsed = json.loads(clean)
                choice = parsed.get("choice")
                if choice in valid_choices:
                    raw_targets = parsed.get("target_documents") or []
                    raw_terms = parsed.get("search_terms") or []
                    return {
                        "choice": choice,
                        "expanded_query": str(parsed.get("expanded_query") or query).strip(),
                        "target_documents": [str(t).strip() for t in raw_targets if str(t).strip()][:5],
                        "search_terms": [str(s).strip() for s in raw_terms if str(s).strip()][:8],
                        "reason": str(parsed.get("reason") or "").strip(),
                        "tokens": int(token_info.get("total_tokens", 0)),
                        "model": token_info.get("model", router_model),
                    }
            except Exception as exc:
                logger.warning("Bedrock call_ai_router JSON parse failed (%s); falling back.", exc)
        return None

    async def call_decision(
        self,
        *,
        instruction: str,
        context: Dict[str, Any],
        choices: List[str],
        default_choice: str,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Sub-second typed JSON routing decision using Qwen 3 235B Instruct (22B active MoE) on Bedrock.
        Returns {"choice": str, "confidence": float, "engine": "bedrock:qwen..."} or None if unavailable.
        """
        if not self.is_configured or not choices:
            return None

        router_model = self._get_router_model()
        prompt = (
            f"INSTRUCTION: {instruction}\n"
            f"CONTEXT: {json.dumps(context, ensure_ascii=False)}\n"
            f"CHOICES: {json.dumps(choices)}\n"
            "Return valid JSON strictly with keys 'choice' (must be exactly one of the CHOICES) and 'confidence' (0.0-1.0)."
        )

        reply_text, token_info = await self.call_chat(
            messages=[{"role": "user", "content": prompt}],
            model=router_model,
            max_tokens=120,
            temperature=0.0,
            user_id=user_id,
            call_type="bedrock_router_decision",
            timeout_sec=12.0,
        )

        if reply_text and token_info.get("status") == "success":
            try:
                clean = re.sub(r"```json|```", "", reply_text).strip()
                match = re.search(r"\{.*\}", clean, re.DOTALL)
                if match:
                    clean = match.group(0)
                parsed = json.loads(clean)
                choice = parsed.get("choice")
                if choice in choices:
                    return {
                        "choice": choice,
                        "confidence": float(parsed.get("confidence", 0.95)),
                        "engine": f"bedrock:{token_info.get('model', router_model)}",
                    }
            except Exception as exc:
                logger.warning("Bedrock decision JSON parse failed (%s); falling back.", exc)

        return None

    async def call_memory_or_route(
        self,
        *,
        query: str,
        memory_content: str,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Backward-compatible wrapper delegating to pure AI Router (`call_ai_router`).
        """
        res = await self.call_ai_router(
            query=query,
            memory_content=memory_content,
            user_id=user_id,
        )
        if res:
            res["reply"] = ""
        return res

    async def call_vision(
        self,
        image_bytes: bytes,
        image_format: str,
        prompt: str,
        *,
        model: Optional[str] = None,
        max_tokens: int = 800,
        user_id: Optional[str] = None,
        timeout_sec: float = 40.0,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Invoke Qwen Multimodal Vision model (`qwen.qwen3-vl-235b-a22b`) via Amazon Bedrock Converse API.
        Accepts raw image bytes + format ('jpeg', 'png', 'webp', 'gif'). Never calls Claude.
        """
        if not self.is_configured:
            return "", {"status": "no_api_key", "total_tokens": 0}

        fmt = image_format.lower().strip()
        if fmt == "jpg":
            fmt = "jpeg"
        if fmt not in ("jpeg", "png", "webp", "gif"):
            fmt = "jpeg"

        primary_vis = model if (model and model.startswith(_QWEN_BEDROCK_PREFIX)) else (settings.BEDROCK_VISION_MODEL or "qwen.qwen3-vl-235b-a22b")
        vision_models = [primary_vis]
        if "qwen.qwen3-vl-235b-a22b" not in vision_models:
            vision_models.append("qwen.qwen3-vl-235b-a22b")

        b64_bytes = base64.b64encode(image_bytes).decode("ascii")
        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "image": {
                                "format": fmt,
                                "source": {"bytes": b64_bytes},
                            }
                        },
                        {"text": prompt},
                    ],
                }
            ],
            "inferenceConfig": {
                "maxTokens": int(max_tokens),
                "temperature": 0.1,
            },
        }

        t0 = time.perf_counter()
        token_info: Dict[str, Any] = {
            "model": vision_models[0],
            "provider": "bedrock_vision",
            "region": self.region,
            "status": "pending",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "duration_ms": 0.0,
        }

        try:
            client = self._get_http_client(timeout_sec)
            for cand_model in vision_models:
                url = f"{self.base_url}/model/{cand_model}/converse"
                try:
                    resp = await client.post(url, headers=self._headers(), json=payload, timeout=timeout_sec)
                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    token_info["duration_ms"] = round(duration_ms, 1)

                    if resp.status_code == 200:
                        data = resp.json()
                        reply_text = _extract_converse_text(data)
                        usage = data.get("usage", {})
                        in_tok = int(usage.get("inputTokens", 0))
                        out_tok = int(usage.get("outputTokens", 0))
                        tot_tok = int(usage.get("totalTokens", in_tok + out_tok))

                        token_info["model"] = cand_model
                        token_info["input_tokens"] = in_tok
                        token_info["output_tokens"] = out_tok
                        token_info["total_tokens"] = tot_tok
                        token_info["status"] = "success"

                        logger.info(
                            "Bedrock Vision succeeded (%s, region=%s, tokens=%d, %.1fms).",
                            cand_model,
                            self.region,
                            tot_tok,
                            duration_ms,
                        )
                        self._record_metrics(
                            user_id=user_id,
                            model=cand_model,
                            call_type="vision_ocr",
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            duration_ms=duration_ms,
                            status="success",
                            prompt_preview=f"[Image:{fmt}] {prompt[:400]}",
                            response_preview=reply_text,
                        )
                        return reply_text, token_info
                    else:
                        logger.warning(
                            "Bedrock Vision model %s HTTP %d: %s; cascading...",
                            cand_model,
                            resp.status_code,
                            resp.text[:200],
                        )
                        token_info["status"] = f"http_{resp.status_code}"
                        continue
                except Exception as vis_exc:
                    logger.warning("Bedrock Vision error on %s: %s; cascading...", cand_model, vis_exc)
                    continue

            return "", token_info
        except Exception as exc:
            token_info["status"] = f"error: {exc}"
            logger.warning("Bedrock Vision client exception: %s", exc)
            return "", token_info


bedrock_client = BedrockClient()
