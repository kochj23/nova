#!/usr/bin/env python3
"""
nova_inference_router.py — Nova's ONE LLM front door (intent-based, placement-aware). :37475 on .2, .86, .10.

2026-12-02 consolidation (Jordan: "Memory permitting, I don't want Ollama to have to change models"):
every caller — the gateway's chat, the organs, the inference queue — sends an INTENT (or an explicit model) here.
The router never makes a node load a model it is not already pinned to unless no pinned node can serve it.

  intent -> model     PG service_config nova_inference_router/intents   (edit there; no code change, no restart:
                      re-read every 60 s). Shape: {"intents": {name: {"model", "think", "prefer", "backend"}},
                      "aliases": {old_name: intent}}. A concrete model name in the request works too.
  model  -> nodes     PG service_config nova_model_warm/placement {node_url: [models]} — the same table
                      nova_model_warm.py pins from (keep_alive -1). Two names with the same weights (nova:latest and
                      qwen3-coder:30b) count as the same model: Ollama keys its runners by the blob.
  other backends      PG service_config nova_inference_router/backends {pool: [{url, model}, ...]} — pools of
                      OpenAI-compatible servers (MLX, llama.cpp); /api/chat requests are translated. An intent
                      names its pool with "backend". Any pool name works (2027-01-01: "mlx", "mlx_small",
                      "llamacpp", "llamacpp_small"); every server in a pool should hold the same model. Requests
                      rotate through a pool's servers, and a failure moves on to the next one.

Choice, per request: healthy nodes whose placement pins the model, preferring ones where it is RESIDENT right now
(/api/ps), then the intent's `prefer` nodes, then least-loaded (in-flight x observed latency). Only if no pinned node
is usable does it pick a node that merely has the model pulled — a SWAP, counted per node at /pool/status and logged
to PG inference_latency (status 'swap'). A backend failure (connect error / 5xx / timeout) tries the next candidate
(up to MAX_TRIES) before the caller sees an error.

Request rewrites (Ollama): options.num_ctx is always dropped (a non-default num_ctx spawns a second runner = a
reload); keep_alive is -1 on a node where the model is placed (never downgrade a pin) and SWAP_KEEP_ALIVE elsewhere
(a swapped-in model must not squat); intents with think=false get think:false on /api/* and reasoning_effort "none"
on /v1/* (Ollama ignores think:false there).

Streaming (2027-01-01): a request that asks for it (/api/chat and /api/generate unless "stream": false;
/v1/chat/completions with "stream": true) is relayed chunk by chunk as the backend produces it. Failover only happens
before the first byte reaches the client; a failure after that ends the reply and is logged as an error. /api/chat to
an OpenAI pool is translated delta by delta into Ollama NDJSON (requests with tools keep the buffered translation).

Endpoints: POST /api/chat /api/generate /api/embeddings /api/embed /v1/chat/completions /v1/embeddings;
GET /health, GET /pool/status (nodes, swaps, cold loads, intents, placement; "backends" kept for nova_prober).

Stdlib only, plus psycopg2 if present (config + logging; without it the compiled-in defaults are used).
"""
import json
import os
import queue
import random
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.environ.get("NOVA_ROUTER_PORT", "37475"))
PG_DSN = os.environ.get("NOVA_ROUTER_PG", "host=pg-primary.digitalnoise.net dbname=nova_ops user=kochj connect_timeout=3")
PROBE_INTERVAL = 10
PROBE_TIMEOUT = 4
CONFIG_TTL = 60
PROXY_TIMEOUT = 600
MAX_TRIES = 3
COOLDOWN_S = 30               # a node that just failed a real request sits out this long
SWAP_KEEP_ALIVE = os.environ.get("NOVA_ROUTER_SWAP_KEEP_ALIVE", "10m")
COLD_LOAD_NS = 2_000_000_000  # load_duration above this = Ollama really loaded the model for this request
DEFAULT_INFLIGHT_CAP = 32
STREAM_TAIL = 8192            # bytes of a streamed reply kept for the counters on its last line (never the whole stream)
BANDIT = os.environ.get("NOVA_ROUTER_BANDIT", "") not in ("", "0", "false", "no")
HOSTNAME = socket.gethostname()

