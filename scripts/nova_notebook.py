#!/usr/bin/env python3
"""
nova_notebook.py — the field notebook: one small experiment, kept honestly.

Rockbot (herd), 2026-12-30: "a small experiment workbench ... a garden field notebook. Jordan
chooses a question, you help state a prediction and decide what would count against it, then
connect his explicitly entered observations with the weather and soil readings you already have.
Keep one small experiment open, with a stopping date and a closing page: what we predicted, what
happened, what remains uncertain. No automatic watering or other physical changes."

Rules this file enforces:
  - ONE experiment open at a time. Prediction and what-would-count-against are written down
    before any reading is shown. A stopping date is required.
  - Evidence is his own notes plus telemetry.weather and telemetry.soil, read-only. Nothing here
    touches a device.
  - A missing reading is printed as MISSING. Nothing is interpolated. Sensor coverage is on every
    summary.
  - Every number on a page is computed here. The model writes prose only; a sentence of its prose
    that states a number this code did not compute, or claims a cause, is removed and the removal
    is said.
  - Correlation is reported as correlation, with n. An observational notebook cannot show cause,
    and the page says so. "We cannot tell yet" is a valid ending.
  - No monitoring: the two notebook_* tables are the only place any of it is stored.

Chat:  notebook new <question> | note <text> [= <number> <unit>] | notebook explain <another explanation>
       notebook status | notebook close | notebook abandon
CLI:   nova_notebook.py --cli            (the same commands on stdin)

Written by Jordan Koch.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# ── Knobs ────────────────────────────────────────────────────────────────────
MAX_DAYS = 90                 # longest experiment; "one with no end is only a habit"
DAY_COVERAGE_MIN = 0.80       # a day counts toward a correlation only if both sensors covered this much of it
MIN_N = 5                     # fewer usable days than this: the page says "cannot tell yet", whatever the model thinks
NEAR_MIN = 10                 # a reading within this many minutes of a note is "at the time of" the note
HELP = ("`notebook new <question>` · `note <text>` (add `= 12 cm` for a measurement) · "
        "`notebook explain <another explanation>` · `notebook status` · `notebook close` · `notebook abandon`")
OBSERVATIONAL = ("This is an observational notebook. It can show that two things moved together; "
                 "it cannot show that one caused the other.")

SYSTEM = (
    "You are Nova, helping one person keep a small field notebook for an observational garden experiment. "
    "You never state a number: every figure is computed elsewhere and shown to the reader separately. "
    "You never claim that one thing causes another; this design can only show that things moved together. "
    "You say nothing about the person: not their mood, diligence, effort or habits. "
    "Reply with one JSON object and nothing else."
)

NUM_RE = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w])")
CAUSAL_RE = re.compile(r"\b(proves?|proved|proof that|confirms? that|caused by|is causing|causes|caused|because of the|due to the)\b", re.I)
NEGATION_RE = re.compile(r"\b(not|cannot|can't|no|never|neither|nor|without)\b", re.I)


# ── Pure helpers ─────────────────────────────────────────────────────────────

def parse_json(raw: str) -> dict:
    """Tolerant: fenced or wrapped JSON still parses; anything else is {} (never raises)."""
    if not isinstance(raw, str):
        return {}
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        obj = json.loads(m.group(0)) if m else {}
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def parse_stop(text: str, today: date) -> date | None:
    """'2027-01-15', 'in 10 days', '10 days', '2 weeks' -> a date after today and within MAX_DAYS."""
    t = (text or "").strip().lower()
    m = re.search(r"\d{4}-\d{2}-\d{2}", t)
    try:
        if m:
            d = date.fromisoformat(m.group(0))
        else:
            m = re.search(r"(\d+)\s*(day|week)", t)
            if not m:
                return None
            d = today + timedelta(days=int(m.group(1)) * (7 if m.group(2) == "week" else 1))
    except ValueError:
        return None
    return d if today < d <= today + timedelta(days=MAX_DAYS) else None


def parse_note(text: str) -> tuple[str, float | None, str]:
    """'bed looks dry = 12.5 cm' -> ('bed looks dry', 12.5, 'cm'). No '=' -> no number is assumed."""
    m = re.match(r"^(.*?)\s*=\s*(-?\d+(?:\.\d+)?)\s*([^\d\s][^\s]{0,15})?\s*$", text or "", re.S)
    if m and m.group(1).strip():
        return m.group(1).strip(), float(m.group(2)), (m.group(3) or "").strip()
    return (text or "").strip(), None, ""


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None                       # one side never varied: no correlation to report
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def _f(v, nd=1) -> str:
    return "MISSING" if v is None else f"{v:.{nd}f}"


def summarize(days: list[dict], sensors: list[str]) -> dict:
    """days: [{day, expected_min, weather_min, tmax, tmean, rain, soil: {sensor: {min, first, last}}}].
    Returns coverage per source, per-day rows, and per-sensor drying-vs-heat correlation.
    A day with no rows for a source has that source's values as None: MISSING, never filled in."""
    expected = sum(d["expected_min"] for d in days) or 0
    cov = {"weather": (sum(d.get("weather_min") or 0 for d in days) / expected) if expected else 0.0}
    out_days, per_sensor = [], {}
    for s in sensors:
        cov[s] = (sum((d["soil"].get(s) or {}).get("min") or 0 for d in days) / expected) if expected else 0.0
        xs, ys, rain_days, rose_days = [], [], 0, 0
        for d in days:
            so = d["soil"].get(s) or {}
            if d["expected_min"] < 1440 * DAY_COVERAGE_MIN:
                continue                          # an incomplete day (the first or last of the period) is not comparable
            w_ok = (d.get("weather_min") or 0) / d["expected_min"] >= DAY_COVERAGE_MIN
            s_ok = (so.get("min") or 0) / d["expected_min"] >= DAY_COVERAGE_MIN
            if not (w_ok and s_ok) or d.get("tmax") is None or so.get("first") is None:
                continue
            drop = so["first"] - so["last"]      # positive = the bed dried over the day
            xs.append(d["tmax"]); ys.append(drop)
            rain_days += 1 if (d.get("rain") or 0) > 0 else 0
            rose_days += 1 if drop < 0 else 0
        # Rain or watering swamps drying, so the same figures are also given for the days moisture did not rise.
        dry = [(x, y) for x, y in zip(xs, ys) if y >= 0]
        per_sensor[s] = {"n": len(xs), "r": pearson(xs, ys), "rain_days": rain_days, "rose_days": rose_days,
                         "mean_drop": (sum(ys) / len(ys)) if ys else None,
                         "dry_n": len(dry), "dry_r": pearson([x for x, _ in dry], [y for _, y in dry]),
                         "dry_mean_drop": (sum(y for _, y in dry) / len(dry)) if dry else None}
    for d in days:
        row = {"day": d["day"], "tmax": d.get("tmax"), "rain": d.get("rain"),
               "weather_cov": ((d.get("weather_min") or 0) / d["expected_min"]) if d["expected_min"] else 0.0, "soil": {}}
        for s in sensors:
            so = d["soil"].get(s) or {}
            row["soil"][s] = {"first": so.get("first"), "last": so.get("last"),
                              "cov": ((so.get("min") or 0) / d["expected_min"]) if d["expected_min"] else 0.0}
        out_days.append(row)
    return {"coverage": cov, "days": out_days, "sensors": per_sensor, "expected_min": expected}


