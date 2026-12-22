"""
Lightweight Telegram Bot REST API Client using httpx (ideal for Vercel Serverless).
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx


def _client(timeout: float = 25.0) -> httpx.Client:
    if os.name == "nt":
        return httpx.Client(transport=httpx.HTTPTransport(local_address="0.0.0.0"), timeout=timeout)
    return httpx.Client(timeout=timeout)


def _api_url(method: str) -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    return f"https://api.telegram.org/bot{token}/{method}"


def send_message(
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str = "Markdown",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    with _client(20.0) as c:
        resp = c.post(_api_url("sendMessage"), json=payload)
        if resp.status_code == 400 and parse_mode:
            payload.pop("parse_mode", None)
            resp = c.post(_api_url("sendMessage"), json=payload)
        resp.raise_for_status()
        return resp.json()


def edit_message_text(
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str = "Markdown",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    with _client(20.0) as c:
        resp = c.post(_api_url("editMessageText"), json=payload)
        if resp.status_code == 400 and parse_mode:
            payload.pop("parse_mode", None)
            resp = c.post(_api_url("editMessageText"), json=payload)
        resp.raise_for_status()
        return resp.json()


def answer_callback_query(
    callback_query_id: str,
    text: str | None = None,
    show_alert: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
        payload["show_alert"] = show_alert
    with _client(15.0) as c:
        resp = c.post(_api_url("answerCallbackQuery"), json=payload)
        resp.raise_for_status()
        return resp.json()


def download_file_bytes(file_id: str) -> tuple[bytes, str]:
    """Fetches Telegram file path via getFile and downloads raw file bytes."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    with _client(25.0) as c:
        meta = c.get(_api_url("getFile"), params={"file_id": file_id})
        meta.raise_for_status()
        file_path = meta.json()["result"]["file_path"]
        dl_url = f"https://api.telegram.org/file/bot{token}/{file_path}"
        resp = c.get(dl_url)
        resp.raise_for_status()
        return resp.content, file_path


def send_document(
    chat_id: int,
    filename: str,
    file_bytes: bytes,
    caption: str = "",
    parse_mode: str = "Markdown",
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"chat_id": str(chat_id)}
    if caption:
        data["caption"] = caption
        if parse_mode:
            data["parse_mode"] = parse_mode
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    files = {"document": (filename, file_bytes, "application/octet-stream")}
    with _client(35.0) as c:
        resp = c.post(_api_url("sendDocument"), data=data, files=files)
        if resp.status_code == 400 and parse_mode:
            data.pop("parse_mode", None)
            resp = c.post(_api_url("sendDocument"), data=data, files=files)
        resp.raise_for_status()
        return resp.json()
