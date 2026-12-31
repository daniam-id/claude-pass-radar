"""Loop runner: drain pending sends, scan due sources, recheck sent links."""

from __future__ import annotations

import argparse
import logging
import math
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
SLOW_SOURCES = {"github", "github_code", "discourse", "static_pages", "parrainage", "weir", "reddit_oauth", "searx", "webz", "treg"}
# Treg free tier: 30 web-search calls/day, 200 social calls/day shared, 350 total/day,
# 50/hour. 4 calls/run every 3600s = 24 runs/day (96 calls, ~4/hour), under every limit.
# Override with SOURCE_INTERVAL_SECONDS=treg=<seconds>.
# Parrainage is a cheap static listing page; 900s keeps it fresh without hammering it.
SOURCE_DEFAULT_INTERVALS = {"treg": 3600.0, "parrainage": 900.0}
PENDING_MAX_AGE_SECONDS = 30 * 60
BACKOFF_BASE_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 10 * 60.0


def _update_backoff(backoff: dict, results: dict, now: float) -> None:
    for name, result in results.items():
        if result.get("ok"):
            backoff.pop(name, None)
            continue
        if result.get("ok") is not False:
            continue
        failures = min(int((backoff.get(name) or {}).get("failures") or 0) + 1, 16)
        delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (failures - 1))
        retry_after = result.get("retry_after")
        if retry_after and float(retry_after) > delay:
            delay = float(retry_after)
        backoff[name] = {"failures": failures, "until": now + delay}


def _source_intervals() -> dict[str, float]:
    known = {name for name, _fn, _override in sources.SOURCES}
    overrides: dict[str, float] = {}
    for entry in os.environ.get("SOURCE_INTERVAL_SECONDS", "").split(","):
        name, sep, value = entry.partition("=")
        name = name.strip()
        if not sep or name not in known:
            continue
        try:
            seconds = float(value.strip())
        except ValueError:
            continue
        if math.isfinite(seconds) and seconds > 0:
            overrides[name] = seconds
    return overrides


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
    raw_backoff = loop_state.get("source_backoff")
    backoff = raw_backoff if isinstance(raw_backoff, dict) else {}
    scan_interval = float(os.environ.get("SCAN_INTERVAL_SECONDS") or 60)
    slow_interval = float(os.environ.get("SLOW_SOURCE_INTERVAL_SECONDS") or 300)
    disabled = {
        name.strip()
        for name in os.environ.get("DISABLED_SOURCES", "").split(",")
        if name.strip()
    }
    overrides = _source_intervals()
    due = []
    for name, _fn, _override in sources.SOURCES:
        if name in disabled:
            continue
        entry = backoff.get(name)
        if isinstance(entry, dict) and now < float(entry.get("until") or 0):
            continue
        last = float(last_run.get(name) or 0)
        if name in overrides:
            interval = overrides[name]
        elif name in SOURCE_DEFAULT_INTERVALS:
            interval = SOURCE_DEFAULT_INTERVALS[name]
        elif name in SLOW_SOURCES:
            interval = slow_interval
        else:
            interval = scan_interval
        if now - last >= interval:
            due.append(name)
    if due:
        results: dict[str, dict] = {}
        radar.run_scan(
            argparse.Namespace(
                dry_run=False,
                only=",".join(due),
                max_age=None,
                source_results=results,
            )
        )
        for name in due:
            last_run[name] = now
        _update_backoff(backoff, results, now)
        loop_state["last_run"] = last_run
        if backoff:
            loop_state["source_backoff"] = backoff
        else:
            loop_state.pop("source_backoff", None)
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
    sleep_for = min([interval, *_source_intervals().values()])
    while True:
        try:
            tick(time.time())
        except Exception as exc:  # noqa: BLE001 - keep loop alive
            print(f"[loop] tick failed: {exc}", file=sys.stderr)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
