#!/usr/bin/env python3
"""nova_ear.py — a draft critic: listen to music Nova/Claude MADE before Jordan has to (2026-12-11).

nova_hear describes other people's finished tracks. nova_ear judges our own drafts against the rules in the
ops-DB doc `music-theory` (each check names the past failure it would have caught) and learns from Jordan's
verdicts. Nothing here can tell whether a draft is GOOD; it only stops known mistakes reaching his ears.

  nova_ear.py check <audio> [--style lofi|downtempo|hiphop|dub|dnb|any] [--bpm N] [--events ev.json] [--remix]
                            [--ref track] [--clap] [--listen] [--json]     exit 1 when any check FAILS
  nova_ear.py verdict <audio> --felt angry,powerful --strength 4 [--verdict good|bad|mixed] [--words "..."]
  nova_ear.py learn                    how the checks and the cue scores line up with his verdicts so far
  nova_ear.py train-taste <five.jsonl> <low.jsonl>     fit the "sounds like his five stars" model on measures
  nova_ear.py train-clap <embeddings.jsonl ...>        the same on CLAP embeddings ({"v": [...], "y": 0|1} rows)
  nova_ear.py --selftest

Jordan (2026-12-11): "I like powerful music that makes me feel ... angry or sad but I can't say why."
So a verdict records WHAT HE FELT and how strongly, never a reason; the reasons are the measurements stored
beside it, and `learn` shows which of them move with the feeling.

Taste models and library data stay OUT of this repo (NOVA_EAR_TASTE, default the NAS drafts area).
ponytail: grid check finds drift, jitter and flams; it cannot see a phrase placed on the wrong step —
pass --events (the intended onset times) for that. Written by Jordan Koch (via Claude).
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FFMPEG = "/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else "ffmpeg"
TASTE_DIR = os.environ.get("NOVA_EAR_TASTE", "/Volumes/nas/nova-drafts/hear/taste")
INBOX = os.environ.get("NOVA_EAR_INBOX", "/Volumes/nas/nova-drafts/hear/inbox")
LISTEN_URL = os.environ.get("NOVA_EAR_LISTEN_URL", "http://nova-core8.digitalnoise.net:37481/ask")
LISTEN_SSH = os.environ.get("NOVA_EAR_LISTEN_SSH", "")   # host to hop through when this machine is not allowlisted
SR = 22050
NAMES = "C C# D Eb E F F# G Ab A Bb B".split()
MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MNR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
TASTE_KEYS = ("sub", "bass", "lowmid", "mid", "high", "centroid", "crest", "range_db", "onsets_per_s", "perc",
              "width_db", "bass_swing_db", "minor", "tempo")
# Drum-and-everything onsets per second of the full mix: (warn above, fail above). None = no ceiling.
# lofi numbers are calibrated on the 2026-12-09 opener Jordan called "far too busy, nearly drum and bass".
DENSITY = {"lofi": (4.6, 5.4), "downtempo": (5.5, 6.5), "dub": (5.5, 6.5), "hiphop": (6.0, 7.0),
           "dnb": (None, None), "any": (None, None)}
# From his 5,547 measured five-star tracks (2026-12-10): below 250 Hz percentiles 1/10/90/99; sub (20-60 Hz) 95/99;
# above 4 kHz 90th. Outside the middle 80% warns; outside 98% fails.
BALANCE = {"below_250": (0.08, 0.33, 0.87, 0.96), "sub": (0.55, 0.72), "above_4k": 0.074}
FELT = ("angry", "sad", "powerful", "tense", "calm", "happy", "nothing")
OCTAVES = (31.5, 63, 125, 250, 500, 1000, 2000, 4000, 8000)


def retry(fn, tries=3, delay=1.0, sleep=time.sleep):
    """Run fn(); on any exception wait delay, 2*delay ... and try again. The last failure is raised."""
    for i in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            sleep(delay * 2 ** i)


def decode(path: str, sr: int, ss: float = 0.0, t: float | None = None) -> np.ndarray:
    """Stereo float32 [2, n] through ffmpeg (any format it reads). `path` is passed as one argv item."""
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-ss", str(ss)] + (["-t", str(t)] if t else []) + \
          ["-i", path, "-f", "f32le", "-ac", "2", "-ar", str(sr), "-"]

    def run():
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg could not decode {os.path.basename(path)}")
        return np.frombuffer(r.stdout, "<f4").reshape(-1, 2).T
    return retry(run, tries=2)


def taste_window(path: str) -> np.ndarray:
    """The slice every library track was measured on: 90 s from 0:45, or from the top when shorter."""
    y2 = decode(path, SR, 45, 90)
    return y2 if y2.shape[1] >= SR * 20 else decode(path, SR, 0, 90)


def features(y2: np.ndarray) -> dict:
    """The measures of the 2026-12-10 library study (five-stars/feat5.py), kept identical so drafts compare."""
    import librosa
    y = y2.mean(0)
    S = np.abs(librosa.stft(y, n_fft=2048, hop_length=512)) ** 2
    fr = librosa.fft_frequencies(sr=SR, n_fft=2048)
    tot = S.sum() + 1e-12
    share = lambda a, b: round(float(S[(fr >= a) & (fr < b)].sum() / tot), 4)   # noqa: E731
    oenv = librosa.onset.onset_strength(S=librosa.power_to_db(librosa.feature.melspectrogram(S=S, sr=SR)), sr=SR)
    tempo = float(np.atleast_1d(librosa.feature.tempo(onset_envelope=oenv, sr=SR))[0])
    ons = librosa.onset.onset_detect(onset_envelope=oenv, sr=SR)
    H, P = librosa.decompose.hpss(np.sqrt(S))
    perc = float((P ** 2).sum() / ((H ** 2).sum() + (P ** 2).sum() + 1e-12))
    ch = librosa.feature.chroma_stft(S=H ** 2, sr=SR).mean(1)
    best = {m: max(float(np.corrcoef(np.roll(p, r), ch)[0, 1]) for r in range(12)) for p, m in ((MAJ, "major"), (MNR, "minor"))}
    k = max((float(np.corrcoef(np.roll(p, r), ch)[0, 1]), NAMES[r], m) for r in range(12) for p, m in ((MAJ, "major"), (MNR, "minor")))
    db = 20 * np.log10(librosa.feature.rms(S=np.sqrt(S), frame_length=2048)[0] + 1e-9)
    lodb = 10 * np.log10(S[fr < 120].sum(0) + 1e-9)
    mid, side = y2.mean(0), (y2[0] - y2[1]) / 2
    return dict(tempo=round(tempo, 1), key=f"{k[1]} {k[2]}", key_conf=round(k[0], 2), minor=k[2] == "minor",
                mode_margin=round(best["minor"] - best["major"], 3),
                sub=share(20, 60), bass=share(60, 250), lowmid=share(250, 1000), mid=share(1000, 4000),
                high=share(4000, 11025),
                centroid=round(float(np.median(librosa.feature.spectral_centroid(S=np.sqrt(S), sr=SR)))),
                crest=round(float(20 * np.log10(np.abs(y).max() / (np.sqrt((y ** 2).mean()) + 1e-9))), 1),
                range_db=round(float(np.percentile(db, 95) - np.percentile(db, 10)), 1),
                onsets_per_s=round(len(ons) / (len(y) / SR), 2), perc=round(perc, 3),
                width_db=round(float(20 * np.log10(np.sqrt((side ** 2).mean()) / (np.sqrt((mid ** 2).mean()) + 1e-9) + 1e-9)), 1),
                bass_swing_db=round(float(np.percentile(lodb, 90) - np.percentile(lodb, 30)), 1),
                seconds=round(len(y) / SR))


def low_end(y2: np.ndarray) -> dict:
    """Sub pitch, whether the bass survives small speakers, mono-ness below 120 Hz, infrasound, thirds over the bass."""
    from scipy import signal
    y = y2.mean(0)
    f, P = signal.welch(y, SR, nperseg=min(32768, len(y)))
    band = lambda a, b: float(P[(f >= a) & (f < b)].sum()) + 1e-15   # noqa: E731
    lo = (f >= 25) & (f < 130)
    sub_hz = float(f[lo][np.argmax(P[lo])])
    sos = signal.butter(4, 120, "low", fs=SR, output="sos")
    L, R = signal.sosfilt(sos, y2[0]), signal.sosfilt(sos, y2[1])
    corr = float(np.corrcoef(L, R)[0, 1]) if L.std() > 1e-7 and R.std() > 1e-7 else 1.0
    # Minor or major third over the bass note: energy at 6/5 and 5/4 of the tonic's octaves, 110-1800 Hz.
    tonic = sub_hz
    def at(ratio):   # noqa: E306
        e = 0.0
        for octv in range(1, 7):
            c = tonic * ratio * 2 ** octv
            if 110 <= c <= 1800:
                e += band(c * 2 ** (-0.3 / 12), c * 2 ** (0.3 / 12))
        return e
    return {"sub_hz": round(sub_hz, 1), "sub_note": NAMES[int(round(12 * np.log2(sub_hz / 440) + 69)) % 12],
            "harmonics_db": round(10 * np.log10(band(100, 400) / band(20, 100)), 1),
            "low_corr": round(corr, 3), "infra_share": round(band(0, 20) / band(0, SR / 2), 4),
            "third_db": round(10 * np.log10(at(2 ** (3 / 12)) / at(2 ** (4 / 12))), 1)}   # + = minor third wins


def attacks(y: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray]:
    """Attack times (s) to about a millisecond, and their strengths: onset picks refined to the steepest rise."""
    import librosa
    hop = 128
    env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    fr_ = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=hop, backtrack=False)
    w = max(int(sr * 0.002), 1)
    e = np.sqrt(np.convolve(y ** 2, np.ones(w) / w, "same") + 1e-12)
    out = []
    for f_ in fr_:
        c = f_ * hop
        a, b = max(c - int(sr * 0.02), 0), min(c + int(sr * 0.01), len(e) - 1)
        if b - a > 2:
            out.append((a + int(np.argmax(np.diff(e[a:b])))) / sr)
    return np.array(out), env[fr_][:len(out)]


def grid_timing(y: np.ndarray, sr: int, bpm: float) -> dict:
    """How far the strong attacks sit from a 16th grid at `bpm`, after removing one constant swing offset."""
    t, s = attacks(y, sr)
    if len(t) < 16:
        return {"attacks": int(len(t))}
    keep = s >= np.percentile(s, 40)
    t = t[keep]
    step = 15.0 / bpm
    ph = np.angle(np.mean(np.exp(2j * np.pi * t / (2 * step)))) / (2 * np.pi) * 2 * step   # phase of the 8th grid
    r8 = (t - ph + step) % (2 * step) - step
    odd = np.abs(r8) > step / 2
    r = np.where(odd, r8 - np.sign(r8) * step, r8)
    swing = float(np.median(r[odd])) if odd.sum() >= 8 else 0.0
    r = r - np.where(odd, swing, float(np.median(r[~odd])) if (~odd).sum() else 0.0)
    a = np.abs(r) * 1000
    drift = float(np.polyfit(t, r * 1000, 1)[0] * 60) if len(t) > 20 else 0.0
    return {"attacks": int(len(t)), "median_ms": round(float(np.median(a)), 1), "p90_ms": round(float(np.percentile(a, 90)), 1),
            "far_share": round(float((a > 20).mean()), 3), "swing_ms": round(swing * 1000, 1),
            "drift_ms_per_min": round(drift, 1)}


def event_timing(y: np.ndarray, sr: int, events: list) -> dict:
    """Rendered attacks against the INTENDED times ([{"t": seconds}, ...] or [seconds, ...])."""
    want = np.array(sorted(float(e["t"] if isinstance(e, dict) else e) for e in events))
    got, _ = attacks(y, sr)
    if not len(want) or not len(got):
        return {"events": int(len(want)), "matched": 0}
    i = np.clip(np.searchsorted(got, want), 1, len(got) - 1)
    near = np.where(np.abs(got[i] - want) < np.abs(got[i - 1] - want), got[i], got[i - 1])
    err = (near - want) * 1000
    ok = np.abs(err) < 40
    if not ok.any():
        return {"events": int(len(want)), "matched": 0}
    e = np.abs(err[ok] - np.median(err[ok]))       # a constant detector lag is not a timing error
    return {"events": int(len(want)), "matched": int(ok.sum()), "missing_share": round(float(1 - ok.mean()), 3),
            "p90_ms": round(float(np.percentile(e, 90)), 1), "max_ms": round(float(e.max()), 1)}


def cues(f: dict, low: dict, lufs: float | None) -> dict:
    """0-1 cue scores for the feelings Jordan names, from the cue lists in ops doc music-theory-05 (section 3).
    These are the research's cues for a Western listener, not his feelings; `learn` checks them against him."""
    clip = lambda x: round(float(min(max(x, 0.0), 1.0)), 2)   # noqa: E731
    loud = clip(((lufs if lufs is not None else -14) + 20) / 14)          # -20 LUFS -> 0, -6 -> 1
    fast = clip((f["onsets_per_s"] - 2) / 6)
    sharp = clip(f["perc"] / 0.45)
    low_w = clip((f["sub"] + f["bass"]) / 0.7)
    dark = clip((2600 - f["centroid"]) / 2000)
    minor = clip(0.5 + f["mode_margin"] * 5) if "mode_margin" in f else float(f["minor"])
    return {"power": clip(0.4 * loud + 0.3 * low_w + 0.3 * sharp),
            "anger": clip(0.3 * loud + 0.25 * fast + 0.25 * sharp + 0.2 * low_w),
            "sadness": clip(0.35 * minor + 0.25 * (1 - fast) + 0.2 * dark + 0.2 * (1 - sharp)),
            "darkness": clip(0.4 * minor + 0.3 * low_w + 0.3 * dark)}


