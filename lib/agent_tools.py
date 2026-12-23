"""
Deterministic Business Tools & Tool Declarations for Quotation Agent.

The LLM can ONLY read RSBCL prices, mutate drafts, compute totals, preview cards,
or trigger PDF/Sheets through these validated Python tools — zero invented MRPs or math.
"""

from __future__ import annotations

import copy
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from lib.brand_matcher import PACK_ALIASES, extract_pack_and_qty, match_brand_strict, normalize_text, search_brands
from lib.pdf_reportlab import compute_totals, format_inr
from lib.sheets_client import lookup_order_from_sheet, lookup_orders_from_sheet
from lib.storage import find_orders_for_company, find_recent_order, make_invoice_no, make_quotation_no

IST = timezone(timedelta(hours=5, minutes=30))

_MONTH_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)

_ASR_NOISE_SET = {
    "you", "you.", "thank you", "thank you.", "thanks", "thanks.",
    "bye", "bye.", "hmm", "uh", "um", "oh", "ah", "ok.", "okay.",
}


def is_asr_noise(text: str | None) -> bool:
    """Blocks classic short Whisper/audio silence artifacts like 'you', 'thank you'."""
    s = (text or "").strip().lower()
    if not s:
        return True
    if s in _ASR_NOISE_SET:
        return True
    alnum = re.sub(r"[^a-z0-9]", "", s)
    return len(alnum) < 2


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
    """Extracts an unambiguous date directly from user text/transcript."""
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


def new_empty_draft() -> dict[str, Any]:
    # Quotation-First Policy: every new draft always starts as QUOTATION
    return {
        "doc_title": "QUOTATION",
        "doc_no": "",
        "billed_to": "",
        "outlet_name": "",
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
        "source_qtn_no": "",
        "status": "QUOTED",
        "mrp_diffs": [],
    }


def ensure_batch_queue(sess: dict[str, Any]) -> list[dict[str, Any]]:
    """Ensures `sess['batch_queue']` exists and keeps `sess['draft']` aliased to `batch_queue[active_idx]`."""
    queue = sess.get("batch_queue")
    if not isinstance(queue, list) or not queue:
        single = sess.get("draft")
        if not isinstance(single, dict):
            single = new_empty_draft()
        queue = [single]
        sess["batch_queue"] = queue
        sess["active_idx"] = 0
    idx = int(sess.get("active_idx") or 0)
    if idx < 0 or idx >= len(queue):
        idx = 0
    sess["active_idx"] = idx
    sess["draft"] = queue[idx]
    return queue


def match_draft_in_batch(queue: list[dict[str, Any]], target_outlet: str | None) -> int | None:
    """Finds the best matching draft index in `batch_queue` for an outlet/client name."""
    if not target_outlet or not queue:
        return None
    q = normalize_text(target_outlet)
    if not q:
        return None
    for i, d in enumerate(queue):
        out_n = normalize_text(d.get("outlet_name", ""))
        bil_n = normalize_text(d.get("billed_to", ""))
        if q == out_n or q == bil_n:
            return i
    for i, d in enumerate(queue):
        out_n = normalize_text(d.get("outlet_name", ""))
        bil_n = normalize_text(d.get("billed_to", ""))
        if (out_n and (q in out_n or out_n in q)) or (bil_n and (q in bil_n or bil_n in q)):
            return i
    return None


