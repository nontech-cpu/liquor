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

_SYSTEM_PROMPT = (
    "You are a strict JSON extractor for SWAROOP SINGH BHATI liquor quotations (Jaipur, India).\n"
    "RULES:\n"
    "1. Languages: ONLY Hindi/Hinglish and English. Other languages or off-topic talk -> intent='out_of_scope'.\n"
    "2. Domain: Only client/event details, liquor brands/pack ml/qty, discount (flat INR or %), transport/marketing charges, quotation/invoice type, price lookup, sheet/PDF.\n"
    "3. Delta-only & zero hallucination: Return ONLY fields explicitly set/changed in THIS message; keep ALL unchanged `state` fields as null. For replacements ('30,000 instead of 20,000' / '20,000 ko 30,000 karo'), output the NEW value (30000). Preserve exact names/cities/dates from MSG.\n"
    "4. Compound edit+generate: Apply BOTH edits AND set confirm_and_generate=true if user also asks to generate/make/re-issue quotation PDF (e.g. 'discount 30000 karo aur wapis generate karo' -> intent='quotation_update', discount=30000, confirm_and_generate=true). Only use intent='new_quotation' if user explicitly asks to start a brand-new/fresh quotation.\n"
    "5. If `CTX.awaiting` is set (e.g. 'event_date', 'billed_to', 'charges') and user gives a short reply (e.g. '1st Jan 2027', 'Jaipur', '5000'), map it to that awaited field with intent='quotation_update'.\n"
    "6. Brands hint: Lions Pride, Blenders Pride, Royal Stag, McDowells, Old Monk, 100 Pipers, Budweiser, Corona, Hoegaarden, 1800 Tequila, Absolut, Jack Daniels, Magic Moments, Signature, Black Dog, Bacardi, Kingfisher.\n"
    "7. Keep `reply` <= 1-2 short Hindi/English lines. Never invent MRPs. Output ONLY valid JSON:\n"
    "intent ('quotation_update'|'search'|'confirm_pdf'|'new_quotation'|'cancel'|'out_of_scope'|'clarify'), "
    "confirm_and_generate (bool), transcript (str|null), doc_title ('QUOTATION'|'INVOICE'|null), billed_to (str|null), event_name (str|null), "
    "event_venue (str|null), event_date (str|null, format DD-MMM-YYYY), "
    "items_add ([{query:str, pack_ml:int|null, quantity:int}]), "
    "items_update_qty ([{query:str, quantity:int}]), items_remove ([str]), "
    "discount (number|null), discount_percent (number|null), transportation (number|null), marketing_cost (number|null), "
    "search_query (str|null), reply (str|null)."
)

_GEMINI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "intent": {"type": "STRING", "enum": ["quotation_update", "search", "confirm_pdf", "new_quotation", "cancel", "out_of_scope", "clarify"]},
        "confirm_and_generate": {"type": "BOOLEAN"},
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


def compact_context(
    draft: dict[str, Any] | None,
    history: list[dict[str, str]] | None,
    state: str | None = None,
) -> str:
    """Builds minimal JSON context (~90-160 tokens) of active draft, awaited field & last 2 turns."""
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
    if state and state in _STATE_AWAITING_MAP:
        ctx["awaiting"] = _STATE_AWAITING_MAP[state]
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
    data["confirm_and_generate"] = bool(data.get("confirm_and_generate") or data["intent"] == "confirm_pdf")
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
            "maxOutputTokens": 450,
            "responseMimeType": "application/json",
            "responseSchema": _GEMINI_SCHEMA,
            "thinkingConfig": {"thinkingLevel": "low"},
        },
    }
    last_err: Exception | None = None
    with _http_client(12.0) as c:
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
        "Quotation mein discount 30,000 update karo, client Rajesh Kumar, location Jodhpur, event date 1st January 2027, "
        "aur wapis PDF generate aur Google Sheet update karo. Brands: Lions Pride, Blenders Pride, Royal Stag, McDowells, "
        "Old Monk, 100 Pipers, Budweiser, Corona, Hoegaarden, 1800 Tequila, Absolut, Jack Daniels, Black Dog, Kingfisher, 750ml, 330ml, percent."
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


_CMD_WORDS = {
    "update", "change", "set", "name", "client", "location", "venue", "event", "date",
    "discount", "transport", "transportation", "marketing", "cost", "percent", "bottle",
    "bottles", "add", "remove", "delete", "karo", "kardo", "banao", "lagao", "please",
}


_MONTH_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)


