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
    def __init__(self, judgments=(), raw=None, problems=None, vets=None):
        self.judgments = list(judgments); self.raw = raw; self.all_stages = []
        self.problems = list(problems or []); self.vets = list(vets or []); self.vetted = []

    @property
    def stages(self):                      # the teaching turns; vetting calls are listed apart
        return [s for s in self.all_stages if s != "vet"]

    def __call__(self, system, user):
        task = user.rsplit("TASK: ", 1)[1]
        stage = next(k for k, v in w.STAGES.items() if v == task)
        self.all_stages.append(stage)
        if self.raw is not None:
            return self.raw
        if stage == "vet":
            self.vetted.append(user.rsplit("CHECK: ", 1)[1].split("\n\nTASK:")[0])
            return json.dumps(self.vets.pop(0) if self.vets else
                              {"premises_true": True, "answerable": True, "answer_is_none": False})
        if stage == "regen":
            return json.dumps({"problem": self.problems.pop(0) if self.problems else "R"})
        j = self.judgments.pop(0) if self.judgments and stage not in ("diagnostic", "hint") else "correct"
        if self.problems and stage in ("teach", "exercise", "to_transfer"):
            return json.dumps({"judgment": j, "feedback": "fb", "concept": "resolution", "teaching": "t",
                               "problem": self.problems.pop(0)})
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
        allowed = {"kind", "question", "answer", "judgment", "hints", "skipped", "next_level", "unanswerable"}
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
        out = w.strip_links_not_in_source("see https://example.org/real-source. and https://made-up.example/x", DOC)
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




FLAWED = ("Resolve E7 to Am, then resolve E7 to F (a deceptive cadence). "
          "Which E7 note stays put in both?")       # the real faulty question from the first trial


class TestPremisesCheckedInCode(unittest.TestCase):
    def test_the_first_trials_flawed_question_is_provably_false(self):
        ok, why, n = w.check_music(FLAWED)
        self.assertFalse(ok); self.assertIn("share none", why); self.assertEqual(n, 1)

    def test_true_shared_tone_questions_pass(self):
        self.assertEqual(w.check_music("Am to F: which notes stay the same?")[::2], (True, 1))
        self.assertTrue(w.check_music("Dm–G7–C: which tone is common to Dm and G7?")[0])

    def test_an_open_question_may_have_none_as_its_answer(self):
        self.assertTrue(w.check_music("Do E7 and F share any notes?")[0])

    def test_chord_spelling_in_text_and_declared(self):
        self.assertFalse(w.check_music("E7 (E G B D) resolves to Am. Why?")[0])
        self.assertTrue(w.check_music("E7 (E G# B D) resolves to Am. Why?")[0])
        self.assertFalse(w.check_music("q", [{"type": "chord", "name": "Dm7", "notes": ["D", "F#", "A", "C"]}])[0])
        self.assertEqual(w.chord_pcs("Bb7"), frozenset({10, 2, 5, 8}))

    def test_scale_membership_interval_and_shared_declarations(self):
        bad_scale = [{"type": "scale", "root": "A", "scale": "harmonic minor",
                      "notes": ["A", "B", "C", "D", "E", "F", "G"]}]
        self.assertFalse(w.check_music("q", bad_scale)[0])
        self.assertTrue(w.check_music("q", [{"type": "interval", "from": "G#", "to": "A", "semitones": 1}])[0])
        self.assertFalse(w.check_music("q", [{"type": "interval", "from": "C", "to": "F#", "semitones": 5}])[0])
        self.assertFalse(w.check_music("q", [{"type": "shared", "chords": ["Am", "F"], "notes": ["A", "E"]}])[0])

    def test_what_it_cannot_parse_is_unchecked_not_failed(self):
        ok, why, n = w.check_music("Why does a leading tone want to rise?", [{"type": "form", "x": 1}, "junk"])
        self.assertEqual((ok, n), (True, 0))
        self.assertEqual(w.check_music("A leading tone rises. In A minor, which note is it?")[2], 0)


