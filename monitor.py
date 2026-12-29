"""Web monitor for the Claude Pass Drop loop (stdlib only)."""

from __future__ import annotations

import base64
import calendar
import hmac
import json
import os
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import run_loop
import sources

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(HERE, "monitor.html")
SERVICE_NAME = "claude-pass-wa"
REFERRAL_URL = "https://claude.ai/referral/{}"
DEFAULT_PORT = 3002


def _load_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _parse_systemd_ts(value: str | None) -> int | None:
    if not value or value == "n/a":
        return None
    try:
        parsed = time.strptime(value, "%a %Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        try:
            parsed = time.strptime(value, "%a %Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        return int(time.mktime(parsed))
    if value.endswith(("UTC", "GMT")):
        return int(calendar.timegm(parsed))
    return int(time.mktime(parsed))


def fetch_service() -> dict:
    empty = {"active": False, "state": "unknown", "sub_state": None, "since": None, "pid": None}
    try:
        proc = subprocess.run(
            [
                "systemctl",
                "show",
                SERVICE_NAME,
                "-p",
                "ActiveState,SubState,ActiveEnterTimestamp,MainPID",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return empty
    if proc.returncode != 0:
        return empty
    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()
    state = props.get("ActiveState") or "unknown"
    pid_raw = props.get("MainPID") or ""
    pid = int(pid_raw) if pid_raw.isdigit() and int(pid_raw) > 0 else None
    return {
        "active": state == "active",
        "state": state,
        "sub_state": props.get("SubState") or None,
        "since": _parse_systemd_ts(props.get("ActiveEnterTimestamp")),
        "pid": pid,
    }


def fetch_waha() -> dict:
    url = os.environ.get("WAHA_URL", "").strip().rstrip("/")
    api_key = os.environ.get("WAHA_API_KEY", "").strip()
    session = os.environ.get("WAHA_SESSION", "").strip() or "default"
    if not url or not api_key:
        return {"status": "unreachable", "me": None, "error": "WAHA_URL/WAHA_API_KEY belum di-set"}
    try:
        body = sources.http_get(
            f"{url}/api/sessions/{session}",
            headers={"X-Api-Key": api_key},
            timeout=3,
            retries=0,
        )
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001 - network/HTTP errors vary
        return {"status": "unreachable", "me": None, "error": str(exc)}
    if not isinstance(data, dict):
        return {"status": "unreachable", "me": None, "error": "respons WAHA bukan objek JSON"}
    return {"status": data.get("status") or "unknown", "me": data.get("me")}


def fetch_logs() -> list[str]:
    try:
        proc = subprocess.run(
            ["journalctl", "-u", SERVICE_NAME, "-n", "40", "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return proc.stdout.splitlines()[-40:]


def build_status(
    now: float | None = None,
    state_dir: str | None = None,
    out_path: str | None = None,
    waha=None,
    service=None,
    logs=None,
) -> dict:
    now = time.time() if now is None else float(now)
    state_dir = state_dir if state_dir is not None else (os.environ.get("STATE_DIR", "").strip() or "state")
    out_path = out_path if out_path is not None else (os.environ.get("OUT_PATH", "").strip() or "out/findings.json")

    sent_raw = _load_json(os.path.join(state_dir, "sent.json"))
    pending_raw = _load_json(os.path.join(state_dir, "pending.json"))
    loop_raw = _load_json(os.path.join(state_dir, "loop.json"))
    seen_raw = _load_json(os.path.join(state_dir, "seen.json"))
    findings_raw = _load_json(out_path)

    sent = []
    for code, entry in sent_raw.items():
        if not isinstance(entry, dict):
            continue
        sent.append(
            {
                "code": code,
                "url": REFERRAL_URL.format(code),
                "message_id": entry.get("message_id"),
                "chat_id": entry.get("chat_id"),
                "sent_at": _num(entry.get("sent_at")),
                "last_checked_at": _num(entry.get("last_checked_at")),
                "reacted": bool(entry.get("reacted")),
                "died_at": _num(entry.get("died_at")),
            }
        )
    sent.sort(key=lambda item: item["sent_at"] or 0, reverse=True)
    dead = sum(1 for item in sent if item["reacted"] or item["died_at"] is not None)

    pending = []
    for code, entry in pending_raw.items():
        if not isinstance(entry, dict):
            continue
        found_at = _num(entry.get("found_at"))
        srcs = entry.get("sources")
        pending.append(
            {
                "code": code,
                "url": entry.get("url") or REFERRAL_URL.format(code),
                "sources": srcs if isinstance(srcs, list) else [],
                "found_at": found_at,
                "age_seconds": int(max(0.0, now - found_at)) if found_at is not None else None,
            }
        )
    pending.sort(key=lambda item: item["found_at"] or 0)

    last_run_raw = loop_raw.get("last_run")
    last_run: dict[str, float] = {}
    if isinstance(last_run_raw, dict):
        for name, ts in last_run_raw.items():
            value = _num(ts)
            if value is not None:
                last_run[str(name)] = value

    scan_interval = _env_float("SCAN_INTERVAL_SECONDS", 60.0)
    slow_interval = _env_float("SLOW_SOURCE_INTERVAL_SECONDS", 300.0)
    due_in: dict[str, int] = {}
    for name, _fn, _override in sources.SOURCES:
        if name in run_loop.SOURCE_DEFAULT_INTERVALS:
            interval = run_loop.SOURCE_DEFAULT_INTERVALS[name]
        elif name in run_loop.SLOW_SOURCES:
            interval = slow_interval
        else:
            interval = scan_interval
        last = last_run.get(name)
        due_in[name] = 0 if last is None else int(max(0.0, interval - (now - last)))

    seen_map = seen_raw.get("seen")
    seen_count = len(seen_map) if isinstance(seen_map, dict) else 0

    last_scan = None
    if findings_raw:
        scan_sources = findings_raw.get("sources")
        last_scan = {
            "scanned_at": findings_raw.get("scanned_at"),
            "sources": scan_sources if isinstance(scan_sources, dict) else {},
        }

    try:
        svc = dict((service or fetch_service)())
    except Exception:  # noqa: BLE001 - monitor must never crash
        svc = {"active": False, "state": "unknown", "sub_state": None, "since": None, "pid": None}
    svc.setdefault("active", False)
    svc.setdefault("state", "unknown")
    svc.setdefault("sub_state", None)
    svc.setdefault("since", None)
    svc.setdefault("pid", None)
    since = _num(svc.get("since"))
    if svc.get("active") and since is not None:
        svc["uptime_seconds"] = int(max(0.0, now - since))
    else:
        svc["uptime_seconds"] = None

    try:
        waha_data = dict((waha or fetch_waha)())
    except Exception as exc:  # noqa: BLE001 - WAHA failure must not break the page
        waha_data = {"status": "unreachable", "me": None, "error": str(exc)}
    waha_data.setdefault("status", "unknown")
    waha_data.setdefault("me", None)

    try:
        log_lines = [str(line) for line in (logs or fetch_logs)()]
    except Exception:  # noqa: BLE001
        log_lines = []

    return {
        "now": now,
        "service": svc,
        "waha": waha_data,
        "loop": {"last_run": last_run, "due_in": due_in},
        "sent": sent,
        "counts": {
            "total": len(sent),
            "alive": len(sent) - dead,
            "dead": dead,
            "pending": len(pending),
        },
        "pending": pending,
        "seen_count": seen_count,
        "last_scan": last_scan,
        "logs": log_lines,
    }


def _authorized(headers) -> bool:
    user = os.environ.get("MONITOR_USER", "")
    password = os.environ.get("MONITOR_PASSWORD", "")
    if not user or not password:
        return True
    header = headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(decoded, f"{user}:{password}")


class MonitorHandler(BaseHTTPRequestHandler):
    server_version = "ClaudePassMonitor/1.0"

    def _send(self, code: int, content_type: str, body: bytes, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlsplit(self.path).path
        if path == "/healthz":
            self._send(200, "text/plain; charset=utf-8", b"ok")
            return
        if not _authorized(self.headers):
            self._send(
                401,
                "text/plain; charset=utf-8",
                b"Unauthorized",
                {"WWW-Authenticate": 'Basic realm="Claude Pass Monitor"'},
            )
            return
        if path == "/":
            try:
                with open(HTML_PATH, "r", encoding="utf-8") as fh:
                    body = fh.read().encode("utf-8")
            except OSError as exc:
                self._send(500, "text/plain; charset=utf-8", f"monitor.html tidak bisa dibaca: {exc}".encode("utf-8"))
                return
            self._send(200, "text/html; charset=utf-8", body)
        elif path == "/api/status":
            body = json.dumps(build_status(), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not found")


def main() -> None:
    try:
        port = int(os.environ.get("MONITOR_PORT") or DEFAULT_PORT)
    except ValueError:
        port = DEFAULT_PORT
    server = ThreadingHTTPServer(("127.0.0.1", port), MonitorHandler)
    print(f"[monitor] listening on http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
