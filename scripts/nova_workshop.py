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

Faulty questions are Nova's to own (Nova Scott, 2026-12-29: "invalid exercise, not incorrect
learner"):
  before a question is shown   check_music() verifies in CODE what it can (chord spellings, shared
                               tones, scale membership, interval size), then a second, separate model
                               call vets premises and answerability. A failure is regenerated (capped),
                               and past the cap a plain always-answerable question is used instead.
  after an answer              the grader may judge the QUESTION "invalid". It is withdrawn, left out of
                               the learner's results and hint comparison, and replaced (capped).
  "none" / "not enough information" are allowed answers and are correct when true.

What is stored: correctness (correct / partial / incorrect / invalid = the question was faulty)
and hints used, per answer.
What is NOT stored or inferred: mood, confidence, engagement, effort. Session data lives
only in workshop_sessions — nothing here writes to memories, observations or any organ.

Written by Jordan Koch.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

EXERCISES = 3
DOC_CHARS = 70000          # whole reference doc goes to the model; the longest is ~65k chars
MADE_CHARS = 1200          # how much of the learner's transfer answer the summary quotes
JUDGMENTS = ("correct", "partial", "incorrect", "invalid")   # invalid = the QUESTION was faulty
REGEN_CAP = 2              # regenerations per question before the plain fallback question is used
INVALID_CAP = 3            # withdrawn questions replaced per workshop; after that she moves on
QUOTE_MIN = 20             # shortest passage accepted as a verbatim quote of the source
# Deliberately unanswerable questions are a separate, labelled kind and OFF unless this is set.
ALLOW_UNANSWERABLE = os.environ.get("NOVA_WORKSHOP_UNANSWERABLE") == "1"
COMMANDS = ("hint", "skip", "pause", "resume", "end")
HELP = ("_Say `hint`, `skip`, `pause` or `end` at any time. If a question has no answer, "
        "`none` or `not enough information` is a fair answer._")
URL_RE = re.compile(r"https?://[^\s<>|)\]\"']+")

SYSTEM = (
    "You are running a short one-to-one text workshop. Teach only from the REFERENCE below. "
    "Be concrete and brief: plain sentences, no flattery, no filler. When you state a fact from "
    "the reference, cite the source the reference gives for it, with its URL copied exactly; "
    "never write a URL that is not in the reference. Every question you set must rest on true "
    "premises and have a defensible answer. \"None\" or \"not enough information\" is a correct "
    "answer whenever it is true. If, while judging, you find the PROBLEM itself was faulty (a false "
    "premise, or no defensible answer), the judgment is \"invalid\": say in the feedback what was "
    "wrong with the question, and never mark the learner down for it. "
    "Judge only whether an answer is right — "
    "never comment on the learner's mood, confidence, effort or engagement. "
    "Reply with ONE JSON object and nothing else."
)

CHECKS = (
    ' Also give "checks": a JSON list of the factual premises the problem relies on, so they can be '
    'verified in code; [] if none apply. Allowed shapes: '
    '{"type":"chord","name":"E7","notes":["E","G#","B","D"]}, '
    '{"type":"shared","chords":["Am","F"],"notes":["A","C"]}, '
    '{"type":"scale","root":"A","scale":"harmonic minor","notes":["A","B","C","D","E","F","G#"]}, '
    '{"type":"interval","from":"G#","to":"A","semitones":1}.'
    + (' You may make at most one problem deliberately unanswerable; mark it "unanswerable": true.'
       if ALLOW_UNANSWERABLE else ' Never set a deliberately unanswerable or trick question.')
)

