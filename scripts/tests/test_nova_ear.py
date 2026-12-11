#!/usr/bin/env python3
"""Tests for nova_ear.py — the 7 house categories (Security, Performance, Retry, Unit,
Integration, Functional, Frame). Audio is synthesised in a tempdir; PostgreSQL, the listening service and
ffmpeg's loudness pass are mocked. Written by Jordan Koch (via Claude)."""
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

import librosa  # noqa: F401 — load numba now; its first import breaks under a patched sys.stderr
import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import nova_ear as e  # noqa: E402
import nova_hear_listen as hl  # noqa: E402

SRC = (SCRIPTS / "nova_ear.py").read_text()
LOUD = {"integrated_lufs": -11.0, "loudness_range_lu": 5.0, "true_peak_dbtp": -1.5, "peak_to_loudness_db": 9.5}


def tone_wav(path, third, seconds=6, sr=44100):
    import soundfile as sf
    t = np.arange(int(sr * seconds)) / sr
    y = 0.6 * np.sin(2 * np.pi * 55 * t) + sum(0.15 * np.sin(2 * np.pi * 220 * 2 ** (s / 12) * t) for s in (0, third, 7))
    sf.write(path, np.stack([y, y], 1) * 0.5, sr)
    return path


def clicks(bpm=120.0, seconds=8, jitter_ms=0.0, sr=44100, seed=1):
    rng = np.random.default_rng(seed)
    step, n = 15.0 / bpm, int(sr * seconds)
    y = np.zeros(n)
    k = np.arange(int(sr * 0.05))
    hit = np.exp(-k / (sr * 0.008)) * np.sin(2 * np.pi * 180 * k / sr)
    times = []
    for i in range(0, int(seconds / step) - 2, 2):
        at = i * step + 0.1 + rng.normal(0, jitter_ms / 1000)
        j = int(round(at * sr))
        y[j:j + len(hit)] += hit
        times.append(at)
    return y, times


def meas(**over):
    f = dict(onsets_per_s=3.0, sub=0.10, bass=0.50, high=0.02, key="A minor", mode_margin=0.1, perc=0.3,
             centroid=1500, minor=True)
    lo = dict(third_db=4.0, sub_hz=49.0, sub_note="G", harmonics_db=-9.0, low_corr=1.0, infra_share=0.0)
    for k, v in over.items():
        (f if k in f else lo)[k] = v
    return {"file": "x.wav", "features": f, "low_end": lo, "cues": e.cues(f, lo, -10.0)}


def status(m, style="any", remix=False):
    return {c["check"]: c["status"] for c in e.judge(m, style, remix)}


class FakeConn:
    def __init__(self):
        self.sql, self.committed = [], False

    def cursor(self):
        return self

    def execute(self, q, params=None):
        self.sql.append((q, params))

    def fetchone(self):
        return (7,)

    def commit(self):
        self.committed = True


class TestSecurity(unittest.TestCase):
    def test_no_credentials_or_home_paths_in_source(self):
        self.assertIsNone(re.search(r"(password|token|secret|api_key)\s*=\s*['\"]\w", SRC, re.I))
        self.assertNotIn(str(Path.home()), SRC)

    def test_sql_is_parameterized(self):
        self.assertIsNone(re.search(r'execute\(\s*f["\']', SRC))
        c = FakeConn()
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(b"RIFF")
            f.flush()
            e.save_verdict(f.name, {"a": 1}, [], "lofi", "bad", ["sad"], 3, "'; drop table x; --", conn=c)
        q, params = c.sql[-1]
        self.assertIn("%s", q)
        self.assertNotIn("drop table", q)
        self.assertIn("'; drop table x; --", params)
        self.assertTrue(c.committed)

    def test_felt_is_an_allowlist(self):
        with tempfile.NamedTemporaryFile(suffix=".wav") as f, self.assertRaises(ValueError):
            e.save_verdict(f.name, {}, [], "any", "good", ["angry", "x'); --"], 1, "", conn=FakeConn())

    def test_listening_service_takes_bare_inbox_names_only(self):
        with tempfile.TemporaryDirectory() as d, patch.object(hl, "INBOX", d):
            Path(d, "ok.wav").write_bytes(b"RIFF")
            self.assertEqual(hl.inbox_path("ok.wav"), os.path.realpath(os.path.join(d, "ok.wav")))
            for bad in ("../ok.wav", "/etc/passwd", "a/b.wav", ".ok.wav", "ok.wav;rm", "missing.wav", None, 5):
                self.assertIsNone(hl.inbox_path(bad), bad)

    def test_model_text_is_cleaned(self):
        a = hl.parse_ask('{"busy": 9, "dark": 3, "timing": "x", "genre": "<script>dnb</script>", "note": "ok"}')
        self.assertEqual((a["busy"], a["dark"], a["timing"]), (None, 3, "unsure"))
        self.assertNotIn("<", a["genre"])


