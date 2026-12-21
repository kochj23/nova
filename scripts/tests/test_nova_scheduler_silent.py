#!/usr/bin/env python3
"""Tests for nova_scheduler_silent.py — the watchdog that pages when a scheduler stops starting runs
(docs/postmortems/2026-12-scheduler-outage.md). unittest only. Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import re
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_scheduler_silent.py"
SRC = SCRIPT.read_text()

spec = importlib.util.spec_from_file_location("sched_silent_t", SCRIPT)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

STUDIO = "scheduler:\n  tick: 1\ntasks:\n  only_studio:      # comment\n    script: a.py\n  both:\n    script: b.py\n  llm-ping:\n    script: c.py\n"
CORE = "tasks:\n  only_core:\n    script: d.py\n  both:\n    script: b.py\n"
NOW_MS = 1_800_000_000_000


class _Cur:
    """Answers last_start_ms per scheduler from `last` ({first task id: ms}); records every statement."""
    def __init__(self, last):
        self.last = last; self.stmts = []; self._row = None

    def execute(self, sql, params=None):
        self.stmts.append((" ".join(sql.split()), params))
        if sql.lstrip().startswith("SELECT"):
            ids = params[0]
            v = next((self.last[i] for i in ids if i in self.last), None)
            self._row = (v,) if v is not None else None

    def fetchone(self):
        return self._row


def _run(last, argv=(), notify_ok=True):
    cur = _Cur(last); conn = MagicMock(); conn.cursor.return_value = cur
    notify = MagicMock(return_value=notify_ok)
    files = {"scheduler.yaml": STUDIO, "scheduler-core.yaml": CORE}
    with patch.object(w.Path, "read_text", lambda self: files[self.name]), \
            patch.object(w.time, "time", return_value=NOW_MS / 1000), \
            redirect_stdout(io.StringIO()) as out:
        rc = w.main(list(argv), notify=notify, connect=MagicMock(return_value=conn))
    return rc, cur, notify, out.getvalue()


def ago(minutes):
    return NOW_MS - int(minutes * 60000)


class TestSecurity(unittest.TestCase):
    def test_no_credentials_home_paths_or_string_built_sql(self):
        self.assertIsNone(re.search(r"(password|secret|token)\s*=\s*['\"]\w{8,}", SRC, re.I))
        self.assertNotIn("/Users/", SRC); self.assertNotIn("/home/", SRC)
        self.assertIsNone(re.search(r'execute\(\s*f"', SRC))

    def test_a_made_up_timestamp_can_never_page(self):
        for argv in (["--pretend", "mac-studio=45"], ["--as-of", "2026-12-15 10:00"]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                _run({}, argv)


class TestUnit(unittest.TestCase):
    def test_task_ids_reads_only_the_tasks_block(self):
        self.assertEqual(w.task_ids(STUDIO), {"only_studio", "both", "llm-ping"})
        self.assertEqual(w.task_ids("scheduler:\n  tick: 1\n"), set())

    def test_own_tasks_drops_what_both_schedulers_run(self):
        self.assertEqual(w.own_tasks({"s": STUDIO, "c": CORE}), {"s": ["llm-ping", "only_studio"], "c": ["only_core"]})

    def test_verdict_edges(self):
        self.assertEqual(w.verdict(ago(w.SILENT_MIN), NOW_MS), ("up", float(w.SILENT_MIN)))
        self.assertEqual(w.verdict(ago(w.SILENT_MIN + 1), NOW_MS)[0], "down")
        self.assertEqual(w.verdict(None, NOW_MS), ("down", None))

    def test_threshold_clears_the_longest_normal_quiet_stretch(self):
        self.assertGreater(w.SILENT_MIN, 17.5)      # the 03:00 batch, measured 2026-11-21..12-21
        self.assertLessEqual(w.SILENT_MIN, 30)

    def test_page_declares_impact_so_the_page_rule_pages(self):
        p = w.page_for("mac-studio", 45.0, now=0)
        self.assertEqual((p["level"], p["meta"]["impact"]), ("critical", "jordan"))
        self.assertIn("45 minutes ago", p["body"])
        self.assertEqual(p["dedup_key"], "scheduler-silent:mac-studio:0")
        self.assertIn("no run on record", w.page_for("x", None)["body"])

    def test_repage_at_most_once_per_window(self):
        k = [w.page_for("s", 30, now=t)["dedup_key"] for t in (0, w.REPAGE_H * 3600 - 1, w.REPAGE_H * 3600)]
        self.assertEqual(k[0], k[1]); self.assertNotEqual(k[1], k[2])


class TestIntegration(unittest.TestCase):
    def test_page_rule_in_alert_triage_pages_on_this_payload(self):
        try:
            import nova_alert_triage as t
        except Exception as e:                       # its own imports are not on every box
            self.skipTest(f"nova_alert_triage not importable here: {e}")
        p = w.page_for("mac-studio", 45.0)
        self.assertEqual(t.page_class(p["title"], p["level"], p["category"], p["meta"])[0], "page")
        # the alerts raised during the outage carried no impact and were filed as tickets
        self.assertEqual(t.page_class("Keystone DOWN: Scheduler", "critical", "core-liveness", {})[0], "ticket")

    def test_query_is_per_scheduler_not_the_whole_table(self):
        _, cur, _, _ = _run({"only_studio": ago(1), "only_core": ago(1)})
        selects = [(s, p) for s, p in cur.stmts if s.startswith("SELECT")]
        self.assertEqual(len(selects), 2)
        self.assertTrue(all("task_id = ANY(%s)" in s and "LIMIT 1" in s for s, _ in selects))
        self.assertEqual(sorted(p[0] for _, p in selects), [["llm-ping", "only_studio"], ["only_core"]])


class TestFunctional(unittest.TestCase):
    def test_both_running_writes_two_up_rows_and_pages_nobody(self):
        rc, cur, notify, out = _run({"only_studio": ago(2), "only_core": ago(1)})
        rows = [p for s, p in cur.stmts if s.startswith("INSERT INTO health_checks")]
        self.assertEqual([(r[0], r[2]) for r in rows], [("mac-studio", "up"), ("nova-core", "up")])
        self.assertEqual(rc, 0); notify.assert_not_called()

    def test_the_outage_shape_one_silent_one_busy_pages_for_the_silent_one(self):
        # 2026-12-14: nova-core kept writing scheduler_runs every few seconds while the Studio started nothing
        rc, cur, notify, out = _run({"only_studio": ago(45), "only_core": ago(0.1)})
        self.assertEqual(rc, 1)
        notify.assert_called_once()
        self.assertIn("mac-studio", notify.call_args.args[0])
        self.assertEqual(notify.call_args.kwargs["meta"]["impact"], "jordan")
        rows = [p for s, p in cur.stmts if s.startswith("INSERT INTO health_checks")]
        self.assertEqual([(r[0], r[2]) for r in rows], [("mac-studio", "down"), ("nova-core", "up")])

    def test_no_run_on_record_is_silence(self):
        rc, _, notify, _ = _run({"only_core": ago(1)})
        self.assertEqual(rc, 1); self.assertIn("mac-studio", notify.call_args.args[0])

    def test_simulated_stale_timestamp_dry_run_shows_the_page_and_writes_nothing(self):
        rc, cur, notify, out = _run({"only_studio": ago(1), "only_core": ago(1)}, ["--dry-run", "--pretend", "mac-studio=45"])
        self.assertEqual(rc, 1)
        self.assertIn("WOULD PAGE", out); self.assertIn("mac-studio: down", out); self.assertIn("nova-core: up", out)
        notify.assert_not_called()
        self.assertFalse([s for s, _ in cur.stmts if s.startswith("INSERT")])

    def test_undelivered_page_is_said_out_loud(self):
        _, _, _, out = _run({"only_studio": ago(45), "only_core": ago(1)}, notify_ok=False)
        self.assertIn("NOT delivered", out)


class TestFrame(unittest.TestCase):
    def test_import_never_runs_main_and_units_run_it_outside_both_schedulers(self):
        self.assertIn('if __name__ == "__main__":', SRC)
        unit = (SCRIPTS.parent / "deploy" / "systemd" / "nova-scheduler-silent.service").read_text()
        timer = (SCRIPTS.parent / "deploy" / "systemd" / "nova-scheduler-silent.timer").read_text()
        self.assertIn("nova_scheduler_silent.py", unit); self.assertIn("OnUnitActiveSec=2min", timer)
        for cfg in ("scheduler.yaml", "scheduler-core.yaml"):   # a watchdog its own subject schedules stops with it
            self.assertNotIn("nova_scheduler_silent", (SCRIPTS.parent / "config" / cfg).read_text())


if __name__ == "__main__":
    unittest.main()