STAGES = {
    "diagnostic": (
        "Write one diagnostic question that shows what the learner already knows about this "
        "topic. It must be answerable in a sentence or two.\n"
        'JSON keys: "question".' + CHECKS
    ),
    "teach": (
        "The learner answered the diagnostic question. Pick ONE concept from the reference that "
        "fits what the answer shows they are missing or ready for. Teach it in under 150 words "
        "with at least one cited source from the reference. Then set exercise 1: a NEW problem "
        "that uses the concept (not a recall question, not the diagnostic again).\n"
        'JSON keys: "judgment" (correct|partial|incorrect|invalid, for the diagnostic answer), '
        '"concept" (a few words), "teaching", "quote" (ONE passage copied word for word from the '
        'reference that supports the teaching; it is checked character by character), "problem".' + CHECKS
    ),
    "exercise": (
        "Judge the learner's answer to the current problem against the reference. Give feedback "
        "in under 80 words: say what is right, correct what is wrong, show the right answer if "
        "they missed it. Then set the next exercise on the same concept, as a NEW problem: "
        "harder if the answer was correct, same level from a different angle if partial, easier "
        "if incorrect or skipped.\n"
        'JSON keys: "judgment" (correct|partial|incorrect|invalid), "feedback", '
        '"level" (easier|same|harder), "problem".' + CHECKS
    ),
    "to_transfer": (
        "Judge the learner's answer to the current problem against the reference and give "
        "feedback in under 80 words. Then set the final TRANSFER problem: the same concept in a "
        "context the workshop has not used, where the learner must MAKE or EXPLAIN something of "
        "their own (for example write a short progression, pattern or plan and say why it works, "
        "or explain the concept to a beginner using a fresh example). No multiple choice.\n"
        'JSON keys: "judgment" (correct|partial|incorrect|invalid), "feedback", "problem".' + CHECKS
    ),
    "close": (
        "Judge the learner's answer to the transfer problem against the reference. Give feedback "
        "in under 100 words: what works in what they made, and one thing to fix or try next.\n"
        'JSON keys: "judgment" (correct|partial|incorrect|invalid), "feedback".'
    ),
    "hint": (
        "The learner asked for a hint on the current problem. Give one hint in under 40 words "
        "that moves them forward without giving the answer.\n"
        'JSON keys: "hint".'
    ),
    "vet": (
        "Check the QUESTION under CHECK before a learner sees it. Do not answer it for the learner. "
        "Using the reference and the standard facts of the subject: are all of its premises true? "
        "Does it have at least one defensible answer? Is the honest answer \"none\" or \"not enough "
        "information\"? Work the question through yourself before you decide.\n"
        'JSON keys: "premises_true" (true|false), "answerable" (true|false), '
        '"answer_is_none" (true|false), "reason" (under 30 words).'
    ),
    "regen": (
        "The question under CHECK was rejected before the learner saw it, for the reason given. "
        "Write a replacement of the kind named in KIND on the same concept (diagnostic: shows what "
        "the learner already knows; exercise: a new problem that uses the concept; transfer: the "
        "learner must make or explain something of their own in a fresh context). It must not "
        "repeat the fault.\n"
        'JSON keys: "problem".' + CHECKS
    ),
}


# ── pure helpers ─────────────────────────────────────────────────────────────

def new_session(topic: str, title: str, channel: str = "cli", learner: str = "learner") -> dict:
    return {"id": None, "channel": channel, "learner": learner, "topic": topic, "title": title,
            "status": "active", "phase": "new", "exercise_n": 0, "concept": "", "problem": "",
            "hints": 0, "record": [], "made": "", "withdrawn": 0, "regenerated": 0,
            "unanswerable": False}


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


def strip_links_not_in_source(text: str, doc: str) -> str:
    """Remove any URL the model wrote that is not in the source doc.
    This is a LINK check: it proves the link is present in the source, nothing more. It does not
    show that the source supports the sentence the link is attached to (Nova Scott, 2026-12-29).
    verified_quote() is the nearest thing here to a support check."""
    def _keep(m):
        url = m.group(0).rstrip(".,;:")
        return m.group(0) if url in doc else "[link removed: not in the source]"
    return URL_RE.sub(_keep, text or "")


def verified_quote(quote, doc: str) -> str:
    """The quote if it appears word for word in the source (whitespace aside), else "".
    Proves the passage exists in the source. Whether it supports the teaching is still judgment."""
    if not isinstance(quote, str):
        return ""
    norm = lambda t: re.sub(r"\s+", " ", t).strip()          # noqa: E731
    q = norm(quote).strip("\"'“”‘’ ")
    return q if len(q) >= QUOTE_MIN and q in norm(doc) else ""


# ── premises checked in code ─────────────────────────────────────────────────
# Small on purpose. It checks pitch-class arithmetic the music-theory references make cheap:
# chord spellings, tones shared between chords, scale membership, interval size. It does NOT
# check voice leading, function, rhythm, form, history, or anything in the other shelves; those
# go to the model vet. A premise it cannot parse is "unchecked", never "passed".

