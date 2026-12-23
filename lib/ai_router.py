"""
Senior AI Engine: Gemini-First Audio STT + Native Tool-Calling Agent (Groq Fallback).

Architecture:
1. Voice STT: Gemini 3.5 Flash-Lite plain-text Hinglish/English ASR primary (~1.8s),
   Groq whisper-large-v3 emergency fallback only. Blocks silence artifacts ('you', 'thank you').
2. Tool-Calling Brain: Gemini 3.5 Flash-Lite native function calling primary (~1.1s),
   Groq Qwen 3.8 / OSS-20B tool-calling automatic fallback (~0.6s).
3. Zero catalog prompt dump, zero rigid enum traps, conditional 2nd round only when lookup/error needs reasoning.
"""

from __future__ import annotations

import base64
import csv
from datetime import datetime
import io
import json
import os
import re
from typing import Any, Callable

import httpx

from lib.agent_tools import (
    IST,
    TOOL_SPECS,
    extract_explicit_date,
    is_asr_noise,
    normalize_date_str,
)

MAX_VOICE_SECONDS = int(os.getenv("MAX_VOICE_SECONDS", "120") or "120")
MAX_VOICE_BYTES = 2 * 1024 * 1024  # 2 MB cap
MAX_DOC_BYTES = 8 * 1024 * 1024    # 8 MB cap for uploaded images/PDFs/Excel

GEMINI_MODELS = ("gemini-3.5-flash-lite",)
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

GROQ_STT_MODELS = ("whisper-large-v3", "whisper-large-v3-turbo")
GROQ_CHAT_MODELS = ("qwen/qwen3.8-27b", "openai/gpt-oss-20b")

_STATE_AWAITING_MAP = {
    "ASK_BILLED_TO": "billed_to",
    "ASK_EVENT_NAME": "event_name",
    "ASK_EVENT_VENUE": "event_venue",
    "ASK_EVENT_DATE": "event_date",
    "ASK_ITEMS": "items",
    "WAIT_ADD_ITEMS": "items",
    "ASK_CHARGES": "charges",
    "WAIT_PICK": "pick_variant",
    "WAIT_MANUAL_SEARCH": "items",
    "BATCH_CONFIRM": "batch_confirm",
    "WAIT_DOC_EXTRACT_CONFIRM": "doc_extract_confirm",
    "COMPLETED": "completed_revision",
}

_AGENT_SYSTEM_PROMPT = (
    "You are a smart liquor quotation & invoice assistant for SWAROOP SINGH BHATI (Jaipur, India).\n"
    "RULES:\n"
    "1. Understand natural Hindi, Hinglish, and English commands. Execute them directly using tools.\n"
    "2. MULTI-OUTLET BATCHING: Whenever the user describes 2 or more outlets/bars/clients in ONE message/voice note "
    "(e.g. '2 Brothers bar ke liye... aur VIP Lounge ke liye...'), ALWAYS call `upsert_multiple_quotations` with EVERY outlet in `quotations` + shared date/venue/hotel.\n"
    "   - If `CTX.batch` has multiple outlets and user edits one bar ('VIP Lounge mein discount 2000 karo'), pass `target_outlet='VIP Lounge'`.\n"
    "   - If user says 'sab generate karo' / 'dono banao' -> call `generate_pdf_and_update_sheet(scope='all')`.\n"
    "3. SINGLE DRAFT & ITEMS:\n"
    "   - Set/edit client, event, venue, date -> `update_quotation_info` (new bills ALWAYS start as QUOTATION).\n"
    "   - Add bottles -> `add_liquor_items` ('1L'->pack_ml=1000. Only valid packs 50-2000ml. Set `quantity` ONLY if user gave bottle count).\n"
    "   - Pending items in `CTX.pending` -> `resolve_pending_item` instead of duplicating.\n"
    "   - Change qty/delete item -> `modify_or_remove_items`; discount/transport/marketing -> `set_charges`.\n"
    "4. QUOTATION-FIRST, COMPANY RECORDS & 7-DAY INVOICE CONVERSION:\n"
    "   - Owner asks 'generate quotation for <Company>' / '<Company> ka quotation do' -> call `load_client_quotation(client_name)` (and if owner explicitly asked to generate/send PDF immediately and record is found, also call `generate_pdf_and_update_sheet`).\n"
    "   - Owner asks 'generate invoice for <Company>' / '<Company> ka invoice banao' (even 7+ days old!) -> call `convert_company_to_invoice(client_name)` (QTN unique ID is preserved on `INV/<FY>/<MM>/<UNIQ_ID>`).\n"
    "   - NEVER bypass Quotation-first for brand-new unsaved clients.\n"
    "   - Show summary -> `show_quotation`; generate PDF -> apply edits FIRST + `generate_pdf_and_update_sheet`.\n"
    "   - Call `start_new_quotation` ONLY on explicit reset ('naya bill shuru karo', 'start fresh', '/new').\n"
    "5. NEVER invent MRPs, brand names, bogus pack sizes (like 8000ml), or totals.\n"
    "6. Only decline clearly unrelated non-business chatter (jokes, weather, cricket, code)."
)

