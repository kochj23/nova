#!/usr/bin/env python3
"""nova_model_warm.py — keep the fleet's inference models RESIDENT, so a request never pays a model load.

Why (2026-10-05): the gateway's chat TTFT p50 was 31.8 s on ollama. Not switching — reloading: qwen3:8b expired
after Ollama's default 5-minute keep_alive on .6/.77/.252/.125/.7, and nova_llm_ping's ranking sent each turn to
whichever node pinged fastest, usually one where the model had just gone cold. Jordan: "we need to be better at
model switches."

The placement lives in service_config (service='nova_model_warm', key='placement'): {node_url: [models]}. Every run,
for every node, every model in its list is (re)asserted with keep_alive=-1 — an empty-prompt generate (or embed)
call loads it if cold and pins it if warm. Idempotent, no restarts, survives an Ollama restart on the next run.
Reports what it warmed to stdout; cold loads are logged so a chronic re-loader shows up.

  nova_model_warm.py            # assert placement (scheduler: every 10 min)
  nova_model_warm.py --status   # what is loaded where vs. what should be
ponytail: OLLAMA_MAX_LOADED_MODELS still caps how many stay resident per node (set per node, see agent_docs
nova-inference); this script pins within that cap and reports anything that won't stick.
"""
import json, os, sys, time, urllib.request
import psycopg2

DSN = os.environ.get("NOVA_OPS_DSN", "host=localhost dbname=nova_ops user=kochj")
# Order matters: models warm serially, so the tiny embed model goes FIRST — after an Ollama restart it used to wait
# behind ~4 min of big-model loads and the prober's embedding probe timed out (coagency #117, 2026-10-07).
DEFAULT_PLACEMENT = {                                   # seeded into service_config on first run; edit it there
    # 2026-12-02 model refresh: fast tier = gemma4:e4b on dedicated .5/.86 (does not co-fit with qwen3:8b in their 14 GB
    # GTT); deepseek-r1:8b retired from placement (still pulled on the Studio); nova-core9 (.7) dropped (Ollama 500s on load).
    # 2026-12-04 front door: qwen3:8b and qwen3:30b-a3b left placement (callers use router intents; heavy = glm-4.7-flash).
    "http://nova-core8.digitalnoise.net:11434":   ["nomic-embed-text:latest", "qwen3.5:9b", "nova:latest", "glm-4.7-flash:latest", "qwen3-vl:4b"],  # Studio 512G
    "http://nova-core10.digitalnoise.net:11434": ["nomic-embed-text:latest", "qwen3.5:9b", "nova:latest"],      # M4 Pro mini 64G
    "http://nova-core6.digitalnoise.net:11434": ["qwen3.5:9b"],                                                 # M1 mini 16G
    "http://nova-core3.digitalnoise.net:11434":  ["gemma4:e4b"],                                                 # nova-core3 27G, fast tier
    "http://nova-core2.digitalnoise.net:11434": ["gemma4:e4b", "nomic-embed-text:latest"],                      # nova-core2 26G, fast tier
    "http://nova-core7.digitalnoise.net:11434": ["nomic-embed-text:latest"],                                    # nova-core7 27G
    "http://nova-core5.digitalnoise.net:11434": ["nomic-embed-text:latest"],                                    # nova-core5 15G, embeddings only
}


def log(m): print(f"[model-warm {time.strftime('%H:%M:%S')}] {m}", flush=True)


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


def _get(url, timeout=5):
    def once():
        with urllib.request.urlopen(url, timeout=timeout) as r: return json.load(r)
    return _retry(once)


def _post(url, body, timeout=600):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    def once():
        with urllib.request.urlopen(req, timeout=timeout) as r: return json.load(r)
    return _retry(once)


def placement(cur):
    cur.execute("SELECT value FROM service_config WHERE service='nova_model_warm' AND key='placement'")
    row = cur.fetchone()
    if row: return row[0]
    cur.execute("INSERT INTO service_config (service, key, value, updated_by) VALUES ('nova_model_warm','placement',%s,'nova_model_warm.py') ON CONFLICT DO NOTHING",
                (json.dumps(DEFAULT_PLACEMENT),))
    return DEFAULT_PLACEMENT


def warm(url, model):
    """Load+pin one model. Returns 'warm' (already resident), 'loaded' (cold load done) or 'fail: ...'."""
    try:
        loaded = {m["name"] for m in _get(f"{url}/api/ps").get("models", [])}
    except Exception as e:
        return f"fail: ps {e}"
    was_warm = model in loaded
    t0 = time.time()
    try:
        if "embed" in model:
            _post(f"{url}/api/embed", {"model": model, "input": "warm", "keep_alive": -1})
        else:
            _post(f"{url}/api/generate", {"model": model, "prompt": "", "keep_alive": -1})
    except Exception as e:
        return f"fail: {str(e)[:80]}"
    return "warm" if was_warm else f"loaded in {time.time()-t0:.0f}s"


