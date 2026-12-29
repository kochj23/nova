#!/usr/bin/env python3
"""nova_screen.py — find a word on screen and act on it, so scripts drive Mac apps by what is visible instead of by
hard-coded coordinates.

    read_words(image_path)                       -> [{text, x, y, w, h, confidence, line}, ...]
    find_word(image_path_or_window, word)        -> (x, y) centre, or None
    wait_for_word(window, word, timeout, interval) -> (x, y) screen point, or None on timeout
    click_word(window, word)                     -> (x, y) screen point clicked; raises when it must not or cannot
    screen_ok()                                  -> Status(ok, reason); falsy when locked / capture unavailable

Coordinates
  * An IMAGE is measured in pixels, origin top-left, y down. read_words() and find_word(<image path>) answer in these.
  * The SCREEN is measured in points, origin top-left of the main display, y down (what CGEvent and the window list
    use). find_word(<window>), wait_for_word() and click_word() answer in these.
  * to_screen_point() is the only place the two meet: point = window origin + pixel / scale (scale 2 on Retina).

A "window" is a Window (from windows() / find_window()), or an app name (its largest on-screen window, looked up
again on every call so a moved window is followed).

Lessons carried over from nova_app_demo.py / nova_game_video.py:
  * OCR runs on the capture at its NATIVE (Retina) pixel size. At half size Vision read 16 as 46.
  * The capture is a ScreenCaptureKit grab of the one window (nova_screen_tool.swift), never `screencapture -l` and
    never a screen grab + crop.
  * Capture does not work on a locked screen: screen_ok() says so before anything is attempted.
  * A capture needs no focus. Only a click brings the app forward, and only at the moment of the click.

Synthetic input never fires on a machine a person is using: click_word() refuses unless NOVA_SCREEN_ALLOW_INPUT=1,
refuses when screen_ok() is false, and refuses while a Screen Sharing session is live. The native click refuses again
on its own (same variable; point outside the window; another app covering the point).

Native helpers (compiled on demand with swiftc into NOVA_SCREEN_BIN, default ~/.cache/nova-screen):
nova_vision_ocr.swift (--json) and nova_screen_tool.swift. Python standard library only.
Written by Jordan Koch (via Claude).
"""
from __future__ import annotations

import json, os, re, shutil, struct, subprocess, sys, tempfile, time
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
ALLOW_ENV = "NOVA_SCREEN_ALLOW_INPUT"


class ScreenError(RuntimeError):
    """Capture, OCR or a native helper is unavailable or failed."""


class InputRefused(ScreenError):
    """A synthetic click was asked for where one must not fire."""


class WordNotFound(ScreenError):
    """click_word(): the word is not on the window."""


class Status(NamedTuple):
    ok: bool
    reason: str

    def __bool__(self):     # `if not screen_ok():` works; the reason rides along
        return self.ok


class Window(NamedTuple):
    id: int
    app: str
    title: str
    x: float    # frame in screen points, origin top-left of the main display
    y: float
    w: float
    h: float


# ── native helpers ──────────────────────────────────────────────────────────────────────────────────────────

def bin_dir() -> Path:
    return Path(os.environ.get("NOVA_SCREEN_BIN") or Path.home() / ".cache" / "nova-screen")


def native(stem: str) -> str:
    """Path of the compiled helper scripts/<stem>.swift, rebuilt when the source is newer (the pattern
    nova_screenplay_ingest.vision_ocr_bin uses)."""
    src, out = HERE / f"{stem}.swift", bin_dir() / stem
    if sys.platform != "darwin":
        raise ScreenError("not macOS")
    if not src.exists() or not shutil.which("swiftc"):
        raise ScreenError(f"cannot build {stem}: source or swiftc missing")
    if not out.exists() or out.stat().st_mtime < src.stat().st_mtime:
        out.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["swiftc", "-O", str(src), "-o", str(out)], capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise ScreenError(f"cannot build {stem}: {r.stderr.strip()[-300:]}")
    return str(out)


# ── OCR ─────────────────────────────────────────────────────────────────────────────────────────────────────

def ocr_json(image_path, tool=None) -> dict:
    """One image through an OCR tool that prints {"lines": [[text, x, y, w, h], ...]} (boxes as fractions of the
    image, origin top-left). `tool` is the argv prefix; default: this repo's nova_vision_ocr --json. No output at
    all reads as no lines."""
    argv = list(tool) if tool else [native("nova_vision_ocr"), "--json"]
    return json.loads(subprocess.run([*argv, str(image_path)], capture_output=True, text=True).stdout or '{"lines":[]}')


def png_size(path) -> tuple[int, int]:
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ScreenError(f"not a PNG, and the OCR tool reported no size: {path}")
    return struct.unpack(">II", head[16:24])


