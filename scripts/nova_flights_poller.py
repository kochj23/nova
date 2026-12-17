#!/usr/bin/env python3
"""
nova_flights_poller.py — what's flying over the house (zip 91506, Burbank).

Polls the free adsb.lol feed (adsb.fi open data when that refuses) for aircraft over the zip, logs everything within
the low/overhead band to telemetry.overhead_flights, and pings Slack (via the
notification bus) for the interesting ones: helicopters, low passes, and any
emergency squawk. Arrival de-dup uses the table itself (no separate state).

Run on a schedule (launchd, every ~30s). Source-agnostic: swap FEED_URL for a
local dump1090 (http://host/data/aircraft.json) later for better coverage.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).parent))
try:
    from nova_notify import notify
except Exception:
    notify = None

import nova_dsn as _nova_dsn  # noqa: E402
DSN = _nova_dsn.pg_dsn("nova_ops")
# 91506 (Burbank) centroid + a radius that covers the zip.
LAT, LON, ZIP_RADIUS_NM = 34.169, -118.325, 3.0
ALT_CEILING_FT = 10000          # only low/overhead traffic (Jordan's pick)
LOW_PASS_FT, CLOSE_NM = 4000, 1.5   # a "low pass" = this low AND this close
# signalnoise: coalesce one aircraft's whole overflight into ONE alert. A single
# pass throws off several altitude samples (700/900/1200/1800 ft) and a circling
# helicopter lingers for minutes — the old 180s "fresh arrival" gate let each of
# those re-ping. We now suppress a repeat ping for the SAME hex within this
# cooldown, using the overhead_flights.notified column as crash-safe state.
NOTIFY_COOLDOWN_MIN = 45        # don't re-alert the same aircraft within this window
EMERGENCY_SQUAWKS = {"7500", "7600", "7700"}
FEED_URL = f"https://api.adsb.lol/v2/point/{LAT}/{LON}/{int(ZIP_RADIUS_NM)}"
FALLBACK_URL = f"https://opendata.adsb.fi/api/v2/lat/{LAT}/lon/{LON}/dist/{int(ZIP_RADIUS_NM)}"

# Friendly names for the type codes common over Burbank (fallback: the raw code).
TYPE_NAMES = {
    "AS50": "Airbus AS350", "EC30": "Airbus EC130", "B06": "Bell 206", "B407": "Bell 407",
    "B429": "Bell 429", "R44": "Robinson R44", "R66": "Robinson R66", "S76": "Sikorsky S-76",
    "H60": "Sikorsky Black Hawk", "AS65": "Airbus AS365", "EC45": "Airbus EC145", "MD50": "MD 500",
    "C172": "Cessna 172", "C152": "Cessna 152", "C182": "Cessna 182", "SR22": "Cirrus SR22",
    "PA28": "Piper Cherokee", "B738": "Boeing 737-800", "B739": "Boeing 737-900", "A320": "Airbus A320",
    "A319": "Airbus A319", "A321": "Airbus A321", "E75L": "Embraer E175", "CRJ2": "Bombardier CRJ200",
    "CRJ7": "Bombardier CRJ700", "CRJ9": "Bombardier CRJ900", "E145": "Embraer ERJ-145",
}
COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def compass(bearing):
    try:
        return COMPASS[int((float(bearing) + 22.5) % 360 // 45)]
    except (TypeError, ValueError):
        return "?"


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Nova/flights"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read())
    return d.get("ac") or d.get("aircraft") or []    # adsb.lol says "ac", adsb.fi says "aircraft"


def fetch():
    """Primary feed first; if it refuses (adsb.lol answered HTTP 429 to ~95% of polls from
    2026-12-10 on, which thinned the overhead log to a few rows an hour) ask the fallback,
    which serves the same readsb v2 fields."""
    try:
        return _get(FEED_URL)
    except Exception as primary_err:
        try:
            return _get(FALLBACK_URL)
        except Exception as fallback_err:
            raise RuntimeError(f"primary: {primary_err}; fallback: {fallback_err}") from fallback_err


def lookup_operator(hexid, cur):
    """hex -> registered owner/operator, cached in aircraft_registry (one API call per aircraft)."""
    cur.execute("SELECT operator FROM aircraft_registry WHERE hex = %s", (hexid,))
    row = cur.fetchone()
    if row is not None:                 # cached (operator may legitimately be NULL)
        return row[0]
    op = reg = mfr = typ = None
    cache_it = False
    try:
        req = urllib.request.Request(f"https://hexdb.io/api/v1/aircraft/{hexid}",
                                     headers={"User-Agent": "Nova/flights"})
        with urllib.request.urlopen(req, timeout=6) as r:
            d = json.loads(r.read())
        op = (d.get("RegisteredOwners") or "").strip() or None
        reg, mfr, typ = d.get("Registration"), d.get("Manufacturer"), d.get("Type")
        cache_it = True
    except urllib.error.HTTPError as e:
        cache_it = (e.code == 404)      # genuinely unknown -> cache NULL so we stop re-querying
    except Exception:
        cache_it = False                # network/5xx -> retry next pass, don't cache
    if cache_it:
        cur.execute(
            "INSERT INTO aircraft_registry (hex,registration,operator,manufacturer,type_desc) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (hex) DO UPDATE SET operator=EXCLUDED.operator, "
            "manufacturer=EXCLUDED.manufacturer, type_desc=EXCLUDED.type_desc, updated_at=now()",
            (hexid, reg, op, mfr, typ))
    return op


def main():
    try:
        aircraft = fetch()
    except Exception as e:
        print(f"[flights] feed unreachable: {e}", flush=True)
        return 0  # next poll will catch up; no retry loop needed

    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    cur = conn.cursor()
    logged = pinged = 0

    for a in aircraft:
        alt = a.get("alt_baro")
        if not isinstance(alt, (int, float)) or alt >= ALT_CEILING_FT:
            continue
        dst = a.get("dst")
        if not isinstance(dst, (int, float)) or dst > ZIP_RADIUS_NM:
            continue

        hexid = a.get("hex")
        is_heli = a.get("category") == "A7"
        squawk = a.get("squawk")
        tcode = (a.get("t") or "").strip()
        tname = TYPE_NAMES.get(tcode, tcode or "aircraft")
        comp = compass(a.get("dir"))
        callsign = (a.get("flight") or "").strip()
        reg = (a.get("r") or "").strip()
        operator = lookup_operator(hexid, cur)

        # Have we already pinged THIS aircraft recently? (overhead_flights.notified
        # is the crash-safe state — ponytail-approved, no side table.) One alert per
        # overflight; a lingering/circling hex won't re-ping until the cooldown lapses.
        cur.execute("SELECT 1 FROM telemetry.overhead_flights "
                    "WHERE hex=%s AND notified AND ts > now() - interval %s LIMIT 1",
                    (hexid, f"{NOTIFY_COOLDOWN_MIN} minutes"))
        recently_pinged = cur.fetchone() is not None

        emergency = squawk in EMERGENCY_SQUAWKS
        low_pass = isinstance(alt, (int, float)) and alt < LOW_PASS_FT and dst < CLOSE_NM
        # Emergency squawks always ping (rare + safety-critical); ambient heli/low
        # passes are coalesced to one per aircraft per cooldown.
        should_ping = emergency or ((is_heli or low_pass) and not recently_pinged)

        cur.execute(
            "INSERT INTO telemetry.overhead_flights "
            "(hex,callsign,registration,operator,aircraft_type,type_name,category,is_helicopter,alt_ft,gs_kt,"
            " track_deg,vert_rate,dist_nm,bearing_deg,compass,squawk,is_mlat,notified,raw) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (hexid, callsign, reg, operator, tcode, tname, a.get("category"), is_heli, int(alt),
             a.get("gs"), a.get("track"), a.get("baro_rate"), round(float(dst), 2), a.get("dir"),
             comp, squawk, bool(a.get("mlat")), should_ping, json.dumps(a)))
        logged += 1

        if should_ping and notify is not None:
            who = f"{tname}" + (f" — {operator}" if operator else "") + f" ({reg or callsign or hexid})"
            where = f"{int(alt)} ft, {round(float(dst),1)} NM {comp}"
            if emergency:
                title = f"🚨 EMERGENCY squawk {squawk} overhead — {who}"
                level = "warning"
            elif is_heli:
                title = f"🚁 {who} overhead — {where}"
                level = "info"
            else:
                title = f"✈️ Low pass — {who} — {where}"
                level = "info"
            meta = {"hex": hexid, "alt": int(alt), "dst": round(float(dst), 1)}
            if not emergency:  # reinforce the per-aircraft cooldown at the notifier too
                meta["dedup_window_s"] = NOTIFY_COOLDOWN_MIN * 60
            try:
                notify(title, body=f"{who} at {where}, {a.get('gs')} kt, heading {a.get('track')}°.",
                       level=level, category="flights", source="nova_flights_poller.py",
                       dedup_key=f"flight:{hexid}", meta=meta)
                pinged += 1
            except Exception as e:
                print(f"[flights] notify failed for {hexid}: {e}", flush=True)

    print(f"[flights] {logged} aircraft over 91506 (<{ALT_CEILING_FT}ft), {pinged} pinged.", flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
