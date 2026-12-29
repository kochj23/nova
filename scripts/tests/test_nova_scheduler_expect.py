#!/usr/bin/env python3
"""
test_nova_scheduler_expect.py — the scheduler's result contract (`expect:`).

A task may name the evidence a real run leaves behind (a fresh row, a fresh file). Exit 0 without
it is recorded as 'hollow' and handled like a failure. Database and filesystem are faked: the one
seam to the database is nova_ops_writer.fetch_exists, and files live under a temp directory.

Written by Jordan Koch (via Claude).
"""
import asyncio
import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_SCRIPTS = Path(__file__).resolve().parents[1]
_REPO = _SCRIPTS.parent
sys.path.insert(0, str(_SCRIPTS))
_TMP = tempfile.TemporaryDirectory()


def _load():
    spec = importlib.util.spec_from_file_location("sched_expect", _SCRIPTS / "nova_scheduler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.log = MagicMock()
    mod.notify = MagicMock()
    mod.nova_ops_writer = types.SimpleNamespace(
        record_run_start=MagicMock(), record_run_end=MagicMock(), close=AsyncMock(),
        fetch_exists=AsyncMock(return_value=True))
    mod.STATE_PATH = Path(_TMP.name) / "state.json"
    mod.HEARTBEAT_FILE = Path(_TMP.name) / "heartbeat"
    mod.CONFIG_PATH = Path(_TMP.name) / "scheduler.yaml"
    return mod


S = _load()
TABLE = {"table": "telemetry.ha_sensors", "column": "ts"}


class _Proc:
    def __init__(self, rc=0, out=b"ok", err=b""):
        self.returncode, self.pid, self._out, self._err = rc, 4242, out, err

    async def communicate(self):
        return self._out, self._err

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


def _sched():
    s = S.NovaScheduler()
    s.sched_cfg = {"python": "/usr/bin/python3", "tz": "America/Los_Angeles", "env": {"PATH": "/usr/bin"}}
    s.slack_cfg = {"alerts": True}
    return s


def _task(expect=None, tid="t1"):
    t = S.Task(id=tid, script="job.py", schedule="every 5m", timeout=30,
               expect=S.validate_expect(tid, expect) if expect else None)
    t._interval_s = 300
    return t


def _run(s, task, rc=0, err=b""):
    async def cse(*cmd, **kw):
        return _Proc(rc, err=err)
    with patch.object(S.asyncio, "create_subprocess_exec", side_effect=cse):
        asyncio.run(s.execute_task(task))
    return S.nova_ops_writer.record_run_end.call_args[1]


def _logged(level=None):
    return [c[0][0] for c in S.log.call_args_list if level is None or c[1].get("level") == level]


class _Base(unittest.TestCase):
    def setUp(self):
        S.log.reset_mock()
        S.notify.reset_mock()
        S.nova_ops_writer.record_run_end.reset_mock()
        S.nova_ops_writer.fetch_exists = AsyncMock(return_value=True)


class TestNoExpect(_Base):
    def test_task_without_expect_never_queries_and_is_success(self):
        s, t = _sched(), _task()
        end = _run(s, t)
        S.nova_ops_writer.fetch_exists.assert_not_called()
        self.assertEqual((end["status"], end["error_tail"], end["expect_error"]), ("success", "", ""))
        self.assertEqual((t.state.consecutive_failures, t.state.last_status), (0, "success"))

    def test_task_without_expect_fails_as_before(self):
        s, t = _sched(), _task()
        end = _run(s, t, rc=1, err=b"boom")
        self.assertEqual((end["status"], end["error_tail"]), ("failure", "boom"))
        self.assertTrue(t.state._retry_pending)            # first failure: the 60 s retry, not counted
        S.nova_ops_writer.fetch_exists.assert_not_called()


class TestTableExpect(_Base):
    def test_met_expectation_is_success(self):
        s, t = _sched(), _task(TABLE)
        before = time.time()
        end = _run(s, t)
        self.assertEqual((end["status"], end["expect_error"]), ("success", ""))
        sql, since = S.nova_ops_writer.fetch_exists.call_args[0]
        self.assertEqual(sql, "SELECT 1 FROM telemetry.ha_sensors WHERE ts >= to_timestamp($1) LIMIT 1")
        self.assertAlmostEqual(since, before - S.EXPECT_SKEW_S, delta=2)   # run start minus the skew allowance

    def test_where_is_appended_and_since_is_bound_not_interpolated(self):
        s, t = _sched(), _task({**TABLE, "where": "source = 'aqin' AND job LIKE 'pg-dump:%'"})
        _run(s, t)
        sql, since = S.nova_ops_writer.fetch_exists.call_args[0]
        self.assertTrue(sql.endswith("to_timestamp($1) AND (source = 'aqin' AND job LIKE 'pg-dump:%') LIMIT 1"))
        self.assertIsInstance(since, float)

    def test_within_looks_back_from_now_instead_of_run_start(self):
        s, t = _sched(), _task({**TABLE, "within": 3600})
        _run(s, t)
        self.assertAlmostEqual(S.nova_ops_writer.fetch_exists.call_args[0][1], time.time() - 3600, delta=2)

    def test_unmet_is_hollow_with_reason_and_follows_the_failure_path(self):
        S.nova_ops_writer.fetch_exists = AsyncMock(return_value=False)
        s, t = _sched(), _task(TABLE)
        end = _run(s, t)
        self.assertEqual(end["status"], "hollow")
        self.assertEqual(end["exit_code"], 0)
        self.assertTrue(end["error_tail"].startswith("hollow: exit 0 but no row in telemetry.ha_sensors newer than"))
        self.assertEqual(t.state.last_status, "hollow")
        self.assertTrue(t.state._retry_pending)             # same first-failure retry a non-zero exit gets
        self.assertEqual(t.state.consecutive_failures, 0)
        self.assertTrue(any(m.startswith("HOLLOW t1") for m in _logged(S.LOG_ERROR)))
        end = _run(s, t)                                     # the retry is hollow too: now it counts
        self.assertEqual((end["status"], t.state.consecutive_failures), ("hollow", 1))
        self.assertEqual((s._total_failures, s._total_hollow), (1, 1))
        # raised through the existing failure alert: same notify call, same dedup key
        self.assertEqual([c[0][5] for c in S.notify.call_args_list], ["scheduler-task-failure-t1"])
        self.assertIn("hollow: exit 0 but no row", S.notify.call_args[0][0])

    def test_hollow_reaches_dead_letter_at_the_same_count_as_a_failure(self):
        def streak(expect, rc, exists):
            S.nova_ops_writer.fetch_exists = AsyncMock(return_value=exists)
            s, t = _sched(), _task(expect)
            runs = 0
            while t.id not in s._quarantined and runs < 50:
                _run(s, t, rc=rc, err=b"dead")
                runs += 1
            return runs, t.state.consecutive_failures
        failing = streak(None, 1, True)
        hollow = streak(TABLE, 0, False)
        self.assertEqual(hollow, failing)
        self.assertEqual(hollow, (S.QUARANTINE_THRESHOLD + 1, S.QUARANTINE_THRESHOLD))  # +1: the uncounted retry

    def test_real_success_after_hollow_resets_the_streak(self):
        S.nova_ops_writer.fetch_exists = AsyncMock(return_value=False)
        s, t = _sched(), _task(TABLE)
        for _ in range(3):
            _run(s, t)
        self.assertEqual(t.state.consecutive_failures, 2)
        S.nova_ops_writer.fetch_exists = AsyncMock(return_value=True)
        end = _run(s, t)
        self.assertEqual((end["status"], t.state.consecutive_failures, t.state.last_error), ("success", 0, ""))

    def test_check_error_keeps_success_and_sets_expect_error(self):
        S.nova_ops_writer.fetch_exists = AsyncMock(side_effect=OSError("connection refused"))
        s, t = _sched(), _task(TABLE)
        end = _run(s, t)
        self.assertEqual((end["status"], end["error_tail"]), ("success", ""))
        self.assertEqual(end["expect_error"], "OSError: connection refused")
        self.assertEqual((t.state.consecutive_failures, s._total_failures, s._total_hollow), (0, 0, 0))
        self.assertTrue(any(m.startswith("EXPECT CHECK FAILED t1") for m in _logged(S.LOG_ERROR)))
        S.notify.assert_not_called()

    def test_check_that_hangs_times_out_as_a_check_error(self):
        async def hang(*a):
            await asyncio.sleep(30)
        S.nova_ops_writer.fetch_exists = hang
        s, t = _sched(), _task(TABLE)
        with patch.object(S, "EXPECT_TIMEOUT_S", 0.05):
            end = _run(s, t)
        self.assertEqual(end["status"], "success")
        self.assertTrue(end["expect_error"].startswith("TimeoutError"))

    def test_non_zero_exit_never_evaluates_the_expectation(self):
        S.nova_ops_writer.fetch_exists = AsyncMock(return_value=False)
        s, t = _sched(), _task(TABLE)
        end = _run(s, t, rc=3, err=b"boom")
        S.nova_ops_writer.fetch_exists.assert_not_called()
        self.assertEqual((end["status"], end["error_tail"], end["exit_code"]), ("failure", "boom", 3))

    def test_hollow_reason_is_not_mistaken_for_an_environment_error(self):
        # catch-up re-runs (#26) key on the error tail; a hollow reason must never look like one
        reason = "hollow: exit 0 but no file matching /mnt/nas/backups/state-*.enc newer than 2026-12-29 03:30:00"
        self.assertEqual(S.classify_env_error(reason), "")


class TestFileExpect(_Base):
    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))

    def _file(self, name, age_s=0.0):
        p = self.dir / name
        p.write_text("x")
        os.utime(p, (time.time() - age_s, time.time() - age_s))
        return p

    def test_glob_with_a_fresh_match_is_success(self):
        self._file("state-old.tar.gz.enc", age_s=86400)
        self._file("state-new.tar.gz.enc")
        s, t = _sched(), _task({"file": str(self.dir / "state-*.tar.gz.enc")})
        self.assertEqual(_run(s, t)["status"], "success")
        S.nova_ops_writer.fetch_exists.assert_not_called()

    def test_glob_with_only_stale_or_unrelated_files_is_hollow(self):
        self._file("state-old.tar.gz.enc", age_s=86400)
        self._file("state-new.tar.gz.enc.tmp")                  # fresh, but not what the glob names
        s, t = _sched(), _task({"file": str(self.dir / "state-*.tar.gz.enc")})
        end = _run(s, t)
        self.assertEqual(end["status"], "hollow")
        self.assertIn("no file matching", end["error_tail"])

    def test_no_match_at_all_is_hollow(self):
        s, t = _sched(), _task({"file": str(self.dir / "nothing-*")})
        self.assertEqual(_run(s, t)["status"], "hollow")

    def test_within_accepts_an_older_file(self):
        self._file("state-old.tar.gz.enc", age_s=600)
        pattern = str(self.dir / "state-*.tar.gz.enc")
        self.assertEqual(_run(_sched(), _task({"file": pattern}))["status"], "hollow")
        self.assertEqual(_run(_sched(), _task({"file": pattern, "within": 3600}))["status"], "success")

    def test_unreadable_path_is_a_check_error_not_hollow(self):
        s, t = _sched(), _task({"file": str(self.dir / "x-*")})
        with patch.object(S, "_file_newer", side_effect=PermissionError("denied")):
            end = _run(s, t)
        self.assertEqual((end["status"], end["expect_error"]), ("success", "PermissionError: denied"))


