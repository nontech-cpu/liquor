"""
Upstash Redis REST Storage Client for Stateless Vercel Functions.

Stores:
- `rsbcl:pricelist` -> synced 2,224+ RSBCL items JSON (seeded from data/pricelist.json on cold start)
- `bot:session:<user_id>` -> conversation state & quotation draft (TTL 24h)
- `rsbcl:counter:<PREFIX>-<YEAR>` -> atomic sequential quotation/invoice number
- `rsbcl:sheet_url` -> cached Google Sheet URL created on first run
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

IST = timezone(timedelta(hours=5, minutes=30))

BASE_DIR = Path(__file__).resolve().parent.parent
SEED_PRICELIST_PATH = BASE_DIR / "data" / "pricelist.json"

# Local in-memory fallback used only when UPSTASH_REDIS_REST_URL is unset (e.g. unit tests)
_MEM_STORE: dict[str, Any] = {}


def _upstash_configured() -> bool:
    return bool(
        os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
        and os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    )


def _redis_cmd(*args: Any) -> Any:
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    resp = httpx.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json=list(args),
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()
    if "error" in data and data["error"]:
        raise RuntimeError(f"Upstash Redis error: {data['error']}")
    return data.get("result")


def get_json(key: str) -> Any | None:
    if not _upstash_configured():
        raw = _MEM_STORE.get(key)
        return json.loads(raw) if isinstance(raw, str) else raw
    raw = _redis_cmd("GET", key)
    if not raw:
        return None
    return json.loads(raw)


def set_json(key: str, value: Any, ttl_sec: int | None = None) -> None:
    payload = json.dumps(value, ensure_ascii=False)
    if not _upstash_configured():
        _MEM_STORE[key] = payload
        return
    if ttl_sec:
        _redis_cmd("SET", key, payload, "EX", int(ttl_sec))
    else:
        _redis_cmd("SET", key, payload)


def delete_key(key: str) -> None:
    if not _upstash_configured():
        _MEM_STORE.pop(key, None)
        return
    _redis_cmd("DEL", key)


def get_str(key: str) -> str | None:
    if not _upstash_configured():
        val = _MEM_STORE.get(key)
        return str(val) if val is not None else None
    val = _redis_cmd("GET", key)
    return str(val) if val is not None else None


def set_str(key: str, value: str) -> None:
    if not _upstash_configured():
        _MEM_STORE[key] = value
        return
    _redis_cmd("SET", key, value)


def get_financial_year(now: datetime | None = None) -> str:
    """Indian Financial Year (Apr 1 – Mar 31), e.g. Dec 2026 -> '26-27', Jan 2027 -> '26-27', Apr 2027 -> '27-28'."""
    dt = now or datetime.now(IST)
    start_yr = dt.year if dt.month >= 4 else (dt.year - 1)
    return f"{start_yr % 100:02d}-{(start_yr + 1) % 100:02d}"


def _next_uniq_doc_seq(fy: str | None = None) -> str:
    """Atomically allocates the next unique numeric ID (001, 002, ...) scoped per Financial Year."""
    fy_key = fy or get_financial_year()
    key = f"rsbcl:counter:DOC_UNIQ:{fy_key}"
    if not _upstash_configured():
        nxt = int(_MEM_STORE.get(key, 0)) + 1
        _MEM_STORE[key] = nxt
    else:
        nxt = int(_redis_cmd("INCR", key))
    return f"{nxt:03d}"


def extract_doc_uniq_id(doc_no: str | None) -> str | None:
    """
    Extracts unique numeric ID (e.g. '001') from:
    - New FY format: `QTN/26-27/12/001` or `INV/26-27/12/001-R1`
    - Legacy formats: `QTN.001 - 23/12/26 - Company`, `INV_001_23/12/26`, `QTN-2026-001`
    """
    s = str(doc_no or "").strip()
    m_fy = re.match(r"^(?:QTN|INV)/\d{2}-\d{2}/\d{2}/(\d+)", s, re.IGNORECASE)
    if m_fy:
        return m_fy.group(1)
    m_leg = re.match(r"^(?:QTN|INV)[._-](?:\d{4}-)?(\d+)\b", s, re.IGNORECASE)
    return m_leg.group(1) if m_leg else None


def make_quotation_no(billed_to: str = "", now: datetime | None = None) -> str:
    """
    Formats Quotation No as `QTN/<FY>/<MM>/<UNIQ_ID>`,
    e.g. `QTN/26-27/12/001`. Financial year auto-updates every April 1.
    """
    dt = now or datetime.now(IST)
    fy = get_financial_year(dt)
    uniq_id = _next_uniq_doc_seq(fy)
    return f"QTN/{fy}/{dt.strftime('%m')}/{uniq_id}"


def make_invoice_no(now: datetime | None = None, source_qtn_no: str | None = None) -> str:
    """
    Formats Invoice No as `INV/<FY>/<MM>/<UNIQ_ID>` (e.g. `INV/26-27/12/001`).
    Reuses `<UNIQ_ID>` from `source_qtn_no` when available; Financial year auto-updates every April 1.
    """
    dt = now or datetime.now(IST)
    fy = get_financial_year(dt)
    uniq_id = extract_doc_uniq_id(source_qtn_no) or _next_uniq_doc_seq(fy)
    return f"INV/{fy}/{dt.strftime('%m')}/{uniq_id}"


def safe_pdf_filename(doc_no: str, billed_to: str = "") -> str:
    """
    Converts illegal path-separator `/` -> `_` for clean OS/Telegram `.pdf` attachment filenames
    (e.g. `QTN_26-27_12_002_VIP_Lounge.pdf`, `INV_26-27_12_002_VIP_Lounge.pdf`) while keeping exact
    `QTN/26-27/12/002` and `INV/26-27/12/002` inside the PDF, caption, metadata, and Google Sheet.
    """
    clean_doc = str(doc_no or "DOC").replace("/", "_")
    clean_doc = re.sub(r'[<>:"\\|?*]+', "_", clean_doc).strip(" .-_") or "DOC"
    safe_client = re.sub(r"[^A-Za-z0-9_-]+", "_", str(billed_to or "Client")).strip("_")[:24]
    return f"{clean_doc}_{safe_client}.pdf" if safe_client else f"{clean_doc}.pdf"


def next_doc_no(doc_title: str = "QUOTATION", billed_to: str = "", source_qtn_no: str | None = None) -> str:
    if str(doc_title).upper() == "QUOTATION":
        return make_quotation_no(billed_to)
    return make_invoice_no(source_qtn_no=source_qtn_no)


def get_pricelist() -> dict[str, Any]:
    data = get_json("rsbcl:pricelist")
    if data and data.get("items"):
        return data
    if SEED_PRICELIST_PATH.exists():
        seeded = json.loads(SEED_PRICELIST_PATH.read_text(encoding="utf-8"))
        set_json("rsbcl:pricelist", seeded)
        return seeded
    return {"source": "empty", "updated_at": None, "total_items": 0, "items": []}


def save_pricelist(payload: dict[str, Any]) -> None:
    set_json("rsbcl:pricelist", payload)


def get_user_session(user_id: int) -> dict[str, Any]:
    sess = get_json(f"bot:session:{user_id}")
    return sess if isinstance(sess, dict) else {}


def save_user_session(user_id: int, session_data: dict[str, Any]) -> None:
    if isinstance(session_data.get("batch_queue"), list) and isinstance(session_data.get("draft"), dict):
        q = session_data["batch_queue"]
        idx = int(session_data.get("active_idx") or 0)
        if 0 <= idx < len(q):
            q[idx] = session_data["draft"]
    set_json(f"bot:session:{user_id}", session_data, ttl_sec=86400)


def clear_user_session(user_id: int) -> None:
    delete_key(f"bot:session:{user_id}")


def claim_update_id(update_id: int | str | None) -> bool:
    """
    Atomic idempotency lock for Telegram webhook `update_id` (TTL 120s).
    Returns True if first time seeing this update_id, False on duplicate retry.
    """
    if update_id is None:
        return True
    key = f"bot:upd:{update_id}"
    if not _upstash_configured():
        if key in _MEM_STORE:
            return False
        _MEM_STORE[key] = "1"
        return True
    res = _redis_cmd("SET", key, "1", "NX", "EX", 120)
    return bool(res == "OK" or res is True)


def save_recent_order(draft: dict[str, Any]) -> None:
    """Stores last 100 finalized orders (90 days) in Redis so any client's quotations/invoices can be loaded later."""
    billed_to = str(draft.get("billed_to") or "").strip()
    doc_no = str(draft.get("doc_no") or "").strip()
    doc_title = str(draft.get("doc_title") or "QUOTATION").upper()
    if not billed_to or not draft.get("items"):
        return

    source_qtn = str(draft.get("source_qtn_no") or "").strip()
    entry = {
        "doc_title": doc_title,
        "doc_no": doc_no,
        "billed_to": billed_to,
        "outlet_name": str(draft.get("outlet_name") or ""),
        "source_qtn_no": source_qtn,
        "status": str(draft.get("status") or ("INVOICED" if doc_title == "INVOICE" else "QUOTED")),
        "invoiced_doc_no": str(draft.get("invoiced_doc_no") or ""),
        "event_name": str(draft.get("event_name") or ""),
        "event_venue": str(draft.get("event_venue") or ""),
        "event_date": str(draft.get("event_date") or ""),
        "items": [dict(it) for it in draft.get("items", [])],
        "discount": float(draft.get("discount") or 0),
        "discount_percent": float(draft.get("discount_percent") or 0),
        "transportation": float(draft.get("transportation") or 0),
        "marketing_cost": float(draft.get("marketing_cost") or 0),
        "saved_at": datetime.now(IST).isoformat(),
    }

    existing = get_json("rsbcl:recent_orders")
    orders: list[dict[str, Any]] = list(existing) if isinstance(existing, list) else []
    base_doc = doc_no.split("-R")[0].lower() if doc_no else ""
    orders = [
        o for o in orders
        if not (
            base_doc
            and str(o.get("doc_title") or "QUOTATION").upper() == doc_title
            and str(o.get("doc_no") or "").split("-R")[0].lower() == base_doc
        )
    ]

    # Mark originating Quotation as INVOICED when its Invoice is finalized
    if doc_title == "INVOICE" and source_qtn:
        src_base = source_qtn.split("-R")[0].lower()
        for o in orders:
            if (
                str(o.get("doc_title") or "").upper() == "QUOTATION"
                and str(o.get("doc_no") or "").split("-R")[0].lower() == src_base
            ):
                o["status"] = "INVOICED"
                o["invoiced_doc_no"] = doc_no

    orders.insert(0, entry)
    set_json("rsbcl:recent_orders", orders[:100], ttl_sec=7776000)


