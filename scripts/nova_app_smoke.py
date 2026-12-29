#!/usr/bin/env python3
"""nova_app_smoke.py — launch one Mac app and check it by what its window shows (nova_screen.py).

  nova_app_smoke.py STEPS.json --dry-run        validate the step file and print the plan; launches nothing, captures
                                                nothing, clicks nothing
  nova_app_smoke.py STEPS.json [--out DIR]      run it -> DIR/<app>.smoke.json + DIR/<app>.smoke.png (final screenshot)

Step file (JSON):
  {"app": "GTNW Games",                         window owner name; also /Applications/<app>.app for the version
   "launch": ["open", "-g", "-j", "-a", "GTNW Games"],   argv list, never a shell string (-g -j: no focus taken)
   "bundle": "/Applications/GTNW Games.app",    optional: where to read the version from
   "steps": [{"kind": "wait_for_word", "word": "NEW GAME", "timeout": 30}, ...]}
  kinds: wait_for_word / expect_word   the word shows within `timeout` seconds
         expect_no_word                the word is absent (or goes away) within `timeout` seconds
         click_word                    the word shows within `timeout` seconds and is clicked
  optional per step: "exact" (bool), "nth" (int).

A live run launches a GUI app and may click, so it is refused unless NOVA_SCREEN_ALLOW_INPUT=1 and
nova_screen.input_ok() agrees (screen unlocked, capture permitted, nobody on Screen Sharing). The run stops at the
first failed step; later steps are reported as skipped. Exit 0 = all steps passed, 1 = a step failed or the run was
refused, 2 = bad step file.
Written by Jordan Koch (via Claude).
"""
from __future__ import annotations

import argparse, json, plistlib, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nova_screen as ns   # noqa: E402

KINDS = ("wait_for_word", "click_word", "expect_word", "expect_no_word")
MAX_TIMEOUT = 600
POLL = 1.0


def validate(spec) -> list[str]:
    """Every problem with a step file, as readable lines; [] when it is sound."""
    if not isinstance(spec, dict):
        return ["step file must be a JSON object"]
    bad = []
    if not (isinstance(spec.get("app"), str) and spec["app"].strip()):
        bad.append("app: required, the window owner name")
    launch = spec.get("launch")
    if not (isinstance(launch, list) and launch and all(isinstance(a, str) and a for a in launch)):
        bad.append("launch: required, a non-empty list of argv strings (not a shell string)")
    if "bundle" in spec and not isinstance(spec["bundle"], str):
        bad.append("bundle: must be a path string")
    steps = spec.get("steps")
    if not (isinstance(steps, list) and steps):
        return bad + ["steps: required, a non-empty list"]
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict):
            bad.append(f"step {i}: must be an object"); continue
        if s.get("kind") not in KINDS:
            bad.append(f"step {i}: kind must be one of {', '.join(KINDS)}")
        if not (isinstance(s.get("word"), str) and ns.norm(s["word"])):
            bad.append(f"step {i}: word is required")
        t = s.get("timeout")
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 <= t <= MAX_TIMEOUT:
            bad.append(f"step {i}: timeout is required, seconds 0..{MAX_TIMEOUT}")
        if not isinstance(s.get("exact", False), bool):
            bad.append(f"step {i}: exact must be true or false")
        n = s.get("nth", 0)
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            bad.append(f"step {i}: nth must be an integer >= 0")
        extra = set(s) - {"kind", "word", "timeout", "exact", "nth"}
        if extra:
            bad.append(f"step {i}: unknown field(s) {', '.join(sorted(extra))}")
    return bad


def plan(spec) -> str:
    lines = [f"app      {spec['app']}" + ("   (EXAMPLE step file)" if spec.get("example") else ""),
             f"launch   {' '.join(spec['launch'])}"]
    for i, s in enumerate(spec["steps"], 1):
        opts = "".join(f" {k}={s[k]}" for k in ("exact", "nth") if k in s)
        lines.append(f"step {i:<2}  {s['kind']:<15} {s['word']!r}  timeout {s['timeout']} s{opts}")
    return "\n".join(lines)


def app_version(spec) -> str | None:
    for p in [spec.get("bundle"), f"/Applications/{spec['app']}.app", str(Path.home() / "Applications" / f"{spec['app']}.app")]:
        try:
            with open(Path(p) / "Contents" / "Info.plist", "rb") as f:
                return plistlib.load(f).get("CFBundleShortVersionString")
        except (OSError, TypeError, plistlib.InvalidFileException):
            continue
    return None


def run_step(app, s) -> tuple[bool, str]:
    kw = {"exact": s.get("exact", False), "nth": s.get("nth", 0)}
    if s["kind"] == "click_word":
        try:
            ns.click_word(app, s["word"], timeout=s["timeout"], interval=POLL, **kw)
            return True, "clicked"
        except ns.ScreenError as e:
            return False, str(e)
    if s["kind"] == "expect_no_word":
        end = time.monotonic() + s["timeout"]
        while True:
            try:
                if ns.find_word(app, s["word"], **kw) is None:
                    return True, "absent"
                why = "still on screen"
            except ns.ScreenError as e:     # no capture is not proof of absence
                why = str(e)
            if time.monotonic() >= end:
                return False, why
            time.sleep(POLL)
    found = ns.wait_for_word(app, s["word"], s["timeout"], POLL, **kw)
    return found is not None, "on screen" if found else "not on screen"


def run(spec, out_dir) -> dict:
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    stem = "".join(c if c.isalnum() else "-" for c in spec["app"]).strip("-").lower()
    res = {"app": spec["app"], "version": app_version(spec), "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "steps": [], "ok": False, "screenshot": None}
    allowed = ns.input_ok()
    if not allowed:
        res["refused"] = allowed.reason
    else:
        subprocess.run(spec["launch"], capture_output=True, timeout=60)
        failed = False
        for s in spec["steps"]:
            if failed:
                res["steps"].append({**s, "ok": False, "seconds": 0.0, "detail": "skipped"}); continue
            t = time.monotonic()
            ok, detail = run_step(spec["app"], s)
            res["steps"].append({**s, "ok": ok, "seconds": round(time.monotonic() - t, 2), "detail": detail})
            failed = not ok
        res["ok"] = not failed
        try:
            res["screenshot"] = ns.capture(spec["app"], out_dir / f"{stem}.smoke.png")
        except (ns.ScreenError, OSError, subprocess.TimeoutExpired) as e:
            res["screenshot_error"] = str(e)
    (out_dir / f"{stem}.smoke.json").write_text(json.dumps(res, indent=1) + "\n")
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("steps", help="step file (JSON)")
    ap.add_argument("--dry-run", action="store_true", help="validate and print the plan; launch and click nothing")
    ap.add_argument("--out", default="smoke-results", help="directory for the result JSON and final screenshot")
    a = ap.parse_args(argv)
    try:
        spec = json.loads(Path(a.steps).read_text())
    except (OSError, ValueError) as e:
        print(f"cannot read step file: {e}", file=sys.stderr); return 2
    bad = validate(spec)
    if bad:
        print("invalid step file:\n  " + "\n  ".join(bad), file=sys.stderr); return 2
    print(plan(spec))
    if a.dry_run:
        print("dry run: nothing launched, nothing captured, nothing clicked"); return 0
    res = run(spec, a.out)
    for s in res["steps"]:
        print(f"{'PASS' if s['ok'] else 'FAIL'}  {s['kind']:<15} {s['word']!r}  {s['seconds']} s  {s['detail']}")
    print(f"refused: {res['refused']}" if "refused" in res else f"overall: {'ok' if res['ok'] else 'FAILED'}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
