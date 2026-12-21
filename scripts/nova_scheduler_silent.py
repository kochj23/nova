#!/usr/bin/env python3
"""nova_scheduler_silent.py — page when a scheduler has not STARTED a run for SILENT_MIN minutes.

WHY (docs/postmortems/2026-12-scheduler-outage.md): the Studio's scheduler started nothing from
2026-12-14 18:40 to 2026-12-16 12:56 (42 h) and nobody was paged.
  - The detectors that saw it (core-liveness within 2 minutes, the blood test, service_down_watch) all
    raised alerts that the page rule filed as tickets in the digest channel: "scheduler" is not on the
    Tier-0 list.
  - The staleness check in nova_component_metrics read max(started_at) over ALL of scheduler_runs. Two
    schedulers write that table (the Studio's and nova-core's) and both label their rows with the same
    sched_host, so nova-core's runs kept the age under 3 seconds for the whole outage.

WHAT IT DOES: the two schedulers run different task sets. For each scheduler it takes the task ids that
only that scheduler's config names, and reads the newest scheduler_runs.started_at among them. That is the
last time THAT scheduler started anything, whatever its process, port or heartbeat claim.
  silent  -> a critical notification through nova_notify with meta impact='jordan' (the page rule in
             nova_alert_triage pages on a declared impact), repeated at most once per REPAGE_H hours
  always  -> one health_checks row per scheduler (service 'scheduler_runs'), which
             nova_component_metrics reads for its scheduler row and nova_service_down_watch follows

WHERE IT RUNS: a systemd timer on nova-core (deploy/systemd/nova-scheduler-silent.timer), every 2 minutes.
Deliberately NOT a task of either scheduler: a watchdog scheduled by the thing it watches stops with it.
The fleet watchdog (nova_watchdog.py, another node, straight to Slack) covers nova-core itself being down.

SILENT_MIN = 20: over 2026-11-21..12-21 the Studio scheduler's longest quiet stretch on a normal day was
17.5 minutes (the 03:00 batch fills all six slots with long jobs); nova-core's was 12.9.

  nova_scheduler_silent.py                              # check both, write rows, page if silent
  nova_scheduler_silent.py --dry-run                    # check and print; write nothing, page nobody
  nova_scheduler_silent.py --dry-run --pretend mac-studio=45
                                                        # as if mac-studio's last start was 45 min ago
  nova_scheduler_silent.py --dry-run --as-of "2026-12-15 10:00"
                                                        # replay: what it would have said at that moment

Tables: scheduler_runs (read), health_checks (write), telemetry.events (via nova_notify).
Written by Jordan Koch (via Claude).
"""
import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nova_dsn  # noqa: E402

CHECKED_BY = "nova_scheduler_silent"
SILENT_MIN = 20
REPAGE_H = 6
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SCHEDULERS = {"mac-studio": "scheduler.yaml", "nova-core": "scheduler-core.yaml"}   # health_checks node -> config