def find_orders_for_company(
    query: str,
    doc_title: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Returns matching saved quotations/invoices ordered by match quality then recency.
    Optionally filters by `doc_title` ('QUOTATION' or 'INVOICE').
    """
    q = " ".join((query or "").lower().split())
    if not q:
        return []
    orders = get_json("rsbcl:recent_orders")
    if not isinstance(orders, list):
        return []

    target_title = doc_title.upper() if doc_title else None
    q_clean = re.sub(r"[^a-z0-9\s]+", " ", q).strip()
    q_toks = [
        t for t in q_clean.split()
        if len(t) >= 2 and t not in {"mr", "mrs", "ms", "shri", "dr", "ltd", "pvt", "private", "limited"}
    ]

    exact_hits: list[dict[str, Any]] = []
    sub_hits: list[dict[str, Any]] = []
    tok_hits: list[dict[str, Any]] = []

    for o in orders:
        if target_title and str(o.get("doc_title") or "QUOTATION").upper() != target_title:
            continue
        client = " ".join(str(o.get("billed_to") or "").lower().split())
        client_clean = re.sub(r"[^a-z0-9\s]+", " ", client).strip()
        doc_no = str(o.get("doc_no") or "").lower()
        if q == client or q == doc_no or (q_clean and q_clean == client_clean):
            exact_hits.append(o)
        elif len(q) >= 3 and (q in client or client in q or (q_clean and q_clean in client_clean)):
            sub_hits.append(o)
        elif q_toks and all(t in client_clean for t in q_toks):
            tok_hits.append(o)

    combined = exact_hits + sub_hits + tok_hits
    return combined[:limit]


def find_recent_order(query: str, doc_title: str | None = None) -> dict[str, Any] | None:
    """Looks up newest saved quotation/invoice matching client name or doc number."""
    hits = find_orders_for_company(query, doc_title=doc_title, limit=1)
    return hits[0] if hits else None
