#!/usr/bin/env python3
"""Tests for nova_workshop.py (workshop mode with teach-back) and its Slack routing guard.
The model is a fake; no network, no database. Written by Jordan Koch (via Claude)."""
import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import nova_workshop as w  # noqa: E402

DOC = "A tritone is 6 semitones. Source: https://example.org/real-source (Smith 2001)."
JORDAN = "U049EPC2W"


class FakeLLM:
    """Answers each stage with valid JSON; judgments come from a queue."""
    def __init__(self, judgments=(), raw=None):
        self.judgments = list(judgments); self.raw = raw; self.stages = []

    def __call__(self, system, user):
        task = user.rsplit("TASK: ", 1)[1]
        stage = next(k for k, v in w.STAGES.items() if v == task)
        self.stages.append(stage)
        if self.raw is not None:
            return self.raw
        j = self.judgments.pop(0) if self.judgments and stage not in ("diagnostic", "hint") else "correct"
        return json.dumps({
            "diagnostic": {"question": "What is a tritone?"},
            "teach": {"judgment": j, "concept": "tritone", "problem": "P1",
                      "teaching": "Six semitones https://example.org/real-source and https://made-up.example/x"},
            "exercise": {"judgment": j, "feedback": "fb", "level": "harder", "problem": f"P{len(self.stages)}"},
            "to_transfer": {"judgment": j, "feedback": "fb", "problem": "Write a progression."},
            "close": {"judgment": j, "feedback": "Good work."},
            "hint": {"hint": "Count semitones."},
        }[stage])


def run(llm, answers, s=None):
    s = s or w.new_session("music-theory-02-harmony", "Harmony")
    replies = []
    r, s = w.step(s, "", llm, DOC); replies.append(r)
    for a in answers:
        r, s = w.step(s, a, llm, DOC); replies.append(r)
    return replies, s


class TestFlow(unittest.TestCase):
    def test_full_flow_reaches_summary_with_what_the_learner_made(self):
        llm = FakeLLM(["partial", "incorrect", "correct", "correct", "correct"])
        replies, s = run(llm, ["dunno", "a1", "a2", "a3", "Dm7 G7 Cmaj7 because tension resolves"])
        self.assertEqual(llm.stages, ["diagnostic", "teach", "exercise", "exercise", "to_transfer", "close"])
        self.assertEqual(s["status"], "done")
        self.assertEqual([r["kind"] for r in s["record"]],
                         ["diagnostic", "exercise 1", "exercise 2", "exercise 3", "transfer"])
        self.assertEqual([r["judgment"] for r in s["record"]],
                         ["partial", "incorrect", "correct", "correct", "correct"])
        self.assertIn("Dm7 G7 Cmaj7", replies[-1])
        self.assertIn("What you made", replies[-1])
        self.assertIn("Transfer problem", replies[-2])

    def test_step_does_not_mutate_the_callers_session(self):
        s = w.new_session("t", "T")
        w.step(s, "", FakeLLM(), DOC)
        self.assertEqual(s["phase"], "new")

    def test_only_correctness_and_hints_are_recorded(self):
        _, s = run(FakeLLM(), ["a", "b", "c", "d", "e"])
        allowed = {"kind", "question", "answer", "judgment", "hints", "skipped", "next_level"}
        for r in s["record"]:
            self.assertLessEqual(set(r), allowed)
        self.assertNotRegex(json.dumps(s).lower(), r"mood|engagement|confidence|effort")

    def test_hints_are_counted_and_summary_compares_start_to_end(self):
        llm = FakeLLM()
        s = w.new_session("t", "T")
        for a in ["", "diag", "hint", "hint", "a1", "a2", "a3", "made it"]:
            r, s = w.step(s, a, llm, DOC)
        self.assertEqual(s["record"][1]["hints"], 2)
        self.assertEqual(s["record"][-1]["hints"], 0)
        self.assertIn("less help at the end than at the start (2 hints on exercise 1, 0 on the transfer", r)

    def test_more_help_at_the_end_is_said_plainly(self):
        llm = FakeLLM()
        s = w.new_session("t", "T")
        for a in ["", "diag", "a1", "a2", "a3", "hint", "made it"]:
            r, s = w.step(s, a, llm, DOC)
        self.assertIn("more help at the end", r)


