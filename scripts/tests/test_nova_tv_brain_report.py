#!/usr/bin/env python3
"""Tests for nova_tv_brain_report.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Offline: no PostgreSQL, no LLM, no Slack. Written by Jordan Koch (via Claude)."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import nova_tv_brain_report as tv  # noqa: E402

import nova_journal as nj  # noqa: E402

SRC = (SCRIPTS / "nova_tv_brain_report.py").read_text()
_QUIET = patch.object(nj, "log", lambda m: None)     # the gate's scrubs log; keep the real journal log untouched


def setUpModule():
    _QUIET.start()


def tearDownModule():
    _QUIET.stop()


TRANSCRIPT = "so i said to the bartender you would not believe what the mailman told me this morning"
RAW = {
    "counts": [{"TV": 3, "YouTube": 5, "Film": 1, "Other": 2, "Words absorbed": 12345, "text": TRANSCRIPT}],
    "verdict_counts": [{"New verdicts": 2, "Reinforced": 1}],
    "shows": [{"Kind": "TV", "Show": "Cheers (1982)", "Recordings": 3, "Words": 9000, "evidence": TRANSCRIPT},
              {"Kind": "YouTube", "Show": "Sexy Car Wash Channel", "Recordings": 2, "Words": 10},
              {"Kind": "Other", "Show": "Home Movies", "Recordings": 2, "Words": 10}],
    "verdicts": [{"Watched": "Cheers (1982)", "Verdict": "A bar where the furniture has better arcs than I do.",
                  "This week": "new", "evidence": [TRANSCRIPT], "last_note": TRANSCRIPT},
                 {"Watched": "Some Vlog", "Verdict": f'Competent, and he says "{TRANSCRIPT}" a lot.', "This week": "new"},
                 {"Watched": "Late Show", "Verdict": "An erotic thriller, apparently.", "This week": "reinforced"}],
    "pursuits": [{"Thread": "horology", "Kind": "interest", "Times returned": 52, "last_note": TRANSCRIPT}],
    "memories": [{"text": TRANSCRIPT}],
}
BODY = ("This week I watched a bar in Boston and came away convinced that every problem in this house can be "
        "solved by a regular sitting in the same seat. ") * 8


class TestSecurity(unittest.TestCase):
    def test_raw_transcript_text_cannot_reach_the_draft_prompt(self):
        prompt = tv.draft_prompt(tv.curate(RAW))
        self.assertNotIn(TRANSCRIPT, prompt)
        self.assertNotIn("bartender", prompt)
        self.assertIn("Cheers (1982)", prompt)                       # titles and her own verdicts do get through
        self.assertIn("better arcs than I do", prompt)

    def test_no_query_reads_transcripts_or_quoted_evidence(self):
        for key, (_, _, sql) in tv.QUERIES.items():
            self.assertIsNone(re.search(r"\b(memories|evidence|last_note|next_step|text|summary)\b", sql), key)
            self.assertNotIn("%s", sql, key)                         # constant SQL, nothing interpolated at run time
        self.assertNotIn("nova_memories", SRC.split('"""', 2)[2])    # the code never opens the transcript database

    def test_sexual_titles_and_verdicts_are_dropped_everywhere(self):
        facts = tv.curate(RAW)
        blob = json.dumps(facts).lower()
        self.assertNotIn("sexy", blob)
        self.assertNotIn("erotic", blob)
        for key in ("shows", "verdicts", "pursuits"):                # and the LAN panels filter in SQL too
            self.assertIn("!~*", tv.QUERIES[key][2], key)

    def test_lan_verdict_panel_also_drops_verdicts_that_quote_speech(self):
        self.assertIn(tv._QUOTE_PG, tv.QUERIES["verdicts"][2])
        rx = re.compile(tv._QUOTE_PG)                                # same syntax in Python and PostgreSQL
        self.assertTrue(rx.search(RAW["verdicts"][1]["Verdict"]))
        self.assertFalse(rx.search('A "cozy little" bar comedy.'))

    def test_unlisted_kinds_are_counted_but_never_named(self):
        self.assertNotIn("Home Movies", json.dumps(tv.curate(RAW)))

    def test_no_credentials_or_home_paths_in_source(self):
        self.assertIsNone(re.search(r"password\s*=|api[_-]?key\s*=|/Users/|/home/", SRC, re.I))

    def test_model_output_is_never_executed_and_nothing_is_published(self):
        for banned in ("eval(", "exec(", "subprocess", "os.system", "publish_hugo(", "git_push(", "openrouter"):
            self.assertNotIn(banned, SRC.split('"""', 2)[2], banned)