# ── Compiled-in defaults (used until PG answers, and kept if PG goes away) ─────────────────────────────────────────
DEFAULT_INTENTS = {
    "fast":       {"model": "gemma4:e4b", "think": False},
    "chat":       {"model": "qwen3.5:9b", "think": False},
    "background": {"model": "qwen3.5:9b", "think": False,
                   "prefer": ["http://nova-core7.digitalnoise.net:11434", "http://192.168.1.6:11434"]},
    "heavy":      {"model": "glm-4.7-flash:latest", "think": False},
    "code":       {"model": "qwen3-coder:30b", "think": False},
    "voice":      {"model": "nova:latest", "think": False},
    "reason":     {"model": "deepseek-r1:8b"},
    "vision":     {"model": "qwen3-vl:4b", "think": False},
    "embed":      {"model": "nomic-embed-text:latest"},
    "big":        {"model": "gpt-oss:120b"},
    "mlx":        {"backend": "mlx"},
    "llamacpp":   {"backend": "llamacpp"},
}
DEFAULT_ALIASES = {"conversation": "heavy", "nova": "voice", "reasoner": "reason", "coder": "code", "quick": "fast",
                   "general": "chat", "organ": "background", "embedding": "embed", "mlx_general": "mlx"}
DEFAULT_BACKENDS = {
    "mlx":      [{"url": "http://192.168.1.6:5050", "model": "/Volumes/Data/mlx-models/qwen2.5-32b-4bit"}],
    "llamacpp": [{"url": "http://192.168.1.6:11435", "model": "llamacpp"}],
}
DEFAULT_PLACEMENT = {
    "http://192.168.1.5:11434": ["gemma4:e4b"],
    "http://192.168.1.86:11434": ["gemma4:e4b", "nomic-embed-text:latest"],
    "http://192.168.1.6:11434": ["nomic-embed-text:latest", "qwen3.5:9b", "nova:latest", "glm-4.7-flash:latest",
                                 "qwen3-vl:4b", "deepseek-r1:8b", "qwen2.5vl:3b", "gemma3:27b", "gpt-oss:120b"],
    "http://192.168.1.77:11434": ["nomic-embed-text:latest", "qwen3.5:9b", "nova:latest"],
    "http://192.168.1.252:11434": ["qwen3.5:9b"],
    "http://nova-core7.digitalnoise.net:11434": ["qwen3.5:9b", "nomic-embed-text:latest"],
    "http://192.168.1.10:11434": ["nomic-embed-text:latest"],
}
# Per-node in-flight ceilings (node url -> n). Others get DEFAULT_INFLIGHT_CAP.
MAX_INFLIGHT = {}

_lock = threading.Lock()
CFG = {"intents": dict(DEFAULT_INTENTS), "aliases": dict(DEFAULT_ALIASES), "backends": dict(DEFAULT_BACKENDS),
       "placement": {k: list(v) for k, v in DEFAULT_PLACEMENT.items()}, "source": "defaults", "ts": 0.0}
NODES = {}        # url -> node state dict (see _node)
_LOGQ = queue.Queue(maxsize=5000)


def _node(url):
    return NODES.setdefault(url, {"healthy": False, "tags": {}, "ps": {}, "inflight": 0, "gen_lat": 2.0, "ok": 0,
                                  "fail": 0, "swaps": 0, "cold_loads": 0, "cooldown_until": 0.0, "probe_ms": 0.0,
                                  "kind": "ollama"})


# ── Config ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _pg():
    import psycopg2
    return psycopg2.connect(PG_DSN)


def apply_config(intents_row=None, placement=None, backends=None, source="pg"):
    """Install a config (pure; tests call it directly). Bad/missing parts keep the current value."""
    with _lock:
        if isinstance(intents_row, dict):
            if isinstance(intents_row.get("intents"), dict) and intents_row["intents"]:
                CFG["intents"] = intents_row["intents"]
            if isinstance(intents_row.get("aliases"), dict):
                CFG["aliases"] = intents_row["aliases"]
        if isinstance(placement, dict) and placement:
            CFG["placement"] = {u.rstrip("/"): list(m) for u, m in placement.items()}
        if isinstance(backends, dict) and backends:
            CFG["backends"] = backends
        CFG["source"], CFG["ts"] = source, time.time()
        for url in CFG["placement"]:
            _node(url)


def load_config():
    try:
        conn = _pg()
        try:
            cur = conn.cursor()
            cur.execute("SELECT service, key, value FROM service_config WHERE (service='nova_inference_router' AND "
                        "key IN ('intents','backends')) OR (service='nova_model_warm' AND key='placement')")
            rows = {(s, k): (v if not isinstance(v, str) else json.loads(v)) for s, k, v in cur.fetchall()}
        finally:
            conn.close()
        apply_config(rows.get(("nova_inference_router", "intents")), rows.get(("nova_model_warm", "placement")),
                     rows.get(("nova_inference_router", "backends")), "pg")
    except Exception as e:  # noqa: BLE001 — keep the last good config
        print(f"[nova-router] config load failed, keeping {CFG['source']}: {type(e).__name__}: {e}", flush=True)
        with _lock:
            CFG["ts"] = time.time()


