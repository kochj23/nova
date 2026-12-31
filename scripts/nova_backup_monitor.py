#!/usr/bin/env python3
"""
nova_backup_monitor.py — the "service" half of nova-backup (runs on .6).

The Synology agent does the actual diff/sync and writes telemetry.backup_runs.
This monitor reads that table and makes the backup *observable*:
  - STALENESS: if a job hasn't had a successful run within its window, emit a
    warning (or critical, if very stale) to the notification bus. This is the
    gap that let the NAS backup silently fail for days — a backup that stops
    should scream.
  - DIGEST: when all jobs are healthy, post a quiet digest to #nova-info.
  - FAILURE: surface the most recent run's rc if it failed.

  - MISSED NIGHT (Little Mister, 2026-10-15, #34): the Postgres dumps and the restore drill are
    scheduler tasks, not Synology jobs, so telemetry.backup_runs never saw them — a skipped or
    failed 02:00 pg_backup was invisible here. check_nightly() reads scheduler_runs for each
    NIGHTLY task's last SUCCESS and alarms once a night is missed (warning past the limit,
    critical past 2x).

PG-only (no filesystem access needed). Routes via nova_notify; never raises.
Restore-verification lives in the agent's weekly full run (it has src+dest access) and in
nova_restore_drill.py (weekly nova_ops full restore + nova_memories data-only restore).
Written by Jordan Koch (via Claude).
"""
import sys
import time
from datetime import datetime, timezone

import psycopg2

try:
    import nova_notify
except Exception:
    nova_notify = None

import nova_dsn as _nova_dsn  # noqa: E402
DSN = _nova_dsn.pg_dsn("nova_ops")
SOURCE = "nova-backup-monitor"

try:
    import nova_synology_power
except Exception:
    nova_synology_power = None

# Jobs the Synology AGENT itself runs (it writes their telemetry.backup_runs rows). When the Synology
# is deliberately off (monthly cold replica) these cannot run and must not alarm — see nova_synology_power.
SYNOLOGY_JOBS = {"nova-backup:nas", "nova-backup:external"}
SYNOLOGY_NIGHTLY = {"nas_localdiff_reverse"}


def synology_off() -> bool:
    try:
        return bool(nova_synology_power and nova_synology_power.expected_off())
    except Exception:
        return False

# job-name prefix -> max hours since last SUCCESS before we alert
JOBS = {
    "nova-backup:nas": 36,        # nightly incremental: stale after 36h
    "nova-backup:external": 36,
}

# Per-DB nightly pg_dump that reached the NAS (rows written by nova_pg_backup.sh, 2026-10-21,
# queue #3573). The task-level NIGHTLY check below can't tell WHICH DB is stale: on 10-07 and
# 10-13 nova_ops failed while the others succeeded; on 10-19..21 nova_ops was fine and
# nova_memories never landed.
DUMPS = {
    "nova_ops": 26,
    "nova_memories": 26,
}


# scheduler task id -> max hours since its last SUCCESSFUL run (one missed night/week = alarm)
NIGHTLY = {
    "pg_backup": 26,              # nightly 02:00 pg_dump of every DB (runs ~2.5h)
    "studio_state_backup": 26,    # nightly 03:30 Signal/HA/HomeKit state -> NAS
    "restore_drill": 8 * 24 + 2,  # weekly Sun 06:30 restore drill (+1 day grace)
    # 2026-10-17: the 05:00 UNAS->Synology full diff now exits non-zero on a failed copy. The 15-min
    # incremental rows keep nova-backup:<share>:% fresh, so a failing nightly full needs this alarm.
    "nas_localdiff_reverse": 26,
}


def emit(title, body, level, dedup_key, attempts=3):
    """Notify via the bus, retried (2 s, 4 s) — a stale-backup alert must not die on one bus blip.
    Falls back to stdout (the launchd log) with the reason if every attempt fails."""
    err = "nova_notify unavailable"
    if nova_notify:
        for attempt in range(attempts):
            try:
                nova_notify.notify(title=title, body=body, level=level,
                                   category="backup", source=SOURCE, dedup_key=dedup_key)
                return
            except Exception as e:
                err = e
                if attempt < attempts - 1:
                    time.sleep(2 * (attempt + 1))
        print(f"[backup-monitor] notify failed after {attempts} tries: {err}")
    print(f"[{level}] {title}: {body}")


def _connect(attempts=3):
    """PG connect with retry (5 s, 10 s); re-raises so launchd sees a non-zero exit, never a false 'healthy'."""
    for attempt in range(attempts):
        try:
            return psycopg2.connect(DSN, connect_timeout=10)
        except Exception:
            if attempt == attempts - 1:
                raise
            time.sleep(5 * 2 ** attempt)


def _describe(prefix, age_h, job, elapsed_s, files, nbytes, errors):
    """'nas (incremental): 11.8h ago · 90 files, 286.0 MB in 36m33s · 0 errors'"""
    kind = job.rsplit(":", 1)[-1]
    m, sec = divmod(elapsed_s or 0, 60)
    h, m = divmod(m, 60)
    dur = f"{h}h{m:02d}m" if h else f"{m}m{sec:02d}s"
    return (f"{prefix.split(':')[-1]} ({kind}): {age_h:.1f}h ago · {files or 0:,} files, "
            f"{(nbytes or 0) / 1e6:,.1f} MB in {dur} · {errors or 0} errors")


