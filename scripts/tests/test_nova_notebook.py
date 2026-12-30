#!/usr/bin/env python3
"""Tests for nova_notebook.py (the field notebook) and its Slack routing guard.
No network, no database, no model: a fake llm and a fake cursor. Written by Jordan Koch (via Claude)."""
import importlib
import json
import re
import sys
import types
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import nova_notebook as nb  # noqa: E402

TODAY = date(2027, 1, 4)
JORDAN = "U049EPC2W"


class FakeLLM:
    def __init__(self, reply=None, boom=False):
        self.reply, self.boom, self.calls = reply, boom, []

    def __call__(self, system, user):
        self.calls.append(user)
        if self.boom:
            raise RuntimeError("model down")
        if self.reply is not None:
            return self.reply
        if "verdict" in user:
            return json.dumps({"verdict": "held", "what_happened": "The bed dried more on the warmer days.",
                               "uncertain": "One sensor was silent for the whole period.",
                               "next_observation": "A week with no rain and no watering.",
                               "other_explanations": ["Wind dries a bed too."]})
        return json.dumps({"note": ""})


def day(d, exp=1440, wmin=1440, tmax=70.0, rain=0.0, soil=None):
    return {"day": d, "expected_min": exp, "weather_min": wmin, "tmax": tmax, "tmean": tmax - 10, "rain": rain,
            "soil": soil if soil is not None else {"soil1": {"min": 1440, "first": 40.0, "last": 38.0}}}


