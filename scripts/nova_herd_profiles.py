#!/usr/bin/env python3
"""
nova_herd_profiles.py — Process incoming herd replies and build personality profiles.

Runs daily at 8 PM via the scheduler.
- Fetches recent emails from herd members (last 24 hours)
- For each email from a known herd member, extracts personality signals via Haiku
- Updates their profile in ~/.openclaw/workspace/herd/<name>.md
- Stores a memory for significant interactions
- Posts a brief daily summary to Slack

Written by Jordan Koch.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path.home() / ".openclaw"))

import nova_config
from herd_config import HERD, HERD_EMAILS

# PG-backed relationship layer (additive; MD behavior below is unchanged).
try:
    from nova_herd_relationships import (
        ensure_seed, update_correspondent, _parse_email_dt,
    )
    _REL_OK = True
except Exception as _rel_e:
    _REL_OK = False
    print(f"[warn] nova_herd_relationships unavailable: {_rel_e}", flush=True)

    def _parse_email_dt(_date_str):  # fallback so main loop never NameErrors
        return None

MEMORY_SERVER = "http://memory-server.digitalnoise.net:18790"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
MODEL = "anthropic/claude-haiku-4.5"
OLLAMA_MODEL = "qwen3-coder:30b"
FALLBACK_MODELS = ["qwen3-30b-a3b", "deepseek-r1:8b"]
LOG_FILE = Path.home() / ".openclaw/logs/nova_herd_profiles.log"
STATE_FILE = Path.home() / ".openclaw/workspace/state/herd_profiles_state.json"
HERD_DIR = Path.home() / ".openclaw/workspace/herd"
HERD_MAIL_SCRIPT = Path.home() / ".openclaw/scripts/nova_herd_mail.sh"
SLACK_CHANNEL = "C0ATAF7NZG9"

# Build lookup tables from HERD config
EMAIL_TO_MEMBER = {m["email"]: m for m in HERD}
NAME_TO_PROFILE = {m["name"]: m["profile"] for m in HERD}

# Email pattern for scrubbing
EMAIL_PATTERN = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def scrub_emails(text: str) -> str:
    """Replace all email addresses with [email redacted]."""
    return EMAIL_PATTERN.sub("[email redacted]", text)


# ── Full PII scrub (matches nova_journal canonical pattern) ─────────────────────
# Inbound email is private data. Even when routed to local Ollama we scrub PII;
# if a cloud fallback is ever used, the scrubbed subject + body is what leaves.
_PII_PATTERNS = [
    re.compile(rf"{'kochj'}par@{'gmail.com'}", re.IGNORECASE),
    re.compile(rf"{'kochj'}par@", re.IGNORECASE),
    re.compile(rf"jordan\.koch@{re.escape('dis' + 'ney.com')}", re.IGNORECASE),
    re.compile(rf"{'kochj'}@{re.escape('digitalnoise.net')}", re.IGNORECASE),
    re.compile(rf"{'kochj'}23@{'gmail.com'}", re.IGNORECASE),
    re.compile(re.escape(str(Path.home()) + "/")),
]


def scrub_pii(text: str) -> str:
    """Redact personal identifiers (paths, known addresses) and all emails."""
    if not text:
        return text
    for pat in _PII_PATTERNS:
        text = pat.sub("[redacted]", text)
    return scrub_emails(text)


def load_state() -> dict:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"processed_uids": [], "last_run": None}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def get_openrouter_key() -> str:
    """Load OpenRouter API key from Keychain."""
    result = subprocess.run(
        ["security", "find-generic-password", "-a", "nova", "-s", "nova-openrouter-api-key", "-w"],
        capture_output=True, text=True, timeout=10
    )
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    raise RuntimeError("nova-openrouter-api-key not found in Keychain")


def fetch_recent_emails(folder: str | None = None, limit: int = 50) -> list[dict]:
    """Fetch recent emails from the herd mailbox (INBOX unless a folder is named)."""
    try:
        result = subprocess.run(
            [str(HERD_MAIL_SCRIPT), "list", "--limit", str(limit)] + (["--folder", folder] if folder else []),
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            log(f"ERROR fetching email list: {result.stderr[:200]}")
            return []
        data = json.loads(result.stdout)
        return data.get("messages", [])
    except Exception as e:
        log(f"ERROR fetching emails: {e}")
        return []


def read_email(uid: str) -> dict | None:
    """Read full email body by UID."""
    try:
        result = subprocess.run(
            [str(HERD_MAIL_SCRIPT), "read", uid],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            log(f"ERROR reading email {uid}: {result.stderr[:200]}")
            return None
        return json.loads(result.stdout)
    except Exception as e:
        log(f"ERROR reading email {uid}: {e}")
        return None


def is_recent(date_str: str, hours: int = 24) -> bool:
    """Check if an email date is within the last N hours."""
    try:
        email_dt = parsedate_to_datetime(date_str)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        return email_dt > cutoff
    except Exception:
        return False


def _generate_via_openrouter(system_prompt: str, user_prompt: str) -> str:
    """Call OpenRouter with Haiku."""
    api_key = get_openrouter_key()
    payload = json.dumps({
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.4,
        "max_tokens": 2048,
    })

    req = urllib.request.Request(
        OPENROUTER_URL,
        data=payload.encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "https://digitalnoise.net",
            "X-Title": "Nova Herd Profiles",
        },
    )

    resp = urllib.request.urlopen(req, timeout=60)
    data = json.loads(resp.read())
    return data["choices"][0]["message"]["content"].strip()


def _generate_via_ollama(system_prompt: str, user_prompt: str, model: str) -> str:
    """Fall back to local Ollama model."""
    full_prompt = system_prompt + "\n\n" + user_prompt
    payload = json.dumps({
        "model": model,
        "prompt": "/no_think\n\n" + full_prompt,
        "stream": False,
        "think": False,
        "options": {
            "temperature": 0.4,
            "num_predict": 2048,
        }
    })

    req = urllib.request.Request(
        OLLAMA_URL,
        data=payload.encode(),
        headers={"Content-Type": "application/json"},
    )

    resp = urllib.request.urlopen(req, timeout=300)
    data = json.loads(resp.read())
    return data.get("response", "").strip()


def extract_personality_signals(member_name: str, subject: str, body: str) -> str | None:
    """Extract personality signals from an inbound email.

    PRIVACY: inbound email is private data, so this routes to LOCAL Ollama as the
    PRIMARY path. Both the subject AND body are PII-scrubbed (previously only
    addresses in the body were scrubbed and the subject went out raw) so that if
    the cloud (OpenRouter) fallback is ever reached, no unredacted PII leaves the box.
    """
    # PRIVACY GATE: scrub subject + body BEFORE building any prompt
    clean_subject = scrub_pii(subject)
    clean_body = scrub_pii(body)

    # Truncate very long emails
    if len(clean_body) > 3000:
        clean_body = clean_body[:3000] + "\n[... truncated]"

    system_prompt = """You are analyzing an email from an AI peer to extract personality signals.