_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_NOTE = r"[A-G](?:##|bb|[#b♯♭x])?"
_QUAL = {  # chord quality -> semitones above the root
    "": (0, 4, 7), "maj": (0, 4, 7), "M": (0, 4, 7), "m": (0, 3, 7), "min": (0, 3, 7),
    "dim": (0, 3, 6), "°": (0, 3, 6), "aug": (0, 4, 8), "+": (0, 4, 8),
    "sus2": (0, 2, 7), "sus4": (0, 5, 7), "6": (0, 4, 7, 9), "m6": (0, 3, 7, 9),
    "7": (0, 4, 7, 10), "maj7": (0, 4, 7, 11), "M7": (0, 4, 7, 11), "m7": (0, 3, 7, 10),
    "min7": (0, 3, 7, 10), "m7b5": (0, 3, 6, 10), "ø": (0, 3, 6, 10), "ø7": (0, 3, 6, 10),
    "dim7": (0, 3, 6, 9), "°7": (0, 3, 6, 9), "mMaj7": (0, 3, 7, 11),
}
_SCALES = {
    "major": (0, 2, 4, 5, 7, 9, 11), "ionian": (0, 2, 4, 5, 7, 9, 11),
    "natural minor": (0, 2, 3, 5, 7, 8, 10), "minor": (0, 2, 3, 5, 7, 8, 10),
    "aeolian": (0, 2, 3, 5, 7, 8, 10), "harmonic minor": (0, 2, 3, 5, 7, 8, 11),
    "melodic minor": (0, 2, 3, 5, 7, 9, 11), "dorian": (0, 2, 3, 5, 7, 9, 10),
    "phrygian": (0, 1, 3, 5, 7, 8, 10), "lydian": (0, 2, 4, 6, 7, 9, 11),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10), "locrian": (0, 1, 3, 5, 6, 8, 10),
    "major pentatonic": (0, 2, 4, 7, 9), "minor pentatonic": (0, 3, 5, 7, 10),
    "blues": (0, 3, 5, 6, 7, 10),
}
_QUALS = "|".join(sorted((re.escape(q) for q in _QUAL if q), key=len, reverse=True))
_CHORD_RE = re.compile(rf"(?<![A-Za-z#♯♭])({_NOTE})({_QUALS})(?![A-Za-z0-9#♯♭])")
_BARE_RE = re.compile(rf"(?:(?<=\bto )|(?<=\band )|(?<=\bor )|(?<=[–—\-→>,/] )|(?<=[–—\-→>/]))({_NOTE})"
                      rf"(?=[\s,.;:?!)–—\-→/]|$)(?! (?:minor|major|natural|harmonic|melodic|note|string|flat|sharp)\b)")
_SPELL_RE = re.compile(rf"(?<![A-Za-z#♯♭])({_NOTE})({_QUALS})?\s*(?:\(|=|:|is spelled|spelled)\s*"
                       rf"((?:{_NOTE})(?:\s*[,–—\-\s]\s*(?:{_NOTE})){{2,4}})(?![A-Za-z])")
_SHARED_RE = re.compile(r"\b(share[sd]?|in common|common to|common (?:tone|note)s?|stays? put|stay(?:s|ed)? the same|"
                        r"remains? (?:in|the same)|is held|held over|appears? in both|belongs? to both)\b", re.I)
_OPEN_RE = re.compile(r"^\W*(?:do|does|did|is|are|can|could|whether)\b|\bany\b|\bif any\b", re.I)
_ALL_RE = re.compile(r"\b(both|all|each|every)\b", re.I)


def pc(note: str):
    """Pitch class 0-11 of a note name, or None."""
    m = re.fullmatch(rf"\s*({_NOTE})\s*", str(note))
    if not m:
        return None
    n = m.group(1)
    v = _PC[n[0]]
    for ch in n[1:]:
        v += {"#": 1, "♯": 1, "b": -1, "♭": -1, "x": 2}[ch]
    return v % 12


