#!/usr/bin/env python3
"""Tests for nova_fishbowl_summaries.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude)."""
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import types
import unittest
import urllib.request  # noqa: F401
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SCRIPT = SCRIPTS / "nova_fishbowl_summaries.py"
SRC = SCRIPT.read_text()


def _stubs():
    nj = types.ModuleType("nova_journal"); nj.call_openrouter = MagicMock(return_value="A dossier.")
    nv = types.ModuleType("nova_voice"); nv.system_prompt = lambda s: "VOICE " + s
    return {"nova_journal": nj, "nova_voice": nv}


def _load():
    spec = importlib.util.spec_from_file_location("nfishsum", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, _stubs()), patch("psycopg2.connect", side_effect=RuntimeError("offline")):
        spec.loader.exec_module(mod)
    mod.nova_config = types.SimpleNamespace(post_both=MagicMock(), SLACK_FEED="C_FEED")
    return mod


fs = _load()


class _Cur:
    """Scripted cursor: `script` maps an SQL substring to the rows its fetch returns."""
    def __init__(self, script=None):
        self.script = script or {}; self.sql = []; self.params = []; self._last = None

    def execute(self, sql, params=None):
        self.sql.append(sql); self.params.append(params); self._last = sql

    def _rows(self):
        for k, v in self.script.items():
            if k in self._last:
                return v(self.params[-1]) if callable(v) else v
        return []

    def fetchall(self): return self._rows()
    def fetchone(self):
        r = self._rows(); return r[0] if r else None


def _ev(n=40, streams=6, excerpts=("[2026-12-01 · c · chat] mem",)):
    import datetime as dt
    return {"mentions": n, "streams": streams, "first": dt.datetime(2026, 7, 1), "last": dt.datetime(2026, 12, 1),
            "channels": [("The Franchise Club", 4), ("ARCHIELUXURY", 2)], "excerpts": list(excerpts)}


class TestSecurity(unittest.TestCase):
    def test_no_hardcoded_credentials(self):
        pat = re.compile(r"(api[_-]?key|password|secret|token)\s*=\s*['\"][A-Za-z0-9+/]{16,}['\"]", re.I)
        self.assertIsNone(pat.search(SRC))

    def test_evidence_only_interpolates_placeholders(self):
        cur = _Cur({"count(*)": [(0, 0, None, None)]})
        fs.evidence(cur, ["o'malley'; DROP TABLE memories;--", "x"])
        self.assertNotIn("DROP", cur.sql[0])
        self.assertEqual(cur.sql[0].count("text ~* %s"), 1)
        self.assertIn("malley", cur.params[0][0])                    # the alias travels as a bound value
        self.assertNotEqual(cur.params[0][0], "%o'malley';DROP TABLE memories;--%")

    def test_dossier_memory_is_private(self):
        import urllib.request as ur
        with patch.object(ur, "urlopen") as uo:
            fs.remember_dossier("X", "s")
        body = json.loads(uo.call_args[0][0].data)
        self.assertEqual(body["metadata"]["privacy"], "private")

    def test_known_facts_reach_the_prompt(self):
        fs.nj.call_openrouter.reset_mock()
        fs.summarize("Mookie", ["@m"], _ev())
        self.assertIn("GROUND-TRUTH", fs.nj.call_openrouter.call_args[0][0])


class TestPerformance(unittest.TestCase):
    def test_source_links_on_10k_rows(self):
        rows = [(i, {"type": "fishbowl_stream", "url": f"https://y/{i % 50}", "channel": "c", "title": "t"})
                for i in range(10_000)]
        t0 = time.perf_counter()
        out = fs.source_links(rows, limit=100)
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertEqual(out.count("\n") + 1, 50)            # deduped by url