def render_evidence(summary: dict, sensors: list[str], last_heard: dict | None = None) -> str:
    """The numbers block. Code writes every figure on a page; the model never does."""
    cov = summary["coverage"]
    lines = ["*Sensor coverage for the period* (share of minutes with a reading):",
             "• weather station: " + f"{cov['weather'] * 100:.0f}%"]
    for s in sensors:
        tail = ""
        if cov[s] == 0 and last_heard and last_heard.get(s):
            tail = f" (silent; last heard {last_heard[s]})"
        lines.append(f"• {s}: {cov[s] * 100:.0f}%{tail}")
    lines.append("")
    lines.append("*Day by day* (high °F · rain in · soil moisture % at start→end of day):")
    for d in summary["days"]:
        bits = [f"high {_f(d['tmax'])}", f"rain {_f(d['rain'], 2)}"]
        for s in sensors:
            so = d["soil"][s]
            bits.append(f"{s} " + ("MISSING" if so["first"] is None else f"{_f(so['first'])}→{_f(so['last'])}"))
        partial = "" if d["weather_cov"] >= DAY_COVERAGE_MIN else f" · weather only {d['weather_cov'] * 100:.0f}% of the day"
        lines.append(f"• {d['day']}: " + " · ".join(bits) + partial)
    lines.append("")
    lines.append(f"*Daily drying against the day's high* (whole days only, and only where the weather station and "
                 f"the soil sensor each covered at least {DAY_COVERAGE_MIN * 100:.0f}% of the day; a positive "
                 f"correlation means more drying on hotter days):")
    for s in sensors:
        ps = summary["sensors"][s]
        if ps["n"] == 0:
            lines.append(f"• {s}: no usable days. MISSING.")
            continue
        nc = "not computable (too few days, or one side never changed)"
        r = nc if ps["r"] is None else f"{ps['r']:.2f}"
        dr = nc if ps["dry_r"] is None else f"{ps['dry_r']:.2f}"
        lines.append(f"• {s}, all usable days: correlation {r} over n={ps['n']} days; mean daily change {_f(None if ps['mean_drop'] is None else -ps['mean_drop'])} points; "
                     f"rain on {ps['rain_days']} of those days; moisture rose on {ps['rose_days']} "
                     f"(rain or watering would do that).")
        lines.append(f"• {s}, only the days moisture did not rise: correlation {dr} over n={ps['dry_n']} days; "
                     f"mean daily drop {_f(ps['dry_mean_drop'])} points.")
    return "\n".join(lines)


