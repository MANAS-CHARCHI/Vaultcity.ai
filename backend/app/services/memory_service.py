"""
User Profile & Dynamic Knowledge Memory Service (user_memory.md).

Architecture:
1. Primary Source of Truth: Stored securely in MinIO/R2 at:
   `s3://vault-secured/vault/{user_id}/profile/user_memory.md`
2. Level-1 Performance Cache: Hot-cached in Redis at:
   `vault:memory:{user_id}` (1 millisecond retrieval latency).
3. Dual Population Paths:
   - Ingestion-Time Profile Intelligence Agent: scans every uploaded document and
     populates verified facts into `user_memory.md` before the user opens chat.
   - Post-Chat Asynchronous Distillation + Direct Memory Directives: extracts newly
     confirmed Q&A facts or explicit "remember that..." user statements cleanly.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from app.core.config import settings
from app.core.redis import get_text_cache, set_text_cache
from app.services.s3_service import s3_service
from app.services.openrouter_client import openrouter_client

logger = logging.getLogger("vaultcity.memory")

_MEMORY_KEY_PREFIX = "vault:memory:"
_DEFAULT_TTL_SECONDS = 3600 * 24  # 24 hours in Redis
_local_memory_cache: Dict[str, str] = {}

SECTION_MAP = {
    "1": "1. Identity & Government Records",
    "2": "2. Family & Dependents",
    "3": "3. Financial & Accounts",
    "4": "4. Utilities, Travel & Bookings",
    "5": "5. Notes & Key Highlights",
}


def _get_s3_key(user_id: str | uuid.UUID) -> str:
    return f"vault/{str(user_id)}/profile/user_memory.md"


def _get_redis_key(user_id: str | uuid.UUID) -> str:
    return f"{_MEMORY_KEY_PREFIX}{str(user_id)}"


def _extract_json_payload(raw_text: str) -> Optional[Dict[str, Any]]:
    """Safely parse JSON object returned by Qwen, rescuing complete items if output is truncated."""
    if not raw_text:
        return None
    clean = re.sub(r"```json|```", "", raw_text).strip()
    try:
        parsed = json.loads(clean)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        match = re.search(r"\{.*\}", clean, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                pass
    # Rescue complete {"section": ..., "key": ..., "value": ...} objects if JSON was truncated mid-stream
    item_matches = re.findall(
        r'\{\s*"section"\s*:\s*"([^"]+)"\s*,\s*"key"\s*:\s*"([^"]+)"\s*,\s*"value"\s*:\s*"([^"]+)"(?:\s*,\s*"required"\s*:\s*(true|false))?\s*\}',
        clean,
        flags=re.IGNORECASE,
    )
    if item_matches:
        rescued = [
            {"section": s, "key": k, "value": v, "required": (req.lower() != "false" if req else True)}
            for s, k, v, req in item_matches
            if not req or req.lower() != "false"
        ]
        if rescued:
            return {
                "found": True,
                "has_info": True,
                "memory_required": True,
                "required_for_memory": True,
                "facts": rescued,
            }
    return None


_CANONICAL_KEY_ALIASES = {
    "pan": "PAN Number",
    "pan card": "PAN Number",
    "employee pan": "PAN Number",
    "deductee pan": "PAN Number",
    "permanent account number": "PAN Number",
    "aadhaar": "Aadhaar Number",
    "aadhar": "Aadhaar Number",
    "dob": "Date of Birth",
    "birth date": "Date of Birth",
    "ifsc": "IFSC Code",
    "father's name": "Father / Guardian",
    "father name": "Father / Guardian",
    "father": "Father / Guardian",
}


def _build_initial_memory_template(
    user_id: str | uuid.UUID,
    username: Optional[str] = None,
    email: Optional[str] = None,
) -> str:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"""# Personal Memory Vault
- **User ID:** `{str(user_id)}`
- **Last Updated:** {now_iso}

## 1. Identity & Government Records
*(No verified identity records saved yet)*

## 2. Family & Dependents
*(No family details recorded yet)*

## 3. Financial & Accounts
*(No financial accounts recorded yet)*

## 4. Utilities, Travel & Bookings
*(No utility records saved yet)*

