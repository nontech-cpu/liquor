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
from lib.agent_tools import (
    DraftToolSession,
    compute_mrp_diffs,
    ensure_batch_queue,
    is_asr_noise,
    missing_required_fields,
    new_empty_draft,
    normalize_date_str,
    recalc_percent_discount,
)
from lib.ai_router import (
    MAX_DOC_BYTES,
    MAX_VOICE_BYTES,
    MAX_VOICE_SECONDS,
    apply_extraction_correction,
    extract_document_insights,
    is_obvious_off_topic,
    run_quotation_agent,
    transcribe_voice,
)
from lib.brand_matcher import match_brand_strict, normalize_text, parse_and_match_lines, search_brands
from lib.iems_sync import export_pricelist_excel_bytes, sync_rsbcl_prices
from lib.pdf_reportlab import compute_totals, format_inr, generate_pdf_bytes, number_to_words_inr
from lib.sheets_client import (
    ensure_local_sheet_bytes,
    ensure_sheet_created,
    get_cached_sheet_url,
    log_batch_orders_to_sheet,
    log_order_to_sheet,
    sheets_configured,
)
from lib.storage import (
    claim_update_id,
    clear_user_session,
    get_pricelist,
    get_user_session,
    make_invoice_no,
    make_quotation_no,
    safe_pdf_filename,
    save_recent_order,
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
    return new_empty_draft()


def _recalc_percent_discount(draft: dict[str, Any]) -> None:
    """Keeps INR `discount` synced when a percentage discount is active."""
    pct = float(draft.get("discount_percent") or 0)
    if pct > 0:
        gross = sum(float(it["mrp"]) * int(it["quantity"]) for it in draft.get("items", []))
        draft["discount"] = round(gross * pct / 100.0, 2)


_NL_OVERRIDE_RE = re.compile(
    r"\b(discount|transport|transportation|marketing|percent|update|change|remove|hata|hatao|"
    r"delete|kar\s*do|karo|laga|lagao|pdf|banao|generate|genrate|confirm|cancel|invoice|wapis|"
    r"dikhao|show|preview|summary|batao|check|naya|qty|quantity|reset|start\s+fresh|new\s+quotation)\b|%",
    re.IGNORECASE,
)


def _nl_text_override(text: str) -> bool:
    """Detects natural-language command/edit sentences during step-by-step prompts."""
    return bool(_NL_OVERRIDE_RE.search(text or ""))


def _next_revision_doc_no(doc_no: str) -> str:
    s = str(doc_no or "").strip()
    m = re.fullmatch(r"^(.*)-R(\d+)$", s)
    if m:
        return f"{m.group(1)}-R{int(m.group(2)) + 1}"
    return f"{s}-R1" if s else ""


def _record_turn(sess: dict[str, Any], user_msg: str, bot_msg: str) -> None:
    hist = sess.setdefault("history", [])
    hist.append({"u": str(user_msg)[:120], "b": str(bot_msg)[:120]})
    if len(hist) > 2:
        sess["history"] = hist[-2:]


def _next_missing_field(draft: dict[str, Any]) -> str | None:
    skipped = set(draft.get("skipped_fields") or [])
    if not str(draft.get("billed_to") or "").strip():
        return "billed_to"
    if not str(draft.get("event_name") or "").strip() and "event_name" not in skipped:
        return "event_name"
    if not str(draft.get("event_venue") or "").strip() and "event_venue" not in skipped:
        return "event_venue"
    if not str(draft.get("event_date") or "").strip():
        return "event_date"
    if not draft.get("items"):
        return "items"
    return None


_DATE_HINT_RE = re.compile(
    r"\b(today|aaj|kal|tomorrow|\d{1,4}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}(?:st|nd|rd|th)?\s+"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
    r"january|february|march|april|june|july|august|september|october|november|december))\b",
    re.IGNORECASE,
)


def _apply_awaited_state_fallback(
    cur_state: str | None,
    draft: dict[str, Any],
    user_label: str,
    data: dict[str, Any],
    updates_summary: list[str],
) -> None:
    """
    Deterministic backup when bot is awaiting a specific single field (e.g. ASK_EVENT_DATE)
    and LLM omits the field despite a clear user answer.
    """
    if updates_summary or data.get("items_add") or data.get("items_remove"):
        return
    if data.get("intent") not in {"quotation_update", "clarify"}:
        return
    raw = (user_label or "").strip()
    if is_asr_noise(raw) or raw == "(voice)":
        return
    low = raw.lower()

    if cur_state == "ASK_EVENT_DATE":
        if any(w in low.split() for w in ("today", "aaj")):
            val = datetime.now(IST).strftime("%d-%b-%Y")
            draft["event_date"] = val
            updates_summary.append(f"Date: {val}")
        elif _DATE_HINT_RE.search(raw):
            val = normalize_date_str(raw) or raw
            draft["event_date"] = val
            updates_summary.append(f"Date: {val}")
    elif cur_state in {"ASK_EVENT_NAME", "ASK_EVENT_VENUE"}:
        fld = "event_name" if cur_state == "ASK_EVENT_NAME" else "event_venue"
        lbl = "Event" if fld == "event_name" else "Venue"
        if low in {"-", "skip", "none", "nahi", "no", "skip karo"}:
            draft[fld] = ""
            if fld not in draft.setdefault("skipped_fields", []):
                draft["skipped_fields"].append(fld)
            updates_summary.append(f"Skipped {lbl}")
        elif len(raw) <= 80:
            draft[fld] = raw
            updates_summary.append(f"{lbl}: {raw}")
    elif cur_state == "ASK_BILLED_TO" and len(raw) <= 80:
        draft["billed_to"] = raw
        updates_summary.append(f"Client: {raw}")
    elif cur_state == "ASK_CHARGES":
        if any(k in low for k in ("no", "none", "zero", "nahi", "0")) and not re.search(r"[1-9]", low):
            draft["discount_percent"] = 0.0
            draft["discount"] = 0.0
            draft["transportation"] = 0.0
            draft["marketing_cost"] = 0.0
            updates_summary.append("Charges: ₹0")
        elif re.search(r"\d", low):
            _apply_charges_text(draft, raw)
            updates_summary.append("Charges updated")


def _prompt_next_missing_or_confirm(
    chat_id: int,
    user_id: int,
    sess: dict[str, Any],
    summary_prefix: str = "",
    history_user_msg: str = "",
) -> None:
    draft = sess["draft"]
    missing = _next_missing_field(draft)
    prefix = f"{summary_prefix}\n\n" if summary_prefix else ""
    hist_u = history_user_msg or "update"

    if missing == "billed_to":
        sess["state"] = "ASK_BILLED_TO"
        _record_turn(sess, hist_u, "Ask BILLED TO")
        save_user_session(user_id, sess)
        prev = sess.get("prev_draft")
        kb = None
        if isinstance(prev, dict) and (prev.get("billed_to") or prev.get("items")):
            prev_lbl = str(prev.get("billed_to") or "Previous Quotation")[:28]
            kb = {"inline_keyboard": [[{"text": f"↩️ Restore ({prev_lbl})", "callback_data": "revise:restore"}]]}
        tg.send_message(chat_id, f"{prefix}👤 *Client / Billed To* ka naam bolein ya likhein:", reply_markup=kb)
        return
    if missing == "event_name":
        sess["state"] = "ASK_EVENT_NAME"
        _record_turn(sess, hist_u, "Ask Event Name")
        save_user_session(user_id, sess)
        tg.send_message(chat_id, f"{prefix}🎪 *Event Name* bolein ya likhein (skip ke liye `-` likhein):")
        return
    if missing == "event_venue":
        sess["state"] = "ASK_EVENT_VENUE"
        _record_turn(sess, hist_u, "Ask Event Venue")
        save_user_session(user_id, sess)
        tg.send_message(chat_id, f"{prefix}📍 *Event Venue* bolein ya likhein (skip ke liye `-` likhein):")
        return
    if missing == "event_date":
        sess["state"] = "ASK_EVENT_DATE"
        _record_turn(sess, hist_u, "Ask Event Date")
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            f"{prefix}📅 *Event Date* bolein ya likhein (e.g. `25-Dec-2026`), ya Today dabayein:",
            reply_markup={"inline_keyboard": [[{"text": "📅 Today", "callback_data": "date:today"}]]},
        )
        return
    if missing == "items":
        sess["state"] = "ASK_ITEMS"
        _record_turn(sess, hist_u, "Ask Items")
        save_user_session(user_id, sess)
        tg.send_message(chat_id, f"{prefix}🍾 *Liquor Items & Qty* bolein ya likhein (e.g. `Budweiser 330ml 960`):")
        return

    sess["state"] = "CONFIRM"
    _record_turn(sess, hist_u, "Show Confirmation")
    save_user_session(user_id, sess)
    if summary_prefix:
        tg.send_message(chat_id, summary_prefix)
    _send_confirmation(chat_id, draft)