def allowed_numbers(*texts: str) -> set[str]:
    out = set()
    for t in texts:
        for n in NUM_RE.findall(t or ""):
            out.add(n.lstrip("-"))
            try:
                out.add(f"{abs(float(n)):g}")
            except ValueError:
                pass
    return out


def check_prose(text: str, allowed: set[str]) -> tuple[str, int]:
    """Drop any sentence that states a number not in `allowed`, or asserts a cause. Returns (text, removed).
    ponytail: sentence split and a causal-word list with a negation escape, not a parser. A page is
    better short than wrong; the count of removals is always shown to the reader."""
    kept, removed = [], 0
    for sent in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        if not sent:
            continue
        nums = [n.lstrip("-") for n in NUM_RE.findall(sent)]
        bad_num = any(n not in allowed and f"{float(n):g}" not in allowed for n in nums)
        causal = bool(CAUSAL_RE.search(sent)) and not NEGATION_RE.search(sent)
        if bad_num or causal:
            removed += 1
        else:
            kept.append(sent)
    return " ".join(kept), removed


def can_tell(summary: dict) -> bool:
    """Is there enough data for anything but 'we cannot tell yet'? Decided here, not by the model."""
    return any(ps["dry_n"] >= MIN_N and ps["dry_r"] is not None for ps in summary["sensors"].values())


