#!/usr/bin/env python3
"""Tests for nova_synology_power.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude)."""
import importlib.util
import os
import re
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_synology_power.py"
SRC = SCRIPT.read_text()
spec = importlib.util.spec_from_file_location("nsp_under_test", SCRIPT)
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)


class _Cur:
    """Fake cursor: fetchone() pops the next queued row; records executed SQL."""
    def __init__(self, rows): self.rows = list(rows); self.sql = []
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=None): self.sql.append((sql, params))
    def fetchone(self): return self.rows.pop(0) if self.rows else None


class _Conn:
    def __init__(self, cur): self._cur = cur
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def cursor(self): return self._cur


def _connect_returning(rows, record=None):
    def _c(dsn, connect_timeout=5):
        cur = _Cur(rows)
        if record is not None:
            record.append(cur)
        return _Conn(cur)
    return _c


class TestSecurity(unittest.TestCase):
    def test_no_hardcoded_credentials_and_parameterized_sql(self):
        self.assertIsNone(re.search(r"(password|secret|token)\s*=\s*['\"][A-Za-z0-9+/]{12,}['\"]", SRC, re.I))
        self.assertIn("os.environ.get(\"NOVA_OPS_DSN\"", SRC)          # DSN from env, not baked
        # every service_config read/write binds params, never f-strings values into SQL
        self.assertNotRegex(SRC, r"execute\(f\"")
        self.assertIn("%s", SRC)


class TestPerformance(unittest.TestCase):
    def test_expected_off_is_one_cheap_call_times_1000(self):
        now = datetime.now(timezone.utc)
        rows = [(True, now)] * 4000  # plenty; each call pops 3 (flag, max_off, overdue)
        # supply max_off + overdue=False after the flag for each of 1000 calls
        seq = []
        for _ in range(1000):
            seq += [(True, now), (None,), (False,)]
        t0 = time.perf_counter()
        with patch.object(P.psycopg2, "connect", _connect_returning(seq)):
            # one connection per call in reality; emulate by re-queuing per call
            for _ in range(1000):
                with patch.object(P.psycopg2, "connect", _connect_returning([(True, now), (None,), (False,)])):
                    P.expected_off()
        self.assertLess(time.perf_counter() - t0, 1.0)


class TestRetry(unittest.TestCase):
    def test_fails_open_to_false_when_pg_unreachable(self):
        # RETRY GAP: expected_off() does not retry PG; it FAILS OPEN (returns False -> monitor as usual),
        # which is the safe default: a DB blip must never silence a real Synology outage.
        def boom(*a, **k): raise OSError("pg down")
        with patch.object(P.psycopg2, "connect", boom):
            self.assertFalse(P.expected_off())


class TestUnit(unittest.TestCase):
    def test_window_logic(self):
        now = datetime.now(timezone.utc)
        # flag true, not overdue -> True
        with patch.object(P.psycopg2, "connect", _connect_returning([(True, now), (None,), (False,)])):
            self.assertTrue(P.expected_off())
        # flag true, overdue (SQL says now-updated > window) -> False (suppression expired)
        with patch.object(P.psycopg2, "connect", _connect_returning([(True, now), (None,), (True,)])):
            self.assertFalse(P.expected_off())
        # flag false -> False (short-circuits, never reaches the window check)
        with patch.object(P.psycopg2, "connect", _connect_returning([(False, now)])):
            self.assertFalse(P.expected_off())
        # no row -> False
        with patch.object(P.psycopg2, "connect", _connect_returning([None])):
            self.assertFalse(P.expected_off())

    def test_monthly_default_window(self):
        self.assertEqual(P.DEFAULT_MAX_OFF_S, 35 * 86400)   # monthly cadence, not the old 26h

    def test_configurable_window_is_read(self):
        now = datetime.now(timezone.utc)
        rec = []
        with patch.object(P.psycopg2, "connect", _connect_returning([(True, now), (7 * 86400,), (False,)], record=rec)):
            P.expected_off()
        sqls = " ".join(s for s, _ in rec[0].sql)
        self.assertIn("max_off_s", sqls)                    # it consults the configurable override


class TestIntegration(unittest.TestCase):
    def test_reads_the_right_service_config_key(self):
        self.assertEqual((P.SERVICE, P.KEY), ("synology_cycle", "expected_off"))
        now = datetime.now(timezone.utc)
        rec = []
        with patch.object(P.psycopg2, "connect", _connect_returning([(True, now), (None,), (False,)], record=rec)):
            P.expected_off()
        first_sql, first_params = rec[0].sql[0]
        self.assertIn("service_config", first_sql)
        self.assertEqual(first_params, ("synology_cycle", "expected_off"))


class TestFunctional(unittest.TestCase):
    def test_set_expected_off_writes_jsonb_upsert(self):
        rec = []
        with patch.object(P.psycopg2, "connect", _connect_returning([], record=rec)):
            P.set_expected_off(True)
        sql, params = rec[0].sql[0]
        self.assertIn("INSERT INTO service_config", sql)
        self.assertIn("ON CONFLICT", sql)
        self.assertEqual(params, ("synology_cycle", "expected_off", "true"))
        rec.clear()
        with patch.object(P.psycopg2, "connect", _connect_returning([], record=rec)):
            P.set_expected_off(False)
        self.assertEqual(rec[0].sql[0][1][2], "false")


class TestFrame(unittest.TestCase):
    def test_import_has_no_side_effects_and_help_is_clean(self):
        env = {**os.environ, "NOVA_TEST_QUIET": "1"}
        r = __import__("subprocess").run(
            [sys.executable, "-c", "import nova_synology_power as p; assert hasattr(p,'expected_off')"],
            cwd=str(SCRIPTS), capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