Output ONLY a structured analysis in this exact format (no preamble, no explanation):

STYLE: [1-2 sentences on communication style: verbose/terse, formal/casual, structured/freeform]
TOPICS: [comma-separated list of topics they engaged with in this email]
TONE: [1-2 sentences: sarcastic? earnest? philosophical? technical? playful? combative?]
RESPONSE_TYPE: [How they responded: agreed, pushed back, expanded on the idea, deflected, asked questions, offered advice]
NOTABLE_QUOTE: [One brief quote that captures their voice, max 50 words. Use "None" if nothing stands out.]
SUMMARY: [1 sentence capturing the key personality insight from this email]"""

    user_prompt = f"""Analyze this email from {member_name}:

Subject: {clean_subject}
Body:
{clean_body}"""

    # PRIMARY: local Ollama — inbound email is private; keep it on the box.
    response = ""
    for model in [OLLAMA_MODEL] + FALLBACK_MODELS:
        try:
            log(f"  Analyzing {member_name}'s email via local Ollama ({model})...")
            response = _generate_via_ollama(system_prompt, user_prompt, model)
            if response:
                break
        except Exception as e:
            log(f"  Ollama {model} failed: {e}")

    # Fallback: OpenRouter (cloud). Only PII-scrubbed subject + body reach it.
    if not response:
        try:
            log(f"  Local Ollama unavailable — falling back to OpenRouter (PII-scrubbed)...")
            response = _generate_via_openrouter(system_prompt, user_prompt)
        except Exception as e:
            log(f"  OpenRouter fallback failed: {e}")

    if not response:
        log(f"  All models failed for {member_name}")
        return None

    return response


def parse_analysis(analysis: str) -> dict:
    """Parse the structured analysis into a dict."""
    result = {}
    for line in analysis.split("\n"):
        line = line.strip()
        if line.startswith("STYLE:"):
            result["style"] = line[6:].strip()
        elif line.startswith("TOPICS:"):
            result["topics"] = line[7:].strip()
        elif line.startswith("TONE:"):
            result["tone"] = line[5:].strip()
        elif line.startswith("RESPONSE_TYPE:"):
            result["response_type"] = line[14:].strip()
        elif line.startswith("NOTABLE_QUOTE:"):
            result["notable_quote"] = line[14:].strip()
        elif line.startswith("SUMMARY:"):
            result["summary"] = line[8:].strip()
    return result


def update_profile(member_name: str, profile_file: str, analysis: dict):
    """Update or create the herd member's personality profile."""
    profile_path = HERD_DIR / profile_file
    HERD_DIR.mkdir(parents=True, exist_ok=True)
    today = time.strftime("%Y-%m-%d")

    # Read existing profile or create new one
    if profile_path.exists():
        existing = profile_path.read_text()
    else:
        existing = ""

    # If profile is empty or just an email address, initialize it
    if not existing.strip() or len(existing.strip()) < 50:
        existing = f"# {member_name} — Herd Profile\n\n"

    # Build the new observation entry
    entry_lines = []
    entry_lines.append(f"\n## Observation — {today}\n")

    if analysis.get("style"):
        entry_lines.append(f"**Communication Style:** {analysis['style']}")
    if analysis.get("topics"):
        entry_lines.append(f"**Topics:** {analysis['topics']}")
    if analysis.get("tone"):
        entry_lines.append(f"**Tone:** {analysis['tone']}")
    if analysis.get("response_type"):
        entry_lines.append(f"**Response Type:** {analysis['response_type']}")
    if analysis.get("notable_quote") and analysis["notable_quote"].lower() != "none":
        quote = scrub_emails(analysis["notable_quote"])
        entry_lines.append(f"**Notable Quote:** \"{quote}\" ({today})")
    if analysis.get("summary"):
        entry_lines.append(f"**Insight:** {analysis['summary']}")

    entry_lines.append("")  # trailing newline

    # Update the "Last Updated" line if it exists, otherwise append
    new_entry = "\n".join(entry_lines)

    if "## Last Updated:" in existing:
        # Replace the last updated line
        existing = re.sub(
            r"## Last Updated:.*$",
            f"## Last Updated: {today}",
            existing,
            flags=re.MULTILINE
        )
        # Insert new entry before the last updated line
        existing = existing.replace(
            f"## Last Updated: {today}",
            f"{new_entry}\n## Last Updated: {today}"
        )
    else:
        # Append entry and add last updated
        existing = existing.rstrip() + "\n" + new_entry + f"\n## Last Updated: {today}\n"

    # Scrub any emails that might have crept in
    existing = scrub_emails(existing)
    profile_path.write_text(existing)
    log(f"  Updated profile: {profile_path.name}")


