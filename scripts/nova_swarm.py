#!/usr/bin/env python3
"""nova_swarm.py -- distributed agent-swarm DISPATCHER (push model, runs on .6).
Takes a job -> decomposes it (capability-aware, via the cluster brain) -> fans subtasks to the
server-agents in parallel -> logs to swarm.tasks/jobs -> synthesizes -> records to telemetry.

Usage:
  nova_swarm.py "audit each host's security posture and flag issues"     # LLM decomposes + routes
  nova_swarm.py --each "assess this host's health"                        # same task to every node
"""
import concurrent.futures, subprocess, json, sys, time, urllib.request, uuid, os
import nova_router  # sibling module; resolves a healthy router (.2 primary -> .10 standby)

ROUTER = nova_router.chat_url()
AGENT_LOCAL = os.path.expanduser("~/.openclaw/scripts/nova_swarm_agent.py")
AGENT_REMOTE = "/tmp/nova_swarm_agent.py"
# The roster is DERIVED from lb_pool_status.node_info, not a hand-kept literal that goes stale
# (it had the Bose soundbar at .190 labelled "mac-mini", and was missing core4/6/7/10). Each node ->
# (name, ssh-host or "local", python, capability blurb). Python per OS: Macs (mlx/metal accel) use
# Homebrew python3, Linux nodes use python3. Computed lazily + memoized (get_nodes); NODES / BYNAME
# below resolve to the live roster via module __getattr__.

def _local_ips():
    import socket
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ips.add(info[4][0])
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0]); s.close()
    except Exception:
        pass
    return ips

def build_nodes(rows, local_ips=None):
    """Pure: lb_pool_status rows (name/ip/accel/resident) -> [(name, host, python, blurb)]."""
    local_ips = _local_ips() if local_ips is None else local_ips
    out = []
    for r in rows:
        name = r.get("name") or ""
        ip = r.get("ip") or ""
        accel = r.get("accel") or {}
        is_mac = ("mlx" in accel) or (accel.get("ollama") == "metal") or (accel.get("llamacpp") == "metal")
        py = "/opt/homebrew/bin/python3" if is_mac else "python3"
        host = "local" if ip and ip in local_ips else ip
        res = r.get("resident") or {}
        nres = sum(len(v) for v in res.values() if isinstance(v, list))
        accels = ",".join(sorted({str(a) for a in accel.values()})) or "cpu"
        blurb = f"{'Apple Silicon' if is_mac else 'Linux'} node, accel {accels}, {nres} model(s) resident"
        if name and (host == "local" or ip):
            out.append((name, host, py, blurb))
    return out

def _pool_rows():
    sql = ("SELECT coalesce(json_agg(json_build_object("
           "'name', node_name, 'ip', node_info->>'ip', 'accel', node_info->'accel', 'resident', resident) "
           "ORDER BY node_name), '[]') FROM lb_pool_status")
    return json.loads(psql(sql) or "[]")

_NODES_CACHE = None

def get_nodes():
    """Derived roster, memoized. Fails open to a single local node so a dispatch still runs offline."""
    global _NODES_CACHE
    if _NODES_CACHE is None:
        try:
            nodes = build_nodes(_pool_rows())
            _NODES_CACHE = nodes or [("mac-studio", "local", "/opt/homebrew/bin/python3", "local fallback (empty pool)")]
        except Exception as e:  # noqa: BLE001
            print(f"  (nova_swarm: roster load failed: {e}; local-only fallback)", file=sys.stderr)
            _NODES_CACHE = [("mac-studio", "local", "/opt/homebrew/bin/python3", "local fallback")]
    return _NODES_CACHE

def _byname():
    return {n[0]: n for n in get_nodes()}

def __getattr__(name):   # module-level: NODES / BYNAME resolve to the live derived roster
    if name == "NODES":
        return get_nodes()
    if name == "BYNAME":
        return _byname()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def q(s):  # escape for psql single-quoted literal
    return (s or "").replace("'", "''")

def psql(sql):
    return subprocess.run(["psql", "-h", "localhost", "-U", "kochj", "-d", "nova_ops", "-tAc", sql],
                          capture_output=True, text=True, timeout=30).stdout.strip()

def llm(system, user, model="code", max_tokens=1500):
    body = json.dumps({"model": model, "messages": [{"role": "system", "content": system},
            {"role": "user", "content": user}], "stream": False, "max_tokens": max_tokens}).encode()
    r = urllib.request.urlopen(urllib.request.Request(ROUTER, data=body,
        headers={"Content-Type": "application/json"}, method="POST"), timeout=180)
    return json.loads(r.read())["choices"][0]["message"]["content"]

