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
from lib.sheets_client import lookup_order_from_sheet
from lib.storage import find_recent_order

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
        "name": "update_quotation_info",
        "description": "Set or update quotation/invoice metadata: doc_title ('QUOTATION' or 'INVOICE'), billed_to (client name), event_name, event_venue (city/hotel), event_date (e.g. '01-Jan-2027' or 'today'). Set skip_event_name=true or skip_event_venue=true if user skips them.",
        "parameters": {
            "type": "object",
            "properties": {
                "doc_title": {"type": "string", "description": "'QUOTATION' or 'INVOICE'"},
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
        "description": "Search RSBCL catalog & Google Sheet pricelist strictly by exact brand and optional pack_ml (e.g. 750, 375, 180, 150, 1000). IMPORTANT: Only set `quantity` if user explicitly stated a bottle count; otherwise omit/null so user can choose qty.",
        "parameters": {
            "type": "object",
            "properties": {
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
        "description": "Update quantity or remove already-added items by 1-based item index (1, 2, 3...) OR brand name.",
        "parameters": {
            "type": "object",
            "properties": {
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
        "description": "Set discount (either flat discount_inr OR discount_percent), transportation cost, or marketing_cost. Pass 0 to remove a charge.",
        "parameters": {
            "type": "object",
            "properties": {
                "discount_inr": {"type": "number", "description": "Flat discount in INR (use for replacements like '30000 instead of 20000' -> 30000)"},
                "discount_percent": {"type": "number", "description": "Percentage discount (e.g. 10 for 10%)"},
                "transportation": {"type": "number", "description": "Transportation charges in INR"},
                "marketing_cost": {"type": "number", "description": "Marketing cost in INR"},
            },
        },
    },
    {
        "name": "search_rsbcl_catalog",
        "description": "Look up live RSBCL government MRP prices for any liquor brand WITHOUT adding it to the draft. Use when user asks price/rate or wants to check price before adding.",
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
        "description": "Display the current live quotation/invoice summary card with all client details, items, totals, and edit buttons. Call whenever user asks to see/preview/show/check the quotation.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "generate_pdf_and_update_sheet",
        "description": "Generate and send the final Design #3 PDF and log/update Google Sheet. Supports revising an already generated quotation.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "resolve_pending_item",
        "description": "Resolve or skip items currently waiting in `CTX.pending` during variant selection. Call when `CTX.pending` exists and user chooses a pack size (e.g. '750ml 10'), option number, skips current item, or clears pending items ('pending hatao', 'skip all').",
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
        "description": "Fetch and load an existing client's quotation/invoice from memory or Google Sheets into the active session so edits apply cleanly without asking client name again. Call whenever user mentions another client's bill (e.g. 'Mr Rakesh ke bill mein...').",
        "parameters": {
            "type": "object",
            "properties": {
                "client_name": {"type": "string", "description": "Client name or quotation number (e.g. 'Mr Rakesh' or 'QTN-2026-001')"},
            },
            "required": ["client_name"],
        },
    },
    {
        "name": "start_new_quotation",
        "description": "Clear the current draft ONLY when user clearly asks to start a brand-new empty quotation ('naya bill shuru karo', 'start fresh', 'reset'). NEVER call for 'wapis quotation do', 'bura/pura quotation do', or 'dikhao'.",
        "parameters": {"type": "object", "properties": {}},
    },
]


class DraftToolSession:
    """Executes tool calls deterministically against the user's draft and catalog."""

    def __init__(self, sess: dict[str, Any], catalog_items: list[dict[str, Any]]):
        self.sess = sess
        self.catalog_items = catalog_items
        self.updates: list[str] = []
        self.ui: dict[str, Any] = {
            "show_summary": False,
            "generate_pdf": False,
            "reset": False,
            "search_results": None,
        }
        self.pending_new: list[dict[str, Any]] = []
        self.pending_resolved = False
        self.mutated = False

    @property
    def draft(self) -> dict[str, Any]:
        return self.sess.setdefault("draft", new_empty_draft())

    def _mark_revision_if_completed(self) -> None:
        if self.sess.get("state") == "COMPLETED":
            if self.draft.get("doc_no"):
                self.draft["_is_revision"] = True
            self.sess["state"] = "CONFIRM"

    def execute(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        args = args or {}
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
            return self._tool_show_quotation()
        if name == "generate_pdf_and_update_sheet":
            return self._tool_generate_pdf()
        if name == "resolve_pending_item":
            return self._tool_resolve_pending(args)
        if name == "load_client_quotation":
            return self._tool_load_client(args)
        if name == "start_new_quotation":
            return self._tool_start_new()
        return {"ok": False, "error": f"Unknown tool: {name}"}

    def _tool_update_info(self, args: dict[str, Any]) -> dict[str, Any]:
        self._mark_revision_if_completed()
        d = self.draft
        changed: dict[str, Any] = {}

        title = str(args.get("doc_title") or "").strip().upper()
        if title in {"QUOTATION", "INVOICE"} and title != d.get("doc_title"):
            d["doc_title"] = title
            changed["doc_title"] = title
            self.updates.append(f"Type: {title}")

        for fld, lbl in [("billed_to", "Client"), ("event_name", "Event"), ("event_venue", "Venue")]:
            val = args.get(fld)
            if isinstance(val, str) and val.strip() and not is_asr_noise(val):
                clean = val.strip()
                if str(d.get(fld) or "").strip() != clean:
                    d[fld] = clean
                    changed[fld] = clean
                    self.updates.append(f"{lbl}: {clean}")
                    self.mutated = True

        dt_raw = args.get("event_date")
        if isinstance(dt_raw, str) and dt_raw.strip() and not is_asr_noise(dt_raw):
            parsed = extract_explicit_date(dt_raw) or normalize_date_str(dt_raw)
            if parsed and str(d.get("event_date") or "").strip() != parsed:
                d["event_date"] = parsed
                changed["event_date"] = parsed
                self.updates.append(f"Date: {parsed}")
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
        self._mark_revision_if_completed()
        d = self.draft
        added_info: list[dict[str, Any]] = []
        pending_info: list[dict[str, Any]] = []

        for req in args.get("items") or []:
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

            # Sanitize Hindi/English pack aliases & inline qty if LLM left them inside `query`
            if pack_ml is None or qty is None:
                parsed_q, parsed_pack, parsed_qty = extract_pack_and_qty(q)
                if parsed_q:
                    q = parsed_q
                if pack_ml is None and parsed_pack is not None:
                    pack_ml = parsed_pack
                if qty is None and parsed_qty is not None and parsed_qty > 0:
                    qty = parsed_qty

            if pack_ml is not None and (pack_ml < 50 or pack_ml > 2000):
                # Never treat invalid volumes like 8000ml as bottle pack sizes
                return {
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

            if status == "brand_not_found":
                entry = {
                    "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                    "quantity": qty, "status": "brand_not_found", "selected": None, "candidates": [],
                    "available_packs": [],
                }
                self.pending_new.append(entry)
                pending_info.append({"query": raw_desc, "status": "brand_not_found"})
                continue

            if status == "pack_unavailable":
                entry = {
                    "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                    "quantity": qty, "status": "pack_unavailable",
                    "requested_pack": pack_ml,
                    "available_packs": avail_packs,
                    "selected": None, "candidates": cands,
                }
                self.pending_new.append(entry)
                pending_info.append({
                    "query": raw_desc,
                    "status": "pack_unavailable",
                    "requested_pack_ml": pack_ml,
                    "available_packs_ml": avail_packs,
                })
                continue

            if status == "exact_match" and match["selected"]:
                top = match["selected"]
                if qty is None:
                    # Exact brand+pack found, but user omitted qty -> never assume 1! Ask/offer quick qty!
                    entry = {
                        "raw_line": raw_desc, "query": q, "pack_ml": int(top["pack_size"]),
                        "quantity": None, "status": "need_qty",
                        "selected": dict(top), "candidates": [dict(top)],
                        "available_packs": avail_packs,
                    }
                    self.pending_new.append(entry)
                    pending_info.append({
                        "query": raw_desc, "status": "need_qty",
                        "matched_brand": f"{top['display_name']} ({top['pack_label']}) - ₹{top['mrp']:.0f}",
                    })
                else:
                    sel = dict(top)
                    sel["quantity"] = qty
                    d.setdefault("items", []).append(sel)
                    self.updates.append(f"+ {sel['display_name']} ({sel['pack_label']}) x{qty}")
                    self.mutated = True
                    added_info.append({
                        "display_name": sel["display_name"],
                        "pack_label": sel["pack_label"],
                        "mrp": sel["mrp"],
                        "quantity": qty,
                        "amount": round(float(sel["mrp"]) * qty, 2),
                    })
                continue

            # status == "ambiguous": show matching options for user to select
            entry = {
                "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                "quantity": qty, "status": "ambiguous",
                "selected": None, "candidates": cands,
                "available_packs": avail_packs,
            }
            self.pending_new.append(entry)
            pending_info.append({
                "query": raw_desc,
                "status": "ambiguous",
                "top_candidates": [f"{c['display_name']} ({c['pack_label']}) - ₹{c['mrp']:.0f}" for c in cands[:4]],
            })

        recalc_percent_discount(d)
        return {"ok": True, "added": added_info, "needs_pick": pending_info, "totals": compute_totals(d)}

    def _tool_modify_items(self, args: dict[str, Any]) -> dict[str, Any]:
        self._mark_revision_if_completed()
        d = self.draft
        items = d.get("items", [])
        changed_msgs: list[str] = []
        indices_to_remove: set[int] = set()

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
                    msg = f"Removed {it['display_name']}"
                    changed_msgs.append(msg)
                    self.updates.append(msg)
                    self.mutated = True
                elif new_qty is not None:
                    nq = max(1, int(new_qty))
                    if int(it["quantity"]) != nq:
                        it["quantity"] = nq
                        msg = f"{it['display_name']} qty={nq}"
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
        self._mark_revision_if_completed()
        d = self.draft

        if args.get("discount_percent") is not None:
            pct = max(0.0, float(args["discount_percent"]))
            d["discount_percent"] = pct
            recalc_percent_discount(d)
            self.updates.append(f"Discount: {pct:g}% ({format_inr(d['discount'])})")
            self.mutated = True
        elif args.get("discount_inr") is not None:
            val = max(0.0, float(args["discount_inr"]))
            if float(d.get("discount") or 0) != val or float(d.get("discount_percent") or 0) != 0.0:
                d["discount_percent"] = 0.0
                d["discount"] = val
                self.updates.append(f"Discount: {format_inr(val)}")
                self.mutated = True

        for arg_k, draft_k, lbl in [
            ("transportation", "transportation", "Transport"),
            ("marketing_cost", "marketing_cost", "Marketing"),
        ]:
            if args.get(arg_k) is not None:
                val = max(0.0, float(args[arg_k]))
                if float(d.get(draft_k) or 0) != val:
                    d[draft_k] = val
                    self.updates.append(f"{lbl}: {format_inr(val)}")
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

    def _tool_show_quotation(self) -> dict[str, Any]:
        self.ui["show_summary"] = True
        d = self.draft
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

    def _tool_generate_pdf(self) -> dict[str, Any]:
        self._mark_revision_if_completed()
        missing = missing_required_fields(self.draft)
        pending_count = len(self.draft.get("pending_matches") or []) + len(self.pending_new)
        if missing or pending_count:
            self.ui["queued_generate_pdf"] = True
            return {
                "ok": False,
                "ready": False,
                "missing_required": missing,
                "pending_items": pending_count,
                "first_pending": (
                    (self.draft.get("pending_matches") or self.pending_new)[0].get("raw_line")
                    if pending_count else None
                ),
            }
        self.ui["generate_pdf"] = True
        return {"ok": True, "ready": True, "totals": compute_totals(self.draft)}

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

        # action == 'select'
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

        # Chosen variant without qty -> move cleanly to need_qty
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

    def _tool_load_client(self, args: dict[str, Any]) -> dict[str, Any]:
        client_q = str(args.get("client_name") or "").strip()
        if not client_q:
            return {"ok": False, "found": False, "error": "client_name required"}

        found = find_recent_order(client_q)
        source = "redis"
        if not found:
            found = lookup_order_from_sheet(client_q)
            source = "google_sheet"

        if not found:
            return {"ok": False, "found": False, "client_query": client_q}

        # Rehydrate items against live RSBCL catalog so latest govt MRPs apply cleanly
        loaded_items: list[dict[str, Any]] = []
        for row_it in found.get("items") or []:
            dname = str(row_it.get("display_name") or "").strip()
            psz = int(row_it.get("pack_size") or 0) or None
            qty = max(1, int(row_it.get("quantity") or 1))
            matched = match_brand_strict(dname, self.catalog_items, pack_ml=psz, limit=1)
            if matched["status"] == "exact_match" and matched["selected"]:
                item_obj = dict(matched["selected"])
                item_obj["quantity"] = qty
                loaded_items.append(item_obj)
            elif matched["candidates"]:
                item_obj = dict(matched["candidates"][0])
                item_obj["quantity"] = qty
                loaded_items.append(item_obj)
            else:
                loaded_items.append({
                    "display_name": dname,
                    "pack_label": row_it.get("pack_label") or (f"{psz}ML" if psz else ""),
                    "pack_size": psz or 0,
                    "mrp": float(row_it.get("mrp") or 0.0),
                    "quantity": qty,
                })

        loaded_draft = new_empty_draft()
        loaded_draft.update({
            "doc_title": str(found.get("doc_title") or "QUOTATION"),
            "doc_no": str(found.get("doc_no") or ""),
            "billed_to": str(found.get("billed_to") or client_q),
            "event_name": str(found.get("event_name") or ""),
            "event_venue": str(found.get("event_venue") or ""),
            "event_date": str(found.get("event_date") or ""),
            "items": loaded_items,
            "discount": float(found.get("discount") or 0.0),
            "discount_percent": float(found.get("discount_percent") or 0.0),
            "transportation": float(found.get("transportation") or 0.0),
            "marketing_cost": float(found.get("marketing_cost") or 0.0),
            "_is_revision": bool(found.get("doc_no")),
        })
        recalc_percent_discount(loaded_draft)

        self.sess["draft"] = loaded_draft
        self.sess["state"] = "CONFIRM"
        self.mutated = True
        self.updates.append(f"Loaded {loaded_draft['billed_to']} ({loaded_draft.get('doc_no') or source})")
        return {
            "ok": True,
            "found": True,
            "source": source,
            "doc_no": loaded_draft["doc_no"],
            "billed_to": loaded_draft["billed_to"],
            "event_date": loaded_draft["event_date"],
            "items": [f"{it['display_name']} ({it['pack_label']}) x{it['quantity']}" for it in loaded_items],
            "totals": compute_totals(loaded_draft),
        }

    def _tool_start_new(self) -> dict[str, Any]:
        old = self.sess.get("draft") or {}
        if old.get("billed_to") or old.get("items"):
            self.sess["prev_draft"] = copy.deepcopy(old)
        self.sess["draft"] = new_empty_draft()
        self.sess["state"] = None
        self.sess["history"] = []
        self.pending_new.clear()
        self.updates = ["Started fresh quotation"]
        self.ui = {"show_summary": False, "generate_pdf": False, "reset": True, "search_results": None}
        self.mutated = True
        return {"ok": True, "reset": True, "can_restore": bool(self.sess.get("prev_draft"))}