class TestRetry(unittest.TestCase):
    def test_remember_dossier_fails_open(self):
        # RETRY GAP: remember_dossier — one POST to the memory server; failure is logged only
        import urllib.request as ur
        with patch.object(ur, "urlopen", side_effect=OSError("down")) as uo, redirect_stdout(io.StringIO()) as b:
            fs.remember_dossier("X", "s")
        self.assertEqual(uo.call_count, 1)
        self.assertIn("remember dossier X", b.getvalue())

    def test_extract_names_empty_llm(self):
        # RETRY GAP: extract_names/call_openrouter — one call; empty reply -> no names
        fs.nj.call_openrouter = MagicMock(return_value="")
        self.assertEqual(fs.extract_names("blob", "c"), [])
        self.assertEqual(fs.nj.call_openrouter.call_count, 1)

    def test_slack_failure_swallowed(self):
        fs.nova_config.post_both.side_effect = RuntimeError("slack down")
        with redirect_stdout(io.StringIO()) as b:
            fs.slack("x")
        fs.nova_config.post_both.side_effect = None
        self.assertIn("slack: slack down", b.getvalue())


class TestUnit(unittest.TestCase):
    def test_source_links_reddit_and_skips(self):
        rows = [(1, {"type": "reddit", "post_id": "t3_abc", "subreddit": "watches", "title": "x" * 200}),
                (2, {"type": "reddit", "post_id": "", "subreddit": "w"}), (3, None)]
        out = fs.source_links(rows)
        self.assertIn("(https://www.reddit.com/r/watches/comments/abc/)", out)
        self.assertEqual(out.count("- ["), 1)
        self.assertIn("…", out)

    def test_extract_names_filters(self):
        fs.nj.call_openrouter = MagicMock(return_value="Nicholas, A, " + "x" * 60 + "\nMookie")
        self.assertEqual(fs.extract_names("b", "c"), ["Nicholas", "Mookie"])


class TestIntegration(unittest.TestCase):
    def test_discover_guests_skips_cast_and_marks_scanned(self):
        fs.nj.call_openrouter = MagicMock(return_value="Watch Nicholas, New Guy")
        mem = _Cur({"DISTINCT metadata": [("vid1", "@chan")], "part'='transcript": [("t" * 300,)]})
        ops = _Cur({"fishbowl_scanned WHERE": []})
        with redirect_stdout(io.StringIO()):
            fs.discover_guests(mem, ops)
        inserts = [p for s, p in zip(ops.sql, ops.params) if "INSERT INTO fishbowl_people" in s]
        self.assertEqual(inserts, [("New Guy", "New Guy")])
        self.assertTrue(any("INSERT INTO fishbowl_scanned" in s for s in ops.sql))

    def test_reads_memories_db_writes_ops_db(self):
        self.assertIn("dbname=nova_memories", fs.MEM_DSN)
        self.assertIn("dbname=nova_ops", fs.OPS_DSN)


class TestFunctional(unittest.TestCase):
    def _main(self, mems, dossier="Fresh dossier."):
        fs.nj.call_openrouter = MagicMock(return_value=dossier)
        fs.nova_config.post_both.reset_mock()
        mem = _Cur({"DISTINCT metadata": []})
        ops = _Cur({"kind='guest'": [], "kind='alias'": [], "SELECT signature": [("It's Hard", None, None)]})
        conns = [MagicMock(cursor=MagicMock(return_value=mem)), MagicMock(cursor=MagicMock(return_value=ops))]
        with patch.object(fs.psycopg2, "connect", side_effect=conns), redirect_stdout(io.StringIO()), \
                patch.object(fs, "evidence", return_value=_ev() if mems else None):
            fs.main()
        return ops

    def test_refreshes_every_dossier_without_vector_or_slack_spam(self):
        with patch.object(fs, "remember_dossier") as rd:
            ops = self._main([("Nicholas said things",)])
        ups = [p for s, p in zip(ops.sql, ops.params) if "summary=EXCLUDED.summary" in s]
        self.assertEqual(len(ups), len({p["name"] for p in fs.PEOPLE}))
        self.assertEqual(ups[0][3], "Fresh dossier.")
        rd.assert_not_called()
        fs.nova_config.post_both.assert_not_called()

    def test_no_memories_posts_one_hourglass(self):
        ops = self._main([])
        self.assertFalse(any("summary=EXCLUDED.summary" in s for s in ops.sql))
        fs.nova_config.post_both.assert_called_once()
        self.assertIn("Fishbowl dossiers", fs.nova_config.post_both.call_args[0][0])


