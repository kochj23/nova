#!/usr/bin/env python3
"""nova_app_demo.py — narrated demo videos of Little Mister's macOS apps ("See it in action" in each README).

Sibling of nova_game_video.py (same recorder, voice, captions, mixer, uploader): instead of a game playing itself, a
scripted tour of the app's real features on SYNTHETIC data, narrated by Nova (XTTS "Gracie Wise" + Whisper back-check).

  tour      a per-app driver (/Volumes/Data/AI/gamevids/appdemo/tours/<slug>.py) uses Tour below: launch, place the
            window 16:9, winrec ONLY that window (ScreenCaptureKit, never the desktop), click/type by OCR, mark(label)
            -> rec/<slug>.mov + rec/<slug>.json (marks in seconds since the first frame)
  frames    --slug S [--every 2]      contact frames of the raw recording for writing the beats (work/<S>-frames/)
  render    --slug S                  work/<S>.demo.beats.json -> title card + tour footage (optional cut list with
                                      speed-ups, badged) + lower-thirds + end card -> out/<S>-demo.mp4 (+ .srt, .jpg)
  gate      --slug S                  PRIVACY + CONTENT gate: OCR every second of the final cut and every caption /
                                      narration / Whisper word against the leak deny-list (names, home paths, LAN IPs,
                                      MACs, hostnames, non-example.com mail, employer, OpenClaw...), nova_image_safety
                                      frame screen every 10 s, babble check. Exit 1 on any hit. Result -> app_demo_videos.gate
  upload    --slug S [--privacy UNLISTED]   YouTube (Science & Technology), playlist "Ai Generated Content" by title
  publish   --slug S                  flip to PUBLIC — refused unless the gate passed
  readme    --slug S --readme PATH    "See it in action" section between the watch-it-play markers (nova_game_video_readme)

State: nova_ops.game_marketing_videos (kind 'app-demo', game = repo) + nova_ops.app_demo_videos (per repo: status,
skip reason, gate result, README commit). Files under /Volumes/Data/AI/gamevids/{rec,work,out}.
Written by Jordan Koch (via Claude).
"""
from __future__ import annotations

import argparse, json, os, re, signal, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nova_game_video as g   # noqa: E402

ROOT, REC, WORK, OUT = g.ROOT, g.REC, g.WORK, g.OUT
KIND = "demo"
G = str(ROOT)
DISCLAIMER = ("All data shown is synthetic sample data made for this demo. Narration is an AI voice (XTTS, "
              "'Gracie Wise'), written by Nova.")


def log(m): print(f"[app-demo {time.strftime('%H:%M:%S')}] {m}", flush=True)


def db():
    c = g.db()
    c.cursor().execute("""CREATE TABLE IF NOT EXISTS app_demo_videos (
        repo text PRIMARY KEY, slug text, stars int, status text, skip_reason text, youtube_id text,
        readme_commit text, gate jsonb, notes text, updated_at timestamptz DEFAULT now())""")
    return c


def status(repo, **k):
    c = db(); cur = c.cursor()
    cur.execute("INSERT INTO app_demo_videos (repo) VALUES (%s) ON CONFLICT DO NOTHING", (repo,))
    for col, v in k.items():
        cur.execute(f"UPDATE app_demo_videos SET {col}=%s, updated_at=now() WHERE repo=%s",
                    (json.dumps(v) if col == "gate" else v, repo))


# ── tour driver ─────────────────────────────────────────────────────────────────────────────────────────────

def osa(s):
    return subprocess.run(["osascript", "-e", s], capture_output=True, text=True)


def windows():
    """ScreenCaptureKit window list (ids winrec can record). NOT during a recording: it interrupts the stream."""
    return [l.split("\t") for l in subprocess.run([str(g.WINREC), "list"], capture_output=True, text=True).stdout.splitlines()]


def onscreen():
    """On-screen windows via CGWindowList (appdemo/bin/wlist): safe while winrec is recording."""
    return [l.split("\t") for l in subprocess.run([f"{G}/appdemo/bin/wlist"], capture_output=True, text=True).stdout.splitlines()]


class PromptOnScreen(Exception):
    pass


