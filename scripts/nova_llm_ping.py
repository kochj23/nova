#!/usr/bin/env python3
"""
nova_llm_ping.py — "ping" every LLM server in the fleet with a REAL one-token generation
(Jordan 2026-09-26: "regularly send ping to all of the nova servers that have LLMs running…
prioritize the LLMs that are actually working with models running. We are supposed to be
fully redundant").

A port answering /api/tags is not a working LLM. This probe asks each node to actually
generate, measures the latency, and publishes a RANKING that the gateway router reads to
choose its Ollama / MLX target (nova_gateway/router.py::_best_url). Side effect: the ping
keeps models warm (keep_alive) so the first real chat isn't a cold load.

Writes: health_checks (service_name='llm:<node>', checked_by='nova_llm_ping'),
        service_config (service='nova_llm_ping', key='ranking'),
        telemetry.events via nova_notify on down/deaf/slow (dedup 'llm-ping:<node>') + recovery.

Statuses: up | slow | deaf | down. "deaf" (2026-12-21) = the server lists its models but a completion never
comes back. The mac-mini MLX server did exactly that from 2026-11-12: its generation thread had died while
the process went on answering /v1/models, so every liveness check passed. Deaf is as unusable as down (the
router only takes "up"), but it names a different fault: the process is there and needs a restart.

  nova_llm_ping.py            # probe all, write ranking + health rows
  nova_llm_ping.py --dry-run  # probe, print, write nothing
  nova_llm_ping.py --selftest # pure-logic assertions
"""
import argparse
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import nova_dsn as _nova_dsn  # noqa: E402
OPS_DSN = _nova_dsn.pg_dsn("nova_ops")
CHECKED_BY = "nova_llm_ping"
CHAT_MODEL = "qwen3:8b"          # default; the live value is service_config nova_llm_ping/chat_model (load_chat_model)
# 2026-12-02: the gateway's chat model moved to qwen3.5:9b (NOVA_CHAT_MODEL drop-in on .2). has_chat_model must name the
# SAME model or the gateway sees no chat node at all, so it is configuration now, kept next to the ranking it feeds.
MLX_CHAT_MATCH = "qwen2.5-32b-4bit"   # the --model both MLX servers run; the id is a path that differs per box, so match by name
SLOW_MS = 8000
DEAD_MS = 30000
# 2026-10-07 (coagency #145): page only on a SUSTAINED problem. nova-core7/.125 is CPU-only; a single busy
# moment made qwen3:8b take 8-21 s for one token, which raised SLOW, then the next run (130 ms) sent
# "LLM recovered" — 60 recovery posts in 3 days for blips the gateway had already routed around.
BAD = ("down", "deaf", "slow")
ALERT_AFTER_RUNS = 2   # consecutive non-up runs (every 5 min) before a warning; recovery only follows a warning
REASON = {"down": "no answer: ", "deaf": "lists its models but returned no completion (restart the server): "}
TAGS_TIMEOUT = 5
GEN_TIMEOUT = 35

# (node, kind, url) — every LLM endpoint on the fleet (system map 2026-09-24)
ENDPOINTS = [
    ("nova-core8/.6",   "ollama",   "http://192.168.1.6:11434"),
    ("nova-core10/.77", "ollama",   "http://192.168.1.77:11434"),
    ("nova-core2/.86",  "ollama",   "http://192.168.1.86:11434"),
    ("nova-core3/.5",   "ollama",   "http://192.168.1.5:11434"),
    # nova-core5/.10 serves nomic-embed only (embedding node) — covered by the memory prober, not a chat node
    ("nova-core7", "ollama",   "http://nova-core7.digitalnoise.net:11434"),
    ("nova-core9/.7",   "ollama",   "http://192.168.1.7:11434"),
    ("nova-core6/.252", "ollama",   "http://192.168.1.252:11434"),
    ("nova-core8/.6",   "mlx",      "http://192.168.1.6:5050"),
    ("nova-core10/.77", "mlx",      "http://192.168.1.77:5050"),
    ("nova-core9/.7",   "mlx",      "http://192.168.1.7:5050"),    # 2026-10-05: Qwen3-8B-4bit, LaunchAgent net.digitalnoise.mlx-server
    ("nova-core8/.6",   "llamacpp", "http://192.168.1.6:11435"),   # back 2026-12-18 (Jordan); was retired 2026-12-04
]


def log(m):
    print(f"[llm-ping {datetime.now().strftime('%H:%M:%S')}] {m}", flush=True)


