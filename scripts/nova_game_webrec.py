#!/usr/bin/env python3
"""nova_game_webrec.py — record a Nova Games web title's "Watch AI play" mode, page pixels only.

Part of nova_game_video.py (marketing videos, 2026-11-12). Little Mister: record ONLY the game — no browser chrome,
tabs, desktop or notifications, but WITH the game's sound. So: a real Chromium window in kiosk app mode (no tabs,
address bar or title bar), recorded by window id with only that browser's audio (nova_game_video.py record ->
winrec, ScreenCaptureKit). Writes the rec/<slug>.json that nova_game_video.py facts/render read.

  nova_game_webrec.py --game cartest-web --slug cartest-web          # until the watch ends (or --max-seconds)
Sign-in: the site account "admin" (Keychain service nova-games-site) through the page's own /shared/account.js, so the
watch game is recorded in the Games DB as "AI vs AI". The password is read from the Keychain into memory only.
Account widgets (username) are hidden with CSS before recording starts.

Written by Jordan Koch (via Claude).
"""
from __future__ import annotations

import argparse, json, subprocess, sys, time
from pathlib import Path

SITE = "https://192.168.1.5:8443"
ROOT = Path("/Volumes/Data/AI/gamevids")
CA = "/Volumes/Data/xcode/NovaGames/deploy/caddy-root.crt"
HIDE = "#account, #account-btn, #who, #slots, #players-list, .account, .account-widget { visibility: hidden !important; }"


def log(m): print(f"[webrec {time.strftime('%H:%M:%S')}] {m}", flush=True)


def keychain(service, account):
    return subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                          capture_output=True, text=True, check=True).stdout.strip()


def sign_in(page, path):
    page.goto(f"{SITE}{path}", wait_until="networkidle")
    pw = keychain("nova-games-site", "admin")
    r = page.evaluate("""async ([u, p]) => { const m = await import('/shared/account.js');
                          try { await m.login(u, p); } catch (e) { return 'login failed: ' + e; }
                          const me = await m.me(); return me ? 'ok' : 'no session'; }""", ["admin", pw])
    del pw
    log(f"sign-in: {r}")
    page.goto(f"{SITE}{path}", wait_until="networkidle")


def start_gtnw_lite(page, a, begin):
    sign_in(page, "/gtnw/")
    page.select_option("#watch-scenario", a.scenario or "cuba1962")
    begin()
    page.click("#watch-ai")
    if a.speed:
        page.wait_for_selector("#spectate-speed")
        page.select_option("#spectate-speed", a.speed)


def start_cartest(page, a, begin):
    sign_in(page, "/cartest/")
    begin()
    page.goto(f"{SITE}/cartest/#/watch", wait_until="networkidle")


def start_blompie(page, a, begin):
    sign_in(page, "/blompie/")
    if page.locator("#signin").is_visible():
        pw = keychain("nova-games-site", "admin")
        page.fill("#login-user", "admin"); page.fill("#login-pass", pw); del pw
        page.locator("#signin button[type=submit], #signin button").first.click()
        page.wait_for_timeout(2000)
    begin()
    page.click("#watch-ai")


def start_mush(page, a, begin):
    """Connect & Watch as NovaCam (a dedicated, non-admin recording account; password in the Keychain only)."""
    page.goto(f"{SITE}/mush/", wait_until="networkidle")
    if not page.locator("#login-username").is_visible():
        page.locator("text=Login, text=Connect, #login-button").first.click()
    pw = keychain("novagames-mush-recorder", "NovaCam")
    page.fill("#login-username", "NovaCam"); page.fill("#login-password", pw); del pw
    begin()
    page.click("#login-watch")
    if a.speed:
        page.wait_for_selector("#watch-pace")
        page.select_option("#watch-pace", a.speed)


GAMES = {"mush": (start_mush, None), "gtnw-lite": (start_gtnw_lite, "#spectate-menu"),
         "cartest-web": (start_cartest, "#spectate-menu"),
         "blompie-web": (start_blompie, None)}


def chromium_windows():
    rows = [l.split("\t") for l in subprocess.run([str(ROOT / "winrec" / "winrec"), "list"], capture_output=True,
                                                   text=True).stdout.splitlines()]
    return [r for r in rows if len(r) >= 4 and "chrom" in r[1].lower()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", required=True, choices=sorted(GAMES)); ap.add_argument("--slug", required=True)
    ap.add_argument("--max-seconds", type=float, default=1800); ap.add_argument("--tail", type=float, default=6)
    ap.add_argument("--scenario"); ap.add_argument("--speed")
    import nova_screen_share; nova_screen_share.wait_until_free()   # never grab the screen from a remote viewer
    a = ap.parse_args()
    from playwright.sync_api import sync_playwright
    import tempfile
    start, done_sel = GAMES[a.game]
    before = {r[0] for r in chromium_windows()}
    with sync_playwright() as p, tempfile.TemporaryDirectory(dir=str(ROOT / "work")) as prof:
        # a real, chromeless browser window (kiosk app mode: no tabs, no address bar, no title bar), so the
        # window recorder captures the page and its sound and nothing else
        ctx = p.chromium.launch_persistent_context(
            prof, headless=False, no_viewport=True, ignore_https_errors=True,
            args=["--kiosk", f"--app={SITE}/", "--ignore-certificate-errors", "--autoplay-policy=no-user-gesture-required",
                  "--disable-infobars", "--hide-crash-restore-bubble", "--no-first-run"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.add_init_script(f"addEventListener('DOMContentLoaded', () => {{ const s = document.createElement('style');"
                             f" s.textContent = {json.dumps(HIDE)}; document.head.appendChild(s); }});")
        page.wait_for_timeout(2500)
        wins = [r for r in chromium_windows() if r[0] not in before] or chromium_windows()
        wid = max(wins, key=lambda r: int(r[3].split("x")[0]) * int(r[3].split("x")[1]))[0]
        log(f"browser window {wid} {wins[0][3] if wins else ''}")
        rec = None
        try:
            def begin():
                nonlocal rec
                rec = subprocess.Popen([sys.executable, "-u", str(Path(__file__).with_name("nova_game_video.py")),
                                        "record", "--slug", a.slug, "--window", str(wid)])
                time.sleep(2)
            start(page, a, begin)
            log("watch started")
            t0 = time.time()
            while time.time() - t0 < a.max_seconds:
                if done_sel and page.locator(done_sel).is_visible():
                    log("watch ended"); break
                page.wait_for_timeout(1000)
            page.wait_for_timeout(int(a.tail * 1000))
        finally:
            if rec:
                rec.send_signal(2); rec.wait(timeout=120)
            ctx.close()
    log("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