def _md(val: Any) -> str:
    """Escapes user/catalog text for Telegram Markdown v1 so underscores/asterisks never break formatting."""
    return str(val or "").replace("_", "\\_").replace("*", "\\*").replace("`", "\\`").replace("[", "\\[")


def _format_confirmation_text(draft: dict[str, Any]) -> str:
    totals = compute_totals(draft)
    items = draft.get("items", [])
    doc_title = draft.get("doc_title", "QUOTATION")

    lines = [
        f"📋 *CONFIRMATION SUMMARY ({doc_title})*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"👤 *Billed To:* {_md(draft.get('billed_to') or '-')}",
        f"🎪 *Event Name:* {_md(draft.get('event_name') or '-')}",
        f"📍 *Event Venue:* {_md(draft.get('event_venue') or '-')}",
        f"📅 *Event Date:* {_md(draft.get('event_date') or '-')}",
        "",
        "*Items (Latest RSBCL MRP):*",
    ]

    if not items:
        lines.append("_No items added yet._")
    else:
        for idx, it in enumerate(items, start=1):
            amt = float(it["mrp"]) * int(it["quantity"])
            lines.append(
                f"{idx}. *{_md(it['display_name'])}*\n"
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
    ])
    diffs = draft.get("mrp_diffs") or []
    if diffs:
        lines.append(f"⚠️ _{len(diffs)} brand(s) ka RSBCL MRP quotation ke baad badla hai (agreed QTN rate active hai)._")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Check karein — kuch edit karna hai ya PDF generate karein?",
    ])
    return "\n".join(lines)


def _confirmation_keyboard(draft: dict[str, Any]) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = [
        [{"text": "✅ Confirm & Generate PDF", "callback_data": "confirm:generate"}],
        [
            {"text": "✏️ Edit Item", "callback_data": "edit:menu_items"},
            {"text": "➕ Add Item", "callback_data": "edit:add_item"},
        ],
        [
            {"text": "💰 Edit Charges/Discount", "callback_data": "edit:charges"},
            {"text": "📝 Edit Client/Event", "callback_data": "edit:client"},
        ],
    ]
    if draft.get("mrp_diffs"):
        rows.append([{"text": "🔄 Update to Latest RSBCL MRP", "callback_data": "revise:refresh_mrp"}])
    # Strict Quotation-First: Show Switch to INVOICE only if already quoted/loaded from saved QTN
    tail_row: list[dict[str, str]] = []
    if draft.get("doc_title") == "QUOTATION" and (draft.get("doc_no") or draft.get("source_qtn_no")):
        tail_row.append({"text": "🧾 Convert to INVOICE", "callback_data": "edit:toggle_title:INVOICE"})
    elif draft.get("doc_title") == "INVOICE":
        tail_row.append({"text": "🔄 Switch to QUOTATION", "callback_data": "edit:toggle_title:QUOTATION"})
    tail_row.append({"text": "❌ Cancel", "callback_data": "confirm:cancel"})
    rows.append(tail_row)
    return {"inline_keyboard": rows}


def _send_confirmation(chat_id: int, draft: dict[str, Any], message_id: int | None = None) -> None:
    text = _format_confirmation_text(draft)
    kb = _confirmation_keyboard(draft)
    if message_id is not None:
        tg.edit_message_text(chat_id, message_id, text, reply_markup=kb)
    else:
        tg.send_message(chat_id, text, reply_markup=kb)


def _send_batch_confirmation(chat_id: int, user_id: int, sess: dict[str, Any], message_id: int | None = None) -> None:
    queue = ensure_batch_queue(sess)
    sess["state"] = "BATCH_CONFIRM"
    save_user_session(user_id, sess)

    lines = [f"📦 *MULTI-OUTLET BATCH SUMMARY ({len(queue)} Quotations)*", "━━━━━━━━━━━━━━━━━━━━━━"]
    grand_total = 0.0
    kb: list[list[dict[str, str]]] = [[{"text": f"✅ Generate All {len(queue)} PDFs & Sheet", "callback_data": "batch:generate_all"}]]

    for i, d in enumerate(queue):
        totals = compute_totals(d)
        grand_total += totals["total"]
        outlet = d.get("outlet_name") or d.get("billed_to") or f"Outlet #{i+1}"
        item_cnt = len(d.get("items") or [])
        lines.append(
            f"{i + 1}. *{_md(outlet)}*\n"
            f"    Client: _{_md(d.get('billed_to') or '-')}_ | Date: `{d.get('event_date') or '-'}`\n"
            f"    Items: `{item_cnt}` | Disc: `{format_inr(totals['discount'])}` → *{format_inr(totals['total'])}*"
        )
        kb.append([
            {"text": f"✏️ Edit #{i+1} ({outlet[:18]})", "callback_data": f"batch:edit:{i}"},
            {"text": f"📄 Only #{i+1}", "callback_data": f"batch:only:{i}"},
        ])

    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"💰 *COMBINED TOTAL: {format_inr(grand_total)}*",
        "Kisi bhi outlet ko voice/text se edit karein ya neeche button dabayein:",
    ])
    kb.append([{"text": "❌ Cancel All", "callback_data": "confirm:cancel"}])
    txt = "\n".join(lines)
    if message_id is not None:
        tg.edit_message_text(chat_id, message_id, txt, reply_markup={"inline_keyboard": kb})
    else:
        tg.send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})


def _send_cart_and_continue(chat_id: int, user_id: int, sess: dict[str, Any], header_note: str = "") -> None:
    """Shows saved context + current items cart and lets user add more brands/charges OR click Done."""
    draft = sess["draft"]
    _recalc_percent_discount(draft)
    items = draft.get("items", [])
    sess["state"] = "ASK_ITEMS"
    save_user_session(user_id, sess)

    lines: list[str] = []
    if header_note:
        lines.append(header_note)

    meta_parts: list[str] = []
    if draft.get("billed_to"):
        meta_parts.append(f"👤 {draft['billed_to']}")
    if draft.get("event_name"):
        meta_parts.append(f"🎪 {draft['event_name']}")
    if draft.get("event_date"):
        meta_parts.append(f"📅 {draft['event_date']}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    lines.append(f"🛒 *Added Items ({len(items)}):*")
    for i, it in enumerate(items, start=1):
        amt = float(it["mrp"]) * int(it["quantity"])
        lines.append(f"{i}. *{it['display_name']}* (`{it['pack_label']}`) × `{it['quantity']}` = {format_inr(amt)}")

    totals = compute_totals(draft)
    ch_parts: list[str] = []
    if totals["discount"] > 0:
        pct = float(draft.get("discount_percent") or 0)
        pct_lbl = f" ({pct:g}%)" if pct > 0 else ""
        ch_parts.append(f"Discount{pct_lbl}: -{format_inr(totals['discount'])}")
    if totals["transport"] > 0:
        ch_parts.append(f"Transport: +{format_inr(totals['transport'])}")
    if totals["marketing"] > 0:
        ch_parts.append(f"Marketing: +{format_inr(totals['marketing'])}")
    if ch_parts:
        lines.append("🧾 " + " | ".join(ch_parts) + f" → *Net: {format_inr(totals['total'])}*")

    lines.append(
        "\n➕ *Aur item ya discount/charges* bol/likh sakte hain (e.g. `lions 750ml 10`, `10% discount`),\n"
        "ya neeche *Done / Next* button dabayein:"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "➡️ Done Adding Items (Next: Charges)", "callback_data": "items:done"}],
            [{"text": "↩️ Undo Last Item", "callback_data": "items:undo"}],
        ]
    }
    tg.send_message(chat_id, "\n".join(lines), reply_markup=kb)