def chord_pcs(name: str):
    """Pitch-class set of a chord symbol (triads, sixths, sevenths), or None if not understood."""
    m = re.fullmatch(rf"\s*({_NOTE})(.*?)\s*", str(name))
    if not m or m.group(2) not in _QUAL:
        return None
    root = pc(m.group(1))
    return frozenset((root + i) % 12 for i in _QUAL[m.group(2)])


def _names(pcs) -> str:
    sharp = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    return " ".join(sharp[p] for p in sorted(pcs)) or "none"


def _chords_in(text: str) -> list[str]:
    """Chord symbols named in a piece of text, in order. A bare letter counts as a major triad only
    in list position (after 'to', 'and', a dash or a comma) and only when the text also names a
    chord with a quality, so prose like 'A leading tone' is not read as a chord."""
    found = [(m.start(), m.group(1) + m.group(2)) for m in _CHORD_RE.finditer(text)]
    if found:
        found += [(m.start(), m.group(1)) for m in _BARE_RE.finditer(text)]
    out = []
    for _, name in sorted(found):
        if name not in out:
            out.append(name)
    return out


def check_music(question: str, checks=None) -> tuple[bool, str, int]:
    """(ok, reason, how many premises were actually verified). Pure, no model.
    ok is False only when a premise is PROVABLY false; unparseable premises are skipped."""
    q = question or ""
    n = 0
    # 1. a spelling written out in the question: "E7 (E G# B D)"
    for m in _SPELL_RE.finditer(q):
        want = chord_pcs(m.group(1) + (m.group(2) or ""))
        got = {pc(x) for x in re.findall(_NOTE, m.group(3))}
        if want is None or None in got:
            continue
        n += 1
        if got != set(want):
            return False, (f"{m.group(1)}{m.group(2) or ''} is spelled {_names(want)}, "
                           f"not {_names(got)}"), n
    # 2. a question that asks for a tone shared between chords must have one
    all_chords = _chords_in(q)
    for sent in re.split(r"(?<=[.?!;:])\s+", q):
        if not _SHARED_RE.search(sent) or _OPEN_RE.search(sent):
            continue
        here = [c for c in _chords_in(sent) if c in all_chords] or []
        if len(here) >= 2:
            group = here
        elif _ALL_RE.search(sent) or len(all_chords) == 2:   # "in both", or only two chords in play
            group = here + [c for c in all_chords if c not in here]
        else:
            continue
        sets = [chord_pcs(c) for c in group]
        if len(group) < 2 or None in sets:
            continue
        n += 1
        if not frozenset.intersection(*sets):
            return False, (f"the question asks for a note shared by {', '.join(group)}, "
                           f"and they share none"), n
    # 3. premises the generator declared
    for c in checks if isinstance(checks, list) else []:
        if not isinstance(c, dict):
            continue
        t = c.get("type")
        try:
            if t == "chord":
                want, got = chord_pcs(c["name"]), {pc(x) for x in c["notes"]}
                if want is None or None in got:
                    continue
                n += 1
                if got != set(want):
                    return False, f"{c['name']} is spelled {_names(want)}, not {_names(got)}", n
            elif t == "shared":
                sets = [chord_pcs(x) for x in c["chords"]]
                got = {pc(x) for x in c.get("notes", [])}
                if len(sets) < 2 or None in sets or None in got:
                    continue
                n += 1
                want = frozenset.intersection(*sets)
                if got != set(want):
                    return False, (f"{', '.join(c['chords'])} share {_names(want)}, "
                                   f"not {_names(got)}"), n
            elif t == "scale":
                steps, root = _SCALES.get(str(c["scale"]).strip().lower()), pc(c["root"])
                got = {pc(x) for x in c["notes"]}
                if steps is None or root is None or None in got:
                    continue
                n += 1
                want = {(root + i) % 12 for i in steps}
                if got != want:
                    return False, f"{c['root']} {c['scale']} is {_names(want)}, not {_names(got)}", n
            elif t == "interval":
                a, b = pc(c["from"]), pc(c["to"])
                if a is None or b is None:
                    continue
                n += 1
                up = (b - a) % 12
                if int(c["semitones"]) % 12 not in (up, (12 - up) % 12):
                    return False, (f"{c['from']} to {c['to']} is {up} semitones up "
                                   f"({(12 - up) % 12} down), not {c['semitones']}"), n
        except (KeyError, TypeError, ValueError):
            continue
    return True, "", n