_OFF_TOPIC_RE = re.compile(
    r"\b(weather|mausam|joke|chutkula|shayari|poem|code|python|java|cricket|ipl|score|movie|"
    r"news|recipe|bitcoin|stock|election|love|gf|bf|astrology|horoscope)\b",
    re.IGNORECASE,
)
_DOMAIN_HINTS_RE = re.compile(
    r"\b(quotation|invoice|bill|pdf|sheet|price|mrp|rate|brand|liquor|beer|whisky|whiskey|vodka|"
    r"rum|gin|tequila|wine|ml|nip|pint|quart|bottle|can|discount|transport|marketing|event|"
    r"venue|client|billed|budweiser|corona|hoegaarden|pipers|absolut|jack|blenders|royal|1800|"
    r"lions|jaipur|jodhpur|udaipur|add|remove|hata|change|update|confirm|cancel|banao|dikhao|show)\b",
    re.IGNORECASE,
)


def is_obvious_off_topic(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    return bool(_OFF_TOPIC_RE.search(t) and not _DOMAIN_HINTS_RE.search(t))


def compact_context(
    draft: dict[str, Any] | None,
    history: list[dict[str, str]] | None,
    state: str | None = None,
    batch_queue: list[dict[str, Any]] | None = None,
) -> str:
    d = draft or {}
    snap: dict[str, Any] = {}
    for k in ("doc_title", "doc_no", "billed_to", "outlet_name", "source_qtn_no", "event_name", "event_venue", "event_date"):
        if d.get(k):
            snap[k] = d[k]
    if d.get("items"):
        snap["items"] = [
            f"{i + 1}. {it.get('display_name')} ({it.get('pack_label')}) x{it.get('quantity')} @₹{it.get('mrp')}"
            for i, it in enumerate(d["items"])
        ]
    for ck in ("discount", "discount_percent", "transportation", "marketing_cost"):
        if float(d.get(ck) or 0) > 0:
            snap[ck] = d[ck]
    if d.get("pending_matches"):
        snap["pending"] = [
            {
                "idx": i + 1,
                "outlet": p.get("outlet_label") or "",
                "query": p.get("query") or p.get("raw_line"),
                "options": [f"{c.get('display_name')} ({c.get('pack_label')})" for c in (p.get("candidates") or [])[:4]],
            }
            for i, p in enumerate(d["pending_matches"][:4])
        ]

    ctx: dict[str, Any] = {
        "today": datetime.now(IST).strftime("%d-%b-%Y"),
        "state": snap,
    }
    if batch_queue and len(batch_queue) > 1:
        ctx["batch"] = [
            {
                "idx": i + 1,
                "outlet": b.get("outlet_name") or b.get("billed_to") or f"Outlet {i+1}",
                "items": len(b.get("items") or []),
                "pending": len(b.get("pending_matches") or []),
            }
            for i, b in enumerate(batch_queue)
        ]
    if state and state in _STATE_AWAITING_MAP:
        ctx["awaiting"] = _STATE_AWAITING_MAP[state]
    if history:
        ctx["recent"] = [
            {"u": str(h.get("u", ""))[:120], "b": str(h.get("b", ""))[:120]}
            for h in history[-2:]
        ]
    return json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))