class TestFrame(unittest.TestCase):
    def test_import_smoke_with_stubbed_siblings(self):
        code = ("import sys, types; sys.path.insert(0, sys.argv[1])\n"
                "for n in ('nova_journal', 'nova_voice'): sys.modules[n] = types.ModuleType(n)\n"
                "import nova_fishbowl_summaries as f; print(len(f.PEOPLE))\n")
        r = subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "NOVA_TEST_QUIET": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(int(r.stdout.strip()), len(fs.PEOPLE))

    def test_import_never_runs_main(self):
        self.assertIn('if __name__ == "__main__":', SRC)
        with patch.object(psycopg2, "connect", side_effect=AssertionError("import must not connect")):
            _load()


class TestEvidenceAndRulings(unittest.TestCase):
    """2026-12-22 rebuild: whole-word evidence from every stream, and the PERSON / NOT_A_PERSON / ALIAS_OF ruling."""

    def test_alias_pattern_matches_whole_words_only(self):
        rx = lambda *a: re.compile(fs.alias_pattern(a).replace(r"\m", r"\b").replace(r"\M", r"\b"), re.I)
        self.assertIsNone(rx("Ali").search("a quality watch"))
        self.assertIsNone(rx("Curl").search("Uncle Curly"))
        self.assertTrue(rx("Curly", "Curl").search("hello CURLY!"))
        self.assertTrue(rx("watch nicholas").search("Watch   Nicholas said"))
        self.assertTrue(rx("G.D.").search("thanks G.D. for"))
        self.assertIsNone(rx("G.D.").search("GoDaddy"))            # the dots are literal, not wildcards

    def test_excerpt_is_centred_on_the_mention(self):
        text = "x " * 600 + "hello Curly there " + "y " * 600
        out = fs.excerpt(text, fs.alias_pattern(["Curly"]))
        self.assertIn("hello Curly there", out)
        self.assertLess(len(out), 2 * fs.WINDOW + 10)
        self.assertNotIn("\n", fs.excerpt("a\nCurly\nb", fs.alias_pattern(["Curly"])))

    def test_evidence_none_when_never_mentioned(self):
        self.assertIsNone(fs.evidence(_Cur({"count(*)": [(0, 0, None, None)]}), ["Nobody"]))

    def test_evidence_counts_and_samples(self):
        import datetime as dt
        d = dt.datetime(2026, 12, 20)
        cur = _Cur({"SELECT count(*)": [(120, 9, dt.datetime(2026, 7, 1), d)],
                    "GROUP BY 1": [("The Franchise Club", 7), (None, 2)],
                    "row_number()": [(d, "The Franchise Club", "chat", "@a: hi Curly"), (d, None, None, "Curly spoke")]})
        ev = fs.evidence(cur, ["Curly"])
        self.assertEqual((ev["mentions"], ev["streams"]), (120, 9))
        self.assertEqual(ev["channels"], [("The Franchise Club", 7), ("unknown", 2)])
        self.assertEqual(ev["excerpts"][0], "[2026-12-20 · The Franchise Club · chat] @a: hi Curly…")
        self.assertTrue(ev["excerpts"][1].startswith("[2026-12-20 · unknown · transcript]"))
        self.assertTrue(all("superseded_by IS NULL" in s for s in cur.sql))     # repaired transcripts are not re-read
        self.assertEqual(cur.params[2][1:], (fs.RECENT, fs.RECENT, fs.RECENT, fs.SPREAD, fs.RECENT + fs.SPREAD))

    def test_parse_ruling(self):
        roster = ["Curly", "Tim Write"]
        self.assertEqual(fs.parse_ruling("PERSON\nHe hosts.", roster), ("person", None, "He hosts."))
        self.assertEqual(fs.parse_ruling("**ALIAS_OF:** curly", roster), ("alias", "Curly", ""))
        self.assertEqual(fs.parse_ruling("NOT_A_PERSON: a watch brand.", roster), ("ignored", "a watch brand", ""))
        self.assertEqual(fs.parse_ruling("NOT_A_PERSON", roster), ("ignored", "not one person", ""))
        self.assertEqual(fs.parse_ruling("A dossier with no ruling.", roster), ("person", None, "A dossier with no ruling."))
        self.assertEqual(fs.parse_ruling(None), ("person", None, ""))

    def test_alias_of_a_name_not_on_the_roster_is_not_trusted(self):
        self.assertEqual(fs.parse_ruling("ALIAS_OF: Somebody Else\nStill a dossier.", ["Curly"]),
                         ("person", None, "Still a dossier."))

    def test_plausible_name_rejects_sentence_fragments(self):
        bad = ["None identified in this excerpt.", "Based on the transcript", '" "Oh', "X",
               "and the transcript mentions Gerald Genta", "Little Mister's fishbowl... wait", "one two three four five"]
        good = ["Dr. Bob", "Mike the Snake", "Curly", "MT-85", "O'Sheen"]
        self.assertEqual([n for n in bad + good if fs.plausible_name(n)], good)

    def test_build_roster_folds_alias_rows_into_their_person(self):
        ops = _Cur({"kind='alias'": [("Curl", "→ Curly"), ("Archie", "→ Archie Luxury")],
                    "kind='guest'": [("Curly",), ("Bear Clooney",)]})
        roster = {r["name"]: r for r in fs.build_roster(ops)}
        self.assertEqual(roster["Curly"]["aliases"], ["curly", "uncle curly", "Curly", "Curl"])
        self.assertEqual(roster["Curly"]["kind"], "cast")                  # the Franchise Club host is on the cast list
        self.assertIn("Archie", roster["Archie Luxury"]["aliases"])
        self.assertEqual(roster["Bear Clooney"]["kind"], "cast")           # a cast member with a stray guest row stays cast
        self.assertEqual(sum(1 for r in roster if r == "TP Gentleman"), 1)
        self.assertIn("anthony farrer", roster["TP Gentleman"]["aliases"])  # the two PEOPLE entries are merged
        self.assertNotIn("Curl", roster)

    def _run(self, reply, ev, argv=("--no-discover",), row=(None, None, None), kind="guest"):
        fs.nj.call_openrouter = MagicMock(return_value=reply)
        ops = _Cur({"kind='alias'": [], "kind='guest'": [("Curly",), ("Rolex",)] if kind == "guest" else [],
                    "SELECT signature": [row]})
        mem = MagicMock()
        people = [] if kind == "guest" else [{"name": "Curly", "aliases": ["curly"], "channels": ["@c"]}]
        with patch.object(fs, "_connect", side_effect=[MagicMock(cursor=MagicMock(return_value=mem)),
                                                       MagicMock(cursor=MagicMock(return_value=ops))]), \
                patch.object(fs, "evidence", return_value=ev), patch.object(fs, "PEOPLE", people), \
                patch.object(fs, "ensure_people"), redirect_stdout(io.StringIO()) as out:
            fs.main(list(argv))
        return ops, out.getvalue()

    def test_not_a_person_ruling_marks_the_row_ignored(self):
        ops, _ = self._run("NOT_A_PERSON: a watch brand", _ev())
        hits = [p for s, p in zip(ops.sql, ops.params) if "kind='ignored'" in s]
        self.assertEqual(hits[0], ("a watch brand", 40, "Curly"))
        self.assertFalse(any("summary=EXCLUDED.summary" in s for s in ops.sql))

    def test_alias_ruling_leaves_a_tombstone(self):
        ops, _ = self._run("ALIAS_OF: Curly", _ev(), argv=("--no-discover", "--only", "Rolex"))
        hits = [p for s, p in zip(ops.sql, ops.params) if "kind='alias'" in s and s.startswith("UPDATE")]
        self.assertEqual(hits, [("→ Curly", 40, "Rolex")])

    def test_alias_chains_resolve_to_the_person(self):
        ops = _Cur({"kind='alias'": [("Dubs", "→ T-Dubs"), ("T-Dubs", "→ Dubsy"), ("A", "→ B"), ("B", "→ A")],
                    "kind='guest'": [("Dubsy",)]})
        with patch.object(fs, "PEOPLE", []):
            roster = {r["name"]: r for r in fs.build_roster(ops)}        # the A/B loop must not hang
        self.assertEqual(roster["Dubsy"]["aliases"], ["Dubsy", "Dubs", "T-Dubs"])

    def test_two_names_cannot_be_made_aliases_of_each_other(self):
        fs.nj.call_openrouter = MagicMock(side_effect=lambda system, user, **k:
                                          "ALIAS_OF: Rolex" if "NAME: Curly" in user else "ALIAS_OF: Curly")
        ops = _Cur({"kind='alias'": [], "kind='guest'": [("Curly",), ("Rolex",)], "SELECT signature": [(None, None, None)]})
        with patch.object(fs, "_connect", side_effect=[MagicMock(), MagicMock(cursor=MagicMock(return_value=ops))]), \
                patch.object(fs, "evidence", return_value=_ev()), patch.object(fs, "PEOPLE", []), \
                patch.object(fs, "ensure_people"), redirect_stdout(io.StringIO()) as out:
            fs.main(["--no-discover", "--workers", "1"])
        hits = [p for s, p in zip(ops.sql, ops.params) if "kind='alias'" in s and s.startswith("UPDATE")]
        self.assertEqual(hits, [("→ Rolex", 40, "Curly")])                 # the first ruling stands, the mirror is dropped
        self.assertIn("Rolex: alias of Curly not applied", out.getvalue())

    def test_cast_prompt_asks_for_a_dossier_even_for_a_channel(self):
        fs.nj.call_openrouter = MagicMock(return_value="PERSON\nx")
        fs.summarize("The Franchise Club", ["@TheFranchiseClub"], _ev(), cast=True)
        self.assertIn("curated cast list", fs.nj.call_openrouter.call_args[0][0])
        fs.summarize("Somebody", ["guest appearances"], _ev())
        self.assertNotIn("curated cast list", fs.nj.call_openrouter.call_args[0][0])

    def test_archie_and_paul_pluta_are_one_entry(self):
        names = [p["name"] for p in fs.PEOPLE]
        self.assertNotIn("Paul Pluta", names)
        archie = next(p for p in fs.PEOPLE if p["name"] == "Archie Luxury")
        self.assertIn("paul pluta", archie["aliases"]); self.assertIn("@PaulPlutaPrestige", archie["channels"])

    def test_cast_member_cannot_be_ruled_out(self):
        ops, out = self._run("NOT_A_PERSON: generic", _ev(), kind="cast")
        self.assertFalse(any("kind='ignored'" in s for s in ops.sql))
        self.assertIn("ignored for a cast member", out)

    def test_too_few_mentions_gets_no_dossier_and_drops_the_old_one(self):
        ops, out = self._run("PERSON\nx", _ev(n=3, streams=1), row=(None, None, "old junk"))
        self.assertEqual(fs.nj.call_openrouter.call_count, 0)
        self.assertTrue(any(s.startswith("UPDATE fishbowl_people SET summary=NULL") for s in ops.sql))
        self.assertIn("too few for a dossier", out)

    def test_unchanged_person_is_not_rewritten_unless_all(self):
        import datetime as dt
        fresh = (None, dt.datetime(2026, 12, 2), "current dossier")           # written after the last mention
        self._run("PERSON\nnew", _ev(), row=fresh)
        self.assertEqual(fs.nj.call_openrouter.call_count, 0)
        ops, _ = self._run("PERSON\nnew", _ev(), argv=("--no-discover", "--all"), row=fresh)
        ups = [p for s, p in zip(ops.sql, ops.params) if "summary=EXCLUDED.summary" in s]
        self.assertEqual([u[3] for u in ups], ["new", "new"])
        self.assertEqual(ups[0][2], "The Franchise Club, ARCHIELUXURY")        # a guest's channels come from the record


if __name__ == "__main__":
    unittest.main()
