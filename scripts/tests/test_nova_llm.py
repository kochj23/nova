#!/usr/bin/env python3
"""Tests for nova_llm.py — the one client for the inference-router front door (2026-12-04). The 7 house categories
(Security, Performance, Retry, Unit, Integration, Functional, Frame); urlopen is faked, no network.
Written by Jordan Koch (via Claude)."""
import io
import json
import re
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import nova_llm as L  # noqa: E402
import nova_intent_router as shim  # noqa: E402

SRC = (SCRIPTS / "nova_llm.py").read_text()


class _Resp(io.BytesIO):
    def __init__(self, obj, headers=None):
        super().__init__(json.dumps(obj).encode())
        self.headers = headers or {"X-Nova-Backend": "192.168.1.6:11434"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Fake:
    def __init__(self, plan):
        self.plan, self.calls = plan, []

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, json.loads(req.data)))
        for pre, ans in self.plan.items():
            if req.full_url.startswith(pre):
                if isinstance(ans, Exception):
                    raise ans
                return _Resp(ans)
        raise OSError("no route")


class TestSecurity(unittest.TestCase):
    def test_routers_are_lan(self):
        for u in L.ROUTERS:
            self.assertRegex(u, r"^http://192\.168\.1\.\d+:37475$")

    def test_no_cloud_anywhere(self):
        self.assertNotRegex(SRC, r"openrouter\.ai|api\.openai\.com|anthropic\.com")

    def test_private_task_error_says_never_cloud(self):
        with patch.object(urllib.request, "urlopen", Fake({})):
            r = L.route("health_query", "x")
        self.assertFalse(r["success"])
        self.assertIn("NEVER", r["error"])
        self.assertEqual(r["privacy"], "private")

    def test_route_drops_num_ctx(self):
        f = Fake({"http://192.168.1.2": {"message": {"content": "ok"}}})
        with patch.object(urllib.request, "urlopen", f):
            L.route("code_review", "x", options={"num_ctx": 131072, "temperature": 0})
        self.assertNotIn("num_ctx", f.calls[0][1]["options"])


class TestPerformance(unittest.TestCase):
    def test_first_router_answer_is_one_call(self):
        f = Fake({"http://192.168.1.2": {"message": {"content": "ok"}}})
        with patch.object(urllib.request, "urlopen", f):
            t0 = time.time()
            self.assertEqual(L.chat("hi", intent="fast"), "ok")
        self.assertEqual(len(f.calls), 1)
        self.assertLess(time.time() - t0, 1)


class TestRetry(unittest.TestCase):
    def test_router_down_next_router(self):
        f = Fake({"http://192.168.1.2": OSError("down"), "http://192.168.1.86": {"message": {"content": "ok"}}})
        with patch.object(urllib.request, "urlopen", f):
            self.assertEqual(L.chat("hi"), "ok")
        self.assertEqual([c[0] for c in f.calls], [L.ROUTERS[0] + "/api/chat", L.ROUTERS[1] + "/api/chat"])

    def test_empty_reply_tries_next_router(self):
        f = Fake({"http://192.168.1.2": {"message": {"content": ""}}, "http://192.168.1.86": {"message": {"content": "x"}}})
        with patch.object(urllib.request, "urlopen", f):
            self.assertEqual(L.chat("hi"), "x")

    def test_all_down_returns_empty(self):
        with patch.object(urllib.request, "urlopen", Fake({})):
            self.assertEqual(L.chat("hi"), "")

    def test_dead_router_is_tried_last_next_time(self):
        L._DOWN.clear()
        f = Fake({"http://192.168.1.2": OSError("black hole"), "http://192.168.1.86": {"message": {"content": "ok"}}})
        with patch.object(urllib.request, "urlopen", f):
            L.chat("a")
            L.chat("b")
        self.assertEqual([c[0].split(":37475")[0] for c in f.calls],
                         ["http://192.168.1.2", "http://192.168.1.86", "http://192.168.1.86"])
        L._DOWN.clear()

    def test_post_4xx_is_final(self):
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, None)
        with patch.object(urllib.request, "urlopen", boom):
            with self.assertRaises(urllib.error.HTTPError):
                L.post("/api/chat", {})


class TestUnit(unittest.TestCase):
    def test_task_to_intent(self):
        self.assertEqual(L.router_intent("code_review"), "code")
        self.assertEqual(L.router_intent("classify"), "fast")
        self.assertEqual(L.router_intent("email_reply"), "mlx")
        self.assertEqual(L.router_intent("conversation"), "heavy")
        self.assertEqual(L.router_intent("architecture"), "reason")
        self.assertEqual(L.router_intent("camera_analysis"), "vision")
        self.assertEqual(L.router_intent("background"), "background")
        self.assertEqual(L.router_intent("never-heard-of-it"), "heavy")

    def test_strip_think(self):
        self.assertEqual(L._strip("<think>a</think> b"), "b")
        self.assertEqual(L._strip("plan</think>\nanswer"), "answer")

    def test_payload_shape(self):
        f = Fake({"http://192.168.1.2": {"message": {"content": "ok"}}})
        with patch.object(urllib.request, "urlopen", f):
            L.chat("p", "s", intent="background", max_tokens=7, temperature=0.2, fmt="json")
        body = f.calls[0][1]
        self.assertEqual((body["model"], body["think"], body["format"], body["options"]["num_predict"]),
                         ("background", False, "json", 7))
        self.assertEqual(body["messages"][0], {"role": "system", "content": "s"})
        self.assertNotIn("keep_alive", body)


class TestIntegration(unittest.TestCase):
    def test_shim_keeps_old_imports(self):
        self.assertIn("health_query", shim.PRIVATE_INTENTS)
        self.assertEqual(shim.CLOUD_INTENTS, frozenset())
        self.assertIs(shim.route, L.route)
        self.assertEqual(shim.INTENT_MAP["code_review"][1], "code")

    def test_route_result_shape(self):
        f = Fake({"http://192.168.1.2": {"model": "qwen3-coder:30b", "message": {"content": "done"}}})
        with patch.object(urllib.request, "urlopen", f):
            r = L.route("code_review", "x")
        self.assertEqual((r["success"], r["response"], r["model"], r["intent"]), (True, "done", "qwen3-coder:30b", "code_review"))
        self.assertTrue(r["backend"].startswith("router:"))


class TestFunctional(unittest.TestCase):
    def test_embed(self):
        f = Fake({"http://192.168.1.2": {"embedding": [0.1, 0.2]}})
        with patch.object(urllib.request, "urlopen", f):
            self.assertEqual(L.embed("x"), [0.1, 0.2])
        self.assertEqual(f.calls[0][1]["model"], "embed")

    def test_image_generation_is_not_an_llm_task(self):
        self.assertEqual(L.route("image_generation", "a cat")["backend"], "swarmui")


class TestFrame(unittest.TestCase):
    def test_stdlib_only(self):
        tops = set(re.findall(r"^(?:import|from) (\w+)", SRC, re.M))
        self.assertTrue(tops <= {"json", "os", "re", "sys", "time", "urllib", "argparse"}, tops)

    def test_documented_intents(self):
        for i in L.INTENTS:
            self.assertIn(i, SRC.split('"""')[1])


if __name__ == "__main__":
    unittest.main()