def _http_client(timeout: float = 15.0) -> httpx.Client:
    if os.name == "nt":
        return httpx.Client(transport=httpx.HTTPTransport(local_address="0.0.0.0"), timeout=timeout)
    return httpx.Client(timeout=timeout)


def _to_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str):
            out[k] = v.upper()
        elif k == "properties" and isinstance(v, dict):
            out[k] = {pk: _to_gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out[k] = _to_gemini_schema(v)
        else:
            out[k] = v
    return out


_GEMINI_TOOLS = [
    {
        "functionDeclarations": [
            {
                "name": t["name"],
                "description": t["description"],
                "parameters": _to_gemini_schema(t["parameters"]),
            }
            for t in TOOL_SPECS
        ]
    }
]

_GROQ_TOOLS = [
    {"type": "function", "function": t}
    for t in TOOL_SPECS
]


def _transcribe_gemini_audio(api_key: str, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
    """Primary STT: Gemini hears Indian Hindi/Hinglish/English code-switching natively."""
    prompt = (
        "Transcribe this Indian Hindi/Hinglish/English voice note verbatim in Roman script for a liquor quotation bot "
        "(common words & pack sizes: quotation, invoice, show, dikhao, update, discount, percent, transport, client, venue, "
        "date, 750ml, 375ml, 180ml, 330ml, 500ml, 150ml, 1000ml, Lions Pride, Blenders Pride, Black Dog, 100 Pipers, "
        "Budweiser, Corona, Jodhpur, Jaipur, PDF, banao, generate, skip). "
        "Never drop trailing digits in bottle sizes (e.g. '750ml' not '75ml'). Output ONLY spoken words:"
    )
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": prompt},
                {"inlineData": {"mimeType": mime_type or "audio/ogg", "data": base64.b64encode(audio_bytes).decode("ascii")}},
            ],
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 150},
    }
    with _http_client(12.0) as c:
        for model in GEMINI_MODELS:
            resp = c.post(f"{GEMINI_BASE_URL}/{model}:generateContent?key={api_key}", json=payload)
            if resp.status_code in (400, 404, 503):
                continue
            resp.raise_for_status()
            parts = resp.json()["candidates"][0]["content"]["parts"]
            txt = " ".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought")).strip()
            return txt.strip('"\' ')
    raise RuntimeError("Gemini STT unavailable")


def _transcribe_groq_whisper(api_key: str, audio_bytes: bytes, filename: str = "voice.ogg") -> str:
    """Emergency fallback STT only when Gemini STT is unavailable."""
    prompt_hint = (
        "Quotation dikhao, discount 30,000 update karo, client Rajesh Kumar, location Jodhpur, event date 1st January 2027, "
        "PDF generate karo. Lions Pride, Blenders Pride, 100 Pipers, Budweiser, Corona, ml, percent."
    )
    last_err: Exception | None = None
    with _http_client(18.0) as c:
        for stt_model in GROQ_STT_MODELS:
            try:
                resp = c.post(
                    GROQ_STT_URL,
                    headers={"Authorization": f"Bearer {api_key}"},
                    data={
                        "model": stt_model,
                        "prompt": prompt_hint,
                        "temperature": "0",
                        "response_format": "json",
                    },
                    files={"file": (filename, audio_bytes, "audio/ogg")},
                )
                if resp.status_code in (400, 404, 503):
                    last_err = RuntimeError(f"{stt_model}: {resp.status_code}")
                    continue
                resp.raise_for_status()
                text = (resp.json().get("text") or "").strip()
                if text:
                    return text
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"Groq Whisper failed: {last_err}")