def _process_next_ambiguous_or_confirm(chat_id: int, user_id: int, sess: dict[str, Any], user: dict[str, Any] | None = None) -> None:
    queue = ensure_batch_queue(sess)
    draft = sess["draft"]
    pending = draft.get("pending_matches", [])
    if not pending:
        # Advance to any next outlet in batch_queue that still has pending items
        for idx, b_draft in enumerate(queue):
            if b_draft.get("pending_matches"):
                sess["active_idx"] = idx
                sess["draft"] = b_draft
                _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
                return

        if len(queue) > 1:
            _send_batch_confirmation(chat_id, user_id, sess)
            return

        if draft.pop("queued_confirm_generate", False) and user is not None and not missing_required_fields(draft):
            _execute_pdf_and_sheet(chat_id, user_id, user, draft)
            return
        if draft.get("asked_charges") or draft.get("doc_no") or draft.get("source_qtn_no"):
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
        else:
            _send_cart_and_continue(chat_id, user_id, sess)
        return

    entry = pending[0]
    status = entry.get("status")
    outlet_tag = f"[{entry.get('outlet_label') or draft.get('outlet_name')}] " if len(queue) > 1 and (entry.get("outlet_label") or draft.get("outlet_name")) else ""

    if status == "need_qty" and entry.get("selected"):
        sel = entry["selected"]
        sess["state"] = "WAIT_ITEM_QTY"
        save_user_session(user_id, sess)
        kb = {
            "inline_keyboard": [
                [
                    {"text": "1", "callback_data": "pickqty:1"},
                    {"text": "5", "callback_data": "pickqty:5"},
                    {"text": "10", "callback_data": "pickqty:10"},
                ],
                [
                    {"text": "12", "callback_data": "pickqty:12"},
                    {"text": "24", "callback_data": "pickqty:24"},
                    {"text": "⏭ Skip", "callback_data": "pickqty:skip"},
                ],
            ]
        }
        tg.send_message(
            chat_id,
            f"🔢 {outlet_tag}*{sel['display_name']}* (`{sel['pack_label']}` — {format_inr(sel['mrp'])})\n"
            "Kitni bottles chahiye? Number bolein/likhein ya neeche button dabayein:",
            reply_markup=kb,
        )
        return

    cands = entry.get("candidates") or []
    if status in {"brand_not_found", "not_found"} or not cands:
        sess["state"] = "WAIT_MANUAL_SEARCH"
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            f"⚠️ {outlet_tag}*'{entry['raw_line']}'* exact naam hamari RSBCL price list mein nahi mila.\n"
            "Sahi brand naam likhein ya Skip karein:",
            reply_markup={"inline_keyboard": [[{"text": "⏭ Skip This Item", "callback_data": "pick:skip"}]]},
        )
        return

    kb = []
    for idx, c in enumerate(cands[:6]):
        label = f"{c['display_name']} ({c['pack_label']}) - ₹{c['mrp']:.0f}"[:60]
        kb.append([{"text": label, "callback_data": f"pick:{idx}"}])
    nav_row = [{"text": "⏭ Skip This Item", "callback_data": "pick:skip"}]
    if len(pending) > 1:
        nav_row.append({"text": f"🗑 Clear All ({len(pending)})", "callback_data": "pick:skip_all"})
    kb.append(nav_row)

    sess["state"] = "WAIT_PICK"
    save_user_session(user_id, sess)
    if status == "pack_unavailable":
        req_p = entry.get("requested_pack")
        packs_txt = ", ".join(f"`{p}ML`" for p in (entry.get("available_packs") or [])) or "N/A"
        req_lbl = "1L (1000ML)" if req_p == 1000 else f"{req_p}ML"
        tg.send_message(
            chat_id,
            f"⚠️ {outlet_tag}*'{entry['query']}'* **{req_lbl}** mein price list mein available nahi hai.\n"
            f"Available pack sizes: {packs_txt}\n"
            "Neeche available option select karein ya Skip dabayein:",
            reply_markup={"inline_keyboard": kb},
        )
        return

    qty_hint = f"(Qty: `{entry['quantity']}`)" if entry.get("quantity") else "(Select karke Qty batayein)"
    tg.send_message(
        chat_id,
        f"🔍 {outlet_tag}*'{entry['raw_line']}'* ke liye multiple variants mile {qty_hint}.\nSahi brand/size select karein:",
        reply_markup={"inline_keyboard": kb},
    )


def _apply_charges_text(draft: dict[str, Any], text: str) -> None:
    low = text.lower()
    if any(k in low for k in ("discount", "transport", "marketing", "%", "percent")):
        m_dpct = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent)\s*(?:discount|off)?", low)
        m_d = re.search(r"discount\s*[:=]?\s*(\d+(?:\.\d+)?)", low)
        m_t = re.search(r"transport(?:ation)?\s*[:=]?\s*(\d+(?:\.\d+)?)", low)
        m_m = re.search(r"marketing(?:\s*cost)?\s*[:=]?\s*(\d+(?:\.\d+)?)", low)
        if m_dpct:
            draft["discount_percent"] = float(m_dpct.group(1))
            _recalc_percent_discount(draft)
        elif m_d:
            draft["discount_percent"] = 0.0
            draft["discount"] = float(m_d.group(1))
        if m_t:
            draft["transportation"] = float(m_t.group(1))
        if m_m:
            draft["marketing_cost"] = float(m_m.group(1))
    else:
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)]
        if len(nums) >= 1:
            draft["discount_percent"] = 0.0
            draft["discount"] = nums[0]
        if len(nums) >= 2:
            draft["transportation"] = nums[1]
        if len(nums) >= 3:
            draft["marketing_cost"] = nums[2]


def _assign_doc_no_for_issue(draft: dict[str, Any], taken_in_batch: set[str] | None = None) -> str:
    doc_title = str(draft.get("doc_title") or "QUOTATION").upper()
    if doc_title == "INVOICE":
        cur_inv = str(draft.get("doc_no") or "")
        has_new_inv_fmt = bool(re.match(r"^INV/\d{2}-\d{2}/\d{2}/\d+", cur_inv, re.IGNORECASE))
        if not cur_inv or not has_new_inv_fmt:
            draft.pop("_is_revision", None)
            draft["doc_no"] = make_invoice_no(source_qtn_no=str(draft.get("source_qtn_no") or ""))
        elif draft.pop("_is_revision", False):
            draft["doc_no"] = _next_revision_doc_no(cur_inv)
        return draft["doc_no"]

    cur_qtn = str(draft.get("doc_no") or "")
    has_new_qtn_fmt = bool(re.match(r"^QTN/\d{2}-\d{2}/\d{2}/\d+", cur_qtn, re.IGNORECASE))
    if not cur_qtn or not has_new_qtn_fmt:
        draft.pop("_is_revision", None)
        draft["doc_no"] = make_quotation_no(str(draft.get("billed_to") or "Client"))
    elif draft.pop("_is_revision", False):
        draft["doc_no"] = _next_revision_doc_no(cur_qtn)
    return draft["doc_no"]