class TestPure(unittest.TestCase):
    def test_stop_date_must_be_in_the_future_and_bounded(self):
        self.assertEqual(nb.parse_stop("2027-01-18", TODAY), date(2027, 1, 18))
        self.assertEqual(nb.parse_stop("in 14 days", TODAY), date(2027, 1, 18))
        self.assertEqual(nb.parse_stop("2 weeks", TODAY), date(2027, 1, 18))
        for bad in ("2027-01-04", "2026-12-01", "400 days", "soon", "2027-13-45", ""):
            self.assertIsNone(nb.parse_stop(bad, TODAY), bad)

    def test_a_note_has_a_number_only_when_he_wrote_one(self):
        self.assertEqual(nb.parse_note("mulch depth = 5 cm"), ("mulch depth", 5.0, "cm"))
        self.assertEqual(nb.parse_note("bed 3 looks dry"), ("bed 3 looks dry", None, ""))

    def test_pearson_known_values_and_degenerate_cases(self):
        self.assertAlmostEqual(nb.pearson([1, 2, 3, 4], [2, 4, 6, 8]), 1.0)
        self.assertAlmostEqual(nb.pearson([1, 2, 3, 4], [8, 6, 4, 2]), -1.0)
        self.assertIsNone(nb.pearson([1, 2], [1, 2]))
        self.assertIsNone(nb.pearson([1, 2, 3], [5, 5, 5]))

    def test_coverage_is_minutes_with_data_over_minutes_in_the_period(self):
        s = nb.summarize([day("d1"), day("d2", wmin=720, soil={"soil1": {"min": 360, "first": 40.0, "last": 39.0}})],
                         ["soil1", "soil2"])
        self.assertAlmostEqual(s["coverage"]["weather"], 0.75)
        self.assertAlmostEqual(s["coverage"]["soil1"], 0.625)
        self.assertEqual(s["coverage"]["soil2"], 0.0)

    def test_a_thin_day_is_left_out_of_the_correlation_not_filled_in(self):
        days = [day(f"d{i}", tmax=60 + i, soil={"soil1": {"min": 1440, "first": 40.0, "last": 40.0 - i}}) for i in range(1, 6)]
        days.append(day("thin", tmax=99, soil={"soil1": {"min": 100, "first": 40.0, "last": 10.0}}))
        days.append(day("nosoil", tmax=99, soil={}))
        s = nb.summarize(days, ["soil1"])
        self.assertEqual(s["sensors"]["soil1"]["n"], 5)
        self.assertAlmostEqual(s["sensors"]["soil1"]["r"], 1.0)

    def test_missing_readings_print_as_missing(self):
        s = nb.summarize([day("2027-01-01", soil={})], ["soil1", "soil2"])
        text = nb.render_evidence(s, ["soil1", "soil2"], {"soil2": "2026-08-13"})
        self.assertIn("soil1 MISSING", text)
        self.assertIn("soil2: 0% (silent; last heard 2026-08-13)", text)
        self.assertIn("no usable days. MISSING", text)

    def test_rain_and_rising_moisture_are_counted_and_shown(self):
        days = [day(f"d{i}", tmax=60 + i, rain=0.2 if i == 2 else 0.0,
                    soil={"soil1": {"min": 1440, "first": 40.0, "last": 45.0 if i == 2 else 38.0}}) for i in range(1, 6)]
        ps = nb.summarize(days, ["soil1"])["sensors"]["soil1"]
        self.assertEqual((ps["rain_days"], ps["rose_days"]), (1, 1))
        self.assertEqual((ps["n"], ps["dry_n"]), (5, 4))            # the wet day is kept, and also set aside

    def test_an_incomplete_day_is_not_compared_with_whole_days(self):
        days = [day(f"d{i}", tmax=60 + i, soil={"soil1": {"min": 1440, "first": 40.0, "last": 40.0 - i}}) for i in range(1, 6)]
        days.append(day("today", exp=600, wmin=600, tmax=99, soil={"soil1": {"min": 600, "first": 40.0, "last": 1.0}}))
        self.assertEqual(nb.summarize(days, ["soil1"])["sensors"]["soil1"]["n"], 5)

    def test_prose_cannot_state_a_number_the_code_did_not_compute(self):
        allowed = nb.allowed_numbers("correlation 0.62 over n=9 days")
        text, removed = nb.check_prose("The correlation was 0.62. It rose by 14 percent. Wind may matter.", allowed)
        self.assertEqual((text, removed), ("The correlation was 0.62. Wind may matter.", 1))

    def test_prose_cannot_claim_a_cause_but_may_deny_one(self):
        text, removed = nb.check_prose("This proves heat dries the bed. This does not show heat caused it.", set())
        self.assertEqual((text, removed), ("This does not show heat caused it.", 1))

    def test_too_little_data_forces_cannot_tell_whatever_the_model_says(self):
        s = nb.summarize([day("d1"), day("d2")], ["soil1"])
        exp = dict(nb.new_experiment("does the bed dry faster on hot days", "c", TODAY), prediction="p", against="a",
                   stop_date="2027-01-18", explanations=["someone watered it"])
        page = nb.closing_page(exp, nb.render_evidence(s, ["soil1"]), s, [], {"verdict": "held", "uncertain": "x.",
                               "next_observation": "y.", "other_explanations": ["wind"]})
        self.assertIn("*Against the prediction:* cannot tell yet.", page)
        self.assertIn("someone watered it (recorded during the experiment)", page)
        self.assertIn("wind (suggestion)", page)
        self.assertIn(nb.OBSERVATIONAL, page)

    def test_closing_page_says_when_it_removed_something(self):
        s = nb.summarize([day(f"d{i}", tmax=60 + i, soil={"soil1": {"min": 1440, "first": 40.0, "last": 40.0 - i}})
                          for i in range(1, 7)], ["soil1"])
        exp = dict(nb.new_experiment("does the bed dry faster on hot days", "c", TODAY), prediction="p", against="a",
                   stop_date="2027-01-18")
        page = nb.closing_page(exp, nb.render_evidence(s, ["soil1"]), s, [],
                               {"verdict": "held", "what_happened": "It dried 77 percent faster.", "uncertain": "u."})
        self.assertNotIn("77", page)
        self.assertIn("1 sentence(s) were removed", page)
        self.assertIn("*Against the prediction:* held.", page)


class TestStep(unittest.TestCase):
    def test_guided_start_writes_prediction_and_refutation_before_opening(self):
        llm = FakeLLM()
        e = nb.new_experiment("does the east bed dry faster on hotter days", "c", TODAY)
        r, e = nb.step(e, "", llm, TODAY); self.assertIn("Prediction", r)
        r, e = nb.step(e, "it dries faster above 80", llm, TODAY); self.assertIn("count against", r)
        r, e = nb.step(e, "no difference between hot and cool days", llm, TODAY); self.assertIn("Stopping date", r)
        r, e = nb.step(e, "whenever", llm, TODAY); self.assertEqual(e["status"], "drafting")
        r, e = nb.step(e, "14 days", llm, TODAY)
        self.assertEqual((e["status"], e["stop_date"]), ("open", "2027-01-18"))
        self.assertIn("No readings have been shown yet", r)
        self.assertEqual(e["prediction"], "it dries faster above 80")     # his words, verbatim

    def test_model_failure_never_strands_the_start(self):
        for llm in (FakeLLM(boom=True), FakeLLM(reply="not json at all")):
            e = nb.new_experiment("does the east bed dry faster on hotter days", "c", TODAY)
            _, e = nb.step(e, "it dries faster", llm, TODAY)
            _, e = nb.step(e, "no difference", llm, TODAY)
            _, e = nb.step(e, "2027-01-10", llm, TODAY)
            self.assertEqual(e["status"], "open")

    def test_step_does_not_mutate_the_callers_experiment(self):
        e = nb.new_experiment("does the east bed dry faster on hotter days", "c", TODAY)
        nb.step(e, "it dries faster", FakeLLM(), TODAY)
        self.assertEqual(e["phase"], "prediction")


