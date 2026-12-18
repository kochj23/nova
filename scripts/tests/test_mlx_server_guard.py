#!/usr/bin/env python3
"""Tests for mlx_server_guard.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). mlx_lm is faked; nothing is served and no model is loaded.
Written by Jordan Koch (via Claude)."""
import os
import re
import subprocess
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import mlx_server_guard as G  # noqa: E402

SCRIPT = SCRIPTS / "mlx_server_guard.py"
SRC = SCRIPT.read_text()


def _args(exc, name="Thread-1 (_generate)"):
    thread = threading.Thread(name=name)
    return types.SimpleNamespace(exc_type=type(exc), exc_value=exc, exc_traceback=None, thread=thread)


def _fake_mlx(serve):
    pkg = types.ModuleType("mlx_lm")
    server = types.ModuleType("mlx_lm.server")
    server.main = serve
    pkg.server = server
    return {"mlx_lm": pkg, "mlx_lm.server": server}


class TestSecurity(unittest.TestCase):
    def test_no_credentials_or_personal_paths(self):
        self.assertNotRegex(SRC, r"(?i)(api[_-]?key|password|secret|token)\s*=\s*['\"]")
        self.assertNotRegex(SRC, r"/Users/\w+/")

    def test_no_shell_or_network(self):
        self.assertNotRegex(SRC, r"(?m)^\s*(import|from)\s+(subprocess|urllib|socket|requests)\b|os\.system\(")


class TestPerformance(unittest.TestCase):
    def test_hook_is_cheap(self):
        t0 = time.time()
        with patch.object(sys, "stderr", new=open(os.devnull, "w")) as sink:
            for _ in range(10_000):
                G.thread_died(_args(SystemExit(0)), _exit=lambda c: None)
            sink.close()
        self.assertLess(time.time() - t0, 2.0)


class TestRetry(unittest.TestCase):
    # RETRY GAP: thread_died — deliberate. The guard never retries in-process: a dead generator thread cannot
    # be revived, so the retry IS the process exit plus launchd KeepAlive. Proven here: it always exits non-zero.
    def test_exit_code_is_nonzero_so_keepalive_relaunches(self):
        codes = []
        with patch.object(sys, "stderr", new=open(os.devnull, "w")) as sink:
            G.thread_died(_args(RuntimeError("[METAL] Insufficient Memory")), _exit=codes.append)
            sink.close()
        self.assertEqual(codes, [G.EXIT_THREAD_DIED])
        self.assertNotEqual(G.EXIT_THREAD_DIED, 0)


class TestUnit(unittest.TestCase):
    def test_system_exit_is_ignored(self):
        codes = []
        G.thread_died(_args(SystemExit(0)), _exit=codes.append)
        self.assertEqual(codes, [])

    def test_thread_without_object(self):
        codes = []
        a = _args(ValueError("x")); a.thread = None
        with patch.object(sys, "stderr", new=open(os.devnull, "w")) as sink:
            G.thread_died(a, _exit=codes.append)
            sink.close()
        self.assertEqual(codes, [G.EXIT_THREAD_DIED])

    def test_selftest_passes(self):
        self.assertEqual(G.selftest(), 0)


class TestIntegration(unittest.TestCase):
    def test_real_thread_exception_reaches_the_hook(self):
        codes = []
        saved = threading.excepthook
        threading.excepthook = lambda a: G.thread_died(a, _exit=codes.append)
        try:
            with patch.object(sys, "stderr", new=open(os.devnull, "w")) as sink:
                t = threading.Thread(target=lambda: 1 / 0, name="_generate")
                t.start(); t.join()
                sink.close()
        finally:
            threading.excepthook = saved
        self.assertEqual(codes, [G.EXIT_THREAD_DIED])


class TestFunctional(unittest.TestCase):
    def setUp(self):
        self.saved_hook, self.saved_argv = threading.excepthook, list(sys.argv)

    def tearDown(self):
        threading.excepthook, sys.argv = self.saved_hook, self.saved_argv

    def test_main_installs_hook_and_passes_arguments_through(self):
        seen = {}

        def serve():
            seen["argv"] = list(sys.argv); seen["hook"] = threading.excepthook
            return 0

        with patch.dict(sys.modules, _fake_mlx(serve)):
            rc = G.main(["--model", "m", "--port", "5050"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["argv"], ["mlx_lm.server", "--model", "m", "--port", "5050"])
        self.assertIs(seen["hook"], G.thread_died)

    def test_server_start_failure_propagates(self):
        def serve():
            raise OSError("address in use")

        with patch.dict(sys.modules, _fake_mlx(serve)):
            with self.assertRaises(OSError):
                G.main(["--port", "5050"])


class TestFrame(unittest.TestCase):
    def test_selftest_subprocess_exits_zero(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "--guard-selftest"], capture_output=True, text=True,
                           timeout=30, env={**os.environ, "NOVA_TEST_QUIET": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("selftest: ok", r.stdout)

    def test_import_does_not_serve(self):
        self.assertTrue(re.search(r'if __name__ == "__main__":', SRC))


if __name__ == "__main__":
    unittest.main()