class TestPerformance(unittest.TestCase):
    def test_curate_10k_rows_is_fast(self):
        raw = dict(RAW, verdicts=RAW["verdicts"] * 3400, shows=RAW["shows"] * 3400)
        t = time.time()
        facts = tv.curate(raw)
        self.assertLess(time.time() - t, 2.0)
        self.assertLessEqual(len(facts["verdicts"]), tv.MAX_VERDICTS)
        self.assertLessEqual(len(facts["shows"]), tv.MAX_SHOWS)


class TestRetry(unittest.TestCase):
    def test_second_attempt_is_used_when_the_first_is_empty(self):
        calls = []

        def llm(user):
            calls.append(user)
            return "" if len(calls) == 1 else "The Week Cheers Rewired Me\n\n" + BODY
        with tempfile.TemporaryDirectory() as d, patch.object(tv, "DRAFT_DIR", d):
            path, _ = tv.write_draft(tv.curate(RAW), llm=llm, today="2026-12-21")
        self.assertEqual(len(calls), 2)
        self.assertTrue(path.endswith("2026-12-21-tv-brain.md"))

    def test_model_down_fails_open_with_no_file(self):
        with tempfile.TemporaryDirectory() as d, patch.object(tv, "DRAFT_DIR", d):
            path, detail = tv.write_draft(tv.curate(RAW), llm=lambda u: "", today="2026-12-21")
            self.assertIsNone(path)
            self.assertIn("rejected", detail)
            self.assertEqual(os.listdir(d), [])


class TestUnit(unittest.TestCase):
    def test_curate_counts(self):
        f = tv.curate(RAW)
        self.assertEqual((f["recordings"], f["by_kind"]["YouTube"], f["words"]), (11, 5, 12345))
        self.assertEqual((f["verdicts_new"], f["verdicts_reinforced"]), (2, 1))
        self.assertEqual([p["thread"] for p in f["pursuits"]], ["horology"])

    def test_curate_empty(self):
        f = tv.curate({})
        self.assertEqual((f["recordings"], f["shows"], f["verdicts"], f["pursuits"]), (0, [], [], []))
        self.assertIn("none", tv.format_text(f))

    def test_verdict_that_quotes_speech_is_dropped(self):
        self.assertEqual([v["watched"] for v in tv.curate(RAW)["verdicts"]], ["Cheers (1982)"])

    def test_violations(self):
        self.assertEqual(tv.violations("A calm week of television about drill presses."), [])
        self.assertIn("sexual content", tv.violations("a very sexy drill press"))
        self.assertIn("coordinates", tv.violations("the house at 12.3456, -98.7654"))
        self.assertIn("street address", tv.violations("she lives at 742 Evergreen Terrace Road now"))
        self.assertIn("e-mail address", tv.violations("write to someone@example.com"))
        self.assertIn("quoted dialogue", tv.violations(f'As he put it, "{TRANSCRIPT}".'))

    def test_a_long_quoted_title_from_the_fact_sheet_is_not_dialogue(self):
        title = "They Mined This Mountain For 150 Years. They Missed This."
        self.assertEqual(tv.violations(f'I watched "{title}" twice.', [title]), [])

    def test_parse_draft(self):
        self.assertEqual(tv.parse_draft("# **Title: My Week**\n\nBody here."), ("My Week", "Body here."))
        self.assertEqual(tv.parse_draft(""), ("", ""))

    def test_kind_case_covers_every_listed_directory(self):
        case = tv._kind_case()
        for kind, dirs in tv.KIND_DIRS.items():
            for d in dirs:
                self.assertIn(f"'{d}'", case)
            self.assertIn(f"THEN '{kind}'", case)