def _config_loop():
    while True:
        load_config()
        time.sleep(CONFIG_TTL)


# ── Health / residency probes ────────────────────────────────────────────────────────────────────────────────────
def _get_json(url, timeout=PROBE_TIMEOUT):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def probe(url):
    t0 = time.time()
    try:
        tags = {m["name"]: m.get("digest", "") for m in _get_json(url + "/api/tags").get("models", [])}
        ps = {m["name"]: m.get("digest", "") for m in _get_json(url + "/api/ps").get("models", [])}
        ok = True
    except Exception:  # noqa: BLE001
        tags, ps, ok = {}, {}, False
    with _lock:
        st = _node(url)
        st["healthy"] = ok
        if ok:
            st["tags"], st["ps"] = tags, ps
        st["probe_ms"] = (time.time() - t0) * 1000


def _probe_loop(url):
    while True:
        probe(url)
        time.sleep(PROBE_INTERVAL)


def _probe_supervisor():
    started = set()
    while True:
        with _lock:
            urls = list(CFG["placement"])
        for u in urls:
            if u not in started:
                threading.Thread(target=_probe_loop, args=(u,), daemon=True).start()
                started.add(u)
        time.sleep(5)


# ── Resolution and choice (pure functions over CFG/NODES; tests drive them directly) ────────────────────────────
def resolve(model_field):
    """'chat' / alias / concrete model -> (intent_name, spec). Unknown concrete model -> (None, {'model': name})."""
    name = (model_field or "chat").strip()
    with _lock:
        intents, aliases = CFG["intents"], CFG["aliases"]
        if name in aliases and aliases[name] in intents:
            name = aliases[name]
        if name in intents:
            return name, dict(intents[name])
        for iname, spec in intents.items():       # explicit model: inherit that intent's policy (thinking off, ...)
            if spec.get("model") == name:
                return iname, dict(spec)
    return None, {"model": name}


def _digest(st, model):
    return st["tags"].get(model) or ("" if ":" in model else st["tags"].get(model + ":latest", ""))


def _same(st, a, b):
    if a == b:
        return True
    da = _digest(st, a)
    return bool(da) and da == _digest(st, b)


def placed(url, model):
    st = NODES.get(url) or _node(url)
    return any(_same(st, model, m) for m in CFG["placement"].get(url, []))


def resident(url, model):
    st = NODES.get(url) or _node(url)
    if model in st["ps"]:
        return True
    d = _digest(st, model)
    return bool(d) and d in st["ps"].values()


def pulled(url, model):
    st = NODES.get(url) or _node(url)
    return model in st["tags"] or (":" not in model and model + ":latest" in st["tags"])


def candidates(spec, now=None):
    """Ordered [(url, tier)] for an Ollama model. tier 0 = pinned+resident, 1 = pinned not resident, 2 = swap."""
    now = now or time.time()
    model, prefer = spec["model"], spec.get("prefer") or []
    out = []
    with _lock:
        for url, st in NODES.items():
            if st.get("kind") != "ollama" or not st["healthy"] or st["cooldown_until"] > now:
                continue
            if st["inflight"] >= MAX_INFLIGHT.get(url, DEFAULT_INFLIGHT_CAP):
                continue
            if not pulled(url, model):
                continue
            is_placed = placed(url, model)
            tier = (0 if resident(url, model) else 1) if is_placed else 2
            base = (st["inflight"] + 1) * st["gen_lat"]
            if BANDIT:
                base /= max(random.betavariate(st["ok"] + 1, st["fail"] + 1), 0.05)
            pref = prefer.index(url) if url in prefer else len(prefer)
            out.append((tier, pref, base, url))
    out.sort()
    return [(u, t) for t, _, _, u in out]


def rewrite_ollama(payload, path, spec, url):
    """Apply the no-reload + thinking policy for one Ollama send. Returns a new dict."""
    p = dict(payload)
    p["model"] = spec["model"]
    if isinstance(p.get("options"), dict):
        p["options"] = {k: v for k, v in p["options"].items() if k != "num_ctx"}
    p["keep_alive"] = -1 if placed(url, spec["model"]) else SWAP_KEEP_ALIVE
    if spec.get("think") is False:
        if path.startswith("/v1/"):
            p["reasoning_effort"] = "none"
            p.pop("think", None)
        else:
            p["think"] = False
    return p


