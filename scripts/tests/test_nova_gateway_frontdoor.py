#!/usr/bin/env python3
"""Tests for the gateway's one-front-door chat path (2026-12-04): chat -> nova_inference_router (intent 'chat') on
.2/.86/.10 -> the routers' MLX intent -> DEGRADED direct-Ollama emergency path -> OpenRouter (never for private
turns). The 7 house categories (Security, Performance, Retry, Unit, Integration, Functional, Frame); http is faked,
no network. Written by Jordan Koch (via Claude)."""
import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SRC = (SCRIPTS / "nova_gateway" / "router.py").read_text()

with patch("psycopg2.connect", side_effect=OSError("offline test")):
    import nova_gateway.router as rt
    import nova_gateway.config as cfg

R1, R2, R3 = "http://r1:37475", "http://r2:37475", "http://r3:37475"
PRIVATE_MSG = [{"role": "user", "content": "Jordan's blood pressure was 150 today, what does that mean for me"}]


class _Resp:
    def __init__(self, data, status=200, headers=None):
        self.data, self.status_code, self.headers, self.text = data, status, headers or {}, str(data)

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Http:
    """plan: {url-prefix: Exception | dict | (status, dict)} — first matching prefix wins; GET /health and /api/tags
    answer 200 unless the prefix maps to an Exception."""
    def __init__(self, plan):
        self.plan, self.calls = plan, []

    def _match(self, url):
        for pre, ans in self.plan.items():
            if url.startswith(pre):
                return ans
        return RuntimeError(f"no route for {url}")

    async def get(self, url, timeout=None):
        self.calls.append(("GET", url, None))
        ans = self._match(url)
        if isinstance(ans, Exception):
            raise ans
        return _Resp({}, 200)

    async def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, json))
        ans = self._match(url)
        if isinstance(ans, Exception):
            raise ans
        if isinstance(ans, tuple):
            return _Resp(ans[1], ans[0])
        return _Resp(ans, 200, {"X-Nova-Backend": "192.168.1.6:11434"})


def route(http, msgs=None, tokens=None, **kw):
    r = rt.ModelRouter()
    with patch.object(cfg, "ROUTER_URLS", [R1, R2, R3]), \
            patch.object(rt, "_ollama_candidates", side_effect=lambda d: ["http://o1:11434"]), \
            patch.object(rt.ModelRouter, "_log_inference", new=AsyncMock()), \
            patch("nova_gateway.session.log_privacy_block", new=AsyncMock(), create=True):
        r.BACKENDS = [("router", R1, "/health", True), ("router_mlx", R1, "/health", True),
                      ("ollama", "http://o1:11434", "/api/tags", True), ("openrouter", "https://or", "/models", False)]

        async def go():
            return await r.route(msgs or [{"role": "user", "content": "hi"}], ctx=SimpleNamespace(http=http),
                                 tokens=tokens or {}, **kw)
        try:
            return r, asyncio.run(go())
        except RuntimeError as e:
            return r, e


CHAT_OK = {"message": {"role": "assistant", "content": "hello from the router"}, "done": True}
OLLAMA_OK = {"message": {"content": "hello from the emergency path"}}
OR_OK = {"choices": [{"message": {"content": "cloud"}}]}


class TestSecurity(unittest.TestCase):
    def test_private_turn_never_reaches_openrouter_even_when_all_local_fails(self):
        down = httpx.ConnectError("refused")
        http = _Http({R1: down, R2: down, R3: down, "http://o1": down, "https://or": OR_OK})
        r, out = route(http, msgs=PRIVATE_MSG, tokens={"openrouter": "k"})
        self.assertIsInstance(out, RuntimeError)
        self.assertFalse(any(u.startswith("https://or") for m, u, _ in http.calls if m == "POST"))

    def test_private_flag_skips_cloud(self):
        down = httpx.ConnectError("refused")
        http = _Http({R1: down, R2: down, R3: down, "http://o1": down, "https://or": OR_OK})
        r, out = route(http, tokens={"openrouter": "k"}, private=True)
        self.assertIsInstance(out, RuntimeError)
        self.assertFalse(any(u.startswith("https://or") for _, u, _ in http.calls))

    def test_routers_are_lan_only(self):
        for u in cfg.ROUTER_URLS:
            self.assertRegex(u, r"^http://192\.168\.1\.\d+:37475$")


