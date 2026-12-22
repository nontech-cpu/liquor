"""
Pure-Python ReportLab PDF Generator — Design #3 (Swiss Minimalist, No Signature/Stamp Image).

Outputs crisp A4 PDF bytes directly in memory (zero headless browser, < 5 MB footprint, Vercel-ready).
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

BASE_DIR = Path(__file__).resolve().parent.parent
FONTS_DIR = BASE_DIR / "fonts"

_FONTS_READY = False


def _ensure_fonts() -> None:
    global _FONTS_READY
    if _FONTS_READY:
        return
    reg_path = FONTS_DIR / "segoeui.ttf"
    bold_path = FONTS_DIR / "seguisb.ttf"
    ital_path = FONTS_DIR / "segoeuii.ttf"
    pdfmetrics.registerFont(TTFont("Segoe", str(reg_path)))
    pdfmetrics.registerFont(TTFont("SegoeBold", str(bold_path)))
    pdfmetrics.registerFont(TTFont("SegoeItalic", str(ital_path if ital_path.exists() else reg_path)))
    _FONTS_READY = True


def format_inr(amount: float) -> str:
    neg = amount < 0
    amount = abs(float(amount))
    whole = int(amount)
    frac = f"{amount - whole:.2f}"[1:]
    s = str(whole)
    if len(s) <= 3:
        formatted = s
    else:
        last3 = s[-3:]
        rest = s[:-3]
        groups = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        formatted = ",".join(reversed(groups)) + "," + last3
    return f"{'-' if neg else ''}₹{formatted}{frac}"


def number_to_words_inr(num: int) -> str:
    if num <= 0:
        return "Zero Rupees Only"
    ones = [
        "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
        "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen",
    ]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]

    def two_digits(n: int) -> str:
        return ones[n] if n < 20 else tens[n // 10] + (" " + ones[n % 10] if n % 10 else "")

    def convert(n: int) -> str:
        parts = []
        if n // 10_000_000 > 0:
            parts.append(convert(n // 10_000_000) + " Crore")
            n %= 10_000_000
        if n // 100_000 > 0:
            parts.append(two_digits(n // 100_000) + " Lakh")
            n %= 100_000
        if n // 1000 > 0:
            parts.append(two_digits(n // 1000) + " Thousand")
            n %= 1000
        if n // 100 > 0:
            parts.append(ones[n // 100] + " Hundred")
            n %= 100
        if n > 0:
            parts.append(two_digits(n))
        return " ".join(parts).strip()

    return f"{convert(num)} Rupees Only"


def compute_totals(draft: dict[str, Any]) -> dict[str, float]:
    items = draft.get("items", [])
    gross = sum(float(it["mrp"]) * int(it["quantity"]) for it in items)
    discount = float(draft.get("discount", 0.0) or 0.0)
    transport = float(draft.get("transportation", 0.0) or 0.0)
    marketing = float(draft.get("marketing_cost", 0.0) or 0.0)
    total = max(0.0, gross - discount + transport + marketing)
    return {
        "gross": round(gross, 2),
        "discount": round(discount, 2),
        "transport": round(transport, 2),
        "marketing": round(marketing, 2),
        "total": round(total, 2),
    }


def generate_pdf_bytes(draft: dict[str, Any]) -> bytes:
    """Renders Design #3 (Swiss Minimalist, no signature/stamp) into A4 PDF bytes."""
    _ensure_fonts()

    C_BLACK = colors.HexColor("#111111")
    C_DARK = colors.HexColor("#1A1D23")
    C_MUTED = colors.HexColor("#555555")
    C_GRAY_LBL = colors.HexColor("#4B5563")
    C_SOFT = colors.HexColor("#F7F7F7")
    C_ZEBRA = colors.HexColor("#FAFAFA")
    C_BORDER = colors.HexColor("#E0E0E0")
    C_FOOT = colors.HexColor("#6B7280")

    margin_x = 34
    margin_y = 30
    usable_w = A4[0] - (2 * margin_x)  # ~527.27 pt

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=margin_y,
        bottomMargin=margin_y,
        title=f"{draft.get('doc_title', 'QUOTATION')} - {draft.get('doc_no', '')}",
    )

    st_biz = ParagraphStyle("biz", fontName="SegoeBold", fontSize=17, leading=20, textColor=C_BLACK)
    st_sub = ParagraphStyle("sub", fontName="Segoe", fontSize=8, leading=11, textColor=C_MUTED)
    st_lic = ParagraphStyle("lic", fontName="SegoeBold", fontSize=8, leading=11, textColor=C_BLACK)
    st_badge = ParagraphStyle("badge", fontName="SegoeBold", fontSize=17, leading=20, textColor=C_BLACK, alignment=TA_RIGHT)

    st_card_hdr = ParagraphStyle("chdr", fontName="SegoeBold", fontSize=8.2, leading=11, textColor=C_BLACK)
    st_card_hdr_c = ParagraphStyle("chdrc", fontName="SegoeBold", fontSize=8.2, leading=11, textColor=C_BLACK, alignment=TA_CENTER)
    st_billed = ParagraphStyle("billed", fontName="SegoeBold", fontSize=9.5, leading=13, textColor=C_BLACK)
    st_billed_ex = ParagraphStyle("billedex", fontName="Segoe", fontSize=8.4, leading=11, textColor=C_MUTED)

    st_mlbl = ParagraphStyle("mlbl", fontName="SegoeBold", fontSize=8.5, leading=11, textColor=C_GRAY_LBL)
    st_mval = ParagraphStyle("mval", fontName="SegoeBold", fontSize=8.5, leading=11, textColor=C_BLACK, alignment=TA_RIGHT)

    st_th_c = ParagraphStyle("thc", fontName="SegoeBold", fontSize=8.3, leading=10, textColor=colors.white, alignment=TA_CENTER)
    st_th_l = ParagraphStyle("thl", fontName="SegoeBold", fontSize=8.3, leading=10, textColor=colors.white, alignment=TA_LEFT)
    st_th_r = ParagraphStyle("thr", fontName="SegoeBold", fontSize=8.3, leading=10, textColor=colors.white, alignment=TA_RIGHT)

    st_td_c = ParagraphStyle("tdc", fontName="Segoe", fontSize=8.5, leading=11, textColor=C_DARK, alignment=TA_CENTER)
    st_td_l = ParagraphStyle("tdl", fontName="Segoe", fontSize=8.5, leading=11, textColor=C_DARK, alignment=TA_LEFT)
    st_td_r = ParagraphStyle("tdr", fontName="Segoe", fontSize=8.5, leading=11, textColor=C_DARK, alignment=TA_RIGHT)

    st_words = ParagraphStyle("words", fontName="SegoeBold", fontSize=8.9, leading=12.5, textColor=C_BLACK)
    st_sum_l = ParagraphStyle("suml", fontName="Segoe", fontSize=8.5, leading=11, textColor=C_GRAY_LBL, alignment=TA_RIGHT)
    st_sum_v = ParagraphStyle("sumv", fontName="SegoeBold", fontSize=8.5, leading=11, textColor=C_BLACK, alignment=TA_RIGHT)
    st_tot_l = ParagraphStyle("totl", fontName="SegoeBold", fontSize=9.2, leading=12, textColor=colors.white, alignment=TA_RIGHT)
    st_tot_v = ParagraphStyle("totv", fontName="SegoeBold", fontSize=9.2, leading=12, textColor=colors.white, alignment=TA_RIGHT)

    st_bank_l = ParagraphStyle("bnkl", fontName="SegoeBold", fontSize=8.3, leading=11, textColor=C_GRAY_LBL)
    st_bank_v = ParagraphStyle("bnkv", fontName="Segoe", fontSize=8.3, leading=11, textColor=C_BLACK)
    st_foot = ParagraphStyle("foot", fontName="SegoeItalic", fontSize=7.6, leading=10, textColor=C_FOOT, alignment=TA_CENTER)

    doc_title = str(draft.get("doc_title") or "QUOTATION").upper()
    is_quote = doc_title == "QUOTATION"
    totals = compute_totals(draft)

    story = []

    # 1. Minimalist Split Header
    left_hdr = [
        Paragraph("SWAROOP SINGH BHATI", st_biz),
        Paragraph("Plot No. 02, Ashok Colony, Malviya Nagar, Jagatpura, Jaipur, Rajasthan - 302017", st_sub),
        Paragraph("LICENCE NO: 1401275 &nbsp;|&nbsp; RSBCL Code: 1402009", st_lic),
        Paragraph("Email: swaroop.karan@gmail.com &nbsp;|&nbsp; Contact: +919461150493", st_sub),
    ]
    hdr_tbl = Table(
        [[left_hdr, Paragraph(doc_title, st_badge)]],
        colWidths=[usable_w * 0.72, usable_w * 0.28],
    )
    hdr_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LINEBELOW", (0, 0), (-1, 0), 2.2, C_BLACK),
    ]))
    story.append(hdr_tbl)
    story.append(Spacer(1, 10))

    # 2. Info Cards (Billed To + Details)
    gap_w = 10
    card_w = (usable_w - gap_w) / 2

    billed_content = [Paragraph(str(draft.get("billed_to") or ""), st_billed)]
    if draft.get("billed_extra"):
        billed_content.append(Spacer(1, 3))
        billed_content.append(Paragraph(str(draft["billed_extra"]).replace("\n", "<br/>"), st_billed_ex))

    billed_card = Table(
        [[Paragraph("BILLED TO", st_card_hdr)], [billed_content]],
        colWidths=[card_w],
        rowHeights=[21, None],
    )
    billed_card.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), C_SOFT),
        ("BOX", (0, 0), (-1, -1), 0.75, C_BORDER),
        ("LINEBELOW", (0, 0), (0, 0), 0.75, C_BORDER),
        ("VALIGN", (0, 0), (0, 0), "MIDDLE"),
        ("VALIGN", (0, 1), (0, 1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    det_hdr = "QUOTATION DETAILS" if is_quote else "INVOICE DETAILS"
    no_lbl = "Quotation No" if is_quote else "Invoice No"
    details_card = Table(
        [
            [Paragraph(det_hdr, st_card_hdr), ""],
            [Paragraph(no_lbl, st_mlbl), Paragraph(str(draft.get("doc_no") or ""), st_mval)],
            [Paragraph("Event Name", st_mlbl), Paragraph(str(draft.get("event_name") or ""), st_mval)],
            [Paragraph("Event Venue", st_mlbl), Paragraph(str(draft.get("event_venue") or ""), st_mval)],
            [Paragraph("Event Date", st_mlbl), Paragraph(str(draft.get("event_date") or ""), st_mval)],
        ],
        colWidths=[card_w * 0.38, card_w * 0.62],
        rowHeights=[21, None, None, None, None],
    )
    details_card.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)),
        ("BACKGROUND", (0, 0), (1, 0), C_SOFT),
        ("BOX", (0, 0), (-1, -1), 0.75, C_BORDER),
        ("LINEBELOW", (0, 0), (1, 0), 0.75, C_BORDER),
        ("LINEBELOW", (0, 1), (1, 3), 0.5, C_SOFT),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    info_wrap = Table([[billed_card, "", details_card]], colWidths=[card_w, gap_w, card_w])
    info_wrap.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(info_wrap)
    story.append(Spacer(1, 10))

    # 3. Items Table (10 fixed rows min)
    items = draft.get("items", [])
    total_rows = max(10, len(items))
    item_rows = [[
        Paragraph("Sr No", st_th_c),
        Paragraph("Description", st_th_l),
        Paragraph("Pack Size", st_th_c),
        Paragraph("Quantity", st_th_c),
        Paragraph("Rate (MRP)", st_th_r),
        Paragraph("Amount", st_th_r),
    ]]
    for idx in range(total_rows):
        if idx < len(items):
            it = items[idx]
            amt = float(it["mrp"]) * int(it["quantity"])
            item_rows.append([
                Paragraph(str(idx + 1), st_td_c),
                Paragraph(str(it["display_name"]), st_td_l),
                Paragraph(str(it["pack_label"]), st_td_c),
                Paragraph(f"{int(it['quantity']):,}", st_td_c),
                Paragraph(format_inr(float(it["mrp"])), st_td_r),
                Paragraph(format_inr(amt), st_td_r),
            ])
        else:
            item_rows.append(["", "", "", "", "", ""])

    col_w = [
        usable_w * 0.07,
        usable_w * 0.45,
        usable_w * 0.12,
        usable_w * 0.10,
        usable_w * 0.12,
        usable_w * 0.14,
    ]
    items_tbl = Table(item_rows, colWidths=col_w, rowHeights=[22] + [None] * total_rows, repeatRows=1)
    items_style = [
        ("BACKGROUND", (0, 0), (-1, 0), C_BLACK),
        ("BOX", (0, 0), (-1, -1), 0.75, C_BORDER),
        ("INNERGRID", (0, 1), (-1, -1), 0.6, C_BORDER),
        ("LINEAFTER", (0, 0), (-2, 0), 0.5, colors.Color(1, 1, 1, alpha=0.18)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for r_i in range(2, total_rows + 1, 2):
        items_style.append(("BACKGROUND", (0, r_i), (-1, r_i), C_ZEBRA))
    items_tbl.setStyle(TableStyle(items_style))
    story.append(items_tbl)
    story.append(Spacer(1, 10))

    # 4. Summary Grid (Amount in Words + Totals)
    words_text = number_to_words_inr(int(round(totals["total"])))
    words_card = Table(
        [[Paragraph("AMOUNT IN WORDS", st_card_hdr)], [Paragraph(words_text, st_words)]],
        colWidths=[card_w],
        rowHeights=[21, 80],
    )
    words_card.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), C_SOFT),
        ("BOX", (0, 0), (-1, -1), 0.75, C_BORDER),
        ("LINEBELOW", (0, 0), (0, 0), 0.75, C_BORDER),
        ("VALIGN", (0, 0), (0, 0), "MIDDLE"),
        ("VALIGN", (0, 1), (0, 1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))

    tot_lbl = "TOTAL QUOTATION AMOUNT" if is_quote else "TOTAL INVOICE AMOUNT"
    totals_card = Table(
        [
            [Paragraph("Gross Amount", st_sum_l), Paragraph(format_inr(totals["gross"]), st_sum_v)],
            [Paragraph("Discount", st_sum_l), Paragraph(format_inr(totals["discount"]), st_sum_v)],
            [Paragraph("Transportation Charges", st_sum_l), Paragraph(format_inr(totals["transport"]), st_sum_v)],
            [Paragraph("Marketing Cost", st_sum_l), Paragraph(format_inr(totals["marketing"]), st_sum_v)],
            [Paragraph(tot_lbl, st_tot_l), Paragraph(format_inr(totals["total"]), st_tot_v)],
        ],
        colWidths=[card_w * 0.58, card_w * 0.42],
        rowHeights=[19, 19, 19, 19, 25],
    )
    totals_card.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.75, C_BORDER),
        ("LINEBELOW", (0, 0), (-1, 3), 0.6, C_BORDER),
        ("BACKGROUND", (0, 4), (-1, 4), C_BLACK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))

    sum_wrap = Table([[words_card, "", totals_card]], colWidths=[card_w, gap_w, card_w])
    sum_wrap.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(sum_wrap)
    story.append(Spacer(1, 10))

    # 5. Bank Details (Full-Width Clean Card — No Signatory Block)
    bank_card = Table(
        [
            [Paragraph("BANK DETAILS", st_card_hdr), ""],
            [Paragraph("Account Name", st_bank_l), Paragraph("SWAROOP SINGH BHATI", st_bank_v)],
            [Paragraph("Bank Name", st_bank_l), Paragraph("AU Small Finance Bank", st_bank_v)],
            [Paragraph("Account Number", st_bank_l), Paragraph("2502216866143248", st_bank_v)],
            [Paragraph("IFSC Code", st_bank_l), Paragraph("AUBL0002168", st_bank_v)],
            [Paragraph("PAN", st_bank_l), Paragraph("ALNPB4152G", st_bank_v)],
        ],
        colWidths=[usable_w * 0.28, usable_w * 0.72],
        rowHeights=[21, 19, 19, 19, 19, 19],
    )
    bank_card.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)),
        ("BACKGROUND", (0, 0), (1, 0), C_SOFT),
        ("BOX", (0, 0), (-1, -1), 0.75, C_BORDER),
        ("LINEBELOW", (0, 0), (1, 0), 0.75, C_BORDER),
        ("LINEBELOW", (0, 1), (1, 4), 0.5, C_SOFT),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(bank_card)
    story.append(Spacer(1, 12))

    foot_note = "This is a computer generated quotation." if is_quote else "This is a computer generated invoice."
    story.append(Paragraph(foot_note, st_foot))

    doc.build(story)
    return buf.getvalue()