class TestCommands(unittest.TestCase):
    def test_pause_then_resume_returns_to_the_same_problem(self):
        llm = FakeLLM()
        _, s = run(llm, ["diag"])
        r, s = w.step(s, "pause", llm, DOC)
        self.assertEqual(s["status"], "paused")
        r, s = w.step(s, "an answer while paused", llm, DOC)
        self.assertEqual(s["status"], "paused"); self.assertEqual(len(s["record"]), 1)
        r, s = w.step(s, "workshop resume", llm, DOC)
        self.assertEqual(s["status"], "active"); self.assertIn("P1", r)

    def test_skip_moves_on_ungraded(self):
        llm = FakeLLM()
        _, s = run(llm, ["diag", "skip"])
        self.assertTrue(s["record"][-1]["skipped"])
        self.assertEqual(s["record"][-1]["judgment"], "ungraded")
        self.assertEqual(s["exercise_n"], 2)

    def test_end_stops_at_any_point_and_later_turns_do_nothing(self):
        llm = FakeLLM()
        _, s = run(llm, ["diag"])
        r, s = w.step(s, "end", llm, DOC)
        self.assertEqual(s["status"], "ended")
        n = len(llm.stages)
        r, s = w.step(s, "more", llm, DOC)
        self.assertEqual(len(llm.stages), n); self.assertIn("over", r)


class TestRobustness(unittest.TestCase):
    def test_malformed_model_output_never_strands_the_session(self):
        good = FakeLLM()
        _, s = run(good, ["diag"])
        for raw in ("", "sorry, I can't", "{not json", '{"judgment": "correct"}'):
            r, s2 = w.step(s, "my answer", FakeLLM(raw=raw), DOC)
            self.assertEqual(s2, s, raw)
            self.assertIn("again", r)
        r, s3 = w.step(s, "my answer", good, DOC)      # the same turn then works
        self.assertEqual(s3["exercise_n"], 2)

    def test_model_exception_is_contained(self):
        def boom(system, user):
            raise RuntimeError("cli missing")
        s = w.new_session("t", "T")
        r, s2 = w.step(s, "", boom, DOC)
        self.assertEqual(s2["phase"], "new"); self.assertIn("could not start", r)

    def test_parse_json_tolerates_fences_and_prose(self):
        self.assertEqual(w.parse_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(w.parse_json('Sure! {"a": {"b": 2}} hope that helps'), {"a": {"b": 2}})
        self.assertEqual(w.parse_json("nothing"), {})
        self.assertEqual(w.parse_json(None), {})

    def test_unknown_judgment_is_ungraded_not_guessed(self):
        self.assertEqual(w._judgment({"judgment": "Mostly right!"}), "ungraded")

    def test_urls_not_in_the_source_are_stripped(self):
        out = w.strip_unsourced_urls("see https://example.org/real-source. and https://made-up.example/x", DOC)
        self.assertIn("https://example.org/real-source", out)
        self.assertNotIn("made-up", out)
        replies, _ = run(FakeLLM(), ["diag"])
        self.assertIn("https://example.org/real-source", replies[-1])
        self.assertNotIn("made-up.example", replies[-1])


class _Cur:
    """Just enough cursor for handle_message: one open-session slot + two docs."""
    def __init__(self, db):
        self.db = db; self.rows = []

    def execute(self, sql, args=()):
        d = self.db
        if "FROM workshop_sessions" in sql:
            self.rows = [(1, d["s"])] if d.get("s") and d["s"]["status"] in ("active", "paused") else []
        elif sql.startswith("INSERT INTO workshop_sessions"):
            d["s"] = json.loads(args[4]); self.rows = [(1,)]
        elif sql.startswith("UPDATE workshop_sessions"):
            d["s"] = json.loads(args[1]); self.rows = []
        elif "music-theory-[0-9]" in sql:
            self.rows = [("music-theory-02-harmony", "Music theory 02 — chords, harmony")]
        elif "content FROM agent_docs" in sql:
            self.rows = [("music-theory-02-harmony", "Harmony", DOC)] if "description" in sql else [(DOC,)]
        else:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self):
        self.db = {}

    def cursor(self):
        return _Cur(self.db)


