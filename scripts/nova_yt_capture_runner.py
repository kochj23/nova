#!/usr/bin/env python3
"""nova_yt_capture_runner.py — drains the fishbowl capture queue.

Runs each capture as a SYNCHRONOUS child of this process, which runs under launchd, so
it inherits Full Disk Access — mlx_whisper can read the model on /Volumes/Data (a
detached my-shell capture can't, which was silently producing transcript=n). Sequential
(one mlx_whisper at a time — GPU-safe). Single-instance via a PG advisory lock so
overlapping launchd fires don't double-run.

Queue = nova_ops.yt_ingest_seen rows with status 'queued' (VOD) or 'queued_live' (live).

--live (its own LaunchAgent, nova-yt-live-runner): the live lane. Records every 'queued_live'
row at once, each as its own child, so a live stream never waits behind a VOD transcription
(2026-12-04: a Franchise Club stream sat queued 70 min behind one). The default lane then
leaves 'queued_live' rows alone. Transcription is still serialized by the whisper lock.
"""
import subprocess
import sys
import time
from pathlib import Path

import psycopg2

import nova_dsn as _nova_dsn  # noqa: E402
DSN = _nova_dsn.pg_dsn("nova_ops")
PY = "/opt/homebrew/bin/python3"
CAP = str(Path(__file__).parent / "nova_yt_capture.py")
LOCK = 778901234  # advisory lock id (single-instance)

sys.path.insert(0, str(Path(__file__).parent))
from nova_yt_ingest_watch import CHANNELS  # noqa: E402  (main() is guarded; import is side-effect free)
VECTORS = {c["key"]: c["vector"] for c in CHANNELS}


def log(m):
    print(f"[capture-runner] {m}", flush=True)


def _connect(attempts=3):
    """PG connect with retry (5 s / 10 s backoff); re-raises on the last try so launchd logs the failure."""
    for attempt in range(attempts):
        try:
            return psycopg2.connect(DSN, connect_timeout=10)
        except Exception as e:
            if attempt == attempts - 1:
                raise
            log(f"PG connect failed ({e}); retry {attempt + 1}")
            time.sleep(5 * 2 ** attempt)


LIVE_LOCK = LOCK + 1
LIVE_POLL_S = 60


def live_lane(cur):
    """Start a recording for every queued_live row; stay alive (launchd reaps our children
    when we exit) until all recordings have finished, picking up new rows as they appear."""
    kids = {}
    while True:
        cur.execute("SELECT video_id, title, channel FROM yt_ingest_seen "
                    "WHERE status='queued_live' ORDER BY seen_at")
        for vid, title, chan in cur.fetchall():
            cur.execute("UPDATE yt_ingest_seen SET status='recording' WHERE video_id=%s", (vid,))
            log(f"recording {vid} (live) {(title or '')[:50]}")
            kids[vid] = subprocess.Popen([PY, CAP, vid, VECTORS.get(chan, "fishbowl"), "--live"])
        kids = {v: p for v, p in kids.items() if p.poll() is None}
        if not kids:
            return
        time.sleep(LIVE_POLL_S)


def main():
    live_only = "--live" in sys.argv
    c = _connect(); c.autocommit = True; cur = c.cursor()
    lock = LIVE_LOCK if live_only else LOCK
    cur.execute("SELECT pg_try_advisory_lock(%s)", (lock,))
    if not cur.fetchone()[0]:
        log("another instance holds the lock — exiting"); return
    if live_only:
        live_lane(cur)
        cur.execute("SELECT pg_advisory_unlock(%s)", (lock,))
        c.close()
        return
    processed = 0
    while True:
        cur.execute("SELECT video_id, status, title, channel FROM yt_ingest_seen "
                    "WHERE status='queued' ORDER BY seen_at LIMIT 1")
        row = cur.fetchone()
        if not row:
            break
        vid, status, title, chan = row
        vector = VECTORS.get(chan, "fishbowl")   # watch-news channels -> horology (2026-10-06)
        live = (status == "queued_live")
        cur.execute("UPDATE yt_ingest_seen SET status=%s WHERE video_id=%s",
                    ("recording" if live else "capturing", vid))
        log(f"capturing {vid} ({'live' if live else 'vod'}) {(title or '')[:50]}")
        args = [PY, CAP, vid, vector] + (["--live"] if live else [])
        try:
            subprocess.run(args, timeout=12 * 3600)
        except Exception as e:
            log(f"{vid} failed: {e}")
            cur.execute("UPDATE yt_ingest_seen SET status='failed' WHERE video_id=%s "
                        "AND status IN ('capturing','recording')", (vid,))
        processed += 1
    if processed:
        log(f"done — {processed} captured")
    cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK,))
    c.close()


if __name__ == "__main__":
    main()