def deploy():
    for name, host, _, _ in get_nodes():
        if host != "local":
            subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", AGENT_LOCAL,
                            f"kochj@{host}:{AGENT_REMOTE}"], capture_output=True, timeout=25)

def decompose(job):
    nodes = get_nodes()
    byname = {n[0]: n for n in nodes}
    roster = "\n".join(f"- {n}: {cap}" for n, _, _, cap in nodes)
    system = ("You decompose a job into independent subtasks for a fleet of servers, each an agent that can "
              "run read-only shell diagnostics on ITS OWN host and reason. Output ONLY a JSON array of "
              "{\"node\":<one of the node names>, \"task\":<a concrete subtask for that node>}. Route each subtask "
              "to the most suitable node by capability. Use 3-6 subtasks. No prose, JSON only.")
    user = f"NODES:\n{roster}\n\nJOB: {job}\n\nJSON:"
    try:
        raw = llm(system, user)
        s = raw[raw.index("["):raw.rindex("]") + 1]
        items = json.loads(s)
        out = [(byname[i["node"]], i["task"]) for i in items if i.get("node") in byname and i.get("task")]
        if out:
            return out
    except Exception as e:
        print(f"  (decompose fell back to fan-to-all: {e})", file=sys.stderr)
    return [(n, job) for n in nodes]  # fallback: same task to every node

def run_agent(node, task):
    name, host, py, _ = node
    t0 = time.time()
    try:
        if host == "local":
            p = subprocess.run([py, AGENT_LOCAL], input=task, capture_output=True, timeout=240, text=True)
        else:
            p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", f"kochj@{host}",
                                f"{py} {AGENT_REMOTE}"], input=task, capture_output=True, timeout=240, text=True)
        for line in reversed((p.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                r = json.loads(line.strip()); r["secs"] = round(time.time() - t0); r["node"] = name; return r
        return {"node": name, "assessment": f"(no result) {(p.stderr or '')[:120]}", "steps": 0, "secs": round(time.time()-t0)}
    except Exception as e:
        return {"node": name, "assessment": f"ERROR: {str(e)[:120]}", "steps": 0, "secs": round(time.time()-t0)}

def dispatch(job, fan_each=False):
    job_id = "swarm-" + uuid.uuid4().hex[:10]
    deploy()
    subtasks = [(n, job) for n in get_nodes()] if fan_each else decompose(job)
    psql(f"INSERT INTO swarm.jobs (job_id, description, status) VALUES ('{job_id}', '{q(job)}', 'running');")
    for node, task in subtasks:
        psql(f"INSERT INTO swarm.tasks (job_id, node, prompt, status) VALUES ('{job_id}', '{node[0]}', '{q(task)}', 'running');")
    print(f"job {job_id}: {len(subtasks)} subtasks fanned across the fleet\n")
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(subtasks)) as ex:
        results = list(ex.map(lambda st: run_agent(st[0], st[1]), subtasks))
    wall = time.time() - t0
    for r in results:
        psql("UPDATE swarm.tasks SET status='done', result='{}', steps={}, finished_at=now() "
             "WHERE job_id='{}' AND node='{}' AND status='running';".format(
                 q(r.get('assessment', '')[:4000]), r.get('steps', 0), job_id, r.get('node')))
        print(f"[{r.get('node')}]  {r.get('steps')} tool-calls · {r.get('secs')}s")
        print("  " + (r.get('assessment', '') or '').replace("\n", " ")[:400] + "\n")
    findings = "\n".join(f"{r.get('node')}: {(r.get('assessment','') or '').replace(chr(10),' ')[:400]}" for r in results)
    try:
        synth = llm("You are the fleet coordinator. Synthesize these per-node agent findings into a clear, "
                    "skeptical summary. Note anything that needs human verification -- local-model agents can be "
                    "confidently wrong, so flag uncertain findings rather than asserting them.",
                    findings, model="conversation", max_tokens=800)
    except Exception as e:
        synth = f"(synthesis failed: {e})"
    print("=== SYNTHESIS ===\n" + synth)
    psql(f"UPDATE swarm.jobs SET status='done', synthesis='{q(synth[:4000])}', finished_at=now() WHERE job_id='{job_id}';")
    psql("INSERT INTO telemetry.events (ts, level, category, source, title, body) VALUES "
         "(now(), 'info', 'swarm', 'nova_swarm.py', 'Swarm job {}: {} agents, {:.0f}s', '{}');".format(
             job_id, len(subtasks), wall, q(job[:200])))
    return job_id

if __name__ == "__main__":
    args = sys.argv[1:]
    fan = "--each" in args
    args = [a for a in args if a != "--each"]
    if not args:
        print("usage: nova_swarm.py [--each] \"job description\""); sys.exit(1)
    dispatch(" ".join(args), fan_each=fan)