def parse_ocr(obj: dict, size=None) -> list[dict]:
    """OCR tool output -> words in image pixels, reading order (the order the tool printed them: top to bottom,
    left to right). `size` = (width, height) for tools that do not report one."""
    W, H = (obj.get("width") or 0, obj.get("height") or 0) if not size else size
    conf = obj.get("conf") or []
    rows = [tuple(r) for r in obj.get("words") or []]
    if not rows:
        # ponytail: a tool that prints lines only (gamevids tools/ocr) has no word boxes, so each word gets a share
        # of its line's box by character count. Good to a few pixels in a monospaced UI font, rougher otherwise.
        for i, (text, x, y, w, h) in enumerate(obj.get("lines") or []):
            n = max(1, len(text))
            for m in re.finditer(r"\S+", text):
                rows.append((i, m.group(0), x + w * m.start() / n, y, w * len(m.group(0)) / n, h))
    return [{"text": t, "x": x * W, "y": y * H, "w": w * W, "h": h * H,
             "confidence": conf[i] if i < len(conf) else None, "line": i} for i, t, x, y, w, h in rows]


def read_words(image_path, tool=None) -> list[dict]:
    """Every word Vision reads in the image: {text, x, y, w, h, confidence, line}. x, y = top-left corner of the
    word's box in IMAGE PIXELS (origin top-left, y down); confidence 0..1 is its line's (None when the tool gives
    none); line = index of the text line it sits on."""
    obj = ocr_json(image_path, tool)
    return parse_ocr(obj, None if obj.get("width") and obj.get("height") else png_size(image_path))


# ── matching ────────────────────────────────────────────────────────────────────────────────────────────────

def norm(s: str) -> str:
    """Case-insensitive, surrounding punctuation ignored: '(Options…)' == 'options'."""
    return re.sub(r"^[\W_]+|[\W_]+$", "", s).casefold()