def _execute_pdf_and_sheet(chat_id: int, user_id: int, user: dict[str, Any], draft: dict[str, Any], msg_id: int | None = None) -> None:
    if not draft.get("items"):
        tg.send_message(chat_id, "⚠️ Kam se kam 1 item add karein before generating PDF.")
        return
    try:
        if msg_id is not None:
            tg.edit_message_text(chat_id, msg_id, "⏳ Design #3 PDF generate aur Google Sheet update ho rahi hai...", parse_mode="")
        else:
            tg.send_message(chat_id, "⏳ Design #3 PDF generate aur Google Sheet update ho rahi hai...", parse_mode="")
    except Exception:
        pass

    try:
        _assign_doc_no_for_issue(draft)
        pdf_bytes = generate_pdf_bytes(draft)
        filename = safe_pdf_filename(str(draft["doc_no"]), str(draft.get("billed_to") or "Client"))

        totals = compute_totals(draft)
        created_by = f"{user.get('first_name', '')} ({user_id})".strip()

        sheet_status = ""
        kb_rows: list[list[dict[str, str]]] = []
        try:
            sres = log_order_to_sheet(draft, created_by=created_by)
            if sres.get("ok") and sres.get("sheet_url"):
                s_url = sres["sheet_url"]
                tag = "🆕 Google Sheet auto-created & order logged!" if sres.get("created_now") else "📊 Google Sheet updated!"
                sheet_status = f"\n{tag}\n{s_url}"
                kb_rows.append([{"text": "📊 Open Google Sheet", "url": s_url}])
            elif sres.get("ok") and sres.get("local_path"):
                sheet_status = "\n📊 Saved to local Sheet (local_orders_preview.xlsx — /sheet bhej kar download karein)"
            elif not sres.get("skipped"):
                sheet_status = f"\n⚠️ Sheet log error: {sres.get('error')}"
        except Exception as exc:
            sheet_status = f"\n⚠️ Sheet log failed: {exc}"

        action_row: list[dict[str, str]] = [
            {"text": "✏️ Edit / Revise This", "callback_data": "revise:open"},
            {"text": "🆕 New Quotation", "callback_data": "revise:new"},
        ]
        if str(draft.get("doc_title") or "QUOTATION").upper() == "QUOTATION":
            kb_rows.append([{"text": "🧾 Generate Invoice (INV)", "callback_data": "revise:to_invoice"}])
        kb_rows.append(action_row)

        src_note = f"\nRef QTN: {draft['source_qtn_no']}" if draft.get("source_qtn_no") else ""
        is_qtn_doc = str(draft.get("doc_title") or "QUOTATION").upper() == "QUOTATION"
        hint_line = (
            f"💡 Edit karne ya Invoice banane ke liye seedha bol/likh dein (e.g. 'Generate invoice for {draft['billed_to']}')."
            if is_qtn_doc
            else "💡 Edit karke dubara PDF banana ho toh seedha bol/likh dein (ya New Quotation dabayein)."
        )
        tg.send_document(
            chat_id,
            filename,
            pdf_bytes,
            caption=(
                f"✅ {draft['doc_title']} Ready: {draft['doc_no']}\n"
                f"Client: {draft['billed_to']}{src_note}\n"
                f"Total: {format_inr(totals['total'])}"
                f"{sheet_status}\n\n"
                f"{hint_line}"
            ),
            parse_mode="",
            reply_markup={"inline_keyboard": kb_rows},
        )

        draft["pending_matches"] = []
        draft["queued_confirm_generate"] = False
        save_recent_order(draft)
        save_user_session(user_id, {
            "state": "COMPLETED",
            "batch_queue": [draft],
            "active_idx": 0,
            "draft": draft,
            "history": [],
        })
    except Exception as exc:
        try:
            tg.send_message(chat_id, f"❌ PDF generate karne mein error aaya: `{exc}`\nKripya dubara Confirm & Generate PDF dabayein.", parse_mode="")
        except Exception:
            pass
        raise


def _execute_batch_pdfs_and_sheet(
    chat_id: int,
    user_id: int,
    user: dict[str, Any],
    queue: list[dict[str, Any]],
    msg_id: int | None = None,
) -> None:
    valid_drafts = [d for d in queue if d.get("items")]
    if not valid_drafts:
        tg.send_message(chat_id, "⚠️ Kisi bhi quotation mein items nahi hain.")
        return

    try:
        status_msg = f"⏳ {len(valid_drafts)} PDFs generate aur Google Sheet update ho rahi hai..."
        if msg_id is not None:
            tg.edit_message_text(chat_id, msg_id, status_msg, parse_mode="")
        else:
            tg.send_message(chat_id, status_msg, parse_mode="")
    except Exception:
        pass

    taken_docs: set[str] = set()
    pdfs: list[tuple[dict[str, Any], bytes, str]] = []
    for d in valid_drafts:
        _assign_doc_no_for_issue(d, taken_in_batch=taken_docs)
        pdf_bytes = generate_pdf_bytes(d)
        filename = safe_pdf_filename(str(d["doc_no"]), str(d.get("billed_to") or "Client"))
        pdfs.append((d, pdf_bytes, filename))

    created_by = f"{user.get('first_name', '')} ({user_id})".strip()
    sheet_url = ""
    sheet_note = ""
    try:
        sres = log_batch_orders_to_sheet(valid_drafts, created_by=created_by)
        if sres.get("ok") and sres.get("sheet_url"):
            sheet_url = sres["sheet_url"]
            sheet_note = f"\n📊 Google Sheet updated ({len(valid_drafts)} orders logged!)\n{sheet_url}"
        elif sres.get("ok") and sres.get("local_path"):
            sheet_note = f"\n📊 Local Sheet updated ({len(valid_drafts)} orders)"
        elif not sres.get("skipped"):
            sheet_note = f"\n⚠️ Sheet log error: {sres.get('error')}"
    except Exception as exc:
        sheet_note = f"\n⚠️ Sheet log failed: {exc}"

    for i, (d, pdf_bytes, filename) in enumerate(pdfs):
        totals = compute_totals(d)
        kb: list[list[dict[str, str]]] = []
        if sheet_url and i == len(pdfs) - 1:
            kb.append([{"text": "📊 Open Google Sheet", "url": sheet_url}])
        if i == len(pdfs) - 1:
            kb.append([{"text": "🆕 New Quotation", "callback_data": "revise:new"}])
        d["pending_matches"] = []
        save_recent_order(d)
        tg.send_document(
            chat_id,
            filename,
            pdf_bytes,
            caption=(
                f"✅ [{i + 1}/{len(pdfs)}] {d['doc_title']}: {d['doc_no']}\n"
                f"Client: {d['billed_to']}\n"
                f"Total: {format_inr(totals['total'])}"
                f"{sheet_note if i == len(pdfs) - 1 else ''}"
            ),
            parse_mode="",
            reply_markup={"inline_keyboard": kb} if kb else None,
        )

    save_user_session(user_id, {
        "state": "COMPLETED",
        "batch_queue": valid_drafts,
        "active_idx": 0,
        "draft": valid_drafts[0],
        "history": [],
    })