class TestValidation(unittest.TestCase):
    def _rejects(self, expect, needle):
        with self.assertRaises(ValueError) as cm:
            S.validate_expect("my_task", expect)
        self.assertIn("task my_task: expect", str(cm.exception))
        self.assertIn(needle, str(cm.exception))

    def test_accepts_plain_and_schema_qualified_names(self):
        self.assertEqual(S.validate_expect("t", {"table": "wifi_aps", "column": "ts"})["table"], "wifi_aps")
        self.assertEqual(S.validate_expect("t", {"table": "telemetry.pg_stat_db", "column": "ts",
                                                 "where": "ok AND job LIKE 'pg-dump:%'", "within": 60})["within"], 60)

    def test_rejects_bad_table_identifiers(self):
        for table in ("a.b.c", "t; DROP TABLE x", "t x", 'tel."x"', "t--", "", "1abc", "t,u", None, 7):
            self._rejects({"table": table, "column": "ts"}, "'table'")

    def test_rejects_bad_column_identifiers(self):
        for column in ("a.b", "ts)", "ts OR 1=1", "", None, "now()"):
            self._rejects({"table": "t", "column": column}, "'column'")

    def test_rejects_where_with_semicolon_or_comment_markers(self):
        for where in ("ok; DELETE FROM t", "ok -- rest", "ok /* x */", "x */ y", "", "   ", 5):
            self._rejects({"table": "t", "column": "ts", "where": where}, "'where'")

    def test_rejects_shape_errors(self):
        self._rejects("telemetry.x", "must be a mapping")
        self._rejects({}, "exactly one of")
        self._rejects({"table": "t", "column": "ts", "file": "/x"}, "exactly one of")
        self._rejects({"table": "t", "column": "ts", "colum": "x"}, "unknown key")
        self._rejects({"file": "/x", "where": "ok"}, "unknown key")
        self._rejects({"file": ""}, "'file'")
        for within in (0, -5, "60", True):
            self._rejects({"file": "/x", "within": within}, "'within'")