def closing_page(exp: dict, evidence: str, summary: dict, notes: list[str], model: dict) -> str:
    allowed = allowed_numbers(evidence, exp["question"], exp.get("prediction", ""), exp.get("against", ""),
                              exp.get("stop_date", ""), *notes, *exp.get("explanations", []))
    verdict = str(model.get("verdict", "")).strip().lower()
    if verdict not in ("held", "counted against", "cannot tell yet") or not can_tell(summary):
        verdict = "cannot tell yet"
    removed = 0
    parts = {}
    for key in ("what_happened", "uncertain", "next_observation"):
        parts[key], n = check_prose(str(model.get(key, "") or ""), allowed)
        removed += n
    others = []
    for o in (model.get("other_explanations") or [])[:4]:
        txt, n = check_prose(str(o), allowed)
        removed += n
        if txt:
            others.append(txt)
    L = [f"*Field notebook: closing page*", f"*Question:* {exp['question']}"]
    if exp.get("backdated"):
        L.append("_Backdated run: the prediction was written after these readings already existed._")
    L += ["", "*What we predicted*", exp.get("prediction", ""), f"_What would count against it:_ {exp.get('against', '')}",
          "", "*What happened*", evidence, ""]
    if notes:
        L += ["*His notes, with the readings at the time*"] + [f"• {n}" for n in notes] + [""]
    if parts["what_happened"]:
        L += [parts["what_happened"], ""]
    L += [f"*Against the prediction:* {verdict}.",
          "" if can_tell(summary) else f"_Fewer than {MIN_N} usable dry days for every sensor, so the notebook does not judge it._",
          "", "*Other explanations still standing*"]
    L += [f"• {e} (recorded during the experiment)" for e in exp.get("explanations", [])]
    L += [f"• {o} (suggestion)" for o in others]
    if not exp.get("explanations") and not others:
        L.append("• none recorded")
    L += ["", "*What remains uncertain*", parts["uncertain"] or "Not stated.",
          "", "*The observation that would help next*", parts["next_observation"] or "Not stated.",
          "", f"_{OBSERVATIONAL}_"]
    if removed:
        L.append(f"_{removed} sentence(s) were removed from this page: they stated a figure I did not compute, or claimed a cause._")
    return "\n".join(x for i, x in enumerate(L) if not (x == "" and i and L[i - 1] == ""))


# ── State machine (pure: no clock, no database, no model of its own) ─────────

def new_experiment(question: str, channel: str, today: date) -> dict:
    return {"id": None, "channel": channel, "question": question.strip(), "status": "drafting",
            "phase": "prediction", "prediction": "", "against": "", "stop_date": "",
            "start_date": today.isoformat(), "explanations": [], "backdated": False}


def _nudge(llm, kind: str, exp: dict, text: str) -> str:
    """One optional sentence of wording help. His words are stored as he wrote them either way."""
    ask = {"prediction": "Is this prediction specific enough that an observation could disagree with it? "
                         "If not, say in one sentence what is missing. If it is, return an empty note.",
           "against": "Would this observation, if seen, really count against the prediction? "
                      "If it could not, say why in one sentence. If it would, return an empty note."}[kind]
    try:
        obj = parse_json(llm(SYSTEM, f"Question: {exp['question']}\nPrediction: {exp.get('prediction') or text}\n"
                                     f"Text to consider: {text}\n\n{ask}\nReturn {{\"note\": \"...\"}}"))
        note, _ = check_prose(str(obj.get("note", "") or ""), allowed_numbers(exp["question"], text, exp.get("prediction", "")))
        return note[:300]
    except Exception:
        return ""


def step(exp: dict, text: str, llm, today: date) -> tuple[str, dict]:
    """The guided start: prediction -> what would count against it -> stopping date -> open.
    Returns (reply, experiment). Never raises on model failure."""
    e = json.loads(json.dumps(exp))
    t = (text or "").strip()
    if e["phase"] == "prediction":
        if not t:
            return "*Prediction.* Before we look at anything: what do you expect to see? One or two sentences.", e
        e["prediction"] = t
        e["phase"] = "against"
        nudge = _nudge(llm, "prediction", e, t)
        return ((f"_{nudge}_\n\n" if nudge else "") +
                "Written down. *What would count against it?* Name the observation that would make you say the prediction was wrong."), e
    if e["phase"] == "against":
        e["against"] = t
        e["phase"] = "stop"
        nudge = _nudge(llm, "against", e, t)
        return ((f"_{nudge}_\n\n" if nudge else "") +
                f"Written down. *Stopping date?* A date (`2027-01-15`) or a length (`14 days`), at most {MAX_DAYS} days out."), e
    if e["phase"] == "stop":
        d = parse_stop(t, today)
        if not d:
            return f"I need a stopping date after today and within {MAX_DAYS} days: `2027-01-15` or `14 days`.", e
        e.update(stop_date=d.isoformat(), phase="open", status="open")
        return (f"*The experiment is open until {d.isoformat()}.*\n*Question:* {e['question']}\n*Prediction:* {e['prediction']}\n"
                f"*Counts against it:* {e['against']}\n\nNo readings have been shown yet. {HELP}\n_{OBSERVATIONAL}_"), e
    return HELP, e


