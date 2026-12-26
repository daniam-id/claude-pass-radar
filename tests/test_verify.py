"""Offline unit tests for radar.verify_code browser fallbacks."""

from __future__ import annotations

import os
import subprocess
import unittest
from unittest.mock import patch

import radar

URL = "https://claude.ai/api/referral/code/H1r0X1CBXg"
VALID_JSON = '{"code":"H1r0X1CBXg","campaign":"claude_code_guest_pass_a47c","is_valid":true}'
INVALID_JSON = '{"code":"H1r0X1CBXg","campaign":"claude_code_guest_pass_a47c","is_valid":false}'
VALID_DOM = f"<html><body><pre>{VALID_JSON}</pre></body></html>"
INVALID_DOM = f"<html><body><pre>{INVALID_JSON}</pre></body></html>"
CHALLENGE_HTML = "<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>"


def completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class VerifyCodeTests(unittest.TestCase):
    def run_verify(
        self,
        *,
        env: dict[str, str] | None = None,
        http=None,
        subprocess_run=None,
        which=None,
        isfile: bool = False,
        glob=None,
    ) -> str:
        base_env = {"OBSCURA_BIN": "/fake/obscura", "CHROME_BIN": "/fake/chrome"}
        if env is not None:
            base_env = env
        http = http or (lambda *a, **k: VALID_JSON.encode())
        subprocess_run = subprocess_run or (lambda *a, **k: completed())
        which = which or (lambda name: None)
        glob = glob or (lambda pattern: [])
        with (
            patch.dict(os.environ, base_env, clear=True),
            patch.object(radar.sources, "http_get", http),
            patch.object(radar.subprocess, "run", subprocess_run),
            patch.object(radar.shutil, "which", which),
            patch.object(radar.os.path, "isfile", lambda p: isfile),
            patch.object(radar.os, "access", lambda p, m: isfile),
            patch.object(radar.glob, "glob", glob),
        ):
            return radar.verify_code("H1r0X1CBXg")

    def test_plain_http_valid_skips_browsers(self):
        def no_subprocess(*args, **kwargs):
            raise AssertionError("subprocess should not run")

        self.assertEqual(self.run_verify(http=lambda *a, **k: VALID_JSON.encode(), subprocess_run=no_subprocess), "valid")

    def test_plain_http_invalid(self):
        self.assertEqual(
            self.run_verify(http=lambda *a, **k: INVALID_JSON.encode(), subprocess_run=lambda *a, **k: completed()),
            "invalid",
        )

    def test_plain_http_null_is_invalid(self):
        self.assertEqual(self.run_verify(http=lambda *a, **k: b"null"), "invalid")

    def test_plain_http_exception_falls_back_to_obscura(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return completed(VALID_JSON)

        def boom(*args, **kwargs):
            raise RuntimeError("403 Cloudflare challenge")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "valid")
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args[:5], ["/fake/obscura", "fetch", URL, "--dump", "original"])
        self.assertNotIn("--stealth", args)
        self.assertEqual(kwargs["timeout"], 30)

    def test_plain_http_challenge_html_falls_back_to_obscura(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_JSON)

        self.assertEqual(
            self.run_verify(http=lambda *a, **k: CHALLENGE_HTML.encode(), subprocess_run=fake_run),
            "valid",
        )
        self.assertEqual(calls[0][0], "/fake/obscura")

    def test_obscura_null_is_invalid(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed("null")

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "invalid")
        self.assertEqual(len(calls), 1)

    def test_obscura_non_json_falls_back_to_chromium(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "/fake/obscura":
                return completed(CHALLENGE_HTML)
            return completed(INVALID_DOM)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "invalid")
        self.assertEqual(len(calls), 2)
        chrome_args = calls[1]
        self.assertEqual(chrome_args[0], "/fake/chrome")
        self.assertIn("--headless=new", chrome_args)
        self.assertIn("--dump-dom", chrome_args)
        self.assertIn(URL, chrome_args)
        self.assertNotIn("--stealth", chrome_args)

    def test_obscura_nonzero_exit_falls_back_to_chromium(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "/fake/obscura":
                return completed(VALID_JSON, returncode=1)
            return completed(VALID_DOM)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "valid")
        self.assertEqual(len(calls), 2)

    def test_obscura_timeout_falls_back_to_chromium(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "/fake/obscura":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return completed(VALID_DOM)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "valid")
        self.assertEqual(len(calls), 2)

    def test_obscura_missing_uses_chromium(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_DOM)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(
            self.run_verify(env={"CHROME_BIN": "/fake/chrome"}, http=boom, subprocess_run=fake_run),
            "valid",
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/fake/chrome")

    def test_chromium_challenge_dom_is_unverified(self):
        def fake_run(args, **kwargs):
            if args[0] == "/fake/obscura":
                return completed(CHALLENGE_HTML)
            return completed(CHALLENGE_HTML)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "unverified")

    def test_chromium_timeout_is_unverified(self):
        def fake_run(args, **kwargs):
            if args[0] == "/fake/obscura":
                return completed(CHALLENGE_HTML)
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "unverified")

    def test_no_browsers_is_unverified(self):
        def no_subprocess(*args, **kwargs):
            raise AssertionError("subprocess should not run")

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(
            self.run_verify(env={}, http=boom, subprocess_run=no_subprocess, which=lambda n: None, isfile=False),
            "unverified",
        )

    def test_verify_browser_zero_disables_fallbacks(self):
        def no_subprocess(*args, **kwargs):
            raise AssertionError("subprocess should not run")

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        env = {"VERIFY_BROWSER": "0", "OBSCURA_BIN": "/fake/obscura", "CHROME_BIN": "/fake/chrome"}
        self.assertEqual(self.run_verify(env=env, http=boom, subprocess_run=no_subprocess), "unverified")

    def test_obscura_bin_env_used(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_JSON)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        env = {"OBSCURA_BIN": "/custom/obscura", "CHROME_BIN": "/fake/chrome"}
        self.assertEqual(self.run_verify(env=env, http=boom, subprocess_run=fake_run), "valid")
        self.assertEqual(calls[0][0], "/custom/obscura")

    def test_chrome_bin_env_used(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_DOM)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        env = {"CHROME_BIN": "/custom/chrome"}
        self.assertEqual(self.run_verify(env=env, http=boom, subprocess_run=fake_run), "valid")
        self.assertEqual(calls[0][0], "/custom/chrome")

    def test_obscura_auto_detected_via_which(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_JSON)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        def fake_which(name):
            return "/usr/local/bin/obscura" if name == "obscura" else None

        self.assertEqual(
            self.run_verify(env={}, http=boom, subprocess_run=fake_run, which=fake_which),
            "valid",
        )
        self.assertEqual(calls[0][0], "/usr/local/bin/obscura")

    def test_obscura_auto_detected_from_candidate_path(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_JSON)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(
            self.run_verify(env={}, http=boom, subprocess_run=fake_run, isfile=True),
            "valid",
        )
        self.assertEqual(calls[0][0], os.path.expanduser("~/.local/bin/obscura"))

    def test_chromium_auto_detected_from_playwright_cache(self):
        calls = []
        chrome_path = "/home/u/.cache/ms-playwright/chromium-1260/chrome-linux64/chrome"

        def fake_run(args, **kwargs):
            calls.append(args)
            return completed(VALID_DOM)

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        def fake_glob(pattern):
            return [chrome_path] if "ms-playwright" in pattern else []

        self.assertEqual(
            self.run_verify(env={}, http=boom, subprocess_run=fake_run, which=lambda n: None, glob=fake_glob),
            "valid",
        )
        self.assertEqual(calls[0][0], chrome_path)

    def test_obscura_stderr_is_ignored(self):
        def fake_run(args, **kwargs):
            return completed(VALID_JSON, stderr="Fetching...\nPage loaded:\n")

        def boom(*args, **kwargs):
            raise RuntimeError("403")

        self.assertEqual(self.run_verify(http=boom, subprocess_run=fake_run), "valid")


if __name__ == "__main__":
    unittest.main()
