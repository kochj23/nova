#!/opt/homebrew/bin/python3
"""
nova_component_metrics.py — Nova-MIB external collector ("Nova watches Nova").

SNMP-style per-component vital stats for every Nova software component, polled
EXTERNALLY (non-invasive — no code injected into the live daemons). Each cycle
this probes every Nova component and records standard vitals to
telemetry.nova_components, the "SNMP device table for Nova herself".

Vitals per component:
  up               1/0   — HTTP health_url or TCP connect to host:port
  rss_mb           real  — process resident memory (psutil, matched by script/port)
  cpu_pct          real  — process CPU% (psutil)
  uptime_s         bigint— from /health uptime_s field if exposed, else proc create_time
  last_write_age_s real  — freshness of the component's newest output row (silent-failure detector)
  healthy          1/0   — up AND (no fresh-data SLA OR data is fresh) AND (no real request OR it answered)
  note             text  — short status string

Usage:
  nova_component_metrics.py --once     run one cycle and exit (prints summary)
  nova_component_metrics.py            run one cycle (default; suitable for scheduler)

Address by the scheduler every 1m. Safe to run unattended.

2026-12-21 — "up" is not "working". Three components answered their health checks for days while doing
nothing (an MLX server with a dead generation thread, a Bluetooth monitor scanning 0 devices, a HomeKit
bridge with 1 of 64 accessories reachable). Each component now carries the smallest REAL check:
  real        one real request through the work path, made here (memory server: a recall)
  write_sql   where a table already shows the truth, the age of the newest GOOD row (LLM backends: the last
              one-token completion nova_llm_ping got back; HomeKit: the last poll with enough accessories
              reachable; Bluetooth: the last BLE device this observer saw; scheduler: the last time the
              off-box watchdog saw the Studio's scheduler start a run)
A component unhealthy for ALERT_AFTER cycles is reported through nova_notify (the one alert path).

Written by Jordan Koch / Nova.
"""

import nova_dsn as _nova_dsn  # noqa: E402
import sys
import os
import socket
import time
import json
import argparse
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path

try:
    import psutil  # noqa
    HAVE_PSUTIL = True
except Exception:
    HAVE_PSUTIL = False

try:
    import requests  # noqa
    HAVE_REQUESTS = True
except Exception:
    HAVE_REQUESTS = False

import psycopg2

# ── Config ──────────────────────────────────────────────────────────────────

DB_DSN = _nova_dsn.pg_url("nova_ops")
STUDIO = "192.168.1.6"      # where most components run
CORE = "192.168.1.2"        # nova-core: gateway, primary Postgres, pgbouncer, SNMP poller
HOSTNAME = socket.gethostname()


LOCAL_IPS = {"127.0.0.1", "localhost", "::1"}
_local_cache = {}


def is_local_ip(ip):
    """True when ip belongs to the host running this script (a socket can bind to it). The
    collector was written to run on the Studio and probed 127.0.0.1; since its task moved to
    nova-core's scheduler (2026-10) that meant nova-core, so every Studio component read DOWN.
    Components now name their real host and "local" is decided here."""
    if ip in LOCAL_IPS:
        return True
    if ip not in _local_cache:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.bind((ip, 0))
            _local_cache[ip] = True
        except OSError:
            _local_cache[ip] = False
    return _local_cache[ip]
PROBE_TIMEOUT = 4.0
REAL_TIMEOUT = 8.0          # a real request does real work; still far inside the 1-minute cycle
REAL_BUCKET_S = 300         # the real query changes every 5 min: a cached reply in between costs nothing
ALERT_AFTER = 3             # consecutive unhealthy cycles (1/min) before a notification
REALERT_EVERY = 15          # then every 15th cycle: the notifier folds repeats, the incident stays open

