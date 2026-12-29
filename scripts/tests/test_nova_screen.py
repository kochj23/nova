#!/usr/bin/env python3
"""Tests for nova_screen.py and nova_app_smoke.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Written by Jordan Koch (via Claude).

No UI control and no Screen Recording permission needed: every capture, click and launch is mocked. The one test
that runs the real Vision OCR tool reads a committed PNG (fixtures/nova_screen/known_text_2x.png, drawn offscreen by
render_known_text.swift next to it) and skips off macOS or when the tool cannot be built.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import nova_screen as ns        # noqa: E402
import nova_app_smoke as smoke  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "nova_screen"
# Real output of `nova_vision_ocr --json` on the 2x (800x400 px) and 1x (400x200 px) renders of the same canvas.
OCR_2X, OCR_1X = (json.loads(line) for line in (FIX / "ocr_output.jsonl").read_text().splitlines())
PNG = FIX / "known_text_2x.png"
# What render_known_text.swift drew, in 2x pixels: text -> (x, y, w, h), origin top-left.
DRAWN = {"Options": (80, 60, 148, 52), "NEW GAME": (440, 60, 226, 52), "Score: 16": (80, 240, 176, 52),
         "Options#2": (440, 240, 148, 52)}
EXAMPLE = SCRIPTS / "smoke" / "gtnw-games.example.json"
WIN = ns.Window(7, "Demo", "Main", 100.0, 50.0, 400.0, 200.0)
SOURCES = [SCRIPTS / n for n in ("nova_screen.py", "nova_app_smoke.py", "nova_screen_tool.swift", "nova_vision_ocr.swift")]


def inside(point, box):
    x, y, w, h = box
    return x <= point[0] <= x + w and y <= point[1] <= y + h


def words_2x():
    return ns.parse_ocr(OCR_2X)


def fake_run(calls, ocr=OCR_2X, click_rc=0, preflight_rc=0):
    """subprocess.run stand-in for the native helpers: records argv, never touches the screen."""
    def run(argv, *a, **k):
        calls.append(list(argv))
        if "preflight" in argv:
            return SimpleNamespace(returncode=preflight_rc, stdout="ok\n", stderr="")
        if "shot" in argv:
            Path(argv[-1]).write_bytes(b"png")
            return SimpleNamespace(returncode=0, stdout="800x400\n", stderr="")
        if "--json" in argv:
            return SimpleNamespace(returncode=0, stdout=json.dumps(ocr), stderr="")
        if "click" in argv:
            return SimpleNamespace(returncode=click_rc, stdout="", stderr="refused: another app covers the point")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return run


class Mocked(unittest.TestCase):
    """Native helpers, session state and Screen Sharing all faked; input allowed unless a test says otherwise."""
    env = {ns.ALLOW_ENV: "1"}
    state = "unlocked"
    sharing = False

    def setUp(self):
        import nova_screen_share
        self.calls = []
        for p in (patch.object(ns, "native", lambda stem: f"/fake/{stem}"),
                  patch.object(ns, "_screen_state", lambda: self.state),
                  patch.object(nova_screen_share, "active", lambda *a: self.sharing),
                  patch.object(ns.subprocess, "run", fake_run(self.calls)),
                  patch.object(ns.time, "sleep", lambda s: None),
                  patch.object(ns.sys, "platform", "darwin"),
                  patch.dict(os.environ, self.env)):
            p.start(); self.addCleanup(p.stop)
        if not self.env:
            os.environ.pop(ns.ALLOW_ENV, None)

    def near(self, point, want):
        self.assertAlmostEqual(point[0], want[0], delta=0.01)
        self.assertAlmostEqual(point[1], want[1], delta=0.01)

    def clicks(self):
        return [c for c in self.calls if "click" in c]


class TestSecurity(Mocked):
    env = {}

    def test_click_refused_without_env_var(self):
        with self.assertRaises(ns.InputRefused) as e:
            ns.click_word(WIN, "NEW GAME")
        self.assertIn(ns.ALLOW_ENV, str(e.exception))
        self.assertEqual(self.calls, [])        # refused before any capture, let alone a click

    def test_env_var_must_be_exactly_1(self):
        for v in ("0", "true", "yes", ""):
            with patch.dict(os.environ, {ns.ALLOW_ENV: v}), self.assertRaises(ns.InputRefused):
                ns.click_word(WIN, "NEW GAME")
        self.assertEqual(self.clicks(), [])

    def test_click_refused_when_screen_locked(self):
        self.state = "locked"
        with patch.dict(os.environ, {ns.ALLOW_ENV: "1"}), self.assertRaises(ns.InputRefused) as e:
            ns.click_word(WIN, "NEW GAME")
        self.assertIn("locked", str(e.exception))
        self.assertEqual(self.clicks(), [])

    def test_click_refused_during_screen_sharing(self):
        self.sharing = True
        with patch.dict(os.environ, {ns.ALLOW_ENV: "1"}), self.assertRaises(ns.InputRefused) as e:
            ns.click_word(WIN, "NEW GAME")
        self.assertIn("Screen Sharing", str(e.exception))
        self.assertEqual(self.clicks(), [])

    def test_native_click_checks_the_env_var_itself(self):
        src = (SCRIPTS / "nova_screen_tool.swift").read_text()
        click = src[src.index('case "click":'):]
        self.assertLess(click.index(f'environment["{ns.ALLOW_ENV}"] == "1"'), click.index(".post(tap:"))

    def test_no_shell_and_no_secrets_or_private_details_in_source(self):
        home = str(Path.home())
        for p in SOURCES + [EXAMPLE]:
            s = p.read_text()
            self.assertNotIn("shell=True", s, p.name)
            self.assertNotIn("os.system", s, p.name)
            self.assertNotIn(home, s, p.name)
            self.assertIsNone(re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", s), p.name)
            self.assertIsNone(re.search(r"(?i)(password|token|api[_-]?key)\s*=\s*['\"]\w+", s), p.name)

    def test_launch_must_be_an_argv_list(self):
        spec = json.loads(EXAMPLE.read_text())
        spec["launch"] = "open -a 'GTNW Games'; rm -rf x"
        self.assertTrue(any("launch" in b for b in smoke.validate(spec)))


class TestPerformance(unittest.TestCase):
    def test_matching_10k_words_is_fast(self):
        words = [{"text": f"word{i}", "x": i % 100 * 10.0, "y": i // 100 * 10.0, "w": 9.0, "h": 9.0,
                  "confidence": 1.0, "line": i // 100} for i in range(10_000)]
        t = time.perf_counter()
        one = ns.match_words(words, "word9999", exact=True)
        many = ns.match_words(words, "word99 word100")
        self.assertLess(time.perf_counter() - t, 1.0)
        self.assertEqual(len(one), 1)
        self.assertEqual(many, [])      # word99 ends line 0, word100 starts line 1: a phrase never spans lines

    def test_parsing_10k_lines_is_fast(self):
        obj = {"lines": [["alpha beta gamma", 0.1, i / 10_000, 0.3, 0.0001] for i in range(10_000)]}
        t = time.perf_counter()
        words = ns.parse_ocr(obj, (1000, 1000))
        self.assertLess(time.perf_counter() - t, 1.0)
        self.assertEqual(len(words), 30_000)


class TestRetry(Mocked):
    def test_wait_for_word_polls_until_the_word_shows(self):
        seq = [ns.ScreenError("no window yet"), None, (5.0, 6.0)]

        def find(*a, **k):
            v = seq.pop(0)
            if isinstance(v, Exception):
                raise v
            return v
        with patch.object(ns, "find_word", find):
            self.assertEqual(ns.wait_for_word(WIN, "ready", timeout=30, interval=0.01), (5.0, 6.0))
        self.assertEqual(seq, [])       # three attempts: a failed capture, a miss, then the hit

    def test_wait_for_word_times_out_to_none(self):
        attempts = []
        with patch.object(ns, "find_word", lambda *a, **k: attempts.append(1)):
            self.assertIsNone(ns.wait_for_word(WIN, "never", timeout=0.05, interval=0.01))
        self.assertGreaterEqual(len(attempts), 1)

    def test_zero_timeout_looks_exactly_once(self):
        attempts = []
        with patch.object(ns, "find_word", lambda *a, **k: attempts.append(1)):
            self.assertIsNone(ns.wait_for_word(WIN, "never", timeout=0))
        self.assertEqual(len(attempts), 1)


class TestUnit(unittest.TestCase):
    # ── OCR output parsing ──
    def test_parse_real_output_gives_words_in_pixels(self):
        w = words_2x()
        self.assertEqual([x["text"] for x in w], ["Options", "NEW", "GAME", "Score:", "16", "Options"])
        self.assertEqual([x["line"] for x in w], [0, 1, 1, 2, 2, 3])
        self.assertEqual(set(w[0]), {"text", "x", "y", "w", "h", "confidence", "line"})
        self.assertTrue(inside(ns.centre(w[0]), DRAWN["Options"]))
        self.assertEqual(w[0]["confidence"], 1)

    def test_parse_lines_only_output_splits_each_line_by_characters(self):
        lines_only = {"file": "f.png", "lines": OCR_2X["lines"]}     # the shape the gamevids tools/ocr tool prints
        w = ns.parse_ocr(lines_only, (800, 400))
        self.assertEqual([x["text"] for x in w], ["Options", "NEW", "GAME", "Score:", "16", "Options"])
        self.assertIsNone(w[0]["confidence"])
        self.assertTrue(inside(ns.centre(ns.match_words(w, "NEW GAME")[0]), DRAWN["NEW GAME"]))
        self.assertLess(w[1]["x"], w[2]["x"])

    def test_parse_empty_and_unreadable_image(self):
        self.assertEqual(ns.parse_ocr({"lines": []}, (10, 10)), [])
        self.assertEqual(ns.parse_ocr({"file": "x", "width": 0, "height": 0, "lines": [], "conf": [], "words": []}), [])

    def test_png_size_and_non_png(self):
        self.assertEqual(ns.png_size(PNG), (800, 400))
        with self.assertRaises(ns.ScreenError):
            ns.png_size(FIX / "ocr_output.jsonl")

    # ── matching ──
    def test_match_is_case_insensitive(self):
        self.assertEqual(len(ns.match_words(words_2x(), "oPtIoNs")), 2)
        self.assertEqual(len(ns.match_words(words_2x(), "new game", exact=True)), 1)

    def test_match_ignores_surrounding_punctuation(self):
        self.assertEqual(ns.match_words(words_2x(), "score", exact=True)[0]["text"], "Score:")
        self.assertEqual(ns.match_words(words_2x(), "(Score!)", exact=True)[0]["text"], "Score:")
        self.assertEqual(ns.norm("“Options…”"), "options")

    def test_exact_versus_substring(self):
        self.assertEqual(len(ns.match_words(words_2x(), "option")), 2)
        self.assertEqual(ns.match_words(words_2x(), "option", exact=True), [])
        self.assertEqual(len(ns.match_words(words_2x(), "ew gam")), 1)
        self.assertEqual(ns.match_words(words_2x(), "ew gam", exact=True), [])

    def test_phrase_box_spans_its_words(self):
        box = ns.match_words(words_2x(), "NEW GAME")[0]
        self.assertEqual(box["text"], "NEW GAME")
        self.assertTrue(inside(ns.centre(box), DRAWN["NEW GAME"]))
        self.assertGreater(box["w"], 200)

    def test_nth_is_reading_order(self):
        with patch.object(ns, "read_words", lambda p: words_2x()):
            first, second = ns.find_word(PNG, "options"), ns.find_word(PNG, "options", nth=1)
            self.assertTrue(inside(first, DRAWN["Options"]))
            self.assertTrue(inside(second, DRAWN["Options#2"]))
            self.assertIsNone(ns.find_word(PNG, "options", nth=2))

    def test_not_found_and_bad_arguments(self):
        self.assertEqual(ns.match_words(words_2x(), "launch"), [])
        self.assertEqual(ns.match_words([], "anything"), [])
        with patch.object(ns, "read_words", lambda p: words_2x()):
            self.assertIsNone(ns.find_word(PNG, "launch"))
            with self.assertRaises(ValueError):
                ns.find_word(PNG, "options", nth=-1)
        with self.assertRaises(ValueError):
            ns.match_words(words_2x(), " ... ")

    def test_digits_survive_at_native_size(self):
        self.assertEqual(ns.match_words(words_2x(), "16", exact=True)[0]["text"], "16")

    # ── pixel -> screen point ──
    def test_to_screen_point_1x(self):
        self.assertEqual(ns.to_screen_point(120, 40, scale=1), (120, 40))
        self.assertEqual(ns.to_screen_point(120, 40, scale=1, origin=(300, 200)), (420, 240))

    def test_to_screen_point_2x_with_window_offset(self):
        self.assertEqual(ns.to_screen_point(554, 87, scale=2, origin=(100, 50)), (377.0, 93.5))
        self.assertEqual(ns.to_screen_point(0, 0, scale=2, origin=(-1440, 30)), (-1440, 30))   # display left of main

    def test_to_screen_point_rejects_bad_scale(self):
        for s in (0, -2):
            with self.assertRaises(ValueError):
                ns.to_screen_point(1, 1, scale=s)

    def test_same_word_lands_on_the_same_screen_point_at_1x_and_2x(self):
        a = ns.to_screen_point(*ns.centre(ns.match_words(ns.parse_ocr(OCR_2X), "NEW GAME")[0]), scale=2, origin=(10, 20))
        b = ns.to_screen_point(*ns.centre(ns.match_words(ns.parse_ocr(OCR_1X), "NEW GAME")[0]), scale=1, origin=(10, 20))
        self.assertAlmostEqual(a[0], b[0], delta=3)
        self.assertAlmostEqual(a[1], b[1], delta=3)

    # ── windows ──
    def test_parse_windows(self):
        out = "12\tDemo\tMain\t100,50,400,200\n13\tSafari\t\t-3456,39,3334,1320\njunk\n14\tX\tY\tbad\n"
        self.assertEqual(ns.parse_windows(out), [WIN._replace(id=12), ns.Window(13, "Safari", "", -3456.0, 39.0, 3334.0, 1320.0)])

    def test_status_is_falsy_with_a_reason(self):
        s = ns.Status(False, "screen is locked")
        self.assertFalse(s)
        self.assertEqual(s.reason, "screen is locked")
        self.assertTrue(ns.Status(True, "ok"))

    # ── step files ──
    def test_example_step_file_is_valid_and_marked(self):
        spec = json.loads(EXAMPLE.read_text())
        self.assertEqual(smoke.validate(spec), [])
        self.assertIs(spec["example"], True)
        self.assertIn("EXAMPLE", spec["_note"])

    def test_validation_names_every_problem(self):
        bad = smoke.validate({"app": "", "launch": [], "steps": [
            {"kind": "press_key", "word": "x", "timeout": 1},
            {"kind": "click_word", "word": "...", "timeout": 1},
            {"kind": "expect_word", "word": "x"},
            {"kind": "expect_word", "word": "x", "timeout": -1},
            {"kind": "expect_word", "word": "x", "timeout": 1, "nth": -1, "exact": "yes", "shell": "x"},
            "nope"]})
        text = "\n".join(bad)
        for needle in ("app:", "launch:", "step 1: kind", "step 2: word", "step 3: timeout", "step 4: timeout",
                       "step 5: nth", "step 5: exact", "step 5: unknown field(s) shell", "step 6: must be an object"):
            self.assertIn(needle, text)

    def test_validation_of_non_objects_and_missing_steps(self):
        self.assertEqual(len(smoke.validate([])), 1)
        self.assertTrue(any("steps" in b for b in smoke.validate({"app": "A", "launch": ["open"], "steps": []})))
        self.assertTrue(any("timeout" in b for b in smoke.validate(
            {"app": "A", "launch": ["open"], "steps": [{"kind": "expect_word", "word": "x", "timeout": True}]})))


class TestIntegration(Mocked):
    def test_screen_ok_true_then_false_for_each_reason(self):
        self.assertTrue(ns.screen_ok())
        self.state = "locked"
        self.assertEqual(tuple(ns.screen_ok()), (False, "screen is locked"))
        self.state = "unknown"
        self.assertIn("no GUI session", ns.screen_ok().reason)
        self.state = "unlocked"
        with patch.object(ns.subprocess, "run", fake_run([], preflight_rc=1)):
            self.assertIn("Screen Recording", ns.screen_ok().reason)
        with patch.object(ns, "native", side_effect=ns.ScreenError("cannot build nova_screen_tool")):
            s = ns.screen_ok()
            self.assertFalse(s)
            self.assertIn("capture unavailable", s.reason)
        with patch.object(ns.sys, "platform", "linux"):
            self.assertFalse(ns.screen_ok())

    def test_lock_state_comes_from_the_shared_reader(self):
        src = (SCRIPTS / "nova_screen.py").read_text()
        self.assertIn("nova_escalation.screen_state()", src)
        self.assertIn("nova_screen_share.active()", src)
        self.assertNotIn("CGSSessionScreenIsLocked", src)     # not re-implemented here

    def test_find_word_in_window_maps_pixels_through_scale_and_origin(self):
        self.near(ns.find_word(WIN, "NEW GAME"), (377.0, 93.5))     # 2x capture of a 400 pt wide window
        with patch.object(ns.subprocess, "run", fake_run(self.calls, ocr=OCR_1X)):
            x, y = ns.find_word(WIN, "NEW GAME")                           # 1x capture: scale 1
        self.assertAlmostEqual(x, 377, delta=3)
        self.assertAlmostEqual(y, 93.5, delta=3)
        self.assertIsNone(ns.find_word(WIN, "launch"))

    def test_app_name_resolves_to_its_largest_window(self):
        listing = "3\tDemo\tPalette\t0,0,100,100\n7\tDemo\tMain\t100,50,400,200\n9\tOther\tMain\t0,0,900,900\n"
        real = fake_run(self.calls)

        def run(argv, *a, **k):
            if "windows" in argv:
                return SimpleNamespace(returncode=0, stdout=listing, stderr="")
            return real(argv, *a, **k)
        with patch.object(ns.subprocess, "run", run):
            self.assertEqual(ns.find_window("Demo"), WIN)
            self.near(ns.find_word("Demo", "NEW GAME"), (377.0, 93.5))
            with self.assertRaises(ns.ScreenError):
                ns.find_window("Missing")

    def test_app_demo_calls_ocr_through_the_helper_with_the_same_command(self):
        """The switched caller: same argv, same parse, same result as the expression it replaced."""
        import nova_app_demo as demo
        self.assertIs(demo.nova_screen, ns)
        self.assertEqual((SCRIPTS / "nova_app_demo.py").read_text().count("nova_screen.ocr_json(p, OCR_TOOL)"), 4)
        for stdout in (json.dumps({"file": "p.png", "lines": OCR_2X["lines"]}) + "\n", ""):
            seen = []

            def run(argv, **k):
                seen.append((argv, k)); return SimpleNamespace(stdout=stdout)
            with patch.object(subprocess, "run", run):
                p = "/x/rec/slug.o.png"
                old = json.loads(subprocess.run([f"{demo.G}/tools/ocr/ocr", p], capture_output=True, text=True).stdout or '{"lines":[]}')
                new = ns.ocr_json(p, demo.OCR_TOOL)
                tour = object.__new__(demo.Tour)
                with patch.object(demo.Tour, "shot", lambda self, name="o": p):
                    lines = tour.ocr()
            self.assertEqual(new, old)
            self.assertEqual(lines, old["lines"])
            self.assertEqual(seen[0], seen[1])
            self.assertEqual(seen[1], seen[2])


class TestFunctional(Mocked):
    def test_click_word_clicks_the_screen_point_of_the_word(self):
        self.near(ns.click_word(WIN, "NEW GAME", exact=True), (377.0, 93.5))
        self.assertEqual(self.clicks(), [["/fake/nova_screen_tool", "click", "7", "377.0", "93.5"]])
        kinds = [next(k for k in ("preflight", "shot", "--json", "click") if k in c) for c in self.calls]
        self.assertEqual(kinds, ["preflight", "shot", "--json", "click"])

    def test_click_word_missing_word_raises_and_does_not_click(self):
        with self.assertRaises(ns.WordNotFound):
            ns.click_word(WIN, "launch")
        self.assertEqual(self.clicks(), [])

    def test_native_refusal_surfaces_as_input_refused(self):
        with patch.object(ns.subprocess, "run", fake_run(self.calls, click_rc=3)), self.assertRaises(ns.InputRefused) as e:
            ns.click_word(WIN, "NEW GAME")
        self.assertIn("covers the point", str(e.exception))

    def _spec(self):
        return {"app": "Demo", "launch": ["open", "-g", "-j", "-a", "Demo"], "steps": [
            {"kind": "wait_for_word", "word": "NEW GAME", "timeout": 5},
            {"kind": "expect_no_word", "word": "Traceback", "timeout": 0},
            {"kind": "click_word", "word": "NEW GAME", "timeout": 1},
            {"kind": "expect_word", "word": "launch", "timeout": 0},
            {"kind": "expect_word", "word": "Options", "timeout": 0}]}

    def test_smoke_run_writes_result_json_and_final_screenshot(self):
        listing = "7\tDemo\tMain\t100,50,400,200\n"
        real = fake_run(self.calls)

        def run(argv, *a, **k):
            if "windows" in argv:
                return SimpleNamespace(returncode=0, stdout=listing, stderr="")
            return real(argv, *a, **k)
        with tempfile.TemporaryDirectory() as d, patch.object(ns.subprocess, "run", run), \
                patch.object(smoke.time, "sleep", lambda s: None), patch.object(smoke, "app_version", lambda s: "1.2.3"):
            spec = self._spec()
            res = smoke.run(spec, d)
            saved = json.loads((Path(d) / "demo.smoke.json").read_text())
            self.assertTrue((Path(d) / "demo.smoke.png").exists())
        self.assertEqual(saved, res)
        self.assertEqual((res["app"], res["version"], res["ok"]), ("Demo", "1.2.3", False))
        self.assertEqual([s["ok"] for s in res["steps"]], [True, True, True, False, False])
        self.assertEqual([s["detail"] for s in res["steps"]], ["on screen", "absent", "clicked", "not on screen", "skipped"])
        self.assertTrue(all(isinstance(s["seconds"], float) for s in res["steps"]))
        self.assertEqual(self.calls.count(spec["launch"]), 1)                 # launched once, as given
        self.assertEqual(len(self.clicks()), 1)
        self.assertTrue(res["screenshot"].endswith("demo.smoke.png"))

        with tempfile.TemporaryDirectory() as d, patch.object(ns.subprocess, "run", run), \
                patch.object(smoke.time, "sleep", lambda s: None):
            spec = self._spec(); del spec["steps"][3]
            self.assertTrue(smoke.run(spec, d)["ok"])

    def test_smoke_run_refused_without_env_launches_nothing(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {ns.ALLOW_ENV: "0"}):
            res = smoke.run(self._spec(), d)
            self.assertTrue((Path(d) / "demo.smoke.json").exists())
        self.assertFalse(res["ok"])
        self.assertIn(ns.ALLOW_ENV, res["refused"])
        self.assertEqual(self.calls, [])

    def test_dry_run_prints_the_plan_and_touches_nothing(self):
        out = io.StringIO()
        with patch.object(smoke, "run", side_effect=AssertionError("dry run must not run")), redirect_stdout(out):
            rc = smoke.main([str(EXAMPLE), "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [])
        text = out.getvalue()
        for needle in ("GTNW Games", "EXAMPLE", "open -g -j -a GTNW Games", "click_word", "'NEW GAME'", "timeout 30 s",
                       "nothing launched"):
            self.assertIn(needle, text)

    def test_dry_run_rejects_a_bad_step_file(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, redirect_stderr(err), redirect_stdout(io.StringIO()):
            bad = Path(d) / "bad.json"; bad.write_text('{"app": "A", "launch": "open A", "steps": []}')
            self.assertEqual(smoke.main([str(bad), "--dry-run"]), 2)
            (Path(d) / "broken.json").write_text("{")
            self.assertEqual(smoke.main([str(Path(d) / "broken.json"), "--dry-run"]), 2)
            self.assertEqual(smoke.main([str(Path(d) / "missing.json"), "--dry-run"]), 2)
        self.assertIn("launch:", err.getvalue())
        self.assertEqual(self.calls, [])

    def test_version_read_from_bundle_plist(self):
        import plistlib
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "Demo.app" / "Contents"; c.mkdir(parents=True)
            (c / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "4.5.6"}))
            self.assertEqual(smoke.app_version({"app": "No Such App 0", "bundle": str(c.parent)}), "4.5.6")
        self.assertIsNone(smoke.app_version({"app": "No Such App 0"}))


class TestFrame(unittest.TestCase):
    ENV = {**os.environ, "NOVA_TEST_QUIET": "1"}

    def test_help_exits_zero(self):
        for script in ("nova_screen.py", "nova_app_smoke.py"):
            r = subprocess.run([sys.executable, str(SCRIPTS / script), "--help"], capture_output=True, text=True,
                               timeout=30, env=self.ENV)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("usage", r.stdout)

    def test_dry_run_from_the_command_line(self):
        r = subprocess.run([sys.executable, str(SCRIPTS / "nova_app_smoke.py"), str(EXAMPLE), "--dry-run"],
                           capture_output=True, text=True, timeout=30, env=self.ENV)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry run: nothing launched", r.stdout)

    def test_import_runs_nothing(self):
        self.assertTrue(callable(ns.main) and callable(smoke.main))
        self.assertEqual(ns.ALLOW_ENV, "NOVA_SCREEN_ALLOW_INPUT")

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "needs macOS with swiftc (Apple Vision)")
    def test_end_to_end_real_ocr_on_rendered_text(self):
        """The real Vision tool on a PNG of known text: every returned centre is inside the box that was drawn."""
        try:
            ns.native("nova_vision_ocr")
        except (ns.ScreenError, subprocess.TimeoutExpired) as e:
            self.skipTest(f"OCR tool not built: {e}")
        words = ns.read_words(PNG)
        if not words:
            self.skipTest("Vision returned no text on this machine")
        self.assertTrue(inside(ns.find_word(PNG, "options"), DRAWN["Options"]))
        self.assertTrue(inside(ns.find_word(PNG, "options", nth=1), DRAWN["Options#2"]))
        self.assertTrue(inside(ns.find_word(PNG, "new game", exact=True), DRAWN["NEW GAME"]))
        self.assertTrue(inside(ns.find_word(PNG, "16", exact=True), DRAWN["Score: 16"]))
        self.assertIsNone(ns.find_word(PNG, "launch"))
        self.assertTrue(all(0 <= w["x"] <= 800 and 0 <= w["y"] <= 400 for w in words))


if __name__ == "__main__":
    unittest.main()