def transcribe_voice(audio_bytes: bytes, mime_type: str = "audio/ogg") -> tuple[str, str]:
    """Transcribes voice via Gemini STT primary -> Groq Whisper emergency fallback."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    errs: list[str] = []

    if gemini_key and "PASTE" not in gemini_key:
        try:
            return _transcribe_gemini_audio(gemini_key, audio_bytes, mime_type=mime_type), "gemini_stt"
        except Exception as exc:
            errs.append(f"gem_stt:{exc}")

    if groq_key and "PASTE" not in groq_key:
        try:
            ext = "wav" if "wav" in (mime_type or "").lower() else "ogg"
            return _transcribe_groq_whisper(groq_key, audio_bytes, filename=f"voice.{ext}"), "groq_stt"
        except Exception as exc:
            errs.append(f"groq_stt:{exc}")

    raise RuntimeError(" | ".join(errs) or "No STT API keys configured")


def _needs_second_agent_round(called_tools: list[str], results: list[dict[str, Any]]) -> bool:
    """Skips redundant Round-2 LLM call unless lookup/load/no-op/failure requires follow-up reasoning."""
    if "search_rsbcl_catalog" in called_tools:
        return True
    if "load_client_quotation" in called_tools:
        if len(called_tools) == 1 or any(not r.get("found") for r in results if "found" in r):
            return True
    if any(r.get("ok") is False for r in results):
        return True
    return False


def _run_gemini_agent(
    api_key: str,
    context_json: str,
    user_text: str,
    tool_executor: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": f"CTX:{context_json}\nUSER:{user_text[:700]}"}]}
    ]
    executed_tools: list[str] = []
    final_reply = ""

    with _http_client(14.0) as c:
        for _round in range(3):
            payload = {
                "systemInstruction": {"parts": [{"text": _AGENT_SYSTEM_PROMPT}]},
                "contents": contents,
                "tools": _GEMINI_TOOLS,
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": 450,
                    "thinkingConfig": {"thinkingLevel": "low"},
                },
            }
            resp = None
            last_err: Exception | None = None
            for model in GEMINI_MODELS:
                r = c.post(f"{GEMINI_BASE_URL}/{model}:generateContent?key={api_key}", json=payload)
                if r.status_code in (400, 404, 503):
                    last_err = RuntimeError(f"{model}: {r.status_code} {r.text[:160]}")
                    continue
                r.raise_for_status()
                resp = r
                break
            if resp is None:
                raise RuntimeError(f"Gemini agent failed: {last_err}")

            cand = (resp.json().get("candidates") or [{}])[0]
            content_obj = cand.get("content") or {}
            parts = content_obj.get("parts") or []

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            text_msgs = [p["text"] for p in parts if "text" in p and not p.get("thought")]
            if text_msgs:
                final_reply = " ".join(text_msgs).strip()

            if not fn_calls:
                break

            contents.append(content_obj)
            fn_resp_parts: list[dict[str, Any]] = []
            round_tools: list[str] = []
            round_results: list[dict[str, Any]] = []
            for fc in fn_calls:
                fn_name = fc["name"]
                fn_args = fc.get("args") or {}
                res = tool_executor(fn_name, fn_args)
                executed_tools.append(fn_name)
                round_tools.append(fn_name)
                round_results.append(res)
                fn_resp_parts.append({
                    "functionResponse": {
                        "name": fn_name,
                        "response": {"result": res},
                    }
                })

            if not _needs_second_agent_round(round_tools, round_results):
                break
            contents.append({"role": "user", "parts": fn_resp_parts})

    return {"ok": True, "provider": "gemini", "tools": executed_tools, "reply": final_reply}


def _run_groq_agent(
    api_key: str,
    context_json: str,
    user_text: str,
    tool_executor: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _AGENT_SYSTEM_PROMPT},
        {"role": "user", "content": f"CTX:{context_json}\nUSER:{user_text[:700]}"},
    ]
    executed_tools: list[str] = []
    final_reply = ""

    with _http_client(16.0) as c:
        for _round in range(3):
            msg_out: dict[str, Any] | None = None
            last_err: Exception | None = None
            for model in GROQ_CHAT_MODELS:
                try:
                    r = c.post(
                        GROQ_CHAT_URL,
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json={
                            "model": model,
                            "temperature": 0.0,
                            "max_tokens": 450,
                            "tools": _GROQ_TOOLS,
                            "messages": messages,
                        },
                    )
                    if r.status_code in (400, 404):
                        last_err = RuntimeError(f"{model}: {r.text[:140]}")
                        continue
                    r.raise_for_status()
                    msg_out = r.json()["choices"][0]["message"]
                    break
                except Exception as exc:
                    last_err = exc
            if msg_out is None:
                raise RuntimeError(f"Groq agent failed: {last_err}")

            t_calls = msg_out.get("tool_calls") or []
            if msg_out.get("content"):
                final_reply = str(msg_out["content"]).strip()

            if not t_calls:
                break

            messages.append(msg_out)
            round_tools: list[str] = []
            round_results: list[dict[str, Any]] = []
            for tc in t_calls:
                fn_obj = tc.get("function") or {}
                fn_name = fn_obj.get("name", "")
                raw_args = fn_obj.get("arguments") or "{}"
                try:
                    fn_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    fn_args = {}
                res = tool_executor(fn_name, fn_args)
                executed_tools.append(fn_name)
                round_tools.append(fn_name)
                round_results.append(res)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", fn_name),
                    "content": json.dumps(res, ensure_ascii=False),
                })

            if not _needs_second_agent_round(round_tools, round_results):
                break

    return {"ok": True, "provider": "groq", "tools": executed_tools, "reply": final_reply}


def run_quotation_agent(
    draft: dict[str, Any] | None,
    history: list[dict[str, str]] | None,
    tool_executor: Callable[[str, dict[str, Any]], dict[str, Any]],
    text: str | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str = "audio/ogg",
    state: str | None = None,
    batch_queue: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Unified AI Agent entrypoint:
    1. Voice -> Gemini Pure STT (fallback Groq Whisper) + ASR noise gate
    2. Text/Transcript -> Tier-0 off-topic check -> Tool-Calling Agent (Gemini primary -> Groq fallback)
    """
    transcript = (text or "").strip()
    if audio_bytes is not None:
        try:
            transcript, _stt_prov = transcribe_voice(audio_bytes, mime_type=mime_type)
        except Exception as exc:
            return {"ok": False, "reason": "stt_failed", "error": str(exc), "transcript": ""}

        if is_asr_noise(transcript):
            return {
                "ok": True,
                "provider": "noise_filter",
                "transcript": "",
                "tools": [],
                "reply": "",
                "noise_rejected": True,
            }

    if not transcript:
        return {"ok": True, "provider": "noise_filter", "transcript": "", "tools": [], "reply": "", "noise_rejected": True}

    if not draft or not (draft.get("billed_to") or draft.get("items")):
        if is_obvious_off_topic(transcript):
            return {
                "ok": True,
                "provider": "tier0_guard",
                "transcript": transcript,
                "tools": [],
                "reply": "Sirf Swaroop Singh Bhati liquor quotation, RSBCL price, ya PDF/Sheet ke liye message karein.",
            }

    ctx_json = compact_context(draft, history, state=state, batch_queue=batch_queue)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    errors: list[str] = []

    if gemini_key and "PASTE" not in gemini_key:
        try:
            res = _run_gemini_agent(gemini_key, ctx_json, transcript, tool_executor)
            res["transcript"] = transcript
            return res
        except Exception as exc:
            errors.append(f"gemini:{exc}")

    if groq_key and "PASTE" not in groq_key:
        try:
            res = _run_groq_agent(groq_key, ctx_json, transcript, tool_executor)
            res["transcript"] = transcript
            return res
        except Exception as exc:
            errors.append(f"groq:{exc}")

    if not gemini_key and not groq_key:
        return {"ok": False, "reason": "no_keys", "error": "GEMINI_API_KEY / GROQ_API_KEY not configured", "transcript": transcript}
    return {"ok": False, "reason": "all_failed", "error": " | ".join(errors), "transcript": transcript}