def normalize_date_str(raw: str | None) -> str | None:
    """Normalizes ISO, ordinal, dot-separated ('1. January 2027'), and slash dates into `DD-MMM-YYYY`."""
    s = (raw or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return datetime.strptime(s, "%Y-%m-%d").strftime("%d-%b-%Y")
        except ValueError:
            pass
    # Handle ordinals and periods: "1st Jan 2027", "1. January 2027", "01, Jan 2027"
    cleaned = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th|\.|,)+\s*", r"\1 ", s, flags=re.IGNORECASE)
    cleaned = cleaned.replace(",", " ")
    cleaned = re.sub(r"\bsept\b", "Sep", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-/")
    for fmt in ("%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %m %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%d-%b-%Y")
        except ValueError:
            continue
    return s


def extract_explicit_date(text: str | None) -> str | None:
    """Extracts an unambiguous date directly from user text/transcript so LLM cannot invent day/month."""
    t = (text or "").strip()
    if not t:
        return None
    low = t.lower()
    if re.search(r"\b(?:today|aaj)\b", low):
        return datetime.now(IST).strftime("%d-%b-%Y")
    if re.search(r"\b(?:tomorrow|kal)\b", low):
        return (datetime.now(IST) + timedelta(days=1)).strftime("%d-%b-%Y")

    m_named = re.search(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th|\.)?\s+(?:of\s+)?({_MONTH_PATTERN})(?:\s*,?\s*(\d{{4}}))?\b",
        t,
        re.IGNORECASE,
    )
    if m_named:
        day = int(m_named.group(1))
        mon = m_named.group(2)
        yr = m_named.group(3) or str(datetime.now(IST).year)
        cand = normalize_date_str(f"{day} {mon} {yr}")
        if cand and re.fullmatch(r"\d{2}-[A-Za-z]{3}-\d{4}", cand):
            return cand

    m_num = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", t)
    if m_num:
        cand = normalize_date_str(m_num.group(0))
        if cand and re.fullmatch(r"\d{2}-[A-Za-z]{3}-\d{4}", cand):
            return cand

    m_iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m_iso:
        cand = normalize_date_str(m_iso.group(0))
        if cand and re.fullmatch(r"\d{2}-[A-Za-z]{3}-\d{4}", cand):
            return cand
    return None


def _reconcile_with_transcript(data: dict[str, Any], transcript: str) -> dict[str, Any]:
    """
    Deterministic post-parse guard against LLM field drops, hallucinated dates, and spelling drift.
    Never calls any LLM.
    """
    t = (transcript or "").strip()
    if not t:
        return data

    # 1. Recover dropped discount / % discount
    if data.get("discount") is None and data.get("discount_percent") is None:
        m_pct = re.search(
            r"(?:(\d+(?:\.\d+)?)\s*(?:%|percent)\s*(?:ka\s*)?(?:discount|off)|(?:discount|off)\s*(?:to|of|by)?\s*(\d+(?:\.\d+)?)\s*(?:%|percent))",
            t,
            re.IGNORECASE,
        )
        if m_pct:
            data["discount_percent"] = float(m_pct.group(1) or m_pct.group(2))
            if data.get("intent") == "clarify":
                data["intent"] = "quotation_update"
        else:
            m_flat = re.search(
                r"(?:discount|disc)\s*(?:ko|to|of|is|=|:|update\s*karo|karo)?\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)(?!\s*(?:%|percent))",
                t,
                re.IGNORECASE,
            ) or re.search(r"(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:ka\s*)?discount", t, re.IGNORECASE)
            if m_flat:
                val = (m_flat.group(1) or "").replace(",", "")
                if val:
                    data["discount"] = float(val)
                    if data.get("intent") == "clarify":
                        data["intent"] = "quotation_update"

    # 2. Recover dropped transportation / marketing cost
    if data.get("transportation") is None:
        m_tr = re.search(
            r"transport(?:ation)?\s*(?:cost|charge|charges)?\s*(?:to|of|is|=|:|ko)?\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)",
            t,
            re.IGNORECASE,
        )
        if m_tr:
            data["transportation"] = float(m_tr.group(1).replace(",", ""))
    if data.get("marketing_cost") is None:
        m_mk = re.search(
            r"marketing\s*(?:cost|charge|charges)?\s*(?:to|of|is|=|:|ko)?\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)",
            t,
            re.IGNORECASE,
        )
        if m_mk:
            data["marketing_cost"] = float(m_mk.group(1).replace(",", ""))

    # 3. Snap misspelled venue/client tokens (e.g. 'Jodper' -> 'Jodhpur') to exact transcript words
    import difflib
    t_words = [w for w in re.findall(r"[A-Za-z]{3,}", t) if w.lower() not in _CMD_WORDS]
    for fld in ("event_venue", "billed_to"):
        val = data.get(fld)
        if not isinstance(val, str) or not val.strip() or not t_words:
            continue
        fixed_words = []
        changed = False
        for w in val.split():
            if not w.isalpha() or any(w.lower() == tw.lower() for tw in t_words):
                fixed_words.append(w)
                continue
            best_tw = max(t_words, key=lambda tw: difflib.SequenceMatcher(None, w.lower(), tw.lower()).ratio())
            if difflib.SequenceMatcher(None, w.lower(), best_tw.lower()).ratio() >= 0.72:
                fixed_words.append(best_tw if best_tw[0].isupper() else best_tw.title())
                changed = True
            else:
                fixed_words.append(w)
        if changed:
            data[fld] = " ".join(fixed_words)

    # 4. Transcript date takes precedence over hallucinated LLM day/month
    explicit_dt = extract_explicit_date(t)
    if explicit_dt:
        data["event_date"] = explicit_dt
        if data.get("intent") == "clarify":
            data["intent"] = "quotation_update"
    elif isinstance(data.get("event_date"), str) and data["event_date"].strip():
        data["event_date"] = normalize_date_str(data["event_date"])

    # 5. Detect compound confirm/regenerate request if spoken explicitly ("wapis generate karo" / "pdf banao")
    if not data.get("confirm_and_generate"):
        if re.search(
            r"(?:wapis|again|dubara|phir\s*se)?\s*(?:quotation|invoice|pdf)\s*(?:generate|banao|nikalo|bhejo)"
            r"|(?:generate|banao|confirm)\s*(?:karo|kardo|kar\s*do)?\s*(?:quotation|invoice|pdf)?\s*(?:wapis|again)?",
            t,
            re.IGNORECASE,
        ) and re.search(r"\b(?:generate|banao|nikalo|bhejo|confirm|wapis|genrate)\b", t, re.IGNORECASE):
            if not re.search(r"\b(?:mat|nahi|don't|dont)\b", t, re.IGNORECASE):
                data["confirm_and_generate"] = True

    return data


