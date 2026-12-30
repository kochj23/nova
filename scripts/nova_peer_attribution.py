#!/usr/bin/env python3
"""
nova_peer_attribution.py — who changed Nova's mind (2026-12-30).

Her belief ledger (nova_ops.beliefs, nova_beliefs.py) records what she believes and when a belief
is revised, but every revision so far is one she made alone, from what she read or did. A
correspondent put the gap plainly: when someone OUTSIDE her changes what she believes, nothing
says who. This adds that, on the same ledger rather than beside it:

  belief_attributions   one row per belief change caused by another person: what she believed, who
                        changed it (and the one message that did it), what she believes now, how she
                        would explain it now, and what it changed in practice when something did.
  beliefs.changed_by    'peer' on a belief that came from an attribution; NULL = she revised it alone.

Lifecycle. A row starts as PROPOSED. It becomes HELD only when confirmed by evidence that something
actually changed (a commit, a doc, a behaviour) or by Jordan. A model can draft a proposal from a
letter; it cannot declare her mind changed. A proposal is labelled as unconfirmed everywhere it is
shown, and only held rows enter the belief ledger or the gateway prompt.

This is a record of HER views and who influenced them, not a profile of the people. Per person it
stores a name, one message pointer and one short quote. No sentiment, no scores, no ranking.
Nothing here is published: the monthly changed-minds column skips beliefs with changed_by='peer'.

CLI:
  who-changed "<topic>"            held (and proposed, labelled) changes matching a topic
  from <person>                    changes attributed to one person
  recent [N]                       latest changes
  record --who .. --kind .. --channel .. --topic .. --before .. --now .. --why .. [--message-ref ..]
         [--quote ..] [--practice-ref .. --practice-note ..] [--confirmed-by evidence|jordan]
  confirm <id> --by evidence|jordan [--practice-ref ..] [--practice-note ..]
  decline <id>
  propose --uid <inbox uid>        draft a proposal from one herd letter (stored as PROPOSED)

Idea: a herd correspondent, 2026-12-30. Written by Jordan Koch.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

KINDS = ("herd", "jordan", "reader")
CONFIRMERS = ("evidence", "jordan")
QUOTE_MAX = 240                  # one short line, not a copy of private mail
PEER_CONFIDENCE = 0.65           # == nova_beliefs.CRED_BASE["observed"]: someone told her directly
FIELDS = ("id", "created_at", "status", "topic", "agent_kind", "agent_name", "channel", "message_ref",
          "quote", "believed_before", "believes_now", "explanation", "practice_ref", "practice_note",
          "confirmed_by", "confirmed_at", "prior_belief_id", "belief_id")
SELECT = "SELECT " + ", ".join(FIELDS) + " FROM belief_attributions"


# ── Pure logic ───────────────────────────────────────────────────────────────

def validate(e: dict, herd_names: set[str] | None = None) -> str | None:
    """Why an entry cannot be recorded, or None."""
    for k in ("agent_name", "channel", "topic", "believed_before", "believes_now", "explanation"):
        if not (e.get(k) or "").strip():
            return f"missing {k}"
    if e.get("agent_kind") not in KINDS:
        return f"agent_kind must be one of {KINDS}"
    if e["agent_kind"] == "herd" and herd_names is not None and e["agent_name"] not in herd_names:
        return f"'{e['agent_name']}' is not a herd correspondent"
    if len(e.get("quote") or "") > QUOTE_MAX:
        return f"quote over {QUOTE_MAX} characters: point at the message, do not copy it"
    if e["believed_before"].strip().lower() == e["believes_now"].strip().lower():
        return "nothing changed: before and now are the same"
    return None


def status_after(current: str, action: str, by: str | None = None, practice_ref: str | None = None) -> str:
    """proposed -> held needs a confirmer; 'evidence' additionally needs something to point at."""
    if action == "decline":
        if current != "proposed":
            raise ValueError("only a proposal can be declined")
        return "declined"
    if action == "confirm":
        if current == "declined":
            raise ValueError("a declined proposal stays declined; record a new one")
        if by not in CONFIRMERS:
            raise ValueError(f"confirmed_by must be one of {CONFIRMERS}")
        if by == "evidence" and not (practice_ref or "").strip():
            raise ValueError("confirmed by evidence needs a practice_ref (a commit, doc or behaviour)")
        return "held"
    raise ValueError(f"unknown action {action}")


def label(row: dict) -> str:
    if row["status"] == "proposed":
        return "PROPOSED, not confirmed"
    if row["status"] == "declined":
        return "declined"
    return "held" if row.get("practice_ref") else "held in principle, nothing changed in practice yet"


def format_entry(row: dict) -> str:
    out = [f"#{row['id']} [{label(row)}] {row['topic']} — changed by {row['agent_name']} "
           f"({row['agent_kind']}, {row['channel']}, {str(row['created_at'])[:10]})",
           f"  I believed: {row['believed_before']}",
           f"  I believe now: {row['believes_now']}",
           f"  How I would explain it now: {row['explanation']}"]
    if row.get("quote"):
        out.append(f"  What was said: \"{row['quote']}\"")
    if row.get("message_ref"):
        out.append(f"  Message: {row['message_ref']}")
    if row.get("practice_ref"):
        out.append(f"  Changed in practice: {row['practice_ref']}"
                   + (f" ({row['practice_note']})" if row.get("practice_note") else ""))
    return "\n".join(out)


def format_list(rows: list[dict], empty: str) -> str:
    """Newest first. A per-person count is shown in input order (alphabetical), never ranked."""
    if not rows:
        return empty
    counts: dict[str, int] = {}
    for r in rows:
        if r["status"] == "held":
            counts[r["agent_name"]] = counts.get(r["agent_name"], 0) + 1
    tail = ("\n\nHeld changes shown, by person (alphabetical): "
            + ", ".join(f"{n} {counts[n]}" for n in sorted(counts))) if counts else ""
    return "\n\n".join(format_entry(r) for r in rows) + tail


def block_from(rows: list[dict], max_chars: int = 1000) -> str:
    """Gateway prompt block: HELD rows only, one short line each. Proposals never reach the prompt as fact.
    ponytail: the newest few as an index, not a topic search (the accessor is not given the user's
    message). 600 chars held ONE entry and she could not answer about the others; if this outgrows
    1000, pass the message in and use who_changed()."""
    lines = [f"- {r['topic']}: {r['agent_name']} changed my mind. Now: \"{r['believes_now']}\""
             + ("" if r.get("practice_ref") else " (in principle; not yet in practice)")
             for r in rows if r["status"] == "held"]
    out = []
    for ln in lines:                               # whole entries only; never cut one mid-sentence
        if len("\n".join(out + [ln])) > max_chars:
            break
        out.append(ln)
    return "\n".join(out)


def proposal_prompt(sender: str, body: str) -> str:
    return (
        "A letter to Nova (a home AI) from a correspondent is below. Decide whether it contains a claim that, "
        "IF Nova accepted it, would change something she believes about herself or how she should work. "
        "You are drafting a PROPOSAL for her to confirm or decline later; you are not deciding that her mind "
        "changed. Reply with ONE JSON object and nothing else:\n"
        '{"changed": true|false, "topic": "3-6 words", "believed_before": "one sentence, her likely prior view", '
        '"believes_now": "one sentence, the view the letter argues for", "explanation": "one sentence, why the '
        'letter\'s point would hold", "quote": "ONE sentence copied exactly from the letter, under 240 characters"}\n'
        "Use false when the letter is thanks, small talk, or a feature request with no claim about what is true. "
        "Write believed_before, believes_now and explanation in Nova's own first person (\"I\"). "
        "Describe only the ideas. Say nothing about the sender as a person.\n\n"
        f"--- LETTER FROM {sender} ---\n{body[:6000]}")


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_proposal(raw: str, body: str) -> dict | None:
    """Model JSON -> fields, or None. The quote must really be in the letter, or the proposal is dropped."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(d, dict) or d.get("changed") is not True:
        return None
    out = {k: _squash(str(d.get(k) or "")) for k in ("topic", "believed_before", "believes_now", "explanation", "quote")}
    if not all(out[k] for k in ("topic", "believed_before", "believes_now", "explanation", "quote")):
        return None
    if len(out["quote"]) > QUOTE_MAX or out["quote"].strip('"“”') not in _squash(body):
        return None
    out["quote"] = out["quote"].strip('"“”')
    return out