LOG_PATH = str(Path.home()) + "/.openclaw/logs/component_metrics.log"
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
logging.basicConfig(
    filename=LOG_PATH, level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("component_metrics")

# ── Component inventory ──────────────────────────────────────────────────────
# Each component:
#   name        : logical component id (matches the dashboard rows)
#   host, port  : where to probe for "up"
#   health_path : optional HTTP health path; if None, fall back to TCP connect
#   uptime_field: JSON key in health body that exposes uptime seconds (optional)
#   proc        : substring to match against process cmdline for RSS/CPU (local only)
#   node        : for a process-only component (no host/port), the host it runs on. Seen from
#                 another host its process table is out of reach, so up = "data within SLA".
#   registry    : (node_name, service_name) in service_registry, for a component that listens
#                 on loopback only: used when the direct probe from another host fails.
#   write_sql   : SQL returning seconds-since-newest-row for silent-failure detect (optional)
#   stale_sla_s : if last_write_age_s exceeds this, component is "stale"/unhealthy
#   real        : (path, json_key, min_count) — one real request; unhealthy ("DEAF") when the reply
#                 carries fewer than min_count items under json_key. {bucket} in the path changes
#                 every REAL_BUCKET_S so the answer cannot come from a cache for ever.
#
# Component list is seeded from service_registry + the launchd net.digitalnoise.*
# / com.nova.* services. write_sql / proc / stale_sla are layered on by hand for
# the components that have a known output table or a known local process.



def _llm_up_sql(kind, node):
    """Seconds since nova_llm_ping last got a real one-token completion back from this backend."""
    return ("SELECT EXTRACT(EPOCH FROM (now()-max(checked_at))) FROM health_checks "
            f"WHERE checked_by='nova_llm_ping' AND service_name='llm:{kind}' AND node_name='{node}' "
            "AND status='up' AND checked_at > now() - interval '1 day'")


LLM_STALE_S = 900   # nova_llm_ping runs every 5 min: three missed completions

COMPONENTS = [
    # ── Core brain (priority services, all expose HTTP health) ──
    {"name": "gateway", "host": CORE, "port": 18792, "health_path": "/health",
     "uptime_field": "uptime_s", "proc": "nova_gateway",
     # inference_latency only gets rows on actual inference; track age informationally
     # (no SLA -> a long idle gap is not a "silent failure", just low traffic)
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(timestamp))) FROM inference_latency"},
    {"name": "memory_server", "host": STUDIO, "port": 18790, "health_path": "/health",
     "proc": "memory_server",
     "real": ("/recall?q=health+check+{bucket}&n=1&tier=fast", "memories", 1)},
    # 2026-12-21: max(started_at) over ALL of scheduler_runs stayed under 3 s for the whole 42-hour Studio
    # scheduler outage, because nova-core's scheduler writes the same table (docs/postmortems). The truth is
    # the row nova_scheduler_silent.py (systemd timer on nova-core) writes for the Studio's own task set.
    {"name": "scheduler", "host": STUDIO, "port": 37460, "health_path": "/status",
     "uptime_field": "uptime_s", "proc": "nova_scheduler.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(checked_at))) FROM health_checks "
                  "WHERE checked_by='nova_scheduler_silent' AND node_name='mac-studio' AND status='up' "
                  "AND checked_at > now() - interval '1 day'",
     "stale_sla_s": 600},
    {"name": "big_brother", "host": STUDIO, "port": 37461, "health_path": "/bb/status",
     "uptime_field": "uptime_s", "proc": "nova_big_brother.py"},

    # ── Inference backends ──
    # /api/version and /v1/models answer from a server that can no longer generate; the completion is
    # nova_llm_ping's (every 5 min, all nodes), so these read its result instead of generating twice. The MLX
    # servers on the mac-mini and nova-core9 are not components here: nova_llm_ping reports them itself.
    {"name": "ollama", "host": STUDIO, "port": 11434, "health_path": "/api/version",
     "proc": "Ollama.app/Contents/Resources/ollama serve",
     "write_sql": _llm_up_sql("ollama", "nova-core8/.6"), "stale_sla_s": LLM_STALE_S},
    {"name": "llama_server", "host": STUDIO, "port": 11435, "health_path": "/v1/models",   # back 2026-12-18
     "proc": "llama-server",
     "write_sql": _llm_up_sql("llamacpp", "nova-core8/.6"), "stale_sla_s": LLM_STALE_S},
    {"name": "mlx_server", "host": STUDIO, "port": 5050, "health_path": "/v1/models",
     "proc": "mlx",
     "write_sql": _llm_up_sql("mlx", "nova-core8/.6"), "stale_sla_s": LLM_STALE_S},

    # ── Pollers / monitors with known output tables (silent-failure detection) ──
    {"name": "snmp_poller", "host": CORE, "port": 37463, "health_path": "/health",   # 2026-10-03: runs on nova-core (systemd), not .6
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(timestamp))) FROM snmp_metrics",
     "stale_sla_s": 600},
    {"name": "weather_receiver", "host": STUDIO, "port": 8087, "health_path": None,
     "proc": "nova_weather_receiver.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.weather",
     "stale_sla_s": 900},
    {"name": "unifi_poller", "node": STUDIO, "proc": "nova_unifi_poller.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.unifi_metrics",
     "stale_sla_s": 900},
    {"name": "energy_poller", "node": STUDIO, "proc": "nova_energy_poller.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.energy",
     "stale_sla_s": 900},
    {"name": "climate_poller", "node": STUDIO, "proc": "nova_climate_poller.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.climate",
     "stale_sla_s": 1800},
    {"name": "av_poller", "node": STUDIO, "proc": "nova_av_poller.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.av_state",
     "stale_sla_s": 1800},
    # 2026-12-21: max(ts) over the whole table stayed fresh for the three days (12-15..12-18) the Studio's
    # monitor scanned 0 BLE devices: other observers write here too, and the monitor went on writing its
    # system_profiler (classic Bluetooth) rows. The truth is the newest BLE row from THIS observer.
    # 2026-12-30 (Jordan): the Studio is dropped as a BLE observer. Its CoreBluetooth scan goes deaf with no
    # error (10-29, 12-15..18, 12-27, 12-29; restarting the monitor and bluetoothd does not bring it back) and
    # nova-core2/3/5 cover BLE. Health here is now its paired/classic (system_profiler) rows only.
    {"name": "ble_monitor", "node": STUDIO, "proc": "nova_ble_monitor.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.bluetooth "
                  "WHERE observer='mac-studio' AND device_type <> 'ble_device' AND ts > now() - interval '1 day'",
     "stale_sla_s": 900},
    {"name": "ha_poller", "node": STUDIO, "proc": "nova_ha_poller.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.ha_sensors",
     "stale_sla_s": 900},
    {"name": "presence_engine", "host": STUDIO, "port": 37465, "health_path": "/occupancy",
     "proc": "nova_presence_engine.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(ts))) FROM telemetry.presence",
     "stale_sla_s": 900},
    {"name": "mesh_agent", "node": STUDIO, "proc": "nova_mesh_agent.py",
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(last_heartbeat))) FROM node_status",
     "stale_sla_s": 600},

    # ── Endpoint / network monitors (HTTP health) ──
    {"name": "endpoint_monitor", "host": STUDIO, "port": 37469, "health_path": "/health",
     "proc": "nova_endpoint_monitor.py"},
    {"name": "syslog", "host": STUDIO, "port": 37462, "health_path": "/health",
     "proc": "nova_syslog"},

    # ── Web / control surfaces ──
    # The bridge answered HTTP with 1 of 64 accessories reachable. nova_homekit_outlets.py (Studio, every
    # 5 min, already reads /api/accessories) records 'up' only when enough of them are reachable.
    {"name": "novahomekit", "host": STUDIO, "port": 37433, "health_path": "/api/status",
     "proc": "homekit", "registry": ("mac-studio", "novahomekit"),   # listens on loopback only
     "write_sql": "SELECT EXTRACT(EPOCH FROM (now()-max(checked_at))) FROM health_checks "
                  "WHERE checked_by='nova_homekit_outlets' AND service_name='novahomekit_accessories' "
                  "AND status='up' AND checked_at > now() - interval '1 day'",
     "stale_sla_s": 900},
    {"name": "capacity", "host": STUDIO, "port": 37468, "health_path": None,
     "proc": "nova_capacity.py"},

    # ── Data stores ──
    {"name": "postgresql", "host": CORE, "port": 5432, "health_path": None,
     "proc": "postgres"},
    {"name": "redis", "host": STUDIO, "port": 6379, "health_path": None,
     "proc": "redis-server"},
    {"name": "pgbouncer", "node": CORE, "proc": "pgbouncer"},
]

