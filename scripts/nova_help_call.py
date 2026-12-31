#!/usr/bin/env python3
"""
nova_help_call.py — when the status lamps are truly red, Nova asks for help out loud.

Jordan 2026-12-30: "If it is a true 'red' emergency, have Nova ask for help in her voice only
through the office and outdoor homepods. ...And only from 10am to 10pm."

  true red   the lamps have been red for SUSTAINED_MIN minutes without a break (a blip is not one)
  once       one call per red episode; if it started at night she asks at 10:00 if still red
  where      SPEAKERS only (office + outdoor HomePods), over AirPlay, straight from this node
  her voice  a clip rendered ahead of time, because the voice model may be part of what is down

The clip and the AirPlay path are the door chime's (nova_door_chime.py): same voice, same
Whisper back-check, same volume restore. Started by nova_status_light.py on every red run;
all the gating is here. If every Nova node is dead the bridge still turns the lamps red, but
nobody is left to speak.

Usage:
  nova_help_call.py             # speak if due (red long enough, in hours, not yet asked)
  nova_help_call.py --status    # print whether a call is due and why
  nova_help_call.py --render    # build the clip (run on a node with the voice model)
  nova_help_call.py --test      # play the clip on the speakers now

Written by Jordan Koch.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# ── Knobs ────────────────────────────────────────────────────────────────────
TEXT = "Little Mister, this is Nova. Something is wrong with me, and I need your help. Please check on me."
SUSTAINED_MIN = float(os.environ.get("NOVA_HELP_SUSTAINED_MIN", "10"))
HOURS = (10, 22)                      # local; speak only from 10:00 up to 22:00
VOLUME = int(os.environ.get("NOVA_HELP_VOLUME", "45"))   # tune by ear; the door chime uses 50
SPEAKERS = [{"name": "OfficePod", "host": "192.168.1.117", "entity": "media_player.officepod"},
            {"name": "Outpod", "host": "192.168.1.70", "entity": "media_player.outpod"}]
CLIP_DIR = Path(os.environ.get("NOVA_HELP_DIR", str(Path.home() / ".openclaw/voice_out/help")))
# ponytail: fixed addresses; the office HomePod moved .91 -> .117 on 2026-12-30 and the call went
# unheard. Reserve both in the router, or resolve by name if they move again.
HA = os.environ.get("NOVA_HA_URL", "http://192.168.1.6:8123")   # volume restore only; optional


# ── Pure logic ───────────────────────────────────────────────────────────────

def should_call(state: str, red_minutes: float | None, already_called: bool, hour: int) -> tuple[bool, str]:
    if state != "trouble":
        return False, "not red"
    if already_called:
        return False, "already asked during this red episode"
    if red_minutes is None or red_minutes < SUSTAINED_MIN:
        return False, f"red for {0 if red_minutes is None else int(red_minutes)} min, needs {int(SUSTAINED_MIN)}"
    if not HOURS[0] <= hour < HOURS[1]:
        return False, f"outside {HOURS[0]}:00-{HOURS[1]}:00"
    return True, f"red for {int(red_minutes)} min"


# ── Door-chime machinery, pointed at her clip ────────────────────────────────

def _chime():
    import nova_door_chime as dc
    dc.HOME, dc.CHIME, dc.HA = CLIP_DIR, CLIP_DIR / "tone.wav", HA
    dc.ANNOUNCE = {"help": TEXT}
    return dc


def render(force: bool = False) -> Path:
    dc = _chime()
    dc.prerender(force=force)
    return dc.clip("help")


def speak() -> tuple[list, list]:
    dc = _chime()
    if not dc.clip("help").exists():
        raise RuntimeError(f"no clip at {dc.clip('help')}: run --render on a node with the voice model")
    return dc.chime({"speakers": SPEAKERS, "volume": VOLUME}, "help")


# ── State ────────────────────────────────────────────────────────────────────

EPISODE_SQL = """
WITH streak AS (SELECT * FROM status_light
                WHERE id > (SELECT coalesce(max(id), 0) FROM status_light WHERE state <> 'trouble'))
SELECT (SELECT state FROM status_light ORDER BY id DESC LIMIT 1),
       (SELECT extract(epoch FROM now() - min(at)) / 60 FROM streak),
       (SELECT bool_or(help_called_at IS NOT NULL) FROM streak),
       (SELECT extract(epoch FROM now() - max(seen_at)) FROM status_light)
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.render:
        print(render(args.force))
        return 0
    if args.test:
        print(speak())
        return 0

    import nova_dsn
    conn = nova_dsn.pg_connect("nova_ops")
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(EPISODE_SQL)
    state, red_min, called, stale_s = cur.fetchone()
    if stale_s is not None and stale_s > 300:      # the lamp task stopped; its last word is not evidence
        state = "unknown"
    ok, why = should_call(state, None if red_min is None else float(red_min), bool(called),
                          time.localtime().tm_hour)
    print(f"{'calling' if ok else 'not calling'}: {why}")
    if args.status or not ok:
        return 0
    # Claim the episode first: two overlapping runs must not both speak.
    cur.execute("UPDATE status_light SET help_called_at = now() WHERE id = (SELECT max(id) FROM status_light) "
                "AND state = 'trouble' AND help_called_at IS NULL RETURNING id")
    if not cur.fetchone():
        return 0
    spoke, failed = speak()
    print(f"spoke on {spoke}; failed {failed}")
    return 0 if spoke else 1


if __name__ == "__main__":
    sys.exit(main())
