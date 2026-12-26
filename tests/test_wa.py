"""Offline unit tests for the WAHA client."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import wa


class WahaClientTests(unittest.TestCase):
    ENV = {
        "WAHA_URL": "http://127.0.0.1:3000",
        "WAHA_API_KEY": "test-key",
        "WAHA_SESSION": "default",
        "WAHA_GROUP_ID": "123@g.us",
    }

    def test_send_text_returns_id(self):
        seen = {}

        def fake_http(url, *, method="GET", data=None, headers=None, timeout=20, retries=1):
            seen.update(
                url=url,
                method=method,
                body=json.loads(data),
                headers=headers,
                timeout=timeout,
                retries=retries,
            )
            return (
                b'{"key":{"remoteJid":"123@g.us","fromMe":true,"id":"3EB0EC4F0C156DA316DAD3"},'
                b'"status":"PENDING"}'
            )

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            self.assertEqual(wa.send_text("hi"), "true_123@g.us_3EB0EC4F0C156DA316DAD3")
        self.assertTrue(seen["url"].endswith("/api/sendText"))
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["body"]["chatId"], "123@g.us")
        self.assertEqual(seen["body"]["session"], "default")
        self.assertEqual(seen["body"]["text"], "hi")
        self.assertEqual(seen["headers"]["X-Api-Key"], "test-key")
        self.assertEqual(seen["retries"], 0)

    def test_send_text_uses_explicit_chat_id(self):
        seen = {}

        def fake_http(url, *, method="GET", data=None, headers=None, timeout=20, retries=1):
            seen["body"] = json.loads(data)
            return b'{"key":{"remoteJid":"999@g.us","fromMe":true,"id":"ABC"},"status":"PENDING"}'

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            self.assertEqual(wa.send_text("hi", chat_id="999@g.us"), "true_999@g.us_ABC")
        self.assertEqual(seen["body"]["chatId"], "999@g.us")

    def test_env_read_on_each_call(self):
        seen = []

        def fake_http(url, *, method="GET", data=None, headers=None, timeout=20, retries=1):
            seen.append((url, json.loads(data)))
            return b'{"key":{"remoteJid":"123@g.us","fromMe":true,"id":"m1"},"status":"PENDING"}'

        with patch.object(wa.sources, "http_get", fake_http):
            with patch.dict(os.environ, self.ENV, clear=True):
                wa.send_text("one")
            with patch.dict(
                os.environ,
                {
                    **self.ENV,
                    "WAHA_URL": "http://127.0.0.1:4000",
                    "WAHA_GROUP_ID": "456@g.us",
                    "WAHA_SESSION": "other",
                },
                clear=True,
            ):
                wa.send_text("two")
        self.assertEqual(seen[0][0], "http://127.0.0.1:3000/api/sendText")
        self.assertEqual(seen[1][0], "http://127.0.0.1:4000/api/sendText")
        self.assertEqual(seen[1][1]["chatId"], "456@g.us")
        self.assertEqual(seen[1][1]["session"], "other")

    def test_add_reaction_uses_put(self):
        seen = {}

        def fake_http(url, *, method="GET", data=None, headers=None, timeout=20, retries=1):
            seen.update(url=url, method=method, body=json.loads(data), headers=headers)
            return b"{}"

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            wa.add_reaction("true_123@g.us_ABC")
        self.assertEqual(seen["method"], "PUT")
        self.assertTrue(seen["url"].endswith("/api/reaction"))
        self.assertEqual(seen["body"]["messageId"], "true_123@g.us_ABC")
        self.assertEqual(seen["body"]["reaction"], "🔴")
        self.assertEqual(seen["body"]["session"], "default")
        self.assertEqual(seen["headers"]["X-Api-Key"], "test-key")

    def test_send_text_builds_full_id_for_false_from_me(self):
        def fake_http(url, **kwargs):
            return b'{"key":{"remoteJid":"123@g.us","fromMe":false,"id":"XYZ"},"status":"PENDING"}'

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            self.assertEqual(wa.send_text("hi"), "false_123@g.us_XYZ")

    def test_send_text_supports_legacy_id_shape(self):
        def fake_http(url, **kwargs):
            return b'{"id": "true_123@g.us_ABC"}'

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            self.assertEqual(wa.send_text("hi"), "true_123@g.us_ABC")

    def test_send_text_raises_waha_error(self):
        def fake_http(url, **kwargs):
            raise OSError("connection refused")

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            with self.assertRaises(wa.WahaError):
                wa.send_text("hi")

    def test_send_text_raises_when_response_has_no_id(self):
        def fake_http(url, **kwargs):
            return b'{"error": "session not found"}'

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            with self.assertRaises(wa.WahaError):
                wa.send_text("hi")

    def test_add_reaction_raises_waha_error(self):
        def fake_http(url, **kwargs):
            raise OSError("connection refused")

        with patch.dict(os.environ, self.ENV, clear=True), patch.object(wa.sources, "http_get", fake_http):
            with self.assertRaises(wa.WahaError):
                wa.add_reaction("m1")


if __name__ == "__main__":
    unittest.main()