# ── Database ─────────────────────────────────────────────────────────────────

def connect():
    import nova_dsn
    conn = nova_dsn.pg_connect("nova_ops")
    conn.autocommit = True
    return conn


def _rows(cur) -> list[dict]:
    return [dict(zip(FIELDS, r)) for r in cur.fetchall()]


def herd_names(conn) -> set[str]:
    cur = conn.cursor()
    cur.execute("SELECT name FROM herd_correspondents")
    return {r[0] for r in cur.fetchall()}


def _book_belief(cur, row: dict) -> int:
    """A held attribution is a belief on the ordinary ledger, marked as coming from a peer."""
    cur.execute("INSERT INTO beliefs (topic, stance, confidence, evidence, active, changed_by) "
                "VALUES (%s, %s, %s, %s, true, 'peer') RETURNING id",
                (row["topic"], row["believes_now"], PEER_CONFIDENCE, [f"peer-attribution:{row['id']}"]))
    bid = cur.fetchone()[0]
    if row.get("prior_belief_id"):                 # the changed-minds query follows superseded_by
        cur.execute("UPDATE beliefs SET active=false, superseded_by=%s, last_revised=now() WHERE id=%s",
                    (bid, row["prior_belief_id"]))
    cur.execute("UPDATE belief_attributions SET belief_id=%s WHERE id=%s", (bid, row["id"]))
    return bid