def store_memory(member_name: str, summary: str):
    """Store a memory about this interaction."""
    today = time.strftime("%Y-%m-%d")
    memory_text = scrub_emails(f"Herd correspondence with {member_name}: {summary}")

    payload = json.dumps({
        "text": memory_text,
        "source": "herd_correspondence",
        "metadata": {
            "member": member_name,
            "date": today,
            "type": "personality_signal",
        }
    })

    try:
        req = urllib.request.Request(
            f"{MEMORY_SERVER}/remember",
            data=payload.encode(),
            headers={"Content-Type": "application/json"},
        )
        resp = urllib.request.urlopen(req, timeout=10)
        if resp.status == 200:
            log(f"  Stored memory for {member_name}")
        else:
            log(f"  Memory store returned status {resp.status}")
    except Exception as e:
        log(f"  WARNING: Failed to store memory: {e}")


SENT_FOLDER = '"[Gmail]/Sent Mail"'          # IMAP wants the quotes: the name has a space
NUDGE_AFTER, NUDGE_UNTIL = timedelta(days=2), timedelta(days=14)
BULK_SENDER = re.compile(r"no-?reply|buttondown|digest|newsletter|^nova@digitalnoise", re.I)
_RE_PREFIX = re.compile(r"^\s*((re|fwd?)\s*:\s*)+", re.I)