def match_words(words: list[dict], word: str, *, exact=False) -> list[dict]:
    """Boxes of every occurrence of `word` (one word, or a phrase on one line) in reading order.
    exact=False: substring — 'option' finds 'Options'; a phrase may start and end mid-word.
    exact=True: every word must equal its target once case and surrounding punctuation are set aside."""
    want = [w for w in map(norm, word.split()) if w]
    if not want:
        raise ValueError("empty word")
    n, hits = len(want), []
    for _, grp in groupby(words, key=lambda w: w["line"]):
        line = list(grp)
        have = [norm(w["text"]) for w in line]
        for i in range(len(line) - n + 1):
            got = have[i:i + n]
            if exact:
                ok = got == want
            elif n == 1:
                ok = want[0] in got[0]
            else:
                ok = got[0].endswith(want[0]) and got[-1].startswith(want[-1]) and got[1:-1] == want[1:-1]
            if ok:
                span = line[i:i + n]
                x0, y0 = min(w["x"] for w in span), min(w["y"] for w in span)
                x1, y1 = max(w["x"] + w["w"] for w in span), max(w["y"] + w["h"] for w in span)
                hits.append({"text": " ".join(w["text"] for w in span), "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                             "confidence": span[0]["confidence"], "line": span[0]["line"]})
    return hits


def centre(box: dict) -> tuple[float, float]:
    return box["x"] + box["w"] / 2, box["y"] + box["h"] / 2


def to_screen_point(px: float, py: float, *, scale: float, origin=(0.0, 0.0)) -> tuple[float, float]:
    """Image pixel (of a window capture) -> screen point. scale = pixels per point (2 on Retina, 1 otherwise);
    origin = the window's top-left corner in screen points."""
    if scale <= 0:
        raise ValueError("scale must be positive")
    return origin[0] + px / scale, origin[1] + py / scale


# ── windows and capture ─────────────────────────────────────────────────────────────────────────────────────

def _screen_state() -> str:
    import nova_escalation      # its CoreGraphics session read; imported here to keep this module light
    return nova_escalation.screen_state()


def screen_ok() -> Status:
    """Can a window be captured right now? Falsy, with the reason, when the screen is locked, there is no GUI
    session, the helper cannot be built, or Screen Recording permission is missing. Never prompts."""
    if sys.platform != "darwin":
        return Status(False, "capture unavailable: not macOS")
    try:
        state = _screen_state()
    except Exception as e:  # noqa: BLE001
        return Status(False, f"capture unavailable: cannot read the session state ({str(e)[:80]})")
    if state != "unlocked":
        return Status(False, "screen is locked" if state == "locked" else "capture unavailable: no GUI session")
    try:
        r = subprocess.run([native("nova_screen_tool"), "preflight"], capture_output=True, text=True, timeout=20)
    except (ScreenError, OSError, subprocess.TimeoutExpired) as e:
        return Status(False, f"capture unavailable: {e}")
    if r.returncode != 0:
        return Status(False, "capture unavailable: no Screen Recording permission")
    return Status(True, "ok")


def parse_windows(text: str) -> list[Window]:
    out = []
    for line in text.splitlines():
        f = line.split("\t")
        if len(f) == 4 and f[0].isdigit() and len(f[3].split(",")) == 4:
            out.append(Window(int(f[0]), f[1], f[2], *map(float, f[3].split(","))))
    return out


def windows() -> list[Window]:
    """Normal on-screen windows, front to back."""
    return parse_windows(subprocess.run([native("nova_screen_tool"), "windows"], capture_output=True, text=True,
                                        timeout=20).stdout)


def find_window(app: str, title: str | None = None) -> Window:
    """Largest on-screen window of `app` (owner name), optionally with `title` in its title."""
    rows = [w for w in windows() if w.app == app and (title is None or title in w.title)]
    if not rows:
        raise ScreenError(f"no window for {app!r}")
    return max(rows, key=lambda w: w.w * w.h)


def _window(window) -> Window:
    return window if isinstance(window, Window) else find_window(str(window))


def capture(window, out_path) -> str:
    """PNG of that one window at native pixel size -> out_path."""
    win = _window(window)
    r = subprocess.run([native("nova_screen_tool"), "shot", str(win.id), str(out_path)], capture_output=True,
                       text=True, timeout=40)
    if r.returncode != 0 or not os.path.exists(out_path):
        raise ScreenError(f"capture failed: {r.stderr.strip()[:200] or 'no image'}")
    return str(out_path)


# ── the API ─────────────────────────────────────────────────────────────────────────────────────────────────

def _find_in_window(window, word, exact, nth):
    win = _window(window)
    with tempfile.TemporaryDirectory(prefix="nova-screen-") as d:
        shot = capture(win, os.path.join(d, "w.png"))
        obj = ocr_json(shot)
        hits = match_words(parse_ocr(obj, None if obj.get("width") else png_size(shot)), word, exact=exact)
        if len(hits) <= nth:
            return win, None
        px, py = centre(hits[nth])
        # pixels per point from the capture itself, so a 1x display (or a downsized copy) needs no special case
        return win, to_screen_point(px, py, scale=(obj.get("width") or png_size(shot)[0]) / win.w, origin=(win.x, win.y))


def find_word(image_path_or_window, word: str, *, exact=False, nth=0):
    """Centre of the nth (reading order, 0-based) occurrence of `word`, or None.
    Given an image file: (x, y) in image pixels. Given a Window or an app name: the window is captured and the
    answer is (x, y) in screen points, ready to click."""
    if nth < 0:
        raise ValueError("nth must be >= 0")
    target = image_path_or_window
    if isinstance(target, (str, os.PathLike)) and not isinstance(target, Window) and os.path.isfile(target):
        hits = match_words(read_words(target), word, exact=exact)
        return centre(hits[nth]) if len(hits) > nth else None
    return _find_in_window(target, word, exact, nth)[1]


def wait_for_word(window, word: str, timeout: float = 10.0, interval: float = 1.0, *, exact=False, nth=0):
    """Poll the window until `word` shows: its screen point, or None after `timeout` seconds. A failed capture
    (app still launching, window not up yet) counts as "not there yet"."""
    end = time.monotonic() + timeout
    while True:
        try:
            p = find_word(window, word, exact=exact, nth=nth)
        except ScreenError:
            p = None
        if p is not None or time.monotonic() >= end:
            return p
        time.sleep(max(0.0, min(interval, end - time.monotonic())))


def input_ok() -> Status:
    """May a synthetic click fire here and now?"""
    if os.environ.get(ALLOW_ENV) != "1":
        return Status(False, f"{ALLOW_ENV}=1 is not set: synthetic input stays off on a machine a person may be using")
    ok = screen_ok()
    if not ok:
        return ok
    import nova_screen_share
    if nova_screen_share.active():
        return Status(False, "a Screen Sharing session is live")
    return Status(True, "ok")


def click_word(window, word: str, *, exact=False, nth=0, timeout: float = 0.0, interval: float = 1.0):
    """Left-click the centre of `word` on the window -> the screen point clicked. Raises InputRefused when input is
    not allowed here (see input_ok), WordNotFound when the word is not there within `timeout`."""
    ok = input_ok()
    if not ok:
        raise InputRefused(f"click_word refused: {ok.reason}")
    win = _window(window)
    p = wait_for_word(win, word, timeout, interval, exact=exact, nth=nth)
    if p is None:
        raise WordNotFound(f"word not on screen: {word!r}")
    r = subprocess.run([native("nova_screen_tool"), "click", str(win.id), f"{p[0]:.1f}", f"{p[1]:.1f}"],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise (InputRefused if r.returncode == 3 else ScreenError)(f"click failed: {r.stderr.strip()[:200]}")
    return p


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Find a word in an image (pixels) or report whether capture works. "
                                             "Never clicks: clicking is click_word() from a script.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ok", help="screen_ok(): exit 0 when a window can be captured")
    w = sub.add_parser("words", help="every word in an image, as JSON"); w.add_argument("image")
    f = sub.add_parser("find", help="centre of a word in an image")
    f.add_argument("image"); f.add_argument("word"); f.add_argument("--exact", action="store_true")
    f.add_argument("--nth", type=int, default=0)
    a = ap.parse_args(argv)
    if a.cmd == "ok":
        s = screen_ok(); print(s.reason); return 0 if s else 1
    if a.cmd == "words":
        print(json.dumps(read_words(a.image), indent=1)); return 0
    p = find_word(a.image, a.word, exact=a.exact, nth=a.nth)
    print("not found" if p is None else f"{p[0]:.1f} {p[1]:.1f}")
    return 0 if p else 1


if __name__ == "__main__":
    sys.exit(main())