class TestConfigLoad(_Base):
    def _load(self, tasks_yaml):
        S.CONFIG_PATH.write_text("scheduler: {}\nslack: {}\ntasks:\n" + tasks_yaml)
        return S.load_config()[2]

    def test_expect_is_parsed_from_yaml(self):
        tasks = self._load(
            "  a: {script: a.py, schedule: every 5m, expect: {table: telemetry.ha_sensors, column: ts}}\n"
            "  b: {script: b.sh, schedule: cron 0 2 * * *, expect: {file: /mnt/x-*.enc, within: 7200}}\n"
            "  c: {script: c.py, schedule: every 5m}\n")
        self.assertEqual(tasks["a"].expect, {"table": "telemetry.ha_sensors", "column": "ts",
                                             "where": None, "within": None})
        self.assertEqual(tasks["b"].expect, {"file": "/mnt/x-*.enc", "within": 7200})
        self.assertIsNone(tasks["c"].expect)

    def test_bad_expect_is_rejected_at_load_with_a_message_naming_the_task(self):
        tasks = self._load(
            "  good: {script: a.py, schedule: every 5m, expect: {table: t, column: ts}}\n"
            "  evil: {script: b.py, schedule: every 5m, expect: {table: 't; DROP TABLE x', column: ts}}\n"
            "  sly: {script: c.py, schedule: every 5m, expect: {table: t, column: ts, where: 'ok; SELECT 1'}}\n")
        errors = _logged(S.LOG_ERROR)
        self.assertTrue(any("task evil: expect 'table' must be a plain" in m for m in errors))
        self.assertTrue(any("task sly: expect 'where' must be one SQL predicate" in m for m in errors))
        # the bad block never reaches SQL; the task itself still loads and runs as it always did
        self.assertIsNone(tasks["evil"].expect)
        self.assertIsNone(tasks["sly"].expect)
        self.assertEqual(tasks["evil"]._interval_s, 300)
        self.assertIsNotNone(tasks["good"].expect)

    def test_every_expect_in_the_real_configs_validates(self):
        import yaml
        seen = 0
        for name in ("scheduler.yaml", "scheduler-core.yaml"):
            raw = yaml.safe_load((_REPO / "config" / name).read_text())
            for tid, cfg in raw["tasks"].items():
                if "expect" in cfg:
                    S.validate_expect(tid, cfg["expect"])       # raises, naming the task
                    seen += 1
        self.assertGreaterEqual(seen, 15, "the annotated tasks are gone from config/")


