"""Tests for nova_node_bench.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parent.parent
SCRIPT = SCRIPTS / "nova_node_bench.py"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location("nova_node_bench_under_test", SCRIPT)
nb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nb)

import nova_fleet_exec  # noqa: E402
import nova_notify  # noqa: E402
import nova_ssh_mesh  # noqa: E402

SOURCE = SCRIPT.read_text()
OK_TESTS = {"cpu_single": {"score": 100.0, "unit": "MB/s", "seconds": 3.0},
            "xz_multi": {"skipped": "xz not found"},
            "ffmpeg_x264": {"score": 50.0, "unit": "fps", "seconds": 4.0}}


def node(name, status="up", addr="mesh-addr"):
    return (name, "node-ip-" + name, "linux", status, addr, "svc")


class FakeCursor:
    """Answers the module's fixed queries from canned data and records every execute."""

    def __init__(self, db):
        self.db, self._rows = db, []

    def execute(self, sql, params=None):
        self.db.executed.append((sql, params))
        if sql == nb.SQL_NODES:
            self._rows = self.db.nodes
        elif sql == nb.SQL_LAST:
            self._rows = list(self.db.last.items())
        elif sql == nb.SQL_HISTORY:
            self._rows = [(s,) for s in self.db.history.get(params[:2], [])]
        elif sql == nb.SQL_BEST:
            self._rows = self.db.best
        else:
            self._rows = []

    def fetchall(self):
        return self._rows


class FakeDB:
    def __init__(self, nodes=(), last=None, history=None, best=()):
        self.nodes, self.last, self.history, self.best = list(nodes), last or {}, history or {}, list(best)
        self.executed, self.autocommit = [], False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass

    def inserts(self):
        return [p for s, p in self.executed if s == nb.SQL_INSERT]


def fleet(db, results, if_due=None):
    """run_fleet with the DB, the node runs and the notifier faked. -> (exit code, notify mock, log text)."""
    def fake_measure(n, source):
        r = results[n["node"]]
        return (n["node"], r, "") if isinstance(r, dict) else (n["node"], None, r)
    out = io.StringIO()
    with patch.object(nb, "_connect", return_value=db), patch.object(nb, "measure_node", side_effect=fake_measure), \
            patch.object(nova_notify, "notify") as notify, redirect_stdout(out):
        code = nb.run_fleet(if_due)
    return code, notify, out.getvalue()