def task_ids(text: str) -> set:
    """Task ids of one scheduler config: the two-space-indented keys under `tasks:`. Pure; no YAML library
    (the system python on nova-core has none, and this must not depend on a venv)."""
    parts = re.split(r"^tasks:[ \t]*(?:#.*)?$", text, maxsplit=1, flags=re.M)
    return set(re.findall(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$", parts[1], re.M)) if len(parts) == 2 else set()


def own_tasks(configs: dict) -> dict:
    """{scheduler: config text} -> {scheduler: sorted ids no OTHER scheduler also runs}. Pure.
    A task both configs name says nothing about which scheduler is alive."""
    ids = {name: task_ids(text) for name, text in configs.items()}
    return {name: sorted(mine - set().union(*(v for k, v in ids.items() if k != name)))
            for name, mine in ids.items()}


def verdict(last_ms, now_ms, silent_min=SILENT_MIN):
    """-> (status, minutes since the last start | None). Pure. No run on record at all is silence too."""
    if last_ms is None:
        return "down", None
    age_min = (now_ms - last_ms) / 60000.0
    return ("down" if age_min > silent_min else "up"), round(age_min, 1)


def last_start_ms(cur, ids, now_ms):
    """Newest started_at (epoch ms) among these task ids up to now_ms, or None. Walks
    idx_sched_runs_started_at backwards and stops at the first match, so a healthy scheduler costs a few
    index rows."""
    cur.execute("SELECT started_at FROM scheduler_runs WHERE task_id = ANY(%s) AND started_at <= %s "
                "ORDER BY started_at DESC LIMIT 1", (list(ids), now_ms))
    row = cur.fetchone()
    return row[0] if row else None


def page_for(name, age_min, silent_min=SILENT_MIN, now=None):
    """The notification for one silent scheduler -> kwargs for nova_notify.notify. Pure."""
    since = "has no run on record" if age_min is None else f"last started a run {age_min:.0f} minutes ago"
    return {
        "title": f"Scheduler SILENT: {name} has started nothing for over {silent_min} minutes",
        "body": (f"The scheduler on {name} {since} (scheduler_runs, the tasks only it runs). Its process "
                 "or port may still answer; nothing it schedules is running: backups, pollers, health "
                 "checks. Look at the scheduler's own log on that host first."),
        "level": "critical", "category": "core-liveness", "source": "nova_scheduler_silent.py",
        "dedup_key": f"scheduler-silent:{name}:{int((time.time() if now is None else now) // (REPAGE_H * 3600))}",
        "meta": {"impact": "jordan", "scheduler": name, "silent_min": age_min},
    }


def main(argv=None, notify=None, connect=None):
    ap = argparse.ArgumentParser(description="Page when a scheduler stops starting runs")
    ap.add_argument("--dry-run", action="store_true", help="print the verdicts; write nothing, page nobody")
    ap.add_argument("--pretend", action="append", default=[], metavar="NAME=MINUTES",
                    help="treat NAME's last start as MINUTES ago (to see the page without stopping anything)")
    ap.add_argument("--as-of", metavar="'YYYY-MM-DD HH:MM'", help="replay the check at that local time")
    args = ap.parse_args(argv)
    pretend = {k: float(v) for k, v in (p.split("=", 1) for p in args.pretend)}
    if (pretend or args.as_of) and not args.dry_run:
        ap.error("--pretend/--as-of are only allowed with --dry-run: never page on a made-up timestamp")

    own = own_tasks({name: (CONFIG_DIR / f).read_text() for name, f in SCHEDULERS.items()})
    if connect is None:
        import psycopg2
        connect = psycopg2.connect
    conn = connect(nova_dsn.pg_dsn("nova_ops"), connect_timeout=10)
    conn.autocommit = True
    cur = conn.cursor()
    now_ms = int((time.mktime(time.strptime(args.as_of, "%Y-%m-%d %H:%M")) if args.as_of else time.time()) * 1000)
    silent = 0
    for name, ids in own.items():
        last = last_start_ms(cur, ids, now_ms) if ids else None
        if name in pretend:
            last = now_ms - int(pretend[name] * 60000)
        status, age = verdict(last, now_ms)
        detail = (f"last run started {age} min ago" if age is not None else "no run on record") \
            + f" ({len(ids)} tasks only this scheduler runs)"
        print(f"[scheduler-silent] {name}: {status} — {detail}", flush=True)
        if not args.dry_run:
            cur.execute("INSERT INTO health_checks (service_name, node_name, checked_by, status, latency_ms, error_message) "
                        "VALUES ('scheduler_runs', %s, %s, %s, NULL, %s)", (name, CHECKED_BY, status, detail))
        if status == "down":
            silent += 1
            page = page_for(name, age)
            if args.dry_run:
                print(f"[scheduler-silent] WOULD PAGE: {page}", flush=True)
            else:
                if notify is None:
                    from nova_notify import notify
                if not notify(page.pop("title"), **page):
                    print(f"[scheduler-silent] page for {name} was NOT delivered to the event bus", flush=True)
    conn.close()
    return 1 if silent else 0


if __name__ == "__main__":
    sys.exit(main())