class TestFaultyQuestions(unittest.TestCase):
    def test_flawed_question_is_caught_before_a_trusting_learner_sees_it(self):
        # the model sets the flawed question as exercise 2; the learner never challenges anything
        llm = FakeLLM(problems=["P1", FLAWED, "Name the leading tone of A minor.", "P3", "Make one."])
        replies, s = run(llm, ["diag", "ok", "ok", "ok", "my progression"])
        self.assertFalse(any(FLAWED in r for r in replies))
        self.assertNotIn(FLAWED, json.dumps(s))
        self.assertNotIn(FLAWED, llm.vetted)             # code refused it; it never reached the model vet
        self.assertEqual(s["regenerated"], 1)
        self.assertIn("Name the leading tone of A minor.", replies[2])
        self.assertEqual(s["status"], "done")

    def test_model_vet_rejects_and_regenerates(self):
        llm = FakeLLM(vets=[{"premises_true": False, "answerable": True, "reason": "no such chord"}])
        r, s = w.step(w.new_session("t", "T"), "", llm, DOC)
        self.assertIn("*Diagnostic:* R", r); self.assertEqual(s["regenerated"], 1)

    def test_vet_verdicts_sent_as_strings_still_count(self):
        llm = FakeLLM(vets=[{"premises_true": "false", "answerable": "true", "answer_is_none": "false"}])
        _, s = w.step(w.new_session("t", "T"), "", llm, DOC)
        self.assertEqual(s["regenerated"], 1)

    def test_none_as_the_honest_answer_fails_the_vet_unless_the_kind_is_enabled(self):
        llm = FakeLLM(vets=[{"premises_true": True, "answerable": True, "answer_is_none": True}])
        _, s = w.step(w.new_session("t", "T"), "", llm, DOC)
        self.assertEqual(s["regenerated"], 1); self.assertFalse(w.ALLOW_UNANSWERABLE)

    def test_regeneration_is_capped_then_a_plain_question_is_used(self):
        bad = {"premises_true": False, "answerable": False}
        llm = FakeLLM(vets=[bad] * 10)
        r, s = w.step(w.new_session("t", "Harmony"), "", llm, DOC)
        self.assertEqual(s["regenerated"], w.REGEN_CAP + 1)
        self.assertIn(w.fallback_question("diagnostic", s), r)
        self.assertEqual(llm.all_stages.count("regen"), w.REGEN_CAP)

    def test_vet_outage_does_not_stop_the_workshop(self):
        class NoVet(FakeLLM):
            def __call__(self, system, user):
                if "CHECK: " in user and user.rsplit("TASK: ", 1)[1] == w.STAGES["vet"]:
                    raise TimeoutError("down")
                return super().__call__(system, user)
        replies, s = run(NoVet(), ["a", "b", "c", "d", "e"])
        self.assertEqual(s["status"], "done"); self.assertEqual(s["regenerated"], 0)

    def test_fault_found_at_grading_is_withdrawn_replaced_and_not_charged(self):
        # exercise 2 slipped past vetting; the grader finds the fault after a trusting answer
        llm = FakeLLM(["correct", "correct", "invalid", "correct", "correct", "correct"])
        s = w.new_session("t", "T")
        for a in ["", "diag", "a1", "hint", "the note is E"]:
            r, s = w.step(s, a, llm, DOC)
        self.assertIn("mine to get wrong", r); self.assertIn("Exercise 2 of 3 (replacement)", r)
        self.assertEqual((s["exercise_n"], s["withdrawn"], s["hints"]), (2, 1, 0))
        for a in ["a2 again", "a3", "made it"]:
            r, s = w.step(s, a, llm, DOC)
        self.assertEqual(s["status"], "done")
        valid = [x for x in s["record"] if x["judgment"] != "invalid"]
        self.assertEqual([x["kind"] for x in valid],
                         ["diagnostic", "exercise 1", "exercise 2", "exercise 3", "transfer"])
        self.assertEqual(r.count("• exercise"), 3)        # three VALID exercises in the summary
        self.assertNotIn("invalid", r.split("faulty")[0])  # the withdrawn one is not a result line
        self.assertNotIn("1 hint", r)                      # its hint is not charged either
        self.assertIn("1 question of mine was faulty and withdrawn", r)

    def test_faulty_transfer_problem_is_replaced_too(self):
        llm = FakeLLM(["correct"] * 4 + ["invalid", "correct"])
        s = w.new_session("t", "T")
        for a in ["", "diag", "a1", "a2", "a3", "my answer"]:
            r, s = w.step(s, a, llm, DOC)
        self.assertIn("Transfer problem (replacement)", r); self.assertEqual(s["phase"], "transfer")
        r, s = w.step(s, "second try", llm, DOC)
        self.assertEqual(s["status"], "done"); self.assertIn("second try", r)

    def test_replacements_are_capped_so_a_bad_model_cannot_loop(self):
        llm = FakeLLM(["correct"] + ["invalid"] * 50)
        s = w.new_session("t", "T")
        r, s = w.step(s, "", llm, DOC)
        seen = []
        for a in ["diag"] + ["x"] * 12:
            if s["status"] == "done":
                break
            r, s = w.step(s, a, llm, DOC); seen.append(r)
        self.assertEqual(s["status"], "done")
        self.assertIn("will not replace", " ".join(seen))
        self.assertLessEqual(len(s["record"]), 1 + w.INVALID_CAP + w.EXERCISES + 1)
        self.assertNotIn("• exercise", r)                  # every exercise was hers; nothing is charged

    def test_invalid_diagnostic_still_teaches(self):
        llm = FakeLLM(["invalid"])
        s = w.new_session("t", "T")
        for a in ["", "none of them"]:
            r, s = w.step(s, a, llm, DOC)
        self.assertIn("mine to get wrong", r); self.assertIn("Exercise 1 of 3", r)

    def test_help_line_allows_none_and_not_enough_information(self):
        self.assertIn("none", w.HELP); self.assertIn("not enough information", w.HELP)
        self.assertIn("not enough information", w.SYSTEM)


class TestSourceChecks(unittest.TestCase):
    def test_quote_must_be_word_for_word_from_the_source(self):
        self.assertEqual(w.verified_quote('"A tritone is  6 semitones."', DOC), "A tritone is 6 semitones.")
        self.assertEqual(w.verified_quote("A tritone is seven semitones wide.", DOC), "")
        self.assertEqual(w.verified_quote("tritone", DOC), "")      # too short to mean anything
        self.assertEqual(w.verified_quote(None, DOC), "")

    def test_teaching_shows_the_verified_quote_or_says_it_is_a_paraphrase(self):
        _, s = run(FakeLLM(), [])
        r, _ = w.step(s, "diag", FakeLLM(), DOC)
        self.assertIn("treat it as my paraphrase", r)

    def test_link_check_is_named_for_what_it_proves(self):
        self.assertIn("LINK check", w.strip_links_not_in_source.__doc__)
        self.assertFalse(hasattr(w, "strip_unsourced_urls"))

if __name__ == "__main__":
    unittest.main()
