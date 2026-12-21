#!/usr/bin/env python3
"""Tests for the bridge reachability row nova_homekit_outlets.py writes (2026-12-21): the NovaHomeKit bridge
answered HTTP with 1 of 64 accessories reachable and every check on it passed. unittest only.
Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_homekit_outlets.py"


def _load():
    spec = importlib.util.spec_from_file_location("hk_outlets_reach_t", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"nova_notify": MagicMock()}):
        spec.loader.exec_module(mod)
    return mod


hk = _load()


def accs(reachable, total):
    return [{"name": f"a{i}", "room": "r", "reachable": i < reachable, "services": []} for i in range(total)]


class TestReachability(unittest.TestCase):
    def test_normal_day_is_up(self):
        self.assertEqual(hk.reachability(accs(56, 64)), ("up", "56/64 accessories reachable"))

    def test_one_of_64_is_down(self):
        self.assertEqual(hk.reachability(accs(1, 64)), ("down", "1/64 accessories reachable"))

    def test_threshold_edge(self):
        self.assertEqual(hk.reachability(accs(48, 64))[0], "up")      # exactly 75 %
        self.assertEqual(hk.reachability(accs(47, 64))[0], "down")

    def test_empty_or_unmarked_list_is_down(self):
        self.assertEqual(hk.reachability([])[0], "down")
        self.assertEqual(hk.reachability([{"name": "x"}])[0], "down")   # no 'reachable' key is not reachable


class TestRow(unittest.TestCase):
    def test_row_shape_and_parameters(self):
        cur = MagicMock()
        self.assertEqual(hk.record_reachability(cur, accs(1, 64), 12), ("down", "1/64 accessories reachable"))
        sql, params = cur.execute.call_args.args
        self.assertIn("INSERT INTO health_checks", sql)
        self.assertIn("'novahomekit_accessories', 'mac-studio', 'nova_homekit_outlets'", sql)
        self.assertEqual(params, ("down", 12, "1/64 accessories reachable"))

    def test_run_once_writes_the_row_from_the_same_read(self):
        conn = MagicMock(); cur = conn.cursor.return_value
        with patch.object(hk, "fetch", return_value=accs(57, 64)) as f, \
                patch.object(hk.psycopg2, "connect", return_value=conn), redirect_stdout(io.StringIO()) as out:
            hk.run_once(False)
        f.assert_called_once()                                   # no second request to the bridge
        rows = [c.args for c in cur.execute.call_args_list if "INSERT INTO health_checks" in c.args[0]]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][1][0], rows[0][1][2]), ("up", "57/64 accessories reachable"))
        self.assertIn("bridge up: 57/64 accessories reachable", out.getvalue())

    def test_row_carries_counts_only(self):
        cur = MagicMock()
        with patch.object(hk.hk, "auth_headers", return_value={"Authorization": "Bearer SENTINEL"}):
            hk.record_reachability(cur, accs(3, 4))
        self.assertNotIn("SENTINEL", repr(cur.execute.call_args))


if __name__ == "__main__":
    unittest.main()