class TestSecurity(unittest.TestCase):
    def test_no_credentials_addresses_or_home_paths_in_source(self):
        self.assertIsNone(re.search(r"(password|passwd|secret|token|api_key)\s*=\s*['\"]", SOURCE, re.I))
        self.assertIsNone(re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", SOURCE), "no IP address literals")
        self.assertNotIn(str(Path.home()), SOURCE)

    def test_sql_is_fixed_strings(self):
        sql = {k: v for k, v in vars(nb).items() if k.startswith("SQL_")}
        self.assertGreaterEqual(len(sql), 6)
        for name, text in sql.items():
            self.assertIsInstance(text, str)
            self.assertNotIn("{", text, name)                       # no format slots for identifiers
            self.assertEqual(text.count("%"), text.count("%s"), name)  # only bound-value placeholders
        # every execute in the script takes one of those constants, never a built string
        calls = re.findall(r"\.execute\(\s*([^,)]+)", SOURCE)
        self.assertTrue(calls)
        for arg in calls:
            self.assertRegex(arg.strip(), r"^SQL_[A-Z]+$")
        self.assertIsNone(re.search(r"SQL_[A-Z]+\s*=\s*\(?\s*f['\"]", SOURCE), "no f-string SQL")

    def test_hostile_node_name_travels_only_as_a_bound_value(self):
        evil = "x'; DROP TABLE node_bench; --"
        db = FakeDB(nodes=[node(evil)])
        code, _, _ = fleet(db, {evil: {"status": "ok", "tests": OK_TESTS}})
        self.assertEqual(code, 0)
        self.assertTrue(all(evil not in s for s, _ in db.executed))
        self.assertEqual(db.inserts()[0][0], evil)
        self.assertEqual({s for s, _ in db.executed},
                         {nb.SQL_CREATE, nb.SQL_NODES, nb.SQL_LAST, nb.SQL_HISTORY, nb.SQL_INSERT})


class TestPerformance(unittest.TestCase):
    def test_regression_rule_on_10k_history_is_fast(self):
        history = [100.0 + (i % 7) for i in range(10_000)]
        t0 = time.perf_counter()
        for _ in range(50):
            nb.regressed(80.0, history)
        self.assertLess(time.perf_counter() - t0, 1.0)

    def test_local_tests_are_bounded(self):
        self.assertEqual(nb.REPEATS, 3)
        self.assertLessEqual(nb.CPU_SECONDS * nb.REPEATS, 5)
        self.assertLessEqual(nb.XZ_SECONDS * nb.REPEATS, 10)
        self.assertLessEqual(nb.TOOL_TIMEOUT_S, 60)
        self.assertGreater(nb.NODE_TIMEOUT_S, nb.TOOL_TIMEOUT_S)

    def test_run_tool_kills_a_stuck_process_at_the_timeout(self):
        t0 = time.perf_counter()
        rc, _, secs, _ = nb._run_tool([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
        self.assertNotEqual(rc, 0)
        self.assertLess(time.perf_counter() - t0, 10)


class TestRetry(unittest.TestCase):
    # RETRY GAP: measure_node — a node run is not retried; the node stays due for the next daily run.
    def _measure(self, **run):
        with patch.object(nova_fleet_exec, "is_local", return_value=False), \
                patch.object(nb.subprocess, "run", **run) as m:
            return nb.measure_node({"node": "n1", "ip": "x", "addr": "a", "ssh_user": "u"}, b"src"), m

    def test_timeout_fails_open_without_retry(self):
        (name, res, why), m = self._measure(side_effect=subprocess.TimeoutExpired("ssh", 1))
        self.assertEqual((name, res), ("n1", None))
        self.assertIn("timed out", why)
        self.assertEqual(m.call_count, 1)

    def test_unreachable_node_fails_open(self):
        dead = subprocess.CompletedProcess([], 255, b"", b"ssh: connect to host: Connection refused\n")
        (_, res, why), _ = self._measure(return_value=dead)
        self.assertIsNone(res)
        self.assertIn("Connection refused", why)

    def test_any_exception_fails_open(self):
        (_, res, why), _ = self._measure(side_effect=OSError("no ssh binary"))
        self.assertIsNone(res)
        self.assertIn("no ssh binary", why)


class TestUnit(unittest.TestCase):
    def test_busy_rule_is_half_the_cores(self):
        self.assertIsNone(nb.busy_reason(4.0, 8))
        self.assertIn("above half of 8 cores", nb.busy_reason(4.1, 8))

    def test_busy_node_refuses_with_its_own_exit_code_and_a_reason(self):
        with patch.object(nb.os, "getloadavg", return_value=(9.0, 1, 1)), patch.object(nb.os, "cpu_count", return_value=8), \
                patch.object(nb, "bench_cpu_single") as cpu:
            res, code = nb.run_local()
        self.assertEqual(code, nb.EXIT_BUSY)
        self.assertNotIn(code, (0, 1))
        self.assertEqual((res["status"], res["tests"]), ("busy", {}))
        self.assertIn("load", res["reason"])
        cpu.assert_not_called()

    def test_force_measures_a_busy_node(self):
        with patch.object(nb.os, "getloadavg", return_value=(9.0, 1, 1)), patch.object(nb.os, "cpu_count", return_value=8), \
                patch.object(nb, "bench_cpu_single", return_value=OK_TESTS["cpu_single"]), \
                patch.object(nb, "bench_xz_multi", return_value=OK_TESTS["xz_multi"]), \
                patch.object(nb, "bench_ffmpeg_x264", return_value=OK_TESTS["ffmpeg_x264"]):
            res, code = nb.run_local(force=True)
        self.assertEqual((code, res["status"]), (0, "ok"))

    def test_json_shape(self):
        encoders = subprocess.CompletedProcess([], 0, " V....D libx264              H.264\n", "")
        with patch.object(nb.os, "getloadavg", return_value=(0.1, 0, 0)), patch.object(nb, "CPU_SECONDS", 0.01), \
                patch.object(nb, "CPU_BUF_MIB", 1), patch.object(nb, "XZ_CHUNK_MIB", 1), \
                patch.object(nb, "_which", side_effect=lambda t: "/fake/" + t), \
                patch.object(nb.subprocess, "run", return_value=encoders), \
                patch.object(nb, "_run_tool", return_value=(0, "", 2.0, 5)) as tool:
            res, code = nb.run_local()
        self.assertEqual(code, 0)
        res = json.loads(json.dumps(res))                           # it must survive JSON
        self.assertEqual(set(res), {"version", "host", "os", "cores", "load1", "status", "tests"})
        self.assertEqual(set(res["tests"]), {"cpu_single", "xz_multi", "ffmpeg_x264"})
        for t in res["tests"].values():
            self.assertEqual(set(t), {"score", "unit", "seconds"})
            self.assertGreater(t["score"], 0)
        self.assertEqual([res["tests"][k]["unit"] for k in ("cpu_single", "xz_multi", "ffmpeg_x264")],
                         ["MB/s", "MB/s", "fps"])
        self.assertEqual(res["tests"]["ffmpeg_x264"]["score"], nb.X264_FRAMES / 2.0)
        self.assertEqual(res["tests"]["xz_multi"]["score"], 5 * 1 / 2.0)   # chunks x MiB / seconds
        self.assertEqual(tool.call_count, 2 * nb.REPEATS)           # best of three, for both tools

    def test_missing_tools_are_skipped_with_a_reason(self):
        with patch.object(nb, "_which", return_value=None):
            self.assertEqual(nb.bench_xz_multi(), {"skipped": "xz not found"})
            self.assertEqual(nb.bench_ffmpeg_x264(), {"skipped": "ffmpeg not found"})

    def test_missing_encoder_is_skipped_with_a_reason(self):
        no_x264 = subprocess.CompletedProcess([], 0, " V....D libvpx   VP8\n", "")
        with patch.object(nb, "_which", return_value="/fake/ffmpeg"), patch.object(nb.subprocess, "run", return_value=no_x264):
            self.assertEqual(nb.bench_ffmpeg_x264(), {"skipped": "ffmpeg has no libx264 encoder"})

    def test_a_failing_tool_is_an_error_not_a_score(self):
        with patch.object(nb, "_which", return_value="/fake/xz"), patch.object(nb, "XZ_CHUNK_MIB", 1), \
                patch.object(nb, "_run_tool", return_value=(1, "boom", 0.1, 0)):
            res = nb.bench_xz_multi()
        self.assertNotIn("score", res)
        self.assertIn("boom", res["error"])

    def test_buffer_is_deterministic(self):
        self.assertEqual(nb._buffer(1), nb._buffer(1))
        self.assertEqual(len(nb._buffer(1)), nb.MIB)

    def test_due_logic(self):
        now, day = 1_000_000_000.0, 86400
        self.assertTrue(nb.is_due(None, 30, now))                   # never measured
        self.assertTrue(nb.is_due(now - 31 * day, 30, now))
        self.assertTrue(nb.is_due(now - 30 * day, 30, now))
        self.assertFalse(nb.is_due(now - 29 * day, 30, now))
        self.assertTrue(nb.is_due(now - 1, None, now))              # no --if-due: always

    def test_regression_rule(self):
        self.assertTrue(nb.regressed(84.0, [100.0, 100.0, 100.0]))  # 16% below the median
        self.assertFalse(nb.regressed(86.0, [100.0, 100.0, 100.0]))  # 14% below
        self.assertFalse(nb.regressed(84.0, [100.0, 100.0]))        # fewer than three earlier runs
        self.assertFalse(nb.regressed(84.0, []))
        self.assertTrue(nb.regressed(84.0, [50.0, 100.0, 100.0, 100.0, 900.0]))  # median, not mean


class TestIntegration(unittest.TestCase):
    def test_ssh_target_and_options_come_from_nova_ssh_mesh(self):
        n = {"node": "n1", "addr": "mesh-addr", "ssh_user": "svc"}
        argv = nb.node_argv(n, local=False)
        self.assertEqual(argv[:len(nova_ssh_mesh.SSH)], nova_ssh_mesh.SSH)
        self.assertEqual(argv[-2:], [nova_ssh_mesh.target(n), "python3 - --local"])
        self.assertEqual(nb.node_argv(n, local=True), [sys.executable, "-", "--local"])

    def test_script_goes_to_the_node_on_stdin(self):
        ok = subprocess.CompletedProcess([], 0, json.dumps({"status": "ok", "tests": OK_TESTS}).encode() + b"\n", b"")
        with patch.object(nova_fleet_exec, "is_local", return_value=False), \
                patch.object(nb.subprocess, "run", return_value=ok) as run:
            name, res, why = nb.measure_node({"node": "n1", "ip": "x", "addr": "a", "ssh_user": "u"}, b"SRC")
        self.assertEqual((name, why, res["status"]), ("n1", "", "ok"))
        self.assertEqual(run.call_args.kwargs["input"], b"SRC")
        self.assertEqual(run.call_args.kwargs["timeout"], nb.NODE_TIMEOUT_S)

    def test_busy_exit_code_from_a_node_is_reported_as_busy(self):
        busy = subprocess.CompletedProcess([], nb.EXIT_BUSY, json.dumps({"status": "busy", "reason": "load"}).encode(), b"")
        with patch.object(nova_fleet_exec, "is_local", return_value=True), patch.object(nb.subprocess, "run", return_value=busy):
            _, res, why = nb.measure_node({"node": "n1", "ip": "x", "addr": None}, b"")
        self.assertIsNone(res)
        self.assertTrue(why.startswith("busy"))

    def test_node_without_a_mesh_row_is_not_contacted(self):
        with patch.object(nova_fleet_exec, "is_local", return_value=False), patch.object(nb.subprocess, "run") as run:
            _, res, why = nb.measure_node({"node": "n1", "ip": "x", "addr": None}, b"")
        self.assertIsNone(res)
        self.assertIn("nova_ssh_mesh", why)
        run.assert_not_called()

    def test_database_comes_from_nova_dsn(self):
        import nova_dsn
        conn = MagicMock()
        with patch.object(nova_dsn, "pg_connect", return_value=conn) as pc:
            self.assertIs(nb._connect(), conn)
        pc.assert_called_once_with("nova_ops")
        self.assertNotIn("localhost", SOURCE)

    def test_never_more_than_two_nodes_at_once(self):
        self.assertEqual(nb.MAX_PARALLEL, 2)
        lock, state = threading.Lock(), {"now": 0, "peak": 0}

        def slow(n, source):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return n["node"], None, "busy: test"
        db = FakeDB(nodes=[node(f"n{i}") for i in range(6)])
        with patch.object(nb, "_connect", return_value=db), patch.object(nb, "measure_node", side_effect=slow), \
                patch.object(nova_notify, "notify"), redirect_stdout(io.StringIO()):
            nb.run_fleet()
        self.assertEqual(state["peak"], 2)

    def test_best_nodes_reads_latest_scores(self):
        db = FakeDB(best=[("n2", 300.0), ("n1", 200.0)])
        with patch.object(nb, "_connect", return_value=db):
            self.assertEqual(nb.best_nodes("xz_multi", limit=2), [("n2", 300.0), ("n1", 200.0)])
        self.assertEqual(db.executed, [(nb.SQL_BEST, ("xz_multi", nb.BENCH_VERSION, 2))])


class TestFunctional(unittest.TestCase):
    def test_golden_path(self):
        recent = datetime.now(timezone.utc) - timedelta(days=2)
        old = datetime.now(timezone.utc) - timedelta(days=45)
        db = FakeDB(nodes=[node("a"), node("b"), node("c", status="down"), node("d"), node("e")],
                    last={"a": old, "d": recent},
                    history={("a", "cpu_single"): [100.0, 101.0, 99.0],        # 100 now: fine
                             ("a", "ffmpeg_x264"): [60.0, 61.0, 59.0, 60.0]})  # 50 now: 17% below
        code, notify, text = fleet(db, {"a": {"status": "ok", "tests": OK_TESTS}, "b": "busy: load",
                                        "e": "timed out after 240s"}, if_due=30)
        self.assertEqual(code, 0)
        self.assertEqual(db.inserts(), [("a", "cpu_single", 100.0, "MB/s", 3.0, nb.BENCH_VERSION),
                                        ("a", "ffmpeg_x264", 50.0, "fps", 4.0, nb.BENCH_VERSION)])
        self.assertIn(nb.SQL_CREATE, [s for s, _ in db.executed])
        for line in ("b: not measured, busy: load", "e: not measured, timed out", "c: skipped, status down",
                     "a: xz_multi not measured: xz not found", "measured 1 of 3 due nodes"):
            self.assertIn(line, text)
        self.assertNotIn("] d:", text)                              # measured two days ago: not due, not tried
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "a is slower at ffmpeg_x264")
        self.assertEqual(notify.call_args.kwargs["level"], "warning")
        self.assertEqual(notify.call_args.kwargs["dedup_key"], "node-bench:a:ffmpeg_x264")

    def test_no_warning_without_enough_history(self):
        db = FakeDB(nodes=[node("a")], history={("a", "ffmpeg_x264"): [600.0, 600.0]})
        code, notify, _ = fleet(db, {"a": {"status": "ok", "tests": OK_TESTS}})
        self.assertEqual(code, 0)
        notify.assert_not_called()

    def test_exit_1_when_nodes_were_tried_and_none_measured(self):
        db = FakeDB(nodes=[node("a"), node("b")])
        code, notify, _ = fleet(db, {"a": "busy: load", "b": "unreachable or broken (exit 255): refused"})
        self.assertEqual(code, 1)
        self.assertEqual(db.inserts(), [])
        notify.assert_not_called()

    def test_exit_0_when_nothing_is_due(self):
        db = FakeDB(nodes=[node("a")], last={"a": datetime.now(timezone.utc)})
        code, _, text = fleet(db, {}, if_due=30)
        self.assertEqual(code, 0)
        self.assertIn("no node is due", text)

    def test_main_local_prints_one_json_object(self):
        out = io.StringIO()
        with patch.object(nb, "run_local", return_value=({"status": "busy", "reason": "r", "tests": {}}, nb.EXIT_BUSY)), \
                redirect_stdout(out):
            code = nb.main(["--local"])
        self.assertEqual(code, nb.EXIT_BUSY)
        self.assertEqual(json.loads(out.getvalue())["status"], "busy")
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)


class TestFrame(unittest.TestCase):
    def test_help_exits_zero(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, NOVA_TEST_QUIET="1"))
        self.assertEqual(r.returncode, 0)
        self.assertIn("--if-due", r.stdout)

    def test_import_does_not_run_main(self):
        self.assertTrue(callable(nb.main))
        self.assertTrue(callable(nb.best_nodes))

    def test_runs_from_stdin_like_the_fleet_pipes_it(self):
        r = subprocess.run([sys.executable, "-", "--help"], input=SOURCE, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