def to_openai(payload, model):
    """Ollama /api/chat body -> OpenAI /v1/chat/completions body (for MLX / llama.cpp backends)."""
    o = payload.get("options") or {}
    body = {"model": model, "messages": payload.get("messages") or [{"role": "user", "content": payload.get("prompt", "")}],
            "max_tokens": o.get("num_predict", payload.get("max_tokens", 1024)),
            "temperature": o.get("temperature", payload.get("temperature", 0.7)), "stream": False}
    if payload.get("tools"):
        body["tools"] = payload["tools"]
    body["chat_template_kwargs"] = {"enable_thinking": False}
    return body


def no_think(body):
    """An OpenAI-pool request with thinking switched off the way Qwen3 understands on any server: the soft switch
    ' /no_think' on the last user message. mlx_lm.server ignores chat_template_kwargs, and without this a short
    request spends its whole token budget on reasoning and returns empty content (measured 2027-01-01)."""
    msgs = [dict(m) for m in body.get("messages") or []]
    for m in reversed(msgs):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            if "/no_think" not in m["content"]:
                m["content"] += " /no_think"
            break
    return dict(body, messages=msgs)


def from_openai(data, model):
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    out = {"role": "assistant", "content": msg.get("content") or ""}
    if msg.get("tool_calls"):
        out["tool_calls"] = msg["tool_calls"]
    return {"model": model, "message": out, "done": True, "done_reason": "stop"}


# ── Logging to PG (inference_latency, the table the gateway already writes) ─────────────────────────────────────
def _counters(data):
    """(prompt_tokens, completion_tokens, ttft_ms, cold) from a backend reply; None where it does not say.
    Reads a single JSON object or the last line of streamed NDJSON (Ollama puts the counters on the final
    "done" line), and OpenAI-style "usage". ttft_ms is Ollama's load + prompt-evaluation time, so
    completion_tokens / (total_ms - ttft_ms) is the generation speed the tokens/sec graphs plot."""
    try:
        try:
            j = json.loads(data)
        except ValueError:
            j = json.loads(data.strip().rsplit(b"\n", 1)[-1])
        usage = j.get("usage") or {}
        pt = j.get("prompt_eval_count", usage.get("prompt_tokens"))
        ct = j.get("eval_count", usage.get("completion_tokens"))
        load = j.get("load_duration") or 0
        ttft = (load + j["prompt_eval_duration"]) // 1_000_000 if "prompt_eval_duration" in j else None
        return pt, ct, ttft, load > COLD_LOAD_NS
    except Exception:  # noqa: BLE001 — embeddings, SSE, an empty body: no counters
        return None, None, None, False


def _tail_lines(tail):
    """The non-empty lines at the end of a streamed reply, SSE "data:" prefixes removed."""
    lines = [ln.strip() for ln in tail.split(b"\n")]
    return [ln[5:].strip() if ln.startswith(b"data:") else ln for ln in lines if ln]


def _stream_counters(tail):
    """_counters for the kept tail of a streamed reply: Ollama's final "done" line or an OpenAI SSE usage chunk.
    A final line longer than the tail (/api/generate ends with a "context" array of every token) cannot be parsed
    as JSON, so its counters, which Ollama writes last, are read by key instead."""
    try:
        lines = _tail_lines(tail)
        for line in reversed(lines[-3:]):
            got = _counters(line)
            if got[0] is not None or got[1] is not None:
                return got
        last = lines[-1] if lines else b""

        def num(key):
            i = last.rfind(b'"' + key + b'":')
            digits = last[i + len(key) + 3:].lstrip() if i >= 0 else b""
            n = 0
            while digits[n:n + 1].isdigit():
                n += 1
            return int(digits[:n]) if n else None
        pt, ct, load, ped = num(b"prompt_eval_count"), num(b"eval_count"), num(b"load_duration") or 0, num(b"prompt_eval_duration")
        if pt is None and ct is None:
            return None, None, None, False
        return pt, ct, (load + ped) // 1_000_000 if ped is not None else None, load > COLD_LOAD_NS
    except Exception:  # noqa: BLE001 — observability must never break routing
        return None, None, None, False


def _stream_error(tail):
    """An error the backend reported in-band after its 200: a last NDJSON line / SSE event {"error": ...}."""
    for line in reversed(_tail_lines(tail)[-3:]):
        try:
            j = json.loads(line)
        except ValueError:                         # "[DONE]", or a line cut by the tail
            continue
        if isinstance(j, dict) and j.get("error") and not j.get("done"):
            return f"upstream error: {j['error']}"[:300]
        return None
    return None


