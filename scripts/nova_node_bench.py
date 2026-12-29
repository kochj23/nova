#!/usr/bin/env python3
"""nova_node_bench.py — how fast is each node at work that is not a language model?

Nova ranks nodes by measured LLM tokens per second only. Renders, transcription and compiles need
other numbers, and a node that is slowly getting worse (dust, a failing fan, a background hog)
should be noticed. Three short tests with inputs generated in memory (nothing downloaded):

    cpu_single    SHA-256 over a fixed buffer, one thread          MB/s
    xz_multi      `xz -T0` over a generated buffer, all cores      MB/s
    ffmpeg_x264   libx264 encode of an ffmpeg lavfi test source    fps

ONE SCRIPT, TWO SIDES
  Node side (python3 standard library only, 3.9+):
    --local [--force]        run the tests here, print one JSON object. Exit 0 measured, 3 refused
                             because the node is busy (1-minute load above half the cores), 1 failed.
  Fleet side (needs psycopg2; node list from nova_ops.node_status, ssh targets from nova_ssh_mesh):
    --fleet [--if-due DAYS]  pipe this file to `python3 - --local` on every node that is up (and not
                             measured in the last DAYS days), two nodes at a time, store rows in
                             node_bench, and warn through nova_notify when a score is more than 15%
                             below that node's own median. Exit 0 when a node was measured or none
                             was due, 1 when nodes were tried and none could be measured.

    best_nodes(test, limit=3)   read helper for future placement code: [(node, latest score)], best first.

Written by Jordan Koch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import threading
import time

BENCH_VERSION = "v1"            # stored in node_bench.note; bump when a test's parameters change,
                                # so old and new scores are never compared with each other
EXIT_BUSY = 3
REPEATS = 3                     # best of N: the fastest run is the least disturbed one
MIB = 1024 * 1024
CPU_BUF_MIB = 16
CPU_SECONDS = 1.0               # per repeat
XZ_CHUNK_MIB = 8
XZ_SECONDS = 3.0                # per repeat: xz is fed for this long, so slow and fast nodes take the same time
XZ_PRESET = "-1"                # 1 MiB dictionary, 3 MiB blocks: many blocks per thread
X264_FRAMES = 600
X264_SOURCE = "testsrc2=size=1280x720:rate=30"
TOOL_TIMEOUT_S = 60             # hard limit for one xz / ffmpeg run
EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin")   # a non-login ssh shell on macOS lacks these

NODE_TIMEOUT_S = 240            # one node, all tests, over ssh
MAX_PARALLEL = 2
REGRESSION_DROP = 0.15
MIN_HISTORY = 3

SQL_CREATE = ("CREATE TABLE IF NOT EXISTS node_bench (node text, test text, score double precision, "
              "unit text, seconds real, ts timestamptz DEFAULT now(), note text)")
# ponytail: no index — ten nodes, three tests, about one run a month; add (node, test, ts) if it grows
SQL_NODES = ("SELECT s.node_name, host(s.node_ip), s.os_family, s.status, m.addr, m.ssh_user "
             "FROM node_status s LEFT JOIN nova_ssh_mesh m ON m.enabled AND m.addr = host(s.node_ip) "
             "ORDER BY s.node_name")
SQL_LAST = "SELECT node, max(ts) FROM node_bench GROUP BY node"
SQL_HISTORY = "SELECT score FROM node_bench WHERE node = %s AND test = %s AND note = %s"
SQL_INSERT = "INSERT INTO node_bench (node, test, score, unit, seconds, note) VALUES (%s, %s, %s, %s, %s, %s)"
SQL_BEST = ("SELECT node, score FROM (SELECT DISTINCT ON (node) node, score FROM node_bench "
            "WHERE test = %s AND note = %s ORDER BY node, ts DESC) latest ORDER BY score DESC LIMIT %s")


# ── node side ────────────────────────────────────────────────────────────────
def _buffer(mib: int) -> bytes:
    """Deterministic bytes: the same on every node and every run."""
    return hashlib.shake_256(b"nova-node-bench").digest(mib * MIB)


def _which(tool: str):
    return shutil.which(tool, path=os.pathsep.join([os.environ.get("PATH", ""), *EXTRA_PATH]))


def _run_tool(cmd: list, chunk: bytes = b"", feed_seconds: float = 0.0, timeout: float = TOOL_TIMEOUT_S):
    """Run cmd, writing `chunk` to its stdin over and over for `feed_seconds` (the pipe blocks, so the
    tool sets the pace). -> (returncode, stderr tail, seconds, chunks written).
    A timer kills the process at `timeout`, so neither a stuck write nor a stuck tool can hang us."""
    t0, written = time.perf_counter(), 0
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    killer = threading.Timer(timeout, p.kill)
    killer.start()
    try:
        try:
            while time.perf_counter() - t0 < feed_seconds:
                p.stdin.write(chunk)
                written += 1
            p.stdin.close()
        except OSError:
            pass                                    # the tool died or was killed; the return code says so
        err = p.stderr.read().decode(errors="replace")
        rc = p.wait()
    finally:
        killer.cancel()
    return rc, err.strip()[-200:], time.perf_counter() - t0, written


def _best_of(one_run, unit: str) -> dict:
    """one_run() -> score. The best of REPEATS, with the wall time of the whole test."""
    t0 = time.perf_counter()
    try:
        best = max(one_run() for _ in range(REPEATS))
    except Exception as e:  # noqa: BLE001 — one broken test must not lose the other two
        return {"error": str(e)[:200]}
    return {"score": round(best, 2), "unit": unit, "seconds": round(time.perf_counter() - t0, 2)}


def bench_cpu_single() -> dict:
    buf = _buffer(CPU_BUF_MIB)

    def one_run():
        # The fastest single pass in the window, not the window's average: an average moved 6-7%
        # between runs on a node with other work, the fastest pass does not.
        fastest, end = float("inf"), time.perf_counter() + CPU_SECONDS
        while True:
            t0 = time.perf_counter()
            hashlib.sha256(buf).digest()
            t1 = time.perf_counter()
            fastest = min(fastest, t1 - t0)
            if t1 >= end:
                return CPU_BUF_MIB / fastest
    return _best_of(one_run, "MB/s")


def bench_xz_multi() -> dict:
    xz = _which("xz")
    if not xz:
        return {"skipped": "xz not found"}
    # Sixteen symbols instead of 256: about 2:1 compressible, like real data, rather than pure noise.
    chunk = _buffer(XZ_CHUNK_MIB).translate(bytes(97 + (i & 15) for i in range(256)))

    def one_run():
        rc, err, secs, written = _run_tool([xz, "-T0", XZ_PRESET, "-c"], chunk, XZ_SECONDS)
        if rc != 0:
            raise RuntimeError(f"xz exit {rc}: {err}")
        return written * XZ_CHUNK_MIB / secs                # secs includes draining what was still queued
    return _best_of(one_run, "MB/s")


def bench_ffmpeg_x264() -> dict:
    ffmpeg = _which("ffmpeg")
    if not ffmpeg:
        return {"skipped": "ffmpeg not found"}
    try:
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True,
                                  timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return {"skipped": f"ffmpeg does not run: {e}"[:200]}
    if " libx264 " not in encoders:
        return {"skipped": "ffmpeg has no libx264 encoder"}
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi", "-i", X264_SOURCE,
           "-frames:v", str(X264_FRAMES), "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
           "-f", "null", "-"]

    def one_run():
        rc, err, secs, _ = _run_tool(cmd)
        if rc != 0:
            raise RuntimeError(f"ffmpeg exit {rc}: {err}")
        return X264_FRAMES / secs
    return _best_of(one_run, "fps")


def busy_reason(load1: float, cores: int):
    """Why this node must not be measured now, or None."""
    if load1 > cores / 2:
        return f"1-minute load {load1:.1f} is above half of {cores} cores"
    return None


def run_local(force: bool = False) -> tuple:
    """-> (result dict, exit code)."""
    cores = os.cpu_count() or 1
    load1 = os.getloadavg()[0]
    out = {"version": BENCH_VERSION, "host": platform.node().split(".")[0], "os": sys.platform,
           "cores": cores, "load1": round(load1, 2)}
    reason = None if force else busy_reason(load1, cores)
    if reason:
        return dict(out, status="busy", reason=reason, tests={}), EXIT_BUSY
    tests = {"cpu_single": bench_cpu_single(), "xz_multi": bench_xz_multi(),
             "ffmpeg_x264": bench_ffmpeg_x264()}
    measured = any("score" in t for t in tests.values())
    return dict(out, status="ok" if measured else "failed", tests=tests), 0 if measured else 1


# ── fleet side ───────────────────────────────────────────────────────────────
def log(msg: str):
    print(f"[node_bench] {msg}", flush=True)


def is_due(last_ts, days, now=None) -> bool:
    """last_ts: epoch seconds of the node's latest stored run, or None. days=None means always."""
    if days is None or last_ts is None:
        return True
    return (now if now is not None else time.time()) - last_ts >= days * 86400