# ---------------------------------------------------------------------------
# Universal Multimodal Extractor (Photos, Handwritten Slips, PDF, Excel, Text)
# ---------------------------------------------------------------------------

_EXTRACTION_PROMPT = (
    "You are a precision liquor-order document & handwritten-note extractor for SWAROOP SINGH BHATI.\n"
    "Extract EVERY useful detail accurately from the uploaded image, handwritten slip, PDF, Excel sheet, or text.\n"
    "Return ONLY valid JSON matching this schema:\n"
    "{\n"
    '  "doc_type_detected": "handwritten_slip | printed_quotation | vendor_invoice | excel_sheet | pdf_document | text_list",\n'
    '  "insights_summary": "Concise 1-2 line summary of the document (type, total items/bars, key amounts/dates, notable observations)",\n'
    '  "warnings": ["List any illegible handwriting, missing quantities, uncertain numbers, or discrepancies"],\n'
    '  "groups": [\n'
    "    {\n"
    '      "billed_to": "Client / Hotel / Company name (or bar name if separate)",\n'
    '      "outlet_name": "Outlet / bar name if specified",\n'
    '      "event_name": "Event name if mentioned else empty string",\n'
    '      "event_venue": "City / venue if mentioned else empty string",\n'
    '      "event_date": "DD-MMM-YYYY if mentioned else empty string",\n'
    '      "discount_inr": 0,\n'
    '      "discount_percent": 0,\n'
    '      "transportation": 0,\n'
    '      "marketing_cost": 0,\n'
    '      "items": [\n'
    "        {\n"
    '          "raw_text": "Exact line/text from document",\n'
    '          "query": "Clean liquor brand name (expand common abbreviations e.g. BP->Blenders Pride, 100P->100 Pipers)",\n'
    '          "pack_ml": 750,\n'
    '          "quantity": 12,\n'
    '          "extracted_unit_price": 1100\n'
    "        }\n"
    "      ]\n"
    "    }\n"
    "  ]\n"
    "}\n"
    "RULES:\n"
    "- If document lists multiple bars/sheets/sections (e.g. 2 Brothers & VIP Lounge), create separate objects inside `groups`.\n"
    "- Use null for pack_ml / quantity / extracted_unit_price ONLY when genuinely not written (NEVER guess a qty or price).\n"
    "- Convert pack words carefully: addha/half/pint->375, paua/qtr/nip->180, khamba/quart/full->750, 1L->1000.\n"
    "- If a handwritten digit or brand is ambiguous, pick best reading AND add a clear note in `warnings`."
)