class Tour:
    """Drive one app for the camera. Never types a password, never touches a permission/Keychain/login prompt: every
    action first checks for one and raises PromptOnScreen (the tour stops, the app is reported and skipped)."""
    X, Y, WW, WH = 110, 60, 1700, 984      # 984 pt tall: minus the 28 pt top cut it is 16:9

    def __init__(self, slug, proc, owner=None, app_mode=False):
        self.app_mode = app_mode            # winrec WINREC_APP=1: this app's windows only (sheets show), cropped to the main window
        self.owner = owner or proc          # window owner name (winrec list), when it differs from the process name
        self.slug, self.proc, self.wid, self.rec, self.t0, self.marks = slug, proc, None, None, None, []
        import atexit; atexit.register(self.stop)   # a tour that dies still finalises its recording
        # Little Mister's rule: no takes while he is on Screen Sharing. Every tour builds its Tour before it
        # launches anything, so this blocks before each take (polls every 300 s), never during one.
        import nova_screen_share; nova_screen_share.wait_until_free()

    def guard(self):
        bad = [w for w in onscreen() if len(w) >= 5 and "onscreen=true" in w[4] and
               (w[1] in ("SecurityAgent", "UserNotificationCenter", "coreautha", "universalAccessAuthWarn")
                or re.search(r"(?i)password|keychain|allow .*access|would like to", w[2]))]
        if bad:
            raise PromptOnScreen(f"prompt on screen: {bad[0][1]} {bad[0][2]!r}")

    def launch(self, path, args=(), wait=25):
        # -g -j: launch in the background and hidden, never taking focus from whoever is using the Mac (Screen
        # Sharing); wait_window() unhides it without making it frontmost. Focus is taken only right before a
        # synthesized click/keystroke (activate()).
        subprocess.run(["open", "-g", "-j", "-a", path, *(["--args", *args] if args else [])])
        return self.wait_window(wait)

    def wait_window(self, wait=25, title=None):
        end = time.time() + wait
        while time.time() < end:
            self.guard()
            rows = [w for w in windows() if len(w) >= 5 and w[1] == self.owner and "onscreen=true" in w[4]
                    and (title is None or title in w[2])]
            rows = [w for w in rows if int(w[3].split("x")[1]) > 200]
            if rows:
                self.wid = int(max(rows, key=lambda w: int(w[3].split("x")[0]) * int(w[3].split("x")[1]))[0])
                return self.wid
            # launched hidden (open -j) or hidden since: show it WITHOUT making it frontmost (no focus change)
            osa(f'tell application "System Events" to set visible of process "{self.proc}" to true')
            time.sleep(1)
        raise SystemExit(f"no window for {self.proc}")

    def activate(self):
        r = osa(f'tell application "System Events" to get frontmost of process "{self.proc}"')
        if "true" not in r.stdout:
            osa(f'tell application "System Events" to set frontmost of process "{self.proc}" to true')
            time.sleep(1.2)      # Space switch animation
        time.sleep(0.15)

    def main_index(self):
        """AppleScript index of the app's largest window (window 1 can be a helper panel or popup)."""
        r = osa(f'tell application "System Events" to tell process "{self.proc}" to get size of every window')
        v = [int(x) for x in re.findall(r"-?\d+", r.stdout)]
        sz = [v[i] * v[i + 1] for i in range(0, len(v) - 1, 2)]
        return (sz.index(max(sz)) + 1) if sz else 1

    def place(self, w=None, h=None):
        # no activate(): AX position/size work on a background window
        w, h = w or self.WW, h or self.WH
        i = self.main_index()
        if "true" in osa(f'tell application "System Events" to tell process "{self.proc}" to get value of attribute "AXFullScreen" of window {i}').stdout:
            osa(f'tell application "System Events" to tell process "{self.proc}" to set value of attribute "AXFullScreen" of window {i} to false')
            time.sleep(2.5); i = self.main_index()
        osa(f'tell application "System Events" to tell process "{self.proc}" to set position of window {i} to {{{self.X}, {self.Y}}}')
        osa(f'tell application "System Events" to tell process "{self.proc}" to set size of window {i} to {{{w}, {h}}}')
        time.sleep(0.8)
        self.wait_window(5)

    def frame(self):
        """Position + size of the app's LARGEST window (window 1 can be an AutoFill / suggestion popup)."""
        r = osa(f'tell application "System Events" to tell process "{self.proc}" to get {{position, size}} of every window')
        v = [int(x) for x in re.findall(r"-?\d+", r.stdout)]
        ws = [v[i:i + 4] for i in range(0, len(v) - len(v) % 4, 4)]
        if not ws:
            return [self.X, self.Y, self.WW, self.WH]
        # AppleScript returns {{pos1, pos2..}, {size1, size2..}}: positions first, then sizes
        n = len(v) // 4; pos = [v[2 * i:2 * i + 2] for i in range(n)]; siz = [v[2 * n + 2 * i:2 * n + 2 * i + 2] for i in range(n)]
        return max((p + q for p, q in zip(pos, siz)), key=lambda f: f[2] * f[3])

    def shot(self, name="s"):
        p = f"{G}/rec/{self.slug}.{name}.png"
        for _ in range(6):
            if os.path.exists(p): os.remove(p)
            try:
                subprocess.run([f"{G}/atest/shot", str(self.wid), p], capture_output=True, timeout=20)
            except subprocess.TimeoutExpired:     # replayd busy: fall back to the plain window grab
                subprocess.run(["screencapture", "-x", "-o", f"-l{self.wid}", p], capture_output=True, timeout=20)
            if os.path.exists(p) and os.path.getsize(p) > 1000:
                return p
            time.sleep(1)
        return None

    def ocr(self, name="o"):
        p = self.shot(name)
        if not p:
            return []
        j = json.loads(subprocess.run([f"{G}/tools/ocr/ocr", p], capture_output=True, text=True).stdout or '{"lines":[]}')
        return j["lines"]

    def find(self, rx, region=None):
        """OCR lines matching rx -> screen points of their centres (region = x0,y0,x1,y1 fractions of the window).
        OCR runs on a grab of the window itself (screencapture -l, no shadow), so fractions map 1:1 onto its frame.
        2026-12-01: no activate() here - waiting loops poll find() every second, and activating each time stole
        focus from whoever is using the Mac (Screen Sharing). A window grab works while the app is in the background."""
        x0, y0, w, h = self.frame()
        p = f"{G}/rec/{self.slug}.find.png"
        subprocess.run(["screencapture", "-x", "-o", f"-l{self.wid}", p], capture_output=True, timeout=20)
        j = json.loads(subprocess.run([f"{G}/tools/ocr/ocr", p], capture_output=True, text=True).stdout or '{"lines":[]}')
        if not j["lines"]:   # 2026-12-01: under heavy GPU load (ComfyUI) Vision returned nothing for full 2x grabs; a 1x copy works
            subprocess.run(["sips", "-Z", str(int(w)), p, "--out", p], capture_output=True)
            j = json.loads(subprocess.run([f"{G}/tools/ocr/ocr", p], capture_output=True, text=True).stdout or '{"lines":[]}')
        out = []
        for t, x, y, bw, bh in j["lines"]:
            if re.search(rx, t) and (not region or (region[0] <= x <= region[2] and region[1] <= y <= region[3])):
                out.append((x0 + (x + bw / 2) * w, y0 + (y + bh / 2) * h, t))
        return out

    def find_rect(self, rx, rx0, ry0, rw, rh):
        """OCR only a window-relative rectangle (small labels such as truncated 'In...' buttons that whole-window OCR
        misses) -> screen points of matching line centres."""
        from PIL import Image
        x0, y0, w, _ = self.frame()
        p = f"{G}/rec/{self.slug}.rect.png"
        # window grab + crop instead of a screen-rect grab: works in the background, so no activate() (focus)
        subprocess.run(["screencapture", "-x", "-o", f"-l{self.wid}", p], capture_output=True, timeout=20)
        im = Image.open(p); k = im.width / w
        im.crop((int(rx0 * k), int(ry0 * k), int((rx0 + rw) * k), int((ry0 + rh) * k))).save(p)
        j = json.loads(subprocess.run([f"{G}/tools/ocr/ocr", p], capture_output=True, text=True).stdout or '{"lines":[]}')
        return [(x0 + rx0 + (x + bw / 2) * rw, y0 + ry0 + (y + bh / 2) * rh, t) for t, x, y, bw, bh in j["lines"] if re.search(rx, t)]

    def click_text(self, rx, nth=0, region=None, wait=8):
        end = time.time() + wait
        while True:
            hits = self.find(rx, region)
            if len(hits) > nth:
                x, y, t = hits[nth]; self.click_abs(x, y); return t
            if time.time() > end:
                raise SystemExit(f"text not found: {rx}")
            time.sleep(1)

    def click_abs(self, x, y):
        self.guard(); self.activate()
        subprocess.run([f"{G}/atest/click", "click", str(int(x)), str(int(y))])
        time.sleep(0.4)

    def click(self, rx, ry):
        """Window-relative points."""
        x0, y0, _, _ = self.frame(); self.click_abs(x0 + rx, y0 + ry)

    def move(self, rx, ry):
        x0, y0, _, _ = self.frame()
        subprocess.run([f"{G}/atest/click", "move", str(int(x0 + rx)), str(int(y0 + ry))])

    def drag(self, *rpts):
        """Window-relative drag through (rx, ry) points (mask painting etc.)."""
        self.guard(); self.activate(); x0, y0, _, _ = self.frame()
        subprocess.run([f"{G}/atest/click", "drag", *[str(int(v + (x0 if i % 2 == 0 else y0))) for i, v in enumerate(rpts)]])
        time.sleep(0.3)

    def scroll(self, rx, ry, dy):
        self.guard(); self.activate(); x0, y0, _, _ = self.frame()
        subprocess.run([f"{G}/atest/click", "scroll", str(int(x0 + rx)), str(int(y0 + ry)), str(dy)])

    def keys(self, k, mods=()):
        """keystroke "k" (or a key code when k is an int) with e.g. mods=("command",)."""
        self.guard(); self.activate()
        using = (" using {" + ", ".join(f"{m} down" for m in mods) + "}") if mods else ""
        cmd = f"key code {k}" if isinstance(k, int) else f'keystroke "{k}"'
        osa(f'tell application "System Events" to tell process "{self.proc}" to {cmd}{using}')
        time.sleep(0.3)

    def type(self, text, per=0.05):
        """Typing for the camera (search boxes etc. — NEVER a password)."""
        self.guard(); self.activate()
        for ch in text:
            osa(f'tell application "System Events" to keystroke "{ch}"'); time.sleep(per)

    def menu(self, *path):
        self.guard(); self.activate()
        m = f'menu bar item "{path[0]}" of menu bar 1'
        for p in path[1:-1]:
            m = f'menu item "{p}" of menu 1 of {m}'
        r = osa(f'tell application "System Events" to tell process "{self.proc}" to click menu item "{path[-1]}" of menu 1 of {m}')
        time.sleep(0.6)
        return r

    def start(self):
        self.guard()
        out = REC / f"{self.slug}.mov"
        self.caf = subprocess.Popen(["caffeinate", "-d", "-t", "900"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.rec = subprocess.Popen([str(g.WINREC), str(self.wid), str(out), str(g.FPS)], stdout=subprocess.PIPE, text=True,
                                    env={**os.environ, **({"WINREC_APP": "1"} if self.app_mode else {})})
        ev = threading.Event()

        def rd():
            for line in self.rec.stdout:
                if line.startswith("START "):
                    self.t0 = float(line.split()[1]); ev.set()
        threading.Thread(target=rd, daemon=True).start()
        if not ev.wait(20):
            raise SystemExit("recorder never started")
        g.save_meta(self.slug, rec_start=self.t0, mov=str(out), window=self.wid, app=self.proc)
        log(f"recording {self.wid} -> {out}")

    def mark(self, label):
        t = time.time() - self.t0; self.marks.append((round(t, 2), label)); log(f"mark {t:6.1f} {label}")
        g.save_meta(self.slug, marks=self.marks)

    def wait(self, s):
        end = time.time() + s
        while time.time() < end:
            self.guard(); time.sleep(max(0.0, min(1.0, end - time.time())))

    def stop(self):
        if not self.rec:
            return
        if self.rec.poll() is None:
            self.rec.send_signal(signal.SIGINT)
            try:
                self.rec.wait(30)
            except subprocess.TimeoutExpired:
                self.rec.kill()
        if getattr(self, "caf", None):
            self.caf.terminate()
        g.save_meta(self.slug, rec_seconds=g.dur(REC / f"{self.slug}.mov"), marks=self.marks)
        log(f"stopped: {g.dur(REC / f'{self.slug}.mov'):.1f}s"); self.rec = None

    def quit(self):
        osa(f'tell application "System Events" to tell process "{self.proc}" to set frontmost to true')
        osa(f'quit application "{self.proc}"')


# ── frames for writing the script ───────────────────────────────────────────────────────────────────────────

def cmd_frames(a):
    m = g.meta(a.slug); d = WORK / f"{a.slug}-frames"; d.mkdir(parents=True, exist_ok=True)
    for f in d.glob("*.jpg"):
        f.unlink()
    g.ff("-i", m["mov"], "-vf", f"fps=1/{a.every},scale=960:-2", "-q:v", 4, d / "f%04d.jpg")
    g.ff("-i", m["mov"], "-vf", f"fps=1/{a.every},scale=480:-2,tile=6x5", "-q:v", 4, d / "sheet%02d.jpg")
    print(d, "marks:", json.dumps(m.get("marks")))


# ── render ──────────────────────────────────────────────────────────────────────────────────────────────────

def lower_layer(items, path):
    from PIL import Image, ImageDraw, ImageFont
    import nova_speaks as ns
    im = Image.new("RGBA", (g.W, g.H), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    for it in items:
        if it["kind"] == "label":
            f = ImageFont.truetype(ns.FONT, 46)
            text = " ".join(it["text"].split()); l, _, r, _ = d.textbbox((0, 0), text, font=f); tw = r - l
            d.rectangle([60, g.H - 170, 60 + tw + 64, g.H - 82], fill=(11, 15, 26, 215))
            d.rectangle([60, g.H - 170, 69, g.H - 82], fill=(139, 92, 246, 255))
            d.text((94, g.H - 126), text, fill=(235, 238, 250), font=f, anchor="lm")
    im.save(path)


def layer_track(spans, total, work):
    pts = sorted({0.0, total, *[max(0.0, min(total, x)) for a, b, _ in spans for x in (a, b)]})
    lay = work / "layers"; lay.mkdir(exist_ok=True)
    lines, cache = ["ffconcat version 1.0"], {}
    for a, b in zip(pts, pts[1:]):
        if b - a < 1 / g.FPS:
            continue
        act = [it for s, e, it in spans if s <= a + 1e-6 and e >= b - 1e-6]
        key = json.dumps(act, sort_keys=True)
        if key not in cache:
            p = lay / f"l{len(cache):04d}.png"; lower_layer(act, p); cache[key] = p
        lines += [f"file '{cache[key]}'", f"duration {b - a:.4f}"]
    lines.append(lines[-2])
    p = work / "layers.ffconcat"; p.write_text("\n".join(lines) + "\n")
    return p


def spec(slug):
    return json.loads((WORK / f"{slug}.demo.beats.json").read_text())


def cmd_render(a):
    import nova_speaks as ns
    g.W, g.H = 1920, 1080
    m, S = g.meta(a.slug), spec(a.slug)
    beats = S["beats"]
    work = WORK / f"{a.slug}-{KIND}"; work.mkdir(parents=True, exist_ok=True)
    mov = m["mov"]; total = m.get("rec_seconds") or g.dur(mov)
    segs = [tuple(x) for x in S.get("cut") or [(0.0, total, 1.0)]]
    g.LEXICON = g.LEXICON + [tuple(x) for x in S.get("lexicon", [])] + [(r"\bAI\b", "A I"), (r"\bOllama\b", "Oh-llama")]
    wavs, q = g.voice(a.slug, KIND, beats)
    lens = [g.dur(w) for w in wavs]
    title, end = work / "title.png", work / "end.png"
    ns.card(S["name"], S["tagline"], str(title))
    ns.card(S["repo"].replace("https://", ""), "Free and open source for macOS. Demo data is synthetic. "
            "Narrated by Nova, an AI voice.", str(end))
    T0 = 3.0
    parts = [work / "p000-title.mp4"]; g.still_clip(title, T0, parts[0])
    bdg = {}
    for i, (s0, s1, sp) in enumerate(segs):
        ov = []
        if sp > 1:
            bdg.setdefault(sp, work / f"badge{int(sp)}.png")
            if not bdg[sp].exists():
                g.badge_png(f"{sp:g}x speed", str(bdg[sp]))
            ov = [str(bdg[sp])]
        p = work / f"p{i + 1:04d}.mp4"; g.game_clip(mov, s0, min(s1, total), p, speed=sp, overlays=ov); parts.append(p)
    placements, spans, free = [], [], 0.4
    for b, w, n in zip(beats, wavs, lens):
        at = 0.4 if b["t"] < 0 else max(free, T0 + g.to_out(b["t"], segs))
        placements.append((at, w)); free = at + n + 0.45
        if b.get("label"):
            spans.append((at, at + max(3.0, min(n + 0.5, 6.0)), {"kind": "label", "text": b["label"]}))
    t_out = T0 + sum(g.dur(p) for p in parts[1:])
    if free > t_out:
        p = work / "p9998-hold.mp4"
        g.ff("-sseof", -0.2, "-i", parts[-1], "-frames:v", 1, work / "last.png")
        g.still_clip(work / "last.png", free - t_out + 0.8, p); parts.append(p)
    pe = work / "p9999-end.mp4"; g.still_clip(end, 5.0, pe); parts.append(pe)
    vid = work / "video.mp4"; g.concat(parts, vid)
    tot = g.dur(vid)
    game_wav = work / "game.wav"
    g.ff("-i", vid, "-vn", "-ac", 2, "-ar", 48000, "-c:a", "pcm_f32le", game_wav)
    narr = work / "narration.wav"; g.mix(placements, tot, str(narr), str(game_wav))
    out = OUT / f"{a.slug}-{KIND}.mp4"
    g.mux(vid, narr, out, layer_track(spans, tot, work) if spans else None, lufs=-16)
    caps = []
    for (at, w), b, n in zip(placements, beats, lens):
        for s0, s1, line in g.chunks(b["text"], g.whisper_words(w), n):
            caps.append((at + s0, at + s1, line))
    g.srt(sorted(caps, key=lambda c: c[0]), OUT / f"{a.slug}-{KIND}.srt")
    (work / "chapters.json").write_text(json.dumps(
        [(0.0, "Intro")] + [(at, b.get("label") or " ".join(b["text"].split()[:6]))
                            for (at, w), b in zip(placements, beats) if at > 1.0]))
    thumb(a.slug, S, m, OUT / f"{a.slug}-{KIND}.jpg")
    c = db(); c.cursor().execute(
        "INSERT INTO game_marketing_videos (slug, kind, game, matchup, mp4, seconds) VALUES (%s,'app-demo',%s,%s,%s,%s) "
        "ON CONFLICT (slug, kind) DO UPDATE SET mp4=EXCLUDED.mp4, seconds=EXCLUDED.seconds",
        (a.slug, S["repo"].rsplit("/", 1)[1], S["name"], str(out), g.dur(out)))
    status(S["repo"].rsplit("/", 1)[1], slug=a.slug, status="rendered")
    log(f"DONE {out} ({g.dur(out):.0f}s) quality={q}")


def thumb(slug, S, m, path):
    from PIL import Image, ImageDraw, ImageEnhance
    fr = Path(str(path) + ".frame.png")
    g.ff("-ss", f"{S.get('thumb_t', 10):.2f}", "-i", m["mov"], "-frames:v", 1, "-vf",
         f"crop=iw:ih-{g.TOPCUT}:0:{g.TOPCUT},scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720", fr)
    im = ImageEnhance.Brightness(Image.open(fr).convert("RGB")).enhance(0.55); d = ImageDraw.Draw(im)
    f = g._font(140)
    lines = g._lines(d, (S.get("thumb") or S["name"]).upper(), f, 1180)[:2]
    y0 = 720 - 60 - len(lines) * 155
    for i, line in enumerate(lines):
        d.text((60, y0 + i * 155), line, font=f, fill=g.ACCENT if i == len(lines) - 1 else (255, 255, 255),
               stroke_width=12, stroke_fill=(0, 0, 0))
    d.text((60, 40), S["name"].upper(), font=g._font(64), fill=(255, 255, 255), stroke_width=7, stroke_fill=(0, 0, 0))
    im.save(path, quality=92); fr.unlink()


# ── gate ────────────────────────────────────────────────────────────────────────────────────────────────────

# kochj23 (the public GitHub handle on the end card / repo URL) is allowed; any other "kochj" is a home path or login
DENY = [r"\bjordan\b", r"\bkoch\b", r"kochj(?!23\b)", r"little\s*mister", r"\bamy\b", r"mccain", r"jason\s*cox", r"\btatum\b",
        r"\bduane\b", r"\bramos\b", r"abundio", r"burbank", r"digitalnoise", r"disney", r"twdc", r"open\s*claw",
        r"nova-core", r"mac-studio", r"/users/", r"~/", r"/volumes/", r"gmail\.com", r"icloud\.com", r"\bnas\b",
        r"synology", r"\bjira\b.*\.(atlassian|net|com)", r"atlassian\.net", r"\bsk-[a-z0-9]{8}", r"ghp_[a-z0-9]{8}",
        r"xox[bp]-", r"api[_ -]?key\s*[:=]\s*\S{6}", r"password\s*[:=]\s*\S"]
IP_RX = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
MAC_RX = re.compile(r"\b[0-9a-f]{2}([:-])[0-9a-f]{2}(\1[0-9a-f]{2}){4}\b", re.I)
MAIL_RX = re.compile(r"[\w.+-]+@([\w-]+\.)+[a-z]{2,}", re.I)
SAFE_IP = ("127.", "0.0.0.0", "192.0.2.", "198.51.100.", "203.0.113.", "45.33.32.156", "255.255.255.")
SAFE_MAIL = re.compile(r"@(?:[\w-]+\.)*example\.(?:com|org|net)$|@example$"
                       r"|@(?:[\w-]+\.)+ex(?:a(?:m(?:p(?:le?)?)?)?)?$|@(?:[\w-]+\.)*example\.(?:c|co|o|or|n|ne)$", re.I)
# ^ the second line: synthetic example.* addresses cut short by a UI ellipsis ("alex@northwind.exa...")


def leaks(text, allow=()):
    hits = []
    low = text.lower()
    for rx in DENY:
        for mm in re.finditer(rx, low):
            if not any(re.search(x, low[max(0, mm.start() - 40): mm.end() + 40]) for x in allow):
                hits.append(mm.group(0))
    for mm in IP_RX.finditer(text):
        ip = mm.group(0)
        if all(int(x) <= 255 for x in mm.groups()) and not ip.startswith(SAFE_IP) and not any(re.search(x, ip) for x in allow):
            hits.append(ip)
    hits += [mm.group(0) for mm in MAC_RX.finditer(text) if not mm.group(0).lower().startswith(("00:00:5e", "02:00:00"))]
    hits += [mm.group(0) for mm in MAIL_RX.finditer(text)
             if not SAFE_MAIL.search(mm.group(0)) and not any(re.search(x, mm.group(0)) for x in allow)]
    return hits


CRUDE = r"(?i)\b(sex|sexy|nude|naked|porn|fuck|shit|damn|hell|ass|bitch|trump|biden|democrat|republican|election|stupid|idiot)\b"


def cmd_gate(a):
    S = spec(a.slug); out = OUT / f"{a.slug}-{KIND}.mp4"; repo = S["repo"].rsplit("/", 1)[1]
    sd = WORK / "safety"; fr = sd / "fr" / f"{a.slug}-{KIND}-1s"; fr.mkdir(parents=True, exist_ok=True)
    for f in fr.glob("*.png"):
        f.unlink()
    allow = S.get("allow", [])
    res = {"frames": 0, "frame_leaks": [], "text_leaks": [], "crude": [], "unsafe_frames": [], "babble": []}
    # 1. every second of the final cut, full 1080p, OCR'd
    g.ff("-i", out, "-vf", "fps=1", fr / "%04d.png")
    files = sorted(fr.glob("*.png")); res["frames"] = len(files)
    for i in range(0, len(files), 40):
        o = subprocess.run([f"{G}/tools/ocr/ocr", *map(str, files[i:i + 40])], capture_output=True, text=True).stdout
        for line in o.splitlines():
            j = json.loads(line)
            txt = " | ".join(l[0] for l in j["lines"])
            h = leaks(txt, allow)
            if h:
                res["frame_leaks"].append({"t": int(Path(j["file"]).stem) - 1, "hits": h})
    # 2. narration script, spoken form, Whisper transcript of the final audio
    beats_txt = "\n".join(b["text"] + " " + (b.get("label") or "") for b in S["beats"]) + "\n" + S["name"] + " " + S["tagline"]
    subprocess.run(["/opt/homebrew/bin/python3", "tx.py", str(out)], cwd=sd, check=True, capture_output=True)
    tx = (sd / f"{a.slug}-{KIND}.tx.txt").read_text()
    for name, txt in (("script", beats_txt), ("transcript", tx)):
        res["text_leaks"] += [f"{name}: {h}" for h in leaks(txt, allow)]
        res["crude"] += [f"{name}: {m.group(0)}" for m in re.finditer(CRUDE, txt)]
    # 3. babble: words Whisper heard that the script never said
    norm = lambda s: re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()  # noqa: E731
    spoken = (WORK / f"{a.slug}-{KIND}" / "spoken.txt").read_text()
    ref = set(norm(beats_txt) + norm(spoken))
    res["babble"] = sorted({w for w in norm(tx) if w not in ref and not w.isdigit()})
    # 4. content screen of a frame every 10 s (local gemma3:27b)
    if not a.skip_vision:
        subprocess.run(["zsh", "screen.sh", f"{a.slug}-{KIND}"], cwd=sd, check=False)
        for line in (sd / f"{a.slug}-{KIND}.screen.jsonl").read_text().splitlines():
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if not j.get("ok", True):
                res["unsafe_frames"].append({k: j.get(k) for k in ("path", "flags")})
    res["passed"] = not (res["frame_leaks"] or res["text_leaks"] or res["crude"]) and (a.skip_vision or not res["unsafe_frames"])
    res["transcript"] = tx
    status(repo, gate=res)
    print(json.dumps({k: v for k, v in res.items() if k != "transcript"}, indent=1))
    print("--- transcript\n" + tx)
    return 0 if res["passed"] else 1


# ── upload / publish / readme ───────────────────────────────────────────────────────────────────────────────

def cmd_upload(a):
    import nova_speaks_upload as up
    from youtube_up import Metadata, PrivacyEnum, CategoryEnum, CaptionsFile, LanguageEnum
    S = spec(a.slug); repo = S["repo"].rsplit("/", 1)[1]
    cur = db().cursor()
    cur.execute("SELECT mp4, youtube_id FROM game_marketing_videos WHERE slug=%s AND kind='app-demo'", (a.slug,))
    mp4, yid = cur.fetchone()
    if yid and not a.force:
        log(f"already uploaded: {yid}"); print(yid); return 0
    title = (S.get("titles") or [f"{S['name']} for macOS: a quick tour"])[0].replace("<", "").replace(">", "")
    cp = WORK / f"{a.slug}-{KIND}" / "chapters.json"
    ch = g.chapter_lines(json.loads(cp.read_text())) if cp.exists() else []
    desc = (f"{S['pitch']}\n\nA narrated tour of {S['name']} for macOS, recorded from the app itself.\n\n" +
            ("\n".join(ch) + "\n\n" if ch else "") + f"GitHub (free and open source): {S['repo']}\n\n"
            f"{g.BOILERPLATE}\n\n{DISCLAIMER}").replace("<", "").replace(">", "")
    if a.dry_run:
        print(title); print(desc); return 0
    s = up.session(); data = s._get_session_data()
    if not s._session_token:
        s._get_session_token()
    pls = s._get_creator_playlists(data)
    pid = next((pls[k] for k in (g.PLAYLIST_TITLE, "AI Generated Content") if k in pls), None)
    if not pid:
        log("playlist not found — not creating one"); return 2
    th = OUT / f"{a.slug}-{KIND}.jpg"; subs = OUT / f"{a.slug}-{KIND}.srt"
    md = Metadata(title=title, description=desc, privacy=PrivacyEnum[a.privacy],
                  tags=("macOS", "Mac app", "Swift", "SwiftUI", "open source", S["name"], "app demo", "Nova",
                        *S.get("tags", [])), playlist_ids=[pid], category=CategoryEnum.SCIENCE_TECH,
                  made_for_kids=False, thumbnail=str(th) if th.exists() else None,
                  captions_files=[CaptionsFile(str(subs), LanguageEnum.ENGLISH)] if subs.exists() else None)
    vid = s.upload(mp4, md, progress_callback=lambda step, pct: log(f"{step} {pct:.0f}%") if pct in (0, 100) else None)
    cur.execute("UPDATE game_marketing_videos SET youtube_id=%s, uploaded_at=now(), title=%s WHERE slug=%s AND kind='app-demo'",
                (vid, title, a.slug))
    status(repo, youtube_id=vid, status=f"uploaded {a.privacy}")
    log(f"DONE https://youtu.be/{vid} ({a.privacy})"); print(vid); return 0


def cmd_publish(a):
    import nova_speaks_upload as up
    S = spec(a.slug); repo = S["repo"].rsplit("/", 1)[1]
    cur = db().cursor(); cur.execute("SELECT youtube_id, (gate->>'passed')::bool FROM app_demo_videos WHERE repo=%s", (repo,))
    vid, ok = cur.fetchone()
    if not ok and not a.override:
        log("gate has not passed — refusing"); return 1
    r = up.set_private(up.session(), vid, "PUBLIC")
    status(repo, status="public" if r else "publish failed")
    log(f"PUBLIC {vid}: {r}"); return 0 if r else 1


def cmd_readme(a):
    S = spec(a.slug)
    subprocess.run([sys.executable, str(Path(__file__).with_name("nova_game_video_readme.py")), "--readme", a.readme,
                    "--slugs", a.slug, "--heading", "See it in action", "--intro-text",
                    a.intro or f"A narrated tour of {S['name']} (Nova's AI voice; all data on screen is synthetic sample data)."]
                   + (["--before-regex", a.before] if a.before else []), check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("frames"); p.add_argument("--slug", required=True); p.add_argument("--every", type=float, default=2)
    p = sp.add_parser("render"); p.add_argument("--slug", required=True)
    p = sp.add_parser("gate"); p.add_argument("--slug", required=True); p.add_argument("--skip-vision", action="store_true")
    p = sp.add_parser("upload"); p.add_argument("--slug", required=True); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--privacy", default="UNLISTED", choices=["PRIVATE", "UNLISTED", "PUBLIC"])
    p = sp.add_parser("publish"); p.add_argument("--slug", required=True); p.add_argument("--override", action="store_true")
    p = sp.add_parser("readme"); p.add_argument("--slug", required=True); p.add_argument("--readme", required=True)
    p.add_argument("--intro"); p.add_argument("--before")
    a = ap.parse_args()
    for d in (REC, WORK, OUT):
        d.mkdir(parents=True, exist_ok=True)
    return {"frames": cmd_frames, "render": cmd_render, "gate": cmd_gate, "upload": cmd_upload,
            "publish": cmd_publish, "readme": cmd_readme}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