def compute_mrp_diffs(items: list[dict[str, Any]], catalog_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compares saved quotation item rates against live RSBCL catalog prices."""
    diffs: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        dname = str(it.get("display_name") or "").strip()
        psz = int(it.get("pack_size") or 0) or None
        old_mrp = float(it.get("mrp") or 0.0)
        matched = match_brand_strict(dname, catalog_items, pack_ml=psz, limit=1)
        live = matched.get("selected") or (matched["candidates"][0] if matched.get("candidates") else None)
        if live and abs(float(live["mrp"]) - old_mrp) >= 0.01:
            diffs.append({
                "index": idx,
                "display_name": dname,
                "pack_label": it.get("pack_label") or live.get("pack_label"),
                "qtn_mrp": old_mrp,
                "live_mrp": float(live["mrp"]),
            })
    return diffs


def recalc_percent_discount(draft: dict[str, Any]) -> None:
    pct = float(draft.get("discount_percent") or 0)
    if pct > 0:
        gross = sum(float(it["mrp"]) * int(it["quantity"]) for it in draft.get("items", []))
        draft["discount"] = round(gross * pct / 100.0, 2)


def missing_required_fields(draft: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if not str(draft.get("billed_to") or "").strip():
        missing.append("billed_to")
    if not str(draft.get("event_date") or "").strip():
        missing.append("event_date")
    if not draft.get("items"):
        missing.append("items")
    return missing


# Tool declarations (OpenAI / Groq / Gemini normalized format)
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "upsert_multiple_quotations",
        "description": "Use whenever user gives details for 2 or more outlets/bars/clients in ONE message or voice note (e.g. '2 Brothers ke liye... aur VIP Lounge ke liye...'). Creates separate independent QUOTATION drafts in batch_queue for every outlet.",
        "parameters": {
            "type": "object",
            "properties": {
                "parent_company": {"type": "string", "description": "Optional hotel or parent company name if outlets belong to one hotel"},
                "shared_event_name": {"type": "string"},
                "shared_event_venue": {"type": "string"},
                "shared_event_date": {"type": "string"},
                "quotations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "outlet_name": {"type": "string", "description": "Bar, lounge, or client name"},
                            "billed_to": {"type": "string", "description": "Full Billed To company/bar name"},
                            "event_name": {"type": "string"},
                            "event_venue": {"type": "string"},
                            "event_date": {"type": "string"},
                            "discount_inr": {"type": "number"},
                            "discount_percent": {"type": "number"},
                            "transportation": {"type": "number"},
                            "marketing_cost": {"type": "number"},
                            "items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "query": {"type": "string"},
                                        "pack_ml": {"type": "integer"},
                                        "quantity": {"type": "integer"},
                                    },
                                    "required": ["query"],
                                },
                            },
                        },
                        "required": ["outlet_name", "items"],
                    },
                },
            },
            "required": ["quotations"],
        },
    },
    {
        "name": "update_quotation_info",
        "description": "Set or update quotation metadata: billed_to (client/company name), event_name, event_venue, event_date (e.g. '01-Jan-2027' or 'today'). Pass target_outlet when editing one specific outlet in a multi-bar batch. New drafts always stay QUOTATION.",
        "parameters": {
            "type": "object",
            "properties": {
                "target_outlet": {"type": "string", "description": "Optional outlet/client name when updating one bar inside a multi-bar batch"},
                "doc_title": {"type": "string", "description": "'QUOTATION' or 'INVOICE' (only allowed for already quoted/loaded clients)"},
                "billed_to": {"type": "string", "description": "Client / company name"},
                "event_name": {"type": "string", "description": "Event name"},
                "event_venue": {"type": "string", "description": "City / venue"},
                "event_date": {"type": "string", "description": "Event date (DD-MMM-YYYY or 'today')"},
                "skip_event_name": {"type": "boolean"},
                "skip_event_venue": {"type": "boolean"},
            },
        },
    },
    {
        "name": "add_liquor_items",
        "description": "Search RSBCL catalog strictly by exact brand and optional pack_ml (e.g. 750, 375, 180, 150, 1000). Pass target_outlet if adding to a specific bar in a batch. IMPORTANT: set `quantity` ONLY if user stated a bottle count.",
        "parameters": {
            "type": "object",
            "properties": {
                "target_outlet": {"type": "string"},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Liquor brand name"},
                            "pack_ml": {"type": "integer", "description": "Pack size in ml ONLY if user mentioned (1L -> 1000, 750ml -> 750, 150ml -> 150, etc.)"},
                            "quantity": {"type": "integer", "description": "Bottle count ONLY if explicitly stated by user; omit if not specified"},
                        },
                        "required": ["query"],
                    },
                },
            },
            "required": ["items"],
        },
    },
    {
        "name": "modify_or_remove_items",
        "description": "Update quantity or remove already-added items by 1-based item index OR brand name. Pass target_outlet when targeting one bar in a multi-bar batch.",
        "parameters": {
            "type": "object",
            "properties": {
                "target_outlet": {"type": "string"},
                "changes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer", "description": "1-based item number in current list"},
                            "query": {"type": "string", "description": "Brand name substring if index not given"},
                            "new_quantity": {"type": "integer", "description": "New bottle quantity"},
                            "remove": {"type": "boolean", "description": "True to delete item"},
                        },
                    },
                },
            },
            "required": ["changes"],
        },
    },
    {
        "name": "set_charges",
        "description": "Set discount (flat discount_inr OR discount_percent), transportation, or marketing_cost. Pass target_outlet if editing a specific bar in a multi-bar batch.",
        "parameters": {
            "type": "object",
            "properties": {
                "target_outlet": {"type": "string"},
                "discount_inr": {"type": "number", "description": "Flat discount in INR"},
                "discount_percent": {"type": "number", "description": "Percentage discount (e.g. 10 for 10%)"},
                "transportation": {"type": "number", "description": "Transportation charges in INR"},
                "marketing_cost": {"type": "number", "description": "Marketing cost in INR"},
            },
        },
    },
    {
        "name": "search_rsbcl_catalog",
        "description": "Look up live RSBCL government MRP prices for any liquor brand WITHOUT adding it to the draft.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Brand search text"},
                "pack_ml": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "show_quotation",
        "description": "Display the current live quotation/invoice summary (or batch master summary card if multiple outlets exist).",
        "parameters": {
            "type": "object",
            "properties": {
                "target_outlet": {"type": "string", "description": "Optional specific outlet to focus on"},
            },
        },
    },
    {
        "name": "generate_pdf_and_update_sheet",
        "description": "Generate and send final Design #3 PDF(s) and update Google Sheet. Set scope='all' when user asks to generate all batch quotations.",
        "parameters": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "'active' (default) or 'all' for multi-outlet batch"},
                "target_outlet": {"type": "string", "description": "Optional outlet name to generate"},
            },
        },
    },
    {
        "name": "resolve_pending_item",
        "description": "Resolve or skip items currently waiting in `CTX.pending` during variant selection.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "'select', 'skip_one', or 'clear_all'"},
                "pack_ml": {"type": "integer", "description": "Chosen pack size in ml (e.g. 750 or 180) for action='select'"},
                "variant_index": {"type": "integer", "description": "1-based option index for action='select'"},
                "quantity": {"type": "integer", "description": "Bottle quantity if user gave it"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "load_client_quotation",
        "description": "Fetch an existing client's saved QUOTATION from records (Redis + Google Sheets) by company/client name or quotation no. Call when user says 'generate quotation for <Company>' or references another client's bill.",
        "parameters": {
            "type": "object",
            "properties": {
                "client_name": {"type": "string", "description": "Client / company name or QTN number"},
            },
            "required": ["client_name"],
        },
    },
    {
        "name": "convert_company_to_invoice",
        "description": "Convert a company's previously generated & agreed QUOTATION (from Redis or Google Sheets, even 7+ days old) into an INVOICE (INV/<FY>/<MM>/<UNIQ_ID>). Call whenever owner says 'generate invoice for <Company>' or '<Company> ka invoice banao'.",
        "parameters": {
            "type": "object",
            "properties": {
                "client_name": {"type": "string", "description": "Company / client name whose agreed quotation should be invoiced"},
                "quotation_no": {"type": "string", "description": "Optional specific QTN number if multiple quotations exist"},
                "use_latest_mrp": {"type": "boolean", "description": "True only if owner explicitly asks to recalculate invoice using today's new RSBCL MRPs"},
            },
            "required": ["client_name"],
        },
    },
    {
        "name": "start_new_quotation",
        "description": "Clear current draft/batch ONLY when user explicitly asks to start a brand-new empty quotation ('naya bill shuru karo', 'start fresh', 'reset'). NEVER call on 'wapis quotation do' or 'dikhao'.",
        "parameters": {"type": "object", "properties": {}},
    },
]


class DraftToolSession:
    """Executes tool calls deterministically against the user's draft(s) and RSBCL catalog."""

    def __init__(self, sess: dict[str, Any], catalog_items: list[dict[str, Any]]):
        self.sess = sess
        self.catalog_items = catalog_items
        ensure_batch_queue(self.sess)
        self.updates: list[str] = []
        self.ui: dict[str, Any] = {
            "show_summary": False,
            "show_batch": False,
            "generate_pdf": False,
            "generate_batch": False,
            "reset": False,
            "search_results": None,
            "invoice_candidates": None,
            "quotation_required_for": None,
        }
        self.pending_new: list[dict[str, Any]] = []
        self.pending_resolved = False
        self.mutated = False

    @property
    def batch_queue(self) -> list[dict[str, Any]]:
        return ensure_batch_queue(self.sess)

    @property
    def draft(self) -> dict[str, Any]:
        q = self.batch_queue
        idx = int(self.sess.get("active_idx") or 0)
        return q[idx]

    def _resolve_target_draft(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        q = self.batch_queue
        t = (args or {}).get("target_outlet")
        if t:
            idx = match_draft_in_batch(q, str(t))
            if idx is not None:
                self.sess["active_idx"] = idx
                self.sess["draft"] = q[idx]
                return q[idx]
        return self.draft

    def _mark_revision_if_completed(self, d: dict[str, Any] | None = None) -> None:
        target = d or self.draft
        if self.sess.get("state") == "COMPLETED":
            if target.get("doc_no") and target.get("doc_title") == "QUOTATION":
                target["_is_revision"] = True
            self.sess["state"] = "CONFIRM"

    def execute(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        args = args or {}
        if name == "upsert_multiple_quotations":
            return self._tool_upsert_batch(args)
        if name == "update_quotation_info":
            return self._tool_update_info(args)
        if name == "add_liquor_items":
            return self._tool_add_items(args)
        if name == "modify_or_remove_items":
            return self._tool_modify_items(args)
        if name == "set_charges":
            return self._tool_set_charges(args)
        if name == "search_rsbcl_catalog":
            return self._tool_search_catalog(args)
        if name == "show_quotation":
            return self._tool_show_quotation(args)
        if name == "generate_pdf_and_update_sheet":
            return self._tool_generate_pdf(args)
        if name == "resolve_pending_item":
            return self._tool_resolve_pending(args)
        if name == "load_client_quotation":
            return self._tool_load_client(args)
        if name == "convert_company_to_invoice":
            return self._tool_convert_invoice(args)
        if name == "start_new_quotation":
            return self._tool_start_new()
        return {"ok": False, "error": f"Unknown tool: {name}"}

    def _match_items_into_draft(
        self,
        d: dict[str, Any],
        req_items: list[dict[str, Any]],
        outlet_label: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
        added_info: list[dict[str, Any]] = []
        pending_info: list[dict[str, Any]] = []

        for req in req_items:
            q = str(req.get("query") or "").strip()
            if not q or is_asr_noise(q):
                continue
            pack_ml = req.get("pack_ml")
            if pack_ml is not None:
                try:
                    pack_ml = int(pack_ml)
                except (TypeError, ValueError):
                    pack_ml = None

            raw_qty = req.get("quantity")
            qty: int | None = None
            if raw_qty is not None:
                try:
                    q_int = int(raw_qty)
                    if q_int > 0:
                        qty = q_int
                except (TypeError, ValueError):
                    qty = None

            if pack_ml is None or qty is None:
                parsed_q, parsed_pack, parsed_qty = extract_pack_and_qty(q)
                if parsed_q:
                    q = parsed_q
                if pack_ml is None and parsed_pack is not None:
                    pack_ml = parsed_pack
                if qty is None and parsed_qty is not None and parsed_qty > 0:
                    qty = parsed_qty

            if pack_ml is not None and (pack_ml < 50 or pack_ml > 2000):
                return added_info, pending_info, {
                    "ok": False,
                    "invalid_pack_ml": pack_ml,
                    "reason": f"{pack_ml}ml valid liquor bottle size nahi hai (50ml–2000ml hota hai). Kya {pack_ml} discount INR ya bottle quantity hai?",
                }

            match = match_brand_strict(q, self.catalog_items, pack_ml=pack_ml, limit=6)
            status = match["status"]
            cands = match["candidates"]
            avail_packs = match["available_packs"]
            qty_lbl = f" x{qty}" if qty is not None else ""
            raw_desc = f"{q}{f' {pack_ml}ml' if pack_ml else ''}{qty_lbl}".strip()
            tag = f"[{outlet_label}] " if outlet_label else ""

            if status == "brand_not_found":
                entry = {
                    "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                    "quantity": qty, "status": "brand_not_found", "selected": None, "candidates": [],
                    "available_packs": [], "outlet_label": outlet_label,
                }
                d.setdefault("pending_matches", []).append(entry)
                if d is self.draft:
                    self.pending_new.append(entry)
                pending_info.append({"outlet": outlet_label, "query": raw_desc, "status": "brand_not_found"})
                continue

            if status == "pack_unavailable":
                entry = {
                    "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                    "quantity": qty, "status": "pack_unavailable",
                    "requested_pack": pack_ml,
                    "available_packs": avail_packs,
                    "selected": None, "candidates": cands, "outlet_label": outlet_label,
                }
                d.setdefault("pending_matches", []).append(entry)
                if d is self.draft:
                    self.pending_new.append(entry)
                pending_info.append({
                    "outlet": outlet_label,
                    "query": raw_desc,
                    "status": "pack_unavailable",
                    "requested_pack_ml": pack_ml,
                    "available_packs_ml": avail_packs,
                })
                continue

            if status == "exact_match" and match["selected"]:
                top = match["selected"]
                if qty is None:
                    entry = {
                        "raw_line": raw_desc, "query": q, "pack_ml": int(top["pack_size"]),
                        "quantity": None, "status": "need_qty",
                        "selected": dict(top), "candidates": [dict(top)],
                        "available_packs": avail_packs, "outlet_label": outlet_label,
                    }
                    d.setdefault("pending_matches", []).append(entry)
                    if d is self.draft:
                        self.pending_new.append(entry)
                    pending_info.append({
                        "outlet": outlet_label,
                        "query": raw_desc, "status": "need_qty",
                        "matched_brand": f"{top['display_name']} ({top['pack_label']}) - ₹{top['mrp']:.0f}",
                    })
                else:
                    sel = dict(top)
                    sel["quantity"] = qty
                    d.setdefault("items", []).append(sel)
                    self.updates.append(f"{tag}+ {sel['display_name']} ({sel['pack_label']}) x{qty}")
                    self.mutated = True
                    added_info.append({
                        "display_name": sel["display_name"],
                        "pack_label": sel["pack_label"],
                        "mrp": sel["mrp"],
                        "quantity": qty,
                        "amount": round(float(sel["mrp"]) * qty, 2),
                    })
                continue

            entry = {
                "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                "quantity": qty, "status": "ambiguous",
                "selected": None, "candidates": cands,
                "available_packs": avail_packs, "outlet_label": outlet_label,
            }
            d.setdefault("pending_matches", []).append(entry)
            if d is self.draft:
                self.pending_new.append(entry)
            pending_info.append({
                "outlet": outlet_label,
                "query": raw_desc,
                "status": "ambiguous",
                "top_candidates": [f"{c['display_name']} ({c['pack_label']}) - ₹{c['mrp']:.0f}" for c in cands[:4]],
            })

        recalc_percent_discount(d)
        return added_info, pending_info, None

    def _tool_upsert_batch(self, args: dict[str, Any]) -> dict[str, Any]:
        q_list = args.get("quotations") or []
        if not q_list:
            return {"ok": False, "error": "quotations list required"}

        parent_co = str(args.get("parent_company") or "").strip()
        sh_event = str(args.get("shared_event_name") or "").strip()
        sh_venue = str(args.get("shared_event_venue") or "").strip()
        sh_date_raw = str(args.get("shared_event_date") or "").strip()
        sh_date = (extract_explicit_date(sh_date_raw) or normalize_date_str(sh_date_raw)) if sh_date_raw else ""

        new_queue: list[dict[str, Any]] = []
        batch_report: list[dict[str, Any]] = []
        self.pending_new.clear()

        for q_spec in q_list:
            outlet = str(q_spec.get("outlet_name") or q_spec.get("billed_to") or "").strip()
            billed_to = str(q_spec.get("billed_to") or "").strip()
            if not billed_to:
                billed_to = f"{outlet} ({parent_co})" if (parent_co and outlet and parent_co.lower() not in outlet.lower()) else (outlet or parent_co or "Client")

            d = new_empty_draft()
            d["doc_title"] = "QUOTATION"
            d["outlet_name"] = outlet or billed_to
            d["billed_to"] = billed_to
            d["event_name"] = str(q_spec.get("event_name") or sh_event or "").strip()
            d["event_venue"] = str(q_spec.get("event_venue") or sh_venue or "").strip()
            ev_dt_raw = str(q_spec.get("event_date") or "").strip()
            d["event_date"] = (
                (extract_explicit_date(ev_dt_raw) or normalize_date_str(ev_dt_raw) or sh_date)
                if ev_dt_raw else sh_date
            )
            if not d["event_date"]:
                d["event_date"] = datetime.now(IST).strftime("%d-%b-%Y")

            if q_spec.get("discount_percent") is not None:
                d["discount_percent"] = max(0.0, float(q_spec["discount_percent"]))
            elif q_spec.get("discount_inr") is not None:
                d["discount"] = max(0.0, float(q_spec["discount_inr"]))
            if q_spec.get("transportation") is not None:
                d["transportation"] = max(0.0, float(q_spec["transportation"]))
            if q_spec.get("marketing_cost") is not None:
                d["marketing_cost"] = max(0.0, float(q_spec["marketing_cost"]))

            added, pending, err = self._match_items_into_draft(d, q_spec.get("items") or [], outlet_label=d["outlet_name"])
            if err:
                return err

            new_queue.append(d)
            batch_report.append({
                "outlet": d["outlet_name"],
                "billed_to": d["billed_to"],
                "added_count": len(added),
                "pending_count": len(pending),
                "totals": compute_totals(d),
            })

        self.sess["batch_queue"] = new_queue
        self.sess["active_idx"] = 0
        self.sess["draft"] = new_queue[0]
        self.pending_new = list(new_queue[0].get("pending_matches") or [])
        self.mutated = True
        if len(new_queue) > 1:
            self.ui["show_batch"] = True
        self.updates.append(f"Batch ready: {len(new_queue)} outlets")
        return {"ok": True, "batch_count": len(new_queue), "outlets": batch_report}

    def _tool_update_info(self, args: dict[str, Any]) -> dict[str, Any]:
        d = self._resolve_target_draft(args)
        self._mark_revision_if_completed(d)
        changed: dict[str, Any] = {}
        tag = f"[{d.get('outlet_name')}] " if len(self.batch_queue) > 1 and d.get("outlet_name") else ""

        title = str(args.get("doc_title") or "").strip().upper()
        if title == "INVOICE" and d.get("doc_title") != "INVOICE":
            # Quotation-First policy: direct INVOICE switch allowed ONLY if a saved Quotation exists
            has_qtn = bool(d.get("source_qtn_no") or (d.get("doc_no") or "").upper().startswith("QTN"))
            if not has_qtn:
                return {
                    "ok": False,
                    "quotation_first_enforced": True,
                    "reason": "Rule ke hisab se pehle Quotation banega. Pehle Quotation generate karein, ya kisi existing company ka naam bolein jiska Quotation records mein saved ho.",
                }
            d["source_qtn_no"] = d.get("source_qtn_no") or d.get("doc_no")
            d["doc_no"] = ""
            d["doc_title"] = "INVOICE"
            changed["doc_title"] = "INVOICE"
            self.updates.append(f"{tag}Type: INVOICE")
            self.mutated = True
        elif title == "QUOTATION" and d.get("doc_title") != "QUOTATION":
            d["doc_title"] = "QUOTATION"
            changed["doc_title"] = "QUOTATION"
            self.updates.append(f"{tag}Type: QUOTATION")

        for fld, lbl in [("billed_to", "Client"), ("event_name", "Event"), ("event_venue", "Venue")]:
            val = args.get(fld)
            if isinstance(val, str) and val.strip() and not is_asr_noise(val):
                clean = val.strip()
                if str(d.get(fld) or "").strip() != clean:
                    d[fld] = clean
                    changed[fld] = clean
                    self.updates.append(f"{tag}{lbl}: {clean}")
                    self.mutated = True

        dt_raw = args.get("event_date")
        if isinstance(dt_raw, str) and dt_raw.strip() and not is_asr_noise(dt_raw):
            parsed = extract_explicit_date(dt_raw) or normalize_date_str(dt_raw)
            if parsed and str(d.get("event_date") or "").strip() != parsed:
                d["event_date"] = parsed
                changed["event_date"] = parsed
                self.updates.append(f"{tag}Date: {parsed}")
                self.mutated = True

        if args.get("skip_event_name"):
            d["event_name"] = ""
            if "event_name" not in d.setdefault("skipped_fields", []):
                d["skipped_fields"].append("event_name")
            changed["event_name"] = "skipped"
        if args.get("skip_event_venue"):
            d["event_venue"] = ""
            if "event_venue" not in d.setdefault("skipped_fields", []):
                d["skipped_fields"].append("event_venue")
            changed["event_venue"] = "skipped"

        return {"ok": True, "changed": changed, "missing_required": missing_required_fields(d)}

    def _tool_add_items(self, args: dict[str, Any]) -> dict[str, Any]:
        d = self._resolve_target_draft(args)
        self._mark_revision_if_completed(d)
        outlet_lbl = d.get("outlet_name") or "" if len(self.batch_queue) > 1 else ""
        added_info, pending_info, err = self._match_items_into_draft(d, args.get("items") or [], outlet_label=outlet_lbl)
        if err:
            return err
        return {"ok": True, "added": added_info, "needs_pick": pending_info, "totals": compute_totals(d)}

    def _tool_modify_items(self, args: dict[str, Any]) -> dict[str, Any]:
        d = self._resolve_target_draft(args)
        self._mark_revision_if_completed(d)
        items = d.get("items", [])
        changed_msgs: list[str] = []
        indices_to_remove: set[int] = set()
        tag = f"[{d.get('outlet_name')}] " if len(self.batch_queue) > 1 and d.get("outlet_name") else ""

        for ch in args.get("changes") or []:
            idx_1 = ch.get("index")
            q = normalize_text(str(ch.get("query") or ""))
            remove = bool(ch.get("remove"))
            new_qty = ch.get("new_quantity")

            matched_indices: list[int] = []
            if idx_1 is not None:
                try:
                    i0 = int(idx_1) - 1
                    if 0 <= i0 < len(items):
                        matched_indices.append(i0)
                except (TypeError, ValueError):
                    pass
            elif q:
                for i0, it in enumerate(items):
                    if q in normalize_text(it.get("display_name", "")):
                        matched_indices.append(i0)

            for i0 in matched_indices:
                it = items[i0]
                if remove or (new_qty is not None and int(new_qty) <= 0):
                    indices_to_remove.add(i0)
                    msg = f"{tag}Removed {it['display_name']}"
                    changed_msgs.append(msg)
                    self.updates.append(msg)
                    self.mutated = True
                elif new_qty is not None:
                    nq = max(1, int(new_qty))
                    if int(it["quantity"]) != nq:
                        it["quantity"] = nq
                        msg = f"{tag}{it['display_name']} qty={nq}"
                        changed_msgs.append(msg)
                        self.updates.append(msg)
                        self.mutated = True

        if indices_to_remove:
            d["items"] = [it for idx, it in enumerate(items) if idx not in indices_to_remove]

        recalc_percent_discount(d)
        if not changed_msgs:
            return {"ok": False, "no_op": True, "reason": "No matching item found in active draft", "items_count": len(d["items"])}
        return {"ok": True, "changed": changed_msgs, "items_count": len(d["items"]), "totals": compute_totals(d)}

    def _tool_set_charges(self, args: dict[str, Any]) -> dict[str, Any]:
        d = self._resolve_target_draft(args)
        self._mark_revision_if_completed(d)
        tag = f"[{d.get('outlet_name')}] " if len(self.batch_queue) > 1 and d.get("outlet_name") else ""

        if args.get("discount_percent") is not None:
            pct = max(0.0, float(args["discount_percent"]))
            d["discount_percent"] = pct
            recalc_percent_discount(d)
            self.updates.append(f"{tag}Discount: {pct:g}% ({format_inr(d['discount'])})")
            self.mutated = True
        elif args.get("discount_inr") is not None:
            val = max(0.0, float(args["discount_inr"]))
            if float(d.get("discount") or 0) != val or float(d.get("discount_percent") or 0) != 0.0:
                d["discount_percent"] = 0.0
                d["discount"] = val
                self.updates.append(f"{tag}Discount: {format_inr(val)}")
                self.mutated = True

        for arg_k, draft_k, lbl in [
            ("transportation", "transportation", "Transport"),
            ("marketing_cost", "marketing_cost", "Marketing"),
        ]:
            if args.get(arg_k) is not None:
                val = max(0.0, float(args[arg_k]))
                if float(d.get(draft_k) or 0) != val:
                    d[draft_k] = val
                    self.updates.append(f"{tag}{lbl}: {format_inr(val)}")
                    self.mutated = True

        return {"ok": True, "totals": compute_totals(d)}

    def _tool_search_catalog(self, args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or "").strip()
        pack_ml = args.get("pack_ml")
        if pack_ml is not None:
            try:
                pack_ml = int(pack_ml)
            except (TypeError, ValueError):
                pack_ml = None
        cands = search_brands(q, self.catalog_items, pack_ml=pack_ml, limit=8)
        self.ui["search_results"] = {"query": q, "candidates": cands}
        return {
            "ok": True,
            "query": q,
            "results": [
                {"display_name": c["display_name"], "pack_label": c["pack_label"], "mrp": c["mrp"], "type": c.get("type", "")}
                for c in cands
            ],
        }

    def _tool_show_quotation(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if len(self.batch_queue) > 1 and not (args or {}).get("target_outlet"):
            self.ui["show_batch"] = True
            return {
                "ok": True,
                "showing_batch": True,
                "batch_count": len(self.batch_queue),
                "outlets": [
                    {"outlet": d.get("outlet_name") or d.get("billed_to"), "items": len(d.get("items", [])), "total": compute_totals(d)["total"]}
                    for d in self.batch_queue
                ],
            }
        d = self._resolve_target_draft(args)
        self.ui["show_summary"] = True
        totals = compute_totals(d)
        return {
            "ok": True,
            "showing_preview": True,
            "doc_title": d.get("doc_title"),
            "doc_no": d.get("doc_no") or "(auto)",
            "billed_to": d.get("billed_to") or None,
            "event_name": d.get("event_name") or None,
            "event_venue": d.get("event_venue") or None,
            "event_date": d.get("event_date") or None,
            "items_count": len(d.get("items", [])),
            "totals": totals,
            "missing_required": missing_required_fields(d),
        }

    def _tool_generate_pdf(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        scope = str((args or {}).get("scope") or "active").strip().lower()
        target_outlet = (args or {}).get("target_outlet")
        queue = self.batch_queue

        if (scope == "all" or (len(queue) > 1 and not target_outlet)):
            not_ready = [
                d.get("outlet_name") or d.get("billed_to") or f"Outlet #{i+1}"
                for i, d in enumerate(queue)
                if missing_required_fields(d) or d.get("pending_matches")
            ]
            if not_ready:
                self.ui["queued_generate_pdf"] = True
                return {"ok": False, "ready": False, "not_ready_outlets": not_ready}
            self.ui["generate_batch"] = True
            return {"ok": True, "ready": True, "batch_count": len(queue)}

        d = self._resolve_target_draft(args)
        self._mark_revision_if_completed(d)
        missing = missing_required_fields(d)
        pending_count = len(d.get("pending_matches") or []) + (len(self.pending_new) if d is self.draft else 0)
        if missing or pending_count:
            self.ui["queued_generate_pdf"] = True
            return {
                "ok": False,
                "ready": False,
                "missing_required": missing,
                "pending_items": pending_count,
                "first_pending": (
                    (d.get("pending_matches") or self.pending_new)[0].get("raw_line")
                    if pending_count else None
                ),
            }
        self.ui["generate_pdf"] = True
        return {"ok": True, "ready": True, "totals": compute_totals(d)}

    def _tool_resolve_pending(self, args: dict[str, Any]) -> dict[str, Any]:
        self._mark_revision_if_completed()
        d = self.draft
        pending = list(d.get("pending_matches") or [])
        if not pending:
            return {"ok": False, "reason": "No pending items waiting for selection"}

        action = str(args.get("action") or "skip_one").strip().lower()
        self.pending_resolved = True

        if action == "clear_all":
            cleared = len(pending)
            d["pending_matches"] = []
            self.updates.append(f"Cleared {cleared} pending item(s)")
            self.mutated = True
            return {"ok": True, "cleared": cleared, "remaining_pending": 0}

        entry = pending[0]
        if action == "skip_one":
            pending.pop(0)
            d["pending_matches"] = pending
            self.updates.append(f"Skipped {entry.get('query') or entry.get('raw_line')}")
            self.mutated = True
            return {"ok": True, "skipped": entry.get("raw_line"), "remaining_pending": len(pending)}

        cands = list(entry.get("candidates") or [])
        chosen = None
        v_idx = args.get("variant_index")
        req_pack = args.get("pack_ml")
        if v_idx is not None:
            try:
                i0 = int(v_idx) - 1
                if 0 <= i0 < len(cands):
                    chosen = dict(cands[i0])
            except (TypeError, ValueError):
                chosen = None
        if chosen is None and req_pack is not None:
            try:
                p_int = int(req_pack)
                for c in cands:
                    if int(c.get("pack_size") or 0) == p_int:
                        chosen = dict(c)
                        break
            except (TypeError, ValueError):
                chosen = None
        if chosen is None and len(cands) == 1:
            chosen = dict(cands[0])

        if chosen is None:
            avail = [f"{c['display_name']} ({c['pack_label']})" for c in cands[:5]]
            return {"ok": False, "reason": "Requested option not in pending candidates", "available_options": avail}

        pending.pop(0)
        qty = args.get("quantity") or entry.get("quantity")
        if qty is not None and int(qty) > 0:
            chosen["quantity"] = int(qty)
            d.setdefault("items", []).append(chosen)
            d["pending_matches"] = pending
            recalc_percent_discount(d)
            self.updates.append(f"+ {chosen['display_name']} ({chosen['pack_label']}) x{chosen['quantity']}")
            self.mutated = True
            return {"ok": True, "added": chosen["display_name"], "quantity": chosen["quantity"], "remaining_pending": len(pending)}

        pending.insert(0, {
            "raw_line": entry.get("raw_line", chosen["display_name"]),
            "query": entry.get("query", chosen["display_name"]),
            "pack_ml": int(chosen.get("pack_size") or 0),
            "quantity": None,
            "status": "need_qty",
            "selected": chosen,
            "candidates": [chosen],
            "available_packs": entry.get("available_packs", []),
        })
        d["pending_matches"] = pending
        self.mutated = True
        return {"ok": True, "selected_variant": chosen["display_name"], "status": "need_qty", "remaining_pending": len(pending)}

    def _hydrate_saved_record_to_draft(
        self,
        found: dict[str, Any],
        target_doc_title: str = "QUOTATION",
        preserve_prices: bool = True,
    ) -> dict[str, Any]:
        loaded_items: list[dict[str, Any]] = []
        for row_it in found.get("items") or []:
            dname = str(row_it.get("display_name") or "").strip()
            psz = int(row_it.get("pack_size") or 0) or None
            qty = max(1, int(row_it.get("quantity") or 1))
            saved_mrp = float(row_it.get("mrp") or 0.0)
            matched = match_brand_strict(dname, self.catalog_items, pack_ml=psz, limit=1)
            live_item = matched["selected"] or (matched["candidates"][0] if matched["candidates"] else None)

            if live_item and (not preserve_prices or saved_mrp <= 0):
                item_obj = dict(live_item)
                item_obj["quantity"] = qty
                loaded_items.append(item_obj)
            elif live_item:
                item_obj = dict(live_item)
                item_obj["mrp"] = saved_mrp
                item_obj["quantity"] = qty
                loaded_items.append(item_obj)
            else:
                loaded_items.append({
                    "display_name": dname,
                    "pack_label": row_it.get("pack_label") or (f"{psz}ML" if psz else ""),
                    "pack_size": psz or 0,
                    "mrp": saved_mrp,
                    "quantity": qty,
                })

        d = new_empty_draft()
        src_doc_no = str(found.get("doc_no") or "")
        if target_doc_title == "INVOICE":
            d.update({
                "doc_title": "INVOICE",
                "doc_no": "",
                "source_qtn_no": src_doc_no,
                "status": "INVOICED",
            })
        else:
            d.update({
                "doc_title": str(found.get("doc_title") or "QUOTATION"),
                "doc_no": src_doc_no,
                "source_qtn_no": str(found.get("source_qtn_no") or ""),
                "status": str(found.get("status") or "QUOTED"),
                "_is_revision": bool(src_doc_no),
            })

        d.update({
            "billed_to": str(found.get("billed_to") or ""),
            "outlet_name": str(found.get("outlet_name") or found.get("billed_to") or ""),
            "event_name": str(found.get("event_name") or ""),
            "event_venue": str(found.get("event_venue") or ""),
            "event_date": str(found.get("event_date") or ""),
            "items": loaded_items,
            "discount": float(found.get("discount") or 0.0),
            "discount_percent": float(found.get("discount_percent") or 0.0),
            "transportation": float(found.get("transportation") or 0.0),
            "marketing_cost": float(found.get("marketing_cost") or 0.0),
            "mrp_diffs": compute_mrp_diffs(loaded_items, self.catalog_items),
        })
        recalc_percent_discount(d)
        return d

    def _gather_company_records(self, client_q: str, doc_title: str | None = "QUOTATION") -> list[dict[str, Any]]:
        """Merges Redis (recent 100) + Google Sheets historical records deduplicated by base doc_no."""
        redis_hits = find_orders_for_company(client_q, doc_title=doc_title, limit=8)
        sheet_hits = lookup_orders_from_sheet(client_q, doc_title=doc_title, limit=8)
        seen: set[str] = set()
        merged: list[dict[str, Any]] = []
        for rec in redis_hits + sheet_hits:
            base = str(rec.get("doc_no") or "").split("-R")[0].lower()
            key = f"{rec.get('doc_title','')}:{base}" if base else f"{len(merged)}"
            if key in seen:
                continue
            seen.add(key)
            merged.append(rec)
        return merged

    def _tool_load_client(self, args: dict[str, Any]) -> dict[str, Any]:
        client_q = str(args.get("client_name") or "").strip()
        if not client_q:
            return {"ok": False, "found": False, "error": "client_name required"}

        records = self._gather_company_records(client_q, doc_title="QUOTATION")
        if not records:
            records = self._gather_company_records(client_q, doc_title=None)

        if not records:
            # No prior quotation in records -> start fresh QUOTATION for this company name!
            d = new_empty_draft()
            d["billed_to"] = client_q
            d["outlet_name"] = client_q
            self.sess["batch_queue"] = [d]
            self.sess["active_idx"] = 0
            self.sess["draft"] = d
            self.mutated = True
            self.updates.append(f"Client: {client_q}")
            return {
                "ok": True,
                "found": False,
                "started_for_company": client_q,
                "missing_required": missing_required_fields(d),
            }

        found = records[0]
        loaded_draft = self._hydrate_saved_record_to_draft(found, target_doc_title="QUOTATION", preserve_prices=True)
        self.sess["batch_queue"] = [loaded_draft]
        self.sess["active_idx"] = 0
        self.sess["draft"] = loaded_draft
        self.sess["state"] = "CONFIRM"
        self.ui["show_summary"] = True
        self.mutated = True
        self.updates.append(f"Loaded {loaded_draft['billed_to']} ({loaded_draft.get('doc_no') or 'record'})")
        return {
            "ok": True,
            "found": True,
            "doc_no": loaded_draft["doc_no"],
            "billed_to": loaded_draft["billed_to"],
            "event_date": loaded_draft["event_date"],
            "items": [f"{it['display_name']} ({it['pack_label']}) x{it['quantity']}" for it in loaded_draft["items"]],
            "mrp_diffs_count": len(loaded_draft.get("mrp_diffs") or []),
            "totals": compute_totals(loaded_draft),
        }

    def _tool_convert_invoice(self, args: dict[str, Any]) -> dict[str, Any]:
        client_q = str(args.get("client_name") or "").strip()
        qtn_no = str(args.get("quotation_no") or "").strip().lower()
        use_latest_mrp = bool(args.get("use_latest_mrp"))

        if not client_q:
            return {"ok": False, "error": "client_name required"}

        records = self._gather_company_records(client_q, doc_title="QUOTATION")

        # Also check if current completed session draft belongs to this client
        cur = self.draft
        if (
            cur.get("doc_title") == "QUOTATION"
            and cur.get("doc_no")
            and normalize_text(client_q) in normalize_text(cur.get("billed_to", ""))
        ):
            cur_base = str(cur["doc_no"]).split("-R")[0].lower()
            if not any(str(r.get("doc_no") or "").split("-R")[0].lower() == cur_base for r in records):
                records.insert(0, copy.deepcopy(cur))

        if not records:
            self.ui["quotation_required_for"] = client_q
            return {
                "ok": False,
                "quotation_required": True,
                "client_query": client_q,
                "reason": f"'{client_q}' ka koi saved Quotation records mein nahi mila. Pehle Quotation (`QTN.<Company>`) generate karna zaroori hai.",
            }

        chosen: dict[str, Any] | None = None
        if qtn_no:
            for r in records:
                if qtn_no == str(r.get("doc_no") or "").lower():
                    chosen = r
                    break

        if chosen is None and len(records) > 1:
            # Prefer un-invoiced open quotation if unambiguous; else ask owner to pick
            un_invoiced = [r for r in records if "INVOICED" not in str(r.get("status") or "").upper()]
            if len(un_invoiced) == 1:
                chosen = un_invoiced[0]
            else:
                self.ui["invoice_candidates"] = records[:6]
                self.mutated = True
                return {
                    "ok": True,
                    "needs_quotation_pick": True,
                    "candidates": [
                        {
                            "doc_no": r.get("doc_no"),
                            "billed_to": r.get("billed_to"),
                            "event_date": r.get("event_date"),
                            "status": r.get("status") or "QUOTED",
                        }
                        for r in records[:6]
                    ],
                }
        elif chosen is None:
            chosen = records[0]

        inv_draft = self._hydrate_saved_record_to_draft(
            chosen,
            target_doc_title="INVOICE",
            preserve_prices=not use_latest_mrp,
        )
        inv_draft["doc_no"] = make_invoice_no(source_qtn_no=inv_draft["source_qtn_no"])
        self.sess["batch_queue"] = [inv_draft]
        self.sess["active_idx"] = 0
        self.sess["draft"] = inv_draft
        self.sess["state"] = "CONFIRM"
        self.ui["show_summary"] = True
        self.mutated = True
        self.updates.append(f"Converted {chosen.get('doc_no')} -> {inv_draft['doc_no']}")
        return {
            "ok": True,
            "converted": True,
            "source_qtn_no": inv_draft["source_qtn_no"],
            "invoice_no": inv_draft["doc_no"],
            "billed_to": inv_draft["billed_to"],
            "mrp_diffs": inv_draft.get("mrp_diffs") or [],
            "totals": compute_totals(inv_draft),
        }

    def _tool_start_new(self) -> dict[str, Any]:
        old = self.sess.get("draft") or {}
        if old.get("billed_to") or old.get("items"):
            self.sess["prev_draft"] = copy.deepcopy(old)
        fresh = new_empty_draft()
        self.sess["batch_queue"] = [fresh]
        self.sess["active_idx"] = 0
        self.sess["draft"] = fresh
        self.sess["state"] = None
        self.sess["extracted_pending"] = None
        self.sess["history"] = []
        self.pending_new.clear()
        self.updates = ["Started fresh quotation"]
        self.ui = {
            "show_summary": False,
            "show_batch": False,
            "generate_pdf": False,
            "generate_batch": False,
            "reset": True,
            "search_results": None,
            "invoice_candidates": None,
            "quotation_required_for": None,
        }
        self.mutated = True
        return {"ok": True, "reset": True, "can_restore": bool(self.sess.get("prev_draft"))}
