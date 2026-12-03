#!/usr/bin/env python3
"""Tests for nova_delegate.py — the 7 house categories (Security, Performance, Retry, Unit, Integration, Functional,
Frame). Rosetta, nova_lb and PG are mocked; nothing leaves the process. Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_delegate.py"
SRC = SCRIPT.read_text()

spec = importlib.util.spec_from_file_location("nova_delegate", SCRIPT)
D = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D)

CAND = [{"name": "mac-studio", "protocol": "ollama"}, {"name": "nova-core10", "protocol": "ollama"}]


def ok(text="done", model="qwen3-8b"):
    return {"success": True, "text": text, "model": model, "node": "mac-studio", "tok_s": 50.0, "tokens_out": 3}


class Base(unittest.TestCase):
    def setUp(self):
        # Every outbound path stubbed for every test: PG log, LB lookup, rosetta.
        self.p_log = patch.object(D, "log_action")
        self.log = self.p_log.start()
        self.p_cands = patch.object(D, "candidates_for", return_value=list(CAND))
        self.cands = self.p_cands.start()
        self.p_chat = patch.object(D.nova_rosetta, "chat", return_value=ok())
        self.chat = self.p_chat.start()

    def tearDown(self):
        patch.stopall()


class TestSecurity(Base):
    def test_no_hardcoded_credentials(self):
        self.assertIsNone(re.search(r"(password|passwd|secret|token)\s*=\s*['\"][^'\"]+['\"]", SRC, re.I))

    def test_sql_is_parameterized(self):
        self.assertIn("VALUES (%s, 'delegate', %s, %s, %s)", SRC)
        self.assertNotRegex(SRC, r'execute\(f["\']')

    def test_log_truncates_task(self):
        self.p_log.stop()
        cur = MagicMock()
        conn = MagicMock()
        conn.__enter__.return_value.cursor.return_value.__enter__.return_value = cur
        with patch.dict(sys.modules, {"psycopg2": MagicMock(connect=MagicMock(return_value=conn))}):
            D.log_action("jr", "x" * 5000, ok(), 1.0)
        self.assertLessEqual(len(cur.execute.call_args[0][1][2]), 500)


class TestPerformance(Base):
    def test_build_prompt_bounded(self):
        files = [(f"f{i}", "y" * 1000) for i in range(10_000)]
        t0 = time.time()
        prompt = D.build_prompt("t", files)
        self.assertLess(time.time() - t0, 2.0)
        self.assertLessEqual(len(prompt), D.MAX_INPUT_CHARS + 100)

    def test_fanout_capped(self):
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for i in range(3):
                p = Path(td) / f"{i}.log"
                p.write_text("x")
                paths.append(str(p))
            with patch.object(D, "ThreadPoolExecutor", wraps=D.ThreadPoolExecutor) as tpe, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                D.main(["--each", "--fanout", "99", "t", "--files", *paths])
            self.assertEqual(tpe.call_args[0][0], D.MAX_FANOUT)


class TestRetry(Base):
    def test_falls_through_chain_after_failures(self):
        self.chat.side_effect = [{"success": False, "error": "boom"}, {"success": False, "error": "boom"}, ok()]
        with patch.object(D.nova_rosetta, "canonical", side_effect=lambda m: m):
            res = D.run("jr", "p")
        self.assertTrue(res["success"])
        self.assertEqual(self.chat.call_count, 3)
        self.assertEqual(len(res["tried"]), 2)

    def test_log_fails_open(self):
        self.p_log.stop()
        boom = MagicMock(connect=MagicMock(side_effect=OSError("pg down")))
        with patch.dict(sys.modules, {"psycopg2": boom}), redirect_stderr(io.StringIO()) as err:
            D.log_action("jr", "t", ok(), 1.0)   # must not raise
        self.assertIn("skipped", err.getvalue())


class TestUnit(Base):
    def test_quiet_hours_window(self):
        self.assertTrue(D.in_quiet_hours(datetime(2026, 1, 1, 23, 0)))
        self.assertTrue(D.in_quiet_hours(datetime(2026, 1, 1, 3, 59)))
        self.assertFalse(D.in_quiet_hours(datetime(2026, 1, 1, 4, 0)))
        self.assertFalse(D.in_quiet_hours(datetime(2026, 1, 1, 21, 29)))

    def test_rotate(self):
        self.assertEqual(D.rotate([1, 2, 3], 1), [2, 3, 1])
        self.assertEqual(D.rotate([1, 2, 3], 4), [2, 3, 1])
        self.assertEqual(D.rotate([], 2), [])

    def test_read_files_truncates_and_survives_missing(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "big.txt"
            p.write_text("z" * 100)
            got = dict(D.read_files([str(p), str(Path(td) / "nope")], per_file=10))
        self.assertIn("truncated", got[str(p)])
        self.assertIn("unreadable", got[str(Path(td) / "nope")])

    def test_exit_codes(self):
        self.assertEqual(D.exit_code({"success": False}), D.EXIT_FAIL)
        self.assertEqual(D.exit_code({"success": True, "escalated": True}), D.EXIT_ESCALATE)
        self.assertEqual(D.exit_code({"success": True, "escalated": False}), D.EXIT_OK)


class TestIntegration(Base):
    def test_uses_rosetta_and_skips_uncatalogued(self):
        with patch.object(D.nova_rosetta, "canonical", side_effect=lambda m: None if m == "qwen3.5-9b" else m):
            res = D.run("jr", "p")
        self.assertEqual(self.chat.call_args[0][0], "qwen3-8b")
        self.assertTrue(res["success"])

    def test_quiet_hours_excludes_bedroom_node(self):
        with patch.object(D, "in_quiet_hours", return_value=True):
            D.run("jr", "p")
        self.assertIn("nova-core7", self.cands.call_args[0][1])

    def test_dsn_not_localhost(self):
        self.assertNotIn("host=localhost", D.PG_DSN)

    def test_escalate_detected(self):
        self.chat.return_value = ok("ESCALATE: need logs")
        self.assertTrue(D.run("sr", "p")["escalated"])


class TestFunctional(Base):
    def test_golden_path_prints_and_logs(self):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            rc = D.main(["summarize"])
        self.assertEqual(rc, 0)
        self.assertIn("done", out.getvalue())
        self.log.assert_called_once()

    def test_no_nodes_exits_2(self):
        self.cands.return_value = []
        with redirect_stdout(io.StringIO()) as out:
            rc = D.main(["summarize"])
        self.assertEqual(rc, D.EXIT_FAIL)
        self.assertIn("failed", out.getvalue())
        self.chat.assert_not_called()


class TestFrame(unittest.TestCase):
    def test_help_exits_zero(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "NOVA_TEST_QUIET": "1"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("--tier", r.stdout)

    def test_import_does_not_run_main(self):
        self.assertTrue(hasattr(D, "main"))


if __name__ == "__main__":
    unittest.main()
