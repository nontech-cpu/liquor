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

    resp = httpx.post(url, json=body, follow_redirects=True, timeout=12.0)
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
        "Marketing Cost", "Net Total", "Created By", "Ref Quotation No", "Status",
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
    return _append_local_orders([order])


def _append_local_orders(orders: list[dict[str, Any]]) -> dict[str, Any]:
    wb, created = _ensure_local_workbook()
    ts = datetime.now(IST).strftime("%d-%b-%Y %H:%M:%S")
    ws_sum = wb["Orders_Summary"]
    ws_items = wb["Order_Items"]

    # Ensure columns 16 & 17 headers exist on pre-existing workbooks
    if ws_sum.max_column < 17:
        ws_sum.cell(1, 16, "Ref Quotation No")
        ws_sum.cell(1, 17, "Status")

    for order in orders:
        items = order.get("items", [])
        products_summary = "\n".join(
            f"{i + 1}. {it['display_name']} ({it['pack_label']}) x {it['quantity']} @ ₹{it['mrp']}"
            for i, it in enumerate(items)
        )
        total_qty = sum(int(it.get("quantity", 0)) for it in items)
        doc_title = str(order.get("doc_title", "QUOTATION")).upper()
        src_qtn = str(order.get("source_qtn_no", "") or "")
        status = str(order.get("status") or ("INVOICED" if doc_title == "INVOICE" else "QUOTED"))

        ws_sum.append([
            ts,
            doc_title,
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
            src_qtn,
            status,
        ])
        r = ws_sum.max_row
        ws_sum.cell(r, 8).alignment = Alignment(wrap_text=True)
        for col in range(10, 15):
            ws_sum.cell(r, col).number_format = "₹#,##0.00"

        if doc_title == "INVOICE" and src_qtn:
            for prev_r in range(2, r):
                if str(ws_sum.cell(prev_r, 3).value or "") == src_qtn and str(ws_sum.cell(prev_r, 2).value or "").upper() == "QUOTATION":
                    ws_sum.cell(prev_r, 17, f"INVOICED ({order.get('doc_no', '')})")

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
    return {"ok": True, "local_path": str(LOCAL_SHEET_PATH), "created_now": created, "count": len(orders)}


def ensure_sheet_created() -> dict[str, Any]:
    if not sheets_configured():
        _, created = _ensure_local_workbook()
        return {"ok": True, "local_only": True, "local_path": str(LOCAL_SHEET_PATH), "created_now": created}
    return _post_bridge({"action": "init"})


def get_cached_sheet_url() -> str | None:
    return get_str("rsbcl:sheet_url")


def _build_order_payload(draft: dict[str, Any], created_by: str) -> dict[str, Any]:
    totals = compute_totals(draft)
    doc_title = str(draft.get("doc_title") or "QUOTATION").upper()
    return {
        "doc_title": doc_title,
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
        "source_qtn_no": draft.get("source_qtn_no", ""),
        "status": draft.get("status") or ("INVOICED" if doc_title == "INVOICE" else "QUOTED"),
    }


def log_order_to_sheet(draft: dict[str, Any], created_by: str) -> dict[str, Any]:
    order_payload = _build_order_payload(draft, created_by)
    if not sheets_configured():
        return _append_local_order(order_payload)
    return _post_bridge({"action": "append_order", "order": order_payload})


def log_batch_orders_to_sheet(drafts: list[dict[str, Any]], created_by: str) -> dict[str, Any]:
    """
    Logs 1..N multi-outlet orders to Google Sheets in a single `batch_append_orders` call.
    Automatically falls back to per-order `append_order` if an older Apps Script version returns Unknown action.
    """
    payloads = [_build_order_payload(d, created_by) for d in drafts]
    if not payloads:
        return {"ok": True, "count": 0}
    if not sheets_configured():
        return _append_local_orders(payloads)
    res = _post_bridge({"action": "batch_append_orders", "orders": payloads})
    if not res.get("ok") and "unknown action" in str(res.get("error") or "").lower():
        last_res: dict[str, Any] = {"ok": False, "error": "empty"}
        for p in payloads:
            last_res = _post_bridge({"action": "append_order", "order": p})
            if not last_res.get("ok"):
                return last_res
        return {**last_res, "count": len(payloads), "fallback_single": True}
    return res


def lookup_orders_from_sheet(
    client_query: str,
    doc_title: str | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """
    Fetches up to `limit` matching orders (newest first) for `client_query` from Google Sheets
    (or local Excel preview), optionally filtered by `doc_title` ('QUOTATION' / 'INVOICE').
    """
    q = " ".join((client_query or "").strip().lower().split())
    if not q:
        return []
    want_title = doc_title.upper() if doc_title else None

    if not sheets_configured():
        if not LOCAL_SHEET_PATH.exists():
            return []
        try:
            wb = openpyxl.load_workbook(LOCAL_SHEET_PATH, data_only=True)
            ws_sum = wb["Orders_Summary"]
            ws_items = wb["Order_Items"]
            all_items = list(ws_items.iter_rows(min_row=2, values_only=True))
            matched_rows = []
            for row in list(ws_sum.iter_rows(min_row=2, values_only=True))[::-1]:
                r_title = str(row[1] or "QUOTATION").upper().strip()
                if want_title and r_title != want_title:
                    continue
                client = " ".join(str(row[3] or "").lower().split())
                doc_no = str(row[2] or "").lower()
                if q in client or client in q or q == doc_no:
                    matched_rows.append(row)
                    if len(matched_rows) >= limit:
                        break
            out: list[dict[str, Any]] = []
            for mr in matched_rows:
                doc_no_val = str(mr[2] or "")
                items = []
                for ir in all_items:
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
                out.append({
                    "saved_at": str(mr[0] or ""),
                    "doc_title": str(mr[1] or "QUOTATION"),
                    "doc_no": doc_no_val,
                    "billed_to": str(mr[3] or ""),
                    "event_name": str(mr[4] or ""),
                    "event_venue": str(mr[5] or ""),
                    "event_date": str(mr[6] or ""),
                    "discount": float(mr[10] or 0.0),
                    "discount_percent": 0.0,
                    "transportation": float(mr[11] or 0.0),
                    "marketing_cost": float(mr[12] or 0.0),
                    "source_qtn_no": str(mr[15] if len(mr) > 15 and mr[15] else ""),
                    "status": str(mr[16] if len(mr) > 16 and mr[16] else ""),
                    "items": items,
                })
            return out
        except Exception:
            return []

    try:
        payload: dict[str, Any] = {"action": "find_orders", "query": client_query, "limit": limit}
        if want_title:
            payload["doc_title"] = want_title
        res = _post_bridge(payload)
        if res.get("ok") and res.get("found"):
            if isinstance(res.get("orders"), list):
                return res["orders"]
            if isinstance(res.get("order"), dict):
                return [res["order"]]
    except Exception:
        return []
    return []


def lookup_order_from_sheet(client_query: str, doc_title: str | None = None) -> dict[str, Any] | None:
    """Fetches newest matching order for `client_query` from Google Sheets (or local Excel preview)."""
    hits = lookup_orders_from_sheet(client_query, doc_title=doc_title, limit=1)
    return hits[0] if hits else None


def sync_pricelist_to_sheet(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Pushes latest RSBCL pricelist items into the `RSBCL_Pricelist` tab on Google Sheets."""
    if not sheets_configured() or not items:
        return {"ok": False, "skipped": True}
    try:
        return _post_bridge({"action": "sync_pricelist", "items": items})
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