def regressed(new: float, previous: list) -> bool:
    """True when `new` is more than 15% below the median of at least three earlier scores."""
    if len(previous) < MIN_HISTORY:
        return False
    return new < statistics.median(previous) * (1 - REGRESSION_DROP)


def _connect():
    import nova_dsn
    conn = nova_dsn.pg_connect("nova_ops")
    conn.autocommit = True
    return conn


def node_argv(node: dict, local: bool) -> list:
    """The command that runs --local on a node, with this file on its stdin."""
    if local:
        return [sys.executable, "-", "--local"]
    import nova_ssh_mesh
    return nova_ssh_mesh.SSH + [nova_ssh_mesh.target(node), "python3 - --local"]


def measure_node(node: dict, source: bytes) -> tuple:
    """-> (node name, result dict or None, why not). Never raises: one node cannot break the run."""
    # RETRY GAP: measure_node — no retry on purpose; a node that could not be measured stays due
    # and is tried again at the next daily run.
    name = node["node"]
    try:
        import nova_fleet_exec
        local = nova_fleet_exec.is_local(node["ip"])
        if not local and not node.get("addr"):
            return name, None, "no enabled nova_ssh_mesh row for its address"
        r = subprocess.run(node_argv(node, local), input=source, capture_output=True, timeout=NODE_TIMEOUT_S)
        try:
            res = json.loads(r.stdout.decode(errors="replace").strip().splitlines()[-1])
        except (ValueError, IndexError):
            tail = (r.stderr.decode(errors="replace").strip().splitlines() or ["no output"])[-1][:160]
            return name, None, f"unreachable or broken (exit {r.returncode}): {tail}"
        if r.returncode == EXIT_BUSY or res.get("status") == "busy":
            return name, None, f"busy: {res.get('reason', '')}"
        if res.get("status") != "ok":
            return name, None, f"no test produced a score: {json.dumps(res.get('tests'))[:200]}"
        return name, res, ""
    except subprocess.TimeoutExpired:
        return name, None, f"timed out after {NODE_TIMEOUT_S}s"
    except Exception as e:  # noqa: BLE001
        return name, None, f"error: {e}"[:200]