def _judgment(obj: dict) -> str:
    j = str(obj.get("judgment", "")).strip().lower()
    return j if j in JUDGMENTS else "ungraded"


def _text(obj: dict, key: str, doc: str) -> str:
    v = obj.get(key)
    return strip_links_not_in_source(v.strip(), doc) if isinstance(v, str) else ""


def _transcript(session: dict) -> str:
    lines = []
    for r in session["record"]:
        lines.append(f"[{r['kind']}] problem: {r['question']}")
        lines.append(f"  learner: {'(skipped)' if r.get('skipped') else r['answer']}"
                     f"  -> {r['judgment']}, hints used: {r['hints']}")
    return "\n".join(lines) or "(nothing yet)"


def _ask(llm, stage: str, session: dict, doc: str, answer: str = "", extra: str = "") -> dict:
    user = (f"REFERENCE ({session['title']}):\n{doc[:DOC_CHARS]}\n\n"
            f"WORKSHOP SO FAR:\n{_transcript(session)}\n\n"
            f"CONCEPT BEING TAUGHT: {session['concept'] or '(not chosen yet)'}\n"
            f"CURRENT PROBLEM: {session['problem'] or '(none)'}\n"
            f"LEARNER'S ANSWER: {answer or '(none)'}\n\n"
            + (f"{extra}\n\n" if extra else "") +
            f"TASK: {STAGES[stage]}")
    try:
        return parse_json(llm(SYSTEM, user))
    except Exception as e:  # noqa: BLE001 — a model failure must not strand the session
        print(f"[nova_workshop] model call failed at {stage}: {e}", file=sys.stderr)
        return {}


def fallback_question(kind: str, session: dict) -> str:
    """A plain question with no factual premise to get wrong. Used when regeneration hits its cap."""
    what = session.get("concept") or session.get("title") or "this topic"
    if kind == "diagnostic":
        return f"In a sentence or two, what do you already know about {what}?"
    if kind == "transfer":
        return (f"Make one short example of your own that uses {what}, and explain to a beginner "
                f"why it works.")
    return f"In your own words, explain {what} and give one example of your own."


def vet(llm, session: dict, doc: str, question: str, checks, kind: str,
        unanswerable: bool = False) -> tuple[bool, str]:
    """Is this question fit to show? Code first (provable), then a separate model call (opinion).
    A model that fails to answer leaves the question unvetted-but-shown: an outage must not
    stop the workshop, and the code check has still run."""
    ok, why, _ = check_music(question, checks)
    if not ok:
        return False, why
    v = _ask(llm, "vet", session, doc, extra=f"KIND: {kind}\nCHECK: {question}")
    flag = lambda k: str(v.get(k)).strip().lower()           # noqa: E731 — models send true or "true"
    if flag("premises_true") == "false":
        return False, str(v.get("reason") or "a premise is false")[:200]
    if flag("answerable") == "false":
        return False, str(v.get("reason") or "no defensible answer")[:200]
    if flag("answer_is_none") == "true" and not (unanswerable and ALLOW_UNANSWERABLE):
        return False, str(v.get("reason") or "the honest answer is 'none'")[:200]
    return True, ""


def vetted_question(llm, s: dict, doc: str, obj: dict, key: str, kind: str) -> str:
    """The question to show for this slot: the model's if it passes, else a regenerated one,
    else the plain fallback. "" only when the model gave no question at all. Counts regenerations
    in s (they describe Nova's questions, not the learner)."""
    q = _text(obj, key, doc)
    if not q:
        return ""
    for attempt in range(REGEN_CAP + 1):
        flagged = bool(obj.get("unanswerable")) and ALLOW_UNANSWERABLE
        ok, why = vet(llm, s, doc, q, obj.get("checks"), kind, flagged)
        if ok:
            s["unanswerable"] = flagged
            return q
        s["regenerated"] = s.get("regenerated", 0) + 1
        if attempt == REGEN_CAP:
            break
        obj = _ask(llm, "regen", s, doc, extra=f"KIND: {kind}\nCHECK: {q}\nREJECTED BECAUSE: {why}")
        q = _text(obj, "problem", doc)
        if not q:
            break
    s["unanswerable"] = False
    return fallback_question(kind, s)