class TestSurfaces(_Base):
    def _get(self, s, path):
        class W:
            data = b""

            def write(self, b):
                W.data += b

            async def drain(self):
                pass

            def close(self):
                pass

        class R:
            async def read(self, n):
                return f"GET {path} HTTP/1.1\r\n\r\n".encode()
        asyncio.run(s._handle_http(R(), W()))
        import json
        return json.loads(W.data.split(b"\r\n\r\n", 1)[1])

    def test_tasks_and_status_expose_hollow(self):
        S.nova_ops_writer.fetch_exists = AsyncMock(return_value=False)
        s = _sched()
        s.tasks = {"t1": _task(TABLE), "t2": _task(None, "t2")}
        s._start_time = time.time()
        _run(s, s.tasks["t1"])
        _run(s, s.tasks["t1"])
        _run(s, s.tasks["t2"])
        tasks = self._get(s, "/tasks")
        self.assertEqual((tasks["t1"]["last_status"], tasks["t1"]["expect"], tasks["t1"]["last_exit_code"]),
                         ("hollow", True, 0))
        self.assertEqual(tasks["t1"]["consecutive_failures"], 1)
        self.assertEqual((tasks["t2"]["last_status"], tasks["t2"]["expect"]), ("success", False))
        status = self._get(s, "/status")
        self.assertEqual((status["total_failures"], status["total_hollow"]), (1, 1))

    def test_last_status_survives_a_state_round_trip(self):
        s = _sched()
        s.tasks = {"t1": _task(TABLE)}
        s.tasks["t1"].state.last_status = "hollow"
        s._save_state()
        s2 = _sched()
        s2.tasks = {"t1": _task(TABLE)}
        s2._load_state()
        self.assertEqual(s2.tasks["t1"].state.last_status, "hollow")


