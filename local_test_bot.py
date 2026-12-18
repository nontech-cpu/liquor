"""
Localhost Test Runner for the exact Vercel Serverless Bot (`api/webhook.py`).

Uses Telegram long-polling locally (no public HTTPS domain needed) and feeds every
update directly into `api.webhook.process_telegram_update()` so you can test:
- Whitelist access
- /new quotation flow + confirmation + edit loop
- ReportLab Design #3 PDF generation
- /sheet & Google Sheet (or local Excel preview) logging
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

env_file = ROOT / ".env"
if not env_file.exists() and (ROOT.parent / ".env").exists():
    env_file = ROOT.parent / ".env"
load_dotenv(env_file)

from lib.webhook_handler import get_allowed_user_ids, process_telegram_update


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or "PASTE" in token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN missing in .env")
    allowed = sorted(get_allowed_user_ids())
    if not allowed:
        raise RuntimeError("ALLOWED_USER_IDS missing in .env")

    base_url = f"https://api.telegram.org/bot{token}"
    transport = httpx.HTTPTransport(local_address="0.0.0.0")
    client = httpx.Client(transport=transport, timeout=45.0)

    # Ensure polling works even if a previous webhook was set
    client.post(f"{base_url}/deleteWebhook", json={"drop_pending_updates": False}, timeout=15.0)
    me = client.get(f"{base_url}/getMe", timeout=15.0).json().get("result", {})
    print(f"[LOCAL TEST] Running @{me.get('username')} (Vercel code) | Authorized IDs: {allowed}", flush=True)

    offset = 0
    while True:
        try:
            resp = client.get(
                f"{base_url}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35.0,
            )
            data = resp.json()
            if not data.get("ok"):
                print("[WARN] Telegram getUpdates error:", data, flush=True)
                time.sleep(3)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    process_telegram_update(upd)
                except Exception as exc:
                    print(f"[ERROR] Update {upd.get('update_id')} failed: {exc}", flush=True)
        except (httpx.TimeoutException, httpx.HTTPError) as net_err:
            print(f"[RETRY] Transient network error: {net_err}", flush=True)
            time.sleep(2)
        except KeyboardInterrupt:
            print("\nStopped local test runner.")
            break


if __name__ == "__main__":
    main()