def _run_agent_turn(
    chat_id: int,
    user_id: int,
    user: dict[str, Any],
    sess: dict[str, Any],
    text: str | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str = "audio/ogg",
) -> None:
    is_voice = audio_bytes is not None
    cur_state = sess.get("state")
    draft = sess.setdefault("draft", new_empty_draft())
    catalog = get_pricelist()
    tool_sess = DraftToolSession(sess, catalog.get("items", []))

    agent_res = run_quotation_agent(
        draft=draft,
        history=sess.get("history"),
        tool_executor=tool_sess.execute,
        text=text,
        audio_bytes=audio_bytes,
        mime_type=mime_type,
        state=cur_state,
        batch_queue=sess.get("batch_queue"),
    )

    if not agent_res.get("ok"):
        if agent_res.get("reason") == "no_keys":
            tg.send_message(chat_id, "⚠️ Voice AI keys set nahi hain. `/new` se type karein ya keyboard mic use karein.")
        else:
            tg.send_message(chat_id, "⚠️ Voice service abhi busy hai. Phone keyboard mic se text bhejein ya `/new` use karein.")
        return

    if agent_res.get("noise_rejected"):
        has_context = bool(draft.get("billed_to") or draft.get("items"))
        if has_context:
            who = draft.get("billed_to") or "active client"
            kb = {"inline_keyboard": [[{"text": "📋 Show Quotation", "callback_data": "revise:open"}]]}
            tg.send_message(
                chat_id,
                f"⚠️ Voice clear nahi sunai di (`{who}` ka draft saved hai).\nDubara bolein ya neeche button dabayein:",
                reply_markup=kb,
            )
        else:
            tg.send_message(chat_id, "⚠️ Voice clear nahi sunai di. Kripya dubara bolein ya `/new` likhein.")
        return

    transcript = str(agent_res.get("transcript") or text or "").strip()
    safe_heard = transcript.replace("_", " ").replace("*", "").replace("`", "")
    heard_line = f"🎤 *Suna:* _{safe_heard}_\n" if is_voice and safe_heard else ""

    if agent_res.get("provider") == "tier0_guard" and not tool_sess.mutated:
        reply = str(agent_res.get("reply") or "Sirf liquor quotation, RSBCL MRP, ya PDF/Sheet ke liye message karein.")
        _record_turn(sess, transcript, reply)
        save_user_session(user_id, sess)
        tg.send_message(chat_id, f"{heard_line}{reply}")
        return

    any_tool_acted = bool(
        tool_sess.updates
        or tool_sess.pending_new
        or tool_sess.ui["show_summary"]
        or tool_sess.ui["show_batch"]
        or tool_sess.ui["generate_pdf"]
        or tool_sess.ui["generate_batch"]
        or tool_sess.ui["reset"]
        or tool_sess.ui["search_results"]
        or tool_sess.ui["invoice_candidates"]
        or tool_sess.ui["quotation_required_for"]
    )
    if not any_tool_acted and cur_state in {"ASK_BILLED_TO", "ASK_EVENT_NAME", "ASK_EVENT_VENUE", "ASK_EVENT_DATE", "ASK_CHARGES"}:
        _apply_awaited_state_fallback(
            cur_state,
            tool_sess.draft,
            transcript,
            {"intent": "clarify", "items_add": [], "items_remove": []},
            tool_sess.updates,
        )

    draft = tool_sess.draft
    queue = ensure_batch_queue(sess)
    # In single-draft WAIT_PICK, preserve remaining queued picks ahead unless cleared; batch upsert already populated all drafts cleanly
    if len(queue) == 1:
        prior_pending = list(draft.get("pending_matches") or []) if cur_state == "WAIT_PICK" else []
        merged_pending: list[dict[str, Any]] = []
        seen_queries: set[str] = set()
        for p_entry in list(tool_sess.pending_new) + prior_pending:
            q_key = normalize_text(str(p_entry.get("query") or p_entry.get("raw_line") or ""))
            if q_key and q_key in seen_queries:
                continue
            if q_key:
                seen_queries.add(q_key)
            merged_pending.append(p_entry)
        draft["pending_matches"] = merged_pending

    # Priority 0: Multiple Quotations found for Invoice conversion -> let owner pick exact QTN
    if tool_sess.ui.get("invoice_candidates"):
        cands = tool_sess.ui["invoice_candidates"]
        sess["invoice_candidates"] = cands
        save_user_session(user_id, sess)
        kb = []
        lines = [f"{heard_line}🧾 *Multiple Quotations mile — kis Quotation ka Invoice banana hai?*"]
        for i, rec in enumerate(cands):
            st_lbl = rec.get("status") or "QUOTED"
            dt_lbl = rec.get("event_date") or rec.get("saved_at", "")[:10]
            lines.append(f"{i + 1}. `{rec.get('doc_no')}` — *{_md(rec.get('billed_to'))}* ({dt_lbl}) [{st_lbl}]")
            kb.append([{"text": f"{i + 1}. {rec.get('doc_no')} ({dt_lbl})"[:58], "callback_data": f"invpick:{i}"}])
        tg.send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": kb})
        return

    # Priority 0B: Quotation-First guard when Invoice requested for company with 0 saved Quotations
    if tool_sess.ui.get("quotation_required_for"):
        co = tool_sess.ui["quotation_required_for"]
        fresh = new_empty_draft()
        fresh["billed_to"] = co
        fresh["outlet_name"] = co
        sess["batch_queue"] = [fresh]
        sess["active_idx"] = 0
        sess["draft"] = fresh
        _record_turn(sess, transcript, f"Quotation required first for {co}")
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            f"{heard_line}⚠️ *'{_md(co)}'* ka koi saved *Quotation* records mein nahi mila.\n\n"
            f"Rule ke hisab se pehle *Quotation (`QTN.<Company>`)* generate hota hai, seller ke agree hone par hi *Invoice (`INV_...`)* banta hai.\n"
            f"Maine *{_md(co)}* ka naya Quotation start kar diya hai — ab bottles aur date bolein/likhein:",
        )
        return

    # Priority 1: Pick buttons for ambiguous or unmatched bottles across active draft / batch
    any_pending = any(d.get("pending_matches") for d in queue)
    if any_pending:
        if tool_sess.ui.get("queued_generate_pdf"):
            draft["queued_confirm_generate"] = True
        _record_turn(sess, transcript, "Pick variant")
        save_user_session(user_id, sess)
        if heard_line or tool_sess.updates:
            note_parts = [heard_line.strip()] if heard_line.strip() else []
            if tool_sess.updates:
                note_parts.append(f"✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}")
            tg.send_message(chat_id, "\n".join(note_parts))
        _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
        return

    # Priority 2: Batch Generate ALL PDFs + Update Google Sheet
    if tool_sess.ui.get("generate_batch"):
        if heard_line or tool_sess.updates:
            upd = f"✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}" if tool_sess.updates else ""
            msg_note = f"{heard_line}{upd}".strip()
            if msg_note:
                tg.send_message(chat_id, msg_note)
        _execute_batch_pdfs_and_sheet(chat_id, user_id, user, queue)
        return

    # Priority 2B: Generate Single PDF + Update Google Sheet
    if tool_sess.ui["generate_pdf"]:
        if heard_line or tool_sess.updates:
            upd = f"✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}" if tool_sess.updates else ""
            msg_note = f"{heard_line}{upd}".strip()
            if msg_note:
                tg.send_message(chat_id, msg_note)
        _execute_pdf_and_sheet(chat_id, user_id, user, draft)
        return

    # Priority 3: Batch Master Card (when >1 outlets exist)
    if tool_sess.ui.get("show_batch") or (len(queue) > 1 and tool_sess.mutated):
        _record_turn(sess, transcript, "Show Batch")
        if heard_line or tool_sess.updates:
            upd = f"✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}" if tool_sess.updates else ""
            note = f"{heard_line}{upd}".strip()
            if note:
                tg.send_message(chat_id, note)
        _send_batch_confirmation(chat_id, user_id, sess)
        return

    # Priority 3B: Show Live Single Quotation Summary Card
    if tool_sess.ui["show_summary"]:
        sess["state"] = "CONFIRM"
        _record_turn(sess, transcript, "Show Quotation")
        save_user_session(user_id, sess)
        if heard_line or tool_sess.updates:
            upd = f"✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}" if tool_sess.updates else ""
            note = f"{heard_line}{upd}".strip()
            if note:
                tg.send_message(chat_id, note)
        _send_confirmation(chat_id, draft)
        return

    # Priority 4: Pure Price Lookup (no draft mutation)
    if tool_sess.ui["search_results"] and not tool_sess.mutated:
        sr = tool_sess.ui["search_results"]
        q = sr["query"]
        cands = sr["candidates"]
        if not cands:
            tg.send_message(chat_id, f"{heard_line}Koi match nahi mila for `{_md(q)}`.")
            return
        lines = [f"{heard_line}🔍 *Results for `{_md(q)}`:*"]
        for i, c in enumerate(cands[:6], start=1):
            lines.append(f"{i}. *{_md(c['display_name'])}* (`{c['pack_label']}`) → *₹{c['mrp']:.2f}*")
        reply = "\n".join(lines)
        _record_turn(sess, transcript, f"Search {q}")
        save_user_session(user_id, sess)
        tg.send_message(chat_id, reply)
        return

    # Priority 5: Conversational agent reply if no updates happened
    if agent_res.get("reply") and not tool_sess.updates:
        reply = str(agent_res["reply"])
        _record_turn(sess, transcript, reply)
        save_user_session(user_id, sess)
        tg.send_message(chat_id, f"{heard_line}{_md(reply)}")
        return

    prefix = f"{heard_line}✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}" if tool_sess.updates else heard_line.strip()
    _prompt_next_missing_or_confirm(chat_id, user_id, sess, summary_prefix=prefix, history_user_msg=transcript)


_EXTRACT_APPROVE_RE = re.compile(
    r"^\s*(?:ok|okay|haan|han|yes|yep|confirm|sahi\s*hai|proceed|theek\s*hai|done|banao|banana|karo)\b[!.\s]*$",
    re.IGNORECASE,
)


