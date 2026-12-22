"""
Rajasthan IEMS Approved Rate List Live Sync (Linux/Vercel-safe, Zero LLM).

Uses the bundled official Rajasthan IEMS certificate chain (`certs/iems_ca.pem`)
combined with standard HTTPS verification so it works seamlessly on Vercel Linux (`bom1`).
"""

from __future__ import annotations

import io
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import certifi
import httpx
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from lib.sheets_client import sync_pricelist_to_sheet
from lib.storage import get_pricelist, save_pricelist

BASE_DIR = Path(__file__).resolve().parent.parent
CA_BUNDLE_PATH = BASE_DIR / "certs" / "iems_ca.pem"

IEMS_PAGE_URL = "https://iems.rajasthan.gov.in/ApprovedRateList/ApprovedRateList/ApprovedRateList"
IEMS_JSON_URL = "https://iems.rajasthan.gov.in/ApprovedRateList/ApprovedRateList/ApprovedRateGridList?type=0"

IST = timezone(timedelta(hours=5, minutes=30))

_TRAILING_PACK_RE = re.compile(
    r"\s*\((?:\d+\s*ml(?:\s*\([^)]*\))?|nips?|pints?|quarts?|cans?|bottles?|pet|\d+\s*ml\*\d+)\)\s*$",
    re.IGNORECASE,
)


def clean_display_name(raw_name: str) -> str:
    name = (raw_name or "").replace("\xa0", " ").strip().lstrip(".").strip()
    cleaned = _TRAILING_PACK_RE.sub("", name).strip()
    cleaned = re.sub(r"\s*\(\d+\s*ml\s*\([^)]*\)\)\s*$", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned or name


def parse_pack_ml(val: Any) -> int:
    if isinstance(val, (int, float)):
        return int(round(val))
    m = re.search(r"(\d+)", str(val or ""))
    return int(m.group(1)) if m else 0


def _get_verify_bundle() -> str:
    return str(CA_BUNDLE_PATH) if CA_BUNDLE_PATH.exists() else certifi.where()


def fetch_iems_items(timeout_sec: float = 25.0) -> list[dict[str, Any]]:
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": IEMS_PAGE_URL,
    }
    resp = httpx.get(
        IEMS_JSON_URL,
        headers=headers,
        verify=_get_verify_bundle(),
        timeout=timeout_sec,
    )
    resp.raise_for_status()
    raw_data = resp.json().get("data", [])
    if not isinstance(raw_data, list) or not raw_data:
        raise RuntimeError("Rajasthan IEMS API returned empty list.")

    items: list[dict[str, Any]] = []
    for idx, rec in enumerate(raw_data, start=1):
        brand = str(rec.get("BrandName") or "").replace("\xa0", " ").strip()
        mrp = rec.get("MRP")
        if not brand or mrp is None:
            continue
        pack_ml = parse_pack_ml(rec.get("Packing"))
        items.append({
            "srn": int(rec.get("SerialNo") or idx),
            "type": str(rec.get("Type") or "").strip().upper(),
            "brand_name": brand,
            "display_name": clean_display_name(brand),
            "company_name": str(rec.get("SuplierName") or "").replace("\xa0", " ").strip(),
            "pack_size": pack_ml,
            "pack_label": f"{pack_ml}ML" if pack_ml > 0 else "",
            "mrp": round(float(mrp), 2),
            "msp": round(float(rec.get("MSP") or 0.0), 2),
        })
    return items


def _item_key(it: dict[str, Any]) -> tuple[str, int]:
    return (it["brand_name"].strip().upper(), int(it["pack_size"]))


def sync_rsbcl_prices() -> dict[str, Any]:
    old_payload = get_pricelist()
    old_map = {_item_key(it): it for it in old_payload.get("items", [])}

    live_items = fetch_iems_items()
    dedup_map: dict[tuple[str, int], dict[str, Any]] = {}
    for it in live_items:
        dedup_map[_item_key(it)] = it

    sorted_items = sorted(
        dedup_map.values(),
        key=lambda x: (x["type"], x["display_name"].upper(), x["pack_size"]),
    )
    for idx, it in enumerate(sorted_items, start=1):
        it["srn"] = idx

    added = []
    updated = []
    for k, it in dedup_map.items():
        if k not in old_map:
            added.append({"brand_name": it["brand_name"], "pack_size": it["pack_size"], "mrp": it["mrp"]})
        else:
            old_mrp = float(old_map[k]["mrp"])
            new_mrp = float(it["mrp"])
            if abs(old_mrp - new_mrp) > 0.001:
                updated.append({
                    "brand_name": it["brand_name"],
                    "pack_size": it["pack_size"],
                    "old_mrp": old_mrp,
                    "new_mrp": new_mrp,
                })

    removed_count = sum(1 for k in old_map if k not in dedup_map)
    now_iso = datetime.now(IST).isoformat(timespec="seconds")

    save_pricelist({
        "source": IEMS_JSON_URL,
        "updated_at": now_iso,
        "total_items": len(sorted_items),
        "items": sorted_items,
    })
    sheet_sync = sync_pricelist_to_sheet(sorted_items)

    return {
        "synced_at": now_iso,
        "total_items": len(sorted_items),
        "added_count": len(added),
        "updated_count": len(updated),
        "removed_count": removed_count,
        "sheet_synced": bool(sheet_sync.get("ok")),
        "sample_updated": updated[:10],
        "sample_added": added[:10],
    }


def export_pricelist_excel_bytes() -> bytes:
    """Generates an up-to-date RSBCL Priclist.xlsx in memory for Telegram download."""
    payload = get_pricelist()
    items = payload.get("items", [])

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    headers = ["SRN", "TYPE", "BRAND NAME", "COMPANY NAME", "PACK SIZE", "MRP "]
    ws.append(headers)

    hdr_fill = PatternFill("solid", fgColor="111111")
    hdr_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    for col in range(1, 7):
        c = ws.cell(1, col)
        c.fill = hdr_fill
        c.font = hdr_font
        c.alignment = Alignment(horizontal="center", vertical="center")

    for idx, it in enumerate(items, start=1):
        ws.append([idx, it["type"], it["brand_name"], it["company_name"], it["pack_size"], it["mrp"]])

    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 58
    ws.column_dimensions["D"].width = 36
    ws.column_dimensions["E"].width = 12
    ws.column_dimensions["F"].width = 12
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
