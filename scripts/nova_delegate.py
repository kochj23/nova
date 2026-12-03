#!/usr/bin/env python3
"""nova_delegate.py -- Claude Code (Staff SRE) hands basic work to Nova's local LLMs (the Sr/Jr SREs).

Jordan, 2026-12-03: "I see you as a Sr. Staff SRE and Nova's LLMs as a Sr. SRE, Jr. SRE ... I don't want to burn
tokens on basic crap if Nova can handle it in the background but just a bit slower."

Tier by the cost of a wrong answer, not by how hard the task looks:
  jr    summarize / extract / classify / reformat / first-pass triage. Cheap to verify.
  sr    multi-file reasoning, draft a runbook or postmortem section, compare configs. Claude spot-checks.
  code  draft tests/scaffolds/docstrings. Claude reviews every line before it lands.
Root-cause calls, security review and repo edits stay with Claude.

Each tier is a chain of nova_rosetta canonical models; models missing from the catalog are skipped, and each
model already fails over across every node it is resident on (nova_lb ranking). The model is told to answer
"ESCALATE: <why>" instead of guessing; that exits 3 so the caller knows to do it itself.

Usage:
  nova_delegate.py "summarize the errors" --files /var/log/x.log           # jr, one call
  nova_delegate.py --tier sr "compare these two configs" --files a.yaml b.yaml
  nova_delegate.py --each "one-line summary of this file" --files logs/*.log --fanout 3
  cat diff.txt | nova_delegate.py --tier code "write pytest cases for this diff" -
  nova_delegate.py --json ...     # full rosetta result (node, model, tok_s, attempts)
Exit: 0 ok, 2 no node answered, 3 model escalated (with --each: worst of all files).

Every call is logged to nova_ops.claude_actions (action_type 'delegate') so we can measure what Nova handles.
Written by Jordan Koch.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nova_rosetta  # noqa: E402

# ponytail: chains are a literal; if placement churns often, read them from service_config instead.
TIERS = {
    "jr":   {"chain": ["qwen3.5-9b", "qwen3-8b", "qwen3-30b-a3b"], "think": False},
    "sr":   {"chain": ["qwen3-30b-a3b", "gemma3-27b", "qwen2.5-32b"], "think": True},
    "code": {"chain": ["qwen3-coder-30b", "qwen3-30b-a3b"], "think": False},
}
# The pg-primary alias, not localhost: rosetta/lb default to localhost, which only works on fleet nodes.
PG_DSN = os.environ.get("NOVA_PG_DSN",
                        "dbname=nova_ops user=kochj host=pg-primary.digitalnoise.net connect_timeout=5")
QUIET_NODES = ["nova-core7"]           # bedroom node, nova-quiet throttles it overnight
QUIET_START, QUIET_END = (21, 30), (4, 0)
MAX_FILE_CHARS = 24_000                # per file; local runtimes run ~16k-token contexts
MAX_INPUT_CHARS = 48_000
MAX_FANOUT = 4                         # the fabric also serves Nova's chat; don't flood it
DEFAULT_TIMEOUT = 300.0
EXIT_OK, EXIT_FAIL, EXIT_ESCALATE = 0, 2, 3
MANUAL_SESSION = "nova-delegate"

SYSTEM = ("You are a {tier} SRE on Nova's team, doing a task handed to you by the Staff SRE. Work only from the "
          "input given. Be concise and factual; no preamble. If the task needs facts that are not in the input, "
          "or a judgment you cannot support from it, reply with exactly one line: 'ESCALATE: <reason>'.")


def in_quiet_hours(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    t = (now.hour, now.minute)
    return t >= QUIET_START or t < QUIET_END


def read_files(paths: list[str], per_file: int = MAX_FILE_CHARS) -> list[tuple[str, str]]:
    out = []
    for p in paths:
        try:
            text = Path(p).read_text(errors="replace")
        except OSError as e:
            out.append((p, f"[unreadable: {e.strerror}]"))
            continue
        if len(text) > per_file:
            text = text[:per_file] + f"\n[... truncated, {len(text) - per_file} more chars]"
        out.append((p, text))
    return out


def build_prompt(task: str, files: list[tuple[str, str]], stdin_text: str = "") -> str:
    parts = [f"TASK: {task}"]
    if stdin_text:
        parts.append(f"--- stdin ---\n{stdin_text}")
    parts += [f"--- {name} ---\n{text}" for name, text in files]
    prompt = "\n\n".join(parts)
    if len(prompt) > MAX_INPUT_CHARS:
        prompt = prompt[:MAX_INPUT_CHARS] + "\n[... input truncated]"
    return prompt


def candidates_for(model: str, exclude: list[str]) -> list[dict]:
    import nova_lb
    return nova_lb.candidates_shared(model, exclude=exclude, dsn=PG_DSN)


def rotate(items: list, k: int) -> list:
    """Worker k starts at the k-th best node, so a fan-out spreads instead of piling onto the top one."""
    if not items:
        return items
    k %= len(items)
    return items[k:] + items[:k]


def run(tier: str, prompt: str, *, timeout: float = DEFAULT_TIMEOUT, max_tokens: int | None = None,
        spread: int = 0) -> dict:
    """Walk the tier's chain until a model answers. Returns rosetta's result plus 'escalated'."""
    conf = TIERS[tier]
    exclude = QUIET_NODES if in_quiet_hours() else []
    messages = [{"role": "system", "content": SYSTEM.format(tier=tier)}, {"role": "user", "content": prompt}]
    tried = []
    for model in conf["chain"]:
        if not nova_rosetta.canonical(model):
            continue
        cands = rotate(candidates_for(model, exclude), spread)
        if not cands:
            tried.append(f"{model}: not resident")
            continue
        res = nova_rosetta.chat(model, messages, think=conf["think"], candidates=cands, timeout=timeout,
                                max_tokens=max_tokens)
        if res.get("success"):
            text = (res.get("text") or "").strip()
            res["text"] = text
            res["escalated"] = text.upper().startswith("ESCALATE")
            res["tried"] = tried
            return res
        tried.append(f"{model}: {res.get('error', 'failed')[:120]}")
    return {"success": False, "error": "; ".join(tried) or f"no model in tier {tier}", "tried": tried}


def log_action(tier: str, task: str, res: dict, elapsed: float) -> None:
    """Fail open: a dead PG must never cost the caller its answer."""
    session = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or MANUAL_SESSION
    if res.get("success"):
        target = f"{tier}/{res.get('model')}@{res.get('node')}"
        outcome = ("escalated" if res.get("escalated") else "ok") + \
            f" {res.get('tokens_out', 0)} tok {res.get('tok_s', 0):.1f} tok/s {elapsed:.1f}s"
    else:
        target, outcome = f"{tier}/-", f"failed {elapsed:.1f}s: {res.get('error', '')[:200]}"
    try:
        import psycopg2
        with psycopg2.connect(PG_DSN) as conn, conn.cursor() as cur:
            if session == MANUAL_SESSION:  # claude_actions.session_id is an FK to claude_sessions
                cur.execute("INSERT INTO claude_sessions(session_id, project, host, summary) VALUES (%s, %s, %s, %s) "
                            "ON CONFLICT (session_id) DO NOTHING",
                            (session, "nova", "fleet", "nova_delegate calls made outside a Claude session"))
            cur.execute("INSERT INTO claude_actions(session_id, action_type, target, description, outcome) "
                        "VALUES (%s, 'delegate', %s, %s, %s)", (session, target, task[:500], outcome))
    except Exception as e:  # noqa: BLE001 -- logging is best effort by design
        print(f"[nova_delegate] action log skipped: {e}", file=sys.stderr)


def delegate(tier: str, task: str, prompt: str, **kw) -> dict:
    t0 = time.time()
    res = run(tier, prompt, **kw)
    log_action(tier, task, res, time.time() - t0)
    return res


def exit_code(res: dict) -> int:
    if not res.get("success"):
        return EXIT_FAIL
    return EXIT_ESCALATE if res.get("escalated") else EXIT_OK


def _report(res: dict, as_json: bool, label: str = "") -> None:
    if as_json:
        print(json.dumps({"file": label, **res} if label else res, default=str))
        return
    if label:
        print(f"=== {label} ===")
    print(res["text"] if res.get("success") else f"[nova_delegate failed] {res.get('error')}")
    if res.get("success"):
        print(f"[{res.get('model')}@{res.get('node')} {res.get('tok_s', 0):.1f} tok/s]", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Hand basic work to Nova's local LLM tiers.")
    ap.add_argument("task", help="what to do; a trailing '-' argument reads extra input from stdin")
    ap.add_argument("stdin", nargs="?", help="'-' to read stdin")
    ap.add_argument("--tier", choices=sorted(TIERS), default="jr")
    ap.add_argument("--files", nargs="*", default=[])
    ap.add_argument("--each", action="store_true", help="run the task once per file, in parallel")
    ap.add_argument("--fanout", type=int, default=2, help=f"parallel calls with --each (max {MAX_FANOUT})")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    ap.add_argument("--max-tokens", type=int)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    stdin_text = sys.stdin.read() if a.stdin == "-" else ""
    files = read_files(a.files)
    kw = {"timeout": a.timeout, "max_tokens": a.max_tokens}

    if not a.each:
        res = delegate(a.tier, a.task, build_prompt(a.task, files, stdin_text), **kw)
        _report(res, a.json)
        return exit_code(res)

    if not files:
        ap.error("--each needs --files")
    fanout = max(1, min(a.fanout, MAX_FANOUT))
    with ThreadPoolExecutor(fanout) as pool:
        results = list(pool.map(lambda i: delegate(a.tier, f"{a.task} [{files[i][0]}]",
                                                   build_prompt(a.task, [files[i]], stdin_text), spread=i, **kw),
                                range(len(files))))
    for (name, _), res in zip(files, results):
        _report(res, a.json, name)
    return max(exit_code(r) for r in results)


if __name__ == "__main__":
    sys.exit(main())