class TestPerformance(unittest.TestCase):
    def test_happy_path_is_one_post(self):
        http = _Http({R1: CHAT_OK})
        r, out = route(http)
        self.assertEqual(sum(1 for m, *_ in http.calls if m == "POST"), 1)

    def test_live_router_error_does_not_fan_out_to_other_routers(self):
        http = _Http({R1: (502, {"error": "every candidate failed"}), R2: CHAT_OK, "http://o1": OLLAMA_OK})
        r, out = route(http)
        posted = [u for m, u, _ in http.calls if m == "POST"]
        self.assertFalse(any(u.startswith(R2) for u in posted))     # a live router's error moves the chain on


class TestRetry(unittest.TestCase):
    def test_router_instance_down_next_router_answers(self):
        http = _Http({R1: httpx.ConnectError("refused"), R2: CHAT_OK})
        r, out = route(http)
        self.assertEqual(out, "hello from the router")
        self.assertEqual(r.active_backend, "router")

    def test_all_routers_down_emergency_ollama_answers(self):
        down = httpx.ConnectError("refused")
        http = _Http({R1: down, R2: down, R3: down, "http://o1": OLLAMA_OK})
        r, out = route(http)
        self.assertEqual(out, "hello from the emergency path")
        self.assertEqual(r.active_backend, "ollama")

    def test_empty_router_reply_falls_through(self):
        http = _Http({R1: {"message": {"content": ""}, "done_reason": "length"}, "http://o1": OLLAMA_OK})
        r, out = route(http)
        self.assertEqual(out, "hello from the emergency path")


class TestUnit(unittest.TestCase):
    def test_chain_order(self):
        self.assertEqual([b[0] for b in rt.ModelRouter().BACKENDS], ["router", "router_mlx", "ollama", "openrouter"])

    def test_router_payload_is_intent_with_thinking_off(self):
        http = _Http({R1: CHAT_OK})
        route(http)
        body = http.calls[-1][2]
        self.assertEqual((body["model"], body["think"], body["stream"]), ("chat", False, False))
        self.assertNotIn("keep_alive", body)
        self.assertNotIn("num_ctx", body["options"])

    def test_tools_pass_through_and_raw_response_shape(self):
        tc = [{"function": {"name": "set_dial", "arguments": {}}}]
        http = _Http({R1: {"message": {"content": "", "tool_calls": tc}}})
        r, out = route(http, tools=[{"type": "function"}], raw_response=True)
        self.assertEqual(out["choices"][0]["message"]["tool_calls"], tc)
        self.assertEqual(http.calls[-1][2]["tools"], [{"type": "function"}])


class TestIntegration(unittest.TestCase):
    def test_mlx_is_reached_through_the_router(self):
        http = _Http({R1 + "/api/chat": (502, {"error": "x"}),
                      R1 + "/v1/chat/completions": {"choices": [{"message": {"content": "from mlx"}}]}, R1: {}})
        r, out = route(http)
        self.assertEqual(out, "from mlx")
        mlx_call = [c for c in http.calls if c[1].endswith("/v1/chat/completions")][0]
        self.assertEqual(mlx_call[2]["model"], "mlx")

    def test_health_any_router_counts(self):
        http = _Http({R1: httpx.ConnectError("down"), R2: {}})
        r = rt.ModelRouter()
        with patch.object(cfg, "ROUTER_URLS", [R1, R2, R3]):
            ok = asyncio.run(r._check_health("router", R1, "/health", ctx=SimpleNamespace(http=http)))
        self.assertTrue(ok)


class TestFunctional(unittest.TestCase):
    def test_golden_turn(self):
        http = _Http({R1: {"message": {"content": "<think>x</think> Hi Jordan."}}})
        r, out = route(http)
        self.assertEqual(out, "Hi Jordan.")

    def test_everything_down_raises_for_the_rescue_reply(self):
        down = httpx.ConnectError("refused")
        http = _Http({R1: down, R2: down, R3: down, "http://o1": down})
        r, out = route(http)
        self.assertIsInstance(out, RuntimeError)
        self.assertIn("All LLM backends unavailable", str(out))


class TestFrame(unittest.TestCase):
    def test_nova_lb_is_off_the_chat_path(self):
        self.assertNotIn("import nova_lb", SRC)
        self.assertIsNone(rt.nova_lb)

    def test_llamacpp_out_of_default_chain_but_branch_kept(self):
        self.assertNotIn("llamacpp", [b[0] for b in rt.ModelRouter().BACKENDS])
        self.assertIn('elif name == "llamacpp":', SRC)


if __name__ == "__main__":
    unittest.main()