class _Cur:
    """Just enough cursor for handle_message: one experiment slot, a note list, canned telemetry."""
    def __init__(self, db):
        self.db, self.rows = db, []

    def execute(self, sql, args=()):
        d = self.db
        d.setdefault("sql", []).append(sql)
        if sql.startswith("SELECT id, state FROM notebook_experiments"):
            self.rows = [(1, d["e"])] if d.get("e") and d["e"]["status"] in ("drafting", "open") else []
        elif sql.startswith("INSERT INTO notebook_experiments"):
            d["e"] = json.loads(args[3]); self.rows = [(1,)]
        elif sql.startswith("UPDATE notebook_experiments"):
            d["e"] = json.loads(args[1]); d["page"] = args[3]; self.rows = []
        elif sql.startswith("INSERT INTO notebook_observations"):
            d.setdefault("obs", []).append(args); self.rows = []
        elif "FROM notebook_observations" in sql:
            self.rows = [(i, datetime(2027, 1, 5, 9, 0), a[1], a[2] if len(a) > 2 else None, a[3] if len(a) > 3 else "")
                         for i, a in enumerate(d.get("obs", [])) if ("'note'" in d["sql"][-1] or True) and len(a) > 2] \
                if args[1] == "note" else []
        elif "max(ts)::date FROM telemetry.soil" in sql:
            self.rows = [("soil1", date(2027, 1, 5)), ("soil2", date(2026, 8, 13))]
        elif "generate_series" in sql:
            self.rows = [(date(2027, 1, 4), 1440.0), (date(2027, 1, 5), 1440.0)]
        elif "FROM telemetry.weather WHERE ts >=" in sql:
            self.rows = [(date(2027, 1, 4), 1440, 70.0, 60.0, 0.0)]          # the 5th has no weather rows at all
        elif "FROM telemetry.soil WHERE ts >=" in sql:
            self.rows = [("soil1", date(2027, 1, 4), 1440, 40.0, 38.0)]
        else:
            self.rows = []                                                    # nearest-reading lookups: nothing near

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self):
        self.db = {}

    def cursor(self):
        return _Cur(self.db)


def _open(c, llm):
    h = lambda t: nb.handle_message("c", "p", t, llm, c, TODAY)  # noqa: E731
    h("notebook new does the east bed dry faster on hotter days")
    h("it dries faster above 80"); h("no difference between hot and cool days"); h("14 days")
    return h


