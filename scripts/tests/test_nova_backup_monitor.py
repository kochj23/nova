#!/usr/bin/env python3
"""Tests for nova_backup_monitor.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import os
import re
import subprocess
import sys
import time
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_backup_monitor.py"
SRC = SCRIPT.read_text()


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    notify_stub = types.ModuleType("nova_notify")
    notify_stub.notify = MagicMock()
    with patch.dict(sys.modules, {"nova_notify": notify_stub}):    # bound at import; sys.modules restored after
        spec.loader.exec_module(mod)
    return mod


bm = _load("backup_monitor_under_test", SCRIPT)
# Module-level stubs: PG and the notification bus must never be reached. Both are module attributes
# of the loaded copy (not the shared psycopg2 / nova_notify modules), so nothing leaks across files.
bm.psycopg2 = types.SimpleNamespace(connect=MagicMock(side_effect=AssertionError("unmocked psycopg2.connect")))


class _Cur:
    """Cursor stub: answers `max(ts)` and the latest-run row per job prefix; records every statement."""
    def __init__(self, last=None, latest=None):
        self.last, self.latest = last or {}, latest or {}
        self.sql, self._row = [], None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        prefix = params[0].rstrip("%")
        if "max(ts)" in sql:
            self._row = (self.last.get(prefix),)
        else:
            # rc, ok + job, elapsed_s, files, bytes, errors
            self._row = self.latest.get(prefix, (0, True)) + (prefix + ":incremental", 2193, 90, 299853402, 0)

    def fetchone(self):
        return self._row


def _conn(cur):
    c = types.SimpleNamespace(cursor=lambda: cur, autocommit=False, closed=False)
    c.close = lambda: setattr(c, "closed", True)
    return c


def _ago(hours):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _check(cur, notify=None):
    """Run check() against a cursor stub; returns (issues, notify mock, stdout)."""
    n = notify if notify is not None else MagicMock()
    conn = _conn(cur)
    buf = io.StringIO()
    with patch.object(bm.psycopg2, "connect", MagicMock(return_value=conn)) as connect, \
         patch.object(bm.nova_notify, "notify", n), patch.object(bm.time, "sleep"), redirect_stdout(buf):
        issues = bm.check()
    connect.assert_called_once_with(bm.DSN, connect_timeout=10)
    return issues, n, buf.getvalue(), conn


class TestSecurity(unittest.TestCase):
    def test_no_hardcoded_credentials(self):
        pat = re.compile(r"(api[_-]?key|password|secret|token)\s*=\s*['\"][A-Za-z0-9+/]{16,}['\"]", re.I)
        self.assertIsNone(pat.search(SRC))
        self.assertNotIn("password", bm.DSN)                       # pg auth via ~/.pgpass, never in source

    def test_sql_is_parameterized_and_read_only(self):
        self.assertIsNone(re.search(r'execute\(\s*f"', SRC))
        self.assertIsNone(re.search(r"execute\([^)]*%\s*\(", SRC))
        self.assertIsNone(re.search(r"\b(INSERT INTO|UPDATE|DELETE FROM|DROP|TRUNCATE)\b", SRC))
        cur = _Cur(last={p: _ago(1) for p in bm.JOBS})
        _check(cur)
        for sql, params in cur.sql:
            self.assertIn("%s", sql)
            self.assertEqual(len(params), 1)
            self.assertTrue(params[0].endswith("%"))                 # the LIKE pattern is a bound value, not spliced

    def test_job_names_never_reach_the_sql_text(self):
        with patch.dict(bm.JOBS, {"evil'; DROP TABLE telemetry.backup_runs; --": 1}, clear=True):
            cur = _Cur(last={"evil'; DROP TABLE telemetry.backup_runs; --": _ago(1)})
            _check(cur)
        self.assertTrue(all("DROP" not in sql for sql, _ in cur.sql))


class TestPerformance(unittest.TestCase):
    def test_check_fast_across_10k_jobs(self):
        jobs = {f"nova-backup:job{i}": 36 for i in range(10_000)}
        cur = _Cur(last={p: _ago(1) for p in jobs})
        with patch.dict(bm.JOBS, jobs, clear=True):
            t0 = time.perf_counter()
            issues, n, _, _ = _check(cur)
            dt = time.perf_counter() - t0
        self.assertLess(dt, 3.0)
        self.assertEqual(issues, [])
        self.assertEqual(len(cur.sql), 20_000)                        # exactly two bounded queries per job
        self.assertEqual(n.call_count, 1)                             # one digest, not 10k notifications


class TestRetry(unittest.TestCase):
    def test_pg_connect_failure_is_one_shot_and_raises(self):
        # check()/psycopg2.connect — 3 attempts (5 s / 10 s); then the OSError escapes so launchd sees a
        # non-zero exit rather than a silent "healthy" (no safe default is possible without the table)
        connect = MagicMock(side_effect=OSError("pg-primary unreachable"))
        with patch.object(bm.psycopg2, "connect", connect), patch.object(bm.time, "sleep"):
            with self.assertRaises(OSError):
                bm.check()
        self.assertEqual(connect.call_count, 3)

    def test_notify_failure_fails_open_to_stdout(self):
        # emit() — nova_notify.notify is tried 3x (2 s / 4 s); then the failure and the line go to stdout
        n = MagicMock(side_effect=RuntimeError("bus down"))
        buf = io.StringIO()
        with patch.object(bm.nova_notify, "notify", n), patch.object(bm.time, "sleep"), redirect_stdout(buf):
            bm.emit("Backups healthy", "nas: 1.0h ago", "info", "backup-digest")
        self.assertEqual(n.call_count, 3)
        self.assertIn("notify failed after 3 tries: bus down", buf.getvalue())
        self.assertEqual(buf.getvalue().strip().splitlines()[-1], "[info] Backups healthy: nas: 1.0h ago")

    def test_notify_failure_inside_check_still_returns_issues(self):
        cur = _Cur(last={p: None for p in bm.JOBS})
        issues, n, out, _ = _check(cur, notify=MagicMock(side_effect=RuntimeError("bus down")))
        self.assertEqual(len(issues), len(bm.JOBS))
        self.assertEqual(out.count("[warning]"), len(bm.JOBS))


class TestUnit(unittest.TestCase):
    def test_emit_routes_through_nova_notify_with_backup_category(self):
        n = MagicMock()
        with patch.object(bm.nova_notify, "notify", n), redirect_stdout(io.StringIO()) as buf:
            bm.emit("t", "b", "warning", "k")
        n.assert_called_once_with(title="t", body="b", level="warning", category="backup", source=bm.SOURCE, dedup_key="k")
        self.assertEqual(buf.getvalue(), "")

    def test_emit_without_nova_notify_prints(self):
        buf = io.StringIO()
        with patch.object(bm, "nova_notify", None), redirect_stdout(buf):
            bm.emit("t", "b", "critical", "k")
        self.assertEqual(buf.getvalue().strip(), "[critical] t: b")

    def test_jobs_table_shape(self):
        self.assertEqual(set(bm.JOBS), {"nova-backup:nas", "nova-backup:external"})
        self.assertTrue(all(isinstance(h, int) and h > 0 for h in bm.JOBS.values()))
        self.assertEqual(bm.SOURCE, "nova-backup-monitor")


class TestIntegration(unittest.TestCase):
    def test_synology_gate_suppresses_only_synology_jobs(self):
        # Monthly cold replica: the Synology agent's jobs must not alarm while it is deliberately off,
        # but non-Synology backups must still alarm. The gate is syn_off, from nova_synology_power.
        def run(syn_off):
            cur = _Cur(last={})   # no successful runs recorded -> would warn for every job without the gate
            n = MagicMock()
            with patch.object(bm.psycopg2, "connect", MagicMock(return_value=_conn(cur))), \
                 patch.object(bm.nova_notify, "notify", n), patch.object(bm.time, "sleep"), \
                 redirect_stdout(io.StringIO()):
                issues = bm.check(syn_off=syn_off)
            return {p for p, _, _ in issues}, n
        on_prefixes, on_n = run(True)
        off_prefixes, _ = run(False)
        self.assertFalse(on_prefixes & bm.SYNOLOGY_JOBS)        # gate ON -> Synology jobs skipped
        self.assertTrue(bm.SYNOLOGY_JOBS <= off_prefixes)       # gate OFF -> they alarm as usual
        self.assertTrue(any("paused" in (c.kwargs.get("title", "")).lower() for c in on_n.call_args_list))

    def test_reads_telemetry_backup_runs_with_prefix_like(self):
        cur = _Cur(last={p: _ago(1) for p in bm.JOBS})
        _check(cur)
        self.assertTrue(all("telemetry.backup_runs" in sql for sql, _ in cur.sql))
        self.assertEqual(cur.sql[0][1], ("nova-backup:nas%",))
        self.assertIn("ok = true", cur.sql[0][0])
        self.assertIn("ORDER BY ts DESC LIMIT 1", cur.sql[1][0])

    def test_staleness_thresholds_warning_then_critical(self):
        cur = _Cur(last={"nova-backup:nas": _ago(40), "nova-backup:external": _ago(80)})
        issues, n, _, _ = _check(cur)
        levels = {p: lvl for p, _, lvl in issues}
        self.assertEqual(levels, {"nova-backup:nas": "warning", "nova-backup:external": "critical"})
        self.assertIn("limit 36h", issues[0][1])
        self.assertEqual({c.kwargs["dedup_key"] for c in n.call_args_list},
                         {"backup-stale:nova-backup:nas", "backup-stale:nova-backup:external"})

    def test_connection_is_autocommit_and_closed(self):
        cur = _Cur(last={p: _ago(1) for p in bm.JOBS})
        _, _, _, conn = _check(cur)
        self.assertTrue(conn.autocommit)
        self.assertTrue(conn.closed)


class TestFunctional(unittest.TestCase):
    def test_golden_path_all_healthy_posts_a_single_digest(self):
        cur = _Cur(last={"nova-backup:nas": _ago(1), "nova-backup:external": _ago(2.5)})
        issues, n, out, _ = _check(cur)
        self.assertEqual(issues, [])
        n.assert_called_once()
        kw = n.call_args.kwargs
        self.assertEqual((kw["title"], kw["level"], kw["dedup_key"]), ("Backups healthy", "info", "backup-digest"))
        self.assertEqual(kw["body"], ("nas (incremental): 1.0h ago · 90 files, 299.9 MB in 36m33s · 0 errors\n"
             "external (incremental): 2.5h ago · 90 files, 299.9 MB in 36m33s · 0 errors"))
        self.assertEqual(out, "")

    def test_never_succeeded_job_warns(self):
        cur = _Cur(last={"nova-backup:nas": _ago(1), "nova-backup:external": None})
        issues, n, _, _ = _check(cur)
        self.assertEqual(issues, [("nova-backup:external", "no successful run ever recorded", "warning")])
        n.assert_called_once()
        self.assertEqual(n.call_args.kwargs["title"], "Backup stale/failed: external")
        self.assertNotIn("Backups healthy", [c.kwargs["title"] for c in n.call_args_list])

    def test_recent_failed_run_is_surfaced_despite_older_success(self):
        cur = _Cur(last={p: _ago(1) for p in bm.JOBS}, latest={"nova-backup:nas": (23, False)})
        issues, n, _, _ = _check(cur)
        self.assertEqual(issues, [("nova-backup:nas", "most recent run FAILED (rc=23)", "warning")])
        self.assertEqual(n.call_args.kwargs["dedup_key"], "backup-stale:nova-backup:nas")

    def test_error_path_exit_code_contract(self):
        # __main__ maps a non-empty issue list to exit 1 — the same expression, evaluated here
        self.assertIn("sys.exit(1 if (_issues or _missed or _dumps) else 0)", SRC)
        cur = _Cur(last={p: None for p in bm.JOBS})
        issues, _, _, _ = _check(cur)
        self.assertEqual(1 if issues else 0, 1)


class _NightCur:
    """Cursor stub for check_nightly(): last successful ended_at (epoch ms) per task id."""
    def __init__(self, last_ms):
        self.last_ms, self.sql, self._row = last_ms, [], None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        v = self.last_ms.get(params[0], "absent")
        self._row = (None, 0) if v == "absent" else (v, 5)

    def fetchone(self):
        return self._row


def _nightly(last_ms):
    cur, n = _NightCur(last_ms), MagicMock()
    conn = _conn(cur)
    with patch.object(bm.psycopg2, "connect", MagicMock(return_value=conn)), \
         patch.object(bm.nova_notify, "notify", n), patch.object(bm.time, "sleep"), redirect_stdout(io.StringIO()):
        issues = bm.check_nightly()
    return issues, n, cur, conn


def _ms_ago(h):
    return (time.time() - h * 3600) * 1000


class TestMissedNight(unittest.TestCase):
    """Little Mister, 2026-10-15 (#34): a skipped 02:00 pg_backup must alarm the next morning."""

    def test_all_fresh_is_silent(self):
        issues, n, cur, conn = _nightly({t: _ms_ago(3) for t in bm.NIGHTLY})
        self.assertEqual(issues, [])
        n.assert_not_called()
        self.assertTrue(conn.closed)
        self.assertTrue(all("scheduler_runs" in q and "%s" in q for q, _ in cur.sql))

    def test_one_missed_night_warns_two_is_critical(self):
        last = {t: _ms_ago(3) for t in bm.NIGHTLY}
        last["pg_backup"] = _ms_ago(30)
        issues, n, _, _ = _nightly(last)
        self.assertEqual([(t, lvl) for t, _, lvl in issues], [("pg_backup", "warning")])
        self.assertIn("missed night", issues[0][1])
        self.assertEqual(n.call_args.kwargs["dedup_key"], "backup-missed:pg_backup")
        last["pg_backup"] = _ms_ago(60)
        issues, _, _, _ = _nightly(last)
        self.assertEqual(issues[0][2], "critical")

    def test_never_succeeded_warns(self):
        issues, _, _, _ = _nightly({t: None for t in bm.NIGHTLY})
        self.assertEqual({t for t, _, _ in issues}, set(bm.NIGHTLY))

    def test_not_yet_scheduled_is_skipped_not_alarmed(self):
        issues, n, _, _ = _nightly({})
        self.assertEqual(issues, [])
        n.assert_not_called()

    def test_pg_backup_is_watched_nightly(self):
        self.assertLessEqual(bm.NIGHTLY["pg_backup"], 26)


class TestFrame(unittest.TestCase):
    def test_import_never_runs_check(self):
        self.assertIn('if __name__ == "__main__":', SRC)
        r = subprocess.run([sys.executable, "-c", "import nova_backup_monitor"], cwd=str(SCRIPTS),
                           capture_output=True, text=True, timeout=30, env={**os.environ, "NOVA_TEST_QUIET": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "")

    def test_module_surface(self):
        self.assertTrue(callable(bm.check) and callable(bm.emit))


if __name__ == "__main__":
    unittest.main()


class TestCheckDumps(unittest.TestCase):
    """Per-DB missed-night alarm (queue #3573): newest ok pg-dump:<db> row vs DUMPS limit."""
    def _run(self, ages):
        cur = MagicMock(); cur.__enter__.return_value = cur
        cur.fetchone.side_effect = [(ages[db],) for db in bm.DUMPS]
        n = MagicMock()
        with patch.object(bm.psycopg2, "connect", MagicMock(return_value=_conn(cur))), \
             patch.object(bm.nova_notify, "notify", n), redirect_stdout(io.StringIO()):
            issues = bm.check_dumps()
        for call in cur.execute.call_args_list:
            self.assertIn("%s", call.args[0])
        return issues, n

    def test_fresh_is_quiet(self):
        issues, n = self._run({db: 3.0 for db in bm.DUMPS})
        self.assertEqual(issues, []); n.assert_not_called()

    def test_missed_night_alarms(self):
        ages = {db: 3.0 for db in bm.DUMPS}; ages["nova_ops"] = 30.0
        issues, n = self._run(ages)
        self.assertEqual([(d, lvl) for d, _, lvl in issues], [("nova_ops", "warning")])
        self.assertEqual(n.call_args.kwargs["dedup_key"], "backup-missed:pg-dump:nova_ops")

    def test_never_recorded_and_very_stale(self):
        ages = {db: None for db in bm.DUMPS}; ages["nova_ops"] = 60.0
        issues, _ = self._run(ages)
        self.assertIn(("nova_ops", "critical"), [(d, lvl) for d, _, lvl in issues])
        self.assertEqual(len(issues), len(bm.DUMPS))