def taste(f: dict) -> dict | None:
    """P(sounds like a five-star track rather than a one/two-star one) from the saved model; None if untrained."""
    p = os.path.join(TASTE_DIR, "taste_feat.json")
    if not os.path.exists(p):
        return None
    m = json.load(open(p))
    x = (np.array([float(f[k]) for k in m["keys"]]) - np.array(m["mean"])) / np.array(m["std"])
    return {"p_five_star": round(float(1 / (1 + np.exp(-(x @ np.array(m["coef"]) + m["intercept"])))), 3),
            "holdout_auc": m["auc"], "trained_on": m["n"]}


def clap_embed(path: str, model=None) -> np.ndarray:
    """Mean CLAP audio embedding of three 10 s windows inside the taste window (unit length, 512-d)."""
    import torch
    import nova_hear
    from transformers import ClapModel, ClapProcessor
    mdl, proc = model or (ClapModel.from_pretrained(nova_hear.CLAP_MODEL).eval(),
                          ClapProcessor.from_pretrained(nova_hear.CLAP_MODEL))
    y2 = decode(path, 48000, 45, 90)
    if y2.shape[1] < 48000 * 30:
        y2 = decode(path, 48000, 0, 90)
    y = y2.mean(0)
    n, w = len(y), 480000
    wins = [y[s:s + w] for s in sorted({max(0, min(int(n * q) - w // 2, n - w)) for q in (0.17, 0.5, 0.83)})]
    emb = lambda o: o if torch.is_tensor(o) else o.pooler_output   # noqa: E731
    with torch.no_grad():
        e = emb(mdl.get_audio_features(**proc(audio=wins, sampling_rate=48000, return_tensors="pt")))
    e = torch.nn.functional.normalize(torch.nn.functional.normalize(e, dim=-1).mean(0), dim=-1)
    return e.numpy().astype("float32")


def taste_clap(path: str) -> dict | None:
    p = os.path.join(TASTE_DIR, "taste_clap.npz")
    if not os.path.exists(p):
        return None
    m = np.load(p)
    z = float(clap_embed(path) @ m["coef"] + m["intercept"])
    return {"p_five_star": round(float(1 / (1 + np.exp(-z))), 3), "holdout_auc": round(float(m["auc"]), 3)}


def band_levels(y: np.ndarray) -> np.ndarray:
    """Octave-band levels in dB relative to the whole signal (so loudness differences drop out)."""
    from scipy import signal
    f, P = signal.welch(y, SR, nperseg=8192)
    tot = P.sum() + 1e-15
    return np.array([10 * np.log10(P[(f >= c / 2 ** 0.5) & (f < c * 2 ** 0.5)].sum() / tot + 1e-12) for c in OCTAVES])


def compare(draft: np.ndarray, ref: np.ndarray) -> dict:
    d = band_levels(draft.mean(0)) - band_levels(ref.mean(0))
    return {"band_diff_db": {str(c): round(float(x), 1) for c, x in zip(OCTAVES, d)},
            "off_bands": [f"{c:g} Hz {x:+.1f} dB" for c, x in zip(OCTAVES, d) if abs(x) > 3]}


def listen(path: str, post=None) -> dict | None:
    """Ask the Studio's listening model (nova_hear_listen /ask) how the draft sounds. None when unavailable."""
    import urllib.request
    name = hashlib.sha256(open(path, "rb").read()).hexdigest()[:24] + ".wav"
    os.makedirs(INBOX, exist_ok=True)
    dst = os.path.join(INBOX, name)
    body = json.dumps({"file": name})

    def call():
        if LISTEN_SSH:   # this machine is not on the service's allowlist: ask from the Studio itself
            r = subprocess.run(["ssh", "-o", "ConnectTimeout=8", LISTEN_SSH, "curl", "-s", "-m", "300", "-X", "POST",
                                "-H", "Content-Type:application/json", "-d", "'" + body + "'",
                                "http://localhost:37481/ask"], capture_output=True, text=True, timeout=330)
            out = json.loads(r.stdout)
        else:
            req = urllib.request.Request(LISTEN_URL, data=body.encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=330) as r:
                out = json.loads(r.read())
        if "error" in out:
            raise RuntimeError(out["error"])
        return out
    try:
        subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", path, "-ac", "1", "-ar", "16000", dst],
                       check=True, timeout=300)
        return retry(post or call, tries=3, delay=5)
    except Exception as e:  # noqa: BLE001 — a second opinion only; the critic still reports
        print(f"[ear] listening model unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return None
    finally:
        if os.path.exists(dst):
            os.remove(dst)


def judge(m: dict, style: str = "any", remix: bool = False) -> list[dict]:
    """Measurements -> checks. Each: name, status PASS|WARN|FAIL|INFO, what was measured, and why it matters."""
    f, lo, out = m["features"], m["low_end"], []
    add = lambda name, status, got, why: out.append({"check": name, "status": status, "measured": got, "why": why})   # noqa: E731
    warn, fail = DENSITY.get(style, (None, None))
    d = f["onsets_per_s"]
    add("density", "FAIL" if fail and d > fail else "WARN" if warn and d > warn else "PASS" if warn else "INFO",
        f"{d} onsets/s (style {style}" + (f", warn {warn}, fail {fail})" if warn else ")"),
        "16th hats at 85 BPM are spaced like 8th hats at 170: the lofi opener was 'nearly drum and bass'")
    t = lo["third_db"]
    mm = f.get("mode_margin", 0.0)
    major = t < -3 and mm < 0
    add("mode", "INFO" if remix else "FAIL" if major else "WARN" if (t < -3 or mm < -0.03) else "PASS",
        f"third over the bass {t:+.1f} dB (+ = minor), key profile {f['key']} (minor-major {mm:+.3f})",
        "mode is the strongest valence cue: the first canyon soundtrack was major and read as cheerful")
    l250, sb, hi = f["sub"] + f["bass"], f["sub"], f["high"]
    lo_, hi_ = BALANCE["below_250"], BALANCE["sub"]
    add("balance", "FAIL" if sb > hi_[1] or not lo_[0] <= l250 <= lo_[3] else
        "WARN" if sb > hi_[0] or not lo_[1] <= l250 <= lo_[2] or hi > BALANCE["above_4k"] else "PASS",
        f"{l250:.0%} of energy below 250 Hz (his five stars: median 66%, middle 80% span 33-87%), "
        f"{sb:.0%} below 60 Hz (95% of them are under 55%), {hi:.1%} above 4 kHz",
        "a first render came out 76% sub-bass, heavier than 99% of what he rates five stars")
    hz = lo["sub_hz"]
    add("sub_pitch", "FAIL" if hz < 30 else "PASS" if 38 <= hz <= 65 else "WARN",
        f"strongest low partial {hz} Hz ({lo['sub_note']})",
        "below ~30 Hz pitch is vague and most systems are silent; 41-55 Hz is the efficient sub range")
    add("small_speakers", "PASS" if lo["harmonics_db"] >= -18 else "WARN",
        f"100-400 Hz is {lo['harmonics_db']:+.1f} dB against the energy below 100 Hz",
        "a pure sine sub vanishes on small speakers; harmonics carry the note")
    add("mono_bass", "PASS" if lo["low_corr"] >= 0.9 else "FAIL",
        f"L/R correlation below 120 Hz {lo['low_corr']}", "wide or out-of-phase bass cancels in mono and on club systems")
    add("infrasound", "PASS" if lo["infra_share"] < 0.01 else "WARN",
        f"{lo['infra_share']:.2%} of energy below 20 Hz", "inaudible, costs headroom; high-pass at 20-30 Hz")
    L = m.get("loudness")
    if L:
        tp, plr = L["true_peak_dbtp"], L["peak_to_loudness_db"]
        add("loudness", "FAIL" if tp > 0 else "WARN" if tp > -1 or plr < 6 else "PASS",
            f"{L['integrated_lufs']} LUFS, true peak {tp} dBTP, peak-to-loudness {plr} dB",
            "true peak above -1 dBTP clips after encoding; under 6 dB peak-to-loudness is crushed")
    g = m.get("grid")
    if g and "p90_ms" in g:
        bad = g["far_share"] > 0.10 or g["p90_ms"] > 22 or abs(g["drift_ms_per_min"]) > 10
        add("timing", "FAIL" if bad else "WARN" if g["p90_ms"] > 14 else "PASS",
            f"attacks vs 16th grid: median {g['median_ms']} ms, 90% within {g['p90_ms']} ms, {g['far_share']:.0%} over 20 ms, "
            f"swing {g['swing_ms']} ms, drift {g['drift_ms_per_min']} ms/min ({g['attacks']} attacks)",
            "'out of time from time to time': jitter near 15-25 ms costs groove; constant offsets do not")
    e = m.get("events")
    if e and e.get("matched"):
        add("intended_onsets", "FAIL" if e["p90_ms"] > 5 or e["missing_share"] > 0.1 else "PASS",
            f"{e['matched']}/{e['events']} intended hits found, 90% within {e['p90_ms']} ms (max {e['max_ms']})",
            "align the attack, not the slice start; rendered hits must land where the score put them")
    for key, label in (("taste", "measures"), ("taste_clap", "CLAP")):
        tm = m.get(key)
        if tm:
            add(f"taste_{label}", "INFO",
                f"P(like his five stars) {tm['p_five_star']} (model hold-out AUC {tm['holdout_auc']})",
                "resemblance to tracks he rated; it scored a draft he rejected at 0.75, so it is not a verdict")
    r = m.get("reference")
    if r:
        add("reference", "WARN" if r["off_bands"] else "PASS", "; ".join(r["off_bands"]) or "every octave band within 3 dB",
            "band-by-band balance against a track he loves")
    return out


def measure(path: str, bpm: float | None = None, events: list | None = None, ref: str | None = None,
            clap: bool = False, ask: bool = False) -> dict:
    import nova_hear
    y2 = taste_window(path)
    if y2.shape[1] < SR * 3 or float(np.abs(y2).max()) < 1e-4:
        raise ValueError("draft is silent or shorter than 3 seconds")
    m = {"file": os.path.basename(path), "features": features(y2), "low_end": low_end(y2)}
    try:
        m["loudness"] = retry(lambda: nova_hear.loudness(path), tries=2)
    except Exception as e:  # noqa: BLE001
        print(f"[ear] loudness unavailable ({type(e).__name__})", file=sys.stderr)
    if bpm or events:
        full = decode(path, 44100).mean(0)
        if bpm:
            m["grid"] = grid_timing(full, 44100, bpm)
        if events:
            m["events"] = event_timing(full, 44100, events)
    m["cues"] = cues(m["features"], m["low_end"], (m.get("loudness") or {}).get("integrated_lufs"))
    m["taste"] = taste(m["features"])
    if clap:
        m["taste_clap"] = taste_clap(path)
    if ref:
        m["reference"] = compare(y2, taste_window(ref))
    if ask:
        m["listening_model"] = listen(path)
    return m


def report(m: dict, checks: list[dict]) -> str:
    lines = [f"{m['file']}: {m['features']['key']}, {m['features']['seconds']} s measured"]
    for c in checks:
        lines.append(f"  {c['status']:<4} {c['check']:<16} {c['measured']}")
        if c["status"] in ("FAIL", "WARN"):
            lines.append(f"       why: {c['why']}")
    c = m["cues"]
    lines.append(f"  cues (research, not his ears): power {c['power']}, anger {c['anger']}, sadness {c['sadness']}, darkness {c['darkness']}")
    lm = m.get("listening_model")
    if lm:
        lines.append("  listening model (a guess): " + json.dumps({k: v for k, v in lm.items() if k not in ("votes", "seconds", "peak_gb")}))
    n = sum(c["status"] == "FAIL" for c in checks)
    lines.append(f"  => {'FAIL: ' + str(n) + ' check(s)' if n else 'no known mistakes found'}; whether it is good is Jordan's call")
    return "\n".join(lines)


# ---- verdicts: what he felt, stored beside what was measured ----
DDL = """create table if not exists music_draft_verdicts (
  id serial primary key, created_at timestamptz not null default now(), title text not null, sha text not null,
  style text, verdict text check (verdict in ('good','bad','mixed')), felt text[] not null default '{}',
  strength int check (strength between 0 and 5), words text, measurements jsonb not null, checks jsonb not null)"""


def connect():
    import nova_dsn
    return retry(nova_dsn.pg_connect, tries=3)


def save_verdict(path, m, checks, style, verdict, felt, strength, words, title=None, conn=None):
    bad = [x for x in felt if x not in FELT]
    if bad:
        raise ValueError(f"felt must be from {FELT}, not {bad}")
    c = conn or connect()
    cur = c.cursor()
    cur.execute(DDL)
    cur.execute("insert into music_draft_verdicts (title, sha, style, verdict, felt, strength, words, measurements, checks) "
                "values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id",
                (title or os.path.basename(path), hashlib.sha256(open(path, "rb").read()).hexdigest(), style, verdict,
                 list(felt), strength, words, json.dumps(m), json.dumps(checks)))
    vid = cur.fetchone()[0]
    c.commit()
    return vid


def learn(rows: list[tuple]) -> str:
    """rows: (title, verdict, felt, strength, measurements, checks). Plain tables; no model until there is data."""
    if not rows:
        return "no verdicts yet"
    out = [f"{len(rows)} verdicts"]
    wrong = []
    for title, verdict, felt, strength, m, checks in rows:
        fails = [c["check"] for c in checks if c["status"] == "FAIL"]
        if verdict == "good" and fails:
            wrong.append(f"  he liked '{title}' but the critic FAILED it on {fails}: loosen those thresholds")
        if verdict == "bad" and not fails:
            wrong.append(f"  he rejected '{title}' and the critic found nothing: a check is missing")
    out += ["critic vs his verdicts:"] + (wrong or ["  no disagreements"])
    out.append("cue scores against how strongly he felt it (needs ~10+ verdicts to mean anything):")
    st = np.array([r[3] if r[3] is not None else np.nan for r in rows], float)
    for cue in ("power", "anger", "sadness", "darkness"):
        v = np.array([r[4]["cues"][cue] for r in rows], float)
        ok = ~np.isnan(st)
        corr = float(np.corrcoef(v[ok], st[ok])[0, 1]) if ok.sum() >= 3 and v[ok].std() > 0 and st[ok].std() > 0 else None
        out.append(f"  {cue:<9} correlation with strength: {('%+.2f' % corr) if corr is not None else 'n/a'} (n={int(ok.sum())})")
    for feeling in FELT:
        hit = [r for r in rows if feeling in (r[2] or [])]
        if hit:
            avg = {k: round(float(np.mean([r[4]["cues"][k] for r in hit])), 2) for k in ("power", "anger", "sadness", "darkness")}
            out.append(f"  felt {feeling} ({len(hit)}): mean cues {avg}")
    return "\n".join(out)


def train_taste(five: list[dict], low: list[dict], seed: int = 7) -> dict:
    """Logistic model on the library-study measures: five-star (1) vs one/two-star (0). 25% held out for AUC."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import train_test_split
    keys = list(TASTE_KEYS)
    X = np.array([[float(r[k]) for k in keys] for r in five + low])
    y = np.array([1] * len(five) + [0] * len(low))
    mean, std = X.mean(0), X.std(0) + 1e-9
    Z = (X - mean) / std
    a, b, ya, yb = train_test_split(Z, y, test_size=0.25, random_state=seed, stratify=y)
    auc = float(roc_auc_score(yb, LogisticRegression(class_weight="balanced", max_iter=2000).fit(a, ya).decision_function(b)))
    full = LogisticRegression(class_weight="balanced", max_iter=2000).fit(Z, y)
    return {"keys": keys, "mean": mean.tolist(), "std": std.tolist(), "coef": full.coef_[0].tolist(),
            "intercept": float(full.intercept_[0]), "auc": round(auc, 3), "n": int(len(y))}


def train_taste_clap(rows: list[dict], seed: int = 7) -> dict:
    """Same question on CLAP embeddings: rows of {"v": [512 floats], "y": 1 five-star | 0 one/two-star}."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import train_test_split
    X, y = np.array([r["v"] for r in rows], "float32"), np.array([r["y"] for r in rows])
    fit = lambda A, b: LogisticRegression(class_weight="balanced", max_iter=3000).fit(A, b)   # noqa: E731
    a, b, ya, yb = train_test_split(X, y, test_size=0.25, random_state=seed, stratify=y)
    auc = float(roc_auc_score(yb, fit(a, ya).decision_function(b)))
    full = fit(X, y)
    return {"coef": full.coef_[0].astype("float32"), "intercept": float(full.intercept_[0]), "auc": round(auc, 3), "n": int(len(y))}


def selftest():
    import tempfile
    import soundfile as sf
    sr, bpm = 44100, 120.0
    step = 15.0 / bpm
    n = int(sr * 16)
    t = np.arange(n) / sr
    rng = np.random.default_rng(1)

    def clicks(jitter_ms):
        y = np.zeros(n)
        hit = np.exp(-np.arange(int(sr * 0.05)) / (sr * 0.008)) * np.sin(2 * np.pi * 180 * np.arange(int(sr * 0.05)) / sr)
        times = []
        for k in range(0, int(16 / step) - 2, 2):
            at = k * step + 0.1 + rng.normal(0, jitter_ms / 1000)
            i = int(round(at * sr))
            y[i:i + len(hit)] += hit
            times.append(at)
        return y, times
    tight, times = clicks(0)
    loose, _ = clicks(25)
    g_t, g_l = grid_timing(tight, sr, bpm), grid_timing(loose, sr, bpm)
    assert g_t["p90_ms"] < 3, g_t
    assert g_l["p90_ms"] > 22, g_l
    ev = event_timing(tight, sr, times)
    assert ev["matched"] == len(times) and ev["p90_ms"] < 2, ev

    def chord(third):   # 55 Hz bass + a triad on A with the given third
        y = 0.6 * np.sin(2 * np.pi * 55 * t)
        for semi in (0, third, 7):
            y += 0.15 * np.sin(2 * np.pi * 220 * 2 ** (semi / 12) * t)
        return y
    with tempfile.TemporaryDirectory() as d:
        res = {}
        for name, third in (("minor", 3), ("major", 4)):
            p = os.path.join(d, name + ".wav")
            sf.write(p, np.stack([chord(third)] * 2, 1) * 0.5, sr)
            m = measure(p)
            res[name] = {c["check"]: c["status"] for c in judge(m)}
            assert m["low_end"]["sub_note"] == "A" and abs(m["low_end"]["sub_hz"] - 55) < 1.5, m["low_end"]
        assert res["minor"]["mode"] == "PASS" and res["major"]["mode"] == "FAIL", res
        assert res["minor"]["sub_pitch"] == "PASS" and res["minor"]["mono_bass"] == "PASS", res
    busy = {"features": dict(onsets_per_s=7.2, sub=.1, bass=.5, high=.02, key="A minor", mode_margin=.1),
            "low_end": dict(third_db=4.0, sub_hz=49.0, sub_note="G", harmonics_db=-9.0, low_corr=1.0, infra_share=0.0)}
    assert {c["check"]: c["status"] for c in judge(busy, "lofi")}["density"] == "FAIL"
    assert {c["check"]: c["status"] for c in judge(busy, "dnb")}["density"] == "INFO"
    calls = []
    assert retry(lambda: calls.append(1) or (1 / 0 if len(calls) < 3 else "ok"), sleep=lambda s: None) == "ok" and len(calls) == 3
    print("selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("check", "verdict"):
        p = sub.add_parser(name)
        p.add_argument("audio")
        p.add_argument("--style", choices=sorted(DENSITY), default="any")
        p.add_argument("--bpm", type=float)
        p.add_argument("--remix", action="store_true", help="the key belongs to the source song: mode is reported, not judged")
        p.add_argument("--events")
        p.add_argument("--ref")
        p.add_argument("--clap", action="store_true")
        p.add_argument("--listen", action="store_true")
        p.add_argument("--json", action="store_true")
        if name == "verdict":
            p.add_argument("--verdict", choices=("good", "bad", "mixed"))
            p.add_argument("--felt", default="", help="comma list from: " + ", ".join(FELT))
            p.add_argument("--strength", type=int, choices=range(6), help="0 felt nothing .. 5 hit hard")
            p.add_argument("--words", default="", help="his words, verbatim")
            p.add_argument("--title")
    sub.add_parser("learn")
    p = sub.add_parser("train-taste")
    p.add_argument("five")
    p.add_argument("low")
    p = sub.add_parser("train-clap")
    p.add_argument("rows", nargs="+")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.cmd in ("check", "verdict"):
        if not os.path.isfile(a.audio):
            ap.error(f"no such file: {a.audio}")
        events = json.load(open(a.events)) if a.events else None
        m = measure(a.audio, a.bpm, events, a.ref, a.clap, a.listen)
        checks = judge(m, a.style, a.remix)
        print(json.dumps({"measurements": m, "checks": checks}, indent=1) if a.json else report(m, checks))
        if a.cmd == "verdict":
            felt = [x.strip() for x in a.felt.split(",") if x.strip()]
            vid = save_verdict(a.audio, m, checks, a.style, a.verdict, felt, a.strength, a.words, a.title)
            print(f"verdict #{vid} stored")
            return 0
        return 1 if any(c["status"] == "FAIL" for c in checks) else 0
    if a.cmd == "learn":
        cur = connect().cursor()
        cur.execute(DDL)
        cur.execute("select title, verdict, felt, strength, measurements, checks from music_draft_verdicts order by id")
        print(learn(cur.fetchall()))
        return 0
    if a.cmd == "train-taste":
        load = lambda p: [json.loads(x) for x in open(p) if '"skip"' not in x]   # noqa: E731
        model = train_taste(load(a.five), load(a.low))
        os.makedirs(TASTE_DIR, exist_ok=True)
        json.dump(model, open(os.path.join(TASTE_DIR, "taste_feat.json"), "w"))
        print(f"taste model: hold-out AUC {model['auc']} on {model['n']} tracks -> {TASTE_DIR}")
        return 0
    if a.cmd == "train-clap":
        model = train_taste_clap([json.loads(x) for f in a.rows for x in open(f)])
        os.makedirs(TASTE_DIR, exist_ok=True)
        np.savez(os.path.join(TASTE_DIR, "taste_clap.npz"), **model)
        print(f"CLAP taste model: hold-out AUC {model['auc']} on {model['n']} tracks -> {TASTE_DIR}")
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
