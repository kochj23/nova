#!/usr/bin/env python3
"""nova_folding.py — Folding@home on every node of the Nova cluster, kept out of Nova's way.

Jordan (2026-12-01): run Folding@home on every node and show it in the Nova Cluster app. Nova's own work always
wins: folding is CPU-only at the lowest priority, capped, paused at night (21:30-04:00, the bedroom quiet rule),
paused while the GPU is busy (Ollama / MLX generating, winrec recording, big builds), idle-only on Jordan's desk Mac
and memory-guarded on nova-core10.

ONE SCRIPT, TWO SIDES
  Node side (python3 stdlib only; macOS /usr/bin/python3 3.9 and Linux 3.14). It lives next to the client
  (Mac: <data>/../../nova_folding.py on /Volumes/Data; Linux: /opt/nova-folding/nova_folding.py) and reads its
  node policy from <data>/policy.json, written at install time from PG folding_nodes.policy.
    control  [--data D] [--explain]   one decision pass (launchd StartInterval 60 / systemd timer 60 s):
                                      measure, decide, push config + pause/fold to the client's local API.
    status   [--data D] --json        client state + last decision + local metrics, for the sampler (no passkey).
    apply-identity [--data D] [--hold|--release]   read {"user","team","passkey"} JSON on STDIN and set it on the
                                      client (stdin, so the passkey is never in argv, ps or a log).
    hold | release [--data D]         a local hold file keeps the node paused no matter what.
  Studio side (needs psycopg2; reads the node registry from nova_ops.folding_nodes — no addresses in this file):
    install  [--nodes a,b]            put the client + controller on nodes, PAUSED (fresh v8 clients start paused).
    deploy   [--nodes a,b]            push this script + policy.json only.
    sample                            ssh fan-out `status`, one folding_samples row per node (scheduler, 5 min).
    configure [--nodes a,b] [--hold]  donor name + team from service_config folding/identity, passkey from the
                                      Studio login Keychain (service folding-at-home, account passkey), pushed to
                                      every node over ssh stdin; then releases the hold so folding can start.
    identity --user NAME --team N     store the (non-secret) donor name and team number in PG.
    revert-identity [--nodes a,b]     back to Anonymous / no passkey, and hold (used by the dummy test).
    hold-all | release-all [--nodes]  hold / release on every node.
    stats                             daily donor + team snapshot from api.foldingathome.org -> folding_stats.
    weekly [--dry-run]                Nova's Monday Slack update (#C0B3RSRR0DD).
    --selftest                        pure checks: websocket framing, decide(), night window, sanitising.

The client: official Folding@home v8 fah-client from download.foldingathome.org. Macs run the Developer-ID-signed,
notarized binary taken out of the official .pkg (no installer, no admin) as a launchd user agent with
ProcessType Background (efficiency cores) and Nice 19 (not 20: at nice 20 the client
cannot set the core's priority, "Failed to set process priority: Permission denied", and no core ever starts). Linux runs it as systemd nova-fah-client.service with
Nice=19, CPUSchedulingPolicy=idle, IOSchedulingClass=idle, CPUQuota and MemoryMax.
Written by Jordan Koch (via Claude).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import re
import socket
import struct
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

VERSION = "1.0"
FAH_PORT = 7396
MAC = platform.system() == "Darwin"
LINUX = platform.system() == "Linux"
NIGHT = ("21:30", "04:00")                 # local time; Jordan's no-fan-noise rule
COOLDOWN_S = 300                           # after the GPU/LLM/build was busy, wait this long before folding again
GPU_BUSY_PCT = 30.0
LOAD_MAX = 0.85                            # 1-min load per cpu above which Nova needs the box
BUILD_PROCS = ("xcodebuild", "swift-build", "cargo", "ninja", "gradle", "bazel", "buildkitd", "docker-buildx")
COMPILERS = ("swift-frontend", "clang", "cc1", "cc1plus", "rustc", "ld64", "ld")
MLX_HINTS = ("mlx_lm", "mtplx", "mlx-lm", "mlx_vlm")
SLACK_CHANNEL = "C0B3RSRR0DD"
KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT = "folding-at-home", "passkey"
STATS_API = "https://api.foldingathome.org"
REASONS = {
    "identity": "waiting for the donor name (nova_folding.py configure)",
    "hold": "on hold (nova_folding.py release)",
    "night": "night window 21:30–04:00 (no fan noise)",
    "user_active": "Little Mister is using this Mac",
    "memory": "memory guard",
    "winrec": "winrec is recording video",
    "build": "a big build is running",
    "llm": "Nova's LLM is generating",
    "gpu_busy": "GPU busy",
    "load": "CPU busy with Nova's work",
    "cooldown": "cooling down after busy",
    "offline": "node unreachable",
}


def log(msg: str):
    print(f"[folding {datetime.now():%H:%M:%S}] {msg}", flush=True)


def sh(args, timeout=10, inp=None) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=inp).stdout
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- minimal WebSocket client (stdlib only)

def ws_frame(payload: bytes, opcode: int = 1, mask: bytes | None = None) -> bytes:
    """A masked client frame (RFC 6455)."""
    mask = mask if mask is not None else os.urandom(4)
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack("!H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", n)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def _recv_exact(s, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("websocket closed")
        buf += chunk
    return buf


def ws_read_message(s) -> str:
    """One whole text message (joins continuation frames; skips ping/pong)."""
    parts = []
    while True:
        b0, b1 = _recv_exact(s, 2)
        op, n = b0 & 0x0F, b1 & 0x7F
        if n == 126:
            n = struct.unpack("!H", _recv_exact(s, 2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _recv_exact(s, 8))[0]
        mask = _recv_exact(s, 4) if b1 & 0x80 else None
        data = _recv_exact(s, n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if op == 8:
            raise ConnectionError("websocket closed by peer")
        if op in (9, 10):
            continue
        parts.append(data)
        if b0 & 0x80:
            return b"".join(parts).decode("utf-8", "replace")


def ws_session(port: int = FAH_PORT, sends: list | None = None, timeout: float = 6.0) -> dict:
    """Connect to the client's local API, read the full state, send each message in `sends`. Returns the state
    as it was BEFORE the sends (callers re-read when they need the result)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   f"Origin: http://127.0.0.1:{port}\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(1)
            if not chunk:
                raise ConnectionError("no handshake")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(head.split(b"\r\n", 1)[0].decode(errors="replace"))
        state = json.loads(ws_read_message(s))
        for m in sends or []:
            s.sendall(ws_frame(json.dumps(m).encode()))
        if sends:
            time.sleep(0.4)
        try:
            s.sendall(ws_frame(b"", opcode=8))
        except OSError:
            pass
        return state
    finally:
        s.close()


# ---------------------------------------------------------------- node-side measurement

def proc_table() -> list[dict]:
    """[{pid, pcpu, comm (basename), args}] for every process."""
    out = sh(["/bin/ps", "-axo", "pid=,pcpu=,comm=,args="] if MAC else ["ps", "-eo", "pid=,pcpu=,comm=,args="])
    rows = []
    for line in out.splitlines():
        p = line.split(None, 3)
        if len(p) < 3:
            continue
        try:
            rows.append({"pid": int(p[0]), "pcpu": float(p[1]), "comm": os.path.basename(p[2]),
                         "args": p[3] if len(p) > 3 else p[2]})
        except ValueError:
            continue
    return rows