def _retry(fn, attempts=3, base=0.5):
    """Call fn() up to `attempts` times with exponential backoff (base, 2*base, ...). A timeout is not retried —
    it already spent the whole budget; a refused/reset connection or a 5xx is. The last error is re-raised."""
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if i == attempts - 1 or isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
                raise
            time.sleep(base * 2 ** i)


def _get(url, timeout):
    def once():
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
            return json.load(r)
    return _retry(once)


def _post(url, payload, timeout):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    def once():
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    return _retry(once)


# ── pure logic (covered by --selftest) ─────────────────────────────────────────
def classify(ok: bool, latency_ms: int | None, listed: bool = False) -> str:
    """listed: the model list answered. With no completion after that the server is deaf, not down."""
    if not ok or latency_ms is None:
        return "deaf" if listed else "down"
    if latency_ms >= DEAD_MS:
        return "down"
    if latency_ms >= SLOW_MS:
        return "slow"
    return "up"


def rank(results: list) -> dict:
    """results: dicts with node, kind, url, status, latency_ms, has_chat_model, loaded.
    Ranking per kind: up before slow before deaf before down; then chat-model-capable first; then fastest."""
    order = {"up": 0, "slow": 1, "deaf": 2, "down": 3}
    out = {}
    for kind in sorted({r["kind"] for r in results}):
        rows = [r for r in results if r["kind"] == kind]
        rows.sort(key=lambda r: (order.get(r["status"], 4), not r.get("has_chat_model", False),
                                 r.get("latency_ms") if r.get("latency_ms") is not None else 10**9))
        out[kind] = [{k: r.get(k) for k in ("node", "url", "status", "latency_ms", "has_chat_model", "model", "loaded", "bad_runs")} for r in rows]
    return out


def pick_model(available: list, loaded: list) -> str | None:
    """Prefer the gateway's chat model if the node has it; else whatever is already loaded;
    else the smallest available (so a CPU box isn't forced to load 45 GB just to say 'ping')."""
    def _gen(m):  # embedding models cannot generate — never pick them for a ping
        n = (m.get("name") or m.get("model") or "").lower()
        return n and "embed" not in n
    available = [m for m in available if _gen(m)]; loaded = [m for m in loaded if _gen(m)]
    names = [m.get("name") or m.get("model") for m in available]
    if CHAT_MODEL in names:
        return CHAT_MODEL
    if loaded:
        return loaded[0].get("name") or loaded[0].get("model")
    if available:
        return sorted(available, key=lambda m: m.get("size", 10**15))[0].get("name")
    return None


# 2026-12-02 model refresh: the fast tier (gemma4:e4b) runs on DEDICATED nodes (.5/.86) whose nova_model_warm
# placement excludes CHAT_MODEL. Pinging qwen3:8b there loaded it next to gemma4 every 5 min (it does not fit their
# 14 GB GTT -> qwen3:8b half on CPU) and advertised those nodes to the gateway as chat nodes. And a ping with
# keep_alive 15m downgraded nova_model_warm's keep_alive=-1 pins to 15 minutes on every node. So: placement decides.
PLACEMENT: dict = {}   # url -> [models]; empty (PG unreadable) = the old behaviour


def load_chat_model(default: str = CHAT_MODEL) -> str:
    try:
        import psycopg2
        conn = psycopg2.connect(OPS_DSN, connect_timeout=5)
        try:
            cur = conn.cursor()
            cur.execute("SELECT value FROM service_config WHERE service='nova_llm_ping' AND key='chat_model'")
            row = cur.fetchone()
        finally:
            conn.close()
        v = row[0] if row else None
        return v if isinstance(v, str) and v else default
    except Exception:
        return default


def load_placement() -> dict:
    try:
        import psycopg2
        conn = psycopg2.connect(OPS_DSN, connect_timeout=5)
        try:
            cur = conn.cursor()
            cur.execute("SELECT value FROM service_config WHERE service='nova_model_warm' AND key='placement'")
            row = cur.fetchone()
        finally:
            conn.close()
        v = row[0] if row else {}
        return v if isinstance(v, dict) else json.loads(v)
    except Exception:
        return {}


def placed_for(url: str):
    """The node's placement list, or None when the node has no placement entry (=> legacy behaviour)."""
    return PLACEMENT.get(url)


def embed_only(url: str) -> bool:
    """True when the node's placement pins embedding models only (nova-core5, and nova-core7 since 2026-12-04).
    Such a node is not a chat node: a generation ping has nothing to ask, and used to report it "down: no models"
    for ever. Embedding nodes are covered by the memory prober, so they are not pinged here."""
    placed = placed_for(url)
    return bool(placed) and all("embed" in (m or "").lower() for m in placed)