def expire_extras(cur, place):
    """Always-loaded nodes run OLLAMA_KEEP_ALIVE=-1, so a model nobody placed (an ad-hoc fallback, an eval) would stay
    resident forever and, once memory runs short, push a placed model out. service_config nova_model_warm/expire_extras
    = {node_url: keep_alive}: re-arm a finite expiry on every pinned model there that is not in the node's placement."""
    cur.execute("SELECT value FROM service_config WHERE service='nova_model_warm' AND key='expire_extras'")
    row = cur.fetchone()
    done = []
    for url, ka in ((row[0] if row else None) or {}).items():
        try:
            ps = _get(f"{url}/api/ps").get("models", [])
        except Exception as e:
            log(f"expire_extras {url}: ps failed ({e})"); continue
        # 2026-12-04: Ollama keys runners by the weights blob, so an alias of a placed model (qwen3-coder:30b ==
        # nova:latest) shows up in /api/ps as its own name — re-arming it would downgrade the PLACED model's pin.
        try:
            tags = {t["name"]: t.get("digest") for t in _get(f"{url}/api/tags").get("models", [])}
        except Exception:
            tags = {}
        placed_digests = {tags.get(p) for p in place.get(url, []) if tags.get(p)}
        for m in ps:
            name = m.get("name") or ""
            if name in place.get(url, []) or not (m.get("expires_at") or "").startswith("2319"):
                continue
            if m.get("digest") and m.get("digest") in placed_digests:
                continue
            try:
                if "embed" in name:
                    _post(f"{url}/api/embed", {"model": name, "input": "x", "keep_alive": ka})
                else:
                    _post(f"{url}/api/generate", {"model": name, "prompt": "", "keep_alive": ka})
                done.append(f"{url} {name}")
            except Exception as e:
                log(f"expire_extras {url} {name}: {str(e)[:80]}")
    if done: log(f"unplaced models re-armed to a finite keep_alive: {'; '.join(done)}")
    return done


def status(place):
    for url, models in place.items():
        try:
            ps = _get(f"{url}/api/ps").get("models", [])
            loaded = {m["name"]: (m.get("expires_at") or "")[:19] for m in ps}
        except Exception as e:
            print(f"{url}: unreachable ({e})"); continue
        missing_now = [m for m in models if m not in loaded]
        if missing_now:   # one blob = one runner: /api/ps names it once (nova:latest may show as qwen3-coder:30b) — 2026-12-04
            try:
                digest = {t["name"]: t.get("digest") for t in _get(f"{url}/api/tags").get("models", [])}
            except Exception:
                digest = {}
            by_digest = {m.get("digest"): m["name"] for m in ps if m.get("digest")}
            for alias in missing_now:
                name = by_digest.get(digest.get(alias))
                if name in loaded:
                    loaded[alias] = loaded.pop(name)
        missing = [m for m in models if m not in loaded]
        unpinned = [m for m, exp in loaded.items() if m in models and not exp.startswith("2319") and exp]
        extra = [m for m in loaded if m not in models]
        print(f"{url}: loaded={sorted(loaded)} missing={missing} unpinned={unpinned} extra={extra}")


def scheduled_off(url):
    """The node behind `url` when it is powered off ON PURPOSE right now (service_config node_power_schedule: the
    bedroom nodes are off 22:00-10:00), else None. Such a node is skipped, not failed: every night its 'FAILED to pin'
    was 10 consecutive failures, the scheduler quarantined model_warm, and nothing was pinned until the next scheduler
    restart (2026-12-07 -> 12-16). Fail-open: any error = not scheduled off."""
    try:
        import nova_power_schedule
        return nova_power_schedule.mentioned_off_node(url)
    except Exception:
        return None


def main():
    conn = _retry(lambda: psycopg2.connect(DSN, connect_timeout=5)); conn.autocommit = True; cur = conn.cursor()
    place = placement(cur)
    if "--status" in sys.argv: status(place); return 0
    cold, fails = [], []
    for url, models in place.items():
        off = scheduled_off(url)
        if off:
            log(f"{url.split('//')[1].split(':')[0]}: skipped, {off} is inside its scheduled power-off window"); continue
        results = {m: warm(url, m) for m in models}
        log(f"{url.split('//')[1].split(':')[0]}: " + ", ".join(f"{m}={r}" for m, r in results.items()))
        cold += [f"{url} {m}" for m, r in results.items() if r.startswith("loaded")]
        fails += [f"{url} {m} ({r})" for m, r in results.items() if r.startswith("fail")]
    expire_extras(cur, place)
    if cold: log(f"cold loads this run: {len(cold)} — {'; '.join(cold)}")
    if fails: log(f"FAILED to pin: {len(fails)} — {'; '.join(fails)}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