def _format_extraction_preview(extracted: dict[str, Any], catalog_items: list[dict[str, Any]]) -> str:
    """Formats extracted insights + live RSBCL verification card before creating drafts."""
    lines = [
        "📄 *UPLOADED DOCUMENT INSIGHTS*",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"🔎 *Type:* `{_md(extracted.get('doc_type_detected') or 'document')}`",
        f"💡 *Summary:* {_md(extracted.get('insights_summary') or '-')}",
    ]
    warnings = extracted.get("warnings") or []
    if warnings:
        lines.append("⚠️ *Checks / Warnings:*")
        for w in warnings[:4]:
            lines.append(f"  • _{_md(w)}_")

    for gi, grp in enumerate(extracted.get("groups") or [], start=1):
        lines.append("")
        b_to = (grp.get("billed_to") or "").strip()
        o_name = (grp.get("outlet_name") or "").strip()
        if b_to and o_name and o_name.lower() not in b_to.lower():
            hdr_lbl = f"{b_to} — {o_name}"
        else:
            hdr_lbl = b_to or o_name or f"Order #{gi}"
        lines.append(f"*[{gi}] Client / Outlet:* *{_md(hdr_lbl)}*")
        meta_bits = []
        if grp.get("event_name"):
            meta_bits.append(f"Event: {_md(grp['event_name'])}")
        if grp.get("event_venue"):
            meta_bits.append(f"Venue: {_md(grp['event_venue'])}")
        if grp.get("event_date"):
            meta_bits.append(f"Date: `{grp['event_date']}`")
        if meta_bits:
            lines.append("   " + " | ".join(meta_bits))

        for ii, it in enumerate(grp.get("items") or [], start=1):
            q = it.get("query") or it.get("raw_text") or ""
            pm = it.get("pack_ml")
            qty = it.get("quantity")
            ext_p = it.get("extracted_unit_price")
            m = match_brand_strict(q, catalog_items, pack_ml=pm, limit=2)
            qty_txt = f"× `{qty}`" if qty else "× `(Qty missing)`"
            doc_p_txt = f" | Doc Rate: `₹{ext_p:g}`" if ext_p else ""
            if m["status"] == "exact_match" and m["selected"]:
                sel = m["selected"]
                rsbcl_txt = f"✅ {_md(sel['display_name'])} (`{sel['pack_label']}` @ ₹{sel['mrp']:.0f})"
            elif m["candidates"]:
                top = m["candidates"][0]
                rsbcl_txt = f"🔍 Match: {_md(top['display_name'])} (`{top['pack_label']}` @ ₹{top['mrp']:.0f})"
            else:
                rsbcl_txt = "⚠️ RSBCL list mein exact match nahi mila"
            lines.append(f"  {ii}. *{_md(q)}* {f'({pm}ml) ' if pm else ''}{qty_txt}{doc_p_txt}\n      ↳ {rsbcl_txt}")

        ch_bits = []
        if float(grp.get("discount_percent") or 0) > 0:
            ch_bits.append(f"Disc: {grp['discount_percent']:g}%")
        elif float(grp.get("discount_inr") or 0) > 0:
            ch_bits.append(f"Disc: ₹{grp['discount_inr']:g}")
        if float(grp.get("transportation") or 0) > 0:
            ch_bits.append(f"Transport: ₹{grp['transportation']:g}")
        if float(grp.get("marketing_cost") or 0) > 0:
            ch_bits.append(f"Marketing: ₹{grp['marketing_cost']:g}")
        if ch_bits:
            lines.append("   🧾 " + " | ".join(ch_bits))

    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Kya ye details sahi hain? Koi correction ho toh *voice ya text* mein bolein (e.g. `item 2 qty 15 aur client Taj Palace karo`), ya neeche *Confirm* dabayein:",
    ])
    return "\n".join(lines)


def _send_extraction_confirmation(chat_id: int, user_id: int, sess: dict[str, Any], extracted: dict[str, Any]) -> None:
    catalog = get_pricelist()
    sess["extracted_pending"] = extracted
    sess["state"] = "WAIT_DOC_EXTRACT_CONFIRM"
    save_user_session(user_id, sess)
    txt = _format_extraction_preview(extracted, catalog.get("items", []))
    kb = {
        "inline_keyboard": [
            [{"text": "✅ Confirm & Proceed to Quotation(s)", "callback_data": "extract:confirm"}],
            [{"text": "❌ Discard Upload", "callback_data": "extract:cancel"}],
        ]
    }
    tg.send_message(chat_id, txt, reply_markup=kb)


def _promote_extracted_to_batch(chat_id: int, user_id: int, user: dict[str, Any], sess: dict[str, Any]) -> None:
    extracted = sess.get("extracted_pending") or {}
    groups = extracted.get("groups") or []
    if not groups:
        sess["state"] = None
        sess["extracted_pending"] = None
        save_user_session(user_id, sess)
        tg.send_message(chat_id, "⚠️ Extract mein koi quotation group nahi mila. Kripya dubara file bhejein ya `/new` likhein.")
        return

    catalog = get_pricelist()
    tool_sess = DraftToolSession(sess, catalog.get("items", []))
    quotations_payload = []
    for i, grp in enumerate(groups):
        quotations_payload.append({
            "outlet_name": grp.get("outlet_name") or grp.get("billed_to") or f"Outlet {i+1}",
            "billed_to": grp.get("billed_to") or grp.get("outlet_name") or "",
            "event_name": grp.get("event_name") or "",
            "event_venue": grp.get("event_venue") or "",
            "event_date": grp.get("event_date") or "",
            "discount_inr": grp.get("discount_inr") or 0,
            "discount_percent": grp.get("discount_percent") or 0,
            "transportation": grp.get("transportation") or 0,
            "marketing_cost": grp.get("marketing_cost") or 0,
            "items": [
                {
                    "query": it.get("query") or it.get("raw_text") or "",
                    "pack_ml": it.get("pack_ml"),
                    "quantity": it.get("quantity"),
                }
                for it in (grp.get("items") or [])
            ],
        })

    tool_sess.execute("upsert_multiple_quotations", {"quotations": quotations_payload})
    sess["extracted_pending"] = None
    queue = ensure_batch_queue(sess)
    if any(d.get("pending_matches") for d in queue):
        save_user_session(user_id, sess)
        _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
        return
    if len(queue) > 1:
        _send_batch_confirmation(chat_id, user_id, sess)
        return
    _prompt_next_missing_or_confirm(chat_id, user_id, sess, summary_prefix="✅ Extracted details added to quotation!")


def _handle_extraction_reply(
    chat_id: int,
    user_id: int,
    user: dict[str, Any],
    sess: dict[str, Any],
    reply_text: str,
    is_voice: bool = False,
) -> None:
    txt = (reply_text or "").strip()
    if _EXTRACT_APPROVE_RE.match(txt):
        _promote_extracted_to_batch(chat_id, user_id, user, sess)
        return
    if txt.lower() in {"cancel", "discard", "chhodo", "hatao"}:
        sess["extracted_pending"] = None
        sess["state"] = None
        save_user_session(user_id, sess)
        tg.send_message(chat_id, "❌ Uploaded extraction discard kar diya gaya.")
        return

    extracted = sess.get("extracted_pending")
    if not isinstance(extracted, dict):
        sess["state"] = None
        save_user_session(user_id, sess)
        _run_agent_turn(chat_id, user_id, user, sess, text=txt)
        return

    try:
        updated = apply_extraction_correction(extracted, txt)
        if not updated.get("ok"):
            tg.send_message(chat_id, f"⚠️ Correction apply nahi ho paya: `{updated.get('error')}`")
            return
        heard = f"🎤 *Suna:* _{_md(txt)}_\n" if is_voice else ""
        tg.send_message(chat_id, f"{heard}✅ Correction update ho gaya — check karke Confirm karein:")
        _send_extraction_confirmation(chat_id, user_id, sess, updated)
    except Exception as exc:
        tg.send_message(chat_id, f"⚠️ Correction update error: `{exc}`")