# ── Database edge (read-only on telemetry; writes only notebook_* tables) ────

def _conn():
    import nova_dsn
    c = nova_dsn.pg_connect("nova_ops")
    c.autocommit = True
    return c


def default_llm(system: str, user: str) -> str:
    from nova_claude_code import claude_generate
    return claude_generate(user, system=system, model="sonnet", timeout=180)


def _load_open(cur):
    cur.execute("SELECT id, state FROM notebook_experiments WHERE status IN ('drafting','open') ORDER BY id DESC LIMIT 1")
    row = cur.fetchone()
    if not row:
        return None
    e = row[1] if isinstance(row[1], dict) else json.loads(row[1])
    e["id"] = row[0]
    return e


def _save(cur, e: dict, page: str | None = None, summary: dict | None = None) -> dict:
    if e.get("id") is None:
        cur.execute("INSERT INTO notebook_experiments (channel, question, status, state) VALUES (%s,%s,%s,%s) RETURNING id",
                    (e["channel"], e["question"], e["status"], json.dumps(e)))
        e["id"] = cur.fetchone()[0]
    else:
        cur.execute("UPDATE notebook_experiments SET status=%s, state=%s, updated_at=now(), "
                    "closed_at = CASE WHEN %s IN ('closed','abandoned') THEN now() ELSE closed_at END, "
                    "closing_page = coalesce(%s, closing_page), summary = coalesce(%s::jsonb, summary) WHERE id=%s",
                    (e["status"], json.dumps(e), e["status"], page, json.dumps(summary) if summary else None, e["id"]))
    return e


def gather(cur, start: str, stop: str) -> tuple[dict, list[str], dict]:
    """Read weather + soil for [start, min(now, end of stop date)). Days with no rows stay empty: MISSING."""
    cur.execute("SELECT sensor, max(ts)::date FROM telemetry.soil GROUP BY 1 ORDER BY 1")
    last_heard = {r[0]: str(r[1]) for r in cur.fetchall()}
    sensors = sorted(last_heard)
    bounds = "%s::date::timestamptz", "least(now(), (%s::date + 1)::timestamptz)"
    cur.execute(f"SELECT d::date, greatest(0, extract(epoch FROM least({bounds[1]}, d + interval '1 day') - "
                f"greatest({bounds[0]}, d)) / 60) FROM generate_series(%s::date::timestamptz, "
                f"least(now(), (%s::date + 1)::timestamptz) - interval '1 second', interval '1 day') d ORDER BY 1",
                (stop, start, start, stop))
    days = {str(r[0]): {"day": str(r[0]), "expected_min": float(r[1]), "soil": {}} for r in cur.fetchall()}
    cur.execute(f"SELECT ts::date, count(DISTINCT date_trunc('minute', ts)), max(temp_f), avg(temp_f), max(rain_daily_in) "
                f"FROM telemetry.weather WHERE ts >= {bounds[0]} AND ts < {bounds[1]} GROUP BY 1", (start, stop))
    for d, m, tmax, tmean, rain in cur.fetchall():
        if str(d) in days:
            days[str(d)].update(weather_min=m, tmax=None if tmax is None else float(tmax),
                                tmean=None if tmean is None else float(tmean), rain=None if rain is None else float(rain))
    cur.execute(f"SELECT sensor, ts::date, count(DISTINCT date_trunc('minute', ts)), "
                f"(array_agg(moisture_pct ORDER BY ts))[1], (array_agg(moisture_pct ORDER BY ts DESC))[1] "
                f"FROM telemetry.soil WHERE ts >= {bounds[0]} AND ts < {bounds[1]} GROUP BY 1, 2", (start, stop))
    for s, d, m, first, last in cur.fetchall():
        if str(d) in days:
            days[str(d)]["soil"][s] = {"min": m, "first": first, "last": last}
    return summarize([days[k] for k in sorted(days)], sensors), sensors, last_heard


