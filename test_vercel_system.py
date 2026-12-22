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
    # 6. Verify AI Router (Gemini Primary -> Groq Fallback, Guardrails, Context Continuity, Voice Limits)
    clear_user_session(1001)
    os.environ["GEMINI_API_KEY"] = "fake_gem"
    os.environ["GROQ_API_KEY"] = "fake_groq"

    # 6a. Tier-0 obvious off-topic check uses 0 AI calls
    ai_calls = []
    with patch.object(ai_mod, "_call_gemini", side_effect=lambda *a, **kw: ai_calls.append("gemini") or {}), \
         patch.object(webhook_mod.tg, "send_message", fake_send_msg):
        webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "text": "tell me a joke and today weather"}})
        assert len(ai_calls) == 0, "Tier-0 off-topic guard should spend 0 AI tokens!"
        assert "Sirf Swaroop Singh Bhati" in sent_msgs[-1][1]

    # 6b. Voice > MAX_VOICE_SECONDS rejected locally with 0 AI calls
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "download_file_bytes", side_effect=AssertionError("Should not download oversize voice")):
        webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v1", "duration": ai_mod.MAX_VOICE_SECONDS + 10, "file_size": 50000}}})
        assert f"max `{ai_mod.MAX_VOICE_SECONDS} sec`" in sent_msgs[-1][1]

    # 6c. Voice Note 1 via Gemini (missing Event Venue) -> asks ONLY Venue -> Voice Note 2 via Groq Fallback (Gemini 429) remembers draft & shows Confirmation!
    def fake_gemini(api_key, ctx_json, text=None, audio_bytes=None, mime_type="audio/ogg"):
        # Verify catalog is NOT dumped in context (< 1000 chars)
        assert len(ctx_json) < 1000, f"Context too bloated: {len(ctx_json)}"
        return {
            "intent": "quotation_update",
            "doc_title": "QUOTATION",
            "billed_to": "Mohan Ji",
            "event_name": "New Year Party",
            "event_venue": None,
            "event_date": "01-Jan-2027",
            "items_add": [{"query": "Budweiser Premium International Beer", "pack_ml": 330, "quantity": 960}],
            "items_remove": [],
            "discount": 5000,
            "transportation": None,
            "marketing_cost": None,
            "search_query": None,
            "reply": None,
        }

    def fake_gemini_429(*args, **kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "download_file_bytes", return_value=(b"OggS_fake", "voice.ogg")):
        with patch.object(ai_mod, "_transcribe_groq_whisper", return_value="Mohan Ji New Year Party 01-Jan-2027 Budweiser 330ml 960 discount 5000"), \
             patch.object(ai_mod, "_call_gemini", fake_gemini):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v2", "duration": 12, "file_size": 12000}}})
            assert "Event Venue" in sent_msgs[-1][1], sent_msgs[-1][1]

        # Now simulate Gemini 429 -> automatic Groq Whisper + Qwen/OSS fallback remembering previous draft!
        with patch.object(ai_mod, "_call_gemini", fake_gemini_429), \
             patch.object(ai_mod, "_transcribe_groq_whisper", return_value="Jaipur mein rakho aur Corona 330ml ke 100 add karo"), \
             patch.object(ai_mod, "_call_groq_extract") as mock_groq:
            def groq_side(api_key, ctx_json, transcript):
                assert "Mohan Ji" in ctx_json, "Previous draft context missing!"
                assert '"awaiting":"event_venue"' in ctx_json, ctx_json
                return {
                    "intent": "quotation_update",
                    "doc_title": None, "billed_to": None, "event_name": None,
                    "event_venue": "Jaipur", "event_date": None,
                    "items_add": [{"query": "Corona Extra Super Premium Beer", "pack_ml": 330, "quantity": 100}],
                    "items_remove": [], "discount": None, "transportation": None, "marketing_cost": None,
                    "search_query": None, "reply": None,
                }
            mock_groq.side_effect = groq_side
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v3", "duration": 8, "file_size": 9000}}})
            assert "CONFIRMATION SUMMARY" in sent_msgs[-1][1]
            assert "Mohan Ji" in sent_msgs[-1][1]
            assert "Jaipur" in sent_msgs[-1][1]
            assert "Budweiser Premium International Beer" in sent_msgs[-1][1]
            assert "CORONA EXTRA SUPER PREMIUM BEER" in sent_msgs[-1][1]
    print("[PASS] Voice Gemini->Groq fallback, token-optimized context continuity & guardrails verified!")

    # 6d. Verify no false positive on "Sprite 750ml", stale pending_matches cleared on new voice note, % discount & qty update!
    assert search_brands("Sprite", catalog["items"], pack_ml=750, limit=6) == [], "Unrelated 'Sprite 750ml' must not match random bottles!"
    lions_hits = search_brands("Lions Pride", catalog["items"], pack_ml=750, limit=6)
    assert lions_hits and "LIONS PRIDE" in lions_hits[0]["display_name"], lions_hits

    clear_user_session(1001)
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "download_file_bytes", return_value=(b"OggS_fake", "voice.ogg")):
        # Voice note 1: misheard brand leaves a pending not_found match
        def fake_gemini_misheard(*a, **kw):
            return {
                "intent": "quotation_update",
                "transcript": "Sprite 750ml 10",
                "billed_to": "Test Client",
                "event_name": "Wedding",
                "event_venue": "Jaipur",
                "event_date": "25-Dec-2026",
                "items_add": [{"query": "Sprite", "pack_ml": 750, "quantity": 10}],
                "items_update_qty": [],
                "items_remove": [],
            }
        with patch.object(ai_mod, "_transcribe_groq_whisper", return_value="Sprite 750ml 10"), \
             patch.object(ai_mod, "_call_gemini", fake_gemini_misheard):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v4", "duration": 5, "file_size": 8000}}})
            assert "Sprite" in sent_msgs[-1][1]

        # Voice note 2: user retries cleanly with "Lions Pride 750ml 10 aur 10% discount"; old Sprite must NOT repeat!
        def fake_gemini_lions(*a, **kw):
            return {
                "intent": "quotation_update",
                "transcript": "Lions Pride 750ml 10 aur 10 percent discount",
                "items_add": [{"query": "Lions Pride", "pack_ml": 750, "quantity": 10}],
                "items_update_qty": [],
                "items_remove": [],
                "discount_percent": 10,
            }
        with patch.object(ai_mod, "_transcribe_groq_whisper", return_value="Lions Pride 750ml 10 aur 10 percent discount"), \
             patch.object(ai_mod, "_call_gemini", fake_gemini_lions):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v5", "duration": 6, "file_size": 9000}}})
            recent_block = "\n".join(m[1] for m in sent_msgs[-2:])
            assert "Suna:" in recent_block and "Lions Pride 750ml 10 aur 10 percent discount" in recent_block
            assert "LIONS PRIDE" in recent_block
            assert "Sprite" not in sent_msgs[-1][1], "Stale pending match repeated!"
            assert "₹815" in sent_msgs[-1][1], sent_msgs[-1][1]  # 10% of (815 * 10 = 8150) = 815!
    print("[PASS] False-positive filter, stale pending reset, transcript echo & % discount verified!")

    # 6e. Anti-hallucination: transcript reconciliation (Jodper -> Jodhpur, dropped discount) + ASK_EVENT_DATE deterministic fallback!
    reconciled = ai_mod._reconcile_with_transcript(
        {"intent": "quotation_update", "billed_to": "Rajesh", "event_venue": "Jodper", "discount": None, "event_date": "2027-01-01"},
        "Update the discount to 10000 and update the name to Rajesh and the location to Jodhpur",
    )
    assert reconciled["discount"] == 10000.0, reconciled
    assert reconciled["event_venue"] == "Jodhpur", reconciled
    assert reconciled["event_date"] == "01-Jan-2027", reconciled

    from lib.storage import save_user_session, get_user_session
    clear_user_session(1001)
    save_user_session(1001, {
        "state": "ASK_EVENT_DATE",
        "draft": {
            "doc_title": "QUOTATION", "doc_no": "", "billed_to": "Ajesh",
            "event_name": "New Year Party", "event_venue": "Jodhpur", "event_date": "",
            "items": [{**lions_hits[0], "quantity": 10}],
            "discount": 0.0, "discount_percent": 0.0, "transportation": 0.0, "marketing_cost": 0.0,
        },
        "history": [],
    })
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "download_file_bytes", return_value=(b"OggS_fake", "voice.ogg")), \
         patch.object(ai_mod, "_transcribe_groq_whisper", return_value="1st Jan 2027"), \
         patch.object(ai_mod, "_call_gemini", return_value={"intent": "clarify", "items_add": [], "items_remove": [], "reply": "Date confirm karein"}):
        webhook_mod.process_telegram_update({"message": {"from": {"id": 1001}, "chat": {"id": 1001}, "voice": {"file_id": "v6", "duration": 3, "file_size": 5000}}})
        s_now = get_user_session(1001)
        assert s_now["draft"]["event_date"] == "01-Jan-2027", s_now
        assert s_now["state"] == "CONFIRM", s_now
        assert "CONFIRMATION SUMMARY" in sent_msgs[-1][1]
        assert "🎤" not in s_now["history"][-1]["u"]
    print("[PASS] Deterministic ASK_EVENT_DATE fallback & transcript reconciliation verified!")

    # 6f. Industrial regression matrix: date edge cases, COMPLETED post-PDF revision + compound edit+generate + modal NL safety
    assert ai_mod.normalize_date_str("1. January 2027") == "01-Jan-2027"
    assert ai_mod.normalize_date_str("20. Feb 2027") == "20-Feb-2027"
    assert ai_mod.normalize_date_str("25/12/2026") == "25-Dec-2026"
    assert ai_mod.normalize_date_str("2027-01-01") == "01-Jan-2027"
    assert ai_mod.extract_explicit_date("1. January 2027") == "01-Jan-2027"

    # LLM hallucinated 20-Jan-2027 on transcript "1. January 2027" -> must snap to 01-Jan-2027!
    rec_dt = ai_mod._reconcile_with_transcript(
        {"intent": "quotation_update", "event_date": "20-Jan-2027"},
        "1. January 2027",
    )
    assert rec_dt["event_date"] == "01-Jan-2027", rec_dt

    # Post-PDF COMPLETED revision flow + compound edit+generate
    clear_user_session(1001)
    sent_docs.clear()
    sheet_calls.clear()
    save_user_session(1001, {
        "state": "CONFIRM",
        "draft": {
            "doc_title": "QUOTATION", "doc_no": "", "billed_to": "Mr. Rajesh Kumar",
            "event_name": "New Year party", "event_venue": "Jodhpur", "event_date": "01-Jan-2027",
            "items": [{**lions_hits[0], "quantity": 10}],
            "discount": 20000.0, "discount_percent": 0.0, "transportation": 0.0, "marketing_cost": 0.0,
        },
        "history": [],
    })
    with patch.object(webhook_mod.tg, "send_message", fake_send_msg), \
         patch.object(webhook_mod.tg, "edit_message_text", fake_edit_msg), \
         patch.object(webhook_mod.tg, "answer_callback_query", fake_answer_cb), \
         patch.object(webhook_mod.tg, "send_document", fake_send_doc), \
         patch("lib.webhook_handler.log_order_to_sheet", fake_log_sheet), \
         patch.object(webhook_mod.tg, "download_file_bytes", return_value=(b"OggS_fake", "voice.ogg")):
        # Generate initial PDF -> session MUST remain in COMPLETED state (not wiped!)
        webhook_mod.process_telegram_update({
            "callback_query": {
                "id": "cb_gen1", "from": {"id": 1001, "first_name": "Owner"},
                "message": {"chat": {"id": 1001}, "message_id": 70}, "data": "confirm:generate",
            }
        })
        assert len(sent_docs) == 1
        doc1_no = get_user_session(1001)["draft"]["doc_no"]
        assert get_user_session(1001)["state"] == "COMPLETED"

        # Immediately revise discount to 30000 & regenerate PDF in ONE command!
        with patch.object(ai_mod, "_transcribe_groq_whisper", return_value="discount 30000 karo 20000 ki jagah aur wapis quotation generate karo"), \
             patch.object(ai_mod, "_call_gemini", return_value={
                 "intent": "quotation_update", "confirm_and_generate": True,
                 "discount": 30000, "items_add": [], "items_remove": [],
             }):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "voice": {"file_id": "v7", "duration": 4, "file_size": 7000}}})
            assert len(sent_docs) == 2, f"Expected revised PDF, got {len(sent_docs)}"
            rev_draft = get_user_session(1001)["draft"]
            assert rev_draft["doc_no"] == f"{doc1_no}-R1", rev_draft["doc_no"]
            assert rev_draft["billed_to"] == "Mr. Rajesh Kumar"
            assert rev_draft["discount"] == 30000.0
            assert len(sheet_calls) == 2 and sheet_calls[-1][0]["discount"] == 30000.0

        # New quotation intent resets cleanly
        with patch.object(ai_mod, "_call_gemini", return_value={"intent": "new_quotation", "billed_to": "Vikram", "items_add": [], "items_remove": []}):
            webhook_mod.process_telegram_update({"message": {"from": {"id": 1001, "first_name": "Owner"}, "chat": {"id": 1001}, "text": "naya quotation shuru karo Vikram ke liye"}})
            s_fresh = get_user_session(1001)
            assert s_fresh["draft"]["billed_to"] == "Vikram"
            assert s_fresh["draft"]["items"] == []

        # Modal ASK_BILLED_TO guard: plain business name with "Event" stays literal, while command overrides cleanly!
        webhook_mod.process_telegram_update(msg_u("/new"))
        assert get_user_session(1001)["state"] == "ASK_BILLED_TO"
        webhook_mod.process_telegram_update(msg_u("Jaipur Event Planners"))
        assert get_user_session(1001)["draft"]["billed_to"] == "Jaipur Event Planners"
        with patch.object(ai_mod, "_call_gemini", return_value={"intent": "quotation_update", "discount": 5000, "items_add": [], "items_remove": []}):
            # Currently in ASK_EVENT_NAME; typing "discount 5000 karo" must NOT save event_name="discount 5000 karo"!
            webhook_mod.process_telegram_update(msg_u("discount 5000 karo"))
            s_guard = get_user_session(1001)
            assert s_guard["draft"]["discount"] == 5000.0
            assert s_guard["draft"]["event_name"] == ""
    print("[PASS] Industrial matrix: date override, COMPLETED PDF revisions (-R1), compound edit+generate & modal guards verified!")

    # 7. Verify Flask app.py routes for Vercel
    client = flask_app_mod.app.test_client()
    r1 = client.get("/")
    assert r1.status_code == 200 and r1.get_json()["ok"] is True
    r2 = client.get("/api/webhook")
    assert r2.status_code == 200 and r2.get_json()["ok"] is True
    print("[PASS] Flask app.py root & /api/webhook routes verified!")


if __name__ == "__main__":
    run_tests()
