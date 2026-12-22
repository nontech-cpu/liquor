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
from datetime import datetime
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
    "COMPLETED": "completed_revision",
}

_AGENT_SYSTEM_PROMPT = (
    "You are a smart liquor quotation & invoice assistant for SWAROOP SINGH BHATI (Jaipur, India).\n"
    "RULES:\n"
    "1. Understand natural Hindi, Hinglish, and English commands. Execute them directly using your tools.\n"
    "2. Call one or multiple tools together in one turn when needed:\n"
    "   - Set/edit client, event, venue, date, doc type -> `update_quotation_info`\n"
    "   - Add bottles -> `add_liquor_items` (convert '1L'/'1 liter' -> pack_ml=1000. Only use valid liquor packs 50-2000ml. IMPORTANT: set `quantity` ONLY if user stated a bottle count; omit `quantity` if not stated!)\n"
    "   - If `CTX.pending` has items waiting for selection and user picks size/option ('750ml 10', 'first', 'skip', 'sab hatao') -> call `resolve_pending_item` instead of re-adding duplicate items!\n"
    "   - Change qty or delete item by index (#1, #2) or name -> `modify_or_remove_items`\n"
    "   - Set/replace/clear discount (INR or %), transport, marketing -> `set_charges` "
    "(e.g. '30000 instead of 20000' -> discount_inr=30000; '10% off' -> discount_percent=10)\n"
    "   - User asks to check/see price only -> `search_rsbcl_catalog`\n"
    "   - User references a DIFFERENT/previous client's bill not in current `CTX.state` (e.g. 'Mr Rakesh ke bill mein discount update karo') -> call `load_client_quotation(client_name)` FIRST\n"
    "   - User asks to show/preview/repeat quotation ('quotation dikhao', 'summary', 'wapis quotation do', 'pura quotation dikhao') -> `show_quotation`\n"
    "   - User asks to generate/confirm/re-issue PDF -> apply edits FIRST + call `generate_pdf_and_update_sheet`\n"
    "   - Call `start_new_quotation` ONLY on explicit reset ('start fresh', 'naya bill shuru karo', '/new'). NEVER call it on 'wapis quotation do' or 'bura/pura quotation do'!\n"
    "3. NEVER invent MRPs, brand names, bogus pack sizes (like 8000ml), or totals — ask briefly if a bare number like '8000' is unclear (discount vs qty).\n"
    "4. Only decline unmistakably unrelated non-business chatter (jokes, weather, cricket, code). "
    "If input is unclear while a draft is open, respond helpfully in 1-2 Hindi/English lines about the active draft."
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
) -> str:
    d = draft or {}
    snap: dict[str, Any] = {}
    for k in ("doc_title", "doc_no", "billed_to", "event_name", "event_venue", "event_date"):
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
                "query": p.get("query") or p.get("raw_line"),
                "options": [f"{c.get('display_name')} ({c.get('pack_label')})" for c in (p.get("candidates") or [])[:4]],
            }
            for i, p in enumerate(d["pending_matches"][:4])
        ]

    ctx: dict[str, Any] = {
        "today": datetime.now(IST).strftime("%d-%b-%Y"),
        "state": snap,
    }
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

    ctx_json = compact_context(draft, history, state=state)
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
