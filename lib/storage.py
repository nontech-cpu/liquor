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
