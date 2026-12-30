"""nova_peer_attribution: who changed a belief. Pure logic plus a fake cursor; no network, no database.
Names are placeholders. Written by Jordan Koch (via Claude)."""
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import nova_peer_attribution as pa  # noqa: E402

ENTRY = {"agent_kind": "herd", "agent_name": "Peer One", "channel": "email", "topic": "status signal",
         "believed_before": "A dashboard is enough.", "believes_now": "A signal must work when I cannot.",
         "explanation": "A report I must send myself fails on the day I am down."}


def row(**over):
    base = {**{f: None for f in pa.FIELDS}, **ENTRY, "id": 7, "created_at": "2026-12-30 10:00", "status": "held"}
    return {**base, **over}


# ── validation ──
def test_valid_entry_passes():
    assert pa.validate(ENTRY, {"Peer One"}) is None


def test_unknown_herd_name_is_refused_but_readers_are_free_text():
    assert "not a herd correspondent" in pa.validate(ENTRY, {"Peer Two"})
    assert pa.validate({**ENTRY, "agent_kind": "reader", "agent_name": "a reader"}, {"Peer Two"}) is None


def test_long_quote_and_no_change_are_refused():
    assert "quote" in pa.validate({**ENTRY, "quote": "x" * (pa.QUOTE_MAX + 1)})
    assert "nothing changed" in pa.validate({**ENTRY, "believes_now": ENTRY["believed_before"].upper()})
    assert pa.validate({**ENTRY, "agent_kind": "model"}).startswith("agent_kind")


# ── lifecycle ──
def test_proposal_needs_a_confirmer_to_become_held():
    assert pa.status_after("proposed", "confirm", "jordan") == "held"
    assert pa.status_after("proposed", "confirm", "evidence", "commit abc1234") == "held"
    with pytest.raises(ValueError):
        pa.status_after("proposed", "confirm", "model")
    with pytest.raises(ValueError):
        pa.status_after("proposed", "confirm", "evidence", None)    # evidence must point at something


def test_decline_only_from_proposed_and_declined_stays_declined():
    assert pa.status_after("proposed", "decline") == "declined"
    with pytest.raises(ValueError):
        pa.status_after("held", "decline")
    with pytest.raises(ValueError):
        pa.status_after("declined", "confirm", "jordan")


# ── labelling ──
def test_a_proposal_is_labelled_unconfirmed_wherever_it_is_shown():
    r = row(status="proposed")
    assert "PROPOSED, not confirmed" in pa.format_entry(r)
    assert "PROPOSED, not confirmed" in pa.format_list([r], "none")
    assert pa.block_from([r]) == ""                 # never reaches the gateway prompt


def test_held_without_practice_says_in_principle():
    assert "in principle" in pa.format_entry(row())
    assert "in principle" in pa.block_from([row()])
    done = row(practice_ref="commit abc1234")
    assert "in principle" not in pa.format_entry(done) and "commit abc1234" in pa.format_entry(done)


def test_entry_shows_before_who_and_now():
    out = pa.format_entry(row(quote="one line", message_ref="<m@x>"))
    for part in ("I believed: A dashboard", "changed by Peer One", "I believe now: A signal", "one line", "<m@x>"):
        assert part in out


# ── no profile of the people ──
def test_schema_stores_nothing_about_a_person_beyond_name_pointer_and_quote():
    sql = (ROOT / "nova_ops_migrate.py").read_text()
    ddl = sql[sql.index("CREATE TABLE IF NOT EXISTS belief_attributions"):]
    ddl = ddl[:ddl.index(");")]
    assert not re.search(r"sentiment|score|rank|trust|influence|persona|mood|rating", ddl, re.I)
    assert not re.search(r"sentiment|score|rank|trust|influence|persona|mood|rating", " ".join(pa.FIELDS), re.I)


def test_counts_are_alphabetical_not_a_leaderboard():
    rows = [row(id=1, agent_name="Zed"), row(id=2, agent_name="Zed"), row(id=3, agent_name="Amy")]
    tail = pa.format_list(rows, "none").split("alphabetical): ")[1]
    assert tail == "Amy 1, Zed 2"                   # Zed has more and is still listed second


def test_module_writes_only_its_table_and_the_belief_ledger():
    src = (ROOT / "nova_peer_attribution.py").read_text()
    written = set(re.findall(r"(?:INSERT INTO|UPDATE)\s+([a-z_]+)", src))
    assert written == {"belief_attributions", "beliefs"}


