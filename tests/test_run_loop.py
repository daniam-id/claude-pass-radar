"""Offline unit tests for the loop runner."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import tempfile
import time
import unittest
import urllib.error
from email.utils import formatdate
from unittest.mock import patch

import radar
import run_loop
import sources
import wa
import wa_recheck
import wa_state


class RunLoopTests(unittest.TestCase):
    NOW = 1798100520.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.sent_path = os.path.join(self._tmp.name, "sent.json")
        self.pending_path = os.path.join(self._tmp.name, "pending.json")
        self.loop_path = os.path.join(self._tmp.name, "loop.json")
        for p in (
            patch.object(wa_state, "SENT_PATH", self.sent_path),
            patch.object(wa_state, "PENDING_PATH", self.pending_path),
            patch.object(run_loop, "LOOP_PATH", self.loop_path),
            patch.dict(
                os.environ,
                {
                    "WAHA_GROUP_ID": "123@g.us",
                    "SLOW_SOURCE_INTERVAL_SECONDS": "300",
                    "SCAN_INTERVAL_SECONDS": "60",
                    "SOURCE_INTERVAL_SECONDS": "",
                },
                clear=False,
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _tick(self, now=None, run_scan=None, recheck=None):
        now = self.NOW if now is None else now
        run_scan = run_scan or (lambda args: 0)
        recheck = recheck or (lambda now, sent: sent)
        with patch.object(radar, "run_scan", side_effect=run_scan) as scan, patch.object(
            wa_recheck, "recheck", side_effect=recheck
        ) as rc:
            run_loop.tick(now)
        return scan, rc

    def _only_source_env(self, *names):
        keep = set(names)
        disabled = ",".join(
            name for name, _fn, _override in sources.SOURCES if name not in keep
        )
        return patch.dict(
            os.environ,
            {
                "DISABLED_SOURCES": disabled,
                "SOURCE_INTERVAL_SECONDS": "directory=5",
            },
            clear=False,
        )

    def _result_scan(self, result):
        def fake_run_scan(args):
            args.source_results["directory"] = dict(result)
            return 0

        return fake_run_scan

    def _tick_with_source(self, fetch, at):
        with self._only_source_env("directory"), patch.object(
            sources, "SOURCES", [("directory", fetch, None)]
        ), patch.object(
            radar, "load_state", return_value={"seen": {}, "weir_last_run": 0}
        ), patch.object(
            radar, "save_state"
        ), patch.object(
            radar, "write_output"
        ), patch.object(
            radar, "write_step_summary"
        ), patch.object(
            wa_recheck, "recheck"
        ), contextlib.redirect_stdout(
            io.StringIO()
        ), contextlib.redirect_stderr(
            io.StringIO()
        ):
            run_loop.tick(at)

    def test_old_pending_entry_discarded(self):
        wa_state.save(
            self.pending_path,
            {"OldCode123": {"url": "u", "sources": [], "found_at": self.NOW - 31 * 60}},
        )
        with patch.object(radar, "verify_code") as verify:
            self._tick()
        verify.assert_not_called()
        self.assertEqual(wa_state.load(self.pending_path), {})

    def test_pending_at_30_minutes_still_processed(self):
        wa_state.save(
            self.pending_path,
            {"AbCdEf1234": {"url": "u", "sources": [], "found_at": self.NOW - 30 * 60}},
        )
        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", return_value="m1"
        ):
            self._tick()
        self.assertIn("AbCdEf1234", wa_state.load(self.sent_path))

    def test_pending_valid_sent_and_moved_to_sent(self):
        wa_state.save(
            self.pending_path,
            {
                "AbCdEf1234": {
                    "url": "https://claude.ai/referral/AbCdEf1234",
                    "sources": ["hackernews"],
                    "found_at": self.NOW - 60,
                }
            },
        )
        with patch.object(radar, "verify_code", return_value="valid") as verify, patch.object(
            wa, "send_text", return_value="msg-42"
        ) as send:
            self._tick()
        verify.assert_called_once_with("AbCdEf1234")
        send.assert_called_once()
        self.assertIn("https://claude.ai/referral/AbCdEf1234", send.call_args.args[0])
        self.assertEqual(wa_state.load(self.pending_path), {})
        sent = wa_state.load(self.sent_path)
        self.assertEqual(sent["AbCdEf1234"]["message_id"], "msg-42")
        self.assertEqual(sent["AbCdEf1234"]["chat_id"], "123@g.us")
        self.assertEqual(sent["AbCdEf1234"]["sent_at"], self.NOW)
        self.assertEqual(sent["AbCdEf1234"]["last_checked_at"], self.NOW)
        self.assertFalse(sent["AbCdEf1234"]["reacted"])

    def test_pending_send_failure_keeps_entry(self):
        entry = {"url": "u", "sources": [], "found_at": self.NOW - 60}
        wa_state.save(self.pending_path, {"AbCdEf1234": entry})
        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", side_effect=wa.WahaError("down")
        ), self.assertLogs("run_loop", level="WARNING"):
            self._tick()
        self.assertEqual(wa_state.load(self.pending_path), {"AbCdEf1234": entry})
        self.assertEqual(wa_state.load(self.sent_path), {})

    def test_pending_invalid_removed_without_send(self):
        wa_state.save(
            self.pending_path,
            {"AbCdEf1234": {"url": "u", "sources": [], "found_at": self.NOW - 60}},
        )
        with patch.object(radar, "verify_code", return_value="invalid"), patch.object(
            wa, "send_text"
        ) as send:
            self._tick()
        send.assert_not_called()
        self.assertEqual(wa_state.load(self.pending_path), {})

    def test_pending_unverified_kept_for_retry(self):
        entry = {"url": "u", "sources": [], "found_at": self.NOW - 60}
        wa_state.save(self.pending_path, {"AbCdEf1234": entry})
        with patch.object(radar, "verify_code", return_value="unverified"), patch.object(
            wa, "send_text"
        ) as send:
            self._tick()
        send.assert_not_called()
        self.assertEqual(wa_state.load(self.pending_path), {"AbCdEf1234": entry})
        self.assertEqual(wa_state.load(self.sent_path), {})

    def test_pending_verify_exception_kept_for_retry(self):
        entry = {"url": "u", "sources": [], "found_at": self.NOW - 60}
        wa_state.save(self.pending_path, {"AbCdEf1234": entry})
        with patch.object(
            radar, "verify_code", side_effect=RuntimeError("cloudflare")
        ), patch.object(wa, "send_text") as send, self.assertLogs(
            "run_loop", level="WARNING"
        ):
            self._tick()
        send.assert_not_called()
        self.assertEqual(wa_state.load(self.pending_path), {"AbCdEf1234": entry})
        self.assertEqual(wa_state.load(self.sent_path), {})

    def test_pending_unverified_retried_next_tick(self):
        entry = {"url": "u", "sources": [], "found_at": self.NOW - 60}
        wa_state.save(self.pending_path, {"AbCdEf1234": entry})
        with patch.object(radar, "verify_code", return_value="unverified"), patch.object(
            wa, "send_text"
        ):
            self._tick(self.NOW)
        with patch.object(radar, "verify_code", return_value="valid"), patch.object(
            wa, "send_text", return_value="m1"
        ) as send:
            self._tick(self.NOW + 60)
        send.assert_called_once()
        self.assertEqual(wa_state.load(self.pending_path), {})
        self.assertIn("AbCdEf1234", wa_state.load(self.sent_path))

    def test_pending_already_in_sent_removed_without_send(self):
        wa_state.save(self.sent_path, {"AbCdEf1234": {"message_id": "old"}})
        wa_state.save(
            self.pending_path,
            {"AbCdEf1234": {"url": "u", "sources": [], "found_at": self.NOW - 60}},
        )
        with patch.object(radar, "verify_code") as verify, patch.object(
            wa, "send_text"
        ) as send:
            self._tick()
        verify.assert_not_called()
        send.assert_not_called()
        self.assertEqual(wa_state.load(self.pending_path), {})
        self.assertEqual(wa_state.load(self.sent_path), {"AbCdEf1234": {"message_id": "old"}})

    def test_tick_calls_run_scan_once_with_all_sources_due(self):
        scan, _ = self._tick()
        scan.assert_called_once()
        args = scan.call_args.args[0]
        self.assertFalse(args.dry_run)
        self.assertIsNone(args.max_age)
        expected = {name for name, _fn, _override in sources.SOURCES}
        self.assertEqual(set(args.only.split(",")), expected)
        loop = wa_state.load(self.loop_path)
        self.assertEqual(set(loop["last_run"]), expected)
        self.assertTrue(all(v == self.NOW for v in loop["last_run"].values()))

    def test_webz_is_slow_and_1800_override_respected(self):
        self.assertIn("webz", run_loop.SLOW_SOURCES)
        self._tick(self.NOW)
        scan, _ = self._tick(self.NOW + 60)
        only = set(scan.call_args.args[0].only.split(","))
        self.assertNotIn("webz", only)
        with patch.dict(
            os.environ, {"SOURCE_INTERVAL_SECONDS": "webz=1800"}, clear=False
        ):
            scan2, _ = self._tick(self.NOW + 300)
            only2 = set(scan2.call_args.args[0].only.split(","))
            self.assertNotIn("webz", only2)
            scan3, _ = self._tick(self.NOW + 1799)
            only3 = set(scan3.call_args.args[0].only.split(","))
            self.assertNotIn("webz", only3)
            scan4, _ = self._tick(self.NOW + 1800)
            only4 = set(scan4.call_args.args[0].only.split(","))
            self.assertIn("webz", only4)

    def test_treg_is_slow_with_3600_default_and_override_respected(self):
        self.assertIn("treg", run_loop.SLOW_SOURCES)
        self._tick(self.NOW)
        scan, _ = self._tick(self.NOW + 300)
        only = set(scan.call_args.args[0].only.split(","))
        self.assertNotIn("treg", only)
        scan2, _ = self._tick(self.NOW + 3599)
        only2 = set(scan2.call_args.args[0].only.split(","))
        self.assertNotIn("treg", only2)
        scan3, _ = self._tick(self.NOW + 3600)
        only3 = set(scan3.call_args.args[0].only.split(","))
        self.assertIn("treg", only3)
        with patch.dict(
            os.environ, {"SOURCE_INTERVAL_SECONDS": "treg=600"}, clear=False
        ):
            scan4, _ = self._tick(self.NOW + 4199)
            only4 = set(scan4.call_args.args[0].only.split(","))
            self.assertNotIn("treg", only4)
            scan5, _ = self._tick(self.NOW + 4200)
            only5 = set(scan5.call_args.args[0].only.split(","))
            self.assertIn("treg", only5)
        with patch.dict(
            os.environ, {"SOURCE_INTERVAL_SECONDS": "treg=7200"}, clear=False
        ):
            scan6, _ = self._tick(self.NOW + 11399)
            only6 = set(scan6.call_args.args[0].only.split(","))
            self.assertNotIn("treg", only6)
            scan7, _ = self._tick(self.NOW + 11400)
            only7 = set(scan7.call_args.args[0].only.split(","))
            self.assertIn("treg", only7)

    def test_parrainage_is_slow_with_900_default_and_override_respected(self):
        self.assertIn("parrainage", run_loop.SLOW_SOURCES)
        self.assertEqual(run_loop.SOURCE_DEFAULT_INTERVALS["parrainage"], 900.0)
        self._tick(self.NOW)
        scan, _ = self._tick(self.NOW + 300)
        only = set(scan.call_args.args[0].only.split(","))
        self.assertNotIn("parrainage", only)
        scan2, _ = self._tick(self.NOW + 899)
        only2 = set(scan2.call_args.args[0].only.split(","))
        self.assertNotIn("parrainage", only2)
        scan3, _ = self._tick(self.NOW + 900)
        only3 = set(scan3.call_args.args[0].only.split(","))
        self.assertIn("parrainage", only3)
        with patch.dict(
            os.environ, {"SOURCE_INTERVAL_SECONDS": "parrainage=1800"}, clear=False
        ):
            scan4, _ = self._tick(self.NOW + 2699)
            only4 = set(scan4.call_args.args[0].only.split(","))
            self.assertNotIn("parrainage", only4)
            scan5, _ = self._tick(self.NOW + 2700)
            only5 = set(scan5.call_args.args[0].only.split(","))
            self.assertIn("parrainage", only5)

    def test_slow_sources_throttled_for_300_seconds(self):
        self._tick(self.NOW)
        scan, _ = self._tick(self.NOW + 60)
        only = set(scan.call_args.args[0].only.split(","))
        for slow in ("github", "weir", "reddit_oauth", "searx"):
            self.assertNotIn(slow, only)
        self.assertIn("hackernews", only)
        scan3, _ = self._tick(self.NOW + 300)
        only3 = set(scan3.call_args.args[0].only.split(","))
        for slow in ("github", "weir", "reddit_oauth", "searx"):
            self.assertIn(slow, only3)

    def test_fast_sources_not_due_before_scan_interval_and_due_after(self):
        self._tick(self.NOW)
        scan, _ = self._tick(self.NOW + 59)
        scan.assert_not_called()
        scan2, _ = self._tick(self.NOW + 60)
        only = set(scan2.call_args.args[0].only.split(","))
        fast = {name for name, _fn, _override in sources.SOURCES} - run_loop.SLOW_SOURCES
        self.assertEqual(only, fast)

    def test_fast_source_missing_or_zero_last_run_is_due(self):
        wa_state.save(
            self.loop_path,
            {"last_run": {"directory": self.NOW, "hackernews": 0}},
        )
        scan, _ = self._tick(self.NOW + 1)
        only = set(scan.call_args.args[0].only.split(","))
        self.assertIn("hackernews", only)
        self.assertIn("bluesky", only)
        self.assertNotIn("directory", only)

    def test_scan_interval_defaults_to_60_seconds(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SCAN_INTERVAL_SECONDS", None)
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 59)
            scan.assert_not_called()
            scan2, _ = self._tick(self.NOW + 60)
            only = set(scan2.call_args.args[0].only.split(","))
            self.assertIn("hackernews", only)

    def test_slow_sources_ignore_scan_interval(self):
        with patch.dict(os.environ, {"SCAN_INTERVAL_SECONDS": "15"}, clear=False):
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 15)
            only = set(scan.call_args.args[0].only.split(","))
            self.assertIn("hackernews", only)
            for slow in run_loop.SLOW_SOURCES:
                self.assertNotIn(slow, only)
            scan2, _ = self._tick(self.NOW + 300)
            only2 = set(scan2.call_args.args[0].only.split(","))
            for slow in run_loop.SLOW_SOURCES - set(run_loop.SOURCE_DEFAULT_INTERVALS):
                self.assertIn(slow, only2)
            self.assertNotIn("treg", only2)

    def test_disabled_source_excluded_from_run_scan(self):
        with patch.dict(os.environ, {"DISABLED_SOURCES": "reddit_arctic"}, clear=False):
            scan, _ = self._tick()
        scan.assert_called_once()
        only = set(scan.call_args.args[0].only.split(","))
        self.assertNotIn("reddit_arctic", only)
        expected = {name for name, _fn, _override in sources.SOURCES} - {"reddit_arctic"}
        self.assertEqual(only, expected)
        loop = wa_state.load(self.loop_path)
        self.assertEqual(set(loop["last_run"]), expected)

    def test_disabled_sources_unset_runs_all_sources(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DISABLED_SOURCES", None)
            scan, _ = self._tick()
        scan.assert_called_once()
        only = set(scan.call_args.args[0].only.split(","))
        expected = {name for name, _fn, _override in sources.SOURCES}
        self.assertEqual(only, expected)

    def test_disabled_sources_empty_runs_all_sources(self):
        with patch.dict(os.environ, {"DISABLED_SOURCES": ""}, clear=False):
            scan, _ = self._tick()
        scan.assert_called_once()
        only = set(scan.call_args.args[0].only.split(","))
        expected = {name for name, _fn, _override in sources.SOURCES}
        self.assertEqual(only, expected)

    def test_disabled_sources_whitespace_and_unknown_ignored(self):
        with patch.dict(
            os.environ,
            {"DISABLED_SOURCES": " reddit_arctic , , bogus_source "},
            clear=False,
        ):
            scan, _ = self._tick()
        scan.assert_called_once()
        only = set(scan.call_args.args[0].only.split(","))
        expected = {name for name, _fn, _override in sources.SOURCES} - {"reddit_arctic"}
        self.assertEqual(only, expected)

    def test_source_override_not_due_before_interval_and_due_after(self):
        with patch.dict(
            os.environ, {"SOURCE_INTERVAL_SECONDS": " directory = 10 "}, clear=False
        ):
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 9)
            scan.assert_not_called()
            scan2, _ = self._tick(self.NOW + 10)
            only2 = set(scan2.call_args.args[0].only.split(","))
            self.assertEqual(only2, {"directory"})
        loop = wa_state.load(self.loop_path)
        self.assertEqual(loop["last_run"]["directory"], self.NOW + 10)

    def test_source_override_larger_than_scan_interval_wins(self):
        with patch.dict(
            os.environ, {"SOURCE_INTERVAL_SECONDS": "directory=120"}, clear=False
        ):
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 60)
            only = set(scan.call_args.args[0].only.split(","))
            self.assertNotIn("directory", only)
            self.assertIn("hackernews", only)
            scan2, _ = self._tick(self.NOW + 120)
            only2 = set(scan2.call_args.args[0].only.split(","))
            self.assertIn("directory", only2)

    def test_fast_interval_scenario_with_directory_override(self):
        with patch.dict(
            os.environ,
            {"SCAN_INTERVAL_SECONDS": "15", "SOURCE_INTERVAL_SECONDS": "directory=5"},
            clear=False,
        ):
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 5)
            only = set(scan.call_args.args[0].only.split(","))
            self.assertEqual(only, {"directory"})
            scan2, _ = self._tick(self.NOW + 10)
            only2 = set(scan2.call_args.args[0].only.split(","))
            self.assertEqual(only2, {"directory"})
            scan3, _ = self._tick(self.NOW + 15)
            only3 = set(scan3.call_args.args[0].only.split(","))
            self.assertIn("directory", only3)
            self.assertIn("hackernews", only3)
            for slow in run_loop.SLOW_SOURCES:
                self.assertNotIn(slow, only3)
            scan4, _ = self._tick(self.NOW + 300)
            only4 = set(scan4.call_args.args[0].only.split(","))
            for slow in run_loop.SLOW_SOURCES - set(run_loop.SOURCE_DEFAULT_INTERVALS):
                self.assertIn(slow, only4)
            self.assertNotIn("treg", only4)

    def test_source_override_unknown_and_invalid_ignored(self):
        with patch.dict(
            os.environ,
            {
                "SOURCE_INTERVAL_SECONDS": (
                    " bogus=5 , directory=abc , hackernews=0 , bluesky=-5 , "
                    "mastodon , =10 , github= , searx=nan , lemmy=inf "
                )
            },
            clear=False,
        ):
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 60)
        only = set(scan.call_args.args[0].only.split(","))
        for fast in ("directory", "hackernews", "bluesky", "mastodon", "lemmy"):
            self.assertIn(fast, only)
        for slow in ("github", "searx"):
            self.assertNotIn(slow, only)

    def test_disabled_source_with_override_not_scanned(self):
        with patch.dict(
            os.environ,
            {
                "DISABLED_SOURCES": "directory",
                "SOURCE_INTERVAL_SECONDS": "directory=10",
            },
            clear=False,
        ):
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 10)
            scan.assert_not_called()
            scan2, _ = self._tick(self.NOW + 60)
        only = set(scan2.call_args.args[0].only.split(","))
        self.assertNotIn("directory", only)
        self.assertIn("hackernews", only)
        loop = wa_state.load(self.loop_path)
        self.assertNotIn("directory", loop["last_run"])

    def test_no_source_override_keeps_existing_behavior(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SOURCE_INTERVAL_SECONDS", None)
            self._tick(self.NOW)
            scan, _ = self._tick(self.NOW + 60)
            only = set(scan.call_args.args[0].only.split(","))
            self.assertIn("directory", only)
            self.assertNotIn("github", only)
            scan2, _ = self._tick(self.NOW + 300)
            only2 = set(scan2.call_args.args[0].only.split(","))
            self.assertIn("directory", only2)
            self.assertIn("github", only2)

    def test_all_sources_disabled_skips_run_scan(self):
        all_names = ",".join(name for name, _fn, _override in sources.SOURCES)
        with patch.dict(os.environ, {"DISABLED_SOURCES": all_names}, clear=False):
            scan, rc = self._tick()
        scan.assert_not_called()
        rc.assert_called_once()
        self.assertEqual(wa_state.load(self.loop_path), {})

    def test_tick_propagates_run_scan_exception(self):
        def boom(args):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self._tick(run_scan=boom)
        self.assertEqual(wa_state.load(self.loop_path), {})

    def _isolate_root_logging(self):
        root = logging.getLogger()
        old_handlers = root.handlers[:]
        old_level = root.level
        root.handlers.clear()

        def restore():
            root.handlers[:] = old_handlers
            root.setLevel(old_level)

        self.addCleanup(restore)

    def test_main_catches_tick_exception_and_sleeps(self):
        self._isolate_root_logging()
        calls = []

        def fake_tick(now):
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError("boom")
            raise KeyboardInterrupt

        err = io.StringIO()
        with patch.object(run_loop, "tick", fake_tick), patch.object(
            run_loop.time, "sleep"
        ) as sleep, patch.dict(
            os.environ, {"SCAN_INTERVAL_SECONDS": "60"}, clear=False
        ), contextlib.redirect_stderr(err):
            with self.assertRaises(KeyboardInterrupt):
                run_loop.main()
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once_with(60.0)
        self.assertIn("boom", err.getvalue())

    def test_main_sleep_uses_smallest_source_override(self):
        self._isolate_root_logging()
        calls = []

        def fake_tick(now):
            calls.append(now)
            if len(calls) == 2:
                raise KeyboardInterrupt

        with patch.object(run_loop, "tick", fake_tick), patch.object(
            run_loop.time, "sleep"
        ) as sleep, patch.dict(
            os.environ,
            {
                "SCAN_INTERVAL_SECONDS": "30",
                "SOURCE_INTERVAL_SECONDS": "directory=10,bluesky=20",
            },
            clear=False,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_loop.main()
        sleep.assert_called_once_with(10.0)

    def test_main_sleep_keeps_interval_when_overrides_are_larger(self):
        self._isolate_root_logging()
        calls = []

        def fake_tick(now):
            calls.append(now)
            if len(calls) == 2:
                raise KeyboardInterrupt

        with patch.object(run_loop, "tick", fake_tick), patch.object(
            run_loop.time, "sleep"
        ) as sleep, patch.dict(
            os.environ,
            {
                "SCAN_INTERVAL_SECONDS": "30",
                "SOURCE_INTERVAL_SECONDS": "directory=120",
            },
            clear=False,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_loop.main()
        sleep.assert_called_once_with(30.0)

    def test_main_configures_logging_for_warnings(self):
        self._isolate_root_logging()
        err = io.StringIO()

        def fake_tick(now):
            logging.getLogger("run_loop").warning("boom")
            raise KeyboardInterrupt

        with patch.object(run_loop, "tick", fake_tick), patch.object(
            run_loop.time, "sleep"
        ), patch.dict(
            os.environ, {"SCAN_INTERVAL_SECONDS": "60"}, clear=False
        ), contextlib.redirect_stderr(err):
            with self.assertRaises(KeyboardInterrupt):
                run_loop.main()
        output = err.getvalue()
        self.assertIn("WARNING", output)
        self.assertIn("run_loop: boom", output)
        self.assertRegex(output, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    def test_tick_rechecks_and_saves_sent(self):
        wa_state.save(
            self.sent_path,
            {
                "AbCdEf1234": {
                    "message_id": "m1",
                    "sent_at": self.NOW - 1000,
                    "last_checked_at": self.NOW - 300,
                    "reacted": False,
                }
            },
        )
        seen = {}

        def fake_recheck(now, sent):
            seen["now"] = now
            seen["codes"] = set(sent)
            sent["AbCdEf1234"]["last_checked_at"] = now
            return sent

        self._tick(recheck=fake_recheck)
        self.assertEqual(seen, {"now": self.NOW, "codes": {"AbCdEf1234"}})
        self.assertEqual(
            wa_state.load(self.sent_path)["AbCdEf1234"]["last_checked_at"], self.NOW
        )

    def test_tick_keeps_entries_added_by_run_scan(self):
        def fake_run_scan(args):
            sent = wa_state.load(self.sent_path)
            sent["NewCode123"] = {
                "message_id": "m-new",
                "chat_id": "123@g.us",
                "sent_at": self.NOW,
                "last_checked_at": self.NOW,
                "reacted": False,
            }
            wa_state.save(self.sent_path, sent)
            return 0

        self._tick(run_scan=fake_run_scan)
        self.assertIn("NewCode123", wa_state.load(self.sent_path))

    def test_pending_drained_before_run_scan(self):
        wa_state.save(
            self.pending_path,
            {"OldCode123": {"url": "u", "sources": [], "found_at": self.NOW - 31 * 60}},
        )
        seen = {}

        def fake_run_scan(args):
            seen.update(wa_state.load(self.pending_path))
            return 0

        self._tick(run_scan=fake_run_scan)
        self.assertEqual(seen, {})

    def test_failing_source_escalates_backoff_to_cap(self):
        fail = self._result_scan({"ok": False, "retry_after": None})
        delays = [30, 60, 120, 240, 480, 600, 600]
        with self._only_source_env("directory"):
            t = self.NOW
            for delay in delays:
                scan, _ = self._tick(t, run_scan=fail)
                scan.assert_called_once()
                self.assertEqual(scan.call_args.args[0].only, "directory")
                early, _ = self._tick(t + delay - 1, run_scan=fail)
                early.assert_not_called()
                t += delay

    def test_success_resets_backoff(self):
        fail = self._result_scan({"ok": False, "retry_after": None})
        ok = self._result_scan({"ok": True})
        with self._only_source_env("directory"):
            self._tick(self.NOW, run_scan=fail)
            scan, _ = self._tick(self.NOW + 30, run_scan=fail)
            scan.assert_called_once()
            scan, _ = self._tick(self.NOW + 90, run_scan=ok)
            scan.assert_called_once()
            scan, _ = self._tick(self.NOW + 95, run_scan=fail)
            scan.assert_called_once()
            early, _ = self._tick(self.NOW + 124, run_scan=fail)
            early.assert_not_called()
            again, _ = self._tick(self.NOW + 125, run_scan=fail)
            again.assert_called_once()

    def test_retry_after_honored(self):
        fail = self._result_scan({"ok": False, "retry_after": 120})
        with self._only_source_env("directory"):
            scan, _ = self._tick(self.NOW, run_scan=fail)
            scan.assert_called_once()
            early, _ = self._tick(self.NOW + 119, run_scan=fail)
            early.assert_not_called()
            retry, _ = self._tick(self.NOW + 120, run_scan=fail)
            retry.assert_called_once()

    def test_http_429_retry_after_flows_from_run_scan_to_backoff(self):
        calls = []

        def failing(now, env):
            calls.append(now)
            raise urllib.error.HTTPError(
                "https://example.invalid/passes",
                429,
                "Too Many Requests",
                {"Retry-After": "45"},
                None,
            )

        self._tick_with_source(failing, self.NOW)
        self.assertEqual(len(calls), 1)
        self._tick_with_source(failing, self.NOW + 44)
        self.assertEqual(len(calls), 1)
        self._tick_with_source(failing, self.NOW + 45)
        self.assertEqual(len(calls), 2)

    def test_http_429_retry_after_http_date_honored(self):
        calls = []

        def failing(now, env):
            calls.append(now)
            raise urllib.error.HTTPError(
                "https://example.invalid/passes",
                429,
                "Too Many Requests",
                {"Retry-After": formatdate(time.time() + 60, usegmt=True)},
                None,
            )

        self._tick_with_source(failing, self.NOW)
        self.assertEqual(len(calls), 1)
        self._tick_with_source(failing, self.NOW + 30)
        self.assertEqual(len(calls), 1)
        self._tick_with_source(failing, self.NOW + 65)
        self.assertEqual(len(calls), 2)

    def test_generic_fetch_error_backs_off_without_retry_after(self):
        calls = []

        def failing(now, env):
            calls.append(now)
            raise TimeoutError("timed out")

        self._tick_with_source(failing, self.NOW)
        self.assertEqual(len(calls), 1)
        self._tick_with_source(failing, self.NOW + 29)
        self.assertEqual(len(calls), 1)
        self._tick_with_source(failing, self.NOW + 30)
        self.assertEqual(len(calls), 2)

    def test_successful_scan_reports_ok_and_clears_backoff(self):
        wa_state.save(
            self.loop_path,
            {
                "last_run": {"directory": self.NOW},
                "source_backoff": {
                    "directory": {"failures": 3, "until": self.NOW + 100}
                },
            },
        )

        def ok(now, env):
            return []

        self._tick_with_source(ok, self.NOW + 100)
        loop = wa_state.load(self.loop_path)
        self.assertNotIn("source_backoff", loop)


if __name__ == "__main__":
    unittest.main()
