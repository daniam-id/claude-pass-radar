"""Loop runner: drain pending sends, scan due sources, recheck sent links."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time

import radar
import sources
import wa
import wa_message
import wa_recheck
import wa_state

logger = logging.getLogger(__name__)

LOOP_PATH = "state/loop.json"
SLOW_SOURCES = {"github", "weir", "reddit_oauth", "searx"}
PENDING_MAX_AGE_SECONDS = 30 * 60


def tick(now: float) -> None:
    pending = wa_state.load(wa_state.PENDING_PATH)
    sent = wa_state.load(wa_state.SENT_PATH)
    for code in list(pending):
        entry = pending[code]
        found_at = float(entry.get("found_at") or 0)
        if now - found_at > PENDING_MAX_AGE_SECONDS:
            del pending[code]
            continue
        if code in sent:
            del pending[code]
            continue
        try:
            status = radar.verify_code(code)
        except Exception as exc:  # noqa: BLE001 - treat as unverified
            logger.warning("run_loop: verify failed for %s: %s", code, exc)
            status = "unverified"
        if status == "invalid":
            del pending[code]
            continue
        if status != "valid":
            continue
        try:
            message_id = wa.send_text(wa_message.format_pass(code, now))
        except Exception as exc:  # noqa: BLE001 - keep pending for retry
            logger.warning("run_loop: send failed for %s: %s", code, exc)
            continue
        sent[code] = {
            "message_id": message_id,
            "chat_id": os.environ.get("WAHA_GROUP_ID", "").strip(),
            "sent_at": now,
            "last_checked_at": now,
            "reacted": False,
        }
        del pending[code]
    wa_state.save(wa_state.PENDING_PATH, pending)
    wa_state.save(wa_state.SENT_PATH, sent)

    loop_state = wa_state.load(LOOP_PATH)
    last_run = loop_state.get("last_run") or {}
    slow_interval = float(os.environ.get("SLOW_SOURCE_INTERVAL_SECONDS") or 300)
    disabled = {
        name.strip()
        for name in os.environ.get("DISABLED_SOURCES", "").split(",")
        if name.strip()
    }
    due = [
        name
        for name, _fn, _override in sources.SOURCES
        if name not in disabled
        and (name not in SLOW_SOURCES or now - float(last_run.get(name) or 0) >= slow_interval)
    ]
    if due:
        radar.run_scan(argparse.Namespace(dry_run=False, only=",".join(due), max_age=None))
        for name in due:
            last_run[name] = now
        loop_state["last_run"] = last_run
        wa_state.save(LOOP_PATH, loop_state)

    sent = wa_state.load(wa_state.SENT_PATH)
    wa_recheck.recheck(now, sent)
    wa_state.save(wa_state.SENT_PATH, sent)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    interval = float(os.environ.get("SCAN_INTERVAL_SECONDS") or 60)
    while True:
        try:
            tick(time.time())
        except Exception as exc:  # noqa: BLE001 - keep loop alive
            print(f"[loop] tick failed: {exc}", file=sys.stderr)
        time.sleep(interval)


if __name__ == "__main__":
    main()