def check(syn_off=False):
    conn = _connect()
    conn.autocommit = True
    issues, healthy, paused = [], [], []
    with conn.cursor() as cur:
        for prefix, max_age_h in JOBS.items():
            if syn_off and prefix in SYNOLOGY_JOBS:
                paused.append(prefix); continue
            cur.execute(
                "SELECT max(ts) FROM telemetry.backup_runs WHERE job LIKE %s AND ok = true",
                (prefix + "%",))
            last = cur.fetchone()[0]
            if last is None:
                issues.append((prefix, "no successful run ever recorded", "warning"))
                continue
            age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600.0
            if age_h > max_age_h:
                level = "critical" if age_h > max_age_h * 2 else "warning"
                issues.append((prefix, f"last success {age_h:.1f}h ago (limit {max_age_h}h)", level))
            else:
                # surface a recent FAILED run even if an older success exists
                cur.execute(
                    "SELECT rc, ok, job, elapsed_s, files, bytes, errors FROM telemetry.backup_runs "
                    "WHERE job LIKE %s ORDER BY ts DESC LIMIT 1", (prefix + "%",))
                rc, ok, job, elapsed_s, files, nbytes, errors = cur.fetchone()
                if not ok:
                    issues.append((prefix, f"most recent run FAILED (rc={rc})", "warning"))
                else:
                    healthy.append((prefix, age_h, job, elapsed_s, files, nbytes, errors))
    conn.close()

    for prefix, msg, level in issues:
        emit(f"Backup stale/failed: {prefix.split(':')[-1]}", msg, level,
             dedup_key=f"backup-stale:{prefix}")
    if not issues and healthy:
        body = "\n".join(_describe(*h) for h in healthy)
        emit("Backups healthy", body, "info", dedup_key="backup-digest")
    if paused:
        emit("Backups paused: Synology off",
             f"{len(paused)} Synology-run job(s) not expected while the cold replica is powered off "
             f"(monthly cycle): {', '.join(sorted(paused))}", "info", dedup_key="backup-synology-paused")
    return issues


def check_nightly(syn_off=False):
    """Missed-night alarm for scheduler-run backup tasks. -> list of (task, msg, level)."""
    conn = _connect()
    conn.autocommit = True
    issues = []
    now_ms = time.time() * 1000
    with conn.cursor() as cur:
        for task, max_age_h in NIGHTLY.items():
            if syn_off and task in SYNOLOGY_NIGHTLY:
                continue
            cur.execute("SELECT max(ended_at) FILTER (WHERE status = 'success'), count(*) "
                        "FROM scheduler_runs WHERE task_id = %s", (task,))
            last, runs = cur.fetchone()
            if not runs:
                print(f"[backup-monitor] {task}: not scheduled yet (no runs) — skipped")
                continue
            if last is None:
                issues.append((task, "no successful run ever recorded", "warning"))
                continue
            age_h = (now_ms - float(last)) / 3_600_000
            if age_h > max_age_h:
                level = "critical" if age_h > max_age_h * 2 else "warning"
                issues.append((task, f"last success {age_h:.1f}h ago (limit {max_age_h}h) — missed night", level))
    conn.close()
    for task, msg, level in issues:
        emit(f"Backup missed: {task}", msg, level, dedup_key=f"backup-missed:{task}")
    return issues


def check_dumps():
    """Missed-night alarm per DB: newest pg-dump:<db> row with ok=true older than DUMPS[db] h."""
    conn = _connect()
    issues = []
    with conn.cursor() as cur:
        for db, max_age_h in DUMPS.items():
            cur.execute("SELECT extract(epoch FROM now() - max(ts)) / 3600 FROM telemetry.backup_runs "
                        "WHERE job = %s AND ok", (f"pg-dump:{db}",))
            age_h = cur.fetchone()[0]
            if age_h is None:
                issues.append((db, "no successful dump ever recorded", "warning"))
            elif age_h > max_age_h:
                level = "critical" if age_h > max_age_h * 2 else "warning"
                issues.append((db, f"newest NAS dump {float(age_h):.1f}h old (limit {max_age_h}h) — missed night", level))
    conn.close()
    for db, msg, level in issues:
        emit(f"Backup missed: {db} pg_dump", msg, level, dedup_key=f"backup-missed:pg-dump:{db}")
    return issues


def dump_freshness():
    """`nova_backup_monitor.py --dumps`: print each DB's newest NAS dump age; exit 1 if any is stale. No alerts."""
    conn = _connect()
    stale = False
    with conn.cursor() as cur:
        cur.execute("SELECT split_part(job, ':', 2), extract(epoch FROM now() - max(ts)) / 3600 "
                    "FROM telemetry.backup_runs WHERE job LIKE 'pg-dump:%%' AND ok GROUP BY 1 ORDER BY 1")
        for db, age_h in cur.fetchall():
            limit = DUMPS.get(db)
            bad = limit is not None and age_h > limit
            stale |= bad
            print(f"{db:16s} newest dump {age_h:6.1f}h ago" + (f"  STALE (limit {limit}h)" if bad else ""))
    conn.close()
    return stale


if __name__ == "__main__":
    if "--dumps" in sys.argv:
        sys.exit(1 if dump_freshness() else 0)
    _off = synology_off()
    _issues = check(_off)
    _missed = check_nightly(_off)
    _dumps = check_dumps()
    sys.exit(1 if (_issues or _missed or _dumps) else 0)