def parse_tabular_document_text(raw_bytes: bytes, filename: str = "", mime_type: str = "") -> str:
    """Deterministically converts `.xlsx`, `.xlsm`, `.xls`, `.csv`, or `.txt` files into structured text."""
    fn = (filename or "").lower()
    mt = (mime_type or "").lower()

    if fn.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in mt:
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        parts: list[str] = []
        for sheet_name in wb.sheetnames[:8]:
            ws = wb[sheet_name]
            parts.append(f"### SHEET: {sheet_name}")
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                cells = [str(c).strip() if c is not None else "" for c in row]
                if not any(cells):
                    continue
                parts.append(" | ".join(cells[:16]))
                row_count += 1
                if row_count >= 120:
                    parts.append("... (truncated)")
                    break
        wb.close()
        return "\n".join(parts)[:24000]

    if fn.endswith(".xls") or mt == "application/vnd.ms-excel":
        import xlrd

        book = xlrd.open_workbook(file_contents=raw_bytes)
        parts = []
        for sh in book.sheets()[:8]:
            parts.append(f"### SHEET: {sh.name}")
            for r_idx in range(min(sh.nrows, 120)):
                cells = [str(sh.cell_value(r_idx, c_idx)).strip() for c_idx in range(min(sh.ncols, 16))]
                if any(cells):
                    parts.append(" | ".join(cells))
        return "\n".join(parts)[:24000]

    if fn.endswith((".csv", ".tsv")) or "csv" in mt:
        text = raw_bytes.decode("utf-8", errors="replace")
        delim = "\t" if fn.endswith(".tsv") else ","
        reader = csv.reader(io.StringIO(text), delimiter=delim)
        lines = [" | ".join(c.strip() for c in r[:16]) for i, r in enumerate(reader) if i < 150 and any(r)]
        return "\n".join(lines)[:24000]

    return raw_bytes.decode("utf-8", errors="replace")[:24000]


