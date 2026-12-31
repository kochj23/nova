#!/usr/bin/env python3
"""
nova_status_light.py — one lamp that belongs to Nova and shows HER state.

  calm       (hands the lamp back: whatever it showed before she took it, or off)
  attention  amber      something wants Jordan when he has a minute
  trouble    red        she is degraded or down

Runs every minute from scheduler-core. It talks straight to the Hue bridge, so it
does not need the control-plane Mac: that machine being down is the main thing
this lamp reports.

Dead-man's switch: every run re-arms a timer that lives IN the Hue bridge. If
nothing re-arms it for DEADMAN_TIMER (every Nova node dead, or this task dead),
the bridge itself turns the lamp red. The lamp can say "down" when she cannot.

Usage:
  nova_status_light.py              # evaluate, set the lamp, re-arm the timer, record
  nova_status_light.py --dry-run    # evaluate and print; touch nothing
  nova_status_light.py --why        # last recorded state and its reasons
  nova_status_light.py --show trouble   # force a state on the lamp (testing)

Idea: Marey (herd), 2026-12-29. Written by Jordan Koch.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# ── Knobs ────────────────────────────────────────────────────────────────────
HUE_BRIDGE = os.environ.get("NOVA_HUE_BRIDGE", "192.168.1.152")   # same bridge as nova_hue.py
# Her lamps: the office only (Jordan 2026-12-30). "Office accent" is in the living room despite its
# name and is not hers. Matched by Hue name.
LIGHT_NAMES = [n.strip() for n in os.environ.get(
    "NOVA_STATUS_LIGHTS", "Office Lamp,Office Corner,Server closet,Office Desk Lamp").split(",") if n.strip()]
GROUP_NAME = "nova-status"            # bridge group of those lamps: one write, and one target for the timer

# Calibration: a real lamp renders colour off, so tune these by eye. xy = CIE 1931, bri 1-254.
# Calm has no look: she gives the lamp back to the house (Jordan 2026-12-30). The bridge
# timer still turns it red if she dies, so a quiet lamp is still an honest one.
LOOKS = {
    "attention": {"on": True, "xy": [0.50, 0.44], "bri": 150},   # 0.55,0.41 read as red on the Hue Play
    "trouble":   {"on": True, "xy": [0.69, 0.31], "bri": 254},
}

DEADMAN_NAME = "nova-status-deadman"
DEADMAN_TIMER = "PT00:05:00"          # bridge turns the lamp red this long after the last run

STUDIO_SCHEDULER = os.environ.get("NOVA_STUDIO_SCHEDULER", "http://192.168.1.6:37460")
CORE_SCHEDULER = os.environ.get("NOVA_CORE_SCHEDULER", "http://127.0.0.1:37464")
NODE_STALE_S = 600                    # node_status heartbeat older than this = node down
TELEMETRY_STALE_S = 1800              # newest telemetry.ha_sensors row older than this
JOURNAL_STALE_H = 24                  # no article written for this long = publishing stalled
AUTH_ERRORS_MIN = 3                   # model-auth failures in the last hour that mean "logged out"
SERVICE_DOWN_MIN = 15                 # a service with checks but no 'up' in this many minutes
# Nodes powered off on purpose overnight (bedroom quiet window); silent between these hours is
# not trouble. Outside the window they count like any other node.
PLANNED_OFF_NODES = set(filter(None, os.environ.get(
    "NOVA_LIGHT_PLANNED_OFF_NODES", "nova-core6,nova-core7").split(",")))
PLANNED_OFF_HOURS = (21.5, 11.0)      # local, start -> end across midnight
# Quarantined on purpose; never a reason. synology_monitor: the replica is powered off by design.
EXPECTED_QUARANTINE = {"synology_monitor"} | set(
    filter(None, os.environ.get("NOVA_LIGHT_EXPECTED_QUARANTINE", "").split(",")))


# ── Pure logic ───────────────────────────────────────────────────────────────

def decide(facts: dict) -> tuple[str, list[str]]:
    """facts -> (state, reasons). No I/O. A missing fact means "not measured", never "bad"."""
    trouble, attention = [], []
    off = PLANNED_OFF_NODES if facts.get("planned_off_window") else set()
    stale_nodes = [n for n in facts.get("stale_nodes") or [] if n not in off]
    # llm:* are single model backends behind the inference router. One of them slow or busy is
    # normal load (the probe calls >30 s "down"), and the router fails over; not her being down.
    down_services = [s for s in facts.get("down_services") or []
                     if s.split("@")[-1].split("/")[0] not in off and not s.startswith("llm:")]

    if not facts.get("pg_ok", True):
        trouble.append("database unreachable")
    if not facts.get("studio_scheduler_ok", True):
        trouble.append("control-plane scheduler unreachable")
    if stale_nodes:
        trouble.append("no heartbeat: " + ", ".join(sorted(stale_nodes)))
    age = facts.get("telemetry_age_s")
    if age is not None and age > TELEMETRY_STALE_S:
        trouble.append(f"telemetry stale ({int(age // 60)} min)")
    if facts.get("auth_errors", 0) >= AUTH_ERRORS_MIN:
        trouble.append(f"model sign-in failing ({facts['auth_errors']} errors in the last hour)")
    jage = facts.get("journal_age_h")
    if jage is not None and jage > JOURNAL_STALE_H:
        trouble.append(f"journal stalled ({int(jage)} h since the last article)")
    if down_services:
        trouble.append("services down: " + ", ".join(sorted(down_services)))
    for name, state in sorted((facts.get("slo_states") or {}).items()):
        if state == "page":
            trouble.append(f"SLO burning: {name}")
        elif state == "ticket":
            attention.append(f"SLO slow burn: {name}")
    for sev, title in facts.get("open_incidents") or []:
        (trouble if sev == "critical" else attention).append(f"open incident: {title}")

    if facts.get("pending_approvals"):
        attention.append(f"{facts['pending_approvals']} action(s) waiting for approval")
    if facts.get("pending_proposals"):
        attention.append(f"{facts['pending_proposals']} proposal(s) waiting for a decision")
    quarantined = sorted(set(facts.get("quarantined") or []) - EXPECTED_QUARANTINE)
    if quarantined:
        attention.append("quarantined tasks: " + ", ".join(quarantined))

    if trouble:
        return "trouble", trouble + attention
    if attention:
        return "attention", attention
    return "calm", []


# ── Fact gathering (each source is something Nova already records) ───────────

def _http_json(url: str, timeout: float = 6):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def _quarantined(base: str) -> list[str]:
    tasks = _http_json(base + "/tasks")
    tasks = tasks.get("tasks", tasks)
    return [n for n, t in tasks.items() if t.get("quarantined")]


PG_FACTS = {
    "stale_nodes": (
        "SELECT coalesce(array_agg(node_name), '{}') FROM node_status "
        f"WHERE last_heartbeat < now() - interval '{NODE_STALE_S} seconds'"),
    "telemetry_age_s": "SELECT extract(epoch FROM now() - max(ts)) FROM telemetry.ha_sensors",
    "auth_errors": (
        "SELECT count(*) FROM scheduler_runs WHERE started_at > (extract(epoch FROM now()) - 3600) * 1000 "
        "AND error_tail ~* 'failed to authenticate|not logged in|oauth token|authentication_error'"),
    "journal_age_h": (
        "SELECT extract(epoch FROM now() - max(at)) / 3600 FROM journal_publish_log WHERE event = 'written'"),
    "down_services": (
        "SELECT coalesce(array_agg(s), '{}') FROM (SELECT service_name || '@' || node_name AS s "
        f"FROM health_checks WHERE checked_at > now() - interval '{SERVICE_DOWN_MIN} minutes' "
        # ponytail: 'deaf' (probe timed out) alone is a busy model server, not an outage; need a real 'down'
        "GROUP BY 1 HAVING count(*) FILTER (WHERE status = 'up') = 0 "
        "AND count(*) FILTER (WHERE status = 'down') > 0) x"),
    "slo_states": (
        "SELECT coalesce(json_object_agg(name, state), '{}') FROM "
        "(SELECT DISTINCT ON (name) name, state FROM slo_status "
        " WHERE at > now() - interval '1 hour' ORDER BY name, at DESC) x"),
    "open_incidents": (
        # An escalation ("UNRESOLVED xN ... needs a PERMANENT fix") is a nag about past incidents,
        # not a fault happening now: amber, never red (Jordan 2026-12-30: red is for major alerts only).
        "SELECT coalesce(json_agg(json_build_array(CASE WHEN recurrence_key ~ ':incident_escalation$' "
        "THEN 'warning' ELSE severity END, title)), '[]') FROM telemetry.incidents "
        "WHERE status = 'open' AND acked_at IS NULL"),
    "pending_approvals": "SELECT count(*) FROM autonomy_pending WHERE status = 'pending'",
    "pending_proposals": "SELECT count(*) FROM coagency_proposals WHERE status = 'pending_human'",
}


def gather() -> tuple[dict, object]:
    """Returns (facts, pg connection or None). One failed source never hides the others."""
    import time
    t = time.localtime()
    hour = t.tm_hour + t.tm_min / 60
    facts: dict = {"quarantined": [],
                   "planned_off_window": hour >= PLANNED_OFF_HOURS[0] or hour < PLANNED_OFF_HOURS[1]}
    conn = None
    try:
        import nova_dsn
        conn = nova_dsn.pg_connect("nova_ops")
        conn.autocommit = True
        cur = conn.cursor()
        for key, sql in PG_FACTS.items():
            try:
                cur.execute(sql)
                val = cur.fetchone()[0]
                if isinstance(val, str):          # json columns arrive as text on some drivers
                    val = json.loads(val)
                facts[key] = float(val) if key.endswith(("_s", "_h")) and val is not None else val
            except Exception as e:                # a renamed table is a bug to log, not an outage
                print(f"[status_light] fact {key} failed: {e}", file=sys.stderr)
        facts["pg_ok"] = True
    except Exception as e:
        print(f"[status_light] database unreachable: {e}", file=sys.stderr)
        facts["pg_ok"] = False
        conn = None

    try:
        facts["quarantined"] += _quarantined(STUDIO_SCHEDULER)
        facts["studio_scheduler_ok"] = True
    except Exception:
        facts["studio_scheduler_ok"] = False
    try:
        facts["quarantined"] += _quarantined(CORE_SCHEDULER)
    except Exception as e:                        # we are usually run BY it; not a signal on its own
        print(f"[status_light] core scheduler not readable: {e}", file=sys.stderr)
    return facts, conn


# ── Hue bridge ───────────────────────────────────────────────────────────────

def _hue_key() -> str:
    key = os.environ.get("NOVA_HUE_API_KEY")
    if key:
        return key.strip()
    import nova_secrets
    return nova_secrets.get_secret("nova-hue-api-key").strip()


def _hue(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(
        f"http://{HUE_BRIDGE}/api/{_hue_key()}/{path}",
        data=json.dumps(body).encode() if body is not None else None, method=method)
    with urllib.request.urlopen(req, timeout=8) as r:
        out = json.loads(r.read())
    if isinstance(out, list) and any("error" in x for x in out):
        raise RuntimeError(f"Hue {method} /{path}: {[x['error'].get('description') for x in out if 'error' in x]}")
    return out


def light_ids() -> list[str]:
    """Reachable lamps of hers. An unplugged one is skipped, not fatal; none at all is an error."""
    lights = _hue("GET", "lights")
    ids = [lid for lid, l in lights.items()
           if l.get("name") in LIGHT_NAMES and l.get("state", {}).get("reachable", True)]
    if not ids:
        raise RuntimeError(f"none of the status lamps are reachable: {', '.join(LIGHT_NAMES)}")
    return sorted(ids, key=int)


def group_id(ids: list[str]) -> str:
    """The bridge group holding exactly her lamps, created or corrected as needed."""
    for gid, g in _hue("GET", "groups").items():
        if g.get("name") == GROUP_NAME:
            if sorted(g.get("lights", []), key=int) != ids:
                _hue("PUT", f"groups/{gid}", {"lights": ids})
            return gid
    return _hue("POST", "groups", {"name": GROUP_NAME, "type": "LightGroup", "lights": ids})[0]["success"]["id"]


def show(state: str, gid: str) -> None:
    _hue("PUT", f"groups/{gid}/action", LOOKS[state])


def _snapshot(lid: str) -> dict:
    st = _hue("GET", f"lights/{lid}")["state"]
    snap = {"on": st.get("on", False)}
    if snap["on"]:
        snap["bri"] = st.get("bri", 127)
        mode = st.get("colormode")
        if mode in ("xy", "ct") and st.get(mode) is not None:
            snap[mode] = st[mode]
    return snap


def _is_mine(snap: dict) -> bool:
    """Is the lamp showing one of her looks (e.g. the bridge timer fired while she was away)?"""
    xy = snap.get("xy")
    return bool(snap.get("on") and xy and any(
        abs(xy[0] - l["xy"][0]) < 0.03 and abs(xy[1] - l["xy"][1]) < 0.03
        and abs(snap.get("bri", l["bri"]) - l["bri"]) <= 3        # a warm scene sits near her amber; its brightness will not
        for l in LOOKS.values()))


def plan(state: str, last_state, prior: dict, now: dict) -> tuple[dict, dict]:
    """Pure. (per-lamp writes to make, prior to remember). prior/now: {lamp id: snapshot}.
    Calm gives back only the lamps still showing her look; one the house has since changed is
    left alone. While she holds them, a lamp found NOT showing her look means a scene or a
    person changed it since the last run: that becomes what she gives back (the bridge's v1
    API has no "current scene", so the lamp itself is the only record). last_state is unused
    now but kept for callers."""
    if state == "calm":
        writes = {}
        for lid, snap in now.items():
            if _is_mine(snap):
                back = prior.get(lid)
                writes[lid] = back if back and not _is_mine(back) else {"on": False}
        return writes, {}
    keep = dict(prior)
    for lid, snap in now.items():
        if not _is_mine(snap):
            keep[lid] = snap                      # what the house shows when she is not painting it
    return {}, keep


def apply(state: str, ids: list[str], gid: str, conn) -> dict | None:
    last_state, prior = None, {}
    if conn is not None:
        cur = conn.cursor()
        cur.execute("SELECT state, prior FROM status_light ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if row:
            last_state = row[0]
            prior = (json.loads(row[1]) if isinstance(row[1], str) else row[1]) or {}
            if "on" in prior:                     # pre-group rows stored one lamp's snapshot
                prior = {}
    writes, keep = plan(state, last_state, prior, {lid: _snapshot(lid) for lid in ids})
    for lid, body in writes.items():
        _hue("PUT", f"lights/{lid}/state", body)
    if state != "calm":
        show(state, gid)
    return keep or None


def arm_deadman(gid: str, timer: str = DEADMAN_TIMER) -> str:
    """(Re)start the bridge-side timer that turns the lamp red. One schedule, reused by name."""
    sched = {
        "name": DEADMAN_NAME,
        "description": "Nova stopped re-arming this: lamp goes red",
        "command": {"address": f"/api/{_hue_key()}/groups/{gid}/action", "method": "PUT",
                    "body": LOOKS["trouble"]},
        "localtime": timer, "status": "enabled", "autodelete": False,
    }
    mine = [sid for sid, s in _hue("GET", "schedules").items() if s.get("name") == DEADMAN_NAME]
    for extra in mine[1:]:                        # never leak schedules
        _hue("DELETE", f"schedules/{extra}")
    if mine:
        _hue("PUT", f"schedules/{mine[0]}", sched)   # writing localtime + enabled restarts the countdown
        return mine[0]
    return _hue("POST", "schedules", sched)[0]["success"]["id"]


# ── Record ───────────────────────────────────────────────────────────────────

def record(conn, state: str, reasons: list[str], prior: dict | None = None) -> None:
    """One row per CHANGE; every run only bumps seen_at on the newest row."""
    cur = conn.cursor()
    cur.execute("SELECT id, state, reasons FROM status_light ORDER BY id DESC LIMIT 1")
    last = cur.fetchone()
    if last:
        old = last[2] if isinstance(last[2], list) else json.loads(last[2] or "[]")
    if last and last[1] == state and old == reasons:
        cur.execute("UPDATE status_light SET seen_at = now(), prior = %s::jsonb WHERE id = %s",
                    (json.dumps(prior) if prior else None, last[0]))
    else:
        cur.execute("INSERT INTO status_light (state, reasons, prior) VALUES (%s, %s::jsonb, %s::jsonb)",
                    (state, json.dumps(reasons), json.dumps(prior) if prior else None))


def why() -> int:
    import nova_dsn
    cur = nova_dsn.pg_connect("nova_ops").cursor()
    cur.execute("SELECT state, reasons, at::timestamp(0), seen_at::timestamp(0) FROM status_light "
                "ORDER BY id DESC LIMIT 1")
    row = cur.fetchone()
    if not row:
        print("no state recorded yet")
        return 1
    reasons = row[1] if isinstance(row[1], list) else json.loads(row[1] or "[]")
    print(f"{row[0]} since {row[2]} (last confirmed {row[3]})")
    for r in reasons:
        print(f"  - {r}")
    return 0


def ask_for_help() -> None:
    """Red: hand over to nova_help_call.py, which decides whether this is a true emergency
    (sustained, 10:00-22:00, not yet asked) and speaks on the office and outdoor HomePods.
    Detached and best-effort: the lamp must never wait on, or fail because of, the voice."""
    import subprocess
    py = Path.home() / "pyatv-venv/bin/python"       # the AirPlay library lives in its own venv
    if not py.exists():
        return
    try:
        subprocess.Popen([str(py), str(Path(__file__).with_name("nova_help_call.py"))],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:
        print(f"[status_light] could not start the help call: {e}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--why", action="store_true")
    ap.add_argument("--show", choices=sorted(LOOKS))
    args = ap.parse_args()

    if args.why:
        return why()
    if args.show:
        show(args.show, group_id(light_ids()))
        return 0

    facts, conn = gather()
    state, reasons = decide(facts)
    print(f"{state}" + "".join(f"\n  - {r}" for r in reasons))
    if args.dry_run:
        return 0

    # Marey 2026-12-30: "the bridge is now the one thing that can lie for you." A dead bridge cannot
    # turn anything red, so losing it is itself trouble, recorded and spoken (the voice does not use it).
    prior, lamps_ok = None, True
    try:
        ids = light_ids()
        gid = group_id(ids)
        prior = apply(state, ids, gid, conn)
        arm_deadman(gid)
    except Exception as e:
        lamps_ok = False
        print(f"[status_light] lamps unreachable: {e}", file=sys.stderr)
        state, reasons = "trouble", ["status lamps or their bridge unreachable"] + reasons
    if conn is not None:
        record(conn, state, reasons, prior)
    if state == "trouble":
        ask_for_help()
    return 0 if lamps_ok else 1


if __name__ == "__main__":
    sys.exit(main())