# ── Probes ───────────────────────────────────────────────────────────────────


def http_probe(host, port, path, uptime_field):
    """Return (up, uptime_s_or_None) via HTTP health endpoint."""
    url = f"http://{host}:{port}{path}"
    try:
        if HAVE_REQUESTS:
            r = requests.get(url, timeout=PROBE_TIMEOUT)
            ok = r.status_code < 500
            body = r.text
        else:
            import urllib.request
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as resp:
                ok = resp.status < 500
                body = resp.read().decode("utf-8", "replace")
        uptime = None
        if ok and uptime_field:
            try:
                uptime = int(float(json.loads(body).get(uptime_field)))
            except Exception:
                uptime = None
        return (1 if ok else 0), uptime
    except Exception:
        return 0, None


def real_probe(host, port, path, key):
    """One real request through the component's work path. Returns the number of items the JSON reply
    carries under `key` (a list's length, or the number itself), or None when it did not answer."""
    import urllib.request
    url = f"http://{host}:{port}{path.format(bucket=int(time.time() // REAL_BUCKET_S))}"
    try:
        with urllib.request.urlopen(url, timeout=REAL_TIMEOUT) as resp:
            v = json.loads(resp.read()).get(key)
        return len(v) if isinstance(v, list) else int(v)
    except Exception as e:
        log.warning("real_probe %s:%s%s failed: %s", host, port, path.split("?")[0], e)
        return None


