"""
Token-Optimized AI Router (Primary: Gemini 2.5 Flash | Fallback: Groq Whisper + OSS-20B).

Industrial-level optimization:
- Zero RSBCL catalog dump in prompts (Python `brand_matcher` resolves all 2,224+ items at 0 tokens)
- `thinkingBudget: 0`, `temperature: 0.0`, `maxOutputTokens: 320`, strict JSON schema
- Minified state snapshot + max 2 recent turns (~120 chars each) for context continuity
- Strict Hindi/English-only & liquor-quotation domain guardrail
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
import re
from typing import Any

import httpx

IST = timezone(timedelta(hours=5, minutes=30))

MAX_VOICE_SECONDS = int(os.getenv("MAX_VOICE_SECONDS", "120") or "120")
MAX_VOICE_BYTES = 2 * 1024 * 1024  # 2 MB cap

GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-flash-latest")
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

GROQ_STT_MODELS = ("whisper-large-v3", "whisper-large-v3-turbo")
GROQ_CHAT_MODELS = ("qwen/qwen3.8-27b", "openai/gpt-oss-20b")

_SYSTEM_PROMPT = (
    "You are a strict JSON extractor for SWAROOP SINGH BHATI liquor quotations (Jaipur, India).\n"
    "RULES:\n"
    "1. Languages: ONLY Hindi/Hinglish and English. Other languages or off-topic talk -> intent='out_of_scope'.\n"
    "2. Domain: Only client/event details, liquor brands/pack ml/qty, discount (flat INR or %), transport/marketing charges, quotation/invoice type, price lookup, sheet/PDF.\n"
    "3. Audio Hinglish accuracy: Write exact heard words in `transcript`. Match phonetic liquor brands accurately (e.g. Lions Pride, Blenders Pride, Royal Stag, McDowells, Old Monk, 100 Pipers, Budweiser, Corona, Hoegaarden, 1800 Tequila, Absolut, Jack Daniels, Magic Moments, Signature, Black Dog, Bacardi, Kingfisher).\n"
    "4. Context memory: Respect `state` and `recent` turns. Use `items_add` for new items, `items_update_qty` to change existing item qty, `items_remove` to delete, `discount` for flat INR (0 to remove), `discount_percent` for % discount (e.g. '10% discount' -> discount_percent=10).\n"
    "5. Keep `reply` <= 1-2 short Hindi/English lines. Never invent MRPs. Output ONLY valid JSON:\n"
    "intent ('quotation_update'|'search'|'confirm_pdf'|'cancel'|'out_of_scope'|'clarify'), "
    "transcript (str|null), doc_title ('QUOTATION'|'INVOICE'|null), billed_to (str|null), event_name (str|null), "
    "event_venue (str|null), event_date (str|null), "
    "items_add ([{query:str, pack_ml:int|null, quantity:int}]), "
    "items_update_qty ([{query:str, quantity:int}]), items_remove ([str]), "
    "discount (number|null), discount_percent (number|null), transportation (number|null), marketing_cost (number|null), "
    "search_query (str|null), reply (str|null)."
)

_GEMINI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "intent": {"type": "STRING", "enum": ["quotation_update", "search", "confirm_pdf", "cancel", "out_of_scope", "clarify"]},
        "transcript": {"type": "STRING", "nullable": True},
        "doc_title": {"type": "STRING", "nullable": True},
        "billed_to": {"type": "STRING", "nullable": True},
        "event_name": {"type": "STRING", "nullable": True},
        "event_venue": {"type": "STRING", "nullable": True},
        "event_date": {"type": "STRING", "nullable": True},
        "items_add": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING"},
                    "pack_ml": {"type": "INTEGER", "nullable": True},
                    "quantity": {"type": "INTEGER"},
                },
                "required": ["query", "quantity"],
            },
        },
        "items_update_qty": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING"},
                    "quantity": {"type": "INTEGER"},
                },
                "required": ["query", "quantity"],
            },
        },
        "items_remove": {"type": "ARRAY", "items": {"type": "STRING"}},
        "discount": {"type": "NUMBER", "nullable": True},
        "discount_percent": {"type": "NUMBER", "nullable": True},
        "transportation": {"type": "NUMBER", "nullable": True},
        "marketing_cost": {"type": "NUMBER", "nullable": True},
        "search_query": {"type": "STRING", "nullable": True},
        "reply": {"type": "STRING", "nullable": True},
    },
    "required": ["intent", "items_add", "items_remove"],
}

_OFF_TOPIC_RE = re.compile(
    r"\b(weather|mausam|joke|chutkula|shayari|poem|code|python|java|cricket|ipl|score|movie|"
    r"news|recipe|bitcoin|stock|election|love|gf|bf|astrology|horoscope|translate)\b",
    re.IGNORECASE,
)
_DOMAIN_HINTS_RE = re.compile(
    r"\b(quotation|invoice|bill|pdf|sheet|price|mrp|rate|brand|liquor|beer|whisky|whiskey|vodka|"
    r"rum|gin|tequila|wine|ml|nip|pint|quart|bottle|can|discount|transport|marketing|event|"
    r"venue|client|billed|budweiser|corona|hoegaarden|pipers|absolut|jack|blenders|royal|1800|"
    r"jaipur|jodhpur|udaipur|add|remove|hata|change|update|confirm|cancel|banao|banana)\b",
    re.IGNORECASE,
)


def is_obvious_off_topic(text: str) -> bool:
    """Zero-token deterministic guard for clear off-topic chatter."""
    t = (text or "").strip()
    if not t:
        return False
    return bool(_OFF_TOPIC_RE.search(t) and not _DOMAIN_HINTS_RE.search(t))


def compact_context(draft: dict[str, Any] | None, history: list[dict[str, str]] | None) -> str:
    """Builds minimal JSON context (~80-150 tokens) of active draft + last 2 turns."""
    d = draft or {}
    snap: dict[str, Any] = {}
    for k in ("doc_title", "billed_to", "event_name", "event_venue", "event_date"):
        if d.get(k):
            snap[k] = d[k]
    if d.get("items"):
        snap["items"] = [f"{it.get('display_name')} {it.get('pack_label')} x{it.get('quantity')}" for it in d["items"]]
    for ck in ("discount", "discount_percent", "transportation", "marketing_cost"):
        if float(d.get(ck) or 0) > 0:
            snap[ck] = d[ck]

    ctx: dict[str, Any] = {
        "today": datetime.now(IST).strftime("%d-%b-%Y"),
        "state": snap,
    }
    if history:
        ctx["recent"] = [
            {"u": str(h.get("u", ""))[:120], "b": str(h.get("b", ""))[:120]}
            for h in history[-2:]
        ]
    return json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))


def _http_client(timeout: float = 25.0) -> httpx.Client:
    if os.name == "nt":
        return httpx.Client(transport=httpx.HTTPTransport(local_address="0.0.0.0"), timeout=timeout)
    return httpx.Client(timeout=timeout)


def _parse_json_safe(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.DOTALL).strip()
    data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("AI response is not a JSON object")
    data.setdefault("items_add", [])
    data.setdefault("items_update_qty", [])
    data.setdefault("items_remove", [])
    data.setdefault("intent", "clarify")
    return data


def _call_gemini(
    api_key: str,
    context_json: str,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str = "audio/ogg",
) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [{"text": f"CTX:{context_json}"}]
    if audio_bytes is not None:
        parts.append({
            "inlineData": {
                "mimeType": mime_type,
                "data": base64.b64encode(audio_bytes).decode("ascii"),
            }
        })
        parts.append({"text": "Extract Hindi/English voice command into JSON."})
    elif text:
        parts.append({"text": f"MSG:{text[:600]}"})

    payload = {
        "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 320,
            "responseMimeType": "application/json",
            "responseSchema": _GEMINI_SCHEMA,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    last_err: Exception | None = None
    with _http_client(22.0) as c:
        for model in GEMINI_MODELS:
            try:
                resp = c.post(f"{GEMINI_BASE_URL}/{model}:generateContent?key={api_key}", json=payload)
                if resp.status_code in (400, 404, 503):
                    last_err = RuntimeError(f"{model}: {resp.status_code} {resp.text[:160]}")
                    continue
                resp.raise_for_status()
                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"{model}: empty candidates")
                out_parts = candidates[0]["content"]["parts"]
                text_parts = [p["text"] for p in out_parts if "text" in p and not p.get("thought")]
                if not text_parts:
                    raise RuntimeError(f"{model}: no text part")
                return _parse_json_safe(text_parts[-1])
            except Exception as exc:
                last_err = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    raise
    raise RuntimeError(f"Gemini extraction failed: {last_err}")


def _transcribe_groq_whisper(api_key: str, audio_bytes: bytes, filename: str = "voice.ogg") -> str:
    prompt_hint = (
        "Hindi and English liquor quotation. Brands: Lions Pride, Blenders Pride, Royal Stag, McDowells, "
        "Old Monk, 100 Pipers, Budweiser, Corona, Hoegaarden, 1800 Tequila, Absolut, Jack Daniels, "
        "Magic Moments, Signature, Antiquity, Black Dog, Bacardi, Kingfisher, ml, nip, pint, quart, discount, percent."
    )
    last_err: Exception | None = None
    with _http_client(25.0) as c:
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


def _call_groq_extract(api_key: str, context_json: str, text: str) -> dict[str, Any]:
    last_err: Exception | None = None
    with _http_client(20.0) as c:
        for model in GROQ_CHAT_MODELS:
            try:
                resp = c.post(
                    GROQ_CHAT_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model,
                        "temperature": 0.0,
                        "max_tokens": 450,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": _SYSTEM_PROMPT},
                            {"role": "user", "content": f"CTX:{context_json}\nMSG:{text[:600]}"},
                        ],
                    },
                )
                if resp.status_code in (400, 404):
                    last_err = RuntimeError(f"{model}: {resp.text[:150]}")
                    continue
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                return _parse_json_safe(content)
            except Exception as exc:
                last_err = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    raise
    raise RuntimeError(f"Groq extraction failed: {last_err}")


def route_ai_extract(
    draft: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str = "audio/ogg",
) -> dict[str, Any]:
    """
    Routes voice or natural-language input through Gemini (Primary) -> Groq (Fallback).
    """
    if text and not audio_bytes and is_obvious_off_topic(text):
        return {
            "ok": True,
            "provider": "tier0_guard",
            "transcript": text,
            "data": {
                "intent": "out_of_scope",
                "items_add": [],
                "items_remove": [],
                "reply": "Sirf Swaroop Singh Bhati liquor quotation, RSBCL price, ya PDF/Sheet ke liye message karein.",
            },
        }

    ctx_json = compact_context(draft, history)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()

    errors: list[str] = []

    # 1. Primary: Gemini 3.5 Flash-Lite
    if gemini_key and "PASTE" not in gemini_key:
        try:
            data = _call_gemini(gemini_key, ctx_json, text=text, audio_bytes=audio_bytes, mime_type=mime_type)
            heard = str(data.get("transcript") or text or "").strip()
            return {"ok": True, "provider": "gemini", "transcript": heard, "data": data}
        except Exception as exc:
            errors.append(f"gemini:{exc}")

    # 2. Fallback: Groq Whisper + Groq Structured JSON
    if groq_key and "PASTE" not in groq_key:
        try:
            transcript = text or ""
            if audio_bytes is not None:
                transcript = _transcribe_groq_whisper(groq_key, audio_bytes)
                if is_obvious_off_topic(transcript):
                    return {
                        "ok": True,
                        "provider": "groq_guard",
                        "transcript": transcript,
                        "data": {
                            "intent": "out_of_scope",
                            "items_add": [],
                            "items_remove": [],
                            "reply": "Sirf liquor quotation, RSBCL MRP, ya PDF/Sheet ke liye bolein.",
                        },
                    }
            data = _call_groq_extract(groq_key, ctx_json, transcript)
            return {"ok": True, "provider": "groq", "transcript": transcript, "data": data}
        except Exception as exc:
            errors.append(f"groq:{exc}")

    if not gemini_key and not groq_key:
        return {"ok": False, "reason": "no_keys", "error": "GEMINI_API_KEY / GROQ_API_KEY not configured"}
    return {"ok": False, "reason": "all_failed", "error": " | ".join(errors)}