def route_ai_extract(
    draft: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str = "audio/ogg",
    state: str | None = None,
) -> dict[str, Any]:
    """
    Production 2-stage router:
    - Voice: Groq whisper-large-v3 STT (~0.6s, full Hinglish accuracy) -> Gemini 3.5 Flash-Lite / Groq Qwen JSON
    - Fallback: If Groq STT is unavailable/fails, uses Gemini native audio; if Gemini JSON fails, uses Groq Qwen.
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

    ctx_json = compact_context(draft, history, state=state)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()

    errors: list[str] = []
    stt_transcript: str | None = None

    # Step 1 for Voice: Dedicated Whisper-large-v3 transcription prevents mid-sentence truncation & city mangling
    if audio_bytes is not None and groq_key and "PASTE" not in groq_key:
        try:
            ext = "wav" if "wav" in (mime_type or "").lower() else "ogg"
            stt_transcript = _transcribe_groq_whisper(groq_key, audio_bytes, filename=f"voice.{ext}")
            if is_obvious_off_topic(stt_transcript):
                return {
                    "ok": True,
                    "provider": "groq_stt_guard",
                    "transcript": stt_transcript,
                    "data": {
                        "intent": "out_of_scope",
                        "items_add": [],
                        "items_remove": [],
                        "reply": "Sirf liquor quotation, RSBCL MRP, ya PDF/Sheet ke liye bolein.",
                    },
                }
        except Exception as exc:
            errors.append(f"stt:{exc}")
            stt_transcript = None

    clean_text = stt_transcript if stt_transcript is not None else text

    # Step 2a (Primary): Gemini 3.5 Flash-Lite
    if gemini_key and "PASTE" not in gemini_key:
        try:
            if clean_text is not None:
                data = _call_gemini(gemini_key, ctx_json, text=clean_text)
            else:
                data = _call_gemini(gemini_key, ctx_json, audio_bytes=audio_bytes, mime_type=mime_type)
            heard = str(clean_text or data.get("transcript") or "").strip()
            data = _reconcile_with_transcript(data, heard)
            return {"ok": True, "provider": "gemini", "transcript": heard, "data": data}
        except Exception as exc:
            errors.append(f"gemini:{exc}")

    # Step 2b (Fallback): Groq Whisper (if not already run) + Groq Qwen/OSS JSON
    if groq_key and "PASTE" not in groq_key:
        try:
            transcript = clean_text or ""
            if not transcript and audio_bytes is not None:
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
            data = _reconcile_with_transcript(data, transcript)
            return {"ok": True, "provider": "groq", "transcript": transcript, "data": data}
        except Exception as exc:
            errors.append(f"groq:{exc}")

    if not gemini_key and not groq_key:
        return {"ok": False, "reason": "no_keys", "error": "GEMINI_API_KEY / GROQ_API_KEY not configured"}
    return {"ok": False, "reason": "all_failed", "error": " | ".join(errors)}