def smallest_model(available: list) -> str | None:
    gen = [m for m in available if "embed" not in (m.get("name") or "").lower()]
    return sorted(gen, key=lambda m: m.get("size", 10**15))[0].get("name") if gen else None


# ── probes ─────────────────────────────────────────────────────────────────────
def probe(ep):
    node, kind, url = ep
    r = {"node": node, "kind": kind, "url": url, "ok": False, "latency_ms": None,
         "has_chat_model": False, "model": None, "loaded": [], "error": ""}
    listed = False   # the model list answered: from here on a failure is "deaf", not "down"
    try:
        if kind == "ollama":
            tags = _get(f"{url}/api/tags", TAGS_TIMEOUT).get("models", [])
            listed = True
            try:
                ps = _get(f"{url}/api/ps", TAGS_TIMEOUT).get("models", [])
            except Exception:
                ps = []
            r["loaded"] = [m.get("name") for m in ps]
            r["has_chat_model"] = any((m.get("name") or "") == CHAT_MODEL for m in tags)
            placed = placed_for(url)
            if placed is not None and CHAT_MODEL not in placed:
                # dedicated non-chat node: never load the chat model here, never offer it to the gateway
                r["has_chat_model"] = False
                tags = [m for m in tags if (m.get("name") or "") in placed] or tags
                ps = [m for m in ps if (m.get("name") or "") in placed]
            model = pick_model(tags, ps)
            if not model:
                r["error"] = "no models"; r["status"] = "down"; return r
            r["model"] = model
            def _gen(mdl):
                t0 = time.time()
                # a placed model is pinned by nova_model_warm (-1); a 15m ping would silently un-pin it
                ka = -1 if (placed is not None and mdl in placed) else "15m"
                _post(f"{url}/api/generate", {"model": mdl, "prompt": "ping", "stream": False,
                                               "think": False, "keep_alive": ka,
                                               "options": {"num_predict": 1}}, GEN_TIMEOUT)
                return int((time.time() - t0) * 1000)
            try:
                r["latency_ms"] = _gen(model); r["ok"] = True
            except Exception as e1:  # the chat model failed (e.g. can't fit on a 16 GB box) — is the node alive at all?
                small = smallest_model(tags)
                if small and small != model:
                    r["latency_ms"] = _gen(small); r["ok"] = True; r["model"] = small
                    r["has_chat_model"] = False; r["error"] = f"{CHAT_MODEL} failed ({str(e1)[:60]}); alive on {small}"
                else:
                    raise
        else:
            models = _get(f"{url}/v1/models", TAGS_TIMEOUT).get("data", [])
            ids = [m.get("id") for m in models]
            listed = True
            # 2026-10-04: probe the model the server was STARTED with, not models[0]. mlx_lm.server lists every
            # HF-cached model too; pinging a different one forced a full model swap every 10 min and wedged chat.
            model = next((i for i in ids if MLX_CHAT_MATCH in (i or "")), ids[0] if ids else None)
            if not model:
                r["error"] = "no models"; r["status"] = "down"; return r
            r["model"] = model; r["has_chat_model"] = True; r["loaded"] = [model]
            t0 = time.time()
            _post(f"{url}/v1/chat/completions", {"model": model, "max_tokens": 1,
                                                  "messages": [{"role": "user", "content": "ping"}]}, GEN_TIMEOUT)
            r["latency_ms"] = int((time.time() - t0) * 1000); r["ok"] = True
    except Exception as e:  # noqa: BLE001
        r["error"] = str(e)[:160]
    r["status"] = classify(r["ok"], r["latency_ms"], listed)
    return r


