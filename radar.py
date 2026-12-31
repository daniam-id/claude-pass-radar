"""Claude Pass Radar: scrape public sources for fresh Claude guest-pass links."""

from __future__ import annotations

import argparse
import glob
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping

import sources
import wa_notify
from extract import Item, clean_text, code_snippet, explicitly_unavailable, extract_codes

DEFAULT_MAX_AGE_MINUTES = 30.0
DEFAULT_VERIFY_MAX_PER_SCAN = 10
DEFAULT_OVERRIDES = {"directory": 24 * 60.0, "rss": 90.0, "news_rss": 180.0}
STATE_PATH = os.environ.get("STATE_PATH", "state/seen.json")
OUT_PATH = os.environ.get("OUT_PATH", "out/findings.json")


# --------------------------------------------------------------------------- #
# State + aggregation
# --------------------------------------------------------------------------- #

def load_state(path: str = STATE_PATH) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("seen", {})
            data.setdefault("weir_last_run", 0)
            return data
    except (FileNotFoundError, ValueError, OSError):
        pass
    return {"seen": {}, "weir_last_run": 0, "last_run": None}


def save_state(state: dict[str, Any], path: str = STATE_PATH, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    retention = float(os.environ.get("SEEN_RETENTION_DAYS", "14")) * 86400
    cutoff = now - retention
    seen = state.get("seen") or {}
    state["seen"] = {
        code: meta
        for code, meta in seen.items()
        if float((meta or {}).get("detected_at_ts") or (meta or {}).get("first_seen_ts") or 0) >= cutoff
    }
    state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def base_source(source: str) -> str:
    return source.split(":", 1)[0]


def aggregate_items(
    items: list[Item],
    now: float,
    max_age_minutes: float = DEFAULT_MAX_AGE_MINUTES,
    overrides: Mapping[str, float] | None = None,
    allow_undated: bool = False,
) -> dict[str, dict[str, Any]]:
    """Turn raw items into fresh, plausible candidates keyed by referral code."""
    limits = dict(DEFAULT_OVERRIDES)
    if overrides:
        limits.update(overrides)
    candidates: dict[str, dict[str, Any]] = {}
    for item in items:
        limit_minutes = limits.get(base_source(item.source), max_age_minutes)
        ts = item.ts
        if ts is None:
            if not allow_undated:
                continue
            ts = now
        age = now - ts
        if age > limit_minutes * 60:
            continue
        if explicitly_unavailable(item.text):
            continue
        codes = extract_codes(item.text, strict=item.strict)
        if not codes:
            continue
        for code in codes:
            rec = candidates.get(code)
            if rec is None:
                candidates[code] = {
                    "code": code,
                    "ts": ts,
                    "url": item.url,
                    "sources": [item.source],
                    "author": item.author,
                    "snippet": code_snippet(item.text, code),
                }
            else:
                if ts < rec["ts"]:
                    rec["ts"] = ts
                    if item.url:
                        rec["url"] = item.url
                    rec["snippet"] = code_snippet(item.text, code)
                if item.source not in rec["sources"] and len(rec["sources"]) < 6:
                    rec["sources"].append(item.source)
    for rec in candidates.values():
        rec["ts"] = float(rec["ts"])
    return candidates


# --------------------------------------------------------------------------- #
# Optional link verification
# --------------------------------------------------------------------------- #

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
BROWSER_TIMEOUT = 30.0
OBSCURA_PATHS = ("~/.local/bin/obscura", "/opt/obscura/obscura", "~/.capy/work/obscura/obscura")
CHROME_NAMES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome")
CHROME_PATHS = ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome")
CHROME_GLOBS = (
    "~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
    "~/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
)
_BROWSER_LOCK = threading.Lock()


def _parse_status(text: str) -> str | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if data is None:
        return "invalid"
    if isinstance(data, dict):
        valid = data.get("is_valid")
        if valid is True:
            campaign = str(data.get("campaign") or "").lower()
            return "valid" if "guest_pass" in campaign else "invalid"
        if valid is False:
            return "invalid"
    return None


def _find_obscura() -> str | None:
    env_bin = os.environ.get("OBSCURA_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("obscura")
    if found:
        return found
    for candidate in OBSCURA_PATHS:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _find_chromium() -> str | None:
    env_bin = os.environ.get("CHROME_BIN", "").strip()
    if env_bin:
        return env_bin
    for name in CHROME_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for path in CHROME_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    matches: list[str] = []
    for pattern in CHROME_GLOBS:
        matches.extend(glob.glob(os.path.expanduser(pattern)))
    if matches:
        def version(path: str) -> int:
            found = re.search(r"chromium-(\d+)", path)
            return int(found.group(1)) if found else 0

        return max(matches, key=version)
    return None


def _verify_with_obscura(url: str) -> str | None:
    binary = _find_obscura()
    if not binary:
        return None
    try:
        # --stealth gets stuck on Cloudflare's "Just a moment..." page.
        with _BROWSER_LOCK:
            proc = subprocess.run(
                [binary, "fetch", url, "--dump", "original"],
                capture_output=True,
                text=True,
                timeout=BROWSER_TIMEOUT,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _parse_status(proc.stdout)


def _dom_status(dom: str) -> str | None:
    match = re.search(r"<pre[^>]*>(.*?)</pre>", dom, re.S)
    if match:
        status = _parse_status(html.unescape(match.group(1)))
        if status:
            return status
    match = re.search(r'\{[^{}]*"is_valid"[^{}]*\}', dom)
    if match:
        return _parse_status(html.unescape(match.group(0)))
    return None


def _verify_with_chromium(url: str) -> str | None:
    binary = _find_chromium()
    if not binary:
        return None
    profile = tempfile.mkdtemp(prefix="radar-chrome-")
    try:
        with _BROWSER_LOCK:
            proc = subprocess.run(
                [
                    binary,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    f"--user-data-dir={profile}",
                    f"--user-agent={BROWSER_UA}",
                    "--virtual-time-budget=20000",
                    "--dump-dom",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=BROWSER_TIMEOUT,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    if proc.returncode != 0:
        return None
    return _dom_status(proc.stdout)


def verify_code(code: str, timeout: float = 8.0) -> str:
    """Best-effort check via Anthropic's public referral status endpoint."""
    url = f"https://claude.ai/api/referral/code/{urllib.parse.quote(code)}"
    try:
        body = sources.http_get(
            url,
            timeout=timeout,
            headers={
                "Accept": "application/json",
                "Referer": "https://claude.ai/",
                "User-Agent": BROWSER_UA,
            },
        )
        status = _parse_status(body.decode("utf-8", "replace"))
        if status:
            return status
    except Exception:  # noqa: BLE001 - Cloudflare/404/etc. => try browser fallbacks
        pass
    if os.environ.get("VERIFY_BROWSER", "1") == "0":
        return "unverified"
    for fallback in (_verify_with_obscura, _verify_with_chromium):
        status = fallback(url)
        if status:
            return status
    return "unverified"


# --------------------------------------------------------------------------- #
# Notifiers
# --------------------------------------------------------------------------- #

def _status_label(status: str) -> str:
    return {
        "valid": "✅ valid (checked)",
        "invalid": "⚠️ expired / already claimed",
        "unverified": "❔ unverified (could not check)",
    }.get(status, "❔ unverified")


def _findings_markdown(findings: list[dict[str, Any]], now: float) -> str:
    lines: list[str] = []
    for f in findings:
        age_min = max(0, int((now - f["ts"]) // 60))
        lines.append(
            f"- [{f['code']}](https://claude.ai/referral/{f['code']}) — "
            f"{_status_label(f.get('status', 'unverified'))} — "
            f"source: {', '.join(f['sources'])} — {age_min}m ago"
        )
    return "\n".join(lines)


def write_step_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(markdown + "\n")
        except OSError:
            pass


def write_output(payload: dict[str, Any], path: str = OUT_PATH) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Scan command
# --------------------------------------------------------------------------- #

def _retry_after_seconds(exc: Exception) -> float | None:
    headers = getattr(exc, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        seconds = dt.timestamp() - time.time()
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def run_scan(args: argparse.Namespace) -> int:
    env = os.environ
    now = time.time()
    state = load_state()
    max_age = float(args.max_age or env.get("MAX_AGE_MINUTES") or DEFAULT_MAX_AGE_MINUTES)
    overrides = {
        "directory": float(env.get("DIRECTORY_MAX_AGE_MINUTES") or DEFAULT_OVERRIDES["directory"]),
        "rss": float(env.get("RSS_MAX_AGE_MINUTES") or DEFAULT_OVERRIDES["rss"]),
        "news_rss": float(env.get("NEWS_MAX_AGE_MINUTES") or DEFAULT_OVERRIDES["news_rss"]),
    }
    allow_undated = env.get("ALLOW_UNDATED", "0") == "1"

    only_raw = args.only or env.get("SOURCES", "")
    only = {s.strip() for s in only_raw.split(",") if s.strip()}

    weir_key = env.get("WEIR_API_KEY", "").strip()
    weir_interval = float(env.get("WEIR_MIN_INTERVAL_SECONDS") or 1800)
    weir_due = bool(weir_key) and (now - float(state.get("weir_last_run") or 0) >= weir_interval)

    selected: list[tuple[str, sources.SourceFn]] = []
    for name, fn, _override in sources.SOURCES:
        if only and name not in only:
            continue
        if name == "weir" and not weir_due:
            selected.append((name, fn))  # will be skipped via marker
            continue
        selected.append((name, fn))

    health: dict[str, dict[str, Any]] = {}
    all_items: list[Item] = []
    source_results = getattr(args, "source_results", None)

    def call(
        name: str, fn: sources.SourceFn
    ) -> tuple[str, list[Item] | None, str | None, bool, float | None]:
        if name == "weir" and weir_key and not weir_due:
            return name, None, "throttled (WEIR_MIN_INTERVAL_SECONDS)", True, None
        try:
            return name, fn(now, env), None, False, None
        except sources.SkipSource as exc:
            return name, None, f"skipped: {exc}", True, None
        except Exception as exc:  # noqa: BLE001
            return (
                name,
                None,
                f"{type(exc).__name__}: {str(exc)[:180]}",
                False,
                _retry_after_seconds(exc),
            )

    workers = int(env.get("SOURCE_WORKERS") or 8)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(call, name, fn) for name, fn in selected]
        for fut in as_completed(futures):
            name, items, err, skipped, retry_after = fut.result()
            if err:
                health[name] = {"skipped": err} if skipped else {"error": err}
                if not skipped:
                    print(f"[source] {name}: ERROR {err}")
                    if source_results is not None:
                        source_results[name] = {"ok": False, "retry_after": retry_after}
                continue
            all_items.extend(items or [])
            health[name] = {"items": len(items or [])}
            if source_results is not None:
                source_results[name] = {"ok": True}
            print(f"[source] {name}: {len(items or [])} items")

    failed = [n for n, h in health.items() if "error" in h]
    succeeded = [n for n, h in health.items() if "items" in h]
    if selected and not succeeded and failed:
        message = f"All sources failed: {', '.join(failed)}"
        print(message, file=sys.stderr)
        write_step_summary(f"## Claude Pass Radar\n\n❌ {message}")
        return 1

    candidates = aggregate_items(all_items, now, max_age, overrides, allow_undated)
    seen = state.get("seen") or {}
    fresh = [c for c in candidates.values() if c["code"] not in seen]
    fresh.sort(key=lambda c: c["ts"], reverse=True)

    verify_cap = max(0, int(env.get("VERIFY_MAX_PER_SCAN") or DEFAULT_VERIFY_MAX_PER_SCAN))
    to_verify = fresh[:verify_cap]
    if env.get("VERIFY_LINKS", "1") != "0" and to_verify:
        with ThreadPoolExecutor(max_workers=int(env.get("VERIFY_WORKERS") or 4)) as pool:
            statuses = list(pool.map(verify_code, [c["code"] for c in to_verify]))
        for cand, status in zip(to_verify, statuses):
            cand["status"] = status
    else:
        for cand in fresh:
            cand.setdefault("status", "unverified")

    # Valid links first, then newest first.
    fresh.sort(key=lambda c: (0 if c.get("status") == "valid" else 1, -c["ts"]))

    payload_findings = [
        {
            "code": c["code"],
            "url": f"https://claude.ai/referral/{c['code']}",
            "status": c.get("status", "unverified"),
            "sources": c["sources"],
            "first_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(c["ts"])),
            "age_minutes": round(max(0.0, (now - c["ts"]) / 60), 1),
            "permalink": c.get("url") or "",
            "snippet": clean_text(c.get("snippet") or ""),
        }
        for c in fresh
    ]

    print(f"[radar] items={len(all_items)} candidates={len(candidates)} fresh={len(fresh)}")
    for f in payload_findings:
        print(f"  {f['url']} [{f['status']}] {', '.join(f['sources'])}")

    summary_lines = [
        "## Claude Pass Radar",
        "",
        f"- Sources succeeded: {len(succeeded)}; failed: {len(failed)}",
        f"- Fresh candidates: {len(fresh)}",
    ]
    if failed:
        summary_lines.append(f"- Failed sources: {', '.join(failed)}")
    if payload_findings:
        summary_lines += ["", "### New findings", _findings_markdown(fresh, now)]
    summary = "\n".join(summary_lines)
    write_step_summary(summary)

    payload = {
        "scanned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "sources": health,
        "findings": payload_findings,
    }
    write_output(payload)

    if args.dry_run:
        print("[radar] dry run: no notifications, no state changes")
        return 0

    delivered = True
    if payload_findings:
        if env.get("WAHA_URL", "").strip():
            valid_codes = [c["code"] for c in fresh if c.get("status") == "valid"]
            if valid_codes:
                try:
                    sent, failed = wa_notify.send_fresh(valid_codes, now)
                except Exception as exc:  # noqa: BLE001
                    print(f"[radar] delivery failed: {exc}", file=sys.stderr)
                    delivered = False
                else:
                    print(f"[radar] sent {len(sent)} link(s) to WhatsApp; {len(failed)} failed")
                    if failed:
                        delivered = False
        else:
            print("[radar] no notifier configured; findings printed to stdout/summary only")

    if delivered:
        seen_map = state.setdefault("seen", {})
        for c in fresh:
            if c.get("status") not in ("valid", "invalid"):
                continue
            seen_map[c["code"]] = {
                "first_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(c["ts"])),
                "first_seen_ts": c["ts"],
                "detected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "detected_at_ts": now,
                "source": c["sources"][0] if c["sources"] else "",
                "url": c.get("url") or "",
            }
        if weir_key and health.get("weir", {}).get("items") is not None:
            state["weir_last_run"] = now
        save_state(state, now=now)
    return 0 if delivered else 1


def list_sources() -> int:
    for name, fn, override in sources.SOURCES:
        extra = f" (max_age override: {override}m)" if override else ""
        print(f"{name:14s} {fn.__name__}{extra}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape public sources for Claude guest-pass referral links.")
    sub = parser.add_subparsers(dest="cmd")
    scan = sub.add_parser("scan", help="run one scan")
    scan.add_argument("--dry-run", action="store_true", help="print findings without notifying or saving state")
    scan.add_argument("--max-age", type=float, help="freshness window in minutes")
    scan.add_argument("--only", help="comma-separated source names")
    sub.add_parser("sources", help="list source names")
    args = parser.parse_args(argv)
    if args.cmd == "sources":
        return list_sources()
    if args.cmd is None:
        args = argparse.Namespace(cmd="scan", dry_run=False, max_age=None, only=None)
    return run_scan(args)


if __name__ == "__main__":
    raise SystemExit(main())
