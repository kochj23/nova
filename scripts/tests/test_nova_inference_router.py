#!/usr/bin/env python3
"""Tests for nova_inference_router.py (the one intent front door, 2026-12-02) — the 7 house categories (Security,
Performance, Retry, Unit, Integration, Functional, Frame). Nodes are fake state; upstream sends are injected; the HTTP
handler is driven in memory (no port bound, no probe/config/log threads started). Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import json
import re
import sys
import time
import unittest
import urllib.error
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SRC = (SCRIPTS / "nova_inference_router.py").read_text()

S6, S77, S252, C7, F5, F86 = ("http://192.168.1.6:11434", "http://192.168.1.77:11434", "http://192.168.1.252:11434",
                               "http://nova-core7.digitalnoise.net:11434", "http://192.168.1.5:11434",
                               "http://192.168.1.86:11434")
DIG = {"qwen3.5:9b": "d9", "gemma4:e4b": "dg", "nova:latest": "dc", "qwen3-coder:30b": "dc", "glm-4.7-flash:latest": "dz",
       "qwen3:30b-a3b": "da", "nomic-embed-text:latest": "dn", "deepseek-r1:8b": "dr"}


def _load():
    spec = importlib.util.spec_from_file_location("infrouter2", SCRIPTS / "nova_inference_router.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fleet(ir, placement=None, pulled=None, loaded=None, healthy=None):
    """Reset router state to a fake fleet. pulled/loaded: {url: [models]} (default: pulled = placed = loaded)."""
    placement = placement or {S6: ["qwen3.5:9b", "nova:latest", "glm-4.7-flash:latest", "nomic-embed-text:latest"],
                              S77: ["qwen3.5:9b", "nova:latest"], S252: ["qwen3.5:9b"],
                              C7: ["qwen3.5:9b", "nomic-embed-text:latest"], F5: ["gemma4:e4b"], F86: ["gemma4:e4b"]}
    ir.NODES.clear()
    ir.apply_config({"intents": ir.DEFAULT_INTENTS, "aliases": ir.DEFAULT_ALIASES}, placement, ir.DEFAULT_BACKENDS, "test")
    pulled = pulled or placement
    loaded = placement if loaded is None else loaded
    for url in placement:
        st = ir._node(url)
        st["healthy"] = True if healthy is None else url in healthy
        st["tags"] = {m: DIG.get(m, m) for m in pulled.get(url, [])}
        st["ps"] = {m: DIG.get(m, m) for m in loaded.get(url, [])}
    return ir


class Sender:
    """Injected upstream: records (url, path, body); per-url behaviour: an Exception instance, an int (HTTP code) or
    a dict (JSON reply)."""
    def __init__(self, plan=None, default=None):
        self.plan, self.calls = plan or {}, []
        self.default = default if default is not None else {"message": {"role": "assistant", "content": "hi"},
                                                             "done": True, "load_duration": 1000}

    def __call__(self, url, path, body, timeout=600):
        self.calls.append((url, path, body))
        r = self.plan.get(url, self.default)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, int):
            raise urllib.error.HTTPError(url + path, r, "boom", {}, None)
        return 200, "application/json", json.dumps(r).encode()


class Base(unittest.TestCase):
    def setUp(self):
        self.ir = fleet(_load())
        while not self.ir._LOGQ.empty():
            self.ir._LOGQ.get_nowait()


class TestSecurity(Base):
    def test_no_cloud_backend_anywhere(self):
        self.assertNotRegex(SRC, r"openrouter\.ai|api\.openai\.com|anthropic\.com")
        for spec in self.ir.DEFAULT_INTENTS.values():
            self.assertIn(spec.get("backend", "ollama"), ("ollama", *self.ir.CFG["backends"]))

    def test_only_lan_nodes_in_defaults(self):
        urls = list(self.ir.DEFAULT_PLACEMENT) + [b["url"] for v in self.ir.DEFAULT_BACKENDS.values() for b in v]
        for u in urls:
            self.assertRegex(u, r"^http://(192\.168\.1\.\d+|nova-core\d+\.digitalnoise\.net):\d+$")

    def test_no_secrets_in_source(self):
        self.assertNotRegex(SRC, r"(?i)(password|api[_-]?key|token)\s*=\s*['\"][^'\"]{6,}")

    def test_unknown_model_never_loaded_on_a_node_that_lacks_it(self):
        snd = Sender()
        code, _, body, _ = self.ir.serve_ollama("/api/chat", {"model": "evil:1b"}, None, {"model": "evil:1b"}, send=snd)
        self.assertEqual(code, 503)
        self.assertEqual(snd.calls, [])


class TestPerformance(Base):
    def test_candidates_fast_on_big_fleet(self):
        pl = {f"http://192.168.1.{i}:11434": ["qwen3.5:9b"] for i in range(100, 160)}
        fleet(self.ir, pl)
        t0 = time.time()
        for _ in range(200):
            self.ir.candidates({"model": "qwen3.5:9b"})
        self.assertLess(time.time() - t0, 2.0)

    def test_pinned_resident_node_beats_less_loaded_swap_node(self):
        fleet(self.ir, pulled={S6: ["qwen3.5:9b"], S77: ["qwen3.5:9b"], S252: ["qwen3.5:9b"], C7: ["qwen3.5:9b"],
                               F5: ["gemma4:e4b", "qwen3.5:9b"], F86: ["gemma4:e4b"]})
        self.ir.NODES[S6]["inflight"] = 5
        order = [u for u, _ in self.ir.candidates({"model": "qwen3.5:9b"})]
        self.assertEqual(order[-1], F5)              # pulled but not placed = swap tier, always last


class TestRetry(Base):
    def test_failover_to_next_pinned_node(self):
        first = self.ir.candidates({"model": "qwen3.5:9b"})[0][0]
        snd = Sender({first: ConnectionRefusedError("down")})
        code, _, body, hdr = self.ir.serve_ollama("/api/chat", {"model": "chat"}, "chat", {"model": "qwen3.5:9b", "think": False}, send=snd)
        self.assertEqual(code, 200)
        self.assertEqual(len(snd.calls), 2)
        self.assertNotEqual(snd.calls[1][0], first)
        self.assertTrue(self.ir.NODES[first]["cooldown_until"] > time.time())

    def test_5xx_fails_over_4xx_does_not(self):
        first = self.ir.candidates({"model": "qwen3.5:9b"})[0][0]
        snd = Sender({first: 500})
        self.assertEqual(self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b"}, send=snd)[0], 200)
        self.ir.NODES[first]["cooldown_until"] = 0
        first = self.ir.candidates({"model": "qwen3.5:9b"})[0][0]
        snd = Sender({first: 400})
        self.assertEqual(self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b"}, send=snd)[0], 400)
        self.assertEqual(len(snd.calls), 1)
        first = self.ir.candidates({"model": "qwen3.5:9b"})[0][0]
        snd = Sender({first: 404})                   # model vanished from that node: next one
        self.assertEqual(self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b"}, send=snd)[0], 200)

    def test_all_fail_is_502_after_max_tries(self):
        snd = Sender(default=TimeoutError("slow"))
        code, _, body, _ = self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b"}, send=snd)
        self.assertEqual(code, 502)
        self.assertEqual(len(snd.calls), self.ir.MAX_TRIES)

    def test_cooled_node_skipped(self):
        self.ir.NODES[S6]["cooldown_until"] = time.time() + 30
        self.assertNotIn(S6, [u for u, _ in self.ir.candidates({"model": "qwen3.5:9b"})])


class TestUnit(Base):
    def test_intent_mapping(self):
        r = self.ir.resolve
        self.assertEqual(r("fast")[1]["model"], "gemma4:e4b")
        self.assertEqual(r("chat")[1]["model"], "qwen3.5:9b")
        self.assertEqual(r("code")[1]["model"], "qwen3-coder:30b")
        self.assertEqual(r("heavy")[1]["model"], "glm-4.7-flash:latest")
        self.assertEqual(r("voice")[1]["model"], "nova:latest")
        self.assertEqual(r("embed")[1]["model"], "nomic-embed-text:latest")
        self.assertEqual(r("conversation")[0], "heavy")           # old class names still work
        self.assertEqual(r("reasoner")[0], "reason")
        self.assertEqual(r(None)[0], "chat")

    def test_explicit_model_inherits_intent_policy(self):
        name, spec = self.ir.resolve("gemma4:e4b")
        self.assertEqual((name, spec.get("think")), ("fast", False))
        self.assertEqual(self.ir.resolve("qwen2.5vl:3b"), (None, {"model": "qwen2.5vl:3b"}))

    def test_intents_come_from_config(self):
        self.ir.apply_config({"intents": {"fast": {"model": "llama3.2:3b"}}, "aliases": {}}, None, None, "test")
        self.assertEqual(self.ir.resolve("fast")[1]["model"], "llama3.2:3b")

    def test_no_keep_alive_downgrade_on_pinned_node(self):
        p = self.ir.rewrite_ollama({"model": "chat", "keep_alive": "5m", "options": {"num_ctx": 262144, "temperature": 0.1}},
                                   "/api/chat", {"model": "qwen3.5:9b", "think": False}, S6)
        self.assertEqual(p["keep_alive"], -1)
        self.assertNotIn("num_ctx", p["options"])
        self.assertEqual(p["options"]["temperature"], 0.1)
        self.assertIs(p["think"], False)

    def test_swap_gets_finite_keep_alive(self):
        p = self.ir.rewrite_ollama({}, "/api/chat", {"model": "qwen3.5:9b"}, F5)
        self.assertEqual(p["keep_alive"], self.ir.SWAP_KEEP_ALIVE)

    def test_v1_thinking_off_uses_reasoning_effort(self):
        p = self.ir.rewrite_ollama({"think": True}, "/v1/chat/completions", {"model": "gemma4:e4b", "think": False}, F5)
        self.assertEqual(p["reasoning_effort"], "none")
        self.assertNotIn("think", p)

    def test_reason_intent_keeps_thinking(self):
        p = self.ir.rewrite_ollama({"think": True}, "/api/chat", {"model": "deepseek-r1:8b"}, S6)
        self.assertIs(p["think"], True)

    def test_same_weights_count_as_placed_and_resident(self):
        fleet(self.ir, pulled={S6: ["nova:latest", "qwen3-coder:30b"], S77: [], S252: [], C7: [], F5: [], F86: []},
              loaded={S6: ["nova:latest"]})
        self.assertTrue(self.ir.placed(S6, "qwen3-coder:30b"))
        self.assertTrue(self.ir.resident(S6, "qwen3-coder:30b"))
        self.assertEqual(self.ir.candidates({"model": "qwen3-coder:30b"}), [(S6, 0)])

    def test_openai_translation_roundtrip(self):
        b = self.ir.to_openai({"messages": [{"role": "user", "content": "x"}], "options": {"num_predict": 9}}, "m")
        self.assertEqual((b["model"], b["max_tokens"]), ("m", 9))
        r = self.ir.from_openai({"choices": [{"message": {"content": "yo"}}]}, "m")
        self.assertEqual(r["message"]["content"], "yo")


class TestIntegration(Base):
    def test_placement_aware_choice(self):
        # chat model resident on 6/77/252/C7 -> never the fast nodes
        snd = Sender()
        for _ in range(8):
            self.ir.serve_ollama("/api/chat", {"model": "chat"}, "chat", self.ir.resolve("chat")[1], send=snd)
        self.assertTrue({u for u, _, _ in snd.calls} <= {S6, S77, S252, C7})

    def test_background_prefers_organ_nodes(self):
        order = [u for u, _ in self.ir.candidates(self.ir.resolve("background")[1])]
        self.assertEqual(order[:2], [C7, S6])

    def test_resident_beats_pinned_cold(self):
        fleet(self.ir, loaded={S6: [], S77: ["qwen3.5:9b"], S252: [], C7: [], F5: ["gemma4:e4b"], F86: ["gemma4:e4b"]})
        c = self.ir.candidates({"model": "qwen3.5:9b"})
        self.assertEqual(c[0], (S77, 0))
        self.assertTrue(all(t == 1 for _, t in c[1:]))

    def test_swap_counted_only_when_no_pinned_node(self):
        fleet(self.ir, pulled={S6: ["qwen3.5:9b"], S77: [], S252: [], C7: [], F5: ["gemma4:e4b", "qwen3.5:9b"], F86: []},
              healthy={F5, S77})
        snd = Sender()
        code, _, _, hdr = self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b", "think": False}, send=snd)
        self.assertEqual((code, hdr["X-Nova-Swap"]), (200, "1"))
        self.assertEqual(self.ir.NODES[F5]["swaps"], 1)
        self.assertEqual(snd.calls[0][2]["keep_alive"], self.ir.SWAP_KEEP_ALIVE)
        self.assertEqual(self.ir.status_snapshot()["swaps_total"], 1)

    def test_cold_load_observed(self):
        snd = Sender(default={"message": {"content": "x"}, "load_duration": 9_000_000_000})
        self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b"}, send=snd)
        self.assertEqual(self.ir.status_snapshot()["cold_loads_total"], 1)
        row = self.ir._LOGQ.get_nowait()
        self.assertEqual(row[6], "cold")

    def test_counters_read_from_a_single_json_reply(self):
        data = json.dumps({"prompt_eval_count": 12, "eval_count": 40, "load_duration": 5_000_000,
                           "prompt_eval_duration": 295_000_000}).encode()
        self.assertEqual(self.ir._counters(data), (12, 40, 300, False))

    def test_counters_read_from_the_last_line_of_a_streamed_reply(self):
        lines = [{"message": {"content": "a"}, "done": False}, {"message": {"content": "b"}, "done": False},
                 {"done": True, "prompt_eval_count": 7, "eval_count": 2, "load_duration": 0, "prompt_eval_duration": 50_000_000}]
        data = b"\n".join(json.dumps(x).encode() for x in lines) + b"\n"
        self.assertEqual(self.ir._counters(data), (7, 2, 50, False))

    def test_counters_read_openai_usage_and_survive_junk(self):
        self.assertEqual(self.ir._counters(json.dumps({"usage": {"prompt_tokens": 3, "completion_tokens": 9}}).encode()),
                         (3, 9, None, False))
        for junk in (b"", b"data: [DONE]\n", b"[1,2]", json.dumps({"embedding": [0.1]}).encode()):
            self.assertEqual(self.ir._counters(junk)[:2], (None, None))

    def test_logged_row_carries_tokens_and_time_to_first_token(self):
        snd = Sender(default={"message": {"content": "x"}, "prompt_eval_count": 5, "eval_count": 20,
                              "load_duration": 0, "prompt_eval_duration": 80_000_000})
        self.ir.serve_ollama("/api/chat", {}, "chat", {"model": "qwen3.5:9b"}, send=snd)
        row = self.ir._LOGQ.get_nowait()
        self.assertEqual(row[2:5], (5, 20, 80))
        self.assertEqual(len(row), 8)          # matches the 8 columns _log_writer inserts

    def test_mlx_backend_translated(self):
        snd = Sender(default={"choices": [{"message": {"content": "from mlx"}}]})
        code, _, body, _ = self.ir.serve_openai_backend("/api/chat", {"messages": [{"role": "user", "content": "q"}]},
                                                        "mlx", {"backend": "mlx"}, send=snd)
        self.assertEqual(json.loads(body)["message"]["content"], "from mlx")
        self.assertEqual(snd.calls[0][1], "/v1/chat/completions")

    def test_pool_servers_take_turns_and_any_pool_name_works(self):
        self.ir.apply_config(backends={"mlx_small": [{"url": "http://a:5050", "model": "m"},
                                                     {"url": "http://b:5050", "model": "m"}]}, source="test")
        self.ir._ROTOR.clear()
        snd = Sender(default={"choices": [{"message": {"content": "ok"}}]})
        for _ in range(4):
            self.ir.serve_openai_backend("/v1/chat/completions", {"messages": []}, "mlx_small",
                                         {"backend": "mlx_small"}, send=snd)
        self.assertEqual([c[0] for c in snd.calls], ["http://a:5050", "http://b:5050"] * 2)

    def test_think_false_adds_the_soft_switch_for_pools_only_once(self):
        self.ir.apply_config(backends={"mlx_small": [{"url": "http://a:5050", "model": "m"}]}, source="test")
        snd = Sender(default={"choices": [{"message": {"content": "391"}}]})
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "17 times 23?"}]
        for spec in ({"backend": "mlx_small", "think": False}, {"backend": "mlx_small"}):
            self.ir.serve_openai_backend("/v1/chat/completions", {"messages": msgs}, "mlx_small", spec, send=snd)
        self.assertEqual(snd.calls[0][2]["messages"][1]["content"], "17 times 23? /no_think")
        self.assertEqual(snd.calls[1][2]["messages"][1]["content"], "17 times 23?")
        self.assertEqual(msgs[1]["content"], "17 times 23?")            # the caller's payload is not modified
        again = self.ir.no_think({"messages": [{"role": "user", "content": "x /no_think"}]})
        self.assertEqual(again["messages"][0]["content"], "x /no_think")

    def test_pool_fails_over_to_the_next_server(self):
        self.ir.apply_config(backends={"p": [{"url": "http://down:1", "model": "m"},
                                             {"url": "http://up:1", "model": "m"}]}, source="test")
        self.ir._ROTOR.clear()

        def snd(url, path, body):
            if "down" in url:
                raise OSError("refused")
            return 200, "application/json", json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        code, _, _, hdr = self.ir.serve_openai_backend("/v1/chat/completions", {"messages": []}, "p",
                                                       {"backend": "p"}, send=snd)
        self.assertEqual((code, hdr["X-Nova-Backend"]), (200, "up:1"))


class TestFunctional(Base):
    def _post(self, path, payload, sender):
        h = self.ir.Handler.__new__(self.ir.Handler)
        raw = json.dumps(payload).encode()
        h.path, h.rfile, h.wfile = path, io.BytesIO(raw), io.BytesIO()
        h.headers = {"Content-Length": str(len(raw))}
        h.request_version = "HTTP/1.1"
        h.requestline = f"POST {path} HTTP/1.1"
        h.command = "POST"
        h.client_address = ("127.0.0.1", 0)
        h.close_connection = True
        orig = self.ir._send
        self.ir.serve_ollama.__defaults__ = (sender,)
        try:
            h.do_POST()
        finally:
            self.ir.serve_ollama.__defaults__ = (orig,)
        return h.wfile.getvalue().decode()

    def test_handler_fast_intent_end_to_end(self):
        snd = Sender()
        out = self._post("/api/chat", {"model": "fast", "messages": [{"role": "user", "content": "hi"}],
                                       "keep_alive": "30m", "options": {"num_ctx": 8192}}, snd)
        self.assertIn("200", out.splitlines()[0])
        self.assertIn("X-Nova-Model: gemma4:e4b", out)
        url, path, body = snd.calls[0]
        self.assertIn(url, (F5, F86))
        self.assertEqual((body["keep_alive"], body["think"]), (-1, False))
        self.assertNotIn("num_ctx", body["options"])

    def test_status_shape(self):
        s = self.ir.status_snapshot()
        for k in ("nodes", "backends", "intents", "swaps_total", "cold_loads_total"):
            self.assertIn(k, s)
        self.assertIn("192.168.1.6:11434", s["backends"])         # nova_prober reads this key


class TestFrame(Base):
    def test_imports_stdlib_only_at_top(self):
        tops = re.findall(r"^(?:import|from) (\w+)", SRC, re.M)
        self.assertTrue(set(tops) <= {"json", "os", "queue", "random", "socket", "sys", "threading", "time", "urllib",
                                      "http"}, tops)

    def test_docstring_names_config_rows(self):
        self.assertIn("nova_inference_router/intents", SRC)
        self.assertIn("nova_model_warm/placement", SRC)

    def test_defaults_match_jordans_model_choices(self):
        d = {k: v.get("model") for k, v in self.ir.DEFAULT_INTENTS.items()}
        self.assertEqual((d["fast"], d["chat"], d["code"], d["voice"], d["embed"]),
                         ("gemma4:e4b", "qwen3.5:9b", "qwen3-coder:30b", "nova:latest", "nomic-embed-text:latest"))


# ── Streaming (2027-01-01) ──────────────────────────────────────────────────────────────────────────────────────
class Streamer:
    """Injected streaming upstream: records (url, path, body). Per-url plan: an Exception or int (fails before the
    first byte) or a list of byte chunks; an Exception inside the list is raised at that point of the stream.
    `closed` lists the urls whose stream was closed by the router."""
    def __init__(self, plan=None, default=None, ctype="application/x-ndjson"):
        self.plan, self.default, self.ctype, self.calls, self.closed = plan or {}, default, ctype, [], []

    def __call__(self, url, path, body, timeout=600):
        self.calls.append((url, path, body))
        r = self.plan.get(url, self.default)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, int):
            raise urllib.error.HTTPError(url + path, r, "boom", {}, None)

        def gen():
            try:
                for c in r:
                    if isinstance(c, Exception):
                        raise c
                    yield c
            finally:
                self.closed.append(url)
        return 200, self.ctype, gen()


class Sink:
    """Fake client: records the reply head and every write; raises BrokenPipeError on write number `die_at`."""
    def __init__(self, die_at=None):
        self.head, self.writes, self.ended, self.die_at = None, [], False, die_at

    def start(self, status, ctype, headers):
        self.head = (status, ctype, headers)

    def write(self, data):
        if self.die_at is not None and len(self.writes) >= self.die_at:
            raise BrokenPipeError("client went away")
        self.writes.append(data)

    def end(self):
        self.ended = True


def nd(*objs):
    return [json.dumps(o).encode() + b"\n" for o in objs]


def sse(*objs):
    return [b"data: " + json.dumps(o).encode() + b"\n\n" for o in objs] + [b"data: [DONE]\n\n"]


OLLAMA_STREAM = nd({"message": {"role": "assistant", "content": "Hel"}, "done": False},
                   {"message": {"role": "assistant", "content": "lo"}, "done": False},
                   {"message": {"role": "assistant", "content": ""}, "done": True, "load_duration": 4_000_000,
                    "prompt_eval_count": 11, "prompt_eval_duration": 96_000_000, "eval_count": 2})
SSE_STREAM = sse({"choices": [{"delta": {"role": "assistant", "content": ""}}]},
                 {"choices": [{"delta": {"content": "Hel"}}]}, {"choices": [{"delta": {"content": "lo"}}]},
                 {"choices": [{"delta": {}, "finish_reason": "length"}]},
                 {"choices": [], "usage": {"prompt_tokens": 6, "completion_tokens": 2}})
CHAT = {"model": "qwen3.5:9b", "think": False}
POOL = {"p": [{"url": "http://a:5050", "model": "m"}, {"url": "http://b:5050", "model": "m"}]}


class TestStreaming(Base):
    def rows(self):
        out = []
        while not self.ir._LOGQ.empty():
            out.append(self.ir._LOGQ.get_nowait())
        return out

    def assertIdle(self):
        self.assertEqual([s["inflight"] for s in self.ir.NODES.values() if s["inflight"]], [])

    def pool(self):
        self.ir.apply_config(backends=POOL, source="test")
        self.ir._ROTOR.clear()

    def boom(self, *a, **k):
        raise AssertionError("the wrong send was used")

    # Ollama
    def test_ollama_stream_forwarded_in_order_and_logged_from_the_final_object(self):
        up, sink = Streamer(default=OLLAMA_STREAM), Sink()
        code, ctype, body, hdr = self.ir.serve_ollama(
            "/api/chat", {"model": "chat", "keep_alive": "5m", "options": {"num_ctx": 9999, "temperature": 0.2}},
            "chat", CHAT, send=self.boom, send_stream=up, out=sink)
        self.assertIsNone(body)                                    # already sent
        self.assertEqual(sink.writes, OLLAMA_STREAM)
        self.assertEqual(sink.head[:2], (200, "application/x-ndjson"))
        self.assertEqual(sink.head[2]["X-Nova-Model"], "qwen3.5:9b")
        self.assertTrue(sink.ended)
        row, = self.rows()
        self.assertEqual((row[2:5], row[6]), ((11, 2, 100), "ok"))
        sent = up.calls[0][2]                                      # the rewrites still apply to streamed requests
        self.assertEqual((sent["keep_alive"], sent["think"], sent["options"]), (-1, False, {"temperature": 0.2}))
        self.assertEqual(up.closed, [up.calls[0][0]])
        self.assertIdle()

    def test_stream_cold_load_and_swap_accounting(self):
        chunks = nd({"response": "x", "done": False}, {"done": True, "load_duration": 9_000_000_000, "eval_count": 1,
                                                       "prompt_eval_count": 1, "prompt_eval_duration": 1_000_000})
        self.ir.serve_ollama("/api/generate", {}, "chat", CHAT, send_stream=Streamer(default=chunks), out=Sink())
        self.assertEqual(self.ir.status_snapshot()["cold_loads_total"], 1)
        self.assertEqual(self.rows()[0][6], "cold")
        fleet(self.ir, pulled={S6: [], S77: [], S252: [], C7: [], F5: ["gemma4:e4b", "qwen3.5:9b"], F86: []})
        sink = Sink()
        self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=Streamer(default=OLLAMA_STREAM), out=sink)
        self.assertEqual((sink.head[2]["X-Nova-Swap"], self.ir.NODES[F5]["swaps"], self.rows()[0][6]), ("1", 1, "swap"))
        self.assertIdle()

    def test_failure_before_the_first_byte_moves_to_the_next_candidate(self):
        for failure in (ConnectionRefusedError("down"), 500, [TimeoutError("no first byte")]):
            for st in self.ir.NODES.values():
                st["cooldown_until"] = 0
            order = [u for u, _ in self.ir.candidates(CHAT)]
            up, sink = Streamer({order[0]: failure}, default=OLLAMA_STREAM), Sink()
            code, _, body, hdr = self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=up, out=sink)
            self.assertEqual((code, body), (200, None))
            self.assertEqual([c[0] for c in up.calls], order[:2])
            self.assertEqual(sink.writes, OLLAMA_STREAM)           # nothing from the failed node reached the client
            self.assertEqual(hdr["X-Nova-Backend"], order[1].split("//")[1])
            self.assertTrue(self.ir.NODES[order[0]]["cooldown_until"] > time.time())
            self.assertEqual([r[6] for r in self.rows()], ["error", "ok"])
            self.assertIdle()

    def test_every_candidate_failing_before_the_first_byte_is_a_buffered_502(self):
        up, sink = Streamer(default=OSError("down")), Sink()
        code, _, body, _ = self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=up, out=sink)
        self.assertEqual((code, len(up.calls), sink.head), (502, self.ir.MAX_TRIES, None))
        self.assertIn(b"every candidate failed", body)
        up = Streamer(default=400)                                 # a bad request is not retried, streamed or not
        self.assertEqual(self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=up, out=sink)[0], 400)
        self.assertEqual(len(up.calls), 1)
        self.assertIdle()

    def test_mid_stream_failure_ends_the_reply_and_is_an_error_without_retry(self):
        first = self.ir.candidates(CHAT)[0][0]
        up, sink = Streamer(default=OLLAMA_STREAM[:2] + [ConnectionResetError("node died")]), Sink()
        code, _, body, _ = self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=up, out=sink)
        self.assertEqual((code, body), (200, None))
        self.assertEqual(len(up.calls), 1)                         # no retry once bytes were forwarded
        self.assertEqual(sink.writes, OLLAMA_STREAM[:2])
        self.assertTrue(sink.ended)                                # the client reply is terminated cleanly
        row, = self.rows()
        self.assertEqual(row[6], "error")
        self.assertIn("mid-stream ConnectionResetError", row[7])
        self.assertEqual(self.ir.NODES[first]["fail"], 1)
        self.assertTrue(self.ir.NODES[first]["cooldown_until"] > time.time())
        self.assertEqual(up.closed, [first])
        self.assertIdle()

    def test_in_band_error_line_is_logged_as_an_error(self):
        chunks = nd({"message": {"content": "a"}, "done": False}, {"error": "llama runner process has terminated"})
        up, sink = Streamer(default=chunks), Sink()
        self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=up, out=sink)
        self.assertEqual(sink.writes, chunks)                      # the client still gets the backend's own error line
        row, = self.rows()
        self.assertEqual(row[6], "error")
        self.assertIn("runner process has terminated", row[7])
        self.assertIdle()

    def test_client_disconnect_does_not_raise_and_closes_the_upstream(self):
        first = self.ir.candidates(CHAT)[0][0]
        up, sink = Streamer(default=OLLAMA_STREAM), Sink(die_at=1)
        code, _, body, _ = self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send_stream=up, out=sink)
        self.assertEqual((code, body, sink.writes), (200, None, OLLAMA_STREAM[:1]))
        self.assertEqual(up.closed, [first])
        self.assertEqual(len(up.calls), 1)
        self.assertEqual((self.ir.NODES[first]["fail"], self.ir.NODES[first]["cooldown_until"]), (0, 0.0))
        row, = self.rows()
        self.assertEqual(row[6], "ok")                             # not the node's fault
        self.assertIn("client disconnected", row[7])
        self.assertIdle()

    def test_stream_false_and_openai_without_stream_stay_buffered(self):
        for path, payload in (("/api/chat", {"stream": False}), ("/api/generate", {"stream": False}),
                              ("/v1/chat/completions", {}), ("/v1/chat/completions", {"stream": False}),
                              ("/api/embed", {}), ("/v1/embeddings", {"stream": True})):
            snd, sink = Sender(), Sink()
            code, _, body, _ = self.ir.serve_ollama(path, payload, "chat", CHAT, send=snd, send_stream=self.boom, out=sink)
            self.assertEqual((code, json.loads(body)["done"], sink.head, len(snd.calls)), (200, True, None, 1), path)
        self.assertTrue(self.ir.wants_stream("/api/chat", {}))     # Ollama streams by default
        self.assertTrue(self.ir.wants_stream("/api/generate", {"stream": True}))
        self.assertTrue(self.ir.wants_stream("/v1/chat/completions", {"stream": True}))
        self.assertIdle()

    def test_without_a_client_sink_nothing_streams(self):
        snd = Sender()
        code, _, body, _ = self.ir.serve_ollama("/api/chat", {}, "chat", CHAT, send=snd, send_stream=self.boom)
        self.assertEqual((code, json.loads(body)["done"]), (200, True))

    def test_time_to_first_byte_logged_when_the_upstream_gives_none(self):
        up = Streamer(default=SSE_STREAM[:3] + [b"data: [DONE]\n\n"], ctype="text/event-stream")
        self.ir.serve_ollama("/v1/chat/completions", {"stream": True}, "chat", CHAT, send_stream=up, out=Sink())
        row, = self.rows()
        self.assertEqual(row[2:4], (None, None))                   # no usage chunk was asked for: no tokens
        self.assertIsInstance(row[4], int)
        self.assertNotIn("stream_options", up.calls[0][2])         # the client's stream is not changed for our logs
        self.assertEqual(up.calls[0][2]["reasoning_effort"], "none")

    def test_counters_survive_a_final_line_longer_than_the_tail(self):
        final = {"response": "", "done": True, "context": list(range(20000)), "total_duration": 5, "load_duration": 3_000_000_000,
                 "prompt_eval_count": 31, "prompt_eval_duration": 40_000_000, "eval_count": 77, "eval_duration": 9}
        chunks = nd({"response": "x", "done": False}, final)
        self.assertGreater(len(chunks[-1]), 10 * self.ir.STREAM_TAIL)
        self.ir.serve_ollama("/api/generate", {}, "chat", CHAT, send_stream=Streamer(default=chunks), out=Sink())
        row, = self.rows()
        self.assertEqual((row[2:5], row[6]), ((31, 77, 3040), "cold"))

    # OpenAI pools (MLX / llama.cpp)
    def test_openai_sse_passes_through_a_pool_unchanged(self):
        self.pool()
        up, sink = Streamer(default=SSE_STREAM, ctype="text/event-stream"), Sink()
        payload = {"model": "p", "messages": [{"role": "user", "content": "q"}], "stream": True}
        code, _, body, _ = self.ir.serve_openai_backend("/v1/chat/completions", payload, "p", {"backend": "p"},
                                                        send=self.boom, send_stream=up, out=sink)
        self.assertEqual((code, body, sink.writes), (200, None, SSE_STREAM))
        self.assertEqual(sink.head[:2], (200, "text/event-stream"))
        self.assertEqual(sink.head[2]["X-Nova-Backend"], "a:5050")
        self.assertEqual(up.calls[0][2], dict(payload, model="m"))  # the client's own body, only the model replaced
        row, = self.rows()
        self.assertEqual((row[2:4], row[6]), ((6, 2), "ok"))
        self.assertIsInstance(row[4], int)

    def test_api_chat_stream_to_a_pool_is_translated_to_ndjson(self):
        self.pool()
        raw = b"".join(SSE_STREAM)                                 # cut anywhere: events do not align with chunks
        up, sink = Streamer(default=[raw[:25], raw[25:140], raw[140:]], ctype="text/event-stream"), Sink()
        code, _, body, _ = self.ir.serve_openai_backend("/api/chat", {"messages": [{"role": "user", "content": "q"}]},
                                                        "p", {"backend": "p"}, send_stream=up, out=sink)
        self.assertEqual((code, body, sink.head[1]), (200, None, "application/x-ndjson"))
        lines = [json.loads(ln) for ln in b"".join(sink.writes).splitlines()]
        self.assertEqual([(ln["message"]["content"], ln["done"]) for ln in lines], [("Hel", False), ("lo", False), ("", True)])
        self.assertEqual({ln["model"] for ln in lines}, {"m"})
        self.assertEqual((lines[-1]["done_reason"], lines[-1]["prompt_eval_count"], lines[-1]["eval_count"]), ("length", 6, 2))
        sent = up.calls[0][2]
        self.assertEqual((up.calls[0][1], sent["stream"], sent["stream_options"]),
                         ("/v1/chat/completions", True, {"include_usage": True}))
        self.assertEqual(self.rows()[0][2:4], (6, 2))

    def test_api_chat_with_tools_to_a_pool_keeps_the_buffered_translation(self):
        self.pool()
        snd = Sender(default={"choices": [{"message": {"content": "", "tool_calls": [{"id": "1"}]}}]})
        sink = Sink()
        code, _, body, _ = self.ir.serve_openai_backend("/api/chat", {"messages": [], "tools": [{"type": "function"}]},
                                                        "p", {"backend": "p"}, send=snd, send_stream=self.boom, out=sink)
        self.assertEqual((code, sink.head, snd.calls[0][2]["stream"]), (200, None, False))
        self.assertEqual(json.loads(body)["message"]["tool_calls"], [{"id": "1"}])

    def test_pool_stream_fails_over_before_the_first_byte_but_not_after(self):
        self.pool()
        up, sink = Streamer({"http://a:5050": OSError("refused")}, default=SSE_STREAM, ctype="text/event-stream"), Sink()
        code, _, body, hdr = self.ir.serve_openai_backend("/v1/chat/completions", {"stream": True}, "p", {"backend": "p"},
                                                          send_stream=up, out=sink)
        self.assertEqual((code, body, hdr["X-Nova-Backend"], sink.writes), (200, None, "b:5050", SSE_STREAM))
        self.assertEqual([r[6] for r in self.rows()], ["error", "ok"])
        self.ir._ROTOR.clear()
        up, sink = Streamer(default=SSE_STREAM[:2] + [OSError("died")], ctype="text/event-stream"), Sink()
        self.ir.serve_openai_backend("/api/chat", {"messages": []}, "p", {"backend": "p"}, send_stream=up, out=sink)
        self.assertEqual((len(up.calls), sink.ended, up.closed), (1, True, ["http://a:5050"]))
        self.assertNotIn(b'"done": true', b"".join(sink.writes))   # a cut stream never claims to be complete
        self.assertEqual([r[6] for r in self.rows()], ["error"])

    # Through the HTTP handler
    def _handler(self, path, payload, wfile=None, version="HTTP/1.1"):
        h = self.ir.Handler.__new__(self.ir.Handler)
        raw = json.dumps(payload).encode()
        h.path, h.rfile, h.wfile = path, io.BytesIO(raw), wfile or io.BytesIO()
        h.headers = {"Content-Length": str(len(raw))}
        h.request_version, h.requestline, h.command = version, f"POST {path} {version}", "POST"
        h.client_address, h.close_connection = ("127.0.0.1", 0), False
        return h

    def test_handler_streams_chunked_with_nova_headers(self):
        self.ir._send_stream = Streamer(default=OLLAMA_STREAM)
        h = self._handler("/api/chat", {"model": "chat"})
        h.do_POST()
        head, _, body = h.wfile.getvalue().partition(b"\r\n\r\n")
        self.assertIn(b"200", head.splitlines()[0])
        for want in (b"Transfer-Encoding: chunked", b"Content-Type: application/x-ndjson", b"X-Nova-Model: qwen3.5:9b"):
            self.assertIn(want, head)
        self.assertNotIn(b"Content-Length", head)
        self.assertEqual(body, b"".join(b"%x\r\n%s\r\n" % (len(c), c) for c in OLLAMA_STREAM) + b"0\r\n\r\n")
        self.assertFalse(h.close_connection)                       # a complete chunked reply keeps the connection
        self.assertIdle()

    def test_handler_http10_client_gets_connection_close_framing(self):
        self.ir._send_stream = Streamer(default=OLLAMA_STREAM)
        h = self._handler("/api/chat", {"model": "chat"}, version="HTTP/1.0")
        h.do_POST()
        head, _, body = h.wfile.getvalue().partition(b"\r\n\r\n")
        self.assertNotIn(b"chunked", head)
        self.assertEqual((body, h.close_connection), (b"".join(OLLAMA_STREAM), True))

    def test_handler_buffered_request_still_has_content_length(self):
        self.ir._send_stream = self.boom
        self.ir.serve_ollama.__defaults__ = (Sender(),)
        h = self._handler("/api/chat", {"model": "chat", "stream": False})
        h.do_POST()
        head = h.wfile.getvalue().partition(b"\r\n\r\n")[0]
        self.assertIn(b"Content-Length", head)
        self.assertNotIn(b"chunked", head)

    def test_handler_survives_a_client_that_hangs_up_mid_stream(self):
        class Dying(io.BytesIO):
            n = 0

            def write(self, data):
                self.n += 1
                if self.n > 2:                                     # headers, first chunk, then the socket is gone
                    raise ConnectionResetError("peer reset")
                return super().write(data)
        up = self.ir._send_stream = Streamer(default=OLLAMA_STREAM)
        h = self._handler("/api/chat", {"model": "chat"}, wfile=Dying())
        h.do_POST()                                                # must not raise
        self.assertTrue(h.close_connection)
        self.assertEqual(len(up.closed), 1)
        self.assertIdle()


if __name__ == "__main__":
    unittest.main()