def _log(node, model, intent, status, total_ms, prompt_tokens=None, completion_tokens=None, error=None, ttft_ms=None):
    try:
        _LOGQ.put_nowait((f"router:{urlparse(node).hostname or node}", model, prompt_tokens, completion_tokens, ttft_ms,
                          int(total_ms), status, (f"intent={intent} via={HOSTNAME}" + (f" {error}" if error else ""))[:500]))
    except queue.Full:
        pass


def _log_writer():
    while True:
        rows = [_LOGQ.get()]
        time.sleep(2)
        while not _LOGQ.empty() and len(rows) < 500:
            rows.append(_LOGQ.get_nowait())
        try:
            conn = _pg()
            conn.autocommit = True
            cur = conn.cursor()
            cur.executemany("INSERT INTO inference_latency (backend, model, prompt_tokens, completion_tokens, ttft_ms,"
                            " total_ms, status, error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", rows)
            conn.close()
        except Exception as e:  # noqa: BLE001 — observability must never break routing
            print(f"[nova-router] log write failed ({len(rows)} rows dropped): {type(e).__name__}", flush=True)


# ── Upstream send ────────────────────────────────────────────────────────────────────────────────────────────────
def _send(url, path, body, timeout=PROXY_TIMEOUT):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.headers.get("Content-Type", "application/json"), r.read()


def _send_stream(url, path, body, timeout=PROXY_TIMEOUT):
    """Like _send, but returns (status, ctype, chunks): chunks yields the body in the pieces the backend wrote
    (read1: whatever has arrived, never waiting to fill a buffer) and closes the upstream connection when it ends
    or is .close()d. A non-2xx status raises HTTPError, as in _send. The timeout is per read, so it bounds
    silence, not the whole reply."""
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    r = urllib.request.urlopen(req, timeout=timeout)

    def pieces():
        try:
            while True:
                piece = r.read1(65536)
                if not piece:
                    return
                yield piece
        finally:
            r.close()
    return r.status, r.headers.get("Content-Type", "application/json"), pieces()


def _as_stream(send):
    """A buffered send (the injected test seam) in the streaming shape: the whole body as one chunk."""
    def send_stream(url, path, body):
        status, ctype, data = send(url, path, body)
        return status, ctype, iter([data])
    return send_stream


def wants_stream(path, payload):
    """Ollama's chat/generate stream unless "stream": false; OpenAI chat streams only on "stream": true."""
    if path in ("/api/chat", "/api/generate"):
        return payload.get("stream") is not False
    return path == "/v1/chat/completions" and payload.get("stream") is True


class _ClientGone(Exception):
    """The client went away mid-reply (its socket raised)."""


def _close(chunks):
    try:
        getattr(chunks, "close", lambda: None)()
    except Exception:  # noqa: BLE001
        pass


def _open_stream(send_stream, url, path, body):
    """Open an upstream stream and wait for its first chunk, so everything that can still fail over (connect error,
    timeout, non-2xx, a connection that dies before it says anything) raises here, before the client has seen a
    byte. Returns (status, ctype, first_chunk, rest_iterator, upstream) — _close(upstream) when done."""
    status, ctype, chunks = send_stream(url, path, body)
    try:
        if not 200 <= status < 300:
            raise urllib.error.HTTPError(url + path, status, "upstream status", {}, None)
        it = iter(chunks)
        return status, ctype, next(it, b""), it, chunks
    except BaseException:
        _close(chunks)
        raise


def _pump(out, status, ctype, headers, first, it, xform=None):
    """Relay an opened upstream stream to the client sink `out` (start / write / end), one write per chunk.
    xform(chunk) -> bytes rewrites chunks on the way (xform(None) = the upstream ended cleanly, last words).
    Never raises. Returns (upstream_error or None, client_gone, tail) where tail is the last STREAM_TAIL bytes
    the upstream sent. On an upstream failure the client reply is still ended cleanly; there is no retry."""
    def client(fn, *a):
        try:
            fn(*a)
        except OSError as e:                       # BrokenPipe / ConnectionReset / a send timeout
            raise _ClientGone() from e
    tail, err, gone, chunk = b"", None, False, first
    try:
        client(out.start, status, ctype, headers)
        while chunk is not None:
            tail = (tail + chunk)[-STREAM_TAIL:]
            data = xform(chunk) if xform else chunk
            if data:
                client(out.write, data)
            chunk = next(it, None)
        last = xform(None) if xform else b""
        if last:
            client(out.write, last)
    except _ClientGone:
        gone = True
    except Exception as e:  # noqa: BLE001 — the upstream died mid-stream (or sent something untranslatable)
        err = f"{type(e).__name__}: {e}"
    if not gone:
        try:
            client(out.end)
        except _ClientGone:
            gone = True
        err = err or _stream_error(tail)
    return err, gone, tail


