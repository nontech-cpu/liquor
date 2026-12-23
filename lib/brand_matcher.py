"""
Deterministic Liquor Brand, Pack-Size & Quantity Parser/Matcher (Zero LLM).
"""

from __future__ import annotations

import difflib
import re
from typing import Any

PACK_ALIASES = {
    "nip": 180,
    "nips": 180,
    "quarter": 180,
    "qtr": 180,
    "paua": 180,
    "pawa": 180,
    "small": 180,
    "pint": 375,
    "pints": 375,
    "half": 375,
    "addha": 375,
    "aadha": 375,
    "adha": 375,
    "quart": 750,
    "quarts": 750,
    "full": 750,
    "khamba": 750,
    "large": 750,
    "btl": 750,
    "bottle": 750,
    "bottles": 750,
    "can": 500,
    "cans": 500,
}

KNOWN_PACK_MLS = {60, 90, 180, 200, 250, 275, 300, 325, 330, 375, 500, 650, 700, 750, 1000, 1500, 2000}
_NOISE_WORDS = {"ml", "x", "qty", "nos", "no", "pcs", "pc", "unit", "units", "cases", "case"}


def normalize_text(text: str) -> str:
    s = (text or "").lower().replace("'", "").replace("’", "").replace(".", " ")
    s = re.sub(r"[^a-z0-9\s]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def extract_pack_and_qty(line: str) -> tuple[str, int | None, int | None]:
    work = " " + (line or "").strip() + " "
    pack_ml: int | None = None
    qty: int | None = None

    m_ltr = re.search(r"(?i)\b(\d+(?:\.\d+)?)\s*(?:l|ltr|litre|liter)s?\b", work)
    if m_ltr:
        pack_ml = int(round(float(m_ltr.group(1)) * 1000))
        work = work[:m_ltr.start()] + " " + work[m_ltr.end():]

    if pack_ml is None:
        m_ml = re.search(r"(?i)\b(\d{2,4})\s*ml\b", work)
        if m_ml:
            pack_ml = int(m_ml.group(1))
            work = work[:m_ml.start()] + " " + work[m_ml.end():]

    if pack_ml is None:
        for alias, ml_val in PACK_ALIASES.items():
            m_al = re.search(rf"(?i)\b{re.escape(alias)}\b", work)
            if m_al:
                pack_ml = ml_val
                work = work[:m_al.start()] + " " + work[m_al.end():]
                break

    m_xqty = re.search(r"(?i)(?:\bx\s*|qty\s*[:=]?\s*)(\d+)\b", work)
    if m_xqty:
        qty = int(m_xqty.group(1))
        work = work[:m_xqty.start()] + " " + work[m_xqty.end():]

    tokens = work.strip().split()
    if qty is None and tokens:
        if re.fullmatch(r"\d+", tokens[-1]):
            qty = int(tokens[-1])
            tokens = tokens[:-1]
        elif re.fullmatch(r"\d+", tokens[0]) and len(tokens) > 1:
            first_num = int(tokens[0])
            second_tok = tokens[1].lower()
            if second_tok not in {"pipers", "strokes", "year", "years", "yo"}:
                qty = first_num
                tokens = tokens[1:]

    if pack_ml is None and tokens and re.fullmatch(r"\d{2,4}", tokens[-1]):
        cand = int(tokens[-1])
        if cand in KNOWN_PACK_MLS:
            pack_ml = cand
            tokens = tokens[:-1]

    cleaned_tokens = [t for t in tokens if normalize_text(t) not in _NOISE_WORDS]
    brand_query = " ".join(cleaned_tokens).strip(" -,:;")
    return brand_query, pack_ml, qty


def score_item(query: str, pack_ml: int | None, item: dict[str, Any]) -> float:
    q_norm = normalize_text(query)
    if not q_norm:
        return 0.0

    disp_norm = normalize_text(item.get("display_name", ""))
    raw_norm = normalize_text(item.get("brand_name", ""))

    q_tokens = q_norm.split()
    d_tokens = disp_norm.split()
    if not d_tokens:
        return 0.0

    if q_norm == disp_norm or (raw_norm and q_norm == raw_norm):
        score = 1.20
    else:
        matched = 0.0
        for qt in q_tokens:
            if qt in d_tokens:
                matched += 1.0
            elif any(dt.startswith(qt) or qt in dt for dt in d_tokens):
                matched += 0.85
            else:
                best_tok = max((difflib.SequenceMatcher(None, qt, dt).ratio() for dt in d_tokens), default=0.0)
                if best_tok >= 0.85:
                    matched += best_tok * 0.8

        token_cov = matched / len(q_tokens)
        seq_ratio = difflib.SequenceMatcher(None, q_norm, disp_norm).ratio()
        substr_bonus = 0.15 if q_norm in disp_norm or q_norm in raw_norm else 0.0
        extra_penalty = max(0, len(d_tokens) - len(q_tokens)) * 0.015
        score = min(0.99, (token_cov * 0.68) + (seq_ratio * 0.27) + substr_bonus - extra_penalty)

    if score < 0.45 or (q_norm != disp_norm and q_norm != raw_norm and matched <= 0.0):
        return 0.0

    if pack_ml is not None:
        item_pack = int(item.get("pack_size") or 0)
        score += 0.30 if item_pack == pack_ml else -0.45

    return round(score, 4)


def search_brands(
    query: str,
    items: list[dict[str, Any]],
    pack_ml: int | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    scored: list[tuple[float, dict[str, Any]]] = []
    for it in items:
        s = score_item(query, pack_ml, it)
        if s >= 0.35:
            scored.append((s, it))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["display_name"], pair[1]["pack_size"]))
    results = []
    for s, it in scored[:limit]:
        copy_it = dict(it)
        copy_it["_score"] = s
        results.append(copy_it)
    return results


