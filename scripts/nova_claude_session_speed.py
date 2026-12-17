#!/opt/homebrew/bin/python3
"""
nova_claude_session_speed.py — put interactive Claude Code speed on the tokens/sec graphs.

Claude Code keeps a transcript per session under ~/.claude/projects. Each API request is an
"api-request" line (its start time) followed by one "assistant" line per content block, all
pointing back with requestRef and carrying the request's final usage. This reads only those
numbers (ids, timestamps, token counts, model name) — never message text — and writes one
inference_latency row per request:

    backend  claude-code:<host>     total_ms  request start -> last block written
    model    e.g. claude-fable-5-2  ttft_ms   NULL (the transcript does not record it)

So tokens/sec here is completion_tokens / total_ms: it includes the wait for the first token
and is a floor on generation speed, unlike the Ollama rows.

Runs hourly from the core scheduler, which reaches the Mac over SSH (--via-ssh). Re-runs are safe: only requests that
finished after this host's newest row are inserted.

  nova_claude_session_speed.py              # files touched in the last 2 days
  nova_claude_session_speed.py --days 30    # backfill
  nova_claude_session_speed.py --dry-run

Author: Jordan Koch
"""
import argparse
import json
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
INTERACTIVE = "cli"            # `claude -p` calls log themselves (nova_claude_code.log_claude_call)
REMOTE_PY = "/opt/homebrew/bin/python3"
REMOTE_SCRIPT = "/Volumes/nas/nova-fs/scripts/nova_claude_session_speed.py"
MIN_MS = 200                   # shorter than this is a cached/aborted reply, not a speed sample


def _ts(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def requests_in(lines):
    """One dict per finished interactive request in a transcript: end, model, prompt, completion, total_ms."""
    started, found = {}, {}
    for line in lines:
        try:
            j = json.loads(line)
            kind = j.get("type")
            if kind == "api-request":
                started[j["id"]] = _ts(j["timestamp"])
            elif kind == "assistant" and j.get("entrypoint") == INTERACTIVE and j.get("requestRef") in started:
                m, u = j["message"], j["message"].get("usage") or {}
                r = found.setdefault(j["requestRef"], {"completion": 0, "prompt": 0, "end": started[j["requestRef"]]})
                r["end"] = max(r["end"], _ts(j["timestamp"]))
                r["model"] = m.get("model") or "claude"
                r["completion"] = max(r["completion"], u.get("output_tokens") or 0)
                r["prompt"] = max(r["prompt"], sum(u.get(k) or 0 for k in (
                    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue                       # a torn or foreign line: skip it, keep the rest
    out = []
    for ref, r in found.items():
        r["total_ms"] = int((r["end"] - started[ref]).total_seconds() * 1000)
        if r["total_ms"] >= MIN_MS and r["completion"] > 0:
            out.append(r)
    return out


def collect(days, root=PROJECTS, now=None):
    cutoff = (now or time.time()) - days * 86400
    rows = []
    for f in root.rglob("*.jsonl"):
        try:
            if f.stat().st_mtime >= cutoff:
                with open(f, errors="replace") as fh:
                    rows += requests_in(fh)
        except OSError:
            continue
    return sorted(rows, key=lambda r: r["end"])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=2)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--via-ssh", metavar="USER@HOST", help="run on that machine instead (a Mac's own launchd job "
                    "is refused the LAN by Local Network privacy; an SSH session is not)")
    a = ap.parse_args(argv)
    if a.via_ssh:
        return subprocess.call(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", a.via_ssh, REMOTE_PY,
                                REMOTE_SCRIPT, "--days", str(a.days)], timeout=240)
    backend = f"claude-code:{socket.gethostname().split('.')[0]}"
    rows = collect(a.days)
    if a.dry_run:
        print(f"{backend}: {len(rows)} requests found (dry run)")
        return 0
    import psycopg2
    import nova_dsn
    conn = psycopg2.connect(nova_dsn.pg_dsn("nova_ops", "connect_timeout=5"))
    try:
        with conn, conn.cursor() as cur:
            cur.execute('SELECT max("timestamp") FROM inference_latency WHERE backend = %s', (backend,))
            newest = cur.fetchone()[0] or datetime.fromtimestamp(0, timezone.utc)
            new = [r for r in rows if r["end"] > newest]
            cur.executemany('INSERT INTO inference_latency ("timestamp", backend, model, prompt_tokens, completion_tokens,'
                            " total_ms, status) VALUES (%s,%s,%s,%s,%s,%s,'ok')",
                            [(r["end"], backend, r["model"], r["prompt"], r["completion"], r["total_ms"]) for r in new])
    finally:
        conn.close()
    print(f"{backend}: {len(new)} new requests logged ({len(rows)} seen)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
