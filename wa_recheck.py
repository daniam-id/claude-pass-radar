"""Recheck sent links and react 🔴 when they die."""

from __future__ import annotations

import logging
import os

import radar
import wa

logger = logging.getLogger(__name__)

MAX_AGE_SECONDS = 7 * 86400


def _recheck_interval() -> float:
    return float(os.environ.get("RECHECK_INTERVAL_SECONDS") or 300)


def recheck(now: float, sent: dict, verify=radar.verify_code, react=wa.add_reaction) -> dict:
    interval = _recheck_interval()
    for code in list(sent):
        entry = sent[code]
        sent_at = float(entry.get("sent_at") or 0)
        if now - sent_at > MAX_AGE_SECONDS:
            del sent[code]
            continue
        if entry.get("reacted"):
            continue
        last_checked = float(entry.get("last_checked_at") or 0)
        if now - last_checked < interval:
            continue
        try:
            status = verify(code)
        except Exception as exc:  # noqa: BLE001 - treat as unverified
            logger.warning("wa_recheck: verify failed for %s: %s", code, exc)
            status = "unverified"
        if status == "invalid":
            message_id = entry.get("message_id")
            if not message_id:
                logger.warning("wa_recheck: missing message_id for %s; skipping react", code)
                entry["reacted"] = True
                entry["last_checked_at"] = now
                continue
            try:
                react(message_id)
            except Exception as exc:  # noqa: BLE001 - retry later
                logger.warning("wa_recheck: react failed for %s: %s", code, exc)
            else:
                entry["reacted"] = True
                entry["died_at"] = now
            entry["last_checked_at"] = now
        else:
            entry["last_checked_at"] = now
    return sent
