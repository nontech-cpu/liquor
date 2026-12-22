"""
Client for Google Apps Script Sheet Bridge (auto-creates sheet on first call + appends orders).
Also saves a local `local_orders_preview.xlsx` (identical columns/tabs) when running locally
before `GOOGLE_SHEET_WEBHOOK_URL` is configured.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from lib.pdf_reportlab import compute_totals
from lib.storage import get_str, set_str

BASE_DIR = Path(__file__).resolve().parent.parent
LOCAL_SHEET_PATH = BASE_DIR / "local_orders_preview.xlsx"
IST = timezone(timedelta(hours=5, minutes=30))


def sheets_configured() -> bool:
    url = os.getenv("GOOGLE_SHEET_WEBHOOK_URL", "").strip()
    return bool(url and "XXXX" not in url)


def _post_bridge(payload: dict[str, Any]) -> dict[str, Any]:
    url = os.getenv("GOOGLE_SHEET_WEBHOOK_URL", "").strip()
    if not url:
        return {"ok": False, "error": "GOOGLE_SHEET_WEBHOOK_URL not configured"}
    secret = os.getenv("SHEETS_WEBHOOK_SECRET", "").strip()
    body = dict(payload)
    body["secret"] = secret

    resp = httpx.post(url, json=body, follow_redirects=True, timeout=20.0)
    resp.raise_for_status()
    data = resp.json()
    if data.get("ok") and data.get("sheet_url"):
        set_str("rsbcl:sheet_url", str(data["sheet_url"]))
    return data


def _ensure_local_workbook() -> tuple[openpyxl.Workbook, bool]:
    if LOCAL_SHEET_PATH.exists():
        return openpyxl.load_workbook(LOCAL_SHEET_PATH), False

    wb = openpyxl.Workbook()
    ws_sum = wb.active
    ws_sum.title = "Orders_Summary"
    sum_headers = [
        "Timestamp", "Doc Type", "Quotation / Invoice No", "Billed To",
        "Event Name", "Event Venue", "Event Date", "Products Ordered",
        "Total Qty", "Gross Amount", "Discount", "Transportation",
        "Marketing Cost", "Net Total", "Created By",
    ]
    ws_sum.append(sum_headers)
    _style_header(ws_sum, len(sum_headers))
    ws_sum.column_dimensions["A"].width = 20
    ws_sum.column_dimensions["C"].width = 20
    ws_sum.column_dimensions["D"].width = 28
    ws_sum.column_dimensions["H"].width = 42

    ws_items = wb.create_sheet("Order_Items")
    item_headers = [
        "Timestamp", "Quotation / Invoice No", "Billed To", "Event Date",
        "Sr No", "Product Name", "Pack Size", "Quantity", "Rate (MRP)", "Line Amount",
    ]
    ws_items.append(item_headers)
    _style_header(ws_items, len(item_headers))
    ws_items.column_dimensions["A"].width = 20
    ws_items.column_dimensions["C"].width = 26
    ws_items.column_dimensions["F"].width = 36

    wb.save(LOCAL_SHEET_PATH)
    return wb, True


def _style_header(ws, n_cols: int) -> None:
    fill = PatternFill("solid", fgColor="111111")
    font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    for col in range(1, n_cols + 1):
        c = ws.cell(1, col)
        c.fill = fill
        c.font = font
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"


def ensure_local_sheet_bytes() -> tuple[bytes, bool]:
    _, created = _ensure_local_workbook()
    return LOCAL_SHEET_PATH.read_bytes(), created


def _append_local_order(order: dict[str, Any]) -> dict[str, Any]:
    wb, created = _ensure_local_workbook()
    ts = datetime.now(IST).strftime("%d-%b-%Y %H:%M:%S")
    ws_sum = wb["Orders_Summary"]
    ws_items = wb["Order_Items"]

    items = order.get("items", [])
    products_summary = "\n".join(
        f"{i + 1}. {it['display_name']} ({it['pack_label']}) x {it['quantity']} @ ₹{it['mrp']}"
        for i, it in enumerate(items)
    )
    total_qty = sum(int(it.get("quantity", 0)) for it in items)

    ws_sum.append([
        ts,
        order.get("doc_title", "QUOTATION"),
        order.get("doc_no", ""),
        order.get("billed_to", ""),
        order.get("event_name", ""),
        order.get("event_venue", ""),
        order.get("event_date", ""),
        products_summary,
        total_qty,
        float(order.get("gross_amount", 0)),
        float(order.get("discount", 0)),
        float(order.get("transportation", 0)),
        float(order.get("marketing_cost", 0)),
        float(order.get("total_amount", 0)),
        order.get("created_by", ""),
    ])
    r = ws_sum.max_row
    ws_sum.cell(r, 8).alignment = Alignment(wrap_text=True)
    for col in range(10, 15):
        ws_sum.cell(r, col).number_format = "₹#,##0.00"

    for idx, it in enumerate(items, start=1):
        qty = int(it.get("quantity", 0))
        rate = float(it.get("mrp", 0))
        ws_items.append([
            ts,
            order.get("doc_no", ""),
            order.get("billed_to", ""),
            order.get("event_date", ""),
            idx,
            it.get("display_name", ""),
            it.get("pack_label", ""),
            qty,
            rate,
            qty * rate,
        ])
        ir = ws_items.max_row
        ws_items.cell(ir, 9).number_format = "₹#,##0.00"
        ws_items.cell(ir, 10).number_format = "₹#,##0.00"

    wb.save(LOCAL_SHEET_PATH)
    return {"ok": True, "local_path": str(LOCAL_SHEET_PATH), "created_now": created}


def ensure_sheet_created() -> dict[str, Any]:
    if not sheets_configured():
        _, created = _ensure_local_workbook()
        return {"ok": True, "local_only": True, "local_path": str(LOCAL_SHEET_PATH), "created_now": created}
    return _post_bridge({"action": "init"})


def get_cached_sheet_url() -> str | None:
    return get_str("rsbcl:sheet_url")


def log_order_to_sheet(draft: dict[str, Any], created_by: str) -> dict[str, Any]:
    totals = compute_totals(draft)
    order_payload = {
        "doc_title": draft.get("doc_title", "QUOTATION"),
        "doc_no": draft.get("doc_no", ""),
        "billed_to": draft.get("billed_to", ""),
        "event_name": draft.get("event_name", ""),
        "event_venue": draft.get("event_venue", ""),
        "event_date": draft.get("event_date", ""),
        "items": draft.get("items", []),
        "gross_amount": totals["gross"],
        "discount": totals["discount"],
        "transportation": totals["transport"],
        "marketing_cost": totals["marketing"],
        "total_amount": totals["total"],
        "created_by": created_by,
    }
    if not sheets_configured():
        return _append_local_order(order_payload)
    return _post_bridge({"action": "append_order", "order": order_payload})


def lookup_order_from_sheet(client_query: str) -> dict[str, Any] | None:
    """
    Fetches the latest matching order for `client_query` from Google Sheets (or local Excel preview).
    Returns normalized order dict or None if unavailable / not found.
    """
    q = " ".join((client_query or "").strip().lower().split())
    if not q:
        return None

    if not sheets_configured():
        if not LOCAL_SHEET_PATH.exists():
            return None
        try:
            wb = openpyxl.load_workbook(LOCAL_SHEET_PATH, data_only=True)
            ws_sum = wb["Orders_Summary"]
            ws_items = wb["Order_Items"]
            matched_row = None
            for row in list(ws_sum.iter_rows(min_row=2, values_only=True))[::-1]:
                client = " ".join(str(row[3] or "").lower().split())
                doc_no = str(row[2] or "").lower()
                if q in client or client in q or q == doc_no:
                    matched_row = row
                    break
            if not matched_row:
                return None
            doc_no_val = str(matched_row[2] or "")
            items = []
            for ir in ws_items.iter_rows(min_row=2, values_only=True):
                if str(ir[1] or "") == doc_no_val:
                    pack_lbl = str(ir[6] or "")
                    pack_sz = int("".join(ch for ch in pack_lbl if ch.isdigit()) or 0)
                    items.append({
                        "display_name": str(ir[5] or ""),
                        "pack_label": pack_lbl,
                        "pack_size": pack_sz,
                        "quantity": int(ir[7] or 1),
                        "mrp": float(ir[8] or 0.0),
                    })
            return {
                "doc_title": str(matched_row[1] or "QUOTATION"),
                "doc_no": doc_no_val,
                "billed_to": str(matched_row[3] or ""),
                "event_name": str(matched_row[4] or ""),
                "event_venue": str(matched_row[5] or ""),
                "event_date": str(matched_row[6] or ""),
                "discount": float(matched_row[10] or 0.0),
                "discount_percent": 0.0,
                "transportation": float(matched_row[11] or 0.0),
                "marketing_cost": float(matched_row[12] or 0.0),
                "items": items,
            }
        except Exception:
            return None

    try:
        res = _post_bridge({"action": "find_order", "query": client_query})
        if res.get("ok") and res.get("found") and isinstance(res.get("order"), dict):
            return res["order"]
    except Exception:
        return None
    return None


def sync_pricelist_to_sheet(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Pushes latest RSBCL pricelist items into the `RSBCL_Pricelist` tab on Google Sheets."""
    if not sheets_configured() or not items:
        return {"ok": False, "skipped": True}
    try:
        return _post_bridge({"action": "sync_pricelist", "items": items})
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