def _notes(cur, exp_id: int, sensors: list[str], kind: str = "note") -> list[str]:
    """Each note with the readings nearest to it (within NEAR_MIN minutes), or MISSING."""
    cur.execute("SELECT id, ts, body, value, unit FROM notebook_observations WHERE experiment_id=%s AND kind=%s ORDER BY ts",
                (exp_id, kind))
    out = []
    for oid, ts, body, value, unit in cur.fetchall():
        line = f"{ts:%Y-%m-%d %H:%M} — {body}" + (f" = {value:g} {unit}".rstrip() if value is not None else "")
        if kind == "note":
            near = "ts BETWEEN %s - interval '{0} minutes' AND %s + interval '{0} minutes' ORDER BY abs(extract(epoch FROM ts - %s)) LIMIT 1".format(NEAR_MIN)
            cur.execute(f"SELECT temp_f FROM telemetry.weather WHERE {near}", (ts, ts, ts))
            r = cur.fetchone()
            bits = [f"air {_f(None if not r or r[0] is None else float(r[0]))} °F"]
            for s in sensors:
                cur.execute(f"SELECT moisture_pct FROM telemetry.soil WHERE sensor=%s AND {near}", (s, ts, ts, ts))
                r = cur.fetchone()
                bits.append(f"{s} {_f(None if not r else r[0])}")
            line += "  [" + " · ".join(bits) + "]"
        out.append(line)
    return out


def is_notebook_text(text: str) -> bool:
    return bool(re.match(r"^\s*(notebook\b|note\s)", text or "", re.I))


def handle_message(channel: str, who: str, text: str, llm=None, conn=None, today: date | None = None,
                   backdate: str | None = None):
    """Entry for chat channels. Returns the reply, or None when the message is not for the notebook.
    An open experiment lasts days, so it does NOT capture ordinary chat: only `notebook ...` and
    `note ...` do. The three guided start-up answers are captured, in the channel that started it."""
    own = conn is None
    conn = conn or _conn()
    llm = llm or default_llm
    today = today or datetime.now().date()
    try:
        cur = conn.cursor()
        e = _load_open(cur)
        cmd = is_notebook_text(text)
        drafting_here = bool(e and e["status"] == "drafting" and e["channel"] == channel)
        if not cmd and not drafting_here:
            return None
        t = (text or "").strip()
        low = t.lower()

        if not cmd:                                   # an answer to a guided start-up prompt
            reply, e2 = step(e, t, llm, today)
            _save(cur, e2)
            return reply

        if re.match(r"note\s", low):
            if not e or e["status"] != "open":
                return None                           # "note to self ..." with nothing open is ordinary chat
            body, value, unit = parse_note(re.sub(r"^\s*note\s+", "", t, flags=re.I))
            if not body:
                return "A note needs some words: `note the east bed looks dry` or `note mulch depth = 5 cm`."
            cur.execute("INSERT INTO notebook_observations (experiment_id, kind, body, value, unit) VALUES (%s,'note',%s,%s,%s)",
                        (e["id"], body, value, unit))
            return "Noted." + _due(e, today)

        arg = re.sub(r"^\s*notebook\b\s*", "", t, flags=re.I).strip()
        verb, _, rest = arg.partition(" ")
        verb, rest = verb.lower(), rest.strip()

        if verb in ("", "help"):
            state = f"\nOpen: *{e['question']}* ({e['status']}, stops {e.get('stop_date') or 'not set yet'})." if e else "\nNothing is open."
            return f"*Field notebook.* One experiment at a time. {HELP}{state}"
        if verb == "new":
            if e:
                return (f"One experiment at a time, and *{e['question']}* is still {e['status']}. "
                        f"`notebook close` or `notebook abandon` it first.")
            if len(rest) < 8:
                return "What is the question? `notebook new does the east bed dry faster on hotter days`"
            e = new_experiment(rest, channel, today)
            if backdate:                               # proof runs only: the page will say so
                e.update(start_date=backdate, backdated=True)
            _save(cur, e)
            return f"*New experiment:* {e['question']}\n\n" + step(e, "", llm, today)[0]
        if not e:
            return "Nothing is open. `notebook new <question>` starts an experiment."
        if verb == "abandon":
            e["status"] = "abandoned"
            _save(cur, e)
            return f"Abandoned: *{e['question']}*. Its notes are kept; no closing page was written."
        if e["status"] == "drafting":
            return f"*{e['question']}* is still being set up. " + step(e, "", llm, today)[0] if e["phase"] == "prediction" \
                else f"*{e['question']}* is still being set up: answer the last question, or `notebook abandon`."
        if verb == "explain":
            if not rest:
                return "`notebook explain <another thing that could produce the same readings>`"
            e["explanations"].append(rest[:300])
            cur.execute("INSERT INTO notebook_observations (experiment_id, kind, body) VALUES (%s,'explanation',%s)", (e["id"], rest[:300]))
            _save(cur, e)
            return f"Kept as explanation {len(e['explanations'])}. It will be on the closing page." + _due(e, today)
        if verb == "status":
            summary, sensors, last_heard = gather(cur, e["start_date"], e["stop_date"])
            notes = _notes(cur, e["id"], sensors)
            return (f"*{e['question']}* — open since {e['start_date']}, stops {e['stop_date']}.\n*Prediction:* {e['prediction']}\n"
                    f"*Counts against it:* {e['against']}\n\n{render_evidence(summary, sensors, last_heard)}\n\n"
                    f"*Notes:* {len(notes)} · *Other explanations recorded:* {len(e['explanations'])}\n_{OBSERVATIONAL}_" + _due(e, today))
        if verb == "close":
            summary, sensors, last_heard = gather(cur, e["start_date"], e["stop_date"])
            evidence = render_evidence(summary, sensors, last_heard)
            notes = _notes(cur, e["id"], sensors)
            try:
                model = parse_json(llm(SYSTEM, _close_prompt(e, evidence, notes)))
            except Exception:
                model = {}
            page = closing_page(e, evidence, summary, notes, model)
            e["status"] = "closed"
            _save(cur, e, page=page, summary={k: summary[k] for k in ("coverage", "sensors")})
            return page
        return f"I do not know `notebook {verb}`. {HELP}"
    finally:
        if own:
            conn.close()