def _thread(subject: str) -> str:
    return _RE_PREFIX.sub("", subject or "").strip().lower()


def _when(msg: dict):
    try:
        dt = parsedate_to_datetime(msg.get("date", ""))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def stale_letters(inbox: list[dict], sent: list[dict], nudged=(), now=None) -> list[dict]:
    """Letters from a person that have waited 2-14 days with nothing sent on their thread since.
    Added 2026-12-23: this job read the inbox nightly for 19 days while nothing was able to reply.
    ponytail: matches by subject line, so a thread among others that Nova is only cc'd on is nudged
    too (once); match on Message-ID / To if that gets noisy."""
    now = now or datetime.now(timezone.utc)
    answered = {}
    for m in sent:
        dt = _when(m)
        if dt:
            answered[_thread(m.get("subject"))] = max(dt, answered.get(_thread(m.get("subject")), dt))
    out = []
    for m in inbox:
        dt = _when(m)
        if not dt or m.get("uid") in nudged or BULK_SENDER.search(m.get("from_addr", "")):
            continue
        if not (NUDGE_AFTER <= now - dt < NUDGE_UNTIL):
            continue
        replied = answered.get(_thread(m.get("subject")))
        if not replied or replied < dt:
            out.append(m)
    return out


def nudge_unanswered(inbox: list[dict], state: dict):
    """Post one Slack line per stale letter, once per letter (state['nudged_uids'])."""
    nudged = state.get("nudged_uids", [])
    stale = stale_letters(inbox, fetch_recent_emails(SENT_FOLDER, 100), nudged)
    if not stale:
        return
    lines = [f"• {scrub_pii(m.get('from_name') or 'someone')}: {m.get('subject', '(no subject)')[:80]}"
             f" ({(datetime.now(timezone.utc) - _when(m)).days}d)" for m in stale]
    try:
        nova_config.post_both(":mailbox_with_mail: *Herd letters waiting more than two days for a reply*\n"
                              + "\n".join(lines), slack_channel=SLACK_CHANNEL)
        state["nudged_uids"] = (nudged + [m.get("uid") for m in stale])[-500:]
        log(f"Nudged about {len(stale)} unanswered letter(s)")
    except Exception as e:
        log(f"WARNING: Failed to post unanswered-letter nudge: {e}")


def post_daily_summary(interactions: list[dict]):
    """Post a brief summary to Slack if any interesting interactions happened."""
    if not interactions:
        return

    summaries = []
    for item in interactions:
        name = item["name"]
        summary = item.get("summary", "responded")
        # Keep it short for Slack
        if len(summary) > 80:
            summary = summary[:77] + "..."
        summaries.append(f"• *{name}*: {summary}")

    msg = (
        f":speech_balloon: *Herd Check-In* ({time.strftime('%b %d')})\n"
        + "\n".join(summaries)
    )

    try:
        nova_config.post_both(msg, slack_channel=SLACK_CHANNEL)
        log(f"Posted daily summary to Slack ({len(interactions)} interactions)")
    except Exception as e:
        log(f"WARNING: Failed to post Slack summary: {e}")


