#!/usr/bin/env python3
"""Tests for nova_component_metrics.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SRC = (SCRIPTS / "nova_component_metrics.py").read_text()


def _load():
    spec = importlib.util.spec_from_file_location("compmetrics", SCRIPTS / "nova_component_metrics.py")
    mod = importlib.util.module_from_spec(spec)
    with patch("logging.basicConfig"):          # never attach a handler to the real log file
        spec.loader.exec_module(mod)
    return mod


cm = _load()
cm.log = MagicMock()


class _Cur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.sql.append(sql)
        if self.conn.fail:
            raise RuntimeError("relation missing")

    def fetchone(self):
        return (self.conn.age,)

    def executemany(self, sql, rows):
        self.conn.many.append((sql, list(rows)))


class _Conn:
    def __init__(self, age=30.0, fail=False):
        self.age = age; self.fail = fail; self.sql = []; self.many = []; self.commits = 0; self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class TestSecurity(unittest.TestCase):
    def test_no_hardcoded_credentials(self):
        pat = re.compile(r"(api[_-]?key|password|secret|token)\s*=\s*['\"][A-Za-z0-9+/]{16,}['\"]", re.I)
        self.assertIsNone(pat.search(SRC))
        self.assertNotRegex(cm.DB_DSN, r"kochj:[^@]+@")

    def test_insert_is_parameterized_and_write_sql_static(self):
        self.assertIn("VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", SRC)
        for c in cm.COMPONENTS:
            sql = c.get("write_sql") or ""
            self.assertNotIn("{", sql)
            self.assertFalse(re.search(r"\b(INSERT|UPDATE|DELETE|DROP)\b", sql, re.I), c["name"])


class TestPerformance(unittest.TestCase):
    def test_find_process_on_10k_snapshot_fast(self):
        snap = [(None, f"/usr/bin/python3 worker_{i}.py", "python3") for i in range(10_000)]
        t0 = time.perf_counter()
        with patch.object(cm, "HAVE_PSUTIL", True):
            for _ in range(20):
                self.assertEqual(cm.find_process("no_such_daemon", snap), (None, None, None))
        self.assertLess(time.perf_counter() - t0, 1.0)

    def test_process_table_snapshotted_once_per_cycle(self):
        comps = [{"name": f"p{i}", "proc": f"p{i}"} for i in range(5)]
        with patch.object(cm, "COMPONENTS", comps), \
             patch.object(cm, "snapshot_processes", return_value=[]) as snap, \
             patch.object(cm, "find_process", return_value=(None, None, None)):
            cm.collect(_Conn())
        self.assertEqual(snap.call_count, 1)


class TestRetry(unittest.TestCase):
    def test_http_probe_fails_open_once(self):
        # RETRY GAP: http_probe — single GET per cycle (1-minute scheduler is the retry); errors -> (0, None)
        with patch.object(cm, "HAVE_REQUESTS", True), \
             patch.object(cm.requests, "get", side_effect=OSError("refused")) as g:
            self.assertEqual(cm.http_probe("127.0.0.1", 1, "/health", "uptime_s"), (0, None))
        self.assertEqual(g.call_count, 1)

    def test_failed_health_falls_back_to_tcp(self):
        comps = [{"name": "svc", "host": "192.168.1.250", "port": 1, "health_path": "/h"}]
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm, "snapshot_processes", return_value=None), \
             patch.object(cm, "http_probe", return_value=(0, None)), patch.object(cm, "tcp_probe", return_value=1) as tp:
            rows = cm.collect(_Conn())
        tp.assert_called_once()
        self.assertEqual(rows[0][3], 1)
        self.assertIn("tcp-only", rows[0][9])

    def test_write_age_rolls_back_on_error(self):
        conn = _Conn(fail=True)
        self.assertIsNone(cm.write_age(conn, "SELECT 1"))
        self.assertEqual(conn.rollbacks, 1)


class TestUnit(unittest.TestCase):
    def test_write_age_edges(self):
        self.assertIsNone(cm.write_age(_Conn(), None))
        self.assertIsNone(cm.write_age(_Conn(age=None), "SELECT 1"))
        self.assertEqual(cm.write_age(_Conn(age=12.345), "SELECT 1"), 12.3)

    def test_http_probe_parses_uptime(self):
        resp = SimpleNamespace(status_code=200, text='{"uptime_s": "42.9"}')
        with patch.object(cm, "HAVE_REQUESTS", True), patch.object(cm.requests, "get", return_value=resp):
            self.assertEqual(cm.http_probe("h", 1, "/health", "uptime_s"), (1, 42))
            self.assertEqual(cm.http_probe("h", 1, "/health", None), (1, None))
        resp500 = SimpleNamespace(status_code=503, text="")
        with patch.object(cm, "HAVE_REQUESTS", True), patch.object(cm.requests, "get", return_value=resp500):
            self.assertEqual(cm.http_probe("h", 1, "/health", "uptime_s"), (0, None))

    def test_find_process_edges(self):
        self.assertEqual(cm.find_process(None), (None, None, None))
        self.assertEqual(cm.find_process(""), (None, None, None))

    def test_tcp_probe_down(self):
        with patch.object(cm.socket, "create_connection", side_effect=OSError("no route")):
            self.assertEqual(cm.tcp_probe("h", 1), 0)


class TestIntegration(unittest.TestCase):
    def test_writes_telemetry_nova_components_row_shape(self):
        comps = [{"name": "poller", "proc": "poller.py", "write_sql": "SELECT 1", "stale_sla_s": 60}]
        conn = _Conn(age=10.0)
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm, "snapshot_processes", return_value=[]), \
             patch.object(cm, "find_process", return_value=(50.0, 1.5, time.time() - 100)):
            rows = cm.collect(conn)
        sql, written = conn.many[0]
        self.assertIn("INSERT INTO telemetry.nova_components", sql)
        self.assertEqual(len(written[0]), 10)
        self.assertEqual(rows[0][1:4], ("poller", cm.HOSTNAME, 1))
        self.assertEqual(rows[0][8], 1)


class TestRemoteHosts(unittest.TestCase):
    """The task runs on nova-core; most components live on the Studio."""

    def test_no_component_probes_loopback(self):
        self.assertFalse([c["name"] for c in cm.COMPONENTS if c.get("host") in ("127.0.0.1", "localhost")])
        self.assertTrue(all(c.get("host") or c.get("node") for c in cm.COMPONENTS))

    def test_llama_server_is_a_component_again(self):
        ports = [c["port"] for c in cm.COMPONENTS if c["name"] == "llama_server"]   # brought back 2026-12-18
        self.assertEqual(ports, [11435])

    def test_remote_process_only_component_judged_by_fresh_data(self):
        comps = [{"name": "poller", "node": "192.168.1.250", "proc": "p.py", "write_sql": "SELECT 1", "stale_sla_s": 60}]
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm, "snapshot_processes", return_value=[]), \
             patch.object(cm, "find_process", return_value=(None, None, None)) as fp:
            fresh = cm.collect(_Conn(age=10.0))
            stale = cm.collect(_Conn(age=999.0))
        fp.assert_not_called()                                  # another host's process table is not ours
        self.assertEqual((fresh[0][3], fresh[0][8]), (1, 1))
        self.assertIn("data freshness", fresh[0][9])
        self.assertEqual((stale[0][3], stale[0][8]), (0, 0))

    def test_loopback_only_component_falls_back_to_registry(self):
        comps = [{"name": "hk", "host": "192.168.1.250", "port": 9, "health_path": None, "registry": ("n", "hk")}]
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm, "snapshot_processes", return_value=[]), \
             patch.object(cm, "tcp_probe", return_value=0):
            with patch.object(cm, "registry_up", return_value=True):
                self.assertEqual(cm.collect(_Conn())[0][3], 1)
            with patch.object(cm, "registry_up", return_value=False):
                self.assertEqual(cm.collect(_Conn())[0][3], 0)


class TestRealChecks(unittest.TestCase):
    """2026-12-21: 'up' is not 'working' — each silent failure of the last weeks, as a check."""

    def _comp(self, name):
        return next(c for c in cm.COMPONENTS if c["name"] == name)

    def _collect_real(self, got, up=1):
        comps = [{"name": "mem", "host": "192.168.1.250", "port": 9, "health_path": "/health",
                  "real": ("/recall?q=x+{bucket}&n=1", "memories", 1)}]
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm, "snapshot_processes", return_value=[]), \
             patch.object(cm, "http_probe", return_value=(up, None)), patch.object(cm, "tcp_probe", return_value=up), \
             patch.object(cm, "real_probe", return_value=got) as rp:
            return cm.collect(_Conn())[0], rp

    def test_up_but_real_query_returns_nothing_is_unhealthy_deaf(self):
        for got in (0, None):
            row, _ = self._collect_real(got)
            self.assertEqual((row[3], row[8]), (1, 0))
            self.assertIn("DEAF", row[9]); self.assertIn("/recall", row[9])

    def test_real_query_answering_is_healthy_and_a_down_component_is_not_asked(self):
        row, rp = self._collect_real(1)
        self.assertEqual((row[3], row[8], row[9]), (1, 1, None))
        row, rp = self._collect_real(1, up=0)
        rp.assert_not_called(); self.assertEqual(row[8], 0)

    def test_real_probe_counts_items_and_changes_its_query(self):
        resp = MagicMock(); resp.__enter__.return_value.read.return_value = b'{"memories": [{"id": 1}], "count": 1}'
        with patch("urllib.request.urlopen", return_value=resp) as u, patch.object(cm.time, "time", return_value=600.0):
            self.assertEqual(cm.real_probe("h", 1, "/recall?q=x+{bucket}", "memories"), 1)
            self.assertEqual(cm.real_probe("h", 1, "/recall?q=x+{bucket}", "count"), 1)
        self.assertEqual(u.call_args.args[0], "http://h:1/recall?q=x+2")      # 600 s / REAL_BUCKET_S
        self.assertLessEqual(u.call_args.kwargs["timeout"], 10)
        with patch("urllib.request.urlopen", side_effect=OSError("refused")):
            self.assertIsNone(cm.real_probe("h", 1, "/recall", "memories"))

    def test_memory_server_gets_a_real_recall(self):
        path, key, need = self._comp("memory_server")["real"]
        self.assertTrue(path.startswith("/recall?")); self.assertIn("n=1", path)
        self.assertEqual((key, need), ("memories", 1))

    def test_llm_backends_read_the_last_real_completion(self):
        for name, kind in (("ollama", "ollama"), ("llama_server", "llamacpp"), ("mlx_server", "mlx")):
            c = self._comp(name)
            self.assertIn(f"service_name='llm:{kind}'", c["write_sql"])
            self.assertIn("status='up'", c["write_sql"]); self.assertIn("checked_by='nova_llm_ping'", c["write_sql"])
            self.assertEqual(c["stale_sla_s"], 900)

    def test_ble_monitor_is_judged_on_paired_rows_from_its_own_observer(self):
        sql = self._comp("ble_monitor")["write_sql"]     # 2026-12-30: the Studio no longer counts as a BLE observer
        self.assertIn("observer='mac-studio'", sql); self.assertIn("device_type <> 'ble_device'", sql)

    def test_homekit_bridge_needs_a_recent_poll_with_enough_reachable(self):
        c = self._comp("novahomekit")
        self.assertIn("service_name='novahomekit_accessories'", c["write_sql"]); self.assertIn("status='up'", c["write_sql"])
        self.assertEqual(c["stale_sla_s"], 900)

    def test_scheduler_staleness_is_no_longer_the_whole_runs_table(self):
        sql = self._comp("scheduler")["write_sql"]       # nova-core's runs kept max(started_at) fresh for 42 h
        self.assertNotIn("scheduler_runs", sql)
        self.assertIn("checked_by='nova_scheduler_silent'", sql); self.assertIn("node_name='mac-studio'", sql)

    def test_good_row_queries_are_bounded(self):
        for c in cm.COMPONENTS:
            if "health_checks" in (c.get("write_sql") or "") or c["name"] == "ble_monitor":
                self.assertIn("interval '1 day'", c["write_sql"], c["name"])


class TestAlerting(unittest.TestCase):
    """Until 2026-12-21 telemetry.nova_components fed dashboards only."""

    def _alert(self, run_length, healthy=0, note="STALE: last write 999s > 900s SLA"):
        conn = MagicMock(); conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (run_length,)
        notify = MagicMock()
        row = (None, "ble_monitor", "h", 1, None, None, None, 999.0, healthy, note)
        return cm.alert_unhealthy(conn, [row], notify=notify), notify, conn

    def test_first_cycles_are_silent_then_one_notification(self):
        for n in range(1, cm.ALERT_AFTER):
            told, notify, _ = self._alert(n)
            self.assertEqual(told, []); notify.assert_not_called()
        told, notify, _ = self._alert(cm.ALERT_AFTER)
        self.assertEqual(told, ["ble_monitor"])
        kw = notify.call_args.kwargs
        self.assertEqual(notify.call_args.args[0], "Component unhealthy: ble_monitor")
        self.assertEqual((kw["level"], kw["category"], kw["dedup_key"]), ("warning", "fleet", "component-unhealthy:ble_monitor"))
        self.assertIn("STALE", kw["body"])

    def test_repeats_only_every_realert_cycle(self):
        fired = [n for n in range(cm.ALERT_AFTER + 1, 3 * cm.REALERT_EVERY + 1) if self._alert(n)[0]]
        self.assertEqual(fired, [cm.REALERT_EVERY, 2 * cm.REALERT_EVERY, 3 * cm.REALERT_EVERY])

    def test_healthy_component_costs_no_query_and_no_notification(self):
        told, notify, conn = self._alert(99, healthy=1, note=None)
        self.assertEqual(told, []); notify.assert_not_called(); conn.cursor.assert_not_called()

    def test_uses_the_shared_notify_path_and_never_raises(self):
        self.assertIn("from nova_notify import notify", SRC)
        self.assertNotIn("slack.com", SRC); self.assertNotIn("INSERT INTO telemetry.events", SRC)
        conn = MagicMock(); conn.cursor.side_effect = RuntimeError("pg gone")
        row = (None, "x", "h", 0, None, None, None, None, 0, None)
        self.assertEqual(cm.alert_unhealthy(conn, [row], notify=MagicMock()), [])
        conn.rollback.assert_called_once()

    def test_main_alerts_after_collecting(self):
        conn = _Conn()
        with patch.object(cm.psycopg2, "connect", return_value=conn), patch.object(cm, "collect", return_value=[]) as c, \
             patch.object(cm, "alert_unhealthy") as a, patch.object(sys, "argv", ["x"]):
            cm.main()
        c.assert_called_once(); a.assert_called_once_with(conn, [])


class TestFunctional(unittest.TestCase):
    def test_stale_and_empty_tables_flagged(self):
        comps = [{"name": "stale", "proc": "a", "write_sql": "SELECT 1", "stale_sla_s": 60},
                 {"name": "down", "host": "192.168.1.250", "port": 9, "health_path": None}]
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm, "snapshot_processes", return_value=[]), \
             patch.object(cm, "find_process", return_value=(1.0, 0.0, None)), \
             patch.object(cm, "tcp_probe", return_value=0):
            rows = cm.collect(_Conn(age=999.0))
        self.assertEqual((rows[0][3], rows[0][8]), (1, 0))
        self.assertIn("STALE", rows[0][9])
        self.assertEqual((rows[1][3], rows[1][8]), (0, 0))
        with patch.object(cm, "COMPONENTS", comps[:1]), patch.object(cm, "snapshot_processes", return_value=[]), \
             patch.object(cm, "find_process", return_value=(1.0, 0.0, None)):
            rows = cm.collect(_Conn(age=None))
        self.assertIn("output table empty", rows[0][9])

    def test_main_once_prints_summary_and_closes(self):
        conn = _Conn()
        comps = [{"name": "svc", "host": "192.168.1.250", "port": 9, "health_path": None}]
        buf = io.StringIO()
        with patch.object(cm, "COMPONENTS", comps), patch.object(cm.psycopg2, "connect", return_value=conn), \
             patch.object(cm, "snapshot_processes", return_value=None), patch.object(cm, "tcp_probe", return_value=1), \
             patch.object(sys, "argv", ["x", "--once"]), redirect_stdout(buf):
            cm.main()
        self.assertIn("1 components, 1 up", buf.getvalue())
        self.assertTrue(conn.closed)
        self.assertEqual(len(conn.many), 1)


class TestFrame(unittest.TestCase):
    def test_help_exits_zero_with_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:      # LOG_PATH follows HOME -> real logs untouched
            r = subprocess.run([sys.executable, str(SCRIPTS / "nova_component_metrics.py"), "--help"],
                               capture_output=True, text=True, timeout=30,
                               env={**os.environ, "NOVA_TEST_QUIET": "1", "HOME": home})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--once", r.stdout)

    def test_import_never_runs_main(self):
        self.assertIn('if __name__ == "__main__":', SRC)
        with tempfile.TemporaryDirectory() as home:
            r = subprocess.run([sys.executable, "-c", "import nova_component_metrics"], cwd=str(SCRIPTS),
                               capture_output=True, text=True, timeout=30,
                               env={**os.environ, "NOVA_TEST_QUIET": "1", "HOME": home})
            log = Path(home) / ".openclaw/logs/component_metrics.log"
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "")
            self.assertFalse(log.exists() and log.read_text())   # no cycle ran, nothing logged


if __name__ == "__main__":
    unittest.main()