def gpu_util() -> float | None:
    if MAC:
        vals = [int(v) for v in re.findall(r'"Device Utilization %"=(\d+)',
                                            sh(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"]))]
        return float(max(vals)) if vals else None
    vals = []
    for d in sorted(os.listdir("/sys/class/drm")) if os.path.isdir("/sys/class/drm") else []:
        f = f"/sys/class/drm/{d}/device/gpu_busy_percent"
        if re.fullmatch(r"card\d+", d) and os.path.exists(f):
            try:
                vals.append(float(open(f).read().strip()))
            except (OSError, ValueError):
                pass
    return max(vals) if vals else None


def mem_free_pct() -> float | None:
    if MAC:
        m = re.search(r"free percentage:\s*(\d+)%", sh(["/usr/bin/memory_pressure"], timeout=15))
        return float(m.group(1)) if m else None
    try:
        info = dict(re.findall(r"(\w+):\s+(\d+)", open("/proc/meminfo").read()))
        return round(100.0 * int(info["MemAvailable"]) / int(info["MemTotal"]), 1)
    except (OSError, KeyError, ValueError):
        return None


def mac_pressure_level() -> int | None:
    v = sh(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
    return int(v) if v.isdigit() else None


def mac_swapins() -> int | None:
    m = re.search(r"Swapins:\s+(\d+)", sh(["/usr/bin/vm_stat"]))
    return int(m.group(1)) if m else None


def idle_s() -> float | None:
    """Seconds since the last keyboard/mouse input (macOS); None elsewhere."""
    if not MAC:
        return None
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', sh(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"]))
    return int(m.group(1)) / 1e9 if m else None


def llm_generating(procs: list[dict]) -> bool:
    """True when any local llama-server (Ollama's runners) has a slot processing, or an MLX server is working."""
    for p in procs:
        if p["comm"] in ("llama-server", "ollama") and "--port" in p["args"]:
            m = re.search(r"--port\s+(\d+)", p["args"])
            if not m:
                continue
            try:
                import urllib.request
                with urllib.request.urlopen(f"http://127.0.0.1:{m.group(1)}/slots", timeout=2) as r:
                    if any(s.get("is_processing") for s in json.loads(r.read() or b"[]") or []):
                        return True
            except Exception:  # noqa: BLE001  (no /slots on this runner: fall back to its CPU)
                if p["pcpu"] >= 50:
                    return True
        if any(h in p["args"] for h in MLX_HINTS) and p["pcpu"] >= 15:
            return True
    return False


def busy_from_procs(procs: list[dict]) -> tuple[str, str] | None:
    names = [p["comm"] for p in procs]
    if "winrec" in names and any(p["comm"] == "winrec" and " list" not in p["args"] for p in procs):
        return "winrec", REASONS["winrec"]
    hit = next((n for n in names if n in BUILD_PROCS), None)
    ncomp = sum(1 for n in names if n in COMPILERS)
    if hit or ncomp >= 3:
        return "build", f"{REASONS['build']} ({hit or f'{ncomp} compilers'})"
    return None


def measure(policy: dict, runtime: dict) -> dict:
    procs = proc_table()
    ncpu = os.cpu_count() or 1
    fah_cpu = sum(p["pcpu"] for p in procs if p["comm"].startswith(("FahCore", "fah-client"))) / 100.0
    load1 = os.getloadavg()[0]
    m = {"ts": time.time(), "ncpu": ncpu, "load": round(max(0.0, load1 - fah_cpu) / ncpu, 3),
         "gpu_util": gpu_util(), "mem_free_pct": mem_free_pct(), "idle_s": idle_s(),
         "llm": llm_generating(procs), "procs_busy": busy_from_procs(procs)}
    if MAC:
        m["pressure"] = mac_pressure_level()
        sw = mac_swapins()
        prev = runtime.get("swapins") or {}
        if sw is not None and prev.get("v") is not None and m["ts"] > prev.get("t", 0):
            m["swapin_rate"] = round(max(0, sw - prev["v"]) / (m["ts"] - prev["t"]), 1)
        m["_swapins"] = sw
    return m


# ---------------------------------------------------------------- the decision (pure)

def _hm(s: str) -> int:
    h, mi = s.split(":")
    return int(h) * 60 + int(mi)


def in_window(now: datetime, start: str = NIGHT[0], end: str = NIGHT[1]) -> bool:
    t, a, b = now.hour * 60 + now.minute, _hm(start), _hm(end)
    return (a <= t or t < b) if a > b else (a <= t < b)


def identity_ok(state: dict | None) -> bool:
    """Armed once the client carries a donor name. The passkey is optional (no passkey = no bonus points)."""
    c = (state or {}).get("config") or {}
    return (c.get("user") or "Anonymous") != "Anonymous"


def decide(policy: dict, m: dict, state: dict | None, runtime: dict, now: datetime, hold: bool) -> tuple[bool, str, str]:
    """(fold?, code, reason). Order matters: the first rule that says pause wins."""
    if hold:
        return False, "hold", REASONS["hold"]
    if not identity_ok(state):
        return False, "identity", REASONS["identity"]
    win = policy.get("night") or list(NIGHT)
    if in_window(now, win[0], win[1]):
        return False, "night", f"night window {win[0]}–{win[1]} (no fan noise)"
    if policy.get("idle_only"):
        need = float(policy.get("idle_min", 10)) * 60
        if m.get("idle_s") is None or m["idle_s"] < need:
            return False, "user_active", f"{REASONS['user_active']} (folds after {int(need // 60)} min idle)"
    mg = policy.get("mem") or {}
    if m.get("mem_free_pct") is not None and m["mem_free_pct"] < float(mg.get("min_free_pct", 15)):
        return False, "memory", f"{REASONS['memory']}: {m['mem_free_pct']:.0f}% free < {mg.get('min_free_pct', 15)}%"
    if m.get("pressure") not in (None, 1):
        return False, "memory", f"{REASONS['memory']}: macOS memory pressure level {m['pressure']}"
    if mg.get("max_swapin_rate") is not None and (m.get("swapin_rate") or 0) > float(mg["max_swapin_rate"]):
        return False, "memory", f"{REASONS['memory']}: swapping in {m['swapin_rate']:.0f} pages/s"
    busy = m.get("procs_busy")
    if not busy and m.get("llm") and not policy.get("ignore_llm"):
        busy = ("llm", REASONS["llm"])
    if not busy and m.get("gpu_util") is not None and m["gpu_util"] >= float(policy.get("gpu_busy_pct", GPU_BUSY_PCT)):
        busy = ("gpu_busy", f"{REASONS['gpu_busy']} ({m['gpu_util']:.0f}%)")
    if busy:
        return False, busy[0], busy[1]
    if m.get("load") is not None and m["load"] > float(policy.get("load_max", LOAD_MAX)):
        return False, "load", f"{REASONS['load']} (load {m['load']:.2f}/cpu)"
    lb = runtime.get("last_busy_ts") or 0
    if m["ts"] - lb < float(policy.get("cooldown_s", COOLDOWN_S)):
        left = int(float(policy.get("cooldown_s", COOLDOWN_S)) - (m["ts"] - lb))
        return False, runtime.get("last_busy_code") or "cooldown", f"{REASONS['cooldown']} ({left}s left)"
    return True, "", "folding allowed"


BUSY_CODES = ("winrec", "build", "llm", "gpu_busy", "load", "memory", "user_active")


def desired_config(policy: dict) -> dict:
    g = {"cpus": int(policy.get("cpus", 1)), "on_idle": bool(policy.get("idle_only")), "keep_awake": False,
         "beta": False, "on_battery": False}
    if not policy.get("gpu"):
        g.update(cuda=False, hip=False, gpus={})
    return g


def config_patch(state: dict, policy: dict) -> dict | None:
    cur = (((state.get("groups") or {}).get("") or {}).get("config") or {})
    want = desired_config(policy)
    diff = {k: v for k, v in want.items() if cur.get(k) != v and not (k == "gpus" and not cur.get("gpus"))}
    return {"groups": {"": diff}} if diff else None


# ---------------------------------------------------------------- node-side commands

def default_data() -> str:
    if LINUX:
        return "/var/lib/nova-fah"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "nodes", socket.gethostname().split(".")[0])


def load_json(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_json(path: str, obj: dict):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def port_of(policy: dict) -> int:
    return int(policy.get("port", FAH_PORT))


def unit_view(u: dict) -> dict:
    a = u.get("assignment") or {}
    prog = u.get("wu_progress", u.get("progress"))
    try:
        prog = round(float(prog), 4) if prog is not None else None
        if prog is not None and prog > 1.0:
            prog = round(prog / 100.0, 4)
    except (TypeError, ValueError):
        prog = None
    return {"id": str(u.get("id") or "")[:64], "state": str(u.get("state") or "")[:16],
            "project": a.get("project") or u.get("project"), "progress": prog,
            "ppd": int(u.get("ppd") or 0) or None, "eta": str(u.get("eta") or "")[:24] or None,
            "cpus": u.get("cpus"), "gpus": len(u.get("gpus") or []), "paused": u.get("paused"),
            "pause_reason": str(u.get("pause_reason") or "")[:80] or None}


def summarize(state: dict | None) -> dict:
    """The client state minus anything secret."""
    if not state:
        return {"client_up": False}
    c = state.get("config") or {}
    g = (((state.get("groups") or {}).get("") or {}).get("config") or {})
    units = [unit_view(u) for u in state.get("units") or []]
    info = state.get("info") or {}
    return {"client_up": True, "version": info.get("version"), "user": c.get("user"), "team": c.get("team"),
            "passkey_set": bool(c.get("passkey")), "paused": bool(g.get("paused")), "cpus": g.get("cpus"),
            "gpus": len(g.get("gpus") or {}), "on_idle": g.get("on_idle"), "units": units,
            "gpus_detected": len(info.get("gpus") or {}), "account": bool(info.get("account"))}


def cmd_control(a) -> int:
    data = a.data or default_data()
    policy = load_json(os.path.join(data, "policy.json"))
    rpath = os.path.join(data, "controller.json")
    runtime = load_json(rpath)
    hold = os.path.exists(os.path.join(data, "hold"))
    m = measure(policy, runtime)
    try:
        state = ws_session(port_of(policy))
    except Exception as e:  # noqa: BLE001
        state = None
        log(f"client not answering on :{port_of(policy)}: {e}")
    fold, code, reason = decide(policy, m, state, runtime, datetime.now(), hold)
    if code in BUSY_CODES and code != "user_active":
        runtime["last_busy_ts"], runtime["last_busy_code"] = m["ts"], code
    sends = []
    if state is not None:
        patch = config_patch(state, policy)
        if patch:
            sends.append({"cmd": "config", "config": patch})
        paused = bool((((state.get("groups") or {}).get("") or {}).get("config") or {}).get("paused", True))
        if fold and paused:
            sends.append({"cmd": "state", "state": "fold"})
        elif not fold and not paused:
            sends.append({"cmd": "state", "state": "pause"})
        if sends and not a.explain:
            try:
                ws_session(port_of(policy), sends)
            except Exception as e:  # noqa: BLE001
                log(f"send failed: {e}")
    runtime.update(ts=m["ts"], fold=fold, code=code, reason=reason, sent=[s.get("state") or "config" for s in sends],
                   metrics={k: v for k, v in m.items() if not k.startswith("_") and k != "procs_busy"},
                   swapins={"t": m["ts"], "v": m.get("_swapins")}, version=VERSION)
    if not a.explain:
        save_json(rpath, runtime)
    if a.explain or sends:
        log(f"{'FOLD' if fold else 'PAUSE'} [{code or 'ok'}] {reason}; sent {runtime['sent'] or 'nothing'}"
            + (" (explain: nothing sent)" if a.explain else ""))
    return 0


def cmd_status(a) -> int:
    data = a.data or default_data()
    policy = load_json(os.path.join(data, "policy.json"))
    try:
        state = ws_session(port_of(policy))
    except Exception as e:  # noqa: BLE001
        state = None
        err = str(e)[:120]
    out = summarize(state)
    if state is None:
        out["error"] = err
    rt = load_json(os.path.join(data, "controller.json"))
    out.update(node=policy.get("node") or socket.gethostname().split(".")[0], hold=os.path.exists(os.path.join(data, "hold")),
               decision={k: rt.get(k) for k in ("ts", "fold", "code", "reason")}, metrics=rt.get("metrics") or {},
               controller_age_s=round(time.time() - rt["ts"]) if rt.get("ts") else None, script=VERSION)
    print(json.dumps(out))
    return 0


def cmd_apply_identity(a) -> int:
    data = a.data or default_data()
    policy = load_json(os.path.join(data, "policy.json"))
    ident = json.loads(sys.stdin.read() or "{}")
    passkey = str(ident.get("passkey") or "")
    if passkey and not re.fullmatch(r"[0-9a-fA-F]{32}", passkey):
        print("passkey must be 32 hex characters", file=sys.stderr)
        return 2
    cfg = {"user": str(ident.get("user") or "Anonymous")[:64], "team": int(ident.get("team") or 0), "passkey": passkey}
    ws_session(port_of(policy), [{"cmd": "config", "config": cfg}])
    hold = os.path.join(data, "hold")
    if a.hold:
        open(hold, "w").close()
    elif a.release and os.path.exists(hold):
        os.remove(hold)
    st = summarize(ws_session(port_of(policy)))
    ok = st.get("user") == cfg["user"] and st.get("team") == cfg["team"] and st.get("passkey_set") == bool(passkey)
    print(json.dumps({"ok": ok, "user": st.get("user"), "team": st.get("team"), "passkey_set": st.get("passkey_set"),
                      "hold": os.path.exists(hold)}))
    return 0 if ok else 1


def client_running(binp: str, cfg: str) -> bool:
    return any(p["args"].startswith(binp) and cfg in p["args"] for p in proc_table())


MAC_NICE = 19   # 20 makes the client's setpriority() on the core fail with EPERM: the core never runs


def cmd_ensure(a) -> int:
    """SSH-managed Macs (macOS privacy rules refuse launchd jobs on /Volumes/Data there, but an ssh session may):
    start the client if it is not running, detached, background QoS (efficiency cores) and nice 19."""
    data = a.data or default_data()
    policy = load_json(os.path.join(data, "policy.json"))
    if policy.get("external_client"):           # a client someone installed with the official .pkg: leave it be
        print(json.dumps({"ensure": "running" if client_running(policy.get("bin") or "/usr/local/bin/fah-client", "")
                          else "external client not running"}))
        return 0
    binp, cdata = policy.get("bin"), policy.get("client_data") or data
    cfg = os.path.join(cdata, "config.xml")
    if not binp:
        print(json.dumps({"ensure": "no bin in policy"}))
        return 2
    if client_running(binp, cfg):
        print(json.dumps({"ensure": "running"}))
        return 0
    subprocess.Popen(["/usr/sbin/taskpolicy", "-b", "/usr/bin/nice", "-n", str(MAC_NICE), binp, "--config", cfg,
                      "--log-to-screen=false", "--log-color=false"], cwd=cdata, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    time.sleep(2)
    print(json.dumps({"ensure": "started" if client_running(binp, cfg) else "failed"}))
    return 0


def cmd_hold(a, on: bool) -> int:
    data = a.data or default_data()
    p = os.path.join(data, "hold")
    if on:
        open(p, "w").close()
    elif os.path.exists(p):
        os.remove(p)
    # Act now, don't wait for the next tick: hold pauses the client; release runs one control pass,
    # which sends "fold" only if every other rule (night, memory, GPU...) allows it.
    if on:
        try:
            ws_session(port_of(load_json(os.path.join(data, "policy.json"))), [{"cmd": "state", "state": "pause"}])
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            cmd_control(argparse.Namespace(data=data, explain=False))
        except Exception as e:  # noqa: BLE001
            log(f"release: control pass failed: {e}")
    print(json.dumps({"hold": on}))
    return 0


# ---------------------------------------------------------------- Studio side: registry, ssh, PG

def pg():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import nova_dsn
    return nova_dsn.pg_connect("nova_ops")


def registry(only: list | None = None) -> list[dict]:
    with pg() as conn, conn.cursor() as cur:
        cur.execute("SELECT node, hub_node, os, method, client_version, install_path, data_dir, cpus_cap, gpu_enabled, "
                    "policy, installed_at, blocker FROM folding_nodes ORDER BY node")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return [r for r in rows if not only or r["node"] in only]


def is_local(n: dict) -> bool:
    return (n["policy"] or {}).get("local") is True and socket.gethostname().split(".")[0] == n["node"]


def node_python(n: dict) -> str:
    """Mac: /usr/bin/python3 unless the policy names another (the Studio: Homebrew's, which may read /Volumes/Data
    under launchd; the Xcode python is refused there by macOS privacy rules)."""
    return (n["policy"] or {}).get("python") or "/usr/bin/python3"


def script_path(n: dict) -> str:
    return (n["policy"] or {}).get("script") or ("/opt/nova-folding/nova_folding.py" if n["os"] == "linux" else "")


def run_on(n: dict, cmd: str, inp: str | None = None, timeout: int = 60) -> tuple[int, str, str]:
    """Run a shell command on the node (locally on the Studio itself). stdin carries secrets, never argv."""
    if is_local(n):
        args = ["/bin/bash", "-c", cmd]
    else:
        args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", (n["policy"] or {})["ssh"], cmd]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=inp)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def node_cmd(n: dict, sub: str) -> str:
    data = n["data_dir"]
    pre = "sudo -n -u fahclient " if n["os"] == "linux" else ""
    return f"{pre}{node_python(n)} {script_path(n)} {sub} --data '{data}'"


def policy_file(n: dict) -> dict:
    p = dict(n["policy"] or {})
    for k in ("ssh", "local", "script", "home", "uid", "python", "managed"):
        p.pop(k, None)
    p.update(node=n["node"], cpus=n["cpus_cap"] or p.get("cpus", 1), gpu=bool(n["gpu_enabled"]), bin=n["install_path"])
    return p


# ---------------------------------------------------------------- install

MAC_CLIENT_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>net.digitalnoise.nova-fah-client</string>
  <key>ProgramArguments</key><array>
    <string>{bin}</string><string>--config</string><string>{data}/config.xml</string>
    <string>--log-to-screen=false</string><string>--log-color=false</string>
  </array>
  <key>WorkingDirectory</key><string>{data}</string>
  <key>ProcessType</key><string>Background</string>
  <key>Nice</key><integer>{nice}</integer>
  <key>LowPriorityIO</key><true/>
  <key>LowPriorityBackgroundIO</key><true/>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>ExitTimeOut</key><integer>60</integer>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>/dev/null</string>
</dict></plist>
"""

MAC_CONTROL_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>net.digitalnoise.nova-folding-control</string>
  <key>ProgramArguments</key><array>
    <string>{python}</string><string>{script}</string><string>control</string><string>--data</string><string>{data}</string>
  </array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>{home}/Library/Logs/nova-folding-control.log</string>
  <key>StandardErrorPath</key><string>{home}/Library/Logs/nova-folding-control.log</string>
</dict></plist>
"""

CONFIG_XML = """<config>
  <http-addresses v="127.0.0.1:{port}"/>
  <machine-name v="{node}"/>
  <cpus v="{cpus}"/>
  <log-rotate-max v="14"/>
  <log-date v="true"/>
</config>
"""

LINUX_CLIENT_UNIT = """[Unit]
Description=Folding@home client (Nova: lowest priority, paused by nova-folding-control)
After=network-online.target
Wants=network-online.target

[Service]
User=fahclient
Group=fahclient
WorkingDirectory=/var/lib/nova-fah
ExecStart=/opt/fah-client/{ver}/fah-client --config=/var/lib/nova-fah/config.xml --log-to-screen=false --log-color=false
Restart=always
RestartSec=30
Nice=19
CPUSchedulingPolicy=idle
IOSchedulingClass=idle
CPUWeight=1
IOWeight=1
CPUQuota={quota}%
MemoryHigh={mem_high}
MemoryMax={mem_max}
OOMScoreAdjust=900
KillMode=mixed
TimeoutStopSec=60
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/nova-fah
StandardOutput=null

[Install]
WantedBy=multi-user.target
"""

LINUX_CONTROL_UNIT = """[Unit]
Description=Nova folding controller (one decision pass)
After=nova-fah-client.service

[Service]
Type=oneshot
User=fahclient
Group=fahclient
Nice=10
ExecStart=/usr/bin/python3 /opt/nova-folding/nova_folding.py control --data /var/lib/nova-fah
"""

LINUX_CONTROL_TIMER = """[Unit]
Description=Nova folding controller every minute

[Timer]
OnBootSec=90
OnUnitActiveSec=60
AccuracySec=5

[Install]
WantedBy=timers.target
"""


def _stage_dir() -> str:
    return "/Volumes/Data/folding"


def install_mac(n: dict, a) -> str:
    pol = n["policy"] or {}
    data, binp, script = n["data_dir"], n["install_path"], script_path(n)
    home = pol.get("home") or "/Users/kochj"
    uid = pol.get("uid") or 501
    port = int(pol.get("port", FAH_PORT))
    src_bin = os.path.join(_stage_dir(), "bin", n["client_version"], "fah-client")
    managed = pol.get("managed") == "ssh"
    cdata = pol.get("client_data") or data
    files = {
        f"{cdata}/config.xml": CONFIG_XML.format(port=port, node=n["node"], cpus=n["cpus_cap"] or 1),
        f"{data}/policy.json": json.dumps(policy_file(n), indent=1),
        f"{home}/Library/LaunchAgents/net.digitalnoise.nova-fah-client.plist": MAC_CLIENT_PLIST.format(bin=binp, data=data, nice=MAC_NICE),
        f"{home}/Library/LaunchAgents/net.digitalnoise.nova-folding-control.plist":
            MAC_CONTROL_PLIST.format(script=script, data=data, home=home, python=node_python(n)),
    }
    if managed:
        files.pop(f"{home}/Library/LaunchAgents/net.digitalnoise.nova-fah-client.plist")
    steps = [f"mkdir -p '{data}' '{cdata}' '{os.path.dirname(binp)}' '{os.path.dirname(script)}' '{home}/Library/LaunchAgents'"]
    rc, out, err = run_on(n, steps[0])
    if rc:
        return f"mkdir failed: {err.strip()[:200]}"
    # binary + script: copy unless the node already sees the same file (the NFS-shared /Volumes/Data)
    copies = ((src_bin, binp), (os.path.abspath(__file__), script))
    if pol.get("external_client"):
        copies = copies[1:]
    for src, dst in copies:
        rc, out, _ = run_on(n, f"shasum -a 256 '{dst}' 2>/dev/null | cut -d' ' -f1")
        # ponytail: unreadable locally (macOS privacy blocks some callers from the NFS /Volumes/Data)
        # -> trust the node's copy of the shared file; the codesign/--version check below still gates it.
        want = (sh(["shasum", "-a", "256", src]).split() or [out.strip()])[0]
        if out.strip() != want:
            if is_local(n):
                subprocess.run(["cp", src, dst], check=True)
            else:
                p = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", src, f"{pol['ssh']}:{dst}"], capture_output=True, text=True)
                if p.returncode:
                    return f"copy {os.path.basename(dst)} failed: {p.stderr.strip()[:200]}"
    rc, out, err = run_on(n, f"chmod 755 '{binp}' && codesign --verify --strict '{binp}' && '{binp}' --version")
    if rc or n["client_version"] not in out:
        return f"binary check failed: {(err or out).strip()[:200]}"
    for path, body in files.items():
        rc, _, err = run_on(n, f"cat > '{path}.tmp' && mv '{path}.tmp' '{path}'", inp=body)
        if rc:
            return f"write {path} failed: {err.strip()[:200]}"
    if managed:
        run_on(n, "launchctl bootout gui/{0}/net.digitalnoise.nova-fah-client 2>/dev/null; true".format(uid))
        rc, out, err = run_on(n, node_cmd(n, "ensure"))
        if '"started"' not in out and '"running"' not in out:
            return f"ensure failed: {(err or out).strip()[:200]}"
    for label in (("net.digitalnoise.nova-folding-control",) if managed else
                  ("net.digitalnoise.nova-fah-client", "net.digitalnoise.nova-folding-control")):
        run_on(n, f"launchctl bootout gui/{uid}/{label} 2>/dev/null; sleep 1; "
                  f"launchctl bootstrap gui/{uid} '{home}/Library/LaunchAgents/{label}.plist'")
    time.sleep(20)
    rc, out, err = run_on(n, node_cmd(n, "status"))
    try:
        st = json.loads(out)
    except ValueError:
        return f"status failed: {(err or out).strip()[:200]}"
    return "" if st.get("client_up") and st.get("paused") else f"client up={st.get('client_up')} paused={st.get('paused')}"


def install_linux(n: dict, a) -> str:
    ver = n["client_version"]
    src_bin = os.path.join(_stage_dir(), "bin", f"{ver}-linux", "fah-client")
    pol = n["policy"] or {}
    ssh = pol["ssh"]
    cpus = n["cpus_cap"] or 1
    files = {
        "/var/lib/nova-fah/config.xml": CONFIG_XML.format(port=FAH_PORT, node=n["node"], cpus=cpus),
        "/var/lib/nova-fah/policy.json": json.dumps(policy_file(n), indent=1),
        "/etc/systemd/system/nova-fah-client.service": LINUX_CLIENT_UNIT.format(
            ver=ver, quota=cpus * 100, mem_high=pol.get("mem_high", "1G"), mem_max=pol.get("mem_max", "2G")),
        "/etc/systemd/system/nova-folding-control.service": LINUX_CONTROL_UNIT,
        "/etc/systemd/system/nova-folding-control.timer": LINUX_CONTROL_TIMER,
    }
    for src, dst in ((src_bin, "/tmp/nova-fah-client.bin"), (os.path.abspath(__file__), "/tmp/nova_folding.py")):
        p = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", src, f"{ssh}:{dst}"], capture_output=True, text=True)
        if p.returncode:
            return f"copy failed: {p.stderr.strip()[:200]}"
    want = sh(["shasum", "-a", "256", src_bin]).split()[0]
    script = (
        "set -e; sudo -n true; "
        f"[ \"$(sha256sum /tmp/nova-fah-client.bin | cut -d' ' -f1)\" = '{want}' ]; "
        "id fahclient >/dev/null 2>&1 || sudo useradd --system --home-dir /var/lib/nova-fah --shell /usr/sbin/nologin fahclient; "
        f"sudo install -d -m 755 /opt/fah-client/{ver} /opt/nova-folding; "
        "sudo install -d -m 750 -o fahclient -g fahclient /var/lib/nova-fah; "
        f"sudo install -m 755 /tmp/nova-fah-client.bin /opt/fah-client/{ver}/fah-client; "
        "sudo install -m 755 /tmp/nova_folding.py /opt/nova-folding/nova_folding.py; "
        "rm -f /tmp/nova-fah-client.bin /tmp/nova_folding.py; "
        f"/opt/fah-client/{ver}/fah-client --version"
    )
    rc, out, err = run_on(n, script, timeout=120)
    if rc or ver not in out:
        return f"install failed: {(err or out).strip()[-300:]}"
    for path, body in files.items():
        owner = "-o fahclient -g fahclient -m 640" if path.startswith("/var/lib") else "-m 644"
        rc, _, err = run_on(n, f"cat > /tmp/nf.tmp && sudo install {owner} /tmp/nf.tmp '{path}' && rm -f /tmp/nf.tmp", inp=body)
        if rc:
            return f"write {path} failed: {err.strip()[:200]}"
    rc, out, err = run_on(n, "sudo systemctl daemon-reload && sudo systemctl enable --now nova-fah-client.service "
                             "nova-folding-control.timer && sleep 8 && systemctl is-active nova-fah-client", timeout=90)
    if rc:
        return f"systemd failed: {(err or out).strip()[-300:]}"
    rc, out, err = run_on(n, node_cmd(n, "status"))
    try:
        st = json.loads(out)
    except ValueError:
        return f"status failed: {(err or out).strip()[:200]}"
    return "" if st.get("client_up") and st.get("paused") else f"client up={st.get('client_up')} paused={st.get('paused')}"


def cmd_install(a) -> int:
    rc = 0
    for n in registry(a.only):
        if n["method"] == "pending" and not a.force:
            log(f"{n['node']}: skipped ({n['blocker'] or 'pending'})")
            continue
        probe = run_on(n, "true", timeout=20)
        if probe[0] != 0:
            msg = f"unreachable over ssh ({(probe[2] or '').strip()[:120]})"
            log(f"{n['node']}: {msg}")
            set_node(n["node"], blocker=msg)
            rc = 1
            continue
        err = install_mac(n, a) if n["os"] == "macos" else install_linux(n, a)
        if err:
            log(f"{n['node']}: FAILED — {err}")
            set_node(n["node"], blocker=err)
            rc = 1
        else:
            log(f"{n['node']}: installed, client up and paused")
            set_node(n["node"], blocker=None, installed=True)
    return rc


def cmd_deploy(a) -> int:
    for n in registry(a.only):
        if not n["installed_at"]:
            continue
        pol = n["policy"] or {}
        body = json.dumps(policy_file(n), indent=1)
        src = os.path.abspath(__file__)
        if n["os"] == "macos":
            if not is_local(n):
                subprocess.run(["scp", "-q", "-o", "BatchMode=yes", src, f"{pol['ssh']}:{script_path(n)}"], check=False)
            elif os.path.realpath(src) != os.path.realpath(script_path(n)):
                subprocess.run(["cp", src, script_path(n)], check=False)
            rc, _, err = run_on(n, f"cat > '{n['data_dir']}/policy.json'", inp=body)
        else:
            subprocess.run(["scp", "-q", "-o", "BatchMode=yes", src, f"{pol['ssh']}:/tmp/nova_folding.py"], check=False)
            rc, _, err = run_on(n, "sudo install -m 755 /tmp/nova_folding.py /opt/nova-folding/nova_folding.py && "
                                   "rm -f /tmp/nova_folding.py && cat > /tmp/nfp.json && sudo install -o fahclient -g "
                                   "fahclient -m 640 /tmp/nfp.json /var/lib/nova-fah/policy.json && rm -f /tmp/nfp.json",
                                inp=body)
        log(f"{n['node']}: deploy {'ok' if rc == 0 else 'FAILED ' + err.strip()[:120]}")
    return 0


def cmd_drive(a) -> int:
    """Studio, every minute: keep the clients on ssh-managed Macs running (they cannot be launchd jobs there)."""
    from concurrent.futures import ThreadPoolExecutor
    nodes = [n for n in registry(a.only) if n["installed_at"] and (n["policy"] or {}).get("managed") == "ssh"]

    def one(n):
        rc, out, err = run_on(n, node_cmd(n, "ensure"), timeout=40)
        return n["node"], rc, (out or err).strip()[-120:]
    with ThreadPoolExecutor(max_workers=8) as ex:
        for node, rc, msg in ex.map(one, nodes):
            if rc or '"running"' not in msg:
                log(f"{node}: {msg or rc}")
    return 0


def set_node(node: str, blocker=None, installed: bool = False):
    with pg() as conn, conn.cursor() as cur:
        cur.execute("UPDATE folding_nodes SET blocker=%s, updated_at=now()"
                    + (", installed_at=coalesce(installed_at, now())" if installed else "") + " WHERE node=%s",
                    (blocker, node))


# ---------------------------------------------------------------- sample -> PG

def classify(st: dict) -> tuple[str, str, str]:
    """(state, code, reason) for one node's status."""
    if not st.get("client_up"):
        return "offline", "offline", "client not answering" if st.get("reachable", True) else REASONS["offline"]
    d = st.get("decision") or {}
    units = st.get("units") or []
    running = any(u.get("state") in ("RUN", "CORE", "DOWNLOAD", "UPLOAD", "FINISH") and not u.get("paused") for u in units)
    if st.get("paused"):
        code = d.get("code") or ("hold" if st.get("hold") else "")
        return "paused", code, d.get("reason") or "paused"
    return ("folding" if running else "ready"), "", "folding" if running else "waiting for a work unit"


def sample_row(n: dict, st: dict | None, reachable: bool) -> dict:
    st = st or {}
    st["reachable"] = reachable
    if not reachable:
        state, code, reason = ("blocked" if n["method"] == "pending" else "offline"), "offline", REASONS["offline"]
    elif not n["installed_at"]:
        state, code, reason = "not_installed", "blocker" if n["blocker"] else "", n["blocker"] or "not installed"
    else:
        state, code, reason = classify(st)
    u = next(iter(sorted(st.get("units") or [], key=lambda x: -(x.get("progress") or 0))), {})
    m = st.get("metrics") or {}
    ppd = sum(int(x.get("ppd") or 0) for x in st.get("units") or []) or None
    return {"node": n["node"], "reachable": reachable, "client_up": bool(st.get("client_up")), "state": state,
            "code": code or "", "reason": reason, "paused": st.get("paused"), "units": len(st.get("units") or []),
            "unit_id": u.get("id"), "project": u.get("project"), "progress": u.get("progress"), "ppd": ppd,
            "eta": u.get("eta"), "cpus": st.get("cpus"), "gpus": st.get("gpus"), "cpu_load": m.get("load"),
            "gpu_util": m.get("gpu_util"), "mem_free_pct": m.get("mem_free_pct"), "fah_user": st.get("user"),
            "fah_team": st.get("team"), "passkey_set": st.get("passkey_set"),
            "detail": {"hold": st.get("hold"), "controller_age_s": st.get("controller_age_s"), "version": st.get("version"),
                       "units": st.get("units") or [], "idle_s": m.get("idle_s"), "swapin_rate": m.get("swapin_rate"),
                       "pressure": m.get("pressure"), "llm": m.get("llm"), "script": st.get("script"),
                       "error": st.get("error")}}


def poll(n: dict) -> dict:
    if not n["installed_at"] and n["method"] == "pending":
        rc = run_on(n, "true", timeout=15)[0] if (n["policy"] or {}).get("ssh") else 1
        return sample_row(n, None, rc == 0)
    if not n["installed_at"]:
        return sample_row(n, None, True)
    rc, out, err = run_on(n, node_cmd(n, "status"), timeout=40)
    if rc != 0:
        return sample_row(n, None, rc != 255)
    try:
        return sample_row(n, json.loads(out.strip().splitlines()[-1]), True)
    except (ValueError, IndexError):
        return sample_row(n, {"client_up": False, "error": (err or out)[:200]}, True)


def cmd_sample(a) -> int:
    from concurrent.futures import ThreadPoolExecutor
    nodes = registry(a.only)
    with ThreadPoolExecutor(max_workers=12) as ex:
        rows = list(ex.map(poll, nodes))
    cols = list(rows[0].keys()) if rows else []
    with pg() as conn, conn.cursor() as cur:
        for r in rows:
            r = dict(r, detail=json.dumps(r["detail"]))
            cur.execute(f"INSERT INTO folding_samples ({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))})",
                        [r[c] for c in cols])
        cur.execute("DELETE FROM folding_samples WHERE ts < now() - interval '120 days'")
    for r in rows:
        log(f"{r['node']:12s} {r['state']:13s} {r['code'] or '-':11s} {r['reason']}")
    return 0


# ---------------------------------------------------------------- identity

def identity_pg() -> dict:
    with pg() as conn, conn.cursor() as cur:
        cur.execute("SELECT value FROM service_config WHERE service='folding' AND key='identity'")
        r = cur.fetchone()
    return r[0] if r else {}


def cmd_identity(a) -> int:
    if not re.fullmatch(r"[^<>;&'\"]{1,64}", a.user or ""):
        print("donor name: 1-64 characters, none of <>;&'\"", file=sys.stderr)
        return 2
    with pg() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO service_config (service, key, value, updated_by) VALUES ('folding','identity',%s,'nova_folding') "
                    "ON CONFLICT (service, key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by",
                    (json.dumps({"user": a.user, "team": int(a.team)}),))
    print(f"identity stored: {a.user} / team {a.team}")
    return 0


def keychain_passkey() -> str:
    p = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
                       capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def cmd_configure(a) -> int:
    if a.dummy:
        # Test path: a random throwaway passkey and a dummy name, never the Keychain, always held (never folds).
        # Revert with `revert-identity --nodes <same>`.
        if not a.only:
            print("--dummy needs --nodes", file=sys.stderr)
            return 2
        body = json.dumps({"user": "nova-dummy-test", "team": 0, "passkey": os.urandom(16).hex()})
        rc_all = 0
        for n in registry(a.only):
            rc, out, err = run_on(n, node_cmd(n, "apply-identity") + " --hold", inp=body)
            ok = rc == 0 and '"ok": true' in out
            log(f"{n['node']}: dummy {'configured (held)' if ok else 'FAILED'} {out.strip()[-160:] if ok else (err or out).strip()[-160:]}")
            rc_all |= 0 if ok else 1
        return rc_all
    ident = identity_pg()
    if not ident.get("user"):
        print("missing donor name: nova_folding.py identity --user <name> [--team N]", file=sys.stderr)
        return 2
    passkey = keychain_passkey()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", passkey):
        # never print the value: whatever is in the Keychain item is not a passkey
        log("no valid passkey (Keychain folding-at-home/passkey is missing or not 32 hex) — folding without one")
        passkey = ""
    else:
        log("valid passkey found in the Keychain")
    log(f"identity: donor {ident['user']}, team {int(ident.get('team') or 0)}")
    body = json.dumps({"user": ident["user"], "team": int(ident.get("team") or 0), "passkey": passkey})
    rc_all = 0
    for n in registry(a.only):
        if not n["installed_at"]:
            log(f"{n['node']}: not installed ({n['blocker'] or n['method']}) — skipped")
            continue
        rc, out, err = run_on(n, node_cmd(n, "apply-identity") + (" --hold" if a.hold else " --release"), inp=body)
        ok = rc == 0 and '"ok": true' in out
        log(f"{n['node']}: {'configured' if ok else 'FAILED'} {out.strip()[-160:] if ok else (err or out).strip()[-160:]}")
        rc_all |= 0 if ok else 1
    if not a.hold:
        log("released: each node starts folding on its next controller pass when its rules allow it")
    return rc_all


def cmd_revert_identity(a) -> int:
    body = json.dumps({"user": "Anonymous", "team": 0, "passkey": ""})
    for n in registry(a.only):
        if n["installed_at"]:
            rc, out, err = run_on(n, node_cmd(n, "apply-identity") + " --hold", inp=body)
            log(f"{n['node']}: {out.strip() or err.strip()[:160]}")
    return 0


def cmd_hold_all(a, on: bool) -> int:
    for n in registry(a.only):
        if n["installed_at"]:
            rc, out, err = run_on(n, node_cmd(n, "hold" if on else "release"))
            log(f"{n['node']}: {out.strip() or err.strip()[:160]}")
    return 0


# ---------------------------------------------------------------- public stats + weekly post

def fetch_json(url: str) -> dict:
    import urllib.parse
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "nova-folding/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def cmd_stats(a) -> int:
    import urllib.parse
    ident = identity_pg()
    if not ident.get("user"):
        log("no identity yet — nothing to fetch")
        return 0
    today = datetime.now().date()
    rows = []
    try:
        d = fetch_json(f"{STATS_API}/user/{urllib.parse.quote(ident['user'])}")
        rows.append(("donor", d.get("name") or ident["user"], int(ident.get("team") or 0), d.get("score"), d.get("wus"), d.get("rank"), d))
    except Exception as e:  # noqa: BLE001  (a brand-new donor is not in the stats DB for a day or so)
        log(f"donor stats: {e}")
    if int(ident.get("team") or 0):
        try:
            t = fetch_json(f"{STATS_API}/team/{int(ident['team'])}")
            rows.append(("team", t.get("name"), int(ident["team"]), t.get("score"), t.get("wus"), t.get("rank"), t))
        except Exception as e:  # noqa: BLE001
            log(f"team stats: {e}")
    with pg() as conn, conn.cursor() as cur:
        for kind, name, team, score, wus, rank, raw in rows:
            cur.execute("INSERT INTO folding_stats (day, kind, name, team_id, score, wus, rank, raw) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (day, kind) DO UPDATE SET name=EXCLUDED.name, team_id=EXCLUDED.team_id, score=EXCLUDED.score, "
                        "wus=EXCLUDED.wus, rank=EXCLUDED.rank, raw=EXCLUDED.raw, fetched_at=now()",
                        (today, kind, name, team, score, wus, rank, json.dumps(raw)))
    log(f"stats: {len(rows)} rows for {today}")
    return 0


def weekly_text(cur) -> str:
    ident = identity_pg()
    cur.execute("SELECT node, state, code, reason FROM folding_latest ORDER BY node")
    latest = cur.fetchall()
    folding = [n for n, s, _, _ in latest if s in ("folding", "ready")]
    paused = [(n, r) for n, s, _, r in latest if s == "paused"]
    other = [(n, s) for n, s, _, _ in latest if s not in ("folding", "ready", "paused")]
    node_line = f"{len(folding)} folding, {len(paused)} paused" + (f", {len(other)} offline/not installed" if other else "")
    if not ident.get("user"):
        return (f"Folding@home: identity pending (donor name, team, passkey from Little Mister). "
                f"Nodes: {node_line}. Clients are installed and paused until then.")
    cur.execute("SELECT day, score, wus, rank, name FROM folding_stats WHERE kind=%s ORDER BY day DESC LIMIT 8",
                ("team" if int(ident.get("team") or 0) else "donor",))
    hist = cur.fetchall()
    if not hist:
        return f"Folding@home ({ident['user']}): no public stats yet. Nodes: {node_line}."
    day, score, wus, rank, name = hist[0]
    old = next((h for h in hist[1:] if (day - h[0]).days >= 7), hist[-1])
    pts, wk = (score or 0) - (old[1] or 0), (wus or 0) - (old[2] or 0)
    label = f"Team {name}" if int(ident.get("team") or 0) else ident["user"]
    return f"{label}: {pts:,} points, rank {rank or '?'}, {wk:,} work units this week. Nodes: {node_line}."


def cmd_weekly(a) -> int:
    with pg() as conn, conn.cursor() as cur:
        text = weekly_text(cur)
    if a.dry_run:
        print(text)
        return 0
    p = subprocess.run(["bash", os.path.expanduser("~/.openclaw/scripts/nova_slack_post.sh"), text, SLACK_CHANNEL],
                       capture_output=True, text=True, timeout=60)
    log(f"weekly post: {p.stdout.strip() or p.stderr.strip()[:200]}")
    return p.returncode


# ---------------------------------------------------------------- selftest

def selftest() -> int:
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + name)
        ok = ok and bool(cond)

    f = ws_frame(b"hi", mask=b"\x00\x00\x00\x00")
    check("ws frame header", f[:2] == b"\x81\x82" and f[-2:] == b"hi")
    check("ws frame 126", ws_frame(b"x" * 300, mask=b"\0\0\0\0")[1] == 0x80 | 126)
    d = datetime(2026, 12, 1, 22, 0)
    check("night 22:00", in_window(d))
    check("night 03:59", in_window(d.replace(hour=3, minute=59)))
    check("day 04:00", not in_window(d.replace(hour=4, minute=0)))
    check("day 21:29", not in_window(d.replace(hour=21, minute=29)))
    ident = {"config": {"user": "Nova", "passkey": "a" * 32}}
    check("no passkey still armed", identity_ok({"config": {"user": "kochj23", "passkey": ""}}))
    anon = {"config": {"user": "Anonymous", "passkey": ""}}
    m = {"ts": 1e9, "load": 0.1, "gpu_util": 5.0, "mem_free_pct": 60.0, "idle_s": 3600, "llm": False, "procs_busy": None}
    noon = d.replace(hour=12)
    check("identity gate", decide({}, m, anon, {}, noon, False)[1] == "identity")
    check("hold gate", decide({}, m, ident, {}, noon, True)[1] == "hold")
    check("folds at noon", decide({}, m, ident, {}, noon, False)[0])
    check("night pauses", decide({}, m, ident, {}, d, False)[1] == "night")
    check("winrec pauses", decide({}, dict(m, procs_busy=("winrec", "x")), ident, {}, noon, False)[1] == "winrec")
    check("llm pauses", decide({}, dict(m, llm=True), ident, {}, noon, False)[1] == "llm")
    check("mac nice 19", "<integer>19</integer>" in MAC_CLIENT_PLIST.format(bin="b", data="d", nice=MAC_NICE))
    import tempfile
    calls = []
    _orig = globals()["cmd_control"]
    globals()["cmd_control"] = lambda x: calls.append(x.data) or 0
    try:
        with tempfile.TemporaryDirectory() as td:
            open(os.path.join(td, "hold"), "w").close()
            cmd_hold(argparse.Namespace(data=td), False)
            check("release runs a control pass", calls == [td] and not os.path.exists(os.path.join(td, "hold")))
    finally:
        globals()["cmd_control"] = _orig
    check("ignore_llm folds", decide({"ignore_llm": True}, dict(m, llm=True), ident, {}, noon, False)[0])
    check("gpu pauses", decide({}, dict(m, gpu_util=80.0), ident, {}, noon, False)[1] == "gpu_busy")
    check("cooldown", decide({}, m, ident, {"last_busy_ts": 1e9 - 60, "last_busy_code": "llm"}, noon, False)[1] == "llm")
    check("cooldown over", decide({}, m, ident, {"last_busy_ts": 1e9 - 600}, noon, False)[0])
    check("idle-only active", decide({"idle_only": True}, dict(m, idle_s=30), ident, {}, noon, False)[1] == "user_active")
    check("idle-only idle", decide({"idle_only": True, "idle_min": 10}, m, ident, {}, noon, False)[0])
    check("mem guard", decide({"mem": {"min_free_pct": 40}}, dict(m, mem_free_pct=30.0), ident, {}, noon, False)[1] == "memory")
    check("swap guard", decide({"mem": {"max_swapin_rate": 50}}, dict(m, swapin_rate=400.0), ident, {}, noon, False)[1] == "memory")
    check("pressure", decide({}, dict(m, pressure=2), ident, {}, noon, False)[1] == "memory")
    check("load", decide({}, dict(m, load=0.95), ident, {}, noon, False)[1] == "load")
    st = {"config": {"user": "X", "team": 1, "passkey": "a" * 32}, "groups": {"": {"config": {"paused": True, "cpus": 2}}},
          "units": [{"id": "u1", "state": "RUN", "wu_progress": 0.5, "ppd": 1000, "assignment": {"project": 18201}}]}
    s = summarize(st)
    check("summarize hides passkey", "a" * 32 not in json.dumps(s) and s["passkey_set"])
    check("unit view", s["units"][0]["project"] == 18201 and s["units"][0]["progress"] == 0.5)
    check("config patch", config_patch(st, {"cpus": 4})["groups"][""]["cpus"] == 4)
    check("busy procs build", busy_from_procs([{"comm": "xcodebuild", "args": "xcodebuild", "pcpu": 1}])[0] == "build")
    check("busy procs winrec", busy_from_procs([{"comm": "winrec", "args": "/x/winrec 1 out.mov 30", "pcpu": 1}])[0] == "winrec")
    check("busy procs idle", busy_from_procs([{"comm": "zsh", "args": "zsh", "pcpu": 1}]) is None)
    check("classify paused", classify({"client_up": True, "paused": True, "decision": {"code": "night", "reason": "n"}})[1] == "night")
    check("classify folding", classify({"client_up": True, "paused": False, "units": [{"state": "RUN"}]})[0] == "folding")
    print("SELFTEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", default="status")
    ap.add_argument("--data")
    ap.add_argument("--nodes", help="comma-separated node names")
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--hold", action="store_true")
    ap.add_argument("--release", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--dummy", action="store_true", help="configure: throwaway identity, held, no Keychain")
    ap.add_argument("--user")
    ap.add_argument("--team", default="0")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    a.only = [x.strip() for x in a.nodes.split(",")] if a.nodes else None
    if a.selftest or a.cmd == "selftest":
        return selftest()
    table = {"control": cmd_control, "status": cmd_status, "apply-identity": cmd_apply_identity,
             "ensure": cmd_ensure, "drive": cmd_drive,
             "hold": lambda x: cmd_hold(x, True), "release": lambda x: cmd_hold(x, False),
             "install": cmd_install, "deploy": cmd_deploy, "sample": cmd_sample, "configure": cmd_configure,
             "identity": cmd_identity, "revert-identity": cmd_revert_identity,
             "hold-all": lambda x: cmd_hold_all(x, True), "release-all": lambda x: cmd_hold_all(x, False),
             "stats": cmd_stats, "weekly": cmd_weekly}
    if a.cmd not in table:
        ap.error(f"unknown command {a.cmd}")
    return table[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
