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
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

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


def next_doc_no(doc_title: str = "QUOTATION") -> str:
    prefix = "QTN" if str(doc_title).upper() == "QUOTATION" else "INV"
    year = datetime.now().year
    key = f"rsbcl:counter:{prefix}-{year}"
    if not _upstash_configured():
        nxt = int(_MEM_STORE.get(key, 0)) + 1
        _MEM_STORE[key] = nxt
        return f"{prefix}-{year}-{nxt:03d}"
    nxt = int(_redis_cmd("INCR", key))
    return f"{prefix}-{year}-{nxt:03d}"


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
    """Stores last 30 finalized orders in Redis so any client's bill can be loaded later."""
    billed_to = str(draft.get("billed_to") or "").strip()
    doc_no = str(draft.get("doc_no") or "").strip()
    if not billed_to or not draft.get("items"):
        return

    entry = {
        "doc_title": str(draft.get("doc_title") or "QUOTATION"),
        "doc_no": doc_no,
        "billed_to": billed_to,
        "event_name": str(draft.get("event_name") or ""),
        "event_venue": str(draft.get("event_venue") or ""),
        "event_date": str(draft.get("event_date") or ""),
        "items": [dict(it) for it in draft.get("items", [])],
        "discount": float(draft.get("discount") or 0),
        "discount_percent": float(draft.get("discount_percent") or 0),
        "transportation": float(draft.get("transportation") or 0),
        "marketing_cost": float(draft.get("marketing_cost") or 0),
        "saved_at": datetime.now().isoformat(),
    }

    existing = get_json("rsbcl:recent_orders")
    orders: list[dict[str, Any]] = list(existing) if isinstance(existing, list) else []
    base_doc = doc_no.split("-R")[0] if doc_no else ""
    orders = [
        o for o in orders
        if (not base_doc or str(o.get("doc_no") or "").split("-R")[0] != base_doc)
    ]
    orders.insert(0, entry)
    set_json("rsbcl:recent_orders", orders[:30], ttl_sec=2592000)


def find_recent_order(query: str) -> dict[str, Any] | None:
    """Looks up newest saved quotation/invoice matching client name or doc number (exact match first)."""
    q = " ".join((query or "").lower().split())
    if not q:
        return None
    orders = get_json("rsbcl:recent_orders")
    if not isinstance(orders, list):
        return None

    # Pass 1: Exact client name or exact doc number match
    for o in orders:
        client = " ".join(str(o.get("billed_to") or "").lower().split())
        doc_no = str(o.get("doc_no") or "").lower()
        if q == client or q == doc_no:
            return o

    # Pass 2: Substring match
    if len(q) >= 3:
        for o in orders:
            client = " ".join(str(o.get("billed_to") or "").lower().split())
            if q in client or client in q:
                return o

    # Pass 3: Token overlap fallback (e.g. 'Rakesh' matching 'Mr. Rakesh Kumar')
    q_toks = [t for t in q.replace(".", " ").split() if len(t) >= 3 and t not in {"mr", "mrs", "ms", "shri", "dr"}]
    if not q_toks:
        return None
    for o in orders:
        client = " ".join(str(o.get("billed_to") or "").lower().replace(".", " ").split())
        if all(t in client for t in q_toks):
            return o
    return None