class TestWriter(unittest.TestCase):
    """nova_ops_writer: expect_error is written only when set, and tolerates the pre-migration table."""

    def _run_end(self, conn, **kw):
        import nova_ops_writer as W
        captured = {}
        with patch.object(W, "_enqueue", side_effect=lambda op, *a: captured.update(op=op, a=a)):
            W.record_run_end(run_id="r1", ended_at_ms=2, duration_ms=1, exit_code=0, status="success",
                             error_tail="", stdout_tail="", retry_recovered=False, **kw)
        asyncio.run(captured["op"](conn, *captured["a"]))

    def test_no_expect_error_means_the_one_original_update(self):
        conn = types.SimpleNamespace(execute=AsyncMock())
        self._run_end(conn)
        self.assertEqual(conn.execute.await_count, 1)
        self.assertNotIn("expect_error", conn.execute.await_args[0][0])

    def test_expect_error_is_written_and_a_missing_column_is_tolerated(self):
        conn = types.SimpleNamespace(execute=AsyncMock())
        self._run_end(conn, expect_error="OSError: down")
        self.assertEqual(conn.execute.await_args_list[0][0][1:], ("r1", "OSError: down"))
        self.assertEqual(conn.execute.await_count, 2)
        conn = types.SimpleNamespace(execute=AsyncMock(
            side_effect=[Exception('column "expect_error" of relation "scheduler_runs" does not exist'), None]))
        self._run_end(conn, expect_error="OSError: down")
        self.assertEqual(conn.execute.await_count, 2)         # the status update still lands

    def test_fetch_exists_uses_the_pool_read_only_with_a_statement_timeout(self):
        import nova_ops_writer as W
        calls = []

        class Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class Conn:
            def transaction(self, **kw):
                calls.append(("tx", kw))
                return Tx()

            async def execute(self, sql):
                calls.append(("execute", sql))

            async def fetchrow(self, sql, *a):
                calls.append(("fetchrow", sql, a))
                return (1,)

        class Pool:
            def acquire(self):
                class A(Tx):
                    async def __aenter__(self):
                        return Conn()
                return A()

        with patch.object(W, "_get_pool", AsyncMock(return_value=Pool())):
            self.assertTrue(asyncio.run(W.fetch_exists("SELECT 1 FROM t WHERE ts >= to_timestamp($1)", 5.0)))
        self.assertEqual(calls[0], ("tx", {"readonly": True}))
        self.assertEqual(calls[1], ("execute", "SET LOCAL statement_timeout = 5000"))
        self.assertEqual(calls[2][2], (5.0,))
        with patch.object(W, "_get_pool", AsyncMock(return_value=None)):
            with self.assertRaises(RuntimeError):
                asyncio.run(W.fetch_exists("SELECT 1"))


if __name__ == "__main__":
    unittest.main()
