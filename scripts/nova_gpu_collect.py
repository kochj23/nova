#!/usr/bin/env python3
"""
nova_gpu_collect.py — store each node's GPU state in nova_ops for Grafana (dashboard uid nova-gpu).

Every node runs `gputop serve` (github.com/kochj23/GPUTop) on 127.0.0.1:9400: a systemd unit on the Linux nodes
(root, so it sees every process), a LaunchAgent on the Macs. Once a minute this asks each one for a snapshot over
ssh and writes gpu_samples (one row per GPU) and gpu_process_samples (processes using the GPU). The sampler
stays loopback-only on purpose: as root it lists every user's processes, which should not be on the LAN unauthenticated.

Runs on nova-core as nova-gpu-collector.service. Rows older than 30 days are pruned hourly.

Written by Jordan Koch.
"""
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

HOSTS = ["nova-core", "nova-core2", "nova-core3", "nova-core5", "nova-core7",
         "nova-core8", "nova-core9", "nova-core10", "nova-core4", "nova-core6"]
LOCAL = "nova-core"
URL = "http://127.0.0.1:9400/api/v1/snapshot"
PERIOD = 60
KEEP_DAYS = 30
MAX_PROCS = 15

DDL = """
CREATE TABLE IF NOT EXISTS gpu_samples (
  ts timestamptz NOT NULL DEFAULT now(), host text NOT NULL, gpu int NOT NULL, name text, vendor text,
  util real, util_source text, mem_used bigint, mem_total bigint, shr_used bigint, shr_total bigint,
  temp_c real, power_w real, load1 real, load5 real, load15 real, window_s real, privileged bool, partial bool);
CREATE INDEX IF NOT EXISTS gpu_samples_ts ON gpu_samples (ts);
CREATE TABLE IF NOT EXISTS gpu_process_samples (
  ts timestamptz NOT NULL DEFAULT now(), host text NOT NULL, pid int, usr text, name text, gpu_pct real, mem bigint);
CREATE INDEX IF NOT EXISTS gpu_process_samples_ts ON gpu_process_samples (ts);
"""


def fetch(host):
    """One node's snapshot as a dict, or None (node off, asleep, or sampler down: all normal here)."""
    cmd = ["curl", "-s", "-m", "5", URL]
    if host != LOCAL:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, " ".join(cmd)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15).stdout
        return json.loads(out)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return None


def rows(host, snap):
    """(gpu rows, process rows) for one snapshot. Processes: only ones doing or holding something, busiest first."""
    gpus = [(host, g.get("index", 0), g.get("name"), g.get("vendor"), g.get("utilization_percent"), g.get("utilization_source"),
             g.get("memory_used_bytes"), g.get("memory_total_bytes"), g.get("shared_memory_used_bytes"),
             g.get("shared_memory_total_bytes"), g.get("temperature_celsius"), g.get("power_watts"),
             (g.get("load") or {}).get("load1"), (g.get("load") or {}).get("load5"), (g.get("load") or {}).get("load15"),
             snap.get("window_seconds"), snap.get("privileged"), snap.get("partial")) for g in snap.get("gpus") or []]
    live = [p for p in snap.get("processes") or [] if (p.get("gpu_percent") or 0) > 0 or (p.get("memory_bytes") or 0) > 0]
    live.sort(key=lambda p: ((p.get("gpu_percent") or 0), (p.get("memory_bytes") or 0)), reverse=True)
    procs = [(host, p.get("pid"), p.get("user"), p.get("name"), p.get("gpu_percent"), p.get("memory_bytes")) for p in live[:MAX_PROCS]]
    return gpus, procs


def store(cur, gpus, procs):
    """One timestamp for the whole round, so 'the latest sample' is a single value of ts per host."""
    cur.execute("SELECT now()"); ts = cur.fetchone()[0]
    gpus = [(ts, *r) for r in gpus]; procs = [(ts, *r) for r in procs]
    cur.executemany("INSERT INTO gpu_samples (ts,host,gpu,name,vendor,util,util_source,mem_used,mem_total,shr_used,shr_total,"
                    "temp_c,power_w,load1,load5,load15,window_s,privileged,partial) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", gpus)
    cur.executemany("INSERT INTO gpu_process_samples (ts,host,pid,usr,name,gpu_pct,mem) VALUES (%s,%s,%s,%s,%s,%s,%s)", procs)


def main():
    import nova_dsn
    conn = nova_dsn.pg_connect("nova_ops"); conn.autocommit = True
    conn.cursor().execute(DDL)
    last_prune = 0
    while True:
        t0 = time.time()
        with ThreadPoolExecutor(len(HOSTS)) as ex:
            snaps = list(zip(HOSTS, ex.map(fetch, HOSTS)))
        gpus, procs = [], []
        for host, snap in snaps:
            if snap:
                g, p = rows(host, snap); gpus += g; procs += p
        try:
            if conn.closed: conn = nova_dsn.pg_connect("nova_ops"); conn.autocommit = True
            cur = conn.cursor(); store(cur, gpus, procs)
            if t0 - last_prune > 3600:
                for t in ("gpu_samples", "gpu_process_samples"):
                    cur.execute(f"DELETE FROM {t} WHERE ts < now() - interval '{KEEP_DAYS} days'")
                last_prune = t0
        except Exception as e:   # database restart or failover: log, reconnect next round
            print(f"[gpu-collect] store failed: {e}", flush=True)
            try: conn.close()
            except Exception: pass
        print(f"[gpu-collect] {len(gpus)} gpus from {sum(1 for _, s in snaps if s)}/{len(HOSTS)} nodes, {len(procs)} processes", flush=True)
        time.sleep(max(1, PERIOD - (time.time() - t0)))


if __name__ == "__main__":
    main()
