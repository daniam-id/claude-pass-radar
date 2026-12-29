"""Offline unit tests for the web monitor."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

import monitor
import sources

NOW = 1798100520.0  # 2026-12-24 15:22 WIB


def _write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        if isinstance(data, str):
            fh.write(data)
        else:
            json.dump(data, fh)


def _waha_ok() -> dict:
    return {"status": "WORKING", "me": {"id": "628@c.us", "pushName": "Bot"}}


def _service_ok() -> dict:
    return {
        "active": True,
        "state": "active",
        "sub_state": "running",
        "since": NOW - 3600,
        "pid": 4321,
    }


class BuildStatusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = os.path.join(self._tmp.name, "state")
        self.out_path = os.path.join(self._tmp.name, "out", "findings.json")
        env = patch.dict(
            os.environ,
            {"SCAN_INTERVAL_SECONDS": "60", "SLOW_SOURCE_INTERVAL_SECONDS": "300"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _status(self, **overrides):
        kwargs = {
            "now": NOW,
            "state_dir": self.state_dir,
            "out_path": self.out_path,
            "waha": _waha_ok,
            "service": _service_ok,
            "logs": lambda: ["log satu", "log dua"],
        }
        kwargs.update(overrides)
        return monitor.build_status(**kwargs)

    def test_missing_files_return_empty_values(self):
        status = self._status()
        self.assertEqual(status["now"], NOW)
        self.assertEqual(status["sent"], [])
        self.assertEqual(status["pending"], [])
        self.assertEqual(status["counts"], {"total": 0, "alive": 0, "dead": 0, "pending": 0})
        self.assertEqual(status["seen_count"], 0)
        self.assertIsNone(status["last_scan"])
        self.assertEqual(status["loop"]["last_run"], {})
        self.assertEqual(len(status["loop"]["due_in"]), len(sources.SOURCES))
        self.assertTrue(all(value == 0 for value in status["loop"]["due_in"].values()))
        self.assertEqual(status["logs"], ["log satu", "log dua"])
        self.assertEqual(status["waha"]["status"], "WORKING")
        self.assertEqual(status["service"]["uptime_seconds"], 3600)

    def test_treg_due_in_uses_3600_second_default(self):
        _write(os.path.join(self.state_dir, "loop.json"), {"last_run": {"treg": NOW - 100}})
        status = self._status()
        self.assertEqual(status["loop"]["due_in"]["treg"], 3500)

    def test_corrupt_files_return_empty_values(self):
        _write(os.path.join(self.state_dir, "sent.json"), "{not json")
        _write(os.path.join(self.state_dir, "pending.json"), "[1, 2, 3]")
        _write(os.path.join(self.state_dir, "loop.json"), "not json")
        _write(os.path.join(self.state_dir, "seen.json"), "[]")
        _write(self.out_path, "{oops")
        status = self._status()
        self.assertEqual(status["sent"], [])
        self.assertEqual(status["pending"], [])
        self.assertEqual(status["counts"], {"total": 0, "alive": 0, "dead": 0, "pending": 0})
        self.assertEqual(status["seen_count"], 0)
        self.assertIsNone(status["last_scan"])
        self.assertEqual(status["loop"]["last_run"], {})

    def test_valid_state_files(self):
        _write(
            os.path.join(self.state_dir, "sent.json"),
            {
                "OldCode111": {
                    "message_id": "m-old",
                    "chat_id": "g@g.us",
                    "sent_at": NOW - 7200,
                    "last_checked_at": NOW - 300,
                    "reacted": True,
                    "died_at": NOW - 600,
                },
                "NewCode222": {
                    "message_id": "m-new",
                    "chat_id": "g@g.us",
                    "sent_at": NOW - 60,
                    "last_checked_at": NOW - 30,
                    "reacted": False,
                },
                "MidCode333": {
                    "message_id": "m-mid",
                    "chat_id": "g@g.us",
                    "sent_at": NOW - 3600,
                    "last_checked_at": NOW - 100,
                    "reacted": True,
                },
                "Broken": "not a dict",
            },
        )
        _write(
            os.path.join(self.state_dir, "pending.json"),
            {
                "PendA": {
                    "url": "https://claude.ai/referral/PendA?s=ios",
                    "sources": ["hackernews", "rss"],
                    "found_at": NOW - 120,
                },
                "PendB": {
                    "url": "https://claude.ai/referral/PendB",
                    "sources": ["github"],
                    "found_at": NOW - 30,
                },
            },
        )
        _write(
            os.path.join(self.state_dir, "loop.json"),
            {"last_run": {"hackernews": NOW - 30, "github": NOW - 100, "weir": NOW - 400}},
        )
        _write(
            os.path.join(self.state_dir, "seen.json"),
            {"seen": {"a": {}, "b": {}, "c": {}}, "last_run": "2026-12-26T13:21:19Z"},
        )
        _write(
            self.out_path,
            {
                "scanned_at": "2026-12-26T13:21:19Z",
                "sources": {"hackernews": {"items": 3}, "reddit_arctic": {"error": "boom"}},
                "findings": [],
            },
        )

        status = self._status()

        self.assertEqual([item["code"] for item in status["sent"]], ["NewCode222", "MidCode333", "OldCode111"])
        newest = status["sent"][0]
        self.assertEqual(newest["url"], "https://claude.ai/referral/NewCode222")
        self.assertEqual(newest["message_id"], "m-new")
        self.assertEqual(newest["chat_id"], "g@g.us")
        self.assertEqual(newest["sent_at"], NOW - 60)
        self.assertEqual(newest["last_checked_at"], NOW - 30)
        self.assertFalse(newest["reacted"])
        self.assertIsNone(newest["died_at"])
        self.assertEqual(status["sent"][2]["died_at"], NOW - 600)
        self.assertEqual(status["counts"], {"total": 3, "alive": 1, "dead": 2, "pending": 2})

        self.assertEqual([item["code"] for item in status["pending"]], ["PendA", "PendB"])
        self.assertEqual(status["pending"][0]["url"], "https://claude.ai/referral/PendA?s=ios")
        self.assertEqual(status["pending"][0]["sources"], ["hackernews", "rss"])
        self.assertEqual(status["pending"][0]["age_seconds"], 120)
        self.assertEqual(status["pending"][1]["age_seconds"], 30)

        self.assertEqual(status["seen_count"], 3)
        self.assertEqual(
            status["last_scan"],
            {
                "scanned_at": "2026-12-26T13:21:19Z",
                "sources": {"hackernews": {"items": 3}, "reddit_arctic": {"error": "boom"}},
            },
        )

        loop = status["loop"]
        self.assertEqual(loop["last_run"]["hackernews"], NOW - 30)
        self.assertEqual(loop["due_in"]["hackernews"], 30)
        self.assertEqual(loop["due_in"]["github"], 200)
        self.assertEqual(loop["due_in"]["weir"], 0)
        self.assertEqual(loop["due_in"]["bluesky"], 0)

    def test_waha_exception_becomes_unreachable(self):
        def boom():
            raise RuntimeError("koneksi ditolak")

        status = self._status(waha=boom)
        self.assertEqual(status["waha"]["status"], "unreachable")
        self.assertIsNone(status["waha"]["me"])
        self.assertIn("koneksi ditolak", status["waha"]["error"])

    def test_waha_unreachable_dict_preserved(self):
        status = self._status(waha=lambda: {"status": "unreachable", "me": None, "error": "timeout"})
        self.assertEqual(status["waha"], {"status": "unreachable", "me": None, "error": "timeout"})

    def test_service_exception_becomes_unknown(self):
        def boom():
            raise OSError("systemctl hilang")

        status = self._status(service=boom)
        self.assertFalse(status["service"]["active"])
        self.assertEqual(status["service"]["state"], "unknown")
        self.assertIsNone(status["service"]["uptime_seconds"])

    def test_logs_exception_becomes_empty(self):
        def boom():
            raise OSError("journalctl hilang")

        self.assertEqual(self._status(logs=boom)["logs"], [])

    def test_env_overrides_state_dir_and_out_path(self):
        alt_state = os.path.join(self._tmp.name, "alt-state")
        alt_out = os.path.join(self._tmp.name, "alt-out", "findings.json")
        _write(
            os.path.join(alt_state, "sent.json"),
            {"EnvCode123": {"message_id": "m-env", "sent_at": NOW - 10, "reacted": False}},
        )
        _write(alt_out, {"scanned_at": "2026-12-26T14:00:00Z", "sources": {}})
        with patch.dict(os.environ, {"STATE_DIR": alt_state, "OUT_PATH": alt_out}, clear=False):
            status = monitor.build_status(
                now=NOW,
                waha=_waha_ok,
                service=_service_ok,
                logs=lambda: [],
            )
        self.assertEqual([item["code"] for item in status["sent"]], ["EnvCode123"])
        self.assertEqual(status["last_scan"]["scanned_at"], "2026-12-26T14:00:00Z")

    def test_pending_missing_found_at_has_null_age(self):
        _write(os.path.join(self.state_dir, "pending.json"), {"NoDate": {"url": "u", "sources": []}})
        status = self._status()
        self.assertEqual(status["pending"][0]["age_seconds"], None)
        self.assertEqual(status["pending"][0]["url"], "u")


class FetchTests(unittest.TestCase):
    def test_fetch_waha_success(self):
        body = json.dumps({"status": "WORKING", "me": {"id": "1@c.us", "pushName": "Bot"}}).encode()
        with patch.dict(
            os.environ,
            {"WAHA_URL": "http://waha.local/", "WAHA_API_KEY": "secret", "WAHA_SESSION": "default"},
            clear=False,
        ), patch.object(sources, "http_get", return_value=body) as http_get:
            result = monitor.fetch_waha()
        self.assertEqual(result, {"status": "WORKING", "me": {"id": "1@c.us", "pushName": "Bot"}})
        http_get.assert_called_once_with(
            "http://waha.local/api/sessions/default",
            headers={"X-Api-Key": "secret"},
            timeout=3,
            retries=0,
        )

    def test_fetch_waha_http_error(self):
        with patch.dict(
            os.environ,
            {"WAHA_URL": "http://waha.local", "WAHA_API_KEY": "secret", "WAHA_SESSION": "default"},
            clear=False,
        ), patch.object(sources, "http_get", side_effect=RuntimeError("HTTP Error 500")):
            result = monitor.fetch_waha()
        self.assertEqual(result["status"], "unreachable")
        self.assertIsNone(result["me"])
        self.assertIn("HTTP Error 500", result["error"])

    def test_fetch_waha_missing_env(self):
        with patch.dict(os.environ, {"WAHA_URL": "", "WAHA_API_KEY": ""}, clear=False):
            result = monitor.fetch_waha()
        self.assertEqual(result["status"], "unreachable")
        self.assertIn("WAHA_URL", result["error"])

    def test_fetch_waha_invalid_json(self):
        with patch.dict(
            os.environ,
            {"WAHA_URL": "http://waha.local", "WAHA_API_KEY": "secret", "WAHA_SESSION": "default"},
            clear=False,
        ), patch.object(sources, "http_get", return_value=b"not json"):
            result = monitor.fetch_waha()
        self.assertEqual(result["status"], "unreachable")

    def test_fetch_service_parses_systemctl(self):
        proc = Mock(
            returncode=0,
            stdout=(
                "ActiveState=active\n"
                "SubState=running\n"
                "ActiveEnterTimestamp=Sat 2026-12-26 13:04:25 UTC\n"
                "MainPID=4321\n"
            ),
            stderr="",
        )
        with patch.object(monitor.subprocess, "run", return_value=proc) as run:
            result = monitor.fetch_service()
        self.assertEqual(
            result,
            {
                "active": True,
                "state": "active",
                "sub_state": "running",
                "since": 1798290265,
                "pid": 4321,
            },
        )
        self.assertEqual(
            run.call_args.args[0],
            ["systemctl", "show", "claude-pass-wa", "-p", "ActiveState,SubState,ActiveEnterTimestamp,MainPID"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 3)

    def test_fetch_service_inactive(self):
        proc = Mock(
            returncode=0,
            stdout="ActiveState=inactive\nSubState=dead\nActiveEnterTimestamp=n/a\nMainPID=0\n",
            stderr="",
        )
        with patch.object(monitor.subprocess, "run", return_value=proc):
            result = monitor.fetch_service()
        self.assertFalse(result["active"])
        self.assertEqual(result["state"], "inactive")
        self.assertIsNone(result["since"])
        self.assertIsNone(result["pid"])

    def test_fetch_service_failure(self):
        with patch.object(monitor.subprocess, "run", side_effect=FileNotFoundError("systemctl")):
            result = monitor.fetch_service()
        self.assertFalse(result["active"])
        self.assertEqual(result["state"], "unknown")

    def test_fetch_logs_returns_lines(self):
        proc = Mock(returncode=0, stdout="baris satu\nbaris dua\n", stderr="")
        with patch.object(monitor.subprocess, "run", return_value=proc) as run:
            result = monitor.fetch_logs()
        self.assertEqual(result, ["baris satu", "baris dua"])
        self.assertEqual(
            run.call_args.args[0],
            ["journalctl", "-u", "claude-pass-wa", "-n", "40", "--no-pager", "-o", "cat"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 3)

    def test_fetch_logs_timeout_returns_empty(self):
        with patch.object(
            monitor.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd="journalctl", timeout=3),
        ):
            self.assertEqual(monitor.fetch_logs(), [])

    def test_fetch_logs_nonzero_returns_empty(self):
        proc = Mock(returncode=1, stdout="", stderr="no journal")
        with patch.object(monitor.subprocess, "run", return_value=proc):
            self.assertEqual(monitor.fetch_logs(), [])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = os.path.join(self._tmp.name, "state")
        self.out_path = os.path.join(self._tmp.name, "out", "findings.json")
        _write(
            os.path.join(self.state_dir, "sent.json"),
            {"HttpCode123": {"message_id": "m-http", "sent_at": time.time() - 60, "reacted": False}},
        )
        _write(
            os.path.join(self.state_dir, "pending.json"),
            {"PendHttp123": {"url": "https://claude.ai/referral/PendHttp123", "sources": ["rss"], "found_at": time.time() - 120}},
        )
        _write(os.path.join(self.state_dir, "loop.json"), {"last_run": {"hackernews": time.time() - 10}})
        _write(os.path.join(self.state_dir, "seen.json"), {"seen": {"a": {}, "b": {}}})
        _write(self.out_path, {"scanned_at": "2026-12-26T13:21:19Z", "sources": {"rss": {"items": 5}}})

        self._env = patch.dict(
            os.environ,
            {
                "STATE_DIR": self.state_dir,
                "OUT_PATH": self.out_path,
                "SCAN_INTERVAL_SECONDS": "60",
                "SLOW_SOURCE_INTERVAL_SECONDS": "300",
                "MONITOR_USER": "",
                "MONITOR_PASSWORD": "",
            },
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)

        self._patches = [
            patch.object(monitor, "fetch_waha", return_value=_waha_ok()),
            patch.object(monitor, "fetch_service", return_value=_service_ok()),
            patch.object(monitor, "fetch_logs", return_value=["log a", "log b"]),
            patch.object(monitor.MonitorHandler, "log_message", lambda *args, **kwargs: None),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        self.server = monitor.ThreadingHTTPServer(("127.0.0.1", 0), monitor.MonitorHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers), exc.read()
            finally:
                exc.close()

    def test_healthz(self):
        status, headers, body = self._get("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"ok")
        self.assertTrue(headers["Content-Type"].startswith("text/plain"))

    def test_api_status(self):
        status, headers, body = self._get("/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        data = json.loads(body)
        for key in ("now", "service", "waha", "loop", "sent", "counts", "pending", "seen_count", "last_scan", "logs"):
            self.assertIn(key, data)
        self.assertEqual(data["waha"]["status"], "WORKING")
        self.assertTrue(data["service"]["active"])
        self.assertGreater(data["service"]["uptime_seconds"], 3500)
        self.assertEqual([item["code"] for item in data["sent"]], ["HttpCode123"])
        self.assertEqual(data["counts"], {"total": 1, "alive": 1, "dead": 0, "pending": 1})
        self.assertEqual(data["pending"][0]["code"], "PendHttp123")
        self.assertGreaterEqual(data["pending"][0]["age_seconds"], 115)
        self.assertEqual(data["seen_count"], 2)
        self.assertEqual(data["last_scan"]["scanned_at"], "2026-12-26T13:21:19Z")
        self.assertEqual(data["logs"], ["log a", "log b"])
        last_run = data["loop"]["last_run"]["hackernews"]
        expected_due = int(max(0.0, 60 - (data["now"] - last_run)))
        self.assertEqual(data["loop"]["due_in"]["hackernews"], expected_due)

    def test_index_html(self):
        status, headers, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        text = body.decode("utf-8")
        self.assertIn("Claude Pass Drop", text)
        self.assertIn("/api/status", text)
        self.assertNotIn("<script src", text)
        self.assertNotIn("<link", text)
        self.assertNotIn("@import", text)

    def test_unknown_path_returns_404(self):
        status, _headers, _body = self._get("/tidak-ada")
        self.assertEqual(status, 404)

    def test_basic_auth(self):
        with patch.dict(os.environ, {"MONITOR_USER": "admin", "MONITOR_PASSWORD": "rahasia"}, clear=False):
            status, headers, _body = self._get("/api/status")
            self.assertEqual(status, 401)
            self.assertIn("Basic", headers.get("WWW-Authenticate", ""))

            wrong = "Basic " + base64.b64encode(b"admin:salah").decode()
            status, _headers, _body = self._get("/api/status", {"Authorization": wrong})
            self.assertEqual(status, 401)

            good = "Basic " + base64.b64encode(b"admin:rahasia").decode()
            status, _headers, body = self._get("/api/status", {"Authorization": good})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["waha"]["status"], "WORKING")

            status, _headers, body = self._get("/", {"Authorization": good})
            self.assertEqual(status, 200)
            self.assertIn(b"Claude Pass Drop", body)

            status, _headers, body = self._get("/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"ok")

    def test_no_auth_when_env_unset(self):
        status, _headers, _body = self._get("/api/status")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
