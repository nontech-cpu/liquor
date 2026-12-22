"""
Comprehensive End-to-End Automated Test Suite for `liqupr_vercel`.
Tests:
1. Seeded catalog + live Rajasthan IEMS HTTPS verification using bundled CA chain
2. Deterministic brand/pack/qty matching
3. Pure-Python ReportLab Design #3 PDF generation + 1-page A4 & visual PNG render
4. Stateless Vercel webhook handler flow (whitelist rejection, /new -> confirmation -> edit -> confirm PDF + Sheet payload)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pymupdf

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as flask_app_mod
import lib.ai_router as ai_mod
import lib.webhook_handler as webhook_mod
from lib.brand_matcher import parse_and_match_lines, search_brands
from lib.iems_sync import export_pricelist_excel_bytes, fetch_iems_items
from lib.pdf_reportlab import compute_totals, format_inr, generate_pdf_bytes, number_to_words_inr
from lib.storage import clear_user_session, get_pricelist


def run_tests():
    os.environ["ALLOWED_USER_IDS"] = "1001,2002"
    os.environ["GOOGLE_SHEET_WEBHOOK_URL"] = "https://mock.sheets/exec"
    os.environ["SHEETS_WEBHOOK_SECRET"] = "testsec"

    # 1. Seeded catalog & live govt HTTPS check
    catalog = get_pricelist()
    assert catalog["total_items"] >= 2000, catalog["total_items"]
    print(f"[PASS] Redis seed catalog loaded: {catalog['total_items']} items")

    live_items = fetch_iems_items()
    assert len(live_items) >= 2000, len(live_items)
    print(f"[PASS] Live Rajasthan IEMS HTTPS verified with bundled CA chain: {len(live_items)} items")

    # 2. Brand matching & math
    parsed = parse_and_match_lines(
        "Budweiser Premium International Beer 330ml 960\n"
        "Corona Extra Super Premium Beer 330ml 1080\n"
        "Hoegaarden Belgian Blanche 330ml 360",
        catalog["items"],
    )
    assert len(parsed) == 3 and all(p["status"] == "matched" for p in parsed)
    draft = {
        "doc_title": "QUOTATION",
        "doc_no": "QTN-2026-001",
        "billed_to": "Anheuser Busch InBev India Limited",
        "event_name": "JAIGARH HERITAGE FESTIVAL",
        "event_venue": "JAIPUR",
        "event_date": "18-Dec-2026",
        "items": [
            {**parsed[0]["selected"], "quantity": 960},
            {**parsed[1]["selected"], "quantity": 1080},
            {**parsed[2]["selected"], "quantity": 360},
        ],
        "discount": 64800.0,
        "transportation": 0.0,
        "marketing_cost": 0.0,
    }
    totals = compute_totals(draft)
    assert totals["total"] == 367200.0
    assert number_to_words_inr(int(totals["total"])) == "Three Lakh Sixty Seven Thousand Two Hundred Rupees Only"
    print(f"[PASS] Matching & math verified: {format_inr(totals['total'])}")

    # 3. ReportLab Design #3 PDF generation + visual PNG check
    pdf_bytes = generate_pdf_bytes(draft)
    scratch = Path(r"C:\Users\neera\.gemini\antigravity\brain\0be49489-0c9b-450f-bd74-b856ed305d8e\scratch")
    out_pdf = scratch / "test_vercel_reportlab_design3.pdf"
    out_png = scratch / "test_vercel_reportlab_design3.png"
    out_pdf.write_bytes(pdf_bytes)
    doc = pymupdf.open(out_pdf)
    assert len(doc) == 1, f"Expected 1 page, got {len(doc)}"
    doc[0].get_pixmap(dpi=145).save(out_png)
    print(f"[PASS] ReportLab Design #3 1-page PDF generated ({len(pdf_bytes)} bytes) -> {out_png}")

    # 4. Excel export check
    xlsx_bytes = export_pricelist_excel_bytes()
    assert len(xlsx_bytes) > 10000
    print(f"[PASS] In-memory /exportexcel generated ({len(xlsx_bytes)} bytes)")

    # 5. Simulated Telegram Webhook flow + Google Sheet bridge payload verification
    sent_msgs = []
    sent_docs = []
    sheet_calls = []

    def fake_send_msg(chat_id, text, reply_markup=None, parse_mode="Markdown"):
        sent_msgs.append((chat_id, text, reply_markup))
        return {"ok": True}

    def fake_edit_msg(chat_id, msg_id, text, reply_markup=None, parse_mode="Markdown"):
        sent_msgs.append((chat_id, text, reply_markup))
        return {"ok": True}

    def fake_answer_cb(cb_id, text=None, show_alert=False):
        return {"ok": True}

    def fake_send_doc(chat_id, filename, file_bytes, caption="", parse_mode="Markdown", reply_markup=None):
        sent_docs.append((chat_id, filename, len(file_bytes), caption, reply_markup))
        return {"ok": True}

    def fake_log_sheet(d, created_by):
        sheet_calls.append((d, created_by))
        return {"ok": True, "created_now": True, "sheet_url": "https://docs.google.com/spreadsheets/d/TEST123"}

    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "edit_message_text", fake_edit_msg), \
         patch.object(webhook_mod.tg, "answer_callback_query", fake_answer_cb), \
         patch.object(webhook_mod.tg, "send_document", fake_send_doc), \
         patch("lib.webhook_handler.log_order_to_sheet", fake_log_sheet):

        # Unauthorized user blocked
        webhook_mod.process_telegram_update({"message": {"from": {"id": 9999}, "chat": {"id": 9999}, "text": "/new"}})
        assert "Access Denied" in sent_msgs[-1][1]

        # Authorized user creates quotation
        def msg_u(txt):
            return {"message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "text": txt}}

        webhook_mod.process_telegram_update(msg_u("/new"))
        webhook_mod.process_telegram_update(msg_u("Anheuser Busch InBev India Limited"))
        webhook_mod.process_telegram_update(msg_u("JAIGARH HERITAGE FESTIVAL"))
        webhook_mod.process_telegram_update(msg_u("JAIPUR"))
        webhook_mod.process_telegram_update(msg_u("18-Dec-2026"))
        # Add first item (multi-variant pick)
        webhook_mod.process_telegram_update(msg_u("1800 750ml 20"))
        assert "multiple variants" in sent_msgs[-1][1]
        webhook_mod.process_telegram_update({
            "callback_query": {
                "id": "cb_pick",
                "from": {"id": 1001, "first_name": "Owner"},
                "message": {"chat": {"id": 1001}, "message_id": 51},
                "data": "pick:0",
            }
        })
        assert "Added Items (1)" in sent_msgs[-1][1]
        # Add second item right after without jumping to Discount!
        webhook_mod.process_telegram_update(msg_u("Budweiser Premium International Beer 330ml 960"))
        assert "Added Items (2)" in sent_msgs[-1][1]
        # Click Done Adding Items -> Charges
        webhook_mod.process_telegram_update({
            "callback_query": {
                "id": "cb_done",
                "from": {"id": 1001, "first_name": "Owner"},
                "message": {"chat": {"id": 1001}, "message_id": 52},
                "data": "items:done",
            }
        })
        webhook_mod.process_telegram_update(msg_u("64800, 0, 0"))
        assert "CONFIRMATION SUMMARY" in sent_msgs[-1][1]

        # Confirm & generate PDF + log to Google Sheet
        webhook_mod.process_telegram_update({
            "callback_query": {
                "id": "cb1",
                "from": {"id": 1001, "first_name": "Owner"},
                "message": {"chat": {"id": 1001}, "message_id": 55},
                "data": "confirm:generate",
            }
        })
        assert len(sent_docs) == 1 and sent_docs[0][1].startswith("QTN-")
        assert len(sheet_calls) == 1 and sheet_calls[0][0]["billed_to"] == "Anheuser Busch InBev India Limited"
        assert "Google Sheet auto-created" in sent_docs[0][3]
    # 6. Verify Tool-Calling AI Agent (Gemini STT + Function Calling -> Groq Fallback, Noise Gate & Revisions)
    clear_user_session(1001)
    os.environ["GEMINI_API_KEY"] = "fake_gem"
    os.environ["GROQ_API_KEY"] = "fake_groq"

    # 6a. Tier-0 obvious off-topic check uses 0 AI calls
    ai_calls = []
    with patch.object(ai_mod, "_run_gemini_agent", side_effect=lambda *a, **kw: ai_calls.append("gemini") or {}), \
         patch.object(webhook_mod.tg, "send_message", fake_send_msg):
        webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "text": "tell me a joke and today weather"}})
        assert len(ai_calls) == 0, "Tier-0 off-topic guard should spend 0 AI tokens!"
        assert "Sirf Swaroop Singh Bhati" in sent_msgs[-1][1]

    # 6b. Voice > MAX_VOICE_SECONDS rejected locally with 0 AI calls
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "download_file_bytes", side_effect=AssertionError("Should not download oversize voice")):
        webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v1", "duration": ai_mod.MAX_VOICE_SECONDS + 10, "file_size": 50000}}})
        assert f"max `{ai_mod.MAX_VOICE_SECONDS} sec`" in sent_msgs[-1][1]

    # 6c. Gemini-first STT -> Agent Tool Calls + Groq Fallback + ASR Noise Blocker ('you')
    def fake_gemini_agent_1(api_key, ctx_json, user_text, tool_executor):
        assert len(ctx_json) < 1200, f"Context too bloated: {len(ctx_json)}"
        tool_executor("update_quotation_info", {
            "billed_to": "Mohan Ji", "event_name": "New Year Party", "event_date": "1. January 2027"
        })
        tool_executor("add_liquor_items", {"items": [{"query": "Budweiser Premium International Beer", "pack_ml": 330, "quantity": 960}]})
        tool_executor("set_charges", {"discount_inr": 5000})
        return {"ok": True, "provider": "gemini", "tools": ["update_quotation_info", "add_liquor_items", "set_charges"], "reply": ""}

    def fake_gemini_down(*args, **kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "download_file_bytes", return_value=(b"OggS_fake", "voice.ogg")):
        # Voice Note 1: Gemini STT -> Gemini Tool Calls (missing Event Venue) -> asks Venue
        with patch.object(ai_mod, "_transcribe_gemini_audio", return_value="Mohan Ji New Year Party 1. January 2027 Budweiser 330ml 960 discount 5000"), \
             patch.object(ai_mod, "_run_gemini_agent", fake_gemini_agent_1):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v2", "duration": 12, "file_size": 12000}}})
            assert "Event Venue" in sent_msgs[-1][1], sent_msgs[-1][1]

        # Silence / ASR artifact 'you' while ASK_EVENT_VENUE MUST NOT save Venue='you'!
        with patch.object(ai_mod, "_transcribe_gemini_audio", side_effect=RuntimeError("503")), \
             patch.object(ai_mod, "_transcribe_groq_whisper", return_value="you"):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v_noise", "duration": 1, "file_size": 3100}}})
            from lib.storage import get_user_session
            assert get_user_session(1001)["draft"]["event_venue"] == "", "ASR artifact 'you' leaked into Venue!"
            assert "clear nahi" in sent_msgs[-1][1]

        # Voice Note 2: Gemini down -> Groq STT fallback + Groq Agent Tool Calls remembering draft & showing Summary!
        def fake_groq_agent(api_key, ctx_json, user_text, tool_executor):
            assert "Mohan Ji" in ctx_json, "Draft context missing!"
            assert '"awaiting":"event_venue"' in ctx_json, ctx_json
            tool_executor("update_quotation_info", {"event_venue": "Jaipur"})
            tool_executor("add_liquor_items", {"items": [{"query": "Corona Extra Super Premium Beer", "pack_ml": 330, "quantity": 100}]})
            return {"ok": True, "provider": "groq", "tools": ["update_quotation_info", "add_liquor_items"], "reply": ""}

        with patch.object(ai_mod, "_transcribe_gemini_audio", side_effect=fake_gemini_down), \
             patch.object(ai_mod, "_transcribe_groq_whisper", return_value="Jaipur mein rakho aur Corona 330ml ke 100 add karo"), \
             patch.object(ai_mod, "_run_gemini_agent", side_effect=fake_gemini_down), \
             patch.object(ai_mod, "_run_groq_agent", side_effect=fake_groq_agent):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v3", "duration": 8, "file_size": 9000}}})
            assert "CONFIRMATION SUMMARY" in sent_msgs[-1][1]
            assert "Mohan Ji" in sent_msgs[-1][1]
            assert "Jaipur" in sent_msgs[-1][1]
            assert "01-Jan-2027" in sent_msgs[-1][1]
            assert "CORONA EXTRA SUPER PREMIUM BEER" in sent_msgs[-1][1]
    print("[PASS] Gemini-first STT, Tool-Calling Agent, ASR noise blocker & Groq fallback verified!")

    # 6d. Show Quotation anytime + 2-step catalog search->add + modify by index + stale pending reset + % discount
    assert search_brands("Sprite", catalog["items"], pack_ml=750, limit=6) == []
    lions_hits = search_brands("Lions Pride", catalog["items"], pack_ml=750, limit=6)
    assert lions_hits and "LIONS PRIDE" in lions_hits[0]["display_name"]

    from lib.storage import save_user_session, get_user_session
    clear_user_session(1001)
    save_user_session(1001, {
        "state": "ASK_EVENT_DATE",
        "draft": {
            "doc_title": "QUOTATION", "doc_no": "", "billed_to": "Mr. Rajesh Kumar",
            "event_name": "Wedding", "event_venue": "Jodhpur", "event_date": "",
            "items": [{**lions_hits[0], "quantity": 10}],
            "discount": 0.0, "discount_percent": 0.0, "transportation": 0.0, "marketing_cost": 0.0,
        },
        "history": [],
    })
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "edit_message_text", fake_edit_msg), \
         patch.object(webhook_mod.tg, "answer_callback_query", fake_answer_cb), \
         patch.object(webhook_mod.tg, "send_document", fake_send_doc), \
         patch("lib.webhook_handler.log_order_to_sheet", fake_log_sheet), \
         patch.object(webhook_mod.tg, "download_file_bytes", return_value=(b"OggS_fake", "voice.ogg")):

        # "Quotation dikhao" even before event_date is filled -> calls show_quotation -> displays live CONFIRMATION SUMMARY!
        def fake_agent_show(api_key, ctx_json, user_text, tool_executor):
            tool_executor("show_quotation", {})
            return {"ok": True, "provider": "gemini", "tools": ["show_quotation"], "reply": ""}

        with patch.object(ai_mod, "_transcribe_gemini_audio", return_value="Quotation dikhao"), \
             patch.object(ai_mod, "_run_gemini_agent", fake_agent_show):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v_show", "duration": 2, "file_size": 4500}}})
            assert "CONFIRMATION SUMMARY" in sent_msgs[-1][1]
            assert "Mr. Rajesh Kumar" in sent_msgs[-1][1]
            assert "LIONS PRIDE" in sent_msgs[-1][1]

        # Conditional lookup + set date + 10% discount -> generate PDF -> COMPLETED -> immediate -R1 revision!
        sent_docs.clear()
        sheet_calls.clear()
        def fake_agent_compound(api_key, ctx_json, user_text, tool_executor):
            tool_executor("update_quotation_info", {"event_date": "1. January 2027"})
            res_lookup = tool_executor("search_rsbcl_catalog", {"query": "Lions Pride", "pack_ml": 750})
            assert res_lookup["results"][0]["mrp"] < 900
            tool_executor("modify_or_remove_items", {"changes": [{"index": 1, "new_quantity": 20}]})
            tool_executor("set_charges", {"discount_percent": 10})
            tool_executor("generate_pdf_and_update_sheet", {})
            return {"ok": True, "provider": "gemini", "tools": ["update_quotation_info", "search_rsbcl_catalog", "modify_or_remove_items", "set_charges", "generate_pdf_and_update_sheet"], "reply": ""}

        with patch.object(ai_mod, "_run_gemini_agent", fake_agent_compound):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "text": "date 1. January 2027 karo, 1st item qty 20 aur 10% discount lagake PDF banao"}})
            assert len(sent_docs) == 1
            s_done = get_user_session(1001)
            assert s_done["state"] == "COMPLETED"
            assert s_done["draft"]["discount"] == round(815.0 * 20 * 0.10, 2)  # 1630.0!
            doc1 = s_done["draft"]["doc_no"]

        # Immediate revision from COMPLETED state: update discount INR 3000 & re-issue -> QTN-...-R1!
        def fake_agent_revise(api_key, ctx_json, user_text, tool_executor):
            tool_executor("set_charges", {"discount_inr": 3000})
            tool_executor("generate_pdf_and_update_sheet", {})
            return {"ok": True, "provider": "gemini", "tools": ["set_charges", "generate_pdf_and_update_sheet"], "reply": ""}

        with patch.object(ai_mod, "_run_gemini_agent", fake_agent_revise):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "text": "discount 3000 karo aur wapis PDF banao"}})
            assert len(sent_docs) == 2
            s_rev = get_user_session(1001)
            assert s_rev["draft"]["doc_no"] == f"{doc1}-R1"
            assert s_rev["draft"]["billed_to"] == "Mr. Rajesh Kumar"
            assert s_rev["draft"]["discount"] == 3000.0
    print("[PASS] Anytime show_quotation, 2-step lookup+modify, % discount & COMPLETED -R1 revisions verified!")

    # 6e. Modal ASK_* command safety + ASK_EVENT_DATE direct fallback (even if LLM skips tool call!)
    clear_user_session(1001)
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg):
        webhook_mod.process_telegram_update(msg_u("/new"))
        webhook_mod.process_telegram_update(msg_u("Jaipur Event Planners"))
        assert get_user_session(1001)["draft"]["billed_to"] == "Jaipur Event Planners"
        with patch.object(ai_mod, "_run_gemini_agent", return_value={"ok": True, "provider": "gemini", "tools": [], "reply": ""}):
            webhook_mod.process_telegram_update(msg_u("discount 5000 karo"))
            # Should NOT corrupt event_name with command text; awaited fallback respects _NL_OVERRIDE or skips/leaves empty
            assert get_user_session(1001)["draft"]["billed_to"] == "Jaipur Event Planners"
        clear_user_session(1001)
        save_user_session(1001, {
            "state": "ASK_EVENT_DATE",
            "draft": {"doc_title": "QUOTATION", "doc_no": "", "billed_to": "Rajesh", "event_name": "Party", "event_venue": "Jodhpur", "event_date": "", "items": [{**lions_hits[0], "quantity": 5}], "discount": 0.0, "discount_percent": 0.0, "transportation": 0.0, "marketing_cost": 0.0},
            "history": [],
        })
        with patch.object(ai_mod, "_run_gemini_agent", return_value={"ok": True, "provider": "gemini", "tools": [], "reply": ""}):
            webhook_mod.process_telegram_update(msg_u("1. January 2027"))
            assert get_user_session(1001)["draft"]["event_date"] == "01-Jan-2027"
            assert "CONFIRMATION SUMMARY" in sent_msgs[-1][1]
    print("[PASS] Modal guards & ASK_EVENT_DATE fallback verified!")

    # 6f. Strict Pack Validation (1L missing -> tell user), Missing Qty Picker (no silent 1), Client Memory & Restore!
    from lib.brand_matcher import extract_pack_and_qty, match_brand_strict
    assert extract_pack_and_qty("100 Pipers 1L 10") == ("100 Pipers", 1000, 10)
    m_1l = match_brand_strict("100 Pipers", catalog["items"], pack_ml=1000)
    assert m_1l["status"] == "pack_unavailable" and m_1l["available_packs"] == [180, 375, 750], m_1l
    m_miss = match_brand_strict("NoSuchFakeBrand999", catalog["items"], pack_ml=750)
    assert m_miss["status"] == "brand_not_found", m_miss

    clear_user_session(1001)
    sent_docs.clear()
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "edit_message_text", fake_edit_msg), \
         patch.object(webhook_mod.tg, "answer_callback_query", fake_answer_cb), \
         patch.object(webhook_mod.tg, "send_document", fake_send_doc), \
         patch("lib.webhook_handler.log_order_to_sheet", fake_log_sheet):
        # 1) Create and generate PDF for "Mr Rakesh" (saved to Redis recent orders!)
        save_user_session(1001, {
            "state": "CONFIRM",
            "draft": {
                "doc_title": "QUOTATION", "doc_no": "", "billed_to": "Mr Rakesh",
                "event_name": "Gala", "event_venue": "Jaipur", "event_date": "05-Jan-2027",
                "items": [{**lions_hits[0], "quantity": 10}],
                "discount": 1000.0, "discount_percent": 0.0, "transportation": 0.0, "marketing_cost": 0.0,
            },
            "history": [],
        })
        webhook_mod.process_telegram_update({
            "callback_query": {"id": "cb_rak", "from": {"id": 1001, "first_name": "Owner"}, "message": {"chat": {"id": 1001}, "message_id": 80}, "data": "confirm:generate"}
        })
        rakesh_doc = get_user_session(1001)["draft"]["doc_no"]

        # 2) Switch to fresh draft & test 100 Pipers 1L -> pack_unavailable message + buttons!
        with patch.object(ai_mod, "_run_gemini_agent", lambda k, c, u, ex: (ex("start_new_quotation", {}), ex("add_liquor_items", {"items": [{"query": "100 Pipers", "pack_ml": 1000, "quantity": 5}]}), {"ok": True, "provider": "gemini", "tools": ["start_new_quotation", "add_liquor_items"], "reply": ""})[-1]):
            webhook_mod.process_telegram_update(msg_u("naya quotation mein 100 pipers 1L 5 dalo"))
            assert "1L (1000ML)" in sent_msgs[-1][1] and "750ML" in sent_msgs[-1][1], sent_msgs[-1][1]

        # 3) Test qty=None exact match -> prompts qty instead of guessing 1, then pickqty:12 adds 12!
        clear_user_session(1001)
        save_user_session(1001, {"state": "ASK_ITEMS", "draft": {"doc_title": "QUOTATION", "doc_no": "", "billed_to": "Mr Anil", "event_name": "Party", "event_venue": "Jodhpur", "event_date": "01-Jan-2027", "items": [], "discount": 0.0, "discount_percent": 0.0, "transportation": 0.0, "marketing_cost": 0.0}, "history": []})
        with patch.object(ai_mod, "_run_gemini_agent", lambda k, c, u, ex: (ex("add_liquor_items", {"items": [{"query": "Lions Pride Fine Blended Whisky Edition Gold", "pack_ml": 750}]}), {"ok": True, "provider": "gemini", "tools": ["add_liquor_items"], "reply": ""})[-1]):
            webhook_mod.process_telegram_update(msg_u("Lions Pride Fine Blended Whisky Edition Gold 750ml add karo"))
            assert "Kitni bottles chahiye" in sent_msgs[-1][1], sent_msgs[-1][1]
        webhook_mod.process_telegram_update({
            "callback_query": {"id": "cb_q12", "from": {"id": 1001, "first_name": "Owner"}, "message": {"chat": {"id": 1001}, "message_id": 81}, "data": "pickqty:12"}
        })
        assert get_user_session(1001)["draft"]["items"][0]["quantity"] == 12

        # 4) Test accidental reset + Restore button + loading "Mr Rakesh" from Redis memory!
        with patch.object(ai_mod, "_run_gemini_agent", lambda k, c, u, ex: (ex("start_new_quotation", {}), {"ok": True, "provider": "gemini", "tools": ["start_new_quotation"], "reply": ""})[-1]):
            webhook_mod.process_telegram_update(msg_u("reset"))
            assert "Restore" in str(sent_msgs[-1][2])
        webhook_mod.process_telegram_update({
            "callback_query": {"id": "cb_rest", "from": {"id": 1001, "first_name": "Owner"}, "message": {"chat": {"id": 1001}, "message_id": 82}, "data": "revise:restore"}
        })
        assert get_user_session(1001)["draft"]["billed_to"] == "Mr Anil"

        # Now load "Mr Rakesh" from memory & update discount to 5000 WITHOUT losing Rakesh's items!
        with patch.object(ai_mod, "_run_gemini_agent", lambda k, c, u, ex: (ex("load_client_quotation", {"client_name": "Mr Rakesh"}), ex("set_charges", {"discount_inr": 5000}), {"ok": True, "provider": "gemini", "tools": ["load_client_quotation", "set_charges"], "reply": ""})[-1]):
            webhook_mod.process_telegram_update(msg_u("Mr Rakesh ke bill mein discount 5000 update karo"))
            loaded = get_user_session(1001)["draft"]
            assert loaded["billed_to"] == "Mr Rakesh"
            assert loaded["doc_no"] == rakesh_doc and loaded.get("_is_revision") is True
            assert loaded["discount"] == 5000.0 and len(loaded["items"]) == 1
    print("[PASS] Strict 1L unavailability, explicit qty picker, undo restore & Redis/Sheet client memory verified!")

    # 6g. Production hardening matrix: update_id deduplication, Hindi slang packs, WAIT_PICK preservation, exact-first lookup & long multi-row PDF
    # 1) Hindi pack aliases + query sanitizer
    assert extract_pack_and_qty("Old Monk addha") == ("Old Monk", 375, None)
    assert extract_pack_and_qty("Royal Stag paua 5") == ("Royal Stag", 180, 5)
    ts_slang = webhook_mod.DraftToolSession({"state": "ASK_ITEMS", "draft": webhook_mod.new_empty_draft()}, catalog["items"])
    ts_slang.execute("add_liquor_items", {"items": [{"query": "100 Pipers addha 4"}]})
    assert len(ts_slang.draft["items"]) == 1 and ts_slang.draft["items"][0]["pack_size"] == 375 and ts_slang.draft["items"][0]["quantity"] == 4
    ts_slang.execute("add_liquor_items", {"items": [{"query": "100 Pipers khamba 4"}]})
    assert ts_slang.pending_new and ts_slang.pending_new[0]["pack_ml"] == 750 and ts_slang.pending_new[0]["quantity"] == 4

    # 2) Round-2 feedback check on no-op modify / missing client load
    assert ai_mod._needs_second_agent_round(["modify_or_remove_items"], [ts_slang.execute("modify_or_remove_items", {"changes": [{"query": "Corona", "remove": True}]})]) is True
    assert ai_mod._needs_second_agent_round(["load_client_quotation"], [{"ok": False, "found": False}]) is True

    # 3) Exact client priority over substring match in find_recent_order
    from lib.storage import save_recent_order, find_recent_order
    save_recent_order({"doc_no": "QTN-EX-1", "billed_to": "Rajesh", "items": [{**lions_hits[0], "quantity": 2}], "discount": 0})
    save_recent_order({"doc_no": "QTN-EX-2", "billed_to": "Rajesh Sharma", "items": [{**lions_hits[0], "quantity": 5}], "discount": 0})
    assert find_recent_order("Rajesh")["doc_no"] == "QTN-EX-1"

    # 4) WAIT_PICK preserves pending items during side edit + duplicate update_id ignored!
    clear_user_session(1001)
    save_user_session(1001, {
        "state": "WAIT_PICK",
        "draft": {
            **webhook_mod.new_empty_draft(),
            "billed_to": "Mr Anil", "event_date": "01-Jan-2027",
            "pending_matches": [{"raw_line": "100 Pipers 750ml x5", "query": "100 Pipers", "pack_ml": 750, "quantity": 5, "status": "ambiguous", "selected": None, "candidates": [lions_hits[0]]}],
        },
        "history": [],
    })
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg):
        with patch.object(ai_mod, "_run_gemini_agent", lambda k, c, u, ex: (ex("set_charges", {"discount_inr": 2500}), {"ok": True, "provider": "gemini", "tools": ["set_charges"], "reply": ""})[-1]):
            webhook_mod.process_telegram_update({"update_id": 99001, "message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "text": "discount 2500 bhi lagao"}})
            s_wp = get_user_session(1001)
            assert s_wp["draft"]["discount"] == 2500.0
            assert len(s_wp["draft"]["pending_matches"]) == 1, "Pending item dropped on WAIT_PICK side edit!"

        # Replaying same update_id=99001 must be ignored (discount stays untouched if mutated locally first)
        s_wp["draft"]["discount"] = 7777.0
        save_user_session(1001, s_wp)
        webhook_mod.process_telegram_update({"update_id": 99001, "message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "text": "discount 2500 bhi lagao"}})
        assert get_user_session(1001)["draft"]["discount"] == 7777.0, "Duplicate update_id was re-processed!"

    # 5) Auto-height ReportLab multi-item & long-name PDF test (18 items)
    long_items = [{**lions_hits[0], "display_name": f"LONG PREMIUM RESERVE WHISKY EDITION #{i} VERY LONG BRAND NAME FOR WRAPPING TEST", "quantity": i + 1} for i in range(18)]
    big_pdf = generate_pdf_bytes({**draft, "items": long_items})
    big_doc = pymupdf.open(stream=big_pdf, filetype="pdf")
    assert len(big_doc) >= 1 and len(big_pdf) > 20000
    print(f"[PASS] Production hardening matrix verified (idempotency, Hindi slang, WAIT_PICK queue, exact client, {len(big_doc)}-page auto-height PDF)!")

    # 6h. Anti-loop & invalid pack guard: Lions Pride + 8000ML guard, CTX.pending visibility, resolve_pending_item & Clear All
    clear_user_session(1001)
    bdog = [x for x in catalog["items"] if "BLACK DOG" in x["display_name"] and x["pack_size"] == 750][0]
    save_user_session(1001, {
        "state": "WAIT_PICK",
        "draft": {
            **webhook_mod.new_empty_draft(),
            "billed_to": "Mr. Devendra", "event_venue": "Jodhpur", "event_date": "01-Jan-2027",
            "pending_matches": [
                {"raw_line": "Lions Pride", "query": "Lions Pride", "pack_ml": None, "quantity": None, "status": "ambiguous", "selected": None, "candidates": lions_hits},
                {"raw_line": "Black Dog 75ml x10", "query": "Black Dog", "pack_ml": 75, "quantity": 10, "status": "pack_unavailable", "selected": None, "candidates": [bdog]},
            ],
        },
        "history": [],
    })
    ctx_with_pend = ai_mod.compact_context(get_user_session(1001)["draft"], [], state="WAIT_PICK")
    assert '"pending"' in ctx_with_pend and "Lions Pride" in ctx_with_pend

    ts_bound = webhook_mod.DraftToolSession(get_user_session(1001), catalog["items"])
    res_8000 = ts_bound.execute("add_liquor_items", {"items": [{"query": "Lions Pride", "pack_ml": 8000}]})
    assert res_8000["ok"] is False and res_8000["invalid_pack_ml"] == 8000

    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "answer_callback_query", fake_answer_cb):
        # Voice resolves Lions Pride to 750ml x 10 -> must advance cleanly to Black Dog (NOT loop Lions Pride!)
        with patch.object(ai_mod, "_run_gemini_agent", lambda k, c, u, ex: (ex("resolve_pending_item", {"action": "select", "pack_ml": 750, "quantity": 10}), {"ok": True, "provider": "gemini", "tools": ["resolve_pending_item"], "reply": ""})[-1]):
            webhook_mod.process_telegram_update(msg_u("750ml 10 bottle"))
            s_adv = get_user_session(1001)
            assert len(s_adv["draft"]["items"]) == 1 and "LIONS PRIDE" in s_adv["draft"]["items"][0]["display_name"]
            assert len(s_adv["draft"]["pending_matches"]) == 1 and s_adv["draft"]["pending_matches"][0]["query"] == "Black Dog"
            assert "Black Dog" in sent_msgs[-1][1]

        # Calling generate_pdf while Black Dog is still pending reports pending_items=1 cleanly
        ts_chk = webhook_mod.DraftToolSession(get_user_session(1001), catalog["items"])
        g_res = ts_chk.execute("generate_pdf_and_update_sheet", {})
        assert g_res["ok"] is False and g_res["pending_items"] == 1

        # Clicking Clear All / pick:skip_all advances cleanly to confirmation summary!
        webhook_mod.process_telegram_update({
            "callback_query": {"id": "cb_clearall", "from": {"id": 1001, "first_name": "Owner"}, "message": {"chat": {"id": 1001}, "message_id": 91}, "data": "pick:skip_all"}
        })
        assert get_user_session(1001)["draft"]["pending_matches"] == []
    print("[PASS] Pending queue anti-loop, 8000ML guard, resolve_pending_item & skip_all verified!")

    # 7. Verify Flask app.py routes for Vercel
    client = flask_app_mod.app.test_client()
    r1 = client.get("/")
    assert r1.status_code == 200 and r1.get_json()["ok"] is True
    r2 = client.get("/api/webhook")
    assert r2.status_code == 200 and r2.get_json()["ok"] is True
    print("[PASS] Flask app.py root & /api/webhook routes verified!")


if __name__ == "__main__":
    run_tests()
