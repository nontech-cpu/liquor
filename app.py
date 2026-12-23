"""
Root Flask Entrypoint (`app.py`) for Vercel Python Runtime.

Routes:
- GET  /                -> Health check
- GET  /api/webhook     -> Webhook health check
- POST /api/webhook     -> Telegram Bot Webhook
- GET  /api/cron_sync   -> 7-day Rajasthan IEMS price sync cron
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from flask import Flask, jsonify, request

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib import telegram_api as tg
from lib.iems_sync import sync_rsbcl_prices
from lib.webhook_handler import get_allowed_user_ids, process_telegram_update

app = Flask(__name__)


@app.get("/")
def index():
    return jsonify({"ok": True, "service": "Swaroop Singh Bhati Liquor Bot", "rev": "r15b"})


@app.route("/api/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return jsonify({"ok": True, "service": "Swaroop Singh Bhati Liquor Bot", "rev": "r15b"})

    expected_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if expected_secret:
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if got != expected_secret:
            return jsonify({"ok": False, "error": "Forbidden"}), 403

    try:
        update = request.get_json(force=True, silent=True) or {}
        process_telegram_update(update)
        return jsonify({"ok": True}), 200
    except Exception as exc:
        # Return 200 to prevent Telegram retry storms on malformed updates
        return jsonify({"ok": False, "error": str(exc)}), 200


@app.get("/api/cron_sync")
def cron_sync():
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    if cron_secret:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {cron_secret}":
            return jsonify({"ok": False, "error": "Unauthorized"}), 401

    try:
        summary = sync_rsbcl_prices()
        msg = (
            "7-Day Auto Price Sync Complete (Rajasthan IEMS)\n"
            f"• Total Brands: {summary['total_items']}\n"
            f"• New Added: {summary['added_count']}\n"
            f"• MRP Changed: {summary['updated_count']}\n"
            f"• Synced At: {summary['synced_at']}"
        )
        if summary["sample_updated"]:
            msg += "\n\nUpdated MRPs:"
            for u in summary["sample_updated"][:8]:
                msg += f"\n• {u['brand_name']}: ₹{u['old_mrp']:.0f} -> ₹{u['new_mrp']:.0f}"

        for uid in get_allowed_user_ids():
            try:
                tg.send_message(uid, msg, parse_mode="")
            except Exception:
                pass

        return jsonify({"ok": True, "summary": summary}), 200
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
