#!/usr/bin/env python3
"""
nova_workshop.py — interactive workshop mode with teach-back.

A learner picks a topic (a reference doc Nova already holds). Nova asks one diagnostic
question, teaches ONE concept from the doc with its real sources, sets three exercises
(each answer picks the next: easier / same / harder), then a transfer problem in a new
context — the teach-back, where the learner explains or makes something. The close says
what the learner made and whether they needed fewer hints at the end than at the start.

  step(session, text, llm, doc) -> (reply, session)     pure; the model call is injected
  handle_message(channel, learner, text) -> reply|None  PG-backed entry for chat channels
  nova_workshop.py --cli --topic harmony                run one in a terminal

Learner commands at any time: hint, skip, pause, resume, end.

What is stored: correctness (correct / partial / incorrect) and hints used, per answer.
What is NOT stored or inferred: mood, confidence, engagement, effort. Session data lives
only in workshop_sessions — nothing here writes to memories, observations or any organ.

Written by Jordan Koch.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

EXERCISES = 3
DOC_CHARS = 70000          # whole reference doc goes to the model; the longest is ~65k chars
MADE_CHARS = 1200          # how much of the learner's transfer answer the summary quotes
JUDGMENTS = ("correct", "partial", "incorrect")
COMMANDS = ("hint", "skip", "pause", "resume", "end")
HELP = "_Say `hint`, `skip`, `pause` or `end` at any time._"
URL_RE = re.compile(r"https?://[^\s<>|)\]\"']+")

SYSTEM = (
    "You are running a short one-to-one text workshop. Teach only from the REFERENCE below. "
    "Be concrete and brief: plain sentences, no flattery, no filler. When you state a fact from "
    "the reference, cite the source the reference gives for it, with its URL copied exactly; "
    "never write a URL that is not in the reference. Judge only whether an answer is right — "
    "never comment on the learner's mood, confidence, effort or engagement. "
    "Reply with ONE JSON object and nothing else."
)

STAGES = {
    "diagnostic": (
        "Write one diagnostic question that shows what the learner already knows about this "
        "topic. It must be answerable in a sentence or two.\n"
        'JSON keys: "question".'
    ),
    "teach": (
        "The learner answered the diagnostic question. Pick ONE concept from the reference that "
        "fits what the answer shows they are missing or ready for. Teach it in under 150 words "
        "with at least one cited source from the reference. Then set exercise 1: a NEW problem "
        "that uses the concept (not a recall question, not the diagnostic again).\n"
        'JSON keys: "judgment" (correct|partial|incorrect, for the diagnostic answer), '
        '"concept" (a few words), "teaching", "problem".'
    ),
    "exercise": (
        "Judge the learner's answer to the current problem against the reference. Give feedback "
        "in under 80 words: say what is right, correct what is wrong, show the right answer if "
        "they missed it. Then set the next exercise on the same concept, as a NEW problem: "
        "harder if the answer was correct, same level from a different angle if partial, easier "
        "if incorrect or skipped.\n"
        'JSON keys: "judgment" (correct|partial|incorrect), "feedback", '
        '"level" (easier|same|harder), "problem".'
    ),
    "to_transfer": (
        "Judge the learner's answer to the current problem against the reference and give "
        "feedback in under 80 words. Then set the final TRANSFER problem: the same concept in a "
        "context the workshop has not used, where the learner must MAKE or EXPLAIN something of "
        "their own (for example write a short progression, pattern or plan and say why it works, "
        "or explain the concept to a beginner using a fresh example). No multiple choice.\n"
        'JSON keys: "judgment" (correct|partial|incorrect), "feedback", "problem".'
    ),
    "close": (
        "Judge the learner's answer to the transfer problem against the reference. Give feedback "
        "in under 100 words: what works in what they made, and one thing to fix or try next.\n"
        'JSON keys: "judgment" (correct|partial|incorrect), "feedback".'
    ),
    "hint": (
        "The learner asked for a hint on the current problem. Give one hint in under 40 words "
        "that moves them forward without giving the answer.\n"
        'JSON keys: "hint".'
    ),
}


# ── pure helpers ─────────────────────────────────────────────────────────────

def new_session(topic: str, title: str, channel: str = "cli", learner: str = "learner") -> dict:
    return {"id": None, "channel": channel, "learner": learner, "topic": topic, "title": title,
            "status": "active", "phase": "new", "exercise_n": 0, "concept": "", "problem": "",
            "hints": 0, "record": [], "made": ""}


def parse_json(raw: str) -> dict:
    """Tolerant: the first {...} object in the reply, else {}. Never raises."""
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    start = raw.find("{")
    while start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(raw[start:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        start = raw.find("{", start + 1)
    return {}


def strip_unsourced_urls(text: str, doc: str) -> str:
    """Remove any URL the model wrote that is not in the source doc."""
    def _keep(m):
        url = m.group(0).rstrip(".,;:")
        return m.group(0) if url in doc else "[link removed: not in the source]"
    return URL_RE.sub(_keep, text or "")


def _judgment(obj: dict) -> str:
    j = str(obj.get("judgment", "")).strip().lower()
    return j if j in JUDGMENTS else "ungraded"


def _text(obj: dict, key: str, doc: str) -> str:
    v = obj.get(key)
    return strip_unsourced_urls(v.strip(), doc) if isinstance(v, str) else ""


def _transcript(session: dict) -> str:
    lines = []
    for r in session["record"]:
        lines.append(f"[{r['kind']}] problem: {r['question']}")
        lines.append(f"  learner: {'(skipped)' if r.get('skipped') else r['answer']}"
                     f"  -> {r['judgment']}, hints used: {r['hints']}")
    return "\n".join(lines) or "(nothing yet)"


def _ask(llm, stage: str, session: dict, doc: str, answer: str = "") -> dict:
    user = (f"REFERENCE ({session['title']}):\n{doc[:DOC_CHARS]}\n\n"
            f"WORKSHOP SO FAR:\n{_transcript(session)}\n\n"
            f"CONCEPT BEING TAUGHT: {session['concept'] or '(not chosen yet)'}\n"
            f"CURRENT PROBLEM: {session['problem'] or '(none)'}\n"
            f"LEARNER'S ANSWER: {answer or '(none)'}\n\n"
            f"TASK: {STAGES[stage]}")
    try:
        return parse_json(llm(SYSTEM, user))
    except Exception as e:  # noqa: BLE001 — a model failure must not strand the session
        print(f"[nova_workshop] model call failed at {stage}: {e}", file=sys.stderr)
        return {}


def _kind(session: dict) -> str:
    return {"diagnostic": "diagnostic", "transfer": "transfer"}.get(
        session["phase"], f"exercise {session['exercise_n']}")


def summary(session: dict) -> str:
    """Plain close: what the learner made, and hints at the start vs the end. No scoring of the person."""
    ex = [r for r in session["record"] if r["kind"].startswith("exercise")]
    tr = [r for r in session["record"] if r["kind"] == "transfer"]
    lines = [f"*Workshop finished: {session['title']}*", f"Concept: {session['concept'] or 'n/a'}"]
    for r in ex + tr:
        res = "skipped" if r.get("skipped") else r["judgment"]
        lines.append(f"• {r['kind']}: {res}, {r['hints']} hint{'s' if r['hints'] != 1 else ''}")
    if session["made"]:
        lines.append(f"What you made:\n> " + session["made"][:MADE_CHARS].replace("\n", "\n> "))
    if ex and tr and not tr[0].get("skipped"):
        first, last = ex[0]["hints"], tr[0]["hints"]
        if last < first:
            lines.append(f"You needed less help at the end than at the start ({first} hints on exercise 1, {last} on the transfer problem).")
        elif last > first:
            lines.append(f"You needed more help at the end than at the start ({first} hints on exercise 1, {last} on the transfer problem).")
        else:
            lines.append(f"You used the same help at the end as at the start ({first} hints each).")
    return "\n".join(lines)


# ── the state machine ────────────────────────────────────────────────────────

def step(session: dict, text: str, llm, doc: str) -> tuple[str, dict]:
    """Advance one turn. Pure apart from the injected llm(system, user) -> str.
    A failed or malformed model reply leaves the session where it was."""
    s = json.loads(json.dumps(session))          # never mutate the caller's copy
    word = re.sub(r"^workshop\s+", "", (text or "").strip().lower())

    if s["status"] in ("ended", "done"):
        return "That workshop is over. Start another with `workshop <topic>`.", s
    if word == "end":
        s["status"] = "ended"
        return "Workshop ended.\n\n" + summary(s), s
    if s["status"] == "paused":
        if word != "resume":
            return "The workshop is paused. Say `workshop resume` to pick it up or `workshop end` to stop.", s
        s["status"] = "active"
        return f"Picking up where we stopped.\n\n*{_kind(s).capitalize()}:* {s['problem']}\n\n{HELP}", s
    if word == "pause":
        s["status"] = "paused"
        return "Paused. Say `workshop resume` when you want to go on.", s
    if word == "resume":
        return f"We are not paused.\n\n*{_kind(s).capitalize()}:* {s['problem']}", s

    if s["phase"] == "new":
        q = _text(_ask(llm, "diagnostic", s, doc), "question", doc)
        if not q:
            return "I could not start that workshop just now. Send `workshop " + s["topic"] + "` again in a minute.", s
        s.update(phase="diagnostic", problem=q)
        return (f"*Workshop: {s['title']}*\nOne question first, then one concept, three exercises "
                f"and a final problem where you make something. About twenty minutes.\n\n"
                f"*Diagnostic:* {q}\n\n{HELP}"), s

    if word == "hint":
        h = _text(_ask(llm, "hint", s, doc), "hint", doc)
        if not h:
            return "I could not produce a hint just now. Ask again, or say `skip`.", s
        s["hints"] += 1
        return f"*Hint:* {h}", s

    skipped = word == "skip"
    answer = "" if skipped else text.strip()
    if not skipped and not answer:
        return f"*{_kind(s).capitalize()}:* {s['problem']}", s

    phase = s["phase"]
    stage = {"diagnostic": "teach", "transfer": "close"}.get(phase) or (
        "to_transfer" if s["exercise_n"] >= EXERCISES else "exercise")
    out = _ask(llm, stage, s, doc, "(skipped)" if skipped else answer)
    nxt = _text(out, "problem", doc)
    if stage != "close" and not nxt:
        return ("I lost my thread on that one — nothing was recorded. Send your answer again, "
                "or say `skip`."), s
    if stage == "close" and not out:
        return "I lost my thread on that one — nothing was recorded. Send your answer again, or say `end`.", s

    s["record"].append({"kind": _kind(s), "question": s["problem"], "answer": answer,
                        "judgment": "ungraded" if skipped else _judgment(out),
                        "hints": s["hints"], "skipped": skipped})
    s["hints"] = 0
    feedback = _text(out, "feedback", doc)

    if stage == "teach":
        s.update(phase="exercise", exercise_n=1, problem=nxt, concept=str(out.get("concept", ""))[:120])
        return f"*Concept: {s['concept']}*\n{_text(out, 'teaching', doc)}\n\n*Exercise 1 of {EXERCISES}:* {nxt}", s
    if stage == "exercise":
        s.update(exercise_n=s["exercise_n"] + 1, problem=nxt)
        s["record"][-1]["next_level"] = str(out.get("level", ""))[:10]
        return f"{feedback}\n\n*Exercise {s['exercise_n']} of {EXERCISES}:* {nxt}".strip(), s
    if stage == "to_transfer":
        s.update(phase="transfer", problem=nxt)
        return f"{feedback}\n\n*Transfer problem (the last one — make something):* {nxt}".strip(), s
    # close
    s.update(status="done", phase="done", made=answer, problem="")
    return f"{feedback}\n\n{summary(s)}".strip(), s


# ── model + storage (the impure edge) ────────────────────────────────────────

def default_llm(system: str, user: str) -> str:
    """Claude via the subscription CLI (the path the journal writers use). ~10 calls per workshop."""
    from nova_claude_code import claude_generate
    return claude_generate(user, system=system, model="sonnet", timeout=180)


def router_llm(system: str, user: str) -> str:
    """The local chat path (inference router). Kept for comparison: see the agent_docs 'workshop' row."""
    import nova_llm
    return nova_llm.chat(user, system=system, intent="chat", max_tokens=700, temperature=0.3,
                         timeout=180, fmt="json")


def _conn():
    import nova_dsn
    c = nova_dsn.pg_connect("nova_ops")
    c.autocommit = True
    return c


def list_topics(cur) -> list[tuple[str, str]]:
    cur.execute("SELECT doc_type, coalesce(description, '') FROM agent_docs "
                "WHERE doc_type ~ '^music-theory-[0-9]' ORDER BY doc_type")
    return cur.fetchall()


def resolve_topic(cur, words: str):
    """(doc_type, title, content) for the best match, else None. Music-theory shelf first, then any doc by name."""
    want = set(re.findall(r"[a-z0-9]+", words.lower())) - {"the", "a", "on", "about", "and", "of"}
    if not want:
        return None
    best, score = None, 0
    for doc_type, desc in list_topics(cur):
        have = set(re.findall(r"[a-z0-9]+", f"{doc_type} {desc}".lower()))
        n = len(want & have)
        if n > score:
            best, score = doc_type, n
    if not best:
        slug = "-".join(re.findall(r"[a-z0-9]+", words.lower()))
        cur.execute("SELECT doc_type FROM agent_docs WHERE doc_type = %s OR doc_type ILIKE %s "
                    "ORDER BY (doc_type = %s) DESC, length(doc_type) LIMIT 1", (slug, f"%{slug}%", slug))
        row = cur.fetchone()
        best = row[0] if row else None
    if not best:
        return None
    cur.execute("SELECT doc_type, coalesce(description, doc_type), content FROM agent_docs WHERE doc_type = %s", (best,))
    return cur.fetchone()


def _load_open(cur, channel: str):
    cur.execute("SELECT id, state FROM workshop_sessions WHERE channel = %s AND status IN ('active','paused') "
                "ORDER BY id DESC LIMIT 1", (channel,))
    row = cur.fetchone()
    if not row:
        return None
    s = row[1] if isinstance(row[1], dict) else json.loads(row[1])
    s["id"] = row[0]
    return s


def _save(cur, s: dict) -> dict:
    now = int(time.time())
    if s.get("id") is None:
        cur.execute("INSERT INTO workshop_sessions (channel, learner, topic, status, state, started_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (s["channel"], s["learner"], s["topic"], s["status"], json.dumps(s), now, now))
        s["id"] = cur.fetchone()[0]
    else:
        cur.execute("UPDATE workshop_sessions SET status=%s, state=%s, updated_at=%s WHERE id=%s",
                    (s["status"], json.dumps(s), now, s["id"]))
    return s


def is_workshop_text(text: str) -> bool:
    return bool(re.match(r"^\s*workshop\b", text or "", re.I))


def handle_message(channel: str, learner: str, text: str, llm=None, conn=None):
    """Entry for chat channels. Returns the reply, or None when the message is not for a workshop
    (no active session here and it does not start with 'workshop') so the caller carries on as usual."""
    own = conn is None
    conn = conn or _conn()
    try:
        cur = conn.cursor()
        s = _load_open(cur, channel)
        starts = is_workshop_text(text)
        if not starts and (s is None or s["status"] != "active"):
            return None                      # a paused workshop does not capture ordinary chat
        arg = re.sub(r"^\s*workshop\b\s*", "", text, flags=re.I).strip() if starts else text

        if starts and arg.lower() in ("", "help", "list"):
            rows = "\n".join(f"• `{t}` — {d}" for t, d in list_topics(cur))
            cur_line = f"\nOpen here: *{s['title']}* ({s['status']})." if s else ""
            return (f"*Workshops*: `workshop <topic>` starts one (e.g. `workshop harmony`). "
                    f"Then `hint`, `skip`, `pause`, `workshop resume`, `end`.{cur_line}\n{rows}")
        if s is None:
            if arg.lower() in COMMANDS:
                return "There is no workshop open here. `workshop list` shows the topics."
            hit = resolve_topic(cur, arg)
            if not hit:
                return f"I do not hold a reference called \"{arg}\". `workshop list` shows what I can teach from."
            s = new_session(hit[0], hit[1].split(",")[0][:80], channel, learner)
            doc = hit[2]
        else:
            if starts and arg.lower() not in COMMANDS:
                return (f"A workshop on *{s['title']}* is already open here ({s['status']}). "
                        f"`workshop resume` or `workshop end` first.")
            cur.execute("SELECT content FROM agent_docs WHERE doc_type = %s", (s["topic"],))
            row = cur.fetchone()
            doc = row[0] if row else ""
        reply, s2 = step(s, arg, llm or default_llm, doc)
        if s2.get("id") is not None or s2["phase"] != "new":   # a start that never got its first question is not stored
            _save(cur, s2)
        return reply
    finally:
        if own:
            conn.close()


def main():
    ap = argparse.ArgumentParser(description="Nova workshop mode")
    ap.add_argument("--cli", action="store_true", help="run a workshop in this terminal (answers on stdin)")
    ap.add_argument("--topic", default="", help="topic words, e.g. 'harmony'")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--backend", choices=("claude", "router"), default="claude")
    ap.add_argument("--channel", default=f"cli-{int(time.time())}")
    a = ap.parse_args()
    llm = default_llm if a.backend == "claude" else router_llm
    if a.list or not a.cli:
        print(handle_message(a.channel, "cli", "workshop list", llm))
        return
    print("NOVA>", handle_message(a.channel, "cli", f"workshop {a.topic}", llm), "\n", flush=True)
    for line in sys.stdin:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        print("YOU>", line, flush=True)
        reply = handle_message(a.channel, "cli", line, llm)
        if reply is None:
            print("(no workshop open — done)")
            break
        print("NOVA>", reply, "\n", flush=True)


if __name__ == "__main__":
    main()