def store_and_check(cur, name: str, res: dict, notify) -> int:
    """Insert one row per measured test; warn on a regression. -> rows stored."""
    stored = 0
    for test, t in sorted(res.get("tests", {}).items()):
        if "score" not in t:
            log(f"{name}: {test} not measured: {t.get('skipped') or t.get('error') or 'unknown'}")
            continue
        cur.execute(SQL_HISTORY, (name, test, BENCH_VERSION))
        previous = [row[0] for row in cur.fetchall()]
        cur.execute(SQL_INSERT, (name, test, t["score"], t["unit"], t["seconds"], BENCH_VERSION))
        stored += 1
        if regressed(t["score"], previous):
            median = statistics.median(previous)
            drop = round((1 - t["score"] / median) * 100)
            log(f"{name}: {test} REGRESSION {t['score']} {t['unit']} vs median {median:.2f}")
            notify(f"{name} is slower at {test}",
                   body=f"{t['score']} {t['unit']} now, {drop}% below its median of {median:.2f} "
                        f"over {len(previous)} earlier runs.",
                   level="warning", category="node_bench", source="nova_node_bench.py",
                   dedup_key=f"node-bench:{name}:{test}")
    return stored


def run_fleet(if_due=None) -> int:
    from concurrent.futures import ThreadPoolExecutor
    from nova_notify import notify
    with open(os.path.abspath(__file__), "rb") as f:
        source = f.read()
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(SQL_CREATE)
        cur.execute(SQL_NODES)
        nodes = [dict(zip(("node", "ip", "os_family", "status", "addr", "ssh_user"), row)) for row in cur.fetchall()]
        cur.execute(SQL_LAST)
        last = {row[0]: row[1].timestamp() for row in cur.fetchall() if row[1]}
    finally:
        conn.close()                                # not held open while the nodes work

    todo = []
    for n in nodes:
        if n["status"] != "up":
            log(f"{n['node']}: skipped, status {n['status']}")
        elif is_due(last.get(n["node"]), if_due):
            todo.append(n)
    if not todo:
        log("no node is due")
        return 0
    with ThreadPoolExecutor(MAX_PARALLEL) as ex:
        results = list(ex.map(lambda n: measure_node(n, source), todo))

    measured = 0
    conn = _connect()
    try:
        cur = conn.cursor()
        for name, res, why in results:
            if res is None:
                log(f"{name}: not measured, {why}")
            elif store_and_check(cur, name, res, notify):
                measured += 1
    finally:
        conn.close()
    log(f"measured {measured} of {len(todo)} due nodes")
    return 0 if measured else 1


def best_nodes(test: str, limit: int = 3) -> list:
    """[(node, latest score)] for `test`, best first. For future consumers; nothing calls it yet."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(SQL_BEST, (test, BENCH_VERSION, limit))
        return [(row[0], row[1]) for row in cur.fetchall()]
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Benchmark Nova nodes on non-model work.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local", action="store_true", help="measure this node, print one JSON object")
    mode.add_argument("--fleet", action="store_true", help="measure every node that is up, store the results")
    ap.add_argument("--force", action="store_true", help="with --local: measure even when the node is busy")
    ap.add_argument("--if-due", type=float, metavar="DAYS",
                    help="with --fleet: only nodes with no stored run in the last DAYS days")
    a = ap.parse_args(argv)
    if a.local:
        result, code = run_local(a.force)
        print(json.dumps(result))
        return code
    return run_fleet(a.if_due)


if __name__ == "__main__":
    sys.exit(main())