def record(conn, entry: dict, confirmed_by: str | None = None) -> int:
    err = validate(entry, herd_names(conn) if entry.get("agent_kind") == "herd" else None)
    if err:
        raise ValueError(err)
    cur = conn.cursor()
    cols = ("topic", "agent_kind", "agent_name", "channel", "message_ref", "quote", "believed_before",
            "believes_now", "explanation", "practice_ref", "practice_note", "prior_belief_id")
    cur.execute(f"INSERT INTO belief_attributions ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                "RETURNING id", [entry.get(c) or None for c in cols])
    aid = cur.fetchone()[0]
    if confirmed_by:
        confirm(conn, aid, confirmed_by)
    return aid


def confirm(conn, aid: int, by: str, practice_ref: str | None = None, practice_note: str | None = None) -> dict:
    cur = conn.cursor()
    cur.execute(SELECT + " WHERE id=%s", (aid,))
    rows = _rows(cur)
    if not rows:
        raise ValueError(f"no attribution #{aid}")
    row = rows[0]
    ref = practice_ref or row["practice_ref"]
    new = status_after(row["status"], "confirm", by, ref)
    cur.execute("UPDATE belief_attributions SET status=%s, confirmed_by=coalesce(confirmed_by, %s), "
                "confirmed_at=coalesce(confirmed_at, now()), practice_ref=%s, practice_note=coalesce(%s, practice_note) "
                "WHERE id=%s", (new, by, ref, practice_note, aid))
    row.update(status=new, practice_ref=ref)
    if not row["belief_id"]:
        row["belief_id"] = _book_belief(cur, row)
    return row


def decline(conn, aid: int) -> None:
    cur = conn.cursor()
    cur.execute("SELECT status FROM belief_attributions WHERE id=%s", (aid,))
    r = cur.fetchone()
    if not r:
        raise ValueError(f"no attribution #{aid}")
    cur.execute("UPDATE belief_attributions SET status=%s WHERE id=%s", (status_after(r[0], "decline"), aid))


def who_changed(conn, topic: str, limit: int = 10) -> list[dict]:
    words = [w for w in re.findall(r"[a-z0-9']+", topic.lower()) if len(w) > 2] or [topic.lower()]
    cur = conn.cursor()
    cur.execute(SELECT + " WHERE status <> 'declined' AND " + " AND ".join(
        ["lower(topic || ' ' || believed_before || ' ' || believes_now || ' ' || explanation) LIKE %s"] * len(words))
        + " ORDER BY created_at DESC, id DESC LIMIT %s", [f"%{w}%" for w in words] + [limit])
    return _rows(cur)


def from_person(conn, name: str, limit: int = 20) -> list[dict]:
    cur = conn.cursor()
    cur.execute(SELECT + " WHERE status <> 'declined' AND lower(agent_name) = lower(%s) "
                "ORDER BY created_at DESC, id DESC LIMIT %s", (name, limit))
    return _rows(cur)


def recent(conn, limit: int = 10) -> list[dict]:
    cur = conn.cursor()
    cur.execute(SELECT + " WHERE status <> 'declined' ORDER BY created_at DESC, id DESC LIMIT %s", (limit,))
    return _rows(cur)


def recent_block(limit: int = 8) -> str:
    """Gateway accessor (sync, one SELECT, best-effort): the latest HELD changes, or ''."""
    try:
        import nova_dsn
        import psycopg2
        conn = psycopg2.connect(nova_dsn.pg_dsn("nova_ops"), connect_timeout=3)
        try:
            cur = conn.cursor()
            cur.execute(SELECT + " WHERE status = 'held' ORDER BY created_at DESC, id DESC LIMIT %s", (limit,))
            return block_from(_rows(cur))
        finally:
            conn.close()
    except Exception:
        return ""


def propose_from_mail(conn, sender: str, mail: dict, llm, kind: str = "herd") -> int | None:
    """Draft a PROPOSED attribution from one letter. Returns its id, or None when there is nothing to propose."""
    body = mail.get("body_plain") or mail.get("body") or ""
    ref = mail.get("message_id") or (f"uid:{mail['uid']}" if mail.get("uid") else None)
    if not body.strip() or not ref:
        return None
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM belief_attributions WHERE message_ref = %s", (ref,))
    if cur.fetchone():                              # one proposal per letter; never re-propose
        return None
    p = parse_proposal(llm(proposal_prompt(sender, body)), body)
    if not p:
        return None
    return record(conn, {**p, "agent_kind": kind, "agent_name": sender, "channel": "email", "message_ref": ref})


# ── CLI ──────────────────────────────────────────────────────────────────────

def _read_mail(uid: str) -> dict:
    out = subprocess.run([str(Path(__file__).with_name("nova_herd_mail.sh")), "read", uid],
                         capture_output=True, text=True, timeout=120).stdout
    return json.loads(out[out.index("{"):])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Who changed Nova's mind.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("who-changed").add_argument("topic")
    sub.add_parser("from").add_argument("person")
    sub.add_parser("recent").add_argument("n", nargs="?", type=int, default=10)
    r = sub.add_parser("record")
    for flag, dest in (("--who", "agent_name"), ("--kind", "agent_kind"), ("--channel", "channel"),
                       ("--topic", "topic"), ("--before", "believed_before"), ("--now", "believes_now"),
                       ("--why", "explanation")):
        r.add_argument(flag, dest=dest, required=True)
    for flag, dest in (("--message-ref", "message_ref"), ("--quote", "quote"), ("--practice-ref", "practice_ref"),
                       ("--practice-note", "practice_note"), ("--prior-belief-id", "prior_belief_id")):
        r.add_argument(flag, dest=dest)
    r.add_argument("--confirmed-by", choices=CONFIRMERS)
    c = sub.add_parser("confirm")
    c.add_argument("id", type=int)
    c.add_argument("--by", choices=CONFIRMERS, required=True)
    c.add_argument("--practice-ref")
    c.add_argument("--practice-note")
    sub.add_parser("decline").add_argument("id", type=int)
    sub.add_parser("propose").add_argument("--uid", required=True)
    a = ap.parse_args(argv)

    conn = connect()
    try:
        if a.cmd == "who-changed":
            print(format_list(who_changed(conn, a.topic), f"Nobody on record changed my mind about '{a.topic}'."))
        elif a.cmd == "from":
            print(format_list(from_person(conn, a.person), f"No recorded change attributed to {a.person}."))
        elif a.cmd == "recent":
            print(format_list(recent(conn, a.n), "No attributed belief changes recorded yet."))
        elif a.cmd == "record":
            entry = {k: v for k, v in vars(a).items() if k not in ("cmd", "confirmed_by")}
            print(f"recorded #{record(conn, entry, a.confirmed_by)}")
        elif a.cmd == "confirm":
            print(format_entry(confirm(conn, a.id, a.by, a.practice_ref, a.practice_note)))
        elif a.cmd == "decline":
            decline(conn, a.id)
            print(f"declined #{a.id}")
        elif a.cmd == "propose":
            import nova_claude_code
            mail = _read_mail(a.uid)
            sender = (mail.get("from_name") or mail.get("from_addr") or "").strip()
            names = herd_names(conn)
            match = next((n for n in names if n.lower() in sender.lower() or sender.lower() in n.lower()), None)
            if not match:
                print(f"'{sender}' is not a herd correspondent; record it by hand with --kind reader")
                return 1
            aid = propose_from_mail(conn, match, mail, nova_claude_code.claude_generate)
            print(f"proposed #{aid} (PROPOSED, not confirmed)" if aid else "nothing to propose from that letter")
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