class TestIntegration(unittest.TestCase):
    def test_domains_match_the_voice_block(self):
        import nova_voice
        self.assertEqual(tuple(tv.TV_DOMAINS), tuple(nova_voice.TV_DOMAINS))

    def test_dashboard_panels_are_the_report_queries(self):
        d = tv.dashboard()
        self.assertEqual([p["targets"][0]["rawSql"] for p in d["panels"]], [q[2] for q in tv.QUERIES.values()])
        self.assertTrue(all(p["datasource"]["uid"] == "nova-ops-pg" for p in d["panels"]))

    def test_committed_dashboard_source_is_current_and_on_the_mind_page(self):
        root = SCRIPTS.parent / "grafana"
        self.assertEqual(json.loads((root / "sources" / "nova-tv-brain.json").read_text()), tv.dashboard())
        page = (root / "dashboards" / "nova-mind.json").read_text()
        for _, title, _sql in tv.QUERIES.values():
            self.assertIn(json.dumps(title), page)

    def test_gate_is_the_journal_guard_plus_the_hard_rules(self):
        facts = tv.curate(RAW)
        self.assertEqual(tv.gate("The Week Cheers Rewired Me", BODY, facts)[:2], (True, ""))
        ok, reason, _ = tv.gate("A title that is fine", "I can't write this without the actual article details. " + BODY, facts)
        self.assertFalse(ok)
        self.assertIn("journal guard", reason)
        ok, reason, _ = tv.gate("A title that is fine", BODY + " Also it was quite sexy.", facts)
        self.assertFalse(ok)
        self.assertIn("sexual content", reason)

    def test_gate_scrubs_e_mail_like_publish_hugo_does(self):
        ok, _, body = tv.gate("The Week Cheers Rewired Me", BODY + " Complaints to viewer@example.com please.", tv.curate(RAW))
        self.assertTrue(ok)
        self.assertNotIn("viewer@example.com", body)


class _Cur:
    def __init__(self):
        self.sql, self.description = [], [("TV",)]

    def execute(self, sql, *a):
        self.sql.append(sql)

    def fetchall(self):
        return [(4,)]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestFunctional(unittest.TestCase):
    def test_draft_is_written_held_and_never_marked_publishable(self):
        with tempfile.TemporaryDirectory() as d, patch.object(tv, "DRAFT_DIR", d):
            path, title = tv.write_draft(tv.curate(RAW), llm=lambda u: "The Week Cheers Rewired Me\n\n" + BODY,
                                         today="2026-12-21")
            text = Path(path).read_text()
        self.assertEqual(title, "The Week Cheers Rewired Me")
        self.assertIn("draft: true", text)
        self.assertIn("held_for_review: true", text)
        self.assertNotIn("draft: false", text)

    def test_rejected_draft_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d, patch.object(tv, "DRAFT_DIR", d):
            path, detail = tv.write_draft(tv.curate(RAW), today="2026-12-21",
                                          llm=lambda u: "The Week Cheers Rewired Me\n\n" + BODY + " It was erotic.")
            self.assertIsNone(path)
            self.assertIn("sexual content", detail)
            self.assertEqual(os.listdir(d), [])

    def test_quiet_week_makes_no_draft_and_calls_no_model(self):
        called = []
        path, detail = tv.write_draft(tv.curate({}), llm=lambda u: called.append(u) or "x")
        self.assertEqual((path, detail, called), (None, "nothing watched this week", []))

    def test_gather_runs_every_query_once(self):
        cur = _Cur()
        out = tv.gather(cur)
        self.assertEqual(cur.sql, [q[2] for q in tv.QUERIES.values()])
        self.assertEqual(out["counts"], [{"TV": 4}])


class TestFrame(unittest.TestCase):
    def test_help_exits_zero(self):
        r = subprocess.run([sys.executable, str(SCRIPTS / "nova_tv_brain_report.py"), "--help"],
                           capture_output=True, text=True, timeout=30, env=dict(os.environ, NOVA_TEST_QUIET="1"))
        self.assertEqual(r.returncode, 0)
        self.assertIn("HELD", r.stdout)


if __name__ == "__main__":
    unittest.main()
