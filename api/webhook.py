"""
Vercel Serverless Telegram Webhook Handler (`POST /api/webhook`).

Zero-LLM, strictly whitelisted to ALLOWED_USER_IDS, backed by Upstash Redis,
ReportLab Design #3 PDF generator, and auto-created Google Sheets order logging.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

# Ensure `lib/` is importable on Vercel
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib import telegram_api as tg
from lib.brand_matcher import parse_and_match_lines, search_brands
from lib.iems_sync import export_pricelist_excel_bytes, sync_rsbcl_prices
from lib.pdf_reportlab import compute_totals, format_inr, generate_pdf_bytes, number_to_words_inr
from lib.sheets_client import (
    ensure_local_sheet_bytes,
    ensure_sheet_created,
    get_cached_sheet_url,
    log_order_to_sheet,
    sheets_configured,
)
from lib.storage import (
    clear_user_session,
    get_pricelist,
    get_user_session,
    next_doc_no,
    save_user_session,
)

IST = timezone(timedelta(hours=5, minutes=30))


def get_allowed_user_ids() -> set[int]:
    raw = os.getenv("ALLOWED_USER_IDS", "")
    out: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if p.isdigit():
            out.add(int(p))
    return out


def is_authorized(user_id: int | None) -> bool:
    return user_id is not None and user_id in get_allowed_user_ids()


def _new_draft() -> dict[str, Any]:
    default_title = os.getenv("DEFAULT_DOC_TITLE", "QUOTATION").strip().upper()
    if default_title not in {"QUOTATION", "INVOICE"}:
        default_title = "QUOTATION"
    return {
        "doc_title": default_title,
        "doc_no": "",
        "billed_to": "",
        "billed_extra": "",
        "event_name": "",
        "event_venue": "",
        "event_date": "",
        "items": [],
        "discount": 0.0,
        "transportation": 0.0,
        "marketing_cost": 0.0,
        "pending_matches": [],
        "edit_target": None,
        "asked_charges": False,
    }


def _format_confirmation_text(draft: dict[str, Any]) -> str:
    totals = compute_totals(draft)
    items = draft.get("items", [])
    doc_title = draft.get("doc_title", "QUOTATION")

    lines = [
        f"📋 *CONFIRMATION SUMMARY ({doc_title})*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"👤 *Billed To:* {draft.get('billed_to') or '-'}",
        f"🎪 *Event Name:* {draft.get('event_name') or '-'}",
        f"📍 *Event Venue:* {draft.get('event_venue') or '-'}",
        f"📅 *Event Date:* {draft.get('event_date') or '-'}",
        "",
        "*Items (Latest RSBCL MRP):*",
    ]

    if not items:
        lines.append("_No items added yet._")
    else:
        for idx, it in enumerate(items, start=1):
            amt = float(it["mrp"]) * int(it["quantity"])
            lines.append(
                f"{idx}. *{it['display_name']}*\n"
                f"    `{it['pack_label']}` | Qty: `{it['quantity']}` × `{format_inr(it['mrp'])}` = *{format_inr(amt)}*"
            )

    lines.extend([
        "",
        f"Gross Amount: `{format_inr(totals['gross'])}`",
        f"Discount: `{format_inr(totals['discount'])}`",
        f"Transportation: `{format_inr(totals['transport'])}`",
        f"Marketing Cost: `{format_inr(totals['marketing'])}`",
        f"💰 *TOTAL AMOUNT: {format_inr(totals['total'])}*",
        f"📝 _{number_to_words_inr(int(round(totals['total'])))}_",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Check karein — kuch edit karna hai ya PDF generate karein?",
    ])
    return "\n".join(lines)


def _confirmation_keyboard(draft: dict[str, Any]) -> dict[str, Any]:
    other_title = "INVOICE" if draft.get("doc_title") == "QUOTATION" else "QUOTATION"
    return {
        "inline_keyboard": [
            [{"text": "✅ Confirm & Generate PDF", "callback_data": "confirm:generate"}],
            [
                {"text": "✏️ Edit Item", "callback_data": "edit:menu_items"},
                {"text": "➕ Add Item", "callback_data": "edit:add_item"},
            ],
            [
                {"text": "💰 Edit Charges/Discount", "callback_data": "edit:charges"},
                {"text": "📝 Edit Client/Event", "callback_data": "edit:client"},
            ],
            [
                {"text": f"🔄 Switch to {other_title}", "callback_data": f"edit:toggle_title:{other_title}"},
                {"text": "❌ Cancel", "callback_data": "confirm:cancel"},
            ],
        ]
    }


def _send_confirmation(chat_id: int, draft: dict[str, Any], message_id: int | None = None) -> None:
    text = _format_confirmation_text(draft)
    kb = _confirmation_keyboard(draft)
    if message_id is not None:
        tg.edit_message_text(chat_id, message_id, text, reply_markup=kb)
    else:
        tg.send_message(chat_id, text, reply_markup=kb)


def _send_cart_and_continue(chat_id: int, user_id: int, sess: dict[str, Any]) -> None:
    """Shows current items cart and lets user type more brands OR click Done -> Charges."""
    draft = sess["draft"]
    items = draft.get("items", [])
    sess["state"] = "ASK_ITEMS"
    save_user_session(user_id, sess)

    lines = [f"🛒 *Added Items ({len(items)}):*"]
    for i, it in enumerate(items, start=1):
        amt = float(it["mrp"]) * int(it["quantity"])
        lines.append(f"{i}. *{it['display_name']}* (`{it['pack_label']}`) × `{it['quantity']}` = {format_inr(amt)}")

    lines.append(
        "\n➕ *Aur item add karne ke liye* brand likhein (e.g. `100 pipers 750ml 12`),\n"
        "ya neeche *Done / Next* button dabayein:"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "➡️ Done Adding Items (Next: Charges)", "callback_data": "items:done"}],
            [{"text": "↩️ Undo Last Item", "callback_data": "items:undo"}],
        ]
    }
    tg.send_message(chat_id, "\n".join(lines), reply_markup=kb)


def _process_next_ambiguous_or_confirm(chat_id: int, user_id: int, sess: dict[str, Any]) -> None:
    draft = sess["draft"]
    pending = draft.get("pending_matches", [])
    if not pending:
        if draft.get("asked_charges"):
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
        else:
            _send_cart_and_continue(chat_id, user_id, sess)
        return

    entry = pending[0]
    cands = entry["candidates"]
    if not cands:
        sess["state"] = "WAIT_MANUAL_SEARCH"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            f"⚠️ *'{entry['raw_line']}'* ke liye price list mein koi exact match nahi mila.\n"
            "Brand ka naam thoda clear likhein (ya `skip` likhein):",
        )
        return

    kb = []
    for idx, c in enumerate(cands[:5]):
        label = f"{c['display_name']} ({c['pack_label']}) - ₹{c['mrp']:.0f}"[:60]
        kb.append([{"text": label, "callback_data": f"pick:{idx}"}])
    kb.append([{"text": "⏭ Skip This Item", "callback_data": "pick:skip"}])

    sess["state"] = "WAIT_PICK"
    save_user_session(user_id, sess)
    tg.send_message(
        chat_id,
        f"🔍 *'{entry['raw_line']}'* ke liye multiple variants mile (Qty: `{entry['quantity']}`).\nSahi option select karein:",
        reply_markup={"inline_keyboard": kb},
    )


def _apply_charges_text(draft: dict[str, Any], text: str) -> None:
    low = text.lower()
    if any(k in low for k in ("discount", "transport", "marketing")):
        m_d = re.search(r"discount\s*[:=]?\s*(\d+(?:\.\d+)?)", low)
        m_t = re.search(r"transport(?:ation)?\s*[:=]?\s*(\d+(?:\.\d+)?)", low)
        m_m = re.search(r"marketing(?:\s*cost)?\s*[:=]?\s*(\d+(?:\.\d+)?)", low)
        if m_d:
            draft["discount"] = float(m_d.group(1))
        if m_t:
            draft["transportation"] = float(m_t.group(1))
        if m_m:
            draft["marketing_cost"] = float(m_m.group(1))
    else:
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)]
        if len(nums) >= 1:
            draft["discount"] = nums[0]
        if len(nums) >= 2:
            draft["transportation"] = nums[1]
        if len(nums) >= 3:
            draft["marketing_cost"] = nums[2]


def _handle_message(msg: dict[str, Any]) -> None:
    user = msg.get("from") or {}
    user_id = user.get("id")
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return

    if not is_authorized(user_id):
        tg.send_message(chat_id, "Access Denied: Yeh private bot sirf authorized owner/staff ke liye hai.")
        return

    cmd = text.split()[0].lower().split("@")[0] if text.startswith("/") else ""

    if cmd in {"/start", "/help"}:
        catalog = get_pricelist()
        sheet_url = get_cached_sheet_url() or "_Pehle quotation par auto-create hogi_"
        tg.send_message(
            chat_id,
            "🍾 *SWAROOP SINGH BHATI — Quotation Bot (Cloud)*\n\n"
            f"Loaded Catalog: `{catalog.get('total_items', 0)}` approved brands\n"
            f"Last Govt Sync: `{catalog.get('updated_at', 'N/A')}`\n"
            f"Google Sheet: {sheet_url}\n\n"
            "*Commands:*\n"
            "• `/new` — Naya Quotation / Invoice banayein\n"
            "• `/search <brand>` — Latest RSBCL MRP check karein\n"
            "• `/sheet` — Google Sheet link dekhein / create karein\n"
            "• `/exportexcel` — Latest synced Excel download karein\n"
            "• `/syncprices` — Rajasthan IEMS se live prices sync karein\n"
            "• `/status` — System status dekhein\n"
            "• `/cancel` — Current draft cancel karein",
        )
        return

    if cmd == "/status":
        catalog = get_pricelist()
        sheet_url = get_cached_sheet_url() or "Not created yet (run /sheet)"
        tg.send_message(
            chat_id,
            "📊 *System Status*\n"
            f"• Catalog Items: `{catalog.get('total_items', 0)}`\n"
            f"• Last Synced: `{catalog.get('updated_at', 'N/A')}`\n"
            f"• Auto-Sync Schedule: `Every 7 Days` (Vercel Cron)\n"
            f"• Authorized Users: `{len(get_allowed_user_ids())}`\n"
            f"• Google Sheet: {sheet_url}",
        )
        return

    if cmd == "/sheet":
        if not sheets_configured():
            xlsx_bytes, _ = ensure_local_sheet_bytes()
            tg.send_document(
                chat_id,
                "Swaroop_Orders_Sheet_Preview.xlsx",
                xlsx_bytes,
                caption=(
                    "📊 Local Orders Sheet Preview (Orders_Summary + Order_Items)\n\n"
                    "Live Google Sheet connect karne ke liye sheets_bridge.gs deploy karke "
                    "GOOGLE_SHEET_WEBHOOK_URL .env mein daalein!"
                ),
                parse_mode="",
            )
            return
        res = ensure_sheet_created()
        if res.get("ok") and res.get("sheet_url"):
            s_url = res["sheet_url"]
            prefix = "🆕 Nayi Google Sheet create ho gayi hai!" if res.get("created_now") else "📊 Aapki Live Google Sheet Ready Hai:"
            tg.send_message(
                chat_id,
                f"{prefix}\n\n{s_url}",
                parse_mode="",
                reply_markup={"inline_keyboard": [[{"text": "📊 Open Google Sheet", "url": s_url}]]},
            )
        else:
            tg.send_message(chat_id, f"❌ Google Sheet error: {res.get('error')}", parse_mode="")
        return

    if cmd == "/exportexcel":
        xlsx_bytes = export_pricelist_excel_bytes()
        tg.send_document(
            chat_id,
            "RSBCL_Pricelist_Latest.xlsx",
            xlsx_bytes,
            caption="📥 Latest Rajasthan IEMS synced RSBCL Price List",
        )
        return

    if cmd == "/search":
        query = text[len(text.split()[0]):].strip()
        if not query:
            tg.send_message(chat_id, "Usage: `/search budweiser 330` ya `/search 100 pipers`")
            return
        catalog = get_pricelist()
        matches = parse_and_match_lines(query, catalog.get("items", []))
        cands = matches[0]["candidates"] if matches else search_brands(query, catalog.get("items", []), limit=8)
        if not cands:
            tg.send_message(chat_id, f"Koi match nahi mila for `{query}`.")
            return
        lines = [f"🔍 *Results for `{query}`:*"]
        for i, c in enumerate(cands[:8], start=1):
            lines.append(f"{i}. *{c['display_name']}* (`{c['pack_label']}`, {c['type']}) → *₹{c['mrp']:.2f}*")
        tg.send_message(chat_id, "\n".join(lines))
        return

    if cmd == "/syncprices":
        tg.send_message(chat_id, "🔄 Rajasthan IEMS govt website se latest RSBCL price list fetch ho rahi hai...")
        try:
            summary = sync_rsbcl_prices()
            reply = (
                "✅ *Price List Updated Successfully!*\n"
                f"• Total Brands: `{summary['total_items']}`\n"
                f"• New Added: `{summary['added_count']}`\n"
                f"• MRP Changed: `{summary['updated_count']}`\n"
                f"• Synced At: `{summary['synced_at']}`"
            )
            if summary["sample_updated"]:
                reply += "\n\n*Sample MRP Updates:*"
                for u in summary["sample_updated"][:5]:
                    reply += f"\n• {u['brand_name']}: ₹{u['old_mrp']:.0f} → *₹{u['new_mrp']:.0f}*"
            tg.send_message(chat_id, reply)
        except Exception as exc:
            tg.send_message(chat_id, f"❌ Sync failed: `{exc}`")
        return

    if cmd == "/cancel":
        clear_user_session(user_id)
        tg.send_message(chat_id, "❌ Current draft cancel ho gaya. Naya shuru karne ke liye `/new` likhein.")
        return

    if cmd == "/new":
        sess = {"state": "ASK_BILLED_TO", "draft": _new_draft()}
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "🆕 *Naya Quotation Shuru*\n\n"
            "Step 1/5: *BILLED TO* (Client / Company ka naam) likhein:\n"
            "_(Example: Anheuser Busch InBev India Limited)_",
        )
        return

    # Non-command text -> drive wizard state
    sess = get_user_session(user_id)
    state = sess.get("state")
    if not state:
        tg.send_message(chat_id, "Naya quotation banane ke liye `/new` likhein ya price check karne ke liye `/search <brand>`.")
        return

    draft = sess.setdefault("draft", _new_draft())

    if state == "ASK_BILLED_TO":
        draft["billed_to"] = text
        sess["state"] = "ASK_EVENT_NAME"
        save_user_session(user_id, sess)
        tg.send_message(chat_id, "Step 2/5: *Event Name* likhein (ya `-` likh kar skip karein):")
        return

    if state == "ASK_EVENT_NAME":
        draft["event_name"] = "" if text == "-" else text
        sess["state"] = "ASK_EVENT_VENUE"
        save_user_session(user_id, sess)
        tg.send_message(chat_id, "Step 3/5: *Event Venue* likhein (e.g., `JAIPUR`, ya `-` skip):")
        return

    if state == "ASK_EVENT_VENUE":
        draft["event_venue"] = "" if text == "-" else text
        sess["state"] = "ASK_EVENT_DATE"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "Step 4/5: *Event Date* likhein (e.g., `18-Dec-2026`), ya Today button dabayein:",
            reply_markup={"inline_keyboard": [[{"text": "📅 Today", "callback_data": "date:today"}]]},
        )
        return

    if state == "ASK_EVENT_DATE":
        draft["event_date"] = text
        sess["state"] = "ASK_ITEMS"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "Step 5/5: *Liquor Items* bhejein (har item ek line mein: `Brand PackSize Qty`):\n\n"
            "_Example:_\n"
            "`Budweiser Premium 330ml 960`\n"
            "`Corona 330ml 1080`\n"
            "`Hoegaarden 330ml 360`\n"
            "`100 pipers 12 years 750ml 12`",
        )
        return

    if state in {"ASK_ITEMS", "WAIT_ADD_ITEMS"}:
        if state == "ASK_ITEMS" and text.lower() in {"done", "next", "ho gaya"}:
            if not draft.get("items"):
                tg.send_message(chat_id, "⚠️ Kam se kam 1 item add karein (e.g. `Budweiser 330ml 100`).")
                return
            draft["asked_charges"] = True
            sess["state"] = "ASK_CHARGES"
            save_user_session(user_id, sess)
            tg.send_message(
                chat_id,
                "Ab agar koi *Discount, Transportation, ya Marketing Cost* hai toh likhein:\n"
                "`Discount, Transportation, Marketing`\n"
                "_(Example: `64800, 0, 0` ya `Discount 64800`)_",
                reply_markup={"inline_keyboard": [[{"text": "No Extra Charges (₹0)", "callback_data": "charges:none"}]]},
            )
            return

        catalog = get_pricelist()
        parsed = parse_and_match_lines(text, catalog.get("items", []))
        if not parsed:
            tg.send_message(chat_id, "Koi item samajh nahi aaya. Format: `Brand 330ml 100` likhein.")
            return

        ambiguous = []
        for entry in parsed:
            if entry["status"] == "matched" and entry["selected"]:
                sel = dict(entry["selected"])
                sel["quantity"] = entry["quantity"]
                draft["items"].append(sel)
            else:
                ambiguous.append(entry)

        draft["pending_matches"] = ambiguous
        _process_next_ambiguous_or_confirm(chat_id, user_id, sess)
        return

    if state == "WAIT_MANUAL_SEARCH":
        pending = draft.get("pending_matches", [])
        if not pending:
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
            return
        if text.lower() == "skip":
            pending.pop(0)
            _process_next_ambiguous_or_confirm(chat_id, user_id, sess)
            return

        entry = pending[0]
        catalog = get_pricelist()
        retry = parse_and_match_lines(f"{text} {entry['quantity']}", catalog.get("items", []))
        if retry and retry[0]["candidates"]:
            pending[0]["candidates"] = retry[0]["candidates"]
            pending[0]["raw_line"] = text
            if retry[0]["status"] == "matched" and retry[0]["selected"]:
                sel = dict(retry[0]["selected"])
                sel["quantity"] = entry["quantity"]
                draft["items"].append(sel)
                pending.pop(0)
        _process_next_ambiguous_or_confirm(chat_id, user_id, sess)
        return

    if state == "ASK_CHARGES":
        _apply_charges_text(draft, text)
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft)
        return

    if state == "WAIT_EDIT_QTY":
        idx = draft.get("edit_target")
        m = re.search(r"(\d+)", text)
        if idx is not None and 0 <= idx < len(draft["items"]) and m and int(m.group(1)) > 0:
            draft["items"][idx]["quantity"] = int(m.group(1))
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
        else:
            tg.send_message(chat_id, "Valid positive number likhein (e.g. `500`):")
        return

    if state == "WAIT_EDIT_MRP":
        idx = draft.get("edit_target")
        m = re.search(r"(\d+(?:\.\d+)?)", text)
        if idx is not None and 0 <= idx < len(draft["items"]) and m and float(m.group(1)) >= 0:
            draft["items"][idx]["mrp"] = round(float(m.group(1)), 2)
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
        else:
            tg.send_message(chat_id, "Valid rate likhein (e.g. `135` ya `210.50`):")
        return

    if state == "WAIT_SWAP_BRAND":
        idx = draft.get("edit_target")
        if idx is not None and 0 <= idx < len(draft["items"]):
            old_qty = draft["items"][idx]["quantity"]
            catalog = get_pricelist()
            parsed = parse_and_match_lines(f"{text} {old_qty}", catalog.get("items", []))
            if parsed and parsed[0]["candidates"]:
                cands = parsed[0]["candidates"]
                if parsed[0]["status"] == "matched" and parsed[0]["selected"]:
                    sel = dict(parsed[0]["selected"])
                    sel["quantity"] = old_qty
                    draft["items"][idx] = sel
                    sess["state"] = "CONFIRM"
                    save_user_session(user_id, sess)
                    _send_confirmation(chat_id, draft)
                    return
                sess["swap_cands"] = cands[:5]
                save_user_session(user_id, sess)
                kb = [
                    [{"text": f"{c['display_name']} ({c['pack_label']}) - ₹{c['mrp']:.0f}"[:60], "callback_data": f"swap:{idx}:{i}"}]
                    for i, c in enumerate(cands[:5])
                ]
                tg.send_message(chat_id, "Naya brand variant select karein:", reply_markup={"inline_keyboard": kb})
                return
        tg.send_message(chat_id, "Match nahi mila. Sahi brand naam likhein:")
        return

    if state == "WAIT_EDIT_CLIENT":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) >= 1 and parts[0]:
            draft["billed_to"] = parts[0]
        if len(parts) >= 2:
            draft["event_name"] = "" if parts[1] == "-" else parts[1]
        if len(parts) >= 3:
            draft["event_venue"] = "" if parts[2] == "-" else parts[2]
        if len(parts) >= 4:
            draft["event_date"] = "" if parts[3] == "-" else parts[3]
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft)
        return

    _send_confirmation(chat_id, draft)


def _handle_callback(cb: dict[str, Any]) -> None:
    user = cb.get("from") or {}
    user_id = user.get("id")
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    msg_id = msg.get("message_id")
    data = cb.get("data") or ""

    if not is_authorized(user_id):
        tg.answer_callback_query(cb_id, "Access Denied: Authorized staff only.", show_alert=True)
        return

    tg.answer_callback_query(cb_id)
    if not chat_id:
        return

    sess = get_user_session(user_id)
    if not sess or "draft" not in sess:
        sess = {"state": "CONFIRM", "draft": _new_draft()}
    draft = sess["draft"]

    if data == "date:today":
        draft["event_date"] = datetime.now(IST).strftime("%d-%b-%Y")
        sess["state"] = "ASK_ITEMS"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            f"📅 Event Date set: `{draft['event_date']}`\n\n"
            "Step 5/5: *Liquor Items* bhejein (`Brand PackSize Qty` per line):\n"
            "_Example:_\n`Budweiser Premium 330ml 960`\n`Corona 330ml 1080`",
        )
        return

    if data == "items:done":
        if not draft.get("items"):
            tg.send_message(chat_id, "⚠️ Kam se kam 1 item add karein (e.g. `Budweiser 330ml 100`).")
            return
        draft["asked_charges"] = True
        sess["state"] = "ASK_CHARGES"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "Ab agar koi *Discount, Transportation, ya Marketing Cost* hai toh likhein:\n"
            "`Discount, Transportation, Marketing`\n"
            "_(Example: `64800, 0, 0` ya `Discount 64800`)_",
            reply_markup={"inline_keyboard": [[{"text": "No Extra Charges (₹0)", "callback_data": "charges:none"}]]},
        )
        return

    if data == "items:undo":
        if draft.get("items"):
            removed = draft["items"].pop()
            tg.send_message(chat_id, f"↩️ Removed: *{removed['display_name']}*")
        if draft.get("items"):
            _send_cart_and_continue(chat_id, user_id, sess)
        else:
            sess["state"] = "ASK_ITEMS"
            save_user_session(user_id, sess)
            tg.send_message(chat_id, "Cart abhi khali hai. Brand naam likh kar bhejein (e.g. `1800 750ml 20`):")
        return

    if data == "charges:none":
        draft["discount"] = 0.0
        draft["transportation"] = 0.0
        draft["marketing_cost"] = 0.0
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft)
        return

    if data.startswith("pick:"):
        pending = draft.get("pending_matches", [])
        if not pending:
            _send_confirmation(chat_id, draft)
            return
        entry = pending.pop(0)
        choice = data.split(":", 1)[1]
        if choice != "skip":
            idx = int(choice)
            if 0 <= idx < len(entry["candidates"]):
                sel = dict(entry["candidates"][idx])
                sel["quantity"] = entry["quantity"]
                draft["items"].append(sel)

        _process_next_ambiguous_or_confirm(chat_id, user_id, sess)
        return

    if data.startswith("swap:"):
        _, item_idx_s, cand_idx_s = data.split(":")
        item_idx, cand_idx = int(item_idx_s), int(cand_idx_s)
        cands = sess.get("swap_cands", [])
        if 0 <= item_idx < len(draft["items"]) and 0 <= cand_idx < len(cands):
            old_qty = draft["items"][item_idx]["quantity"]
            sel = dict(cands[cand_idx])
            sel["quantity"] = old_qty
            draft["items"][item_idx] = sel
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft)
        return

    if data == "edit:menu_items":
        items = draft.get("items", [])
        if not items:
            tg.send_message(chat_id, "Abhi koi item nahi hai. `➕ Add Item` use karein.")
            return
        kb = [
            [{"text": f"{i + 1}. {it['display_name']} ({it['pack_label']}) x {it['quantity']}"[:58], "callback_data": f"edititem:{i}"}]
            for i, it in enumerate(items)
        ]
        kb.append([{"text": "⬅️ Back", "callback_data": "edit:back"}])
        tg.edit_message_text(chat_id, msg_id, "Kaunsa item edit/remove karna hai?", reply_markup={"inline_keyboard": kb}, parse_mode="")
        return

    if data.startswith("edititem:"):
        idx = int(data.split(":")[1])
        if 0 <= idx < len(draft["items"]):
            it = draft["items"][idx]
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🔢 Change Qty", "callback_data": f"itemop:qty:{idx}"},
                        {"text": "💵 Change Rate (MRP)", "callback_data": f"itemop:mrp:{idx}"},
                    ],
                    [
                        {"text": "🔄 Swap Brand", "callback_data": f"itemop:swap:{idx}"},
                        {"text": "🗑 Remove Item", "callback_data": f"itemop:del:{idx}"},
                    ],
                    [{"text": "⬅️ Back", "callback_data": "edit:back"}],
                ]
            }
            tg.edit_message_text(
                chat_id,
                msg_id,
                f"Editing *{it['display_name']}* (`{it['pack_label']}`)\n"
                f"Current Qty: `{it['quantity']}` | Rate: `{format_inr(it['mrp'])}`",
                reply_markup=kb,
            )
        return

    if data.startswith("itemop:"):
        _, op, idx_s = data.split(":")
        idx = int(idx_s)
        draft["edit_target"] = idx
        if op == "qty":
            sess["state"] = "WAIT_EDIT_QTY"
            save_user_session(user_id, sess)
            tg.send_message(chat_id, "Nayi *Quantity* likhein (e.g., `960`):")
        elif op == "mrp":
            sess["state"] = "WAIT_EDIT_MRP"
            save_user_session(user_id, sess)
            tg.send_message(chat_id, "Naya *Rate (MRP)* likhein (e.g., `135`):")
        elif op == "swap":
            sess["state"] = "WAIT_SWAP_BRAND"
            save_user_session(user_id, sess)
            tg.send_message(chat_id, "Naye brand ka naam aur pack size likhein (e.g., `Corona 330ml`):")
        elif op == "del":
            if 0 <= idx < len(draft["items"]):
                draft["items"].pop(idx)
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft, message_id=msg_id)
        return

    if data == "edit:add_item":
        sess["state"] = "WAIT_ADD_ITEMS"
        save_user_session(user_id, sess)
        tg.send_message(chat_id, "Add karne wale items likhein (`Brand PackSize Qty` per line):")
        return

    if data == "edit:charges":
        sess["state"] = "ASK_CHARGES"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "Updated *Discount, Transportation, Marketing Cost* likhein:\n"
            "_(Example: `64800, 0, 0` ya `Discount 50000 Transport 2500`)_",
        )
        return

    if data == "edit:client":
        sess["state"] = "WAIT_EDIT_CLIENT"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "Update karne ke liye is format mein bhejein:\n"
            "`Client Name | Event Name | Venue | Date`\n"
            "_(Kisi field ko skip karne ke liye `-` likhein)_",
        )
        return

    if data.startswith("edit:toggle_title:"):
        draft["doc_title"] = data.split(":")[2]
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft, message_id=msg_id)
        return

    if data == "edit:back":
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft, message_id=msg_id)
        return

    if data == "confirm:cancel":
        clear_user_session(user_id)
        tg.edit_message_text(chat_id, msg_id, "❌ Draft cancel ho gaya. Naya banane ke liye `/new` likhein.")
        return

    if data == "confirm:generate":
        if not draft.get("items"):
            tg.send_message(chat_id, "⚠️ Kam se kam 1 item add karein before generating PDF.")
            return
        tg.edit_message_text(chat_id, msg_id, "⏳ Design #3 PDF generate aur Google Sheet update ho rahi hai...", parse_mode="")

        if not draft.get("doc_no"):
            draft["doc_no"] = next_doc_no(str(draft.get("doc_title") or "QUOTATION"))

        pdf_bytes = generate_pdf_bytes(draft)
        safe_client = "".join(c if c.isalnum() or c in " -_" else "_" for c in str(draft.get("billed_to") or "Client")).strip()
        filename = f"{draft['doc_no']}_{safe_client[:28]}.pdf"

        totals = compute_totals(draft)
        created_by = f"{user.get('first_name', '')} ({user_id})".strip()

        sheet_status = ""
        sheet_btn = None
        try:
            sres = log_order_to_sheet(draft, created_by=created_by)
            if sres.get("ok") and sres.get("sheet_url"):
                s_url = sres["sheet_url"]
                tag = "🆕 Google Sheet auto-created & order logged!" if sres.get("created_now") else "📊 Google Sheet updated!"
                sheet_status = f"\n{tag}\n{s_url}"
                sheet_btn = {"inline_keyboard": [[{"text": "📊 Open Google Sheet", "url": s_url}]]}
            elif sres.get("ok") and sres.get("local_path"):
                sheet_status = "\n📊 Saved to local Sheet (local_orders_preview.xlsx — /sheet bhej kar download karein)"
            elif not sres.get("skipped"):
                sheet_status = f"\n⚠️ Sheet log error: {sres.get('error')}"
        except Exception as exc:
            sheet_status = f"\n⚠️ Sheet log failed: {exc}"

        tg.send_document(
            chat_id,
            filename,
            pdf_bytes,
            caption=(
                f"✅ {draft['doc_title']} Ready: {draft['doc_no']}\n"
                f"Client: {draft['billed_to']}\n"
                f"Total: {format_inr(totals['total'])}"
                f"{sheet_status}"
            ),
            parse_mode="",
            reply_markup=sheet_btn,
        )
        clear_user_session(user_id)
        return


def process_telegram_update(update: dict[str, Any]) -> None:
    if "message" in update:
        _handle_message(update["message"])
    elif "callback_query" in update:
        _handle_callback(update["callback_query"])


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "service": "Swaroop Singh Bhati Liquor Bot"}).encode("utf-8"))

    def do_POST(self):
        expected_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
        if expected_secret:
            got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if got != expected_secret:
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return

        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            update = json.loads(raw.decode("utf-8"))
            process_telegram_update(update)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
        except Exception as exc:
            self.send_response(200)  # Return 200 to prevent Telegram retry storms on malformed updates
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