def _due(e: dict, today: date) -> str:
    return "\n_The stopping date has arrived: time to `notebook close`._" if e.get("stop_date") and today.isoformat() >= e["stop_date"] else ""


def _close_prompt(e: dict, evidence: str, notes: list[str]) -> str:
    return (f"Question: {e['question']}\nPrediction (written before any reading was shown): {e['prediction']}\n"
            f"What would count against it: {e['against']}\n\nEvidence, computed by code (do not repeat or restate any figure):\n{evidence}\n\n"
            "His notes:\n" + ("\n".join(notes) or "(none)") + "\n\nExplanations recorded during the experiment:\n" +
            ("\n".join(e.get("explanations") or []) or "(none)") +
            "\n\nReturn JSON with these keys. Use no digits anywhere. Claim no cause.\n"
            '{"verdict": "held" | "counted against" | "cannot tell yet",\n'
            ' "what_happened": "two or three plain sentences, in words only, on what the readings and notes show",\n'
            ' "uncertain": "what remains uncertain, including missing readings and anything that could explain the same pattern",\n'
            ' "next_observation": "the single observation that would help most next, and why",\n'
            ' "other_explanations": ["up to three other things that could produce the same readings"]}')


def main():
    ap = argparse.ArgumentParser(description="Nova field notebook")
    ap.add_argument("--cli", action="store_true", help="read notebook commands from stdin")
    ap.add_argument("--channel", default="cli")
    ap.add_argument("--backdate", default=None, metavar="YYYY-MM-DD",
                    help="proof runs only: start the window in the past (the page says it was backdated)")
    a = ap.parse_args()
    if not a.cli:
        print(handle_message(a.channel, "cli", "notebook"))
        return
    for line in sys.stdin:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        print("YOU>", line, flush=True)
        reply = handle_message(a.channel, "cli", line, backdate=a.backdate)
        print("NOVA>", reply if reply is not None else "(not a notebook message)", "\n", flush=True)


if __name__ == "__main__":
    main()
