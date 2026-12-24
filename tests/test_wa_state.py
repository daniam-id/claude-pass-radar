"""Offline unit tests for the atomic JSON state store."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

import wa_state


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "state", "sent.json")

    def test_load_missing_file_returns_empty(self):
        self.assertEqual(wa_state.load(self.path), {})

    def test_load_corrupt_json_returns_empty_and_warns(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with self.assertLogs("wa_state", level="WARNING"):
            self.assertEqual(wa_state.load(self.path), {})

    def test_load_non_dict_json_returns_empty(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(["not", "a", "dict"], fh)
        with self.assertLogs("wa_state", level="WARNING"):
            self.assertEqual(wa_state.load(self.path), {})

    def test_load_valid_json(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        data = {"AbCdEf1234": {"message_id": "m1", "reacted": False}}
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertEqual(wa_state.load(self.path), data)

    def test_save_round_trip_and_no_tmp_left(self):
        data = {"AbCdEf1234": {"message_id": "m1", "sent_at": 1798100520.0}}
        wa_state.save(self.path, data)
        self.assertEqual(wa_state.load(self.path), data)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["sent.json"])

    def test_save_overwrites_existing(self):
        wa_state.save(self.path, {"a": 1})
        wa_state.save(self.path, {"b": 2})
        self.assertEqual(wa_state.load(self.path), {"b": 2})
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["sent.json"])


if __name__ == "__main__":
    unittest.main()
