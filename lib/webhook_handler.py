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
    is_asr_noise,
    missing_required_fields,
    new_empty_draft,
    normalize_date_str,
    recalc_percent_discount,
)
from lib.ai_router import MAX_VOICE_BYTES, MAX_VOICE_SECONDS, is_obvious_off_topic, run_quotation_agent
from lib.brand_matcher import normalize_text, parse_and_match_lines, search_brands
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
    claim_update_id,
    clear_user_session,
    get_pricelist,
    get_user_session,
    next_doc_no,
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
        "discount_percent": 0.0,
        "transportation": 0.0,
        "marketing_cost": 0.0,
        "pending_matches": [],
        "edit_target": None,
        "asked_charges": False,
        "skipped_fields": [],
    }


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
    draft = sess["draft"]
    pending = draft.get("pending_matches", [])
    if not pending:
        if draft.pop("queued_confirm_generate", False) and user is not None and not missing_required_fields(draft):
            _execute_pdf_and_sheet(chat_id, user_id, user, draft)
            return
        if draft.get("asked_charges"):
            sess["state"] = "CONFIRM"
            save_user_session(user_id, sess)
            _send_confirmation(chat_id, draft)
        else:
            _send_cart_and_continue(chat_id, user_id, sess)
        return

    entry = pending[0]
    status = entry.get("status")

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
            f"🔢 *{sel['display_name']}* (`{sel['pack_label']}` — {format_inr(sel['mrp'])})\n"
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
            f"⚠️ *'{entry['raw_line']}'* exact naam hamari RSBCL price list mein nahi mila.\n"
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
            f"⚠️ *'{entry['query']}'* **{req_lbl}** mein price list mein available nahi hai.\n"
            f"Available pack sizes: {packs_txt}\n"
            "Neeche available option select karein ya Skip dabayein:",
            reply_markup={"inline_keyboard": kb},
        )
        return

    qty_hint = f"(Qty: `{entry['quantity']}`)" if entry.get("quantity") else "(Select karke Qty batayein)"
    tg.send_message(
        chat_id,
        f"🔍 *'{entry['raw_line']}'* ke liye multiple variants mile {qty_hint}.\nSahi brand/size select karein:",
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
        if draft.pop("_is_revision", False) and draft.get("doc_no"):
            draft["doc_no"] = _next_revision_doc_no(str(draft["doc_no"]))
        elif not draft.get("doc_no"):
            draft["doc_no"] = next_doc_no(str(draft.get("doc_title") or "QUOTATION"))

        pdf_bytes = generate_pdf_bytes(draft)
        safe_client = "".join(c if c.isalnum() or c in " -_" else "_" for c in str(draft.get("billed_to") or "Client")).strip()
        filename = f"{draft['doc_no']}_{safe_client[:28]}.pdf"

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

        kb_rows.append([
            {"text": "✏️ Edit / Revise This", "callback_data": "revise:open"},
            {"text": "🆕 New Quotation", "callback_data": "revise:new"},
        ])

        tg.send_document(
            chat_id,
            filename,
            pdf_bytes,
            caption=(
                f"✅ {draft['doc_title']} Ready: {draft['doc_no']}\n"
                f"Client: {draft['billed_to']}\n"
                f"Total: {format_inr(totals['total'])}"
                f"{sheet_status}\n\n"
                "💡 Edit karke dubara PDF banana ho toh seedha bol/likh dein (ya New Quotation dabayein)."
            ),
            parse_mode="",
            reply_markup={"inline_keyboard": kb_rows},
        )

        # Preserve completed quotation in COMPLETED state & save to recent orders memory (Redis + Sheets)
        draft["pending_matches"] = []
        draft["queued_confirm_generate"] = False
        save_recent_order(draft)
        save_user_session(user_id, {
            "state": "COMPLETED",
            "draft": draft,
            "history": [],
        })
    except Exception as exc:
        try:
            tg.send_message(chat_id, f"❌ PDF generate karne mein error aaya: `{exc}`\nKripya dubara Confirm & Generate PDF dabayein.", parse_mode="")
        except Exception:
            pass
        raise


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

    # Deterministic single-field fallback only if no tool acted while bot awaited a simple answer
    any_tool_acted = bool(
        tool_sess.updates
        or tool_sess.pending_new
        or tool_sess.ui["show_summary"]
        or tool_sess.ui["generate_pdf"]
        or tool_sess.ui["reset"]
        or tool_sess.ui["search_results"]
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
    prior_pending = list(draft.get("pending_matches") or []) if cur_state == "WAIT_PICK" else []
    # Deduplicate by normalized brand query so identical items (e.g. Lions Pride) never stack repeatedly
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

    # Priority 1: Pick buttons for ambiguous or unmatched bottles (new first, then remaining prior queue)
    if draft["pending_matches"]:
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

    # Priority 2: Generate PDF + Update Google Sheet
    if tool_sess.ui["generate_pdf"]:
        if heard_line or tool_sess.updates:
            upd = f"✅ *Updated:* {_md(', '.join(tool_sess.updates[:5]))}" if tool_sess.updates else ""
            msg_note = f"{heard_line}{upd}".strip()
            if msg_note:
                tg.send_message(chat_id, msg_note)
        _execute_pdf_and_sheet(chat_id, user_id, user, draft)
        return

    # Priority 3: Show Live Quotation Summary Card anytime ("quotation dikhao")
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

    _run_agent_turn(chat_id, user_id, user, sess, audio_bytes=audio_bytes, mime_type=mime_type)


def _handle_message(msg: dict[str, Any]) -> None:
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
            "*Voice / Text:* Seedha Hindi ya English mein *Voice Note* bhej kar quotation banayein!\n\n"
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

    # Non-command text -> Tier-0 wizard if inside step-by-step flow, else Tool-Calling Agent
    sess = get_user_session(user_id)
    state = sess.get("state")
    if not state or state in {"CONFIRM", "COMPLETED"}:
        if "draft" not in sess:
            sess = {"state": state, "draft": _new_draft(), "history": []}
        if not (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()):
            if not state or state == "COMPLETED":
                tg.send_message(chat_id, "Naya quotation banane ke liye `/new` likhein ya price check karne ke liye `/search <brand>`.")
            else:
                _send_confirmation(chat_id, sess["draft"])
            return
        _run_agent_turn(chat_id, user_id, user, sess, text=text)
        return

    draft = sess.setdefault("draft", _new_draft())

    # Guard modal prompts: command/update sentences route to unified Agent instead of corrupting literal field
    if state in {"ASK_BILLED_TO", "ASK_EVENT_NAME", "ASK_EVENT_VENUE", "ASK_EVENT_DATE", "ASK_CHARGES"}:
        if _nl_text_override(text) and (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()):
            _run_agent_turn(chat_id, user_id, user, sess, text=text)
            return

    if state == "ASK_BILLED_TO":
        draft["billed_to"] = text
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
    draft = sess["draft"]

    if sess.get("state") == "COMPLETED" and draft.get("doc_no") and not data.startswith("revise:") and not data.startswith("confirm:"):
        draft["_is_revision"] = True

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