def _normalize_extracted_json(raw_obj: dict[str, Any]) -> dict[str, Any]:
    groups_in = raw_obj.get("groups") or []
    clean_groups: list[dict[str, Any]] = []
    for g in groups_in:
        if not isinstance(g, dict):
            continue
        clean_items: list[dict[str, Any]] = []
        for it in g.get("items") or []:
            if not isinstance(it, dict):
                continue
            q = str(it.get("query") or it.get("raw_text") or "").strip()
            if not q:
                continue
            pack_ml = it.get("pack_ml")
            try:
                pack_ml = int(pack_ml) if pack_ml is not None else None
            except (TypeError, ValueError):
                pack_ml = None
            qty = it.get("quantity")
            try:
                qty = int(qty) if qty is not None and int(qty) > 0 else None
            except (TypeError, ValueError):
                qty = None
            unit_p = it.get("extracted_unit_price")
            try:
                unit_p = round(float(unit_p), 2) if unit_p is not None and float(unit_p) > 0 else None
            except (TypeError, ValueError):
                unit_p = None
            clean_items.append({
                "raw_text": str(it.get("raw_text") or q),
                "query": q,
                "pack_ml": pack_ml,
                "quantity": qty,
                "extracted_unit_price": unit_p,
            })

        ev_date = str(g.get("event_date") or "").strip()
        if ev_date:
            ev_date = extract_explicit_date(ev_date) or normalize_date_str(ev_date) or ev_date

        clean_groups.append({
            "billed_to": str(g.get("billed_to") or g.get("outlet_name") or "").strip(),
            "outlet_name": str(g.get("outlet_name") or g.get("billed_to") or "").strip(),
            "event_name": str(g.get("event_name") or "").strip(),
            "event_venue": str(g.get("event_venue") or "").strip(),
            "event_date": ev_date,
            "discount_inr": max(0.0, float(g.get("discount_inr") or 0)),
            "discount_percent": max(0.0, float(g.get("discount_percent") or 0)),
            "transportation": max(0.0, float(g.get("transportation") or 0)),
            "marketing_cost": max(0.0, float(g.get("marketing_cost") or 0)),
            "items": clean_items,
        })

    return {
        "doc_type_detected": str(raw_obj.get("doc_type_detected") or "document"),
        "insights_summary": str(raw_obj.get("insights_summary") or "Document details extracted."),
        "warnings": [str(w) for w in (raw_obj.get("warnings") or []) if str(w).strip()],
        "groups": clean_groups,
    }


def _call_gemini_json(api_key: str, parts: list[dict[str, Any]], max_tokens: int = 2048) -> dict[str, Any]:
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingLevel": "low"},
        },
    }
    with _http_client(28.0) as c:
        last_err: Exception | None = None
        for model in GEMINI_MODELS:
            resp = c.post(f"{GEMINI_BASE_URL}/{model}:generateContent?key={api_key}", json=payload)
            if resp.status_code in (400, 404, 503):
                last_err = RuntimeError(f"{model}: {resp.status_code} {resp.text[:160]}")
                continue
            resp.raise_for_status()
            out_parts = resp.json()["candidates"][0]["content"]["parts"]
            raw_txt = "".join(p.get("text", "") for p in out_parts if "text" in p and not p.get("thought")).strip()
            raw_txt = re.sub(r"^```json\s*|\s*```$", "", raw_txt, flags=re.IGNORECASE | re.DOTALL).strip()
            return json.loads(raw_txt)
    raise RuntimeError(f"Gemini JSON call failed: {last_err}")


def _call_groq_json(api_key: str, system_prompt: str, user_text: str) -> dict[str, Any]:
    with _http_client(22.0) as c:
        last_err: Exception | None = None
        for model in GROQ_CHAT_MODELS:
            try:
                r = c.post(
                    GROQ_CHAT_URL,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "temperature": 0.0,
                        "max_tokens": 1800,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_text},
                        ],
                    },
                )
                if r.status_code in (400, 404):
                    last_err = RuntimeError(f"{model}: {r.text[:140]}")
                    continue
                r.raise_for_status()
                raw_txt = r.json()["choices"][0]["message"]["content"]
                return json.loads(raw_txt)
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"Groq JSON call failed: {last_err}")