# ── proposals from a letter ──
BODY = "Hello.\n\nThe bridge is now the one thing\nthat can lie for you. Test it once.\n"


def test_proposal_parsed_when_quote_is_really_in_the_letter():
    raw = "Sure: " + json.dumps({"changed": True, "topic": "bridge", "believed_before": "a", "believes_now": "b",
                                 "explanation": "c", "quote": "The bridge is now the one thing that can lie for you."})
    assert pa.parse_proposal(raw, BODY)["topic"] == "bridge"


def test_proposal_dropped_on_invented_quote_no_change_or_garbage():
    bad = {"changed": True, "topic": "t", "believed_before": "a", "believes_now": "b", "explanation": "c",
           "quote": "Something the letter never said."}
    assert pa.parse_proposal(json.dumps(bad), BODY) is None
    assert pa.parse_proposal(json.dumps({**bad, "changed": False, "quote": "Test it once."}), BODY) is None
    assert pa.parse_proposal("no json here", BODY) is None
    assert pa.parse_proposal(None, BODY) is None


def test_prompt_forbids_describing_the_sender():
    assert "Say nothing about the sender as a person" in pa.proposal_prompt("Peer One", BODY)


class FakeCur:
    """Just enough cursor for record/confirm/propose: remembers statements, answers from a queue."""
    def __init__(self, answers):
        self.sql, self.answers = [], list(answers)
    def execute(self, sql, params=None):
        self.sql.append((sql, params))
    def fetchone(self):
        return self.answers.pop(0)
    def fetchall(self):
        return self.answers.pop(0)


class FakeConn:
    def __init__(self, answers):
        self.cur = FakeCur(answers)
    def cursor(self):
        return self.cur


def test_propose_stores_a_proposal_and_never_books_a_belief():
    conn = FakeConn([None, [("Peer One",)], (41,)])   # not seen before; herd names; new id
    raw = json.dumps({"changed": True, "topic": "bridge", "believed_before": "a", "believes_now": "b",
                      "explanation": "c", "quote": "Test it once."})
    aid = pa.propose_from_mail(conn, "Peer One", {"body_plain": BODY, "message_id": "<m@x>"}, lambda p: raw)
    assert aid == 41
    joined = " ".join(s for s, _ in conn.cur.sql)
    assert "INSERT INTO belief_attributions" in joined and "INSERT INTO beliefs" not in joined


def test_propose_skips_a_letter_already_proposed_and_a_model_that_says_no():
    assert pa.propose_from_mail(FakeConn([(1,)]), "Peer One", {"body_plain": BODY, "message_id": "<m@x>"},
                                lambda p: 1 / 0) is None
    assert pa.propose_from_mail(FakeConn([None]), "Peer One", {"body_plain": BODY, "message_id": "<m@x>"},
                                lambda p: '{"changed": false}') is None


def test_confirm_books_a_peer_belief_on_the_ordinary_ledger():
    r = row(status="proposed", belief_id=None)
    conn = FakeConn([[tuple(r[f] for f in pa.FIELDS)], (900,)])
    out = pa.confirm(conn, 7, "jordan")
    assert out["status"] == "held" and out["belief_id"] == 900
    ins = [(s, p) for s, p in conn.cur.sql if "INSERT INTO beliefs" in s][0]
    assert "'peer'" in ins[0] and ins[1][1] == r["believes_now"]


# ── gateway + public ledger ──
def test_gateway_block_is_short_and_held_only():
    rows = [row(id=i, topic=f"topic {i}") for i in range(30)]
    assert len(pa.block_from(rows)) <= 1000 and "Peer One changed my mind" in pa.block_from(rows)


def test_accessor_returns_empty_string_when_the_database_is_away(monkeypatch):
    import nova_dsn
    monkeypatch.setattr(nova_dsn, "pg_dsn", lambda *_: "host=127.0.0.1 port=1 connect_timeout=1")
    assert pa.recent_block() == ""


def test_public_changed_minds_column_skips_peer_attributed_beliefs():
    src = (ROOT / "nova_ledger_of_changed_minds.py").read_text()
    assert src.count("IS DISTINCT FROM 'peer'") == 2


def test_no_real_names_in_this_module():
    src = (ROOT / "nova_peer_attribution.py").read_text()
    assert "herd_correspondents" in src and not re.search(r"\b(Marey|Rockbot|Jules|Ara)\b", src)