## 5. Notes & Key Highlights
*(No personal notes recorded yet)*
"""


def _refresh_last_updated_header(content: str) -> str:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if re.search(r"^- \*\*Last Updated:\*\* .*", content, flags=re.MULTILINE):
        return re.sub(
            r"^- \*\*Last Updated:\*\* .*",
            f"- **Last Updated:** {now_iso}",
            content,
            count=1,
            flags=re.MULTILINE,
        )
    return content


_INVALID_VALUE_SUBSTRINGS = (
    "not specified",
    "not found",
    "not mentioned",
    "not provided",
    "not available",
    "not explicitly",
    "unavailable",
    "missing",
    "unknown",
    "cheque",
)


_TRANSIENT_OR_UNIMPORTANT_KEYS = {
    "age",
    "active travel summary",
    "recent pnr booking",
    "pnr",
    "pnr number",
    "train number",
    "flight number",
    "seat number",
    "booking id",
    "transaction id",
    "order id",
    "invoice number",
    "consumer id",
    "meter id",
    "bill amount",
    "net pay",
    "gross pay",
    "ctc",
    "salary",
    "pf deduction",
    "tds",
    "valid up to",
    "expiry date",
    "aadhaar number holder",
    "pan holder",
}


def _is_valid_fact(key: str, val: str) -> bool:
    """Validate extracted memory facts to reject placeholder prose, transient clutter, and malformed IDs."""
    k_low = key.lower().strip()
    v_low = val.lower().strip()
    if not k_low or not v_low:
        return False
    if k_low in _TRANSIENT_OR_UNIMPORTANT_KEYS:
        return False
    if v_low in ("none", "null", "n/a", "-", "--", "na"):
        return False
    if k_low == v_low:
        return False
    if any(bad in v_low for bad in _INVALID_VALUE_SUBSTRINGS):
        return False
    if k_low in ("github", "linkedin") and "http" not in v_low and "/" not in v_low:
        return False
    if k_low == "ifsc code":
        if not re.match(r"^[A-Z]{4}0[A-Z0-9]{6}$", val.strip().upper()):
            return False
    if k_low in ("pan number", "father's pan", "mother's pan"):
        if not re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", val.strip().upper()):
            return False
    if k_low in ("aadhaar number", "mother's aadhaar", "father's aadhaar"):
        digits = re.sub(r"\s+", "", val.strip())
        if not re.match(r"^\d{12}$", digits):
            return False
    return True


def _upsert_facts_into_markdown(
    current_md: str,
    facts: List[Tuple[str, str, str]],
    provenance: str,
) -> str:
    """
    Merge (section, key, value) tuples cleanly into the markdown document.
    Deduplicates by key (case-insensitive), validates values, and removes empty placeholder lines.
    """
    updated_md = current_md
    seen_keys: set[str] = set()

    # Collect family-owned ID values already recorded in Section 2 so they never leak into Section 1
    sec2_values_norm: set[str] = set()
    if "## 2. Family & Dependents" in current_md:
        sec2_slice = current_md.split("## 2. Family & Dependents", 1)[1].split("## 3.", 1)[0]
        for raw_val_in_sec2 in re.findall(r"`([^`]+)`", sec2_slice):
            norm = re.sub(r"\s+", "", raw_val_in_sec2).upper()
            if len(norm) >= 8:
                sec2_values_norm.add(norm)

    for section, raw_key, raw_val in facts:
        key = str(raw_key or "").strip().strip("*:")
        key = _CANONICAL_KEY_ALIASES.get(key.lower(), key)
        val = str(raw_val or "").strip().strip("`")
        if not _is_valid_fact(key, val):
            continue
        val_norm = re.sub(r"\s+", "", val).upper()
        if section == SECTION_MAP["1"] and val_norm in sec2_values_norm:
            logger.warning("Blocked family ID '%s' from leaking into Section 1 (%s).", val, key)
            continue
        if key.lower() in seen_keys:
            continue
        seen_keys.add(key.lower())

        new_bullet = f"- **{key}:** `{val}` *({provenance})*"
        key_pattern = rf"^- \*\*{re.escape(key)}:\*\* .*$"

        if re.search(key_pattern, updated_md, flags=re.MULTILINE | re.IGNORECASE):
            updated_md = re.sub(
                key_pattern,
                new_bullet,
                updated_md,
                count=1,
                flags=re.MULTILINE | re.IGNORECASE,
            )
        else:
            sec_header = f"## {section}"
            if sec_header in updated_md:
                parts = updated_md.split(sec_header, 1)
                updated_md = f"{parts[0]}{sec_header}\n{new_bullet}{parts[1]}"
            else:
                updated_md = updated_md.rstrip() + f"\n\n## {section}\n{new_bullet}\n"

    # Remove placeholder lines in sections that now have facts
    for sec in SECTION_MAP.values():
        sec_header = f"## {sec}"
        if sec_header in updated_md:
            idx = updated_md.index(sec_header)
            next_idx = updated_md.find("\n## ", idx + len(sec_header))
            sec_slice = updated_md[idx:next_idx] if next_idx != -1 else updated_md[idx:]
            if "\n- **" in sec_slice:
                cleaned_slice = re.sub(r"\n?\*\(No [^\)]+\)\*\n?", "\n", sec_slice)
                updated_md = (
                    updated_md[:idx] + cleaned_slice + (updated_md[next_idx:] if next_idx != -1 else "")
                )

    return _refresh_last_updated_header(updated_md)


def parse_memory_summary(content: str) -> Dict[str, Any]:
    """Extract section counts, fact count, and last_updated timestamp from user_memory.md."""
    last_updated = ""
    sections: List[Dict[str, Any]] = []
    current_sec: Optional[Dict[str, Any]] = None
    total_facts = 0

    for line in (content or "").splitlines():
        s = line.strip()
        if s.startswith("- **Last Updated:**"):
            last_updated = s.replace("- **Last Updated:**", "").strip()
        elif s.startswith("## "):
            current_sec = {"title": s[3:].strip(), "items": []}
            sections.append(current_sec)
        elif s.startswith("- **") and current_sec is not None:
            current_sec["items"].append(s[2:].strip())
            total_facts += 1

    return {
        "fact_count": total_facts,
        "last_updated": last_updated,
        "sections": sections,
    }


class UserMemoryService:
    """Manages the lifecycle of user_memory.md across Redis and MinIO."""

    def _get_memory_model(self) -> str:
        """Select the strongest Qwen model (Qwen 3 235B Instruct on Bedrock) for building accurate memory."""
        if openrouter_client.use_bedrock:
            return settings.BEDROCK_DEFAULT_MODEL or "qwen.qwen3-235b-a22b-2507-v1:0"
        return settings.OPENROUTER_DEFAULT_MODEL or "qwen/qwen-2.5-72b-instruct"

    async def load_user_memory(
        self,
        user_id: str | uuid.UUID,
        *,
        username: Optional[str] = None,
        email: Optional[str] = None,
    ) -> str:
        """
        Retrieve the user's markdown memory sheet.
        Checks Redis (<1ms) -> In-Memory fallback -> MinIO -> creates seeded template if missing.
        """
        uid_str = str(user_id)
        redis_key = _get_redis_key(uid_str)

        # 1. Hot Cache check in Redis
        cached = await get_text_cache(redis_key)
        if cached:
            _local_memory_cache[uid_str] = cached
            return cached

        # 2. Local process memory fallback (when Redis/MinIO is temporarily offline or in unit tests)
        if uid_str in _local_memory_cache:
            return _local_memory_cache[uid_str]

        # 3. Storage fetch from MinIO
        s3_key = _get_s3_key(uid_str)
        try:
            raw_bytes, _ = await s3_service.download_from_secured(s3_key)
            content = raw_bytes.decode("utf-8", errors="replace")
            await set_text_cache(redis_key, content, ttl_seconds=_DEFAULT_TTL_SECONDS)
            _local_memory_cache[uid_str] = content
            return content
        except Exception:
            # File does not exist yet -> initialize fresh template
            fresh_template = _build_initial_memory_template(uid_str, username=username, email=email)
            await self.save_user_memory(uid_str, fresh_template)
            return fresh_template

    async def save_user_memory(self, user_id: str | uuid.UUID, content: str) -> str:
        """Persist markdown memory sheet to MinIO (`s3://vault-secured`) and refresh Redis cache."""
        uid_str = str(user_id)
        s3_key = _get_s3_key(uid_str)
        redis_key = _get_redis_key(uid_str)
        normalized_content = _refresh_last_updated_header(content)

        _local_memory_cache[uid_str] = normalized_content

        raw_bytes = normalized_content.encode("utf-8")
        try:
            await s3_service.save_secured_file(
                secured_key=s3_key,
                data=raw_bytes,
                content_type="text/markdown; charset=utf-8",
                metadata={"user_id": uid_str, "type": "user_memory_md"},
            )
        except Exception as exc:
            logger.warning("Failed saving user_memory.md to MinIO for %s: %s", uid_str, exc)

        await set_text_cache(redis_key, normalized_content, ttl_seconds=_DEFAULT_TTL_SECONDS)
        return normalized_content

    async def reset_user_memory(
        self,
        user_id: str | uuid.UUID,
        *,
        username: Optional[str] = None,
        email: Optional[str] = None,
    ) -> str:
        """Reset user_memory.md back to a clean initial template."""
        fresh = _build_initial_memory_template(user_id, username=username, email=email)
        return await self.save_user_memory(user_id, fresh)

    async def upsert_single_fact(
        self,
        user_id: str | uuid.UUID,
        *,
        section: str,
        key: str,
        value: str,
        provenance: Optional[str] = None,
    ) -> str:
        """Directly add or update one structured fact inside user_memory.md."""
        sec_name = SECTION_MAP.get(str(section).strip(), section.strip() or SECTION_MAP["5"])
        current_md = await self.load_user_memory(user_id)
        now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        prov = provenance or f"Saved manually on {now_date}"
        updated_md = _upsert_facts_into_markdown(current_md, [(sec_name, key, value)], prov)
        return await self.save_user_memory(user_id, updated_md)

    async def get_memory_topics(self, user_id: str | uuid.UUID) -> List[str]:
        """Extract major sections and key bullet points from memory markdown."""
        content = await self.load_user_memory(user_id)
        topics: List[str] = []
        for line in content.splitlines():
            line_str = line.strip()
            if line_str.startswith("## "):
                topics.append(line_str.replace("## ", "").strip())
            elif line_str.startswith("- **") and ":" in line_str:
                label = line_str.split(":")[0].replace("- **", "").replace("**", "").strip()
                if label:
                    topics.append(label)
        return topics[:20]

    def _extract_deterministic_facts(
        self,
        sample_text: str,
        filename: str = "",
        doc_type: str = "Document",
        account_owner_name: Optional[str] = None,
    ) -> List[Tuple[str, str, str]]:
        """Fast $0 regex extraction for high-precision IDs & dates with owner-safety."""
        facts: List[Tuple[str, str, str]] = []
        lower_sample = sample_text.lower()
        lower_file = (filename or "").lower()

        # Ownership guard: avoid extracting a family member's ID as the primary owner's ID
        is_explicitly_other_person = False
        if account_owner_name and account_owner_name.strip().lower() not in ("user", ""):
            owner_first = account_owner_name.strip().lower().split()[0]
            if len(owner_first) > 2 and len(lower_sample) > 40:
                if owner_first not in lower_file and owner_first not in lower_sample:
                    is_explicitly_other_person = True

        # PAN (skip if document belongs to someone else)
        pan_match = re.search(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b", sample_text)
        if pan_match and not is_explicitly_other_person:
            # Avoid employer Deductor PAN on salary slips / Form 16A if Employee PAN also exists
            all_pans = re.findall(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b", sample_text)
            if len(all_pans) == 1:
                label = "Father's PAN" if ("father" in lower_file or "father's pan" in lower_sample) else "PAN Number"
                facts.append((SECTION_MAP["1"], label, pan_match.group(1)))

        # Aadhaar
        aadhaar_match = re.search(r"\b(\d{4}\s\d{4}\s\d{4}|\d{12})\b", sample_text)
        if (
            aadhaar_match
            and not is_explicitly_other_person
            and any(w in lower_sample for w in ["aadhaar", "uidai", "government of india", "mera aadhaar"])
        ):
            facts.append((SECTION_MAP["1"], "Aadhaar Number", aadhaar_match.group(1)))

        # Passport
        passport_match = re.search(r"\b([A-Z][0-9]{7})\b", sample_text)
        if passport_match and not is_explicitly_other_person and "passport" in lower_sample:
            facts.append((SECTION_MAP["1"], "Passport Number", passport_match.group(1)))

        # Date of Birth
        dob_match = re.search(
            r"\b(?:DOB|Date of Birth|Birth Date)[:\s]+([0-9]{2}[/-][0-9]{2}[/-][0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2})\b",
            sample_text,
            re.IGNORECASE,
        )
        if dob_match and not is_explicitly_other_person:
            facts.append((SECTION_MAP["1"], "Date of Birth", dob_match.group(1)))

        # Blood Group
        blood_match = re.search(r"\b(?:Blood Group|Blood Type)[:\s]*((?:A|B|AB|O)[+-])\b", sample_text, re.IGNORECASE)
        if blood_match and not is_explicitly_other_person:
            facts.append((SECTION_MAP["1"], "Blood Group", blood_match.group(1).upper()))

        # Father's / Spouse name (keep strictly on the same line)
        rel_match = re.search(
            r"\b(?:Father(?:'s)? Name|Father|S/O|D/O|W/O)[: \t]+([A-Za-z][A-Za-z .]{2,35})",
            sample_text,
            re.IGNORECASE,
        )
        if rel_match and not is_explicitly_other_person:
            rel_name = re.split(r"\b(?:DOB|PAN|Date|Address|Primary)\b", rel_match.group(1), flags=re.IGNORECASE)[0].strip()
            if len(rel_name) > 2 and "\n" not in rel_name:
                facts.append((SECTION_MAP["2"], "Father / Guardian", rel_name))

        return facts

    async def process_direct_memory_directive(
        self,
        user_id: str | uuid.UUID,
        query: str,
    ) -> Tuple[bool, List[Tuple[str, str, str]]]:
        """
        Handle explicit user instructions to remember personal info or preferences
        (e.g., 'Remember my blood group is O+', 'Save that my emergency contact is...').
        Returns (saved_ok, facts_list).
        """
        uid_str = str(user_id)
        facts: List[Tuple[str, str, str]] = self._extract_deterministic_facts(query)

        if openrouter_client.is_configured:
            prompt = (
                "The user wants to save personal information or a preference to their personal memory profile.\n"
                f"User Message: {query}\n\n"
                "Extract one or more structured facts.\n"
                "Sections: 1=Identity/Government/Medical, 2=Family/Dependents/Contacts, 3=Financial/Accounts, 4=Utilities/Travel, 5=Notes/Preferences.\n"
                "Return strictly JSON:\n"
                '{"found": true/false, "facts": [{"section": "1|2|3|4|5", "key": "Short Label", "value": "Exact Value"}]}'
            )
            try:
                raw_json, _ = await openrouter_client.call_chat(
                    messages=[{"role": "user", "content": prompt}],
                    model=self._get_memory_model(),
                    max_tokens=450,
                    temperature=0.0,
                    user_id=uid_str,
                    call_type="memory_distill",
                )
                data = _extract_json_payload(raw_json)
                if data and data.get("found"):
                    for item in data.get("facts", []):
                        k = str(item.get("key") or "").strip()
                        v = str(item.get("value") or "").strip()
                        sec_name = SECTION_MAP.get(str(item.get("section")), SECTION_MAP["5"])
                        if k and v:
                            facts.append((sec_name, k, v))
            except Exception as exc:
                logger.warning("Direct memory directive LLM extraction failed: %s", exc)

        # Fallback regex for simple "remember/note that X is Y" if offline
        if not facts:
            simple_kv = re.search(
                r"\b(?:remember|save|note)\s+(?:that\s+)?(?:my\s+)?([A-Za-z\s]{2,30}?)\s+(?:is|=|:)\s+([^\.\n]{1,80})",
                query,
                re.IGNORECASE,
            )
            if simple_kv:
                facts.append((SECTION_MAP["5"], simple_kv.group(1).strip().title(), simple_kv.group(2).strip()))

        if not facts:
            return False, []

        now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        current_md = await self.load_user_memory(uid_str)
        updated_md = _upsert_facts_into_markdown(current_md, facts, f"User Note on {now_date}")
        await self.save_user_memory(uid_str, updated_md)
        return True, facts

    async def distill_and_update_memory(
        self,
        user_id: str | uuid.UUID,
        query: str,
        reply: str,
        owner_name: Optional[str] = None,
    ) -> bool:
        """
        Background task executed after user receives their answer from RAG / Agent.
        Selectively stores ONLY important, durable personal/family facts confirmed in the answer.
        """
        uid_str = str(user_id)
        if not reply or len(reply.strip()) < 2:
            return False

        reply_lower = reply.lower()
        if any(
            w in reply_lower
            for w in [
                "i cannot find",
                "no relevant document",
                "no data found",
                "not mentioned",
                "not available",
                "not found",
                "no record",
                "missing_from_memory",
                "please provide",
                "sorry",
            ]
        ):
            return False

        extracted_facts: List[Tuple[str, str, str]] = []
        q_low = query.lower()
        family_role = (
            "Father" if "father" in q_low
            else ("Mother" if "mother" in q_low
                  else ("Spouse" if any(w in q_low for w in ("spouse", "wife", "husband"))
                        else ("Family Member" if any(w in q_low for w in ("brother", "sister", "parent", "son", "daughter")) else "")))
        )

        # 1. Qwen 3 235B Selective Memory Triage & Distillation (sole gatekeeper when online)
        if openrouter_client.is_configured:
            owner_clause = f"Account Owner: `{owner_name.strip()}`.\n" if owner_name and owner_name.strip() else ""
            prompt = (
                "Analyze this Q&A turn and decide whether the Assistant Answer contains any IMPORTANT, PERMANENT personal or family fact "
                "worth saving into `user_memory.md`, or if it is NOT IMPORTANT (transient/one-off/document-specific).\n"
                f"{owner_clause}"
                f"User Question: {query}\n"
                f"Assistant Answer: {reply}\n\n"
                "TRIAGE & OWNERSHIP RULES:\n"
                "- MARK `required_for_memory: true` ONLY for durable, important personal/family/primary-account facts "
                "(e.g. Legal Name, DOB, PAN, Aadhaar, Passport, Blood Group, Personal Phone/Email, Home Address, Primary Employer, "
                "Father/Mother/Spouse Name & their permanent IDs, Primary Bank/IFSC, PRAN, Health/Policy Number).\n"
                "- MARK `required_for_memory: false` for transient, one-off, or unimportant answers (train/flight tickets, PNRs, "
                "journey dates, monthly salary figures/net pay/CTC, bills/invoices/receipts, order IDs, 'Not found' misses, or generic chat).\n"
                "- OWNERSHIP: Tag EACH fact with `person`: `Owner` for Account Owner's own facts (`section`: `1` or `3`), or `Father`/`Mother`/`Spouse`/`Family Member` (`section`: `2`). Even if the question asks about multiple people together (e.g. 'father aadhaar and my pan'), NEVER put Owner's PAN/Aadhaar into Section 2 or another person's ID into Section 1!\n"
                "Sections: 1=Identity/Government, 2=Family/Dependents, 3=Financial/Accounts, 5=Notes.\n"
                "Return compact single-line JSON with NO markdown fences:\n"
                '{"required_for_memory": true/false, "skip_reason": "...", "facts": [{"person": "Owner|Father|Mother|Spouse|Family Member", "section": "1|2|3|5", "key": "...", "value": "...", "required": true/false}]}'
            )
            try:
                raw_json, _ = await openrouter_client.call_chat(
                    messages=[{"role": "user", "content": prompt}],
                    model=self._get_memory_model(),
                    max_tokens=450,
                    temperature=0.0,
                    user_id=uid_str,
                    call_type="memory_distill",
                )
                data = _extract_json_payload(raw_json)
                if data and not data.get("required_for_memory", True):
                    logger.info(
                        "[Memory Triage] Post-chat Q&A MARKED NOT REQUIRED (skipped): %s",
                        data.get("skip_reason") or query[:60],
                    )
                    return False
                if data and (data.get("required_for_memory") or data.get("found")):
                    items = data.get("facts") or (
                        [{"person": data.get("person"), "section": data.get("section"), "key": data.get("key"), "value": data.get("value"), "required": True}]
                        if data.get("key")
                        else []
                    )
                    for item in items:
                        if item.get("required") is False:
                            continue
                        k = str(item.get("key") or "").strip()
                        v = str(item.get("value") or "").strip()
                        sec_id = str(item.get("section") or "5").strip()
                        person = str(item.get("person") or "").strip()
                        if person and person.lower() != "owner":
                            sec_id = "2"
                            if person.lower() not in k.lower():
                                k = f"{person} - {k}"
                        elif not person and family_role and sec_id == "2":
                            if family_role.lower() not in k.lower():
                                k = f"{family_role} - {k}"
                        sec_name = SECTION_MAP.get(sec_id, SECTION_MAP["5"])
                        if k and v:
                            extracted_facts.append((sec_name, k, v))
            except Exception as exc:
                logger.warning("Post-chat memory distillation Qwen error: %s", exc)
        else:
            # Offline regex fallback (only when no LLM is configured)
            pan_match = re.search(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b", reply)
            if pan_match and "pan" in q_low:
                sec = SECTION_MAP["2"] if family_role else SECTION_MAP["1"]
                lbl = f"{family_role}'s PAN" if family_role else "PAN Number"
                extracted_facts.append((sec, lbl, pan_match.group(1)))

            aadhaar_match = re.search(r"\b(\d{4}\s\d{4}\s\d{4}|\d{12})\b", reply)
            if aadhaar_match and ("aadhaar" in q_low or "aadhar" in q_low):
                sec = SECTION_MAP["2"] if family_role else SECTION_MAP["1"]
                lbl = f"{family_role}'s Aadhaar Number" if family_role else "Aadhaar Number"
                extracted_facts.append((sec, lbl, aadhaar_match.group(1)))

            dob_match = re.search(r"\b(\d{4}-\d{2}-\d{2}|\d{2}[/-]\d{2}[/-]\d{4})\b", reply)
            if dob_match and ("dob" in q_low or "birth" in q_low) and not family_role:
                extracted_facts.append((SECTION_MAP["1"], "Date of Birth", dob_match.group(1)))

            blood_match = re.search(r"\b((?:A|B|AB|O)[+-])(?=\s|`|$|[.,;])", reply)
            if blood_match and "blood" in q_low and not family_role:
                extracted_facts.append((SECTION_MAP["1"], "Blood Group", blood_match.group(1)))

        if not extracted_facts:
            return False

        now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        current_md = await self.load_user_memory(uid_str)
        updated_md = _upsert_facts_into_markdown(current_md, extracted_facts, f"Updated: {now_date}")
        await self.save_user_memory(uid_str, updated_md)
        logger.info("Updated user_memory.md for user=%s with %d facts.", uid_str, len(extracted_facts))
        return True

    async def extract_and_sync_profile_from_document(
        self,
        user_id: str | uuid.UUID,
        filename: str,
        doc_type: str,
        summary: str,
        text: str,
        account_owner_name: Optional[str] = None,
    ) -> int:
        """
        User Profile Intelligence Agent (Ingestion Time) using Qwen 3 235B Instruct.
        Merges durable personal & family facts cleanly into user_memory.md with strict owner verification.
        """
        uid_str = str(user_id)
        current_md = await self.load_user_memory(uid_str)

        # Resolve owner name from argument or Existing Memory Profile
        owner_name = (account_owner_name or "").strip()
        if not owner_name:
            m_owner = re.search(r"- \*\*(?:Legal Name|Account Name):\*\* `([^`]+)`", current_md)
            if m_owner:
                owner_name = m_owner.group(1).strip()

        sample_text = f"{filename}\n{summary}\n{text[:4500]}"
        facts: List[Tuple[str, str, str]] = self._extract_deterministic_facts(
            sample_text, filename=filename, doc_type=doc_type, account_owner_name=owner_name
        )

        # Always invoke Qwen 3 235B Profile Intelligence Agent on meaningful document text
        if openrouter_client.is_configured and len((text or summary or "").strip()) >= 25:
            owner_clause = f"The account owner is `{owner_name}`." if owner_name else "Check the account owner's name in Existing Memory Profile."
            prompt = (
                "You are the User Profile Intelligence & Memory Triage Agent for a private personal document vault.\n"
                f"{owner_clause}\n"
                "STEP 1 — IDENTIFY DOCUMENT OWNER FIRST:\n"
                "- Determine who this document primarily belongs to ('document_owner', e.g. 'Manas Charchi', 'Bijay Kumar Charchi', 'Lili Charchi').\n"
                "- Set 'belongs_to_account_owner': true ONLY if this document is primarily about `" + (owner_name or "the account owner") + "`, false if it is another person's Aadhaar/ID/document.\n"
                "- Set 'relationship_to_owner' relative to `" + (owner_name or "the account owner") + "` (e.g. 'Self', 'Father', 'Mother' if W/o Father, 'Spouse', 'Sibling', 'Co-traveler', or 'Family Member').\n\n"
                "STEP 2 — MARK WHETHER PERSONAL MEMORY STORAGE IS REQUIRED (`memory_required`):\n"
                "- `user_memory.md` stores ONLY permanent, high-value core profile & family facts — it must NOT store everything in the vault!\n"
                "- MARK `memory_required: true` ONLY if the document provides durable permanent identity, government ID, core family relationship/ID, primary bank/IFSC, primary employer, home address, or long-term insurance policy/health card number.\n"
                "- MARK `memory_required: false` (and set `facts: []`) for transient, one-off, or document-only files such as train/flight/bus e-tickets, bookings/PNRs, utility/electricity/phone bills, shopping receipts/invoices, tax challans, temporary itineraries, or bank transaction statements.\n"
                "- Even inside required documents (like Salary Slips), extract ONLY permanent identity anchors (Employee PAN, Employer) and mark transient figures (Net Pay, Gross Salary, CTC, PF, deductions, month) as NOT required (`required: false`).\n"
                "- STRICTLY FORBIDDEN: Deductor/Employer PAN, Corporate helplines (1800...), support emails, websites, CIN numbers, insurer addresses, Transaction IDs, Age, PNR/bookings, or placeholders like 'Not specified'.\n\n"
                f"Existing Memory Profile:\n\"\"\"\n{current_md[:2000]}\n\"\"\"\n\n"
                f"New Document -> Filename: {filename} | Type: {doc_type}\n"
                f"Summary: {summary}\n"
                f"Content Sample:\n{text[:3200]}\n\n"
                "Return compact single-line JSON with NO markdown fences:\n"
                '{"document_owner": "...", "belongs_to_account_owner": true/false, "relationship_to_owner": "Self|Father|Mother|Spouse|Family Member", "memory_required": true/false, "triage_reason": "...", "facts": [{"section": "1|2|3", "key": "...", "value": "...", "required": true/false}]}'
            )
            try:
                raw_json, _ = await openrouter_client.call_chat(
                    messages=[{"role": "user", "content": prompt}],
                    model=self._get_memory_model(),
                    max_tokens=900,
                    temperature=0.0,
                    user_id=uid_str,
                    call_type="ingestion_profile_agent",
                )
                data = _extract_json_payload(raw_json)
                if data:
                    mem_req = bool(data.get("memory_required", data.get("has_info", False)))
                    triage_reason = str(data.get("triage_reason") or "").strip()
                    if not mem_req:
                        logger.info(
                            "[Memory Triage] Document '%s' -> MARKED NOT REQUIRED (skipped): %s",
                            filename,
                            triage_reason or "Transient / non-core document",
                        )
                        # Drop deterministic noise from transient documents if Qwen explicitly marked document not required
                        facts = []
                    else:
                        logger.info(
                            "[Memory Triage] Document '%s' -> MARKED REQUIRED: %s",
                            filename,
                            triage_reason or "Permanent identity/profile record",
                        )
                        doc_owner = str(data.get("document_owner") or "").strip()
                        rel_role = str(data.get("relationship_to_owner") or "Family Member").strip()
                        if rel_role.lower() in ("self", "owner", ""):
                            rel_role = "Family Member"
                        belongs_to_owner = bool(data.get("belongs_to_account_owner", True))

                        # Hard Python verification: if document_owner doesn't share account owner's first name, it's NOT Self!
                        if owner_name and doc_owner:
                            owner_first = owner_name.strip().lower().split()[0]
                            if len(owner_first) > 2 and owner_first not in doc_owner.lower():
                                belongs_to_owner = False

                        for item in data.get("facts", []):
                            if item.get("required") is False:
                                continue
                            k = str(item.get("key") or "").strip()
                            v = str(item.get("value") or "").strip()
                            if not k or not v:
                                continue

                            if not belongs_to_owner:
                                # Programmatically isolate family member facts in Section 2 without double-prefixing!
                                k_canon = _CANONICAL_KEY_ALIASES.get(k.lower(), k)
                                if k_canon in ("Legal Name", "Name", "Father / Guardian") and doc_owner and v.lower() == doc_owner.lower():
                                    facts.append((SECTION_MAP["2"], f"{rel_role} Name", v))
                                elif doc_owner and doc_owner.lower() in k_canon.lower():
                                    facts.append((SECTION_MAP["2"], k_canon, v))
                                elif doc_owner:
                                    facts.append((SECTION_MAP["2"], f"{rel_role} ({doc_owner}) - {k_canon}", v))
                                else:
                                    facts.append((SECTION_MAP["2"], f"{rel_role} - {k_canon}", v))
                            else:
                                sec_name = SECTION_MAP.get(str(item.get("section")), SECTION_MAP["1"])
                                facts.append((sec_name, k, v))
            except Exception as exc:
                logger.warning("Ingestion profile agent Qwen extraction failed for %s: %s", filename, exc)

        if not facts:
            return 0

        now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        updated_md = _upsert_facts_into_markdown(
            current_md, facts, f"Verified from {filename} on {now_date}"
        )
        await self.save_user_memory(uid_str, updated_md)
        logger.info(
            "Profile Intelligence Agent synced %d facts from '%s' into user_memory.md for user=%s",
            len(facts),
            filename,
            uid_str,
        )
        return len(facts)

    async def rebuild_memory_from_vault(
        self,
        user_id: str | uuid.UUID,
        db: Any,
    ) -> Dict[str, Any]:
        """
        Cleanly rebuild `user_memory.md` from all indexed FileDocuments, DocumentChunks,
        and UserEntity rows using Qwen 3 235B Instruct (wiping legacy corporate clutter while
        preserving any manual Section 5 personal notes).
        """
        from sqlalchemy import select
        from app.models.document_chunk import DocumentChunk
        from app.models.file import FileDocument
        from app.models.user import User
        from app.models.user_entity import UserEntity

        uid = uuid.UUID(str(user_id))
        user_row = await db.get(User, uid)
        username = user_row.username if user_row else None
        email = user_row.email if user_row else None

        # Preserve manual user notes from Section 5 if any exist before clean rebuild
        existing_md = await self.load_user_memory(uid, username=username, email=email)
        preserved_notes: List[str] = []
        sec5_header = f"## {SECTION_MAP['5']}"
        if sec5_header in existing_md:
            sec5_body = existing_md.split(sec5_header, 1)[1]
            for line in sec5_body.splitlines():
                if line.strip().startswith("- **"):
                    preserved_notes.append(line.strip())

        # Reset cleanly to fresh seeded template (clears stale corporate clutter)
        clean_md = _build_initial_memory_template(uid, username=username, email=email)
        if preserved_notes:
            clean_md = clean_md.replace("*(No personal notes recorded yet)*", "\n".join(preserved_notes))
        await self.save_user_memory(uid, clean_md)

        facts_synced = 0
        files_required = 0
        files_ignored = 0

        # 2. Scan ALL indexed files (prioritize Identity/Personal/Resumes before repeating monthly salary slips)
        file_stmt = (
            select(FileDocument)
            .where(FileDocument.user_id == uid, FileDocument.scan_status == "indexed")
            .order_by(FileDocument.created_at.desc())
            .limit(50)
        )
        file_res = await db.execute(file_stmt)
        files = file_res.scalars().all()

        # Process Identity / Personal / Financial-ID docs cleanly (dedup repetitive monthly salary slips after 2)
        salary_count = 0
        ordered_files = []
        for fdoc in files:
            fn_l = (fdoc.original_filename or fdoc.filename or "").lower()
            dt_l = (fdoc.document_type or "").lower()
            if "salary" in fn_l or "salary" in dt_l:
                salary_count += 1
                if salary_count > 2:
                    files_ignored += 1
                    continue
            ordered_files.append(fdoc)

        for fdoc in ordered_files:
            chunk_stmt = (
                select(DocumentChunk)
                .where(DocumentChunk.file_id == fdoc.id)
                .order_by(DocumentChunk.chunk_index.asc())
                .limit(4)
            )
            chunk_res = await db.execute(chunk_stmt)
            chunks = chunk_res.scalars().all()
            sample_text = "\n".join(c.content for c in chunks if c.content)[:4000]
            added = await self.extract_and_sync_profile_from_document(
                user_id=uid,
                filename=fdoc.original_filename or fdoc.filename,
                doc_type=fdoc.document_type or fdoc.category or "Document",
                summary=fdoc.description or "",
                text=sample_text,
                account_owner_name=username,
            )
            if added > 0:
                files_required += 1
            else:
                files_ignored += 1
            facts_synced += added

        final_md = await self.load_user_memory(uid, username=username, email=email)
        meta = parse_memory_summary(final_md)
        return {
            "files_scanned": len(files),
            "files_required": files_required,
            "files_ignored": files_ignored,
            "facts_processed": facts_synced,
            "total_facts": meta["fact_count"],
            "content": final_md,
        }


memory_service = UserMemoryService()
