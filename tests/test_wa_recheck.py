"""Offline unit tests for rechecking sent links."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import wa_recheck


class RecheckTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        p = patch.dict(os.environ, {"RECHECK_INTERVAL_SECONDS": "300"}, clear=False)
        p.start()
        self.addCleanup(p.stop)

    def _entry(self, **overrides):
        entry = {
            "message_id": "msg-1",
            "chat_id": "123@g.us",
            "sent_at": self.NOW - 1000,
            "last_checked_at": self.NOW - 300,
            "reacted": False,
        }
        entry.update(overrides)
        return entry

    def test_not_due_yet_skips_verify(self):
        sent = {"AbCdEf1234": self._entry(last_checked_at=self.NOW - 299)}
        calls = []
        result = wa_recheck.recheck(
            self.NOW,
            sent,
            verify=lambda code: calls.append(code) or "invalid",
            react=lambda mid: None,
        )
        self.assertIs(result, sent)
        self.assertEqual(calls, [])
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW - 299)
        self.assertFalse(sent["AbCdEf1234"]["reacted"])

    def test_due_at_300_seconds_verifies(self):
        sent = {"AbCdEf1234": self._entry(last_checked_at=self.NOW - 300)}
        calls = []
        wa_recheck.recheck(
            self.NOW,
            sent,
            verify=lambda code: calls.append(code) or "valid",
            react=lambda mid: None,
        )
        self.assertEqual(calls, ["AbCdEf1234"])
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)

    def test_invalid_reacts_once_with_red_circle(self):
        sent = {"AbCdEf1234": self._entry()}
        reactions = []

        def fake_react(message_id, emoji="🔴"):
            reactions.append((message_id, emoji))

        wa_recheck.recheck(
            self.NOW, sent, verify=lambda code: "invalid", react=fake_react
        )
        self.assertEqual(reactions, [("msg-1", "🔴")])
        entry = sent["AbCdEf1234"]
        self.assertTrue(entry["reacted"])
        self.assertEqual(entry["last_checked_at"], self.NOW)
        self.assertEqual(entry["died_at"], self.NOW)

        verify_calls = []
        wa_recheck.recheck(
            self.NOW + 1000,
            sent,
            verify=lambda code: verify_calls.append(code) or "invalid",
            react=fake_react,
        )
        self.assertEqual(verify_calls, [])
        self.assertEqual(reactions, [("msg-1", "🔴")])

    def test_unverified_does_not_react(self):
        sent = {"AbCdEf1234": self._entry()}
        reactions = []
        wa_recheck.recheck(
            self.NOW,
            sent,
            verify=lambda code: "unverified",
            react=lambda mid: reactions.append(mid),
        )
        self.assertEqual(reactions, [])
        self.assertFalse(sent["AbCdEf1234"]["reacted"])
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)

    def test_valid_does_not_react(self):
        sent = {"AbCdEf1234": self._entry()}
        reactions = []
        wa_recheck.recheck(
            self.NOW,
            sent,
            verify=lambda code: "valid",
            react=lambda mid: reactions.append(mid),
        )
        self.assertEqual(reactions, [])
        self.assertFalse(sent["AbCdEf1234"]["reacted"])
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)

    def test_entry_older_than_seven_days_removed(self):
        sent = {
            "AbCdEf1234": self._entry(sent_at=self.NOW - 7 * 86400 - 1),
            "QwErTy9876": self._entry(sent_at=self.NOW - 7 * 86400),
        }
        verify_calls = []
        wa_recheck.recheck(
            self.NOW,
            sent,
            verify=lambda code: verify_calls.append(code) or "valid",
            react=lambda mid: None,
        )
        self.assertNotIn("AbCdEf1234", sent)
        self.assertIn("QwErTy9876", sent)
        self.assertEqual(verify_calls, ["QwErTy9876"])

    def test_old_reacted_entry_is_removed(self):
        sent = {
            "AbCdEf1234": self._entry(
                sent_at=self.NOW - 7 * 86400 - 1, reacted=True
            )
        }
        wa_recheck.recheck(
            self.NOW, sent, verify=lambda code: "valid", react=lambda mid: None
        )
        self.assertEqual(sent, {})

    def test_react_failure_keeps_reacted_false_and_retries(self):
        sent = {"AbCdEf1234": self._entry()}
        attempts = []

        def failing_react(message_id, emoji="🔴"):
            attempts.append(message_id)
            raise RuntimeError("waha down")

        with self.assertLogs("wa_recheck", level="WARNING"):
            wa_recheck.recheck(
                self.NOW, sent, verify=lambda code: "invalid", react=failing_react
            )
        self.assertFalse(sent["AbCdEf1234"]["reacted"])
        self.assertNotIn("died_at", sent["AbCdEf1234"])
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)

        def working_react(message_id, emoji="🔴"):
            attempts.append(message_id)

        wa_recheck.recheck(
            self.NOW + 300, sent, verify=lambda code: "invalid", react=working_react
        )
        self.assertEqual(attempts, ["msg-1", "msg-1"])
        self.assertTrue(sent["AbCdEf1234"]["reacted"])
        self.assertEqual(sent["AbCdEf1234"]["died_at"], self.NOW + 300)

    def test_missing_message_id_skips_react_and_stops_checking(self):
        entry = self._entry()
        del entry["message_id"]
        sent = {"AbCdEf1234": entry}
        reactions = []
        with self.assertLogs("wa_recheck", level="WARNING"):
            wa_recheck.recheck(
                self.NOW,
                sent,
                verify=lambda code: "invalid",
                react=lambda mid: reactions.append(mid),
            )
        self.assertEqual(reactions, [])
        self.assertIn("AbCdEf1234", sent)
        self.assertTrue(sent["AbCdEf1234"]["reacted"])
        self.assertNotIn("died_at", sent["AbCdEf1234"])

        verify_calls = []
        wa_recheck.recheck(
            self.NOW + 1000,
            sent,
            verify=lambda code: verify_calls.append(code) or "invalid",
            react=lambda mid: reactions.append(mid),
        )
        self.assertEqual(verify_calls, [])
        self.assertEqual(reactions, [])

    def test_verify_exception_treated_as_unverified(self):
        sent = {"AbCdEf1234": self._entry()}
        reactions = []

        def boom(code):
            raise RuntimeError("cloudflare")

        with self.assertLogs("wa_recheck", level="WARNING"):
            wa_recheck.recheck(
                self.NOW, sent, verify=boom, react=lambda mid: reactions.append(mid)
            )
        self.assertEqual(reactions, [])
        self.assertFalse(sent["AbCdEf1234"]["reacted"])
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)


if __name__ == "__main__":
    unittest.main()
