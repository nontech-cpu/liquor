"""
Deterministic Business Tools & Tool Declarations for Quotation Agent.

The LLM can ONLY read RSBCL prices, mutate drafts, compute totals, preview cards,
or trigger PDF/Sheets through these validated Python tools — zero invented MRPs or math.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from lib.brand_matcher import normalize_text, search_brands
from lib.pdf_reportlab import compute_totals, format_inr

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
        "description": "Search RSBCL catalog and add one or more liquor bottles/items by brand query, optional pack_ml (e.g. 750, 330, 180), and quantity.",
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Liquor brand name"},
                            "pack_ml": {"type": "integer", "description": "Pack size in ml if mentioned"},
                            "quantity": {"type": "integer", "description": "Bottle count (default 1)"},
                        },
                        "required": ["query", "quantity"],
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
        "name": "start_new_quotation",
        "description": "Clear the active/completed draft and start a brand new empty quotation. Call ONLY when user asks for a new/fresh quotation or reset.",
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
        ambiguous_info: list[dict[str, Any]] = []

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
            qty = max(1, int(req.get("quantity") or 1))
            cands = search_brands(q, self.catalog_items, pack_ml=pack_ml, limit=6)
            raw_desc = f"{q} {f'{pack_ml}ml' if pack_ml else ''} x{qty}".strip()

            if not cands:
                entry = {
                    "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                    "quantity": qty, "status": "not_found", "selected": None, "candidates": [],
                }
                self.pending_new.append(entry)
                ambiguous_info.append({"query": raw_desc, "status": "not_found", "candidates": []})
                continue

            top = cands[0]
            second = cands[1] if len(cands) > 1 else None
            pack_ok = (pack_ml is None) or (int(top["pack_size"]) == int(pack_ml))
            clear_margin = (second is None) or (top["_score"] - second["_score"] >= 0.08)
            exact_name = normalize_text(top["display_name"]) == normalize_text(q)

            if pack_ok and (exact_name or (top["_score"] >= 0.85 and clear_margin)):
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
            else:
                entry = {
                    "raw_line": raw_desc, "query": q, "pack_ml": pack_ml,
                    "quantity": qty, "status": "ambiguous", "selected": None, "candidates": cands,
                }
                self.pending_new.append(entry)
                ambiguous_info.append({
                    "query": raw_desc,
                    "status": "ambiguous",
                    "top_candidates": [f"{c['display_name']} ({c['pack_label']}) - ₹{c['mrp']:.0f}" for c in cands[:4]],
                })

        recalc_percent_discount(d)
        return {"ok": True, "added": added_info, "needs_pick": ambiguous_info, "totals": compute_totals(d)}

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
        if missing or self.pending_new:
            self.ui["queued_generate_pdf"] = True
            return {
                "ok": False,
                "ready": False,
                "missing_required": missing,
                "pending_items": len(self.pending_new),
            }
        self.ui["generate_pdf"] = True
        return {"ok": True, "ready": True, "totals": compute_totals(self.draft)}

    def _tool_start_new(self) -> dict[str, Any]:
        self.sess["draft"] = new_empty_draft()
        self.sess["state"] = None
        self.sess["history"] = []
        self.pending_new.clear()
        self.updates = ["Started fresh quotation"]
        self.ui = {"show_summary": False, "generate_pdf": False, "reset": True, "search_results": None}
        self.mutated = True
        return {"ok": True, "reset": True}