class TestPerformance(unittest.TestCase):
    def test_judging_is_cheap(self):
        m = meas()
        t0 = time.time()
        for _ in range(2000):
            e.judge(m, "lofi")
        self.assertLess(time.time() - t0, 2.0)

    def test_grid_check_on_eight_seconds_is_fast(self):
        y, _ = clicks()
        t0 = time.time()
        e.grid_timing(y, 44100, 120.0)
        self.assertLess(time.time() - t0, 10.0)


class TestRetry(unittest.TestCase):
    def test_retry_backs_off_then_succeeds(self):
        calls, waits = [], []
        out = e.retry(lambda: calls.append(1) or (1 / 0 if len(calls) < 3 else "ok"), sleep=waits.append)
        self.assertEqual((out, len(calls), waits), ("ok", 3, [1.0, 2.0]))

    def test_retry_raises_the_last_failure(self):
        with self.assertRaises(ZeroDivisionError):
            e.retry(lambda: 1 / 0, tries=2, sleep=lambda s: None)

    def test_decode_retries_ffmpeg(self):
        good = subprocess.CompletedProcess([], 0, np.zeros(8, "<f4").tobytes(), b"")
        bad = subprocess.CompletedProcess([], 1, b"", b"boom")
        with patch.object(e.subprocess, "run", side_effect=[bad, good]) as run, patch.object(e.time, "sleep"):
            self.assertEqual(e.decode("x.wav", 22050).shape, (2, 4))
            self.assertEqual(run.call_count, 2)

    def test_listen_fails_open_after_three_tries(self):
        calls = []

        def post():
            calls.append(1)
            raise OSError("busy")
        with tempfile.TemporaryDirectory() as d, patch.object(e, "INBOX", d), patch.object(e.time, "sleep"), \
                patch.object(e.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                tempfile.NamedTemporaryFile(suffix=".wav") as f, patch.object(sys, "stderr"):
            self.assertIsNone(e.listen(f.name, post=post))
            self.assertEqual(len(calls), 3)
            self.assertEqual(os.listdir(d), [])          # the inbox copy never outlives the call


class TestUnit(unittest.TestCase):
    def test_selftest(self):
        with patch("builtins.print"), patch.object(sys, "stderr"):
            e.selftest()

    def test_density_depends_on_style(self):
        self.assertEqual(status(meas(onsets_per_s=5.85), "lofi")["density"], "FAIL")   # the opener he rejected
        self.assertEqual(status(meas(onsets_per_s=1.91), "lofi")["density"], "PASS")   # its replacement
        self.assertEqual(status(meas(onsets_per_s=9.0), "dnb")["density"], "INFO")

    def test_mode_is_judged_unless_the_key_is_the_source_songs(self):
        major = meas(third_db=-7.3, mode_margin=-0.10)
        self.assertEqual(status(major)["mode"], "FAIL")
        self.assertEqual(status(major, remix=True)["mode"], "INFO")
        self.assertEqual(status(meas())["mode"], "PASS")

    def test_balance_uses_his_library_spread(self):
        self.assertEqual(status(meas(sub=0.76, bass=0.15))["balance"], "FAIL")   # the 76% sub render
        self.assertEqual(status(meas(sub=0.27, bass=0.50))["balance"], "PASS")
        self.assertEqual(status(meas(sub=0.02, bass=0.20))["balance"], "WARN")

    def test_low_end_checks(self):
        s = status(meas(sub_hz=24.0, low_corr=0.4, harmonics_db=-30.0, infra_share=0.05))
        self.assertEqual((s["sub_pitch"], s["mono_bass"], s["small_speakers"], s["infrasound"]),
                         ("FAIL", "FAIL", "WARN", "WARN"))

    def test_grid_timing_separates_tight_from_loose(self):
        tight, times = clicks()
        loose, _ = clicks(jitter_ms=25)
        self.assertLess(e.grid_timing(tight, 44100, 120.0)["p90_ms"], 3)
        self.assertGreater(e.grid_timing(loose, 44100, 120.0)["p90_ms"], 22)
        ev = e.event_timing(tight, 44100, times)
        self.assertEqual(ev["matched"], len(times))
        self.assertLess(ev["p90_ms"], 2)
        self.assertEqual(e.event_timing(tight, 44100, [])["matched"], 0)
        self.assertEqual(e.grid_timing(np.zeros(44100), 44100, 120.0)["attacks"], 0)

    def test_cues_stay_in_range_and_move_the_right_way(self):
        calm = e.cues(dict(onsets_per_s=1.5, perc=0.05, sub=0.1, bass=0.3, centroid=900, mode_margin=0.1, minor=True), {}, -18)
        hard = e.cues(dict(onsets_per_s=8, perc=0.45, sub=0.3, bass=0.4, centroid=2400, mode_margin=0.1, minor=True), {}, -7)
        for c in (calm, hard):
            self.assertTrue(all(0 <= v <= 1 for v in c.values()))
        self.assertGreater(hard["anger"], calm["anger"])
        self.assertGreater(calm["sadness"], hard["sadness"])

    def test_learn_reports_disagreements(self):
        m = meas()
        rows = [("liked but failed", "good", ["powerful"], 5, m, [{"check": "density", "status": "FAIL"}]),
                ("rejected, nothing found", "bad", [], 0, m, [{"check": "mode", "status": "PASS"}])]
        out = e.learn(rows)
        self.assertIn("loosen", out)
        self.assertIn("a check is missing", out)
        self.assertIn("felt powerful (1)", out)
        self.assertEqual(e.learn([]), "no verdicts yet")


class TestIntegration(unittest.TestCase):
    def test_features_feed_the_taste_model(self):
        with tempfile.TemporaryDirectory() as d:
            f = e.features(e.taste_window(tone_wav(os.path.join(d, "a.wav"), 3)))
            self.assertTrue(set(e.TASTE_KEYS) <= set(f))
            rng = np.random.default_rng(0)
            row = lambda hot: {k: float(rng.normal(1 if hot and k == "sub" else 0, 0.3)) for k in e.TASTE_KEYS}   # noqa: E731
            model = e.train_taste([row(True) for _ in range(80)], [row(False) for _ in range(80)])
            self.assertGreater(model["auc"], 0.9)
            json.dump(model, open(os.path.join(d, "taste_feat.json"), "w"))
            with patch.object(e, "TASTE_DIR", d):
                self.assertTrue(0 <= e.taste(f)["p_five_star"] <= 1)
            with patch.object(e, "TASTE_DIR", os.path.join(d, "none")):
                self.assertIsNone(e.taste(f))

    def test_clap_model_and_service_are_shared_with_nova_hear(self):
        self.assertIn("nova_hear.CLAP_MODEL", SRC)
        self.assertIn("nova_hear.loudness", SRC)
        self.assertTrue(e.LISTEN_URL.endswith("/ask"))
        self.assertIn("music_draft_verdicts", e.DDL)

    def test_clap_taste_trains_on_embeddings(self):
        rng = np.random.default_rng(0)
        rows = [{"v": (rng.normal(0, 1, 16) + (2 if y else 0)).tolist(), "y": y} for y in (0, 1) * 60]
        self.assertGreater(e.train_taste_clap(rows)["auc"], 0.9)

    def test_reference_comparison_flags_a_missing_band(self):
        t = np.arange(22050 * 4) / 22050
        low, both = np.sin(2 * np.pi * 60 * t), np.sin(2 * np.pi * 60 * t) + np.sin(2 * np.pi * 2000 * t)
        r = e.compare(np.stack([low, low]), np.stack([both, both]))
        self.assertTrue(any(b.startswith("2000 Hz") for b in r["off_bands"]))
        self.assertEqual(e.compare(np.stack([both, both]), np.stack([both, both]))["off_bands"], [])


class TestFunctional(unittest.TestCase):
    def run_main(self, argv):
        out = []
        with patch("nova_hear.loudness", return_value=LOUD), patch.object(sys, "stderr"), \
                patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))), \
                patch.object(e, "TASTE_DIR", "/nonexistent"):
            return e.main(argv), "\n".join(out)

    def test_minor_draft_passes_and_major_draft_fails(self):
        with tempfile.TemporaryDirectory() as d:
            code, text = self.run_main(["check", tone_wav(os.path.join(d, "minor.wav"), 3)])
            self.assertEqual(code, 0, text)
            self.assertIn("Jordan's call", text)
            code, text = self.run_main(["check", tone_wav(os.path.join(d, "major.wav"), 4)])
            self.assertEqual(code, 1)
            self.assertIn("FAIL mode", text)
            code, text = self.run_main(["check", os.path.join(d, "major.wav"), "--remix", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["measurements"]["low_end"]["sub_note"], "A")

    def test_verdict_stores_feeling_beside_measurements(self):
        c = FakeConn()
        with tempfile.TemporaryDirectory() as d, patch.object(e, "connect", return_value=c):
            code, text = self.run_main(["verdict", tone_wav(os.path.join(d, "a.wav"), 3), "--felt", "angry,powerful",
                                        "--strength", "4", "--words", "this one hits"])
        self.assertEqual(code, 0)
        params = c.sql[-1][1]
        self.assertEqual((params[4], params[5], params[6]), (["angry", "powerful"], 4, "this one hits"))
        self.assertIn("cues", json.loads(params[7]))
        self.assertIn("verdict #7 stored", text)

    def test_missing_file_is_a_usage_error(self):
        with self.assertRaises(SystemExit), patch.object(sys, "stderr"):
            e.main(["check", "/nonexistent/draft.wav"])

    def test_silent_draft_is_refused(self):
        import soundfile as sf
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "silent.wav")
            sf.write(p, np.zeros((44100 * 4, 2)), 44100)
            with self.assertRaises(ValueError):
                e.measure(p)


class TestFrame(unittest.TestCase):
    def test_help_exits_zero(self):
        r = subprocess.run([sys.executable, str(SCRIPTS / "nova_ear.py"), "--help"], capture_output=True, text=True,
                           timeout=30, env={**os.environ, "NOVA_TEST_QUIET": "1"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("check", r.stdout)

    def test_import_does_not_run_main(self):
        self.assertTrue(callable(e.main) and callable(e.judge))


if __name__ == "__main__":
    unittest.main()
