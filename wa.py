"""Minimal WAHA client for sending WhatsApp messages and reactions."""

from __future__ import annotations

import json
import os

import sources


class WahaError(RuntimeError):
    """Raised when WAHA rejects a request or cannot be reached."""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _request(method: str, path: str, payload: dict, timeout: float) -> bytes:
    url = _env("WAHA_URL").rstrip("/")
    api_key = _env("WAHA_API_KEY")
    if not url or not api_key:
        raise WahaError("WAHA_URL and WAHA_API_KEY must be set")
    try:
        return sources.http_get(
            f"{url}{path}",
            method=method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Api-Key": api_key},
            timeout=timeout,
            retries=0,
        )
    except Exception as exc:  # noqa: BLE001 - network/HTTP errors vary
        raise WahaError(f"WAHA {path} failed: {exc}") from exc


def send_text(text: str, chat_id: str | None = None, timeout: float = 20.0) -> str:
    session = _env("WAHA_SESSION") or "default"
    chat = chat_id or _env("WAHA_GROUP_ID")
    if not chat:
        raise WahaError("WAHA_GROUP_ID must be set")
    payload = {"chatId": chat, "text": text, "session": session}
    body = _request("POST", "/api/sendText", payload, timeout)
    try:
        data = json.loads(body.decode("utf-8", "replace"))
        key = data.get("key")
        if isinstance(key, dict) and key.get("id") and key.get("remoteJid"):
            prefix = "true" if key.get("fromMe") else "false"
            message_id = f"{prefix}_{key['remoteJid']}_{key['id']}"
        else:
            message_id = data.get("id")
    except (ValueError, AttributeError) as exc:
        raise WahaError(f"WAHA sendText returned invalid response: {exc}") from exc
    if not message_id:
        raise WahaError(f"WAHA sendText returned no id: {str(data)[:200]}")
    return str(message_id)


def add_reaction(message_id: str, emoji: str = "🔴") -> None:
    session = _env("WAHA_SESSION") or "default"
    payload = {"messageId": message_id, "reaction": emoji, "session": session}
    _request("PUT", "/api/reaction", payload, timeout=20.0)