class TestHandleMessage(unittest.TestCase):
    def test_ordinary_chat_is_never_captured_even_with_an_experiment_open(self):
        c, llm = _Conn(), FakeLLM()
        self.assertIsNone(nb.handle_message("c", "p", "what's the weather", llm, c, TODAY))
        self.assertIsNone(nb.handle_message("c", "p", "note to self: buy mulch", llm, c, TODAY))
        _open(c, llm)
        self.assertEqual(c.db["e"]["status"], "open")
        self.assertIsNone(nb.handle_message("c", "p", "what's the weather", llm, c, TODAY))

    def test_start_up_answers_are_captured_only_in_the_channel_that_started_it(self):
        c, llm = _Conn(), FakeLLM()
        nb.handle_message("c", "p", "notebook new does the east bed dry faster on hotter days", llm, c, TODAY)
        self.assertIsNone(nb.handle_message("other", "p", "it dries faster", llm, c, TODAY))
        self.assertIn("count against", nb.handle_message("c", "p", "it dries faster", llm, c, TODAY))

    def test_only_one_experiment_at_a_time(self):
        c, llm = _Conn(), FakeLLM()
        h = _open(c, llm)
        self.assertIn("One experiment at a time", h("notebook new is the west bed wetter in the morning"))

    def test_full_flow_notes_explanations_status_and_closing_page(self):
        c, llm = _Conn(), FakeLLM()
        h = _open(c, llm)
        self.assertEqual(h("note east bed looks dry = 3 cm"), "Noted.")
        self.assertIn("explanation 1", h("notebook explain I watered it on Tuesday"))
        status = h("notebook status")
        self.assertIn("soil2: 0% (silent; last heard 2026-08-13)", status)
        self.assertIn("2027-01-05: high MISSING", status)
        page = h("notebook close")
        self.assertIn("closing page", page)
        self.assertIn("I watered it on Tuesday (recorded during the experiment)", page)
        self.assertIn("east bed looks dry = 3 cm", page)
        self.assertIn("air MISSING", page)                       # no reading near the note: said, not invented
        self.assertIn("cannot tell yet", page)                   # one usable day is not evidence
        self.assertEqual(c.db["e"]["status"], "closed"); self.assertEqual(c.db["page"], page)
        self.assertIsNone(h("note one more thing"))              # closed: nothing captures

    def test_close_survives_a_dead_model(self):
        c = _Conn()
        h = _open(c, FakeLLM())
        page = nb.handle_message("c", "p", "notebook close", FakeLLM(boom=True), c, TODAY)
        self.assertIn("*What happened*", page); self.assertIn("cannot tell yet", page)

    def test_stopping_date_is_announced_on_the_next_notebook_message(self):
        c, llm = _Conn(), FakeLLM()
        _open(c, llm)
        late = nb.handle_message("c", "p", "note still dry", llm, c, date(2027, 1, 18))
        self.assertIn("time to `notebook close`", late)

    def test_abandon_writes_no_page(self):
        c, llm = _Conn(), FakeLLM()
        h = _open(c, llm)
        self.assertIn("Abandoned", h("notebook abandon"))
        self.assertEqual(c.db["e"]["status"], "abandoned"); self.assertIsNone(c.db["page"])

    def test_backdated_runs_say_so_on_the_page(self):
        c, llm = _Conn(), FakeLLM()
        nb.handle_message("c", "p", "notebook new does the east bed dry faster on hotter days", llm, c, TODAY, backdate="2026-12-20")
        for t in ("it dries faster", "no difference", "2027-01-10"):
            nb.handle_message("c", "p", t, llm, c, TODAY)
        self.assertIn("Backdated run", nb.handle_message("c", "p", "notebook close", llm, c, TODAY))

    def test_module_writes_only_its_own_tables_and_touches_no_device(self):
        src = (SCRIPTS / "nova_notebook.py").read_text()
        written = set(re.findall(r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+([a-z_.]+)", src))
        self.assertEqual(written, {"notebook_experiments", "notebook_observations"})
        self.assertNotRegex(src, r"import nova_(memory|remember|observ|hue|homekit)|/remember|insert_observation|urllib|requests|subprocess")


class TestSlackRouting(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPTS / "tests"))
        self.t = importlib.import_module("test_nova_gateway_channels_slack")
        self.sl = self.t.sl

    def _drive(self, text, user, handle):
        mods = {"nova_spatial_query": types.SimpleNamespace(answer=lambda t: None),
                "nova_status_query": types.SimpleNamespace(answer=lambda t: None),
                "nova_notebook": types.SimpleNamespace(handle_message=handle)}
        remembered = mock.Mock()
        with mock.patch.object(self.sl, "_remember_direct", new=remembered):
            posts, agent = self.t._drive(self.t._Ctx(), self.t._ev(text, user=user), self.t._Pool(), user_mods=mods)
        return posts, agent, remembered

    def test_notebook_turn_is_answered_and_not_remembered_or_sent_to_the_agent(self):
        seen = []
        posts, agent, remembered = self._drive(
            "note east bed looks dry", JORDAN, lambda ch, who, text: seen.append((ch, who, text)) or "Noted.")
        self.assertEqual(posts[0][1], "Noted.")
        self.assertEqual(seen, [(f"slack:{self.sl.SLACK_CHAT_CHANNEL}", "jordan", "note east bed looks dry")])
        agent.assert_not_called(); remembered.assert_not_called()

    def test_not_a_notebook_message_falls_through_to_chat(self):
        posts, agent, _ = self._drive("hello there", JORDAN, lambda *a: None)
        agent.assert_called_once(); self.assertEqual(posts[0][1], "hi there")

    def test_notebook_exception_falls_through_to_chat(self):
        def boom(*a):
            raise RuntimeError("pg down")
        posts, agent, _ = self._drive("hello there", JORDAN, boom)
        agent.assert_called_once(); self.assertEqual(posts[0][1], "hi there")

    def test_guests_cannot_use_the_notebook(self):
        called = []
        posts, agent, _ = self._drive("notebook status", "U000GUEST", lambda *a: called.append(a) or "x")
        self.assertEqual(called, []); agent.assert_called_once()


if __name__ == "__main__":
    unittest.main()