class TestHandleMessage(unittest.TestCase):
    def test_ordinary_chat_is_not_captured(self):
        self.assertIsNone(w.handle_message("c", "p", "what's the weather", FakeLLM(), _Conn()))

    def test_start_answer_pause_and_chat_passes_through_while_paused(self):
        c, llm = _Conn(), FakeLLM()
        self.assertIn("Diagnostic", w.handle_message("c", "p", "workshop harmony", llm, c))
        self.assertIn("Exercise 1", w.handle_message("c", "p", "it's a chord thing", llm, c))
        self.assertIn("Paused", w.handle_message("c", "p", "pause", llm, c))
        self.assertIsNone(w.handle_message("c", "p", "what's the weather", llm, c))
        self.assertIn("P1", w.handle_message("c", "p", "workshop resume", llm, c))
        self.assertIn("already open", w.handle_message("c", "p", "workshop rhythm", llm, c))

    def test_unknown_topic_and_list(self):
        c = _Conn()
        self.assertIn("music-theory-02-harmony", w.handle_message("c", "p", "workshop list", FakeLLM(), c))
        self.assertIn("do not hold", w.handle_message("c", "p", "workshop zzzz", FakeLLM(), c))
        self.assertNotIn("s", c.db)

    def test_failed_start_stores_nothing(self):
        c = _Conn()
        w.handle_message("c", "p", "workshop harmony", FakeLLM(raw=""), c)
        self.assertNotIn("s", c.db)

    def test_module_writes_only_its_own_table(self):
        src = (SCRIPTS / "nova_workshop.py").read_text()
        import re
        written = set(re.findall(r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+([a-z_.]+)", src))
        self.assertEqual(written, {"workshop_sessions"})
        self.assertNotRegex(src, r"import nova_(memory|remember|observ)|/remember|insert_observation")


class TestSlackRouting(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPTS / "tests"))
        self.t = importlib.import_module("test_nova_gateway_channels_slack")
        self.sl = self.t.sl

    def _drive(self, text, user, handle):
        mods = {"nova_spatial_query": types.SimpleNamespace(answer=lambda t: None),
                "nova_status_query": types.SimpleNamespace(answer=lambda t: None),
                "nova_workshop": types.SimpleNamespace(handle_message=handle)}
        remembered = mock.Mock()
        with mock.patch.object(self.sl, "_remember_direct", new=remembered):
            posts, agent = self.t._drive(self.t._Ctx(), self.t._ev(text, user=user), self.t._Pool(), user_mods=mods)
        return posts, agent, remembered

    def test_workshop_turn_is_answered_and_not_remembered_or_sent_to_the_agent(self):
        seen = []
        posts, agent, remembered = self._drive(
            "workshop harmony", JORDAN, lambda ch, who, text: seen.append((ch, who, text)) or "Diagnostic: ...")
        self.assertEqual(posts[0][1], "Diagnostic: ...")
        self.assertEqual(seen, [(f"slack:{self.sl.SLACK_CHAT_CHANNEL}", "jordan", "workshop harmony")])
        agent.assert_not_called(); remembered.assert_not_called()

    def test_no_workshop_falls_through_to_chat(self):
        posts, agent, _ = self._drive("hello there", JORDAN, lambda *a: None)
        agent.assert_called_once(); self.assertEqual(posts[0][1], "hi there")

    def test_workshop_exception_falls_through_to_chat(self):
        def boom(*a):
            raise RuntimeError("pg down")
        posts, agent, _ = self._drive("hello there", JORDAN, boom)
        agent.assert_called_once(); self.assertEqual(posts[0][1], "hi there")

    def test_guests_cannot_start_or_answer_a_workshop(self):
        called = []
        posts, agent, _ = self._drive("workshop harmony", "U000GUEST", lambda *a: called.append(a) or "x")
        self.assertEqual(called, []); agent.assert_called_once()


if __name__ == "__main__":
    unittest.main()
