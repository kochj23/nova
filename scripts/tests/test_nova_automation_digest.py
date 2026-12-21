#!/usr/bin/env python3
"""Tests for nova_automation_digest.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude).
Offline: the engine log is a temp file and the notify bus is mocked."""
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_automation_digest.py"
SRC = SCRIPT.read_text()
TMP = Path(tempfile.mkdtemp(prefix="automation-digest-test-"))

import nova_automation_digest as dg  # noqa: E402
import nova_notify  # noqa: E402

dg.LOG_FILE = TMP / "nova_automation.log"


def _line(rule, days_ago=0.0, **extra):
    rec = {"ts": (datetime.now() - timedelta(days=days_ago)).isoformat(), "rule": rule, **extra, "action": "x"}
    return f"[automation 2026-01-01 00:00:00] [INFO] FIRED {json.dumps(rec)}\n"


def _week():
    off = _line("presence_devices_off", 1, room="patio", writes=1, confirmed=1, failed=0)
    return [off, off,                                              # the engine log holds every line twice
            _line("presence_devices_on", 2, room="office", writes=5, confirmed=3, failed=2),
            _line("presence_lights", 3, room="kitchen", writes=3, confirmed=0, failed=1),
            _line("presence_devices_shadow", 1, room="patio"),
            _line("presence_devices_off", 30, room="patio", writes=1, confirmed=1, failed=0),   # too old
            "[automation 2026-01-01 00:00:00] [INFO] RULE presence_devices: patio occupied\n",
            "[automation 2026-01-01 00:00:00] [INFO] FIRED {torn json\n"]


def _run(argv, notify):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(nova_notify, "notify", notify), patch.object(dg.time, "sleep"), \
            redirect_stdout(out), redirect_stderr(err):
        rc = dg.main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestSecurity(unittest.TestCase):
    def test_no_credentials_or_personal_paths_in_source(self):
        self.assertIsNone(re.search(r"(api[_-]?key|password|secret|token)\s*=\s*['\"]", SRC, re.I))
        self.assertNotIn(str(Path.home()), SRC)
        self.assertNotRegex(SRC, r"[\w.]+@[\w-]+\.(com|net)")

    def test_log_content_is_data_never_executed(self):
        self.assertNotRegex(SRC, r"\b(eval|exec|os\.system|subprocess)\b")
        hostile = '[x] [INFO] FIRED {"ts": "' + datetime.now().isoformat() + '", "rule": "__import__(\'os\')", "writes": "9"}\n'
        self.assertEqual(dg.summarize(dg.firings([hostile], datetime.now() - timedelta(days=1)))["__import__('os')"]["writes"], 9)


class TestPerformance(unittest.TestCase):
    def test_ten_thousand_lines_under_a_second(self):
        lines = [_line(f"rule_{i % 7}", (i % 600) / 100, writes=2, confirmed=1, failed=1, n=i) for i in range(10_000)]
        t0 = time.perf_counter()
        summary = dg.summarize(dg.firings(lines, datetime.now() - timedelta(days=7)))
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertEqual(sum(r["fired"] for r in summary.values()), 10_000)


class TestRetry(unittest.TestCase):
    def setUp(self):
        dg.LOG_FILE.write_text("".join(_week()))

    def test_notify_retried_until_it_lands(self):
        notify = MagicMock(side_effect=[False, False, True])
        rc, _, _ = _run([], notify)
        self.assertEqual((rc, notify.call_count), (0, 3))

    def test_notify_never_landing_is_an_error_not_silence(self):
        notify = MagicMock(return_value=False)
        rc, _, err = _run([], notify)
        self.assertEqual((rc, notify.call_count), (1, dg.NOTIFY_ATTEMPTS))
        self.assertIn("notify failed", err)


class TestUnit(unittest.TestCase):
    def test_firings_dedupes_filters_by_age_and_skips_junk(self):
        recs = dg.firings(_week(), datetime.now() - timedelta(days=7))
        self.assertEqual(sorted(r["rule"] for r in recs), ["presence_devices_off", "presence_devices_on",
                                                           "presence_devices_shadow", "presence_lights"])
        self.assertEqual(dg.firings([], datetime.now()), [])

    def test_summarize_counts_per_rule(self):
        s = dg.summarize(dg.firings(_week(), datetime.now() - timedelta(days=7)))
        self.assertEqual(s["presence_devices_on"], {"fired": 1, "writes": 5, "confirmed": 3, "failed": 2})
        self.assertEqual(s["presence_devices_shadow"], {"fired": 1, "writes": 0, "confirmed": 0, "failed": 0})

    def test_render_empty_week_still_says_something(self):
        title, body = dg.render({}, 7)
        self.assertIn("0 rule firings", title)
        self.assertIn("No rule fired", body)


class TestIntegration(unittest.TestCase):
    def test_reads_the_line_format_the_engine_writes(self):
        engine = (SCRIPTS / "nova_automation_engine.py").read_text()
        self.assertIn('log("FIRED " + json.dumps(rec', engine)       # same marker, same payload
        self.assertIn("nova_automation.log", engine)
        self.assertEqual(dg.LOG_FILE.name, "nova_automation.log")
        self.assertIn("from nova_notify import notify", SRC)          # the shared notify bus, not a private sender

    def test_firings_to_render_shape(self):
        title, body = dg.render(dg.summarize(dg.firings(_week(), datetime.now() - timedelta(days=7))), 7)
        self.assertIn("4 rule firings, 3 writes FAILED", title)
        self.assertIn("• presence_devices_on: fired 1 | 5 writes: 3 confirmed, 2 failed", body)
        self.assertIn("• presence_lights: fired 1 | 3 writes: 0 confirmed, 1 failed, 2 not read back", body)
        self.assertIn("• presence_devices_shadow: fired 1\n", body + "\n")


class TestFunctional(unittest.TestCase):
    def test_golden_path_sends_one_info_notification(self):
        dg.LOG_FILE.write_text("".join(_week()))
        notify = MagicMock(return_value=True)
        rc, out, _ = _run(["--days", "7"], notify)
        self.assertEqual((rc, notify.call_count), (0, 1))
        kw = notify.call_args.kwargs
        self.assertEqual((kw["level"], kw["category"]), ("info", "automation"))
        self.assertIn("1 confirmed, 0 failed", kw["body"])
        self.assertIn(notify.call_args.args[0], out)

    def test_dry_run_sends_nothing_and_missing_log_fails_loudly(self):
        dg.LOG_FILE.write_text("".join(_week()))
        notify = MagicMock(return_value=True)
        self.assertEqual(_run(["--dry-run"], notify)[0], 0)
        dg.LOG_FILE.unlink()
        rc, _, err = _run([], notify)
        self.assertEqual(rc, 1)
        self.assertIn("cannot read the engine log", err)
        notify.assert_not_called()


class TestFrame(unittest.TestCase):
    def test_help_exits_zero(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "NOVA_TEST_QUIET": "1", "HOME": str(TMP)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--dry-run", r.stdout)


if __name__ == "__main__":
    unittest.main()
