"""Send fresh Claude guest-pass links to the WhatsApp group."""

from __future__ import annotations

import logging
import os

import wa
import wa_message
import wa_state

logger = logging.getLogger(__name__)


def send_fresh(codes: list[str], now: float) -> tuple[list[str], list[str]]:
    import radar

    sent = wa_state.load(wa_state.SENT_PATH)
    pending = wa_state.load(wa_state.PENDING_PATH)
    chat_id = os.environ.get("WAHA_GROUP_ID", "").strip()
    delivered: list[str] = []
    failed: list[str] = []
    for code in codes:
        if code in sent:
            pending.pop(code, None)
            continue
        try:
            status = radar.verify_code(code)
        except Exception as exc:  # noqa: BLE001 - treat as unverified
            logger.warning("wa_notify: verify failed for %s: %s", code, exc)
            status = "unverified"
        if status != "valid":
            continue
        text = wa_message.format_pass(code, now)
        try:
            message_id = wa.send_text(text)
        except Exception as exc:  # noqa: BLE001 - WAHA errors vary
            logger.warning("wa_notify: send failed for %s: %s", code, exc)
            entry = pending.get(code) or {}
            entry.setdefault("url", f"https://claude.ai/referral/{code}")
            entry.setdefault("sources", [])
            entry.setdefault("found_at", now)
            pending[code] = entry
            failed.append(code)
            continue
        sent[code] = {
            "message_id": message_id,
            "chat_id": chat_id,
            "sent_at": now,
            "last_checked_at": now,
            "reacted": False,
        }
        pending.pop(code, None)
        delivered.append(code)
    wa_state.save(wa_state.SENT_PATH, sent)
    wa_state.save(wa_state.PENDING_PATH, pending)
    return delivered, failed
