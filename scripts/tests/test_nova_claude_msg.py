#!/usr/bin/env python3
"""Tests for nova_claude_msg.py — the 7 house categories (Security, Performance, Retry, Unit, Integration, Functional,
Frame). PG, Keychain and the fleet store are mocked. Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_claude_msg.py"
SRC = SCRIPT.read_text()

spec = importlib.util.spec_from_file_location("nova_claude_msg_t", SCRIPT)
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

KEY = b"t" * 64


class _Cur:
    def __init__(self, rows=None, one=(1,)):
        self.rows, self.one, self.sql, self.params = rows or [], one, [], []

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)

    def fetchall(self): return self.rows
    def fetchone(self): return self.one


class _Conn:
    def __init__(self, cur): self.cur, self.commits = cur, 0
    def cursor(self, **kw): return self.cur
    def commit(self): self.commits += 1
    def close(self): pass


def signed(direction="to_claude_code", sender="s", message="m", **kw):
    return M.sign_meta(direction, sender, message, None, key=KEY, **kw)


class TestSecurity(unittest.TestCase):
    def test_no_hardcoded_key(self):
        self.assertIsNone(re.search(r"[0-9a-f]{64}", SRC))

    def test_sql_parameterized(self):
        self.assertNotRegex(SRC, r'execute\(\s*f["\']')

    def test_tamper_any_signed_field_fails(self):
        meta = signed(message="ls", to_host="office-2")
        self.assertEqual(M.verify("to_claude_code", "s", "ls", meta, key=KEY), (True, "ok"))
        self.assertFalse(M.verify("to_claude_code", "s", "rm", meta, key=KEY)[0])
        self.assertFalse(M.verify("to_claude_code", "other", "ls", meta, key=KEY)[0])
        self.assertFalse(M.verify("to_claude_session", "s", "ls", meta, key=KEY)[0])
        self.assertFalse(M.verify("to_claude_code", "s", "ls", {**meta, "to_host": "x"}, key=KEY)[0])

    def test_wrong_key_fails(self):
        self.assertEqual(M.verify("to_claude_code", "s", "m", signed(), key=b"x" * 64)[1], "bad signature")

    def test_stale_and_unsigned(self):
        meta = signed()
        self.assertIn("stale", M.verify("to_claude_code", "s", "m", meta, key=KEY,
                                        now=meta["ts"] + M.MAX_AGE_S + 1)[1])
        self.assertEqual(M.verify("to_claude_code", "s", "m", {}, key=KEY), (False, "unsigned"))

    def test_missing_key_is_untrusted_not_crash(self):
        with patch.object(M, "load_key", side_effect=KeyError("x")):
            self.assertFalse(M.verify("to_claude_code", "s", "m", {"sig": "a", "ts": int(time.time()),
                                                                   "nonce": "n"})[0])


class TestPerformance(unittest.TestCase):
    def test_sign_verify_10k(self):
        t0 = time.time()
        for i in range(10_000):
            meta = signed(message=str(i))
            M.verify("to_claude_code", "s", str(i), meta, key=KEY)
        self.assertLess(time.time() - t0, 5.0)


class TestRetry(unittest.TestCase):
    def test_wait_reply_polls_until_answer(self):
        cur = _Cur()
        answers = iter([None, None, (9, "claude-code@x", "done", {})])
        cur.fetchone = lambda: next(answers)
        sleeps = []
        rep = M.wait_reply(_Conn(cur), 5, timeout=60, _sleep=sleeps.append)
        self.assertEqual(rep["message"], "done")
        self.assertEqual(len(sleeps), 2)

    def test_wait_reply_times_out(self):
        cur = _Cur(one=None)
        self.assertIsNone(M.wait_reply(_Conn(cur), 5, timeout=0, _sleep=lambda s: None))

    def test_load_key_falls_back_to_fleet_store(self):
        M._key_cache = None
        fake = MagicMock(get_secret=MagicMock(return_value="v" * 64))
        with patch.object(M.subprocess, "run", return_value=MagicMock(stdout="")), \
                patch.dict(sys.modules, {"nova_secrets": fake}):
            self.assertEqual(M.load_key(), b"v" * 64)
        M._key_cache = None


class TestUnit(unittest.TestCase):
    def test_unknown_direction_rejected(self):
        with self.assertRaises(ValueError):
            M.sign_meta("to_everyone", "s", "m", key=KEY)

    def test_meta_fields(self):
        meta = signed(to_session="abc")
        for k in ("from_host", "ts", "nonce", "sig", "to_session"):
            self.assertIn(k, meta)
        self.assertNotIn("to_host", meta)

    def test_nonces_unique(self):
        self.assertNotEqual(signed()["nonce"], signed()["nonce"])

    def test_host_lowercase_short(self):
        with patch.object(M.socket, "gethostname", return_value="Office-M4-2.local"):
            self.assertEqual(M.host(), "office-m4-2")

    def test_resolve_aliases(self):
        self.assertEqual(M.resolve("Studio"), "nova-core8")
        self.assertEqual(M.resolve(" nova-core7 "), "nova-core7")

    def test_format_inbox_flags_unverified(self):
        out = M.format_inbox([{"id": 1, "sender": "a", "message": "hi", "verified": False, "why": "unsigned"}])
        self.assertIn("UNVERIFIED: unsigned", out)


class TestIntegration(unittest.TestCase):
    def test_send_inserts_signed_row(self):
        cur = _Cur(one=(42,))
        with patch.object(M, "load_key", return_value=KEY):
            rid = M.send(_Conn(cur), "to_claude_code", "hello", sender="hub", to_host="nova-core8")
        self.assertEqual(rid, 42)
        direction, sender, message, meta = cur.params[0]
        meta = json.loads(meta)
        self.assertEqual(meta["to_host"], "nova-core8")
        self.assertEqual(M.verify(direction, sender, message, meta, key=KEY), (True, "ok"))

    def test_fetch_inbox_verifies_each(self):
        good = signed("to_claude_session", "hub", "note", to_host="office-2")
        cur = _Cur(rows=[(2, "x", "forged", {"to_host": "office-2"}), (1, "hub", "note", good)])
        with patch.object(M, "load_key", return_value=KEY):
            items = M.fetch_inbox(_Conn(cur), host_name="office-2")
        self.assertEqual([i["id"] for i in items], [1, 2])
        self.assertEqual([i["verified"] for i in items], [True, False])
        self.assertIn("SKIP LOCKED", cur.sql[0])


class TestFunctional(unittest.TestCase):
    def test_cli_ask_wait(self):
        cur = _Cur(one=(7,))
        conn = _Conn(cur)
        with patch.object(M, "_connect", return_value=conn), patch.object(M, "load_key", return_value=KEY), \
                patch.object(M, "wait_reply", return_value={"message": "pong"}), redirect_stdout(io.StringIO()) as o:
            self.assertEqual(M.main(["ask", "nova-core8", "ping", "--wait", "5"]), 0)
        self.assertIn("pong", o.getvalue())

    def test_cli_ask_no_reply_exits_2(self):
        cur = _Cur(one=(7,))
        with patch.object(M, "_connect", return_value=_Conn(cur)), patch.object(M, "load_key", return_value=KEY), \
                patch.object(M, "wait_reply", return_value=None), redirect_stdout(io.StringIO()):
            self.assertEqual(M.main(["ask", "x", "ping", "--wait", "1"]), 2)

    def test_cli_tell_session_vs_host(self):
        cur = _Cur(one=(8,))
        with patch.object(M, "_connect", return_value=_Conn(cur)), patch.object(M, "load_key", return_value=KEY), \
                redirect_stdout(io.StringIO()):
            M.main(["tell", "48336c5c-e9fc-4050-936b-773d3a4f4c0f", "hi"])
            M.main(["tell", "Office-2", "hi"])
        m1, m2 = json.loads(cur.params[0][3]), json.loads(cur.params[1][3])
        self.assertIn("to_session", m1)
        self.assertEqual(m2["to_host"], "office-2")


class TestFrame(unittest.TestCase):
    def test_help(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "NOVA_TEST_QUIET": "1"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("ask", r.stdout)

    def test_import_clean(self):
        self.assertTrue(callable(M.main))


if __name__ == "__main__":
    unittest.main()