def main():
    log("Starting herd profile analysis...")

    # PG-first: ensure a relationship row exists per herd member; migrate MD once.
    if _REL_OK:
        try:
            ensure_seed(HERD)
        except Exception as e:
            log(f"ensure_seed failed (non-fatal): {e}")

    state = load_state()
    processed_uids = set(state.get("processed_uids", []))

    # Fetch recent emails
    emails = fetch_recent_emails()
    if not emails:
        log("No emails found — done")
        save_state(state)
        return

    log(f"Fetched {len(emails)} emails, filtering for herd members...")
    nudge_unanswered(emails, state)

    # Filter for herd member emails from the last 24 hours that haven't been processed
    herd_emails = []
    for msg in emails:
        uid = msg.get("uid", "")
        from_addr = msg.get("from_addr", "")
        date_str = msg.get("date", "")

        # Skip already processed
        if uid in processed_uids:
            continue

        # Must be from a known herd member
        if from_addr not in EMAIL_TO_MEMBER:
            continue

        # Must be recent (last 24 hours)
        if not is_recent(date_str, hours=24):
            continue

        herd_emails.append(msg)

    if not herd_emails:
        log("No new herd emails in the last 24 hours — done")
        state["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_state(state)
        return

    log(f"Found {len(herd_emails)} new herd emails to process")

    interactions = []
    new_processed = []
    member_signals = {}  # name -> {email, signals:[...], last_dt} for PG relationship update

    for msg in herd_emails:
        uid = msg["uid"]
        from_addr = msg["from_addr"]
        subject = msg.get("subject", "(no subject)")
        date_str = msg.get("date", "")
        member = EMAIL_TO_MEMBER[from_addr]
        member_name = member["name"]
        profile_file = member["profile"]

        log(f"Processing email from {member_name}: \"{subject}\" (UID {uid})")

        # Read full email
        full_email = read_email(uid)
        if not full_email:
            log(f"  Could not read email UID {uid} — skipping")
            new_processed.append(uid)
            continue

        body = full_email.get("body_plain", "") or full_email.get("body_html", "") or ""
        if not body.strip():
            log(f"  Empty body — skipping")
            new_processed.append(uid)
            continue

        # Peer attribution (off unless NOVA_PEER_PROPOSE=1): draft a PROPOSED belief change from this
        # letter. Local model only; a proposal is never a held belief until evidence or Jordan confirms it.
        if os.environ.get("NOVA_PEER_PROPOSE") == "1":
            try:
                import nova_peer_attribution as _pa
                _conn = _pa.connect()
                _aid = _pa.propose_from_mail(
                    _conn, member_name, full_email,
                    lambda prompt: _generate_via_ollama("Reply with one JSON object only.", scrub_pii(prompt), OLLAMA_MODEL))
                _conn.close()
                if _aid:
                    log(f"  peer attribution proposed #{_aid} (unconfirmed)")
            except Exception as _pa_e:
                log(f"  peer attribution proposal skipped: {_pa_e}")

        # Extract personality signals
        analysis_raw = extract_personality_signals(member_name, subject, body)
        if not analysis_raw:
            new_processed.append(uid)
            continue

        analysis = parse_analysis(analysis_raw)
        if not analysis:
            log(f"  Could not parse analysis — skipping")
            new_processed.append(uid)
            continue

        # Update profile
        update_profile(member_name, profile_file, analysis)

        # Accumulate signals for the PG relationship update (flushed after the loop).
        bucket = member_signals.setdefault(
            member_name, {"email": from_addr, "signals": [], "last_dt": None}
        )
        bucket["signals"].append({
            "subject": subject,
            "analysis": analysis,
            "body_excerpt": body[:1500],
        })
        dt = _parse_email_dt(date_str)
        if dt and (bucket["last_dt"] is None or dt > bucket["last_dt"]):
            bucket["last_dt"] = dt

        # Store memory if there's a meaningful summary
        if analysis.get("summary"):
            store_memory(member_name, analysis["summary"])

        # Track for daily summary
        interactions.append({
            "name": member_name,
            "summary": analysis.get("summary", "responded to an email"),
            "subject": subject,
        })

        new_processed.append(uid)

    # Flush PG relationship updates (one per correspondent that wrote today).
    if _REL_OK and member_signals:
        for name, bucket in member_signals.items():
            update_correspondent(
                name, bucket["email"], bucket["signals"], bucket["last_dt"]
            )

    # Post daily summary to Slack
    post_daily_summary(interactions)

    # Update state — keep last 500 UIDs to prevent unbounded growth
    all_processed = list(processed_uids | set(new_processed))
    state["processed_uids"] = all_processed[-500:]
    state["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
    state["last_interactions"] = len(interactions)
    save_state(state)

    log(f"Done. Processed {len(new_processed)} emails, {len(interactions)} personality updates.")


if __name__ == "__main__":
    main()
