"""Offline unit tests for the WhatsApp notifier and radar wiring."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import radar
import wa
import wa_notify
import wa_state
from extract import Item


class SendFreshTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.sent_path = os.path.join(self._tmp.name, "sent.json")
        self.pending_path = os.path.join(self._tmp.name, "pending.json")
        for p in (
            patch.object(wa_state, "SENT_PATH", self.sent_path),
            patch.object(wa_state, "PENDING_PATH", self.pending_path),
            patch.dict(os.environ, {"WAHA_GROUP_ID": "123@g.us"}, clear=False),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_sends_valid_codes_and_records_sent(self):
        sent_calls = []

        def fake_send(text):
            sent_calls.append(text)
            return f"msg-{len(sent_calls)}"

        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", fake_send
        ):
            result = wa_notify.send_fresh(["AbCdEf1234", "QwErTy9876"], self.NOW)
        self.assertEqual(result, (["AbCdEf1234", "QwErTy9876"], []))
        self.assertEqual(len(sent_calls), 2)
        self.assertIn("https://claude.ai/referral/AbCdEf1234", sent_calls[0])
        self.assertIn("https://claude.ai/referral/QwErTy9876", sent_calls[1])
        sent = wa_state.load(self.sent_path)
        self.assertEqual(set(sent), {"AbCdEf1234", "QwErTy9876"})
        self.assertEqual(sent["AbCdEf1234"]["message_id"], "msg-1")
        self.assertEqual(sent["QwErTy9876"]["message_id"], "msg-2")
        self.assertEqual(sent["AbCdEf1234"]["chat_id"], "123@g.us")
        self.assertEqual(sent["AbCdEf1234"]["sent_at"], self.NOW)
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)
        self.assertFalse(sent["AbCdEf1234"]["reacted"])
        self.assertEqual(wa_state.load(self.pending_path), {})

    def test_failed_send_goes_to_pending_not_sent(self):
        def fake_send(text):
            raise wa.WahaError("down")

        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", fake_send
        ), self.assertLogs("wa_notify", level="WARNING"):
            result = wa_notify.send_fresh(["AbCdEf1234"], self.NOW)
        self.assertEqual(result, ([], ["AbCdEf1234"]))
        self.assertEqual(wa_state.load(self.sent_path), {})
        pending = wa_state.load(self.pending_path)
        self.assertEqual(pending["AbCdEf1234"]["url"], "https://claude.ai/referral/AbCdEf1234")
        self.assertEqual(pending["AbCdEf1234"]["found_at"], self.NOW)
        self.assertEqual(pending["AbCdEf1234"]["sources"], [])

    def test_failed_send_keeps_existing_pending_found_at(self):
        old = self.NOW - 600
        wa_state.save(
            self.pending_path,
            {"AbCdEf1234": {"url": "u", "sources": ["hackernews"], "found_at": old}},
        )

        def fake_send(text):
            raise wa.WahaError("down")

        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", fake_send
        ), self.assertLogs("wa_notify", level="WARNING"):
            wa_notify.send_fresh(["AbCdEf1234"], self.NOW)
        pending = wa_state.load(self.pending_path)
        self.assertEqual(pending["AbCdEf1234"]["found_at"], old)
        self.assertEqual(pending["AbCdEf1234"]["sources"], ["hackernews"])

    def test_already_sent_code_not_sent_again(self):
        wa_state.save(
            self.sent_path,
            {
                "AbCdEf1234": {
                    "message_id": "old",
                    "chat_id": "123@g.us",
                    "sent_at": 1.0,
                    "last_checked_at": 1.0,
                    "reacted": False,
                }
            },
        )
        with patch.object(radar, "verify_code", return_value="valid") as verify, patch.object(
            wa, "send_text"
        ) as send:
            result = wa_notify.send_fresh(["AbCdEf1234"], self.NOW)
        self.assertEqual(result, ([], []))
        send.assert_not_called()
        verify.assert_not_called()
        sent = wa_state.load(self.sent_path)
        self.assertEqual(sent["AbCdEf1234"]["message_id"], "old")

    def test_already_sent_code_removed_from_pending(self):
        wa_state.save(self.sent_path, {"AbCdEf1234": {"message_id": "old"}})
        wa_state.save(
            self.pending_path,
            {"AbCdEf1234": {"url": "u", "sources": [], "found_at": 1.0}},
        )
        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text"
        ) as send:
            wa_notify.send_fresh(["AbCdEf1234"], self.NOW)
        send.assert_not_called()
        self.assertEqual(wa_state.load(self.pending_path), {})

    def test_invalid_and_unverified_not_sent(self):
        statuses = {"AbCdEf1234": "invalid", "QwErTy9876": "unverified", "E8rPB6nmxA": "valid"}
        with patch.object(
            radar, "verify_code", side_effect=lambda code: statuses[code]
        ), patch.object(wa, "send_text", return_value="m1") as send:
            result = wa_notify.send_fresh(
                ["AbCdEf1234", "QwErTy9876", "E8rPB6nmxA"], self.NOW
            )
        self.assertEqual(result, (["E8rPB6nmxA"], []))
        send.assert_called_once()
        self.assertEqual(set(wa_state.load(self.sent_path)), {"E8rPB6nmxA"})
        self.assertEqual(wa_state.load(self.pending_path), {})

    def test_verify_exception_treated_as_unverified(self):
        def boom(code):
            raise RuntimeError("cloudflare")

        with patch.object(radar, "verify_code", side_effect=boom), patch.object(
            wa, "send_text"
        ) as send, self.assertLogs("wa_notify", level="WARNING"):
            result = wa_notify.send_fresh(["AbCdEf1234"], self.NOW)
        self.assertEqual(result, ([], []))
        send.assert_not_called()
        self.assertEqual(wa_state.load(self.sent_path), {})

    def test_duplicate_codes_sent_once(self):
        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", return_value="m1"
        ) as send:
            result = wa_notify.send_fresh(["AbCdEf1234", "AbCdEf1234"], self.NOW)
        self.assertEqual(result, (["AbCdEf1234"], []))
        send.assert_called_once()


class RadarNotifierWiringTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.items = [
            Item("hackernews", "https://claude.ai/referral/AbCdEf1234", self.now - 10),
            Item("hackernews", "https://claude.ai/referral/QwErTy9876", self.now - 10),
        ]

    def _run_scan(self, statuses, send_result, env):
        args = argparse.Namespace(dry_run=False, only="hackernews", max_age=None)
        saved = {}

        def fake_save(state, path=None, now=None):
            saved["state"] = state

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ), patch.object(
            radar.sources,
            "SOURCES",
            [("hackernews", lambda now, env: self.items, None)],
        ), patch.object(
            radar, "verify_code", side_effect=lambda code: statuses[code]
        ), patch.object(
            radar, "load_state", return_value={"seen": {}, "weir_last_run": 0}
        ), patch.object(
            radar, "save_state", fake_save
        ), patch.object(
            radar, "write_output"
        ), patch.object(
            radar, "write_step_summary"
        ), patch.object(
            radar.wa_notify, "send_fresh", return_value=send_result
        ) as send_fresh, patch.object(
            radar, "send_telegram", side_effect=AssertionError("telegram used")
        ), patch.object(
            radar, "send_discord", side_effect=AssertionError("discord used")
        ), patch.object(
            radar, "create_github_issue", side_effect=AssertionError("issue used")
        ), patch.dict(
            os.environ, env, clear=True
        ):
            rc = radar.run_scan(args)
        return rc, send_fresh, saved

    def test_only_valid_codes_sent_to_waha(self):
        rc, send_fresh, saved = self._run_scan(
            {"AbCdEf1234": "valid", "QwErTy9876": "invalid"},
            (["AbCdEf1234"], []),
            {
                "WAHA_URL": "http://127.0.0.1:3000",
                "TELEGRAM_BOT_TOKEN": "t",
                "TELEGRAM_CHAT_ID": "1",
                "DISCORD_WEBHOOK_URL": "http://example.invalid/hook",
                "GITHUB_TOKEN": "g",
                "GITHUB_REPOSITORY": "r/r",
            },
        )
        self.assertEqual(rc, 0)
        send_fresh.assert_called_once()
        codes, now = send_fresh.call_args.args
        self.assertEqual(codes, ["AbCdEf1234"])
        self.assertIsInstance(now, float)
        self.assertIn("state", saved)

    def test_failed_send_marks_not_delivered(self):
        rc, send_fresh, saved = self._run_scan(
            {"AbCdEf1234": "valid", "QwErTy9876": "valid"},
            (["AbCdEf1234"], ["QwErTy9876"]),
            {"WAHA_URL": "http://127.0.0.1:3000"},
        )
        self.assertEqual(rc, 1)
        send_fresh.assert_called_once()
        self.assertEqual(saved, {})

    def test_no_waha_url_does_not_send(self):
        rc, send_fresh, saved = self._run_scan(
            {"AbCdEf1234": "valid", "QwErTy9876": "invalid"},
            ([], []),
            {},
        )
        self.assertEqual(rc, 0)
        send_fresh.assert_not_called()
        self.assertIn("state", saved)

    def test_no_valid_codes_does_not_call_send_fresh(self):
        rc, send_fresh, saved = self._run_scan(
            {"AbCdEf1234": "invalid", "QwErTy9876": "unverified"},
            ([], []),
            {"WAHA_URL": "http://127.0.0.1:3000"},
        )
        self.assertEqual(rc, 0)
        send_fresh.assert_not_called()
        self.assertIn("state", saved)


if __name__ == "__main__":
    unittest.main()