def tcp_probe(host, port):
    """Return 1 if a TCP connect succeeds, else 0."""
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT):
            return 1
    except Exception:
        return 0


def snapshot_processes():
    """Snapshot the local process list ONCE per cycle as a list of (proc, cmd, name).

    Perf: find_process() used to run a fresh psutil.process_iter() for every
    component (~26 full process-table scans per cycle). Building the list once and
    matching substrings against it removes that redundant work while keeping the
    exact same match semantics. Returns None on any failure so find_process() can
    reproduce the old "psutil errored -> no match" behavior (never falls back to ps
    when HAVE_PSUTIL is True).

    Tradeoff: the process table is captured once at cycle start rather than at each
    per-component probe, so a process that appears/exits mid-cycle is seen
    consistently across all components. Negligible for a 1-minute external poller.
    """
    if not HAVE_PSUTIL:
        return None
    try:
        procs = []
        for p in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                nm = p.info.get("name") or ""
                procs.append((p, cmd, nm))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return procs
    except Exception:
        return None


def find_process(match, snapshot=None):
    """Return (rss_mb, cpu_pct, create_time) for the matching local process, else (None,None,None).

    `snapshot` is the per-cycle process list from snapshot_processes(); passing None
    is equivalent to an empty scan under psutil (no match).
    """
    if not match:
        return None, None, None
    if HAVE_PSUTIL:
        try:
            best = None
            for p, cmd, nm in (snapshot or []):
                if match in cmd or match in nm:
                    # prefer the longest cmdline match (the real daemon, not a wrapper)
                    if best is None or len(cmd) > best[1]:
                        best = (p, len(cmd))
            if best is None:
                return None, None, None
            p = best[0]
            try:
                p.cpu_percent(None)
                time.sleep(0.25)
                cpu = p.cpu_percent(None)
                rss = p.memory_info().rss / (1024 * 1024)
                ct = p.create_time()
                return round(rss, 1), round(cpu, 1), ct
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return None, None, None
        except Exception:
            return None, None, None
    # ── ps fallback ──
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid,rss,pcpu,etimes,command"],
            capture_output=True, text=True, timeout=8,
        ).stdout
        for line in out.splitlines()[1:]:
            if match in line:
                parts = line.split(None, 4)
                if len(parts) >= 5 and "ps -axo" not in parts[4]:
                    rss = int(parts[1]) / 1024.0
                    cpu = float(parts[2])
                    etimes = int(parts[3])
                    return round(rss, 1), round(cpu, 1), time.time() - etimes
    except Exception:
        pass
    return None, None, None