def load_prev(cur) -> dict:
    """Previous ranking rows keyed (kind, node) — for debounce + recovery detection."""
    cur.execute("SELECT value FROM service_config WHERE service=%s AND key='ranking'", (CHECKED_BY,))
    row = cur.fetchone(); prev = {}
    if row and row[0]:
        v = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        for kind, rows in v.items():
            if isinstance(rows, list):
                for x in rows: prev[(kind, x.get("node"))] = x
    return prev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    global CHAT_MODEL
    CHAT_MODEL = load_chat_model()
    PLACEMENT.clear(); PLACEMENT.update(load_placement())
    endpoints = [ep for ep in ENDPOINTS if not (ep and embed_only(ep[2]))]
    with ThreadPoolExecutor(max_workers=max(1, len(endpoints))) as ex:
        results = list(ex.map(probe, endpoints))
    for r in results:
        log(f"{r['kind']:8} {r['node']:16} {r['status']:5} {str(r['latency_ms'])+'ms' if r['latency_ms'] is not None else '-':>8}  model={r['model']}  loaded={len(r['loaded'])}  {r['error']}")
    prev, cur = {}, None
    if not args.dry_run:
        import psycopg2
        conn = _retry(lambda: psycopg2.connect(OPS_DSN, connect_timeout=5)); conn.autocommit = True; cur = conn.cursor()
        prev = load_prev(cur)
    for r in results:  # consecutive non-up runs, carried in the ranking row (pre-#145 rows lack it: a bad prev = 1)
        p = prev.get((r["kind"], r["node"])) or {}
        p_bad = p.get("bad_runs", 1 if p.get("status") in BAD else 0) or 0
        r["bad_runs"] = p_bad + 1 if r["status"] in BAD else 0
        r["prev_bad_runs"] = p_bad
    ranking = rank(results); ranking["ts"] = datetime.now().isoformat(timespec="seconds"); ranking["chat_model"] = CHAT_MODEL
    if args.dry_run:
        print(json.dumps({k: v for k, v in ranking.items() if k != "ts"}, indent=1)[:1500]); return 0
    for r in results:
        cur.execute("""INSERT INTO health_checks (service_name, node_name, checked_by, status, latency_ms, error_message, checked_at)
                       VALUES (%s,%s,%s,%s,%s,%s,now())""",
                    (f"llm:{r['kind']}", r["node"], CHECKED_BY, r["status"], r["latency_ms"], r["error"] or None))
    cur.execute("""INSERT INTO service_config (service, key, value, updated_at, updated_by) VALUES (%s,'ranking',%s::jsonb,now(),%s)
                   ON CONFLICT (service, key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by""",
                (CHECKED_BY, json.dumps(ranking), CHECKED_BY))
    try:
        import nova_notify
        for r in results:
            key = f"llm-ping:{r['kind']}:{r['node']}"
            if r["bad_runs"] >= ALERT_AFTER_RUNS:
                nova_notify.notify(title=f"LLM {r['status'].upper()}: {r['kind']} on {r['node']}",
                                   body=f"{r['url']} — {REASON.get(r['status'], '') + r['error'] if r['status'] in REASON else str(r['latency_ms'])+' ms for one token'} (model {r['model']}). The gateway will route around it.",
                                   level="warning", category="fleet", source=CHECKED_BY, dedup_key=key)
            elif r["bad_runs"] == 0 and r["prev_bad_runs"] >= ALERT_AFTER_RUNS:
                nova_notify.notify(title=f"LLM recovered: {r['kind']} on {r['node']}", body=f"{r['latency_ms']} ms for one token (model {r['model']})",
                                   level="info", category="fleet", source=CHECKED_BY, dedup_key=key + ":recovered")
    except Exception as e:  # noqa: BLE001
        log(f"notify skipped: {e}")
    best = {k: (v[0]["node"] if v else None) for k, v in ranking.items() if isinstance(v, list)}
    log(f"ranking written; best per kind: {best}")
    return 0


def demo():
    assert classify(True, 500) == "up" and classify(True, 9000) == "slow" and classify(True, 31000) == "down" and classify(False, None) == "down"
    assert classify(False, None, listed=True) == "deaf" and classify(True, 500, listed=True) == "up"
    res = [{"node": "cpu", "kind": "ollama", "url": "u1", "status": "up", "latency_ms": 5000, "has_chat_model": True},
           {"node": "gpu", "kind": "ollama", "url": "u2", "status": "up", "latency_ms": 300, "has_chat_model": True},
           {"node": "tiny", "kind": "ollama", "url": "u3", "status": "up", "latency_ms": 100, "has_chat_model": False},
           {"node": "dead", "kind": "ollama", "url": "u4", "status": "down", "latency_ms": None, "has_chat_model": True},
           {"node": "m", "kind": "mlx", "url": "u5", "status": "slow", "latency_ms": 9000, "has_chat_model": True}]
    rk = rank(res)
    assert [x["node"] for x in rk["ollama"]] == ["gpu", "cpu", "tiny", "dead"], rk
    assert rk["mlx"][0]["node"] == "m"
    assert pick_model([{"name": CHAT_MODEL, "size": 5}, {"name": "x", "size": 1}], []) == CHAT_MODEL   # the chat model is configuration since 2026-12-02
    assert pick_model([{"name": "big", "size": 50}, {"name": "small", "size": 1}], [{"name": "big"}]) == "big"
    assert pick_model([{"name": "big", "size": 50}, {"name": "small", "size": 1}], []) == "small"
    assert pick_model([], []) is None
    print("all llm-ping assertions passed")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        demo()
    else:
        sys.exit(main())