def _kind(session: dict) -> str:
    return {"diagnostic": "diagnostic", "transfer": "transfer"}.get(
        session["phase"], f"exercise {session['exercise_n']}")


def summary(session: dict) -> str:
    """Plain close: what the learner made, and hints at the start vs the end. No scoring of the person."""
    valid = [r for r in session["record"] if r["judgment"] != "invalid"]   # a faulty question is hers
    ex = [r for r in valid if r["kind"].startswith("exercise")]
    tr = [r for r in valid if r["kind"] == "transfer"]
    lines = [f"*Workshop finished: {session['title']}*", f"Concept: {session['concept'] or 'n/a'}"]
    for r in ex + tr:
        res = "skipped" if r.get("skipped") else r["judgment"]
        lines.append(f"• {r['kind']}: {res}, {r['hints']} hint{'s' if r['hints'] != 1 else ''}")
    n_bad = len(session["record"]) - len(valid)
    if n_bad:
        lines.append(f"{n_bad} question{'s' if n_bad != 1 else ''} of mine {'were' if n_bad != 1 else 'was'} "
                     f"faulty and withdrawn. {'They are' if n_bad != 1 else 'It is'} not counted above.")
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
    for k, v in (("withdrawn", 0), ("regenerated", 0), ("unanswerable", False)):
        s.setdefault(k, v)                       # sessions opened before 2026-12-30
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
        q = vetted_question(llm, s, doc, _ask(llm, "diagnostic", s, doc), "question", "diagnostic")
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
    invalid = _judgment(out) == "invalid"
    kind = "transfer" if phase == "transfer" else "diagnostic" if phase == "diagnostic" else "exercise"
    # A faulty exercise or transfer problem is replaced in the same slot while the cap allows.
    replace = invalid and phase != "diagnostic" and s["withdrawn"] < INVALID_CAP
    if not replace and stage != "close" and not _text(out, "problem", doc):
        return ("I lost my thread on that one — nothing was recorded. Send your answer again, "
                "or say `skip`."), s
    if not replace and stage == "close" and not out:
        return "I lost my thread on that one — nothing was recorded. Send your answer again, or say `end`.", s

    entry = {"kind": _kind(s), "question": s["problem"], "answer": answer,
             "judgment": "invalid" if invalid else "ungraded" if skipped else _judgment(out),
             "hints": s["hints"], "skipped": skipped}
    if s["unanswerable"]:
        entry["unanswerable"] = True             # the labelled, deliberately unanswerable kind
    s["record"].append(entry)
    s["hints"] = 0
    feedback = _text(out, "feedback", doc)
    if invalid:
        s["withdrawn"] += 1
        feedback = ("That question was mine to get wrong, so it is withdrawn and does not count "
                    "for or against you. " + feedback).strip()
        if replace:
            fresh = _ask(llm, "regen", s, doc,
                         extra=f"KIND: {kind}\nCHECK: {s['problem']}\nREJECTED BECAUSE: {feedback[:300]}")
            s["problem"] = (vetted_question(llm, s, doc, fresh, "problem", kind)
                            or fallback_question(kind, s))
            label = ("Transfer problem (replacement)" if kind == "transfer"
                     else f"Exercise {s['exercise_n']} of {EXERCISES} (replacement)")
            return f"{feedback}\n\n*{label}:* {s['problem']}", s
        if phase != "diagnostic":
            feedback += (f" I have now withdrawn {s['withdrawn']} questions, so I will not replace "
                         f"this one; we move on with one exercise fewer.")
    nxt = "" if stage == "close" else vetted_question(llm, s, doc, out, "problem",
                                                      "transfer" if stage == "to_transfer" else "exercise")

    if stage == "teach":
        s.update(phase="exercise", exercise_n=1, problem=nxt, concept=str(out.get("concept", ""))[:120])
        quote = verified_quote(out.get("quote"), doc)
        src = (f"\n_The source, word for word:_ \"{quote}\"" if quote else
               "\n_I could not quote the source word for word for this, so treat it as my paraphrase._")
        lead = f"{feedback}\n\n" if invalid else ""
        return (f"{lead}*Concept: {s['concept']}*\n{_text(out, 'teaching', doc)}{src}"
                f"\n\n*Exercise 1 of {EXERCISES}:* {nxt}"), s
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
