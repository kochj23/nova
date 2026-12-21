#!/usr/bin/env python3
"""nova_automation_digest.py — weekly: what the automation engine did, and whether it worked.

For months the presence rule "fired" while every HomeKit write failed, and nobody could tell.
nova_automation_engine.py now reads each power write back and logs every rule firing as a
`FIRED {json}` line (rule, room, action, writes, confirmed, failed) in its own log. Once a week
this counts those lines per rule and sends ONE message through the notify bus: how often each
rule fired and how many of its writes were confirmed, failed, or were never read back.
It posts even when nothing fired: silence is what hid the failure the first time.

Runs on the Studio, where the engine's log lives. Scheduler task automation_digest, weekly.

  python3 nova_automation_digest.py [--days 7] [--dry-run]

Written by Jordan Koch.
"""
import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

LOG_FILE = Path.home() / ".openclaw/logs/nova_automation.log"
MARK = "] FIRED "
NOTIFY_ATTEMPTS = 3
COUNTS = ("fired", "writes", "confirmed", "failed")


def firings(lines, since: datetime) -> list:
    """The rule firings logged at or after `since`. The engine's stdout lands in the same file
    as its own log writes, so every line appears twice: identical records are counted once."""
    seen, out = set(), []
    for line in lines:
        _, mark, raw = line.partition(MARK)
        if not mark or raw in seen:
            continue
        seen.add(raw)
        try:
            rec = json.loads(raw)
            if datetime.fromisoformat(rec["ts"]) >= since:
                out.append(rec)
        except (ValueError, KeyError, TypeError):
            continue                                   # a torn or foreign line is not a firing
    return out


def summarize(recs) -> dict:
    """{rule: {"fired", "writes", "confirmed", "failed"}}"""
    out = defaultdict(lambda: dict.fromkeys(COUNTS, 0))
    for r in recs:
        row = out[str(r.get("rule", "?"))]
        row["fired"] += 1
        for k in COUNTS[1:]:
            row[k] += int(r.get(k) or 0)
    return dict(out)


def render(summary: dict, days: int) -> tuple:
    """(title, body) for the notify bus."""
    bad = sum(r["failed"] for r in summary.values())
    title = f"Automation engine, last {days} days: {sum(r['fired'] for r in summary.values())} rule firings"
    title += f", {bad} writes FAILED" if bad else ""
    if not summary:
        return title, "No rule fired. If the house was occupied this week, the engine is not seeing it."
    lines = []
    for rule, r in sorted(summary.items()):
        line = f"• {rule}: fired {r['fired']}"
        if r["writes"]:
            unverified = r["writes"] - r["confirmed"] - r["failed"]
            line += f" | {r['writes']} writes: {r['confirmed']} confirmed, {r['failed']} failed"
            line += f", {unverified} not read back" if unverified else ""
        lines.append(line)
    return title, "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true", help="print the digest, send nothing")
    args = ap.parse_args(argv)
    try:
        with open(LOG_FILE, errors="replace") as f:
            recs = firings(f, datetime.now() - timedelta(days=args.days))
    except OSError as e:
        print(f"[automation-digest] cannot read the engine log: {e}", file=sys.stderr)
        return 1
    title, body = render(summarize(recs), args.days)
    print(f"{title}\n{body}")
    if args.dry_run:
        return 0
    from nova_notify import notify
    for i in range(NOTIFY_ATTEMPTS):
        if notify(title, body=body, level="info", category="automation", source="nova_automation_digest.py",
                  dedup_key=f"automation-digest:{datetime.now():%Y-%m-%d}"):
            return 0
        if i < NOTIFY_ATTEMPTS - 1:
            time.sleep(2 ** i)
    print(f"[automation-digest] notify failed after {NOTIFY_ATTEMPTS} attempts", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