def _handle_document_or_photo(msg: dict[str, Any]) -> None:
    user = msg.get("from") or {}
    user_id = user.get("id")
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return
    if not is_authorized(user_id):
        tg.send_message(chat_id, "Access Denied: Yeh private bot sirf authorized owner/staff ke liye hai.")
        return

    caption = (msg.get("caption") or "").strip()
    file_id = ""
    filename = "upload.jpg"
    mime_type = "image/jpeg"
    file_size = 0

    if msg.get("photo"):
        best_photo = msg["photo"][-1]
        file_id = best_photo.get("file_id", "")
        file_size = int(best_photo.get("file_size") or 0)
        mime_type = "image/jpeg"
        filename = "photo.jpg"
    elif msg.get("document"):
        doc = msg["document"]
        file_id = doc.get("file_id", "")
        filename = doc.get("file_name") or "document"
        mime_type = doc.get("mime_type") or ""
        file_size = int(doc.get("file_size") or 0)
        ext_ok = filename.lower().endswith((".pdf", ".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".txt", ".jpg", ".jpeg", ".png", ".webp"))
        mime_ok = mime_type.startswith(("image/", "text/")) or mime_type in {
            "application/pdf",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-excel",
        }
        if not (ext_ok or mime_ok):
            tg.send_message(
                chat_id,
                "⚠️ Supported formats: *Photo / Handwritten image*, *PDF*, *Excel (.xlsx / .xls)*, *CSV*, ya *Text*.",
            )
            return

    if not file_id:
        return
    if file_size > MAX_DOC_BYTES:
        tg.send_message(chat_id, "⚠️ File 8 MB se badi hai. Chhoti file ya clear screenshot bhejein.")
        return

    tg.send_message(chat_id, "🔍 File read karke details extract ho rahi hain...", parse_mode="")
    try:
        raw_bytes, dl_path = tg.download_file_bytes(file_id)
        if filename == "photo.jpg" and "." in dl_path:
            ext = dl_path.rsplit(".", 1)[-1].lower()
            if ext in {"png", "webp", "jpg", "jpeg"}:
                filename = f"photo.{ext}"
                mime_type = f"image/{'jpeg' if ext == 'jpg' else ext}"
        if len(raw_bytes) > MAX_DOC_BYTES:
            tg.send_message(chat_id, "⚠️ File 8 MB limit se zyada hai.")
            return
        extracted = extract_document_insights(
            raw_bytes=raw_bytes,
            mime_type=mime_type,
            filename=filename,
            caption=caption,
        )
    except Exception as exc:
        tg.send_message(chat_id, f"❌ File extract karne mein error aaya: `{exc}`")
        return

    if not extracted.get("ok"):
        tg.send_message(chat_id, f"⚠️ Extract error: `{extracted.get('error')}`")
        return

    sess = get_user_session(user_id) or {"state": None, "draft": _new_draft(), "history": []}
    _send_extraction_confirmation(chat_id, user_id, sess, extracted)


def _handle_voice(msg: dict[str, Any]) -> None:
    user = msg.get("from") or {}
    user_id = user.get("id")
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return
    if not is_authorized(user_id):
        tg.send_message(chat_id, "Access Denied: Yeh private bot sirf authorized owner/staff ke liye hai.")
        return

    voice = msg.get("voice") or msg.get("audio") or {}
    file_id = voice.get("file_id")
    duration = int(voice.get("duration") or 0)
    file_size = int(voice.get("file_size") or 0)
    mime_type = voice.get("mime_type") or "audio/ogg"

    if duration > MAX_VOICE_SECONDS or file_size > MAX_VOICE_BYTES:
        tg.send_message(
            chat_id,
            f"⚠️ Voice note max `{MAX_VOICE_SECONDS} sec` (2 MB) tak bhejein. Chhota voice note ya text bhejein.",
        )
        return

    if not file_id:
        return

    sess = get_user_session(user_id)
    if "draft" not in sess:
        sess = {"state": None, "draft": _new_draft(), "history": []}

    try:
        audio_bytes, _ = tg.download_file_bytes(file_id)
        if len(audio_bytes) > MAX_VOICE_BYTES:
            tg.send_message(chat_id, "⚠️ Audio file 2 MB se bada hai. Chhota voice note bhejein.")
            return
    except Exception as exc:
        tg.send_message(chat_id, f"⚠️ Voice download failed: `{exc}`")
        return

    if sess.get("state") == "WAIT_DOC_EXTRACT_CONFIRM":
        try:
            transcript, _ = transcribe_voice(audio_bytes, mime_type=mime_type)
        except Exception as exc:
            tg.send_message(chat_id, f"⚠️ Voice read error: `{exc}`")
            return
        if is_asr_noise(transcript):
            tg.send_message(chat_id, "⚠️ Voice clear nahi sunai di. Correction bolein ya *Confirm* button dabayein.")
            return
        _handle_extraction_reply(chat_id, user_id, user, sess, transcript, is_voice=True)
        return

    _run_agent_turn(chat_id, user_id, user, sess, audio_bytes=audio_bytes, mime_type=mime_type)


def _handle_message(msg: dict[str, Any]) -> None:
    if msg.get("photo") or msg.get("document"):
        _handle_document_or_photo(msg)
        return

    if msg.get("voice") or msg.get("audio"):
        _handle_voice(msg)
        return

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
            "*Voice / Photo / Excel / PDF:* Seedha Hindi/English mein *Voice Note* (1 ya multiple bars), *Photo / Handwritten list*, *PDF*, ya *Excel* bhej kar quotation banayein!\n\n"
            "*Commands:*\n"
            "• `/new` — Step-by-step Quotation / Invoice banayein\n"
            "• `/search <brand>` — Latest RSBCL MRP check karein\n"
            "• `/sheet` — Google Sheet link dekhein\n"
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
        sess = {"state": "ASK_BILLED_TO", "draft": _new_draft(), "history": []}
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "🆕 *Naya Quotation Shuru*\n\n"
            "Step 1/5: *BILLED TO* (Client / Company ka naam) likhein:\n"
            "_(Example: Anheuser Busch InBev India Limited)_",
        )
        return

    # Non-command text -> Handle active extraction confirmation, step-by-step wizard, or Tool-Calling Agent
    sess = get_user_session(user_id)
    state = sess.get("state")
    if state == "WAIT_DOC_EXTRACT_CONFIRM":
        _handle_extraction_reply(chat_id, user_id, user, sess, text, is_voice=False)
        return

    if not state or state in {"CONFIRM", "COMPLETED", "BATCH_CONFIRM"}:
        if "draft" not in sess:
            sess = {"state": state, "draft": _new_draft(), "history": []}
        if not (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()):
            if state == "BATCH_CONFIRM":
                _send_batch_confirmation(chat_id, user_id, sess)
            elif not state or state == "COMPLETED":
                tg.send_message(chat_id, "Naya quotation banane ke liye `/new` likhein ya price check karne ke liye `/search <brand>`.")
            else:
                _send_confirmation(chat_id, sess["draft"])
            return
        _run_agent_turn(chat_id, user_id, user, sess, text=text)
        return

    ensure_batch_queue(sess)
    draft = sess["draft"]

    # Guard modal prompts: command/update sentences route to unified Agent instead of corrupting literal field
    if state in {"ASK_BILLED_TO", "ASK_EVENT_NAME", "ASK_EVENT_VENUE", "ASK_EVENT_DATE", "ASK_CHARGES"}:
        if _nl_text_override(text) and (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()):
            _run_agent_turn(chat_id, user_id, user, sess, text=text)
            return

    if state == "ASK_BILLED_TO":
        draft["billed_to"] = text
        draft["outlet_name"] = text
        _prompt_next_missing_or_confirm(chat_id, user_id, sess, history_user_msg=text)
        return

    if state == "ASK_EVENT_NAME":
        if text == "-":
            draft["event_name"] = ""
            draft.setdefault("skipped_fields", []).append("event_name")
        else:
            draft["event_name"] = text
        _prompt_next_missing_or_confirm(chat_id, user_id, sess, history_user_msg=text)
        return

    if state == "ASK_EVENT_VENUE":
        if text == "-":
            draft["event_venue"] = ""
            draft.setdefault("skipped_fields", []).append("event_venue")
        else:
            draft["event_venue"] = text
        _prompt_next_missing_or_confirm(chat_id, user_id, sess, history_user_msg=text)
        return

    if state == "ASK_EVENT_DATE":
        draft["event_date"] = normalize_date_str(text) or text
        _prompt_next_missing_or_confirm(chat_id, user_id, sess, history_user_msg=text)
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
                "_(Example: `64800, 0, 0` ya `Discount 64800` ya `10% discount`)_",
                reply_markup={"inline_keyboard": [[{"text": "No Extra Charges (₹0)", "callback_data": "charges:none"}]]},
            )
            return

        if _nl_text_override(text) and (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()):
            _run_agent_turn(chat_id, user_id, user, sess, text=text)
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

    if state == "WAIT_ITEM_QTY":
        pending = draft.get("pending_matches", [])
        if not pending:
            _prompt_next_missing_or_confirm(chat_id, user_id, sess)
            return
        if text.lower() in {"skip", "cancel", "nahi"}:
            pending.pop(0)
            _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
            return
        m_q = re.fullmatch(r"\s*(\d+)\s*(?:bottle|bottles|btl|pcs|nos)?\s*", text, re.IGNORECASE)
        if m_q and int(m_q.group(1)) > 0:
            entry = pending.pop(0)
            sel = dict(entry.get("selected") or {})
            if sel:
                sel["quantity"] = int(m_q.group(1))
                draft.setdefault("items", []).append(sel)
                _recalc_percent_discount(draft)
            _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
            return
        if os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip():
            _run_agent_turn(chat_id, user_id, user, sess, text=text)
            return
        tg.send_message(chat_id, "Valid bottle quantity likhein (e.g. `10`) ya button dabayein:")
        return

    if state == "WAIT_PICK":
        if text.lower() in {"skip", "skip item"}:
            pending = draft.get("pending_matches", [])
            if pending:
                pending.pop(0)
            _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
            return
        if text.lower() in {"skip all", "clear pending"}:
            draft["pending_matches"] = []
            _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
            return
        if os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip():
            _run_agent_turn(chat_id, user_id, user, sess, text=text)
            return

    if state == "WAIT_MANUAL_SEARCH":
        if _nl_text_override(text) and (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()):
            _run_agent_turn(chat_id, user_id, user, sess, text=text)
            return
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
            _recalc_percent_discount(draft)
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
            _recalc_percent_discount(draft)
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
    ensure_batch_queue(sess)
    draft = sess["draft"]

    if data == "extract:confirm":
        _promote_extracted_to_batch(chat_id, user_id, user, sess)
        return

    if data == "extract:cancel":
        sess["extracted_pending"] = None
        sess["state"] = None
        save_user_session(user_id, sess)
        tg.edit_message_text(chat_id, msg_id, "❌ Uploaded extraction discard ho gaya.")
        return

    if data == "batch:generate_all":
        _execute_batch_pdfs_and_sheet(chat_id, user_id, user, ensure_batch_queue(sess), msg_id=msg_id)
        return

    if data.startswith("batch:edit:"):
        idx = int(data.split(":")[2])
        q = ensure_batch_queue(sess)
        if 0 <= idx < len(q):
            sess["active_idx"] = idx
            sess["draft"] = q[idx]
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, q[idx])
        return

    if data.startswith("batch:only:"):
        idx = int(data.split(":")[2])
        q = ensure_batch_queue(sess)
        if 0 <= idx < len(q):
            _execute_pdf_and_sheet(chat_id, user_id, user, q[idx], msg_id=msg_id)
        return

    if data.startswith("invpick:"):
        idx = int(data.split(":")[1])
        cands = sess.get("invoice_candidates") or []
        if 0 <= idx < len(cands):
            chosen = cands[idx]
            catalog = get_pricelist()
            tool_sess = DraftToolSession(sess, catalog.get("items", []))
            inv_draft = tool_sess._hydrate_saved_record_to_draft(chosen, target_doc_title="INVOICE", preserve_prices=True)
            inv_draft["doc_no"] = make_invoice_no(source_qtn_no=inv_draft["source_qtn_no"])
            sess["batch_queue"] = [inv_draft]
            sess["active_idx"] = 0
            sess["draft"] = inv_draft
            sess["invoice_candidates"] = None
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, inv_draft)
        return

    if sess.get("state") == "COMPLETED" and draft.get("doc_no") and not data.startswith("revise:") and not data.startswith("confirm:"):
        draft["_is_revision"] = True

    if data == "revise:to_invoice":
        if str(draft.get("doc_title") or "QUOTATION").upper() == "QUOTATION" and (draft.get("doc_no") or draft.get("source_qtn_no")):
            draft["source_qtn_no"] = draft.get("source_qtn_no") or draft.get("doc_no")
            draft["doc_title"] = "INVOICE"
            draft["doc_no"] = make_invoice_no(source_qtn_no=draft["source_qtn_no"])
            draft.pop("_is_revision", None)
            catalog = get_pricelist()
            draft["mrp_diffs"] = compute_mrp_diffs(draft.get("items") or [], catalog.get("items", []))
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
        else:
            tg.send_message(chat_id, "⚠️ Pehle Quotation generate karein, phir Invoice mein convert karein.")
        return

    if data == "revise:refresh_mrp":
        catalog = get_pricelist()
        cat_items = catalog.get("items", [])
        for it in draft.get("items") or []:
            m = match_brand_strict(str(it.get("display_name") or ""), cat_items, pack_ml=int(it.get("pack_size") or 0) or None, limit=1)
            live = m.get("selected") or (m["candidates"][0] if m.get("candidates") else None)
            if live:
                it["mrp"] = float(live["mrp"])
        draft["mrp_diffs"] = []
        _recalc_percent_discount(draft)
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft, message_id=msg_id)
        return

    if data == "revise:restore":
        prev = sess.get("prev_draft")
        if isinstance(prev, dict) and (prev.get("billed_to") or prev.get("items")):
            sess["draft"] = prev
            sess["prev_draft"] = None
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, sess["draft"])
        else:
            tg.send_message(chat_id, "Restore karne ke liye koi purana draft nahi mila.")
        return

    if data == "revise:open":
        if draft.get("doc_no"):
            draft["_is_revision"] = True
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft)
        return

    if data == "revise:new":
        sess = {"state": "ASK_BILLED_TO", "draft": _new_draft(), "history": []}
        save_user_session(user_id, sess)
        tg.send_message(
            chat_id,
            "🆕 *Naya Quotation Shuru*\n\n"
            "Step 1/5: *BILLED TO* (Client / Company ka naam) likhein:",
        )
        return

    if data == "date:today":
        draft["event_date"] = datetime.now(IST).strftime("%d-%b-%Y")
        _prompt_next_missing_or_confirm(chat_id, user_id, sess, f"📅 Event Date set: `{draft['event_date']}`")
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
            _recalc_percent_discount(draft)
            tg.send_message(chat_id, f"↩️ Removed: *{removed['display_name']}*")
        if draft.get("items"):
            _send_cart_and_continue(chat_id, user_id, sess)
        else:
            sess["state"] = "ASK_ITEMS"
            save_user_session(user_id, sess)
            tg.send_message(chat_id, "Cart abhi khali hai. Brand naam likh kar bhejein (e.g. `1800 750ml 20`):")
        return

    if data == "charges:none":
        draft["discount_percent"] = 0.0
        draft["discount"] = 0.0
        draft["transportation"] = 0.0
        draft["marketing_cost"] = 0.0
        sess["state"] = "CONFIRM"
        save_user_session(user_id, sess)
        _send_confirmation(chat_id, draft)
        return

    if data.startswith("pickqty:"):
        pending = draft.get("pending_matches", [])
        if not pending:
            _send_confirmation(chat_id, draft)
            return
        entry = pending.pop(0)
        choice = data.split(":", 1)[1]
        if choice != "skip" and entry.get("selected"):
            sel = dict(entry["selected"])
            sel["quantity"] = max(1, int(choice))
            draft.setdefault("items", []).append(sel)
            _recalc_percent_discount(draft)
        _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
        return

    if data.startswith("pick:"):
        pending = draft.get("pending_matches", [])
        if not pending:
            _send_confirmation(chat_id, draft)
            return
        choice = data.split(":", 1)[1]
        if choice == "skip_all":
            draft["pending_matches"] = []
            _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
            return
        entry = pending.pop(0)
        if choice != "skip":
            idx = int(choice)
            if 0 <= idx < len(entry["candidates"]):
                sel = dict(entry["candidates"][idx])
                if entry.get("quantity") is None:
                    # User has not specified qty yet -> prompt quick-qty instead of guessing 1!
                    pending.insert(0, {
                        "raw_line": entry.get("raw_line", sel["display_name"]),
                        "query": entry.get("query", sel["display_name"]),
                        "pack_ml": int(sel.get("pack_size") or 0),
                        "quantity": None,
                        "status": "need_qty",
                        "selected": sel,
                        "candidates": [sel],
                        "available_packs": entry.get("available_packs", []),
                    })
                else:
                    sel["quantity"] = int(entry["quantity"])
                    draft.setdefault("items", []).append(sel)
                    _recalc_percent_discount(draft)

        _process_next_ambiguous_or_confirm(chat_id, user_id, sess, user=user)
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
                _recalc_percent_discount(draft)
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
        new_t = data.split(":")[2].upper()
        if new_t == "INVOICE":
            if not (draft.get("doc_no") or draft.get("source_qtn_no")):
                tg.send_message(chat_id, "⚠️ Pehle Quotation generate karein, uske baad Invoice mein convert hoga.")
                return
            draft["source_qtn_no"] = draft.get("source_qtn_no") or draft.get("doc_no")
            draft["doc_no"] = make_invoice_no(source_qtn_no=draft["source_qtn_no"])
            draft.pop("_is_revision", None)
        elif new_t == "QUOTATION" and draft.get("source_qtn_no"):
            draft["doc_no"] = draft["source_qtn_no"]
        draft["doc_title"] = new_t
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
        _execute_pdf_and_sheet(chat_id, user_id, user, draft, msg_id=msg_id)
        return


def process_telegram_update(update: dict[str, Any]) -> None:
    upd_id = update.get("update_id")
    if not claim_update_id(upd_id):
        return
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
