"""
Vercel 7-Day Cron Handler (`GET /api/cron_sync`).

Fetches live Rajasthan IEMS prices, updates Upstash Redis, and notifies ALLOWED_USER_IDS.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib import telegram_api as tg
from lib.iems_sync import sync_rsbcl_prices


def _allowed_ids() -> list[int]:
    raw = os.getenv("ALLOWED_USER_IDS", "")
    return [int(p.strip()) for p in raw.split(",") if p.strip().isdigit()]


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        cron_secret = os.getenv("CRON_SECRET", "").strip()
        if cron_secret:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {cron_secret}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"Unauthorized")
                return

        try:
            summary = sync_rsbcl_prices()
            msg = (
                "🔔 *7-Day Auto Price Sync Complete (Rajasthan IEMS)*\n"
                f"• Total Brands: `{summary['total_items']}`\n"
                f"• New Added: `{summary['added_count']}`\n"
                f"• MRP Changed: `{summary['updated_count']}`\n"
                f"• Synced At: `{summary['synced_at']}`"
            )
            if summary["sample_updated"]:
                msg += "\n\n*Updated MRPs:*"
                for u in summary["sample_updated"][:8]:
                    msg += f"\n• {u['brand_name']}: ₹{u['old_mrp']:.0f} → *₹{u['new_mrp']:.0f}*"

            for uid in _allowed_ids():
                try:
                    tg.send_message(uid, msg)
                except Exception:
                    pass

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "summary": summary}).encode("utf-8"))
        except Exception as exc:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
