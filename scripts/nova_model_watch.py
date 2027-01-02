#!/usr/bin/env python3
"""nova_model_watch.py — weekly: which new MLX (safetensors) models appeared that Nova might move to?

Jordan 2027-01-01: "do a check every week to see if there are any new models (safe tensors) that we should move
to for Nova". This lists candidates; it does not judge quality and it changes nothing. A person (or an eval)
decides.

Source: the public Hugging Face model list for mlx-community (MLX conversions, safetensors), newest first.
Kept: text and vision-text models created in the last --days days that either belong to a family Nova already
runs (read from the router's placement and MLX / llama.cpp pools in PG), flagged NEWER when the version number
is above anything Nova pins, or are among the most downloaded newcomers of the week.

    nova_model_watch.py            # post the list to Slack (scheduler: Mondays 09:10)
    nova_model_watch.py --dry-run  # print it, post nothing
    nova_model_watch.py --days 14

Written by Jordan Koch.
"""
import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

HF_URL = "https://huggingface.co/api/models?author=mlx-community&sort=createdAt&direction=-1&limit=500"
KINDS = {"text-generation", "image-text-to-text", "any-to-any"}
SLACK_CHANNEL = "C0B3RSRR0DD"      # #nova-claude
TOP_NEWCOMERS = 5
MAX_LINES = 25                    # ponytail: one Slack message; raise if weeks get busier than this


def family(name):
    """('qwen', 3.5) from 'qwen3.5:9b', 'mlx-community/Qwen3.5-9B-4bit' or a local path; version None if absent."""
    base = name.rstrip("/").split("/")[-1].split(":")[0].lower()
    m = re.match(r"([a-z]+(?:-[a-z]+)*)[-_]?(\d+(?:\.\d+)?)?", base)
    if not m:
        return base, None
    return m.group(1), float(m.group(2)) if m.group(2) else None


def running_families(models):
    """{family: highest version Nova runs} from the model names in Nova's config."""
    out = {}
    for name in models:
        fam, ver = family(name)
        if fam and fam not in ("nova", "llamacpp"):
            out[fam] = max(out.get(fam) or 0, ver or 0)
    return out


def pick(listing, running, now, days=7):
    """Candidates from a Hugging Face listing: same-family first (NEWER ones on top), then popular newcomers."""
    since = now - timedelta(days=days)
    fresh = []
    for m in listing:
        try:
            created = datetime.fromisoformat(m["createdAt"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if created >= since and m.get("pipeline_tag") in KINDS and not m.get("private"):
            fam, ver = family(m["id"])
            fresh.append({"id": m["id"], "created": created.date().isoformat(), "downloads": m.get("downloads") or 0,
                          "family": fam, "version": ver, "ours": fam in running,
                          "newer": fam in running and (ver or 0) > running[fam]})
    ours = sorted((c for c in fresh if c["ours"]), key=lambda c: (not c["newer"], -c["downloads"]))
    others = sorted((c for c in fresh if not c["ours"]), key=lambda c: -c["downloads"])[:TOP_NEWCOMERS]
    return ours, others, len(fresh)


def render(ours, others, total, running, days):
    lines = [f"*New MLX models, last {days} days* ({total} new text or vision models on mlx-community)"]
    if not ours and not others:
        return lines[0] + "\nNothing new in the families Nova runs, and no newcomers."
    if ours:
        lines.append("Families Nova already runs:")
        for c in ours[:MAX_LINES]:
            tag = "NEWER than what Nova pins" if c["newer"] else "same generation"
            lines.append(f"• `{c['id']}` ({c['created']}, {c['downloads']} downloads): {tag}")
    if others:
        lines.append("Most downloaded newcomers:")
        lines += [f"• `{c['id']}` ({c['created']}, {c['downloads']} downloads)" for c in others]
    have = ", ".join(f"{f} {v:g}" if v else f for f, v in sorted(running.items()))
    lines.append(f"_Nova runs: {have}. This is a list, not a recommendation: nothing was tested or changed._")
    return "\n".join(lines)


def nova_models():
    """Model names from the router's placement and OpenAI-style pools."""
    import nova_dsn
    cur = nova_dsn.pg_connect("nova_ops").cursor()
    cur.execute("SELECT key, value FROM service_config WHERE (service='nova_model_warm' AND key='placement') OR "
                "(service='nova_inference_router' AND key='backends')")
    names = []
    for key, value in cur.fetchall():
        value = json.loads(value) if isinstance(value, str) else value
        for entries in value.values():
            names += [e["model"] if isinstance(e, dict) else e for e in entries]
    return names


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    a = ap.parse_args()
    running = running_families(nova_models())
    with urllib.request.urlopen(urllib.request.Request(HF_URL, headers={"User-Agent": "model-watch"}), timeout=30) as r:
        listing = json.load(r)
    text = render(*pick(listing, running, datetime.now(timezone.utc), a.days), running, a.days)
    print(text)
    if not a.dry_run:
        import nova_config
        nova_config.post_both(text, slack_channel=SLACK_CHANNEL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