def extract_document_insights(
    raw_bytes: bytes | None = None,
    mime_type: str = "",
    filename: str = "",
    caption: str | None = None,
    text_blob: str | None = None,
) -> dict[str, Any]:
    """
    Extracts structured liquor quotation insights from:
    - Photos & handwritten order slips (`image/*`)
    - PDF documents (`application/pdf`)
    - Excel (`.xlsx`, `.xlsm`, `.xls`), `.csv`, `.txt`
    - Long pasted order text slips
    """
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    fn = (filename or "").lower()
    mt = (mime_type or "").lower()

    is_binary_vision = bool(
        raw_bytes is not None
        and (
            mt.startswith("image/")
            or mt == "application/pdf"
            or fn.endswith((".jpg", ".jpeg", ".png", ".webp", ".pdf"))
        )
    )

    cap_note = f"\nUser caption/note: {caption.strip()}" if caption and caption.strip() else ""

    if is_binary_vision and raw_bytes is not None:
        if not gemini_key or "PASTE" in gemini_key:
            return {"ok": False, "error": "GEMINI_API_KEY image/PDF extraction ke liye required hai."}
        eff_mime = mt
        if not eff_mime or eff_mime == "application/octet-stream":
            if fn.endswith(".pdf"):
                eff_mime = "application/pdf"
            elif fn.endswith(".png"):
                eff_mime = "image/png"
            elif fn.endswith(".webp"):
                eff_mime = "image/webp"
            else:
                eff_mime = "image/jpeg"
        parts = [
            {"text": _EXTRACTION_PROMPT + cap_note},
            {"inlineData": {"mimeType": eff_mime, "data": base64.b64encode(raw_bytes).decode("ascii")}},
        ]
        raw_json = _call_gemini_json(gemini_key, parts)
        norm = _normalize_extracted_json(raw_json)
        norm.update({"ok": True, "provider": "gemini_vision"})
        return norm

    # Tabular / Text input
    extracted_txt = (text_blob or "").strip()
    if raw_bytes is not None and not extracted_txt:
        extracted_txt = parse_tabular_document_text(raw_bytes, filename=filename, mime_type=mime_type)
    if not extracted_txt:
        return {"ok": False, "error": "File mein koi readable text/data nahi mila."}

    full_input = f"Filename: {filename or 'text_slip'}{cap_note}\n\nCONTENT:\n{extracted_txt[:20000]}"
    if gemini_key and "PASTE" not in gemini_key:
        try:
            raw_json = _call_gemini_json(gemini_key, [{"text": _EXTRACTION_PROMPT + "\n\n" + full_input}])
            norm = _normalize_extracted_json(raw_json)
            norm.update({"ok": True, "provider": "gemini_doc"})
            return norm
        except Exception:
            if not groq_key:
                raise
    if groq_key and "PASTE" not in groq_key:
        raw_json = _call_groq_json(groq_key, _EXTRACTION_PROMPT, full_input)
        norm = _normalize_extracted_json(raw_json)
        norm.update({"ok": True, "provider": "groq_doc"})
        return norm
    return {"ok": False, "error": "No AI key configured for document extraction."}


def apply_extraction_correction(
    extracted_payload: dict[str, Any],
    correction_text: str,
) -> dict[str, Any]:
    """Updates an extracted document preview JSON cleanly based on the owner's voice/text correction."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    prompt = (
        "Update the following extracted liquor order JSON strictly according to the owner's correction.\n"
        "Preserve all untouched groups, items, dates, and fields. Output ONLY valid JSON in the exact same schema.\n\n"
        f"CURRENT_EXTRACTED_JSON:\n{json.dumps(extracted_payload, ensure_ascii=False)}\n\n"
        f"OWNER_CORRECTION:\n{correction_text.strip()}"
    )
    if gemini_key and "PASTE" not in gemini_key:
        try:
            raw_json = _call_gemini_json(gemini_key, [{"text": prompt}])
            norm = _normalize_extracted_json(raw_json)
            norm.update({"ok": True, "provider": "gemini_corr"})
            return norm
        except Exception:
            if not groq_key:
                raise
    if groq_key and "PASTE" not in groq_key:
        raw_json = _call_groq_json(groq_key, "Update extracted order JSON per correction and return valid JSON only.", prompt)
        norm = _normalize_extracted_json(raw_json)
        norm.update({"ok": True, "provider": "groq_corr"})
        return norm
    return {"ok": False, "error": "No AI key configured for extraction correction."}