def write_age(conn, sql):
    """Return seconds since the newest output row, or None."""
    if not sql:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
            conn.commit()
            if row and row[0] is not None:
                return round(float(row[0]), 1)
            return None  # table empty / no rows -> treat as unknown
    except Exception as e:
        conn.rollback()
        log.warning("write_age failed for SQL %r: %s", sql[:60], e)
        return None


def registry_up(conn, node, service):
    """True when the node's own health checker reported the service up in the last 3 minutes."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM service_registry WHERE node_name=%s AND service_name=%s "
                        "AND status='up' AND last_heartbeat > now() - interval '3 minutes'", (node, service))
            row = cur.fetchone()
            conn.commit()
            return bool(row)
    except Exception as e:
        conn.rollback()
        log.warning("registry_up failed for %s/%s: %s", node, service, e)
        return False


# ── Collection ───────────────────────────────────────────────────────────────


def collect(conn):
    now = datetime.now(timezone.utc)
    rows = []
    # Snapshot the process table ONCE per cycle (instead of one process_iter per
    # component) — see snapshot_processes() for match-semantics/tradeoff notes.
    proc_snapshot = snapshot_processes()
    for c in COMPONENTS:
        name = c["name"]
        host = c.get("host")
        port = c.get("port")
        health_path = c.get("health_path")
        notes = []
        up, uptime = 0, None

        if host and port is not None:
            if health_path is not None:
                up, uptime = http_probe(host, port, health_path, c.get("uptime_field"))
                if up == 0:  # health endpoint failed; still try a raw TCP connect
                    tcp = tcp_probe(host, port)
                    if tcp:
                        up = 1
                        notes.append("tcp-only (health failed)")
            else:
                up = tcp_probe(host, port)
        # process-only components (no host/port): up is inferred from process presence below

        # RSS / CPU / uptime from local process
        rss = cpu = None
        home = host or c.get("node")
        is_local = home is None or is_local_ip(home)
        lwa = write_age(conn, c.get("write_sql"))
        sla = c.get("stale_sla_s")
        if not is_local:
            if host is None or port is None:
                up = 1 if (lwa is not None and sla is not None and lwa <= sla) else 0
                notes.append(f"on {home}: up judged by data freshness")
            elif up == 0 and c.get("registry") and registry_up(conn, *c["registry"]):
                up = 1
                notes.append("loopback-only: up per service_registry")
        if is_local:
            rss, cpu, ct = find_process(c.get("proc"), proc_snapshot)
            if uptime is None and ct:
                uptime = int(time.time() - ct)
            if (host is None or port is None):
                # process-only component: up == process exists
                up = 1 if rss is not None else 0
            elif up == 0 and rss is not None:
                notes.append("proc alive, port down")

        # healthy: up AND (no data SLA OR data is fresh within SLA)
        healthy = 0
        if up == 1:
            if sla is None:
                healthy = 1
            elif lwa is not None and lwa <= sla:
                healthy = 1
            elif lwa is None:
                # poller has an output-table SLA but the table is EMPTY -> it is
                # running yet has never produced data: a silent failure (#510 case).
                healthy = 0
                notes.append("STALE: up but output table empty (no data ever written, or no good row in the last day)")
            else:
                healthy = 0
                notes.append(f"STALE: last write {int(lwa)}s > {sla}s SLA")

        # real request: only worth asking a component that claims to be up
        if up == 1 and c.get("real") and host and port is not None:
            path, key, need = c["real"]
            got = real_probe(host, port, path, key)
            if got is None or got < need:
                healthy = 0
                notes.append(f"DEAF: up, but {path.split('?')[0]} returned "
                             f"{'no answer' if got is None else got} (need {need})")

        rows.append((
            now, name, HOSTNAME, up,
            rss, cpu, uptime, lwa, healthy,
            "; ".join(notes) if notes else None,
        ))

    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO telemetry.nova_components
               (ts, component, instance, up, rss_mb, cpu_pct, uptime_s,
                last_write_age_s, healthy, note)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            rows,
        )
        conn.commit()
    return rows


def alert_unhealthy(conn, rows, notify=None):
    """Report components that stay unhealthy through the one alert path (nova_notify -> notifier -> triage ->
    incident). Until 2026-12-21 this table fed dashboards only: the scheduler row read unhealthy for eleven
    weeks and nobody was told. Fires on the ALERT_AFTER-th consecutive unhealthy cycle and every
    REALERT_EVERY-th after it, under one dedup key per component. Never raises. Returns the names reported."""
    told = []
    try:
        if notify is None:
            from nova_notify import notify
        for r in rows:
            name, healthy, note = r[1], r[8], r[9]
            if healthy == 1:
                continue
            with conn.cursor() as cur:   # this cycle's row is already written: count the unbroken run
                cur.execute(
                    """SELECT count(*) FROM telemetry.nova_components
                       WHERE component=%s AND instance=%s AND ts > now() - interval '1 day'
                         AND ts > COALESCE((SELECT max(ts) FROM telemetry.nova_components
                                            WHERE component=%s AND instance=%s AND healthy=1
                                              AND ts > now() - interval '1 day'), '-infinity')""",
                    (name, HOSTNAME, name, HOSTNAME))
                n = int(cur.fetchone()[0] or 0)
                conn.commit()
            if n == ALERT_AFTER or (n > ALERT_AFTER and n % REALERT_EVERY == 0):
                notify(f"Component unhealthy: {name}",
                       body=f"{note or ('down' if r[3] == 0 else 'unhealthy')} — {n} checks in a row (1/min).",
                       level="warning", category="fleet", source="nova_component_metrics",
                       dedup_key=f"component-unhealthy:{name}")
                told.append(name)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("alert_unhealthy failed: %s", e)
    return told


def main():
    ap = argparse.ArgumentParser(description="Nova-MIB component metrics collector")
    ap.add_argument("--once", action="store_true", help="run one cycle and print a summary")
    args = ap.parse_args()

    conn = psycopg2.connect(DB_DSN)
    try:
        rows = collect(conn)
        alert_unhealthy(conn, rows)
    finally:
        conn.close()

    up_n = sum(1 for r in rows if r[3] == 1)
    stale = [r for r in rows if r[8] == 0 and r[3] == 1]
    log.info("cycle: %d components, %d up, %d silently-stale", len(rows), up_n, len(stale))

    if args.once:
        print(f"Nova-MIB cycle @ {rows[0][0].isoformat()}  "
              f"({len(rows)} components, {up_n} up, {len(stale)} silently-stale)\n")
        hdr = f"{'component':<18}{'up':>3}{'rss_mb':>9}{'cpu%':>7}{'uptime_s':>10}{'wr_age_s':>10}{'ok':>4}  note"
        print(hdr)
        print("-" * len(hdr))
        for r in rows:
            _, name, _, up, rss, cpu, upt, lwa, ok, note = r
            print(f"{name:<18}{up:>3}"
                  f"{(f'{rss:.1f}' if rss is not None else '-'):>9}"
                  f"{(f'{cpu:.1f}' if cpu is not None else '-'):>7}"
                  f"{(str(upt) if upt is not None else '-'):>10}"
                  f"{(f'{lwa:.0f}' if lwa is not None else '-'):>10}"
                  f"{ok:>4}  {note or ''}")
        if stale:
            print("\n*** SILENTLY-STALE (up but not writing data within SLA) ***")
            for r in stale:
                print(f"  - {r[1]}: {r[9]}")


if __name__ == "__main__":
    main()