class _SSEToNDJSON:
    """Streamed OpenAI chat reply -> Ollama /api/chat NDJSON lines: one {"message": {"content": delta}, "done":
    false} per content delta, then a final "done": true object (with token counts when the backend sent usage).
    Holds only the current partial line. A backend that answers a stream request with one plain JSON object
    (no SSE) is buffered and translated whole, like the non-streaming path."""
    def __init__(self, model, sse=True):
        self.model, self.sse, self.buf, self.reason, self.usage = model, sse, b"", "stop", {}

    def _line(self, obj):
        return json.dumps(dict({"model": self.model}, **obj)).encode() + b"\n"

    def _event(self, line):
        line = line.strip()
        if not line.startswith(b"data:"):
            return b""
        try:
            j = json.loads(line[5:])
        except ValueError:                         # "[DONE]"
            return b""
        if not isinstance(j, dict):
            return b""
        self.usage = j.get("usage") or self.usage
        choice = (j.get("choices") or [{}])[0]
        self.reason = choice.get("finish_reason") or self.reason
        content = (choice.get("delta") or {}).get("content")
        return self._line({"message": {"role": "assistant", "content": content}, "done": False}) if content else b""

    def __call__(self, chunk):
        if not self.sse:
            if chunk is not None:
                self.buf += chunk
                return b""
            return self._line(from_openai(json.loads(self.buf), self.model))
        if chunk is not None:
            *lines, self.buf = (self.buf + chunk).split(b"\n")
            return b"".join(self._event(ln) for ln in lines)
        done = {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": self.reason}
        if self.usage:
            done["prompt_eval_count"], done["eval_count"] = self.usage.get("prompt_tokens"), self.usage.get("completion_tokens")
        return self._event(self.buf) + self._line(done)


def _ollama_ok(st, url, model, intent, swap, ms, counters, note=None):
    """Accounting for one answered Ollama request, buffered or streamed: latency, ok / cold-load counts, PG row."""
    pt, ct, ttft, cold = counters
    with _lock:
        st["gen_lat"] = 0.6 * st["gen_lat"] + 0.4 * (ms / 1000)
        st["ok"] += 1
        if cold:
            st["cold_loads"] += 1
    _log(url, model, intent, "swap" if swap else ("cold" if cold else "ok"), ms, pt, ct, error=note, ttft_ms=ttft)


CLIENT_GONE_NOTE = "client disconnected mid-stream"


def serve_ollama(path, payload, intent, spec, send=_send, *, send_stream=None, out=None):
    """Try candidates in order. Returns (status, ctype, body_bytes, headers_dict).
    With a client sink `out` and a request that wants streaming, the reply is relayed to `out` as it arrives and
    body_bytes comes back None (already sent). send_stream is the streaming twin of send; an injected send with no
    send_stream is used for both."""
    model = spec["model"]
    cands = candidates(spec)
    if not cands:
        return 503, "application/json", json.dumps({"error": f"no healthy node has {model!r} (intent {intent})"}).encode(), {}
    streaming = out is not None and wants_stream(path, payload)
    if streaming and send_stream is None:
        send_stream = _send_stream if send is _send else _as_stream(send)
    last = None
    for url, tier in cands[:MAX_TRIES]:
        body = rewrite_ollama(payload, path, spec, url)
        swap = tier == 2
        with _lock:
            st = _node(url)
            st["inflight"] += 1
            if swap:
                st["swaps"] += 1
        if swap:
            print(f"[nova-router] SWAP: {model} -> {url} (no pinned node available; intent {intent})", flush=True)
        hdrs = {"X-Nova-Backend": urlparse(url).netloc, "X-Nova-Model": model, "X-Nova-Intent": intent or "",
                "X-Nova-Swap": "1" if swap else "0"}
        t0 = time.time()
        try:
            if streaming:
                status, ctype, first, it, upstream = _open_stream(send_stream, url, path, body)
                ttfb = int((time.time() - t0) * 1000)
                try:                               # from here the client has the reply: no retry, whatever happens
                    err, gone, tail = _pump(out, status, ctype, hdrs, first, it)
                finally:
                    _close(upstream)
                ms = (time.time() - t0) * 1000
                if err:
                    with _lock:
                        st["fail"] += 1
                        st["cooldown_until"] = time.time() + COOLDOWN_S
                    _log(url, model, intent, "error", ms, error=f"{url}: mid-stream {err}", ttft_ms=ttfb)
                else:
                    pt, ct, ttft, cold = _stream_counters(tail)
                    _ollama_ok(st, url, model, intent, swap, ms, (pt, ct, ttfb if ttft is None else ttft, cold),
                               CLIENT_GONE_NOTE if gone else None)
                return status, ctype, None, hdrs
            status, ctype, data = send(url, path, body)
            _ollama_ok(st, url, model, intent, swap, (time.time() - t0) * 1000, _counters(data))
            return status, ctype, data, hdrs
        except urllib.error.HTTPError as e:
            last = f"{url}: HTTP {e.code}"
            with _lock:
                st["fail"] += 1
            if e.code < 500 and e.code != 404:     # the request itself is bad: another node will say the same
                                                   # (404 = model gone from this node since the last probe: next)
                _log(url, model, intent, "error", (time.time() - t0) * 1000, error=last)
                return e.code, "application/json", json.dumps({"error": last}).encode(), {}
            with _lock:
                st["cooldown_until"] = time.time() + COOLDOWN_S
        except Exception as e:  # noqa: BLE001 — connect error / timeout: next candidate
            last = f"{url}: {type(e).__name__}: {e}"
            with _lock:
                st["fail"] += 1
                st["cooldown_until"] = time.time() + COOLDOWN_S
        finally:
            with _lock:
                st["inflight"] = max(0, st["inflight"] - 1)
        _log(url, model, intent, "error", (time.time() - t0) * 1000, error=last)
    return 502, "application/json", json.dumps({"error": f"every candidate failed; last {last}"}).encode(), {}


_ROTOR = {}       # pool name -> requests served, so a pool's servers take turns


def serve_openai_backend(path, payload, intent, spec, send=_send, *, send_stream=None, out=None):
    """MLX / llama.cpp: OpenAI-only servers. /api/chat is translated both ways.
    Streaming (see serve_ollama for out / send_stream): /v1/chat/completions SSE passes through unchanged;
    /api/chat is translated delta by delta, except requests with tools, which keep the buffered translation."""
    with _lock:
        nodes = list(CFG["backends"].get(spec["backend"], []))
        if nodes:                                  # start one server further along each time; the rest are fallbacks
            k = _ROTOR.get(spec["backend"], 0) % len(nodes)
            _ROTOR[spec["backend"]] = k + 1
            nodes = nodes[k:] + nodes[:k]
    if not nodes:
        return 503, "application/json", json.dumps({"error": f"no {spec['backend']} backend configured"}).encode(), {}
    native = path.startswith("/api/")
    streaming = out is not None and wants_stream(path, payload) and not (native and payload.get("tools"))
    if streaming and send_stream is None:
        send_stream = _send_stream if send is _send else _as_stream(send)
    last = None
    for b in nodes:
        url, model = b["url"].rstrip("/"), b.get("model") or ""
        body = to_openai(payload, model) if native else dict(payload, model=model)
        if spec.get("think") is False:
            body = no_think(body)
        hdrs = {"X-Nova-Backend": urlparse(url).netloc, "X-Nova-Model": model, "X-Nova-Intent": intent or "",
                "X-Nova-Swap": "0"}
        t0 = time.time()
        try:
            if streaming:
                if native:                         # our own body and the client never sees the SSE: ask for usage
                    body.update(stream=True, stream_options={"include_usage": True})
                status, ctype, first, it, upstream = _open_stream(send_stream, url, "/v1/chat/completions", body)
                ttfb = int((time.time() - t0) * 1000)
                xform = None
                if native:
                    xform, ctype = _SSEToNDJSON(model, "event-stream" in ctype), "application/x-ndjson"
                try:                               # from here the client has the reply: no retry, whatever happens
                    err, gone, tail = _pump(out, status, ctype, hdrs, first, it, xform)
                finally:
                    _close(upstream)
                ms = (time.time() - t0) * 1000
                if err:
                    _log(url, model, intent, "error", ms, error=f"{url}: mid-stream {err}", ttft_ms=ttfb)
                else:
                    pt, ct, _, _ = _stream_counters(tail)
                    _log(url, model, intent, "ok", ms, pt, ct, error=CLIENT_GONE_NOTE if gone else None, ttft_ms=ttfb)
                return status, ctype, None, hdrs
            status, ctype, data = send(url, "/v1/chat/completions", body)
            pt, ct, _, _ = _counters(data)
            if native:
                data = json.dumps(from_openai(json.loads(data), model)).encode()
                ctype = "application/json"
            _log(url, model, intent, "ok", (time.time() - t0) * 1000, pt, ct)
            return status, ctype, data, hdrs
        except Exception as e:  # noqa: BLE001
            last = f"{url}: {type(e).__name__}: {e}"
            _log(url, model, intent, "error", (time.time() - t0) * 1000, error=last)
    return 502, "application/json", json.dumps({"error": f"{spec['backend']} failed; last {last}"}).encode(), {}


def status_snapshot():
    with _lock:
        nodes = {u: {"healthy": s["healthy"], "inflight": s["inflight"], "swaps": s["swaps"],
                     "cold_loads": s["cold_loads"], "ok": s["ok"], "fail": s["fail"],
                     "gen_lat_s": round(s["gen_lat"], 2), "probe_ms": round(s["probe_ms"], 1),
                     "cooling": s["cooldown_until"] > time.time(), "placed": CFG["placement"].get(u, []),
                     "resident": sorted(s["ps"])} for u, s in NODES.items()}
        backends = {urlparse(u).netloc: {"healthy": n["healthy"], "inflight": n["inflight"], "kind": "ollama",
                                         "ok": n["ok"], "fail": n["fail"], "swaps": n["swaps"],
                                         "models": n["resident"][:12]} for u, n in nodes.items()}
        return {"router": HOSTNAME, "config_source": CFG["source"], "config_age_s": round(time.time() - CFG["ts"], 1),
                "intents": CFG["intents"], "aliases": CFG["aliases"], "nodes": nodes, "backends": backends,
                "openai_pools": {k: [b.get("url") for b in v] for k, v in CFG["backends"].items()},
                "swaps_total": sum(n["swaps"] for n in nodes.values()),
                "cold_loads_total": sum(n["cold_loads"] for n in nodes.values()), "bandit": BANDIT}


# ── HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────────────
class _ClientStream:
    """The client side of a streamed reply: HTTP/1.1 chunked transfer (connection-close framing for an HTTP/1.0
    client), one flushed write per chunk. A dead client socket marks the connection for closing and re-raises."""
    def __init__(self, handler):
        self.h, self.chunked = handler, handler.request_version == "HTTP/1.1"

    def _io(self, fn):
        try:
            fn()
            self.h.wfile.flush()
        except OSError:
            self.h.close_connection = True
            raise

    def start(self, status, ctype, headers):
        h = self.h
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        if self.chunked:
            h.send_header("Transfer-Encoding", "chunked")
        else:
            h.send_header("Connection", "close")
        for k, v in headers.items():
            h.send_header(k, v)
        self._io(h.end_headers)

    def write(self, data):
        self._io(lambda: self.h.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if self.chunked else data))

    def end(self):
        if self.chunked:
            self._io(lambda: self.h.wfile.write(b"0\r\n\r\n"))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True                 # streamed replies are many small writes: send each one now

    def log_message(self, *a):
        pass

    def _reply(self, code, ctype, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._reply(code, "application/json", json.dumps(obj).encode())

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True, "service": "nova-inference-router", "router": HOSTNAME,
                                    "config_source": CFG["source"]})
        if self.path.startswith("/pool/status"):
            return self._json(200, status_snapshot())
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length) if length else b"{}")
        except Exception:  # noqa: BLE001
            return self._json(400, {"error": "bad json"})
        intent, spec = resolve(payload.get("model"))
        if spec.get("backend") and spec["backend"] != "ollama":   # any pool in service_config .../backends
            if self.path not in ("/api/chat", "/v1/chat/completions"):
                return self._json(400, {"error": f"intent {intent} serves chat only"})
            code, ctype, body, hdr = serve_openai_backend(self.path, payload, intent, spec, out=_ClientStream(self))
        else:
            code, ctype, body, hdr = serve_ollama(self.path, payload, intent, spec, out=_ClientStream(self))
        if body is not None:                       # None = already streamed to the client
            self._reply(code, ctype, body, hdr)


def main():
    load_config()
    threading.Thread(target=_config_loop, daemon=True).start()
    threading.Thread(target=_probe_supervisor, daemon=True).start()
    threading.Thread(target=_log_writer, daemon=True).start()
    time.sleep(1.5)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[nova-router] intent front door on :{PORT} (config {CFG['source']}, {len(CFG['placement'])} nodes)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