def match_brand_strict(
    query: str,
    items: list[dict[str, Any]],
    pack_ml: int | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    """
    Strictly validates brand + pack_size availability:
    - brand_not_found: no catalog match for brand query
    - pack_unavailable: brand matches exist, but requested pack_ml does not exist for them
    - exact_match: single unambiguous brand + pack match
    - ambiguous: multiple variants or pack sizes available for selection
    """
    text_hits = search_brands(query, items, pack_ml=None, limit=30)
    if not text_hits:
        return {
            "status": "brand_not_found",
            "requested_pack": pack_ml,
            "available_packs": [],
            "selected": None,
            "candidates": [],
        }

    top_txt = text_hits[0]["_score"]
    min_txt = max(0.48, top_txt - 0.18)
    relevant = [it for it in text_hits if it["_score"] >= min_txt]
    available_packs = sorted({int(it["pack_size"]) for it in relevant if int(it.get("pack_size") or 0) > 0})

    if pack_ml is not None:
        pack_hits = [it for it in relevant if int(it.get("pack_size") or 0) == int(pack_ml)]
        if not pack_hits:
            return {
                "status": "pack_unavailable",
                "requested_pack": int(pack_ml),
                "available_packs": available_packs,
                "selected": None,
                "candidates": relevant[:limit],
            }
        cands = pack_hits[:limit]
    else:
        cands = relevant[:limit]

    top = cands[0]
    second = cands[1] if len(cands) > 1 else None
    q_norm = normalize_text(query)
    exact_name = normalize_text(top["display_name"]) == q_norm
    clear_margin = (second is None) or (top["_score"] - second["_score"] >= 0.08)
    same_brand_other_pack = any(
        normalize_text(c["display_name"]) == normalize_text(top["display_name"])
        and int(c["pack_size"]) != int(top["pack_size"])
        for c in cands[1:]
    )

    if pack_ml is not None:
        is_exact = bool(exact_name or (top["_score"] >= 0.85 and clear_margin))
    else:
        is_exact = bool(
            (len(cands) == 1 and (exact_name or top["_score"] >= 0.85))
            or ((exact_name or (top["_score"] >= 0.85 and clear_margin)) and not same_brand_other_pack)
        )

    return {
        "status": "exact_match" if is_exact else "ambiguous",
        "requested_pack": pack_ml,
        "available_packs": available_packs,
        "selected": top if is_exact else None,
        "candidates": cands,
    }


def parse_and_match_lines(
    message_text: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_lines: list[str] = []
    for line in (message_text or "").splitlines():
        for part in line.split(","):
            p = part.strip()
            if p:
                raw_lines.append(p)

    parsed_results: list[dict[str, Any]] = []
    for raw in raw_lines:
        query, pack_ml, qty = extract_pack_and_qty(raw)
        if not query:
            continue
        quantity = qty if (qty is not None and qty > 0) else 1
        candidates = search_brands(query, items, pack_ml=pack_ml, limit=6)

        if not candidates:
            parsed_results.append({
                "raw_line": raw,
                "query": query,
                "pack_ml": pack_ml,
                "quantity": quantity,
                "status": "not_found",
                "selected": None,
                "candidates": [],
            })
            continue

        top = candidates[0]
        second = candidates[1] if len(candidates) > 1 else None
        pack_ok = (pack_ml is None) or (int(top["pack_size"]) == pack_ml)
        clear_margin = (second is None) or (top["_score"] - second["_score"] >= 0.08)
        exact_name = normalize_text(top["display_name"]) == normalize_text(query)

        if pack_ok and (exact_name or (top["_score"] >= 0.85 and clear_margin)):
            status = "matched"
            selected = top
        else:
            status = "ambiguous"
            selected = None

        parsed_results.append({
            "raw_line": raw,
            "query": query,
            "pack_ml": pack_ml,
            "quantity": quantity,
            "status": status,
            "selected": selected,
            "candidates": candidates,
        })

    return parsed_results
