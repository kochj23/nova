#!/usr/bin/env python3
"""
nova_ops_migrate.py — Schema migrations for the nova_ops operational database.

Run manually or via scheduler to apply pending migrations.
Each migration is idempotent — safe to run multiple times.

Usage:
  python3 nova_ops_migrate.py           # apply all pending
  python3 nova_ops_migrate.py --check   # show pending migrations without applying
  python3 nova_ops_migrate.py --list    # show all migrations and status

Written by Jordan Koch.
"""

import nova_dsn as _nova_dsn  # noqa: E402
import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from nova_logger import log, LOG_INFO, LOG_ERROR, LOG_WARN

DB_DSN = _nova_dsn.pg_url("nova_ops")

# ── Migration registry ────────────────────────────────────────────────────────
# Each migration: (id, description, up_sql)
# IDs are sequential integers. Never reorder or delete applied migrations.

MIGRATIONS = [
    (
        1,
        "Create migrations tracking table",
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            migration_id   INTEGER PRIMARY KEY,
            description    TEXT NOT NULL,
            applied_at     BIGINT NOT NULL
        );
        """,
    ),
    (
        2,
        "Create scheduler_runs table",
        """
        CREATE TABLE IF NOT EXISTS scheduler_runs (
            run_id          TEXT PRIMARY KEY,       -- uuid4
            task_id         TEXT NOT NULL,
            task_script     TEXT NOT NULL,
            task_group      TEXT NOT NULL DEFAULT '',
            scheduled_at    BIGINT NOT NULL,        -- unix epoch ms when task was due
            started_at      BIGINT NOT NULL,        -- unix epoch ms
            ended_at        BIGINT,                 -- null if still running
            duration_ms     INTEGER,                -- wall-clock ms (null if still running)
            exit_code       INTEGER,                -- null if still running
            status          TEXT NOT NULL DEFAULT 'running',  -- running|success|failure|timeout
            error_tail      TEXT,                   -- last 500 chars of stderr on failure
            stdout_tail     TEXT,                   -- last 200 chars of stdout
            consecutive_failures_at_start INTEGER NOT NULL DEFAULT 0,
            run_count_at_start            INTEGER NOT NULL DEFAULT 0,
            was_retry       BOOLEAN NOT NULL DEFAULT FALSE,
            retry_recovered BOOLEAN NOT NULL DEFAULT FALSE
        );
        CREATE INDEX IF NOT EXISTS idx_sched_runs_task_id     ON scheduler_runs (task_id);
        CREATE INDEX IF NOT EXISTS idx_sched_runs_started_at  ON scheduler_runs (started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_sched_runs_status      ON scheduler_runs (status);
        CREATE INDEX IF NOT EXISTS idx_sched_runs_task_status ON scheduler_runs (task_id, status, started_at DESC);
        """,
    ),
    (
        3,
        "Create scheduler_task_stats view",
        """
        CREATE OR REPLACE VIEW scheduler_task_stats AS
        SELECT
            task_id,
            task_script,
            task_group,
            COUNT(*)                                              AS total_runs,
            COUNT(*) FILTER (WHERE status = 'success')           AS success_count,
            COUNT(*) FILTER (WHERE status = 'failure')           AS failure_count,
            COUNT(*) FILTER (WHERE status = 'timeout')           AS timeout_count,
            COUNT(*) FILTER (WHERE status = 'running')           AS currently_running,
            ROUND(AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL))::INT
                                                                 AS avg_duration_ms,
            MAX(duration_ms) FILTER (WHERE duration_ms IS NOT NULL)
                                                                 AS max_duration_ms,
            MAX(started_at)                                      AS last_run_ms,
            MAX(started_at) FILTER (WHERE status = 'success')    AS last_success_ms,
            MAX(started_at) FILTER (WHERE status = 'failure')    AS last_failure_ms,
            ROUND(
                100.0 * COUNT(*) FILTER (WHERE status = 'success') /
                NULLIF(COUNT(*) FILTER (WHERE status IN ('success','failure','timeout')), 0),
                1
            )                                                    AS success_rate_pct
        FROM scheduler_runs
        GROUP BY task_id, task_script, task_group;
        """,
    ),
    (
        4,
        "Create scheduler_daily_summary view",
        """
        CREATE OR REPLACE VIEW scheduler_daily_summary AS
        SELECT
            DATE(TO_TIMESTAMP(started_at / 1000.0) AT TIME ZONE 'America/Los_Angeles') AS run_date,
            COUNT(*)                                                AS total_runs,
            COUNT(*) FILTER (WHERE status = 'success')             AS successes,
            COUNT(*) FILTER (WHERE status = 'failure')             AS failures,
            COUNT(*) FILTER (WHERE status = 'timeout')             AS timeouts,
            COUNT(DISTINCT task_id)                                AS unique_tasks,
            ROUND(AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) / 1000.0, 1)
                                                                   AS avg_duration_s,
            SUM(duration_ms) FILTER (WHERE duration_ms IS NOT NULL) / 1000
                                                                   AS total_cpu_s
        FROM scheduler_runs
        GROUP BY run_date
        ORDER BY run_date DESC;
        """,
    ),
    (
        5,
        "Add stdout_tail column if missing (safe re-run guard)",
        """
        ALTER TABLE scheduler_runs
            ADD COLUMN IF NOT EXISTS stdout_tail TEXT;
        """,
    ),
    (
        6,
        "scheduler_runs: trigger (schedule|catch_up|manual) + sched_host (#26 catch-up re-runs)",
        """
        ALTER TABLE scheduler_runs ADD COLUMN IF NOT EXISTS "trigger" TEXT NOT NULL DEFAULT 'schedule';
        ALTER TABLE scheduler_runs ADD COLUMN IF NOT EXISTS sched_host TEXT;
        """,
    ),
    (
        7,
        "scheduler_runs: status 'hollow' (exit 0, no evidence of work) + expect_error; stats view counts hollow",
        """
        ALTER TABLE scheduler_runs ADD COLUMN IF NOT EXISTS expect_error TEXT;
        -- Same columns in the same order (CREATE OR REPLACE VIEW may only append): hollow_count is
        -- new at the end, last_failure_ms and the success-rate denominator now include hollow runs.
        CREATE OR REPLACE VIEW scheduler_task_stats AS
        SELECT
            task_id,
            task_script,
            task_group,
            COUNT(*)                                              AS total_runs,
            COUNT(*) FILTER (WHERE status = 'success')           AS success_count,
            COUNT(*) FILTER (WHERE status = 'failure')           AS failure_count,
            COUNT(*) FILTER (WHERE status = 'timeout')           AS timeout_count,
            COUNT(*) FILTER (WHERE status = 'running')           AS currently_running,
            ROUND(AVG(duration_ms) FILTER (WHERE duration_ms IS NOT NULL))::INT
                                                                 AS avg_duration_ms,
            MAX(duration_ms) FILTER (WHERE duration_ms IS NOT NULL)
                                                                 AS max_duration_ms,
            MAX(started_at)                                      AS last_run_ms,
            MAX(started_at) FILTER (WHERE status = 'success')    AS last_success_ms,
            MAX(started_at) FILTER (WHERE status IN ('failure','hollow')) AS last_failure_ms,
            ROUND(
                100.0 * COUNT(*) FILTER (WHERE status = 'success') /
                NULLIF(COUNT(*) FILTER (WHERE status IN ('success','failure','timeout','hollow')), 0),
                1
            )                                                    AS success_rate_pct,
            COUNT(*) FILTER (WHERE status = 'hollow')            AS hollow_count
        FROM scheduler_runs
        GROUP BY task_id, task_script, task_group;
        """,
    ),
    (
        8,
        "status_light: what Nova's own lamp shows and why (one row per change, seen_at bumped each run)",
        """
        CREATE TABLE IF NOT EXISTS status_light (
            id       BIGSERIAL PRIMARY KEY,
            at       TIMESTAMPTZ NOT NULL DEFAULT now(),   -- when this state began
            seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),   -- last run that confirmed it
            state    TEXT NOT NULL CHECK (state IN ('calm', 'attention', 'trouble')),
            reasons  JSONB NOT NULL DEFAULT '[]'::jsonb
        );
        """,
    ),
    (
        9,
        "Create workshop_sessions (workshop mode: one row per workshop, nothing else stores it)",
        """
        CREATE TABLE IF NOT EXISTS workshop_sessions (
            id          SERIAL PRIMARY KEY,
            channel     TEXT NOT NULL,          -- where it runs (a chat channel id, or cli-*)
            learner     TEXT NOT NULL,
            topic       TEXT NOT NULL,          -- agent_docs.doc_type taught from
            status      TEXT NOT NULL,          -- active | paused | ended | done
            state       JSONB NOT NULL,         -- problems, answers, correct/partial/incorrect, hints used
            started_at  BIGINT NOT NULL,
            updated_at  BIGINT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_workshop_open ON workshop_sessions (channel)
            WHERE status IN ('active', 'paused');
        """,
    ),
    (
        10,
        "status_light.prior: what the lamp showed before Nova took it, restored when she is calm again",
        "ALTER TABLE status_light ADD COLUMN IF NOT EXISTS prior JSONB;",
    ),
    (
        11,
        "research_runs: one row per on-demand research run (nova_research.py: report / storm)",
        """
        CREATE TABLE IF NOT EXISTS research_runs (
            id          BIGSERIAL PRIMARY KEY,
            at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            kind        TEXT NOT NULL,                       -- report | storm
            question    TEXT NOT NULL,
            backend     TEXT NOT NULL,                       -- tool + search + models used
            sources     JSONB NOT NULL DEFAULT '[]'::jsonb,  -- URLs read
            duration_s  REAL,
            path        TEXT,                                -- markdown file
            ok          BOOLEAN NOT NULL DEFAULT true,
            error       TEXT
        );
        """,
    ),
    (
        12,
        "status_light.help_called_at: when Nova asked for help aloud during a red episode (once per episode)",
        "ALTER TABLE status_light ADD COLUMN IF NOT EXISTS help_called_at TIMESTAMPTZ;",
    ),
    (
        13,
        "Reserved number, no schema change (workshop invalid-exercise state fits the existing JSONB)",
        "SELECT 1;",
    ),
    (
        14,
        "Field notebook: one small experiment at a time (notebook_experiments, notebook_observations)",
        """
        CREATE TABLE IF NOT EXISTS notebook_experiments (
            id            SERIAL PRIMARY KEY,
            channel       TEXT NOT NULL,
            question      TEXT NOT NULL,
            status        TEXT NOT NULL CHECK (status IN ('drafting', 'open', 'closed', 'abandoned')),
            state         JSONB NOT NULL,          -- prediction, what counts against it, stopping date, explanations
            closing_page  TEXT,
            summary       JSONB,                   -- coverage and per-sensor figures as computed at close
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            closed_at     TIMESTAMPTZ
        );
        -- one experiment at a time, enforced by the database and not only by the code
        CREATE UNIQUE INDEX IF NOT EXISTS notebook_one_open ON notebook_experiments ((1))
            WHERE status IN ('drafting', 'open');
        CREATE TABLE IF NOT EXISTS notebook_observations (
            id             BIGSERIAL PRIMARY KEY,
            experiment_id  INTEGER NOT NULL REFERENCES notebook_experiments(id),
            ts             TIMESTAMPTZ NOT NULL DEFAULT now(),
            kind           TEXT NOT NULL CHECK (kind IN ('note', 'explanation')),
            body           TEXT NOT NULL,
            value          DOUBLE PRECISION,
            unit           TEXT
        );
        CREATE INDEX IF NOT EXISTS notebook_obs_exp ON notebook_observations (experiment_id, ts);
        """,
    ),
    (
        15,
        "belief_attributions + beliefs.changed_by: who outside Nova changed a belief (peer attribution layer)",
        """
        -- beliefs.changed_by: NULL = revised alone, 'peer' = came from a belief_attributions row
        ALTER TABLE beliefs ADD COLUMN IF NOT EXISTS changed_by TEXT;
        CREATE TABLE IF NOT EXISTS belief_attributions (
            id              SERIAL PRIMARY KEY,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            status          TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'held', 'declined')),
            topic           TEXT NOT NULL,
            agent_kind      TEXT NOT NULL CHECK (agent_kind IN ('herd', 'jordan', 'reader')),
            agent_name      TEXT NOT NULL,
            channel         TEXT NOT NULL,
            message_ref     TEXT,                    -- a pointer to the one message, not a copy of it
            quote           TEXT CHECK (quote IS NULL OR length(quote) <= 240),
            believed_before TEXT NOT NULL,
            believes_now    TEXT NOT NULL,
            explanation     TEXT NOT NULL,
            practice_ref    TEXT,                    -- commit, doc or behaviour it changed, if any
            practice_note   TEXT,
            confirmed_by    TEXT CHECK (confirmed_by IS NULL OR confirmed_by IN ('evidence', 'jordan')),
            confirmed_at    TIMESTAMPTZ,
            prior_belief_id INTEGER REFERENCES beliefs(id),
            belief_id       INTEGER REFERENCES beliefs(id),
            CHECK (status <> 'held' OR confirmed_by IS NOT NULL)
        );
        CREATE INDEX IF NOT EXISTS idx_belief_attr_agent ON belief_attributions (lower(agent_name));
        """,
    ),
]


# ── Migration runner ──────────────────────────────────────────────────────────

async def get_applied(conn) -> set[int]:
    try:
        rows = await conn.fetch("SELECT migration_id FROM schema_migrations")
        return {r["migration_id"] for r in rows}
    except Exception:
        # Table doesn't exist yet — migration 1 will create it
        return set()


async def apply_migration(conn, mid: int, desc: str, sql: str):
    async with conn.transaction():
        for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
            await conn.execute(stmt)
        if mid > 1:  # migration 1 creates the table itself — record after
            await conn.execute(
                "INSERT INTO schema_migrations (migration_id, description, applied_at) "
                "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                mid, desc, int(time.time() * 1000),
            )
        else:
            # After creating the table, record migration 1
            await conn.execute(
                "INSERT INTO schema_migrations (migration_id, description, applied_at) "
                "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
                mid, desc, int(time.time() * 1000),
            )
    log(f"  Applied migration {mid}: {desc}", level=LOG_INFO, source="nova_ops_migrate")


async def run_migrations(check_only: bool = False, list_all: bool = False):
    try:
        import asyncpg
    except ImportError:
        log("asyncpg not installed: pip3 install asyncpg", level=LOG_ERROR, source="nova_ops_migrate")
        sys.exit(1)

    conn = await asyncpg.connect(DB_DSN)
    try:
        applied = await get_applied(conn)

        if list_all:
            print(f"{'ID':>4}  {'Status':<12}  Description")
            print("-" * 60)
            for mid, desc, _ in MIGRATIONS:
                status = "APPLIED" if mid in applied else "PENDING"
                print(f"{mid:>4}  {status:<12}  {desc}")
            return

        pending = [(mid, desc, sql) for mid, desc, sql in MIGRATIONS if mid not in applied]

        if not pending:
            log("nova_ops schema is up to date — no pending migrations", level=LOG_INFO, source="nova_ops_migrate")
            print("✓  All migrations applied. nova_ops schema is current.")
            return

        if check_only:
            print(f"Pending migrations ({len(pending)}):")
            for mid, desc, _ in pending:
                print(f"  [{mid}] {desc}")
            return

        log(f"Applying {len(pending)} migration(s)...", level=LOG_INFO, source="nova_ops_migrate")
        for mid, desc, sql in pending:
            await apply_migration(conn, mid, desc, sql)

        print(f"✓  Applied {len(pending)} migration(s). nova_ops schema is current.")

    finally:
        await conn.close()


def main():
    parser = argparse.ArgumentParser(description="Apply nova_ops schema migrations")
    parser.add_argument("--check", action="store_true", help="Show pending without applying")
    parser.add_argument("--list",  action="store_true", help="List all migrations and status")
    args = parser.parse_args()
    asyncio.run(run_migrations(check_only=args.check, list_all=args.list))


if __name__ == "__main__":
    main()
