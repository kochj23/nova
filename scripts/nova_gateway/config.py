"""
nova_gateway.config — All constants, URLs, channel IDs, context limits, privacy blocklist,
keychain helpers, and token loading.

Written by Jordan Koch.
"""

import os
import re
import subprocess
from pathlib import Path


# ── Version ──────────────────────────────────────────────────────────────────
VERSION = "2.4.0"

# ── URLs & Endpoints ─────────────────────────────────────────────────────────
PG_DSN       = "postgresql://kochj@pg-primary.digitalnoise.net:5432/nova_ops"
# 2026-10-21 (queue #3575): ordered STATIC fallback list, used when the PG ranking (nova_llm_ping) / nova_lb
# are unavailable. The single static .86 URL was a SPOF: its 2026-10-13 kernel reboot failed the health probe,
# and that one result marked the whole 'ollama' backend down. Now the backend is healthy if ANY of these answers.
# Override: env NOVA_OLLAMA_URLS (comma list) or service_config gateway.backends.ollama_urls (+ POST /reload).
OLLAMA_URLS  = [u.strip() for u in os.environ.get(
    "NOVA_OLLAMA_URLS",
    "http://192.168.1.6:11434,http://192.168.1.77:11434,http://192.168.1.7:11434,"
    "http://192.168.1.252:11434,http://192.168.1.5:11434,http://192.168.1.86:11434",
).split(",") if u.strip()]
OLLAMA_URL   = OLLAMA_URLS[0]
# 2026-12-04 one front door: chat goes to nova_inference_router (intent 'chat') on .2/.86/.10, tried in order (a router
# that is DOWN -> the next; a live router that answers an error -> the chain moves on). The direct-Ollama path above is
# only the degraded emergency fallback for when every router instance is down. Override: env NOVA_ROUTER_URLS.
ROUTER_URLS  = [u.strip().rstrip("/") for u in os.environ.get(
    "NOVA_ROUTER_URLS", "http://192.168.1.2:37475,http://192.168.1.86:37475,http://192.168.1.10:37475",
).split(",") if u.strip()]
ROUTER_CHAT_INTENT = os.environ.get("NOVA_ROUTER_CHAT_INTENT", "chat")
MLX_URL      = "http://192.168.1.6:5050"
LLAMACPP_URL = "http://192.168.1.6:11435"
OPENROUTER   = "https://openrouter.ai/api/v1"
SIGNAL_URL      = "http://192.168.1.6:8080"   # HTTP for send — LAN so nova-core's gateway can reach the .6-resident signal-cli daemon too
SIGNAL_TCP_HOST = "192.168.1.6"
SIGNAL_TCP_PORT = 7583                      # TCP for streaming receive

# ── Paths ────────────────────────────────────────────────────────────────────
SCRIPTS_DIR  = Path.home() / ".openclaw/scripts"
LOG_DIR      = Path.home() / ".openclaw/logs"
STATE_DIR    = Path.home() / ".openclaw/workspace/state"

# Set NOVA_GW_STANDBY=1 on any non-primary gateway copy (e.g. a warm-standby
# instance during Wave 3 cutover) so it never dual-connects live message
# channels alongside the real primary — Discord's Gateway delivers each event
# to EVERY open session on a bot token (no de-dup like Slack Socket Mode has),
# so two live copies means duplicate replies. Standby mode still runs the
# health server + ModelRouter (useful as an inference-routing node).
GW_STANDBY = os.environ.get("NOVA_GW_STANDBY", "0") == "1"

# ── Signal numbers ───────────────────────────────────────────────────────────
NOVA_SIGNAL  = "+1" + "3233645436"
JORDAN_SIGNAL = "+1" + "8187310893"

# ── Token limits per agent ───────────────────────────────────────────────────
CONTEXT_LIMITS = {
    "chat":     8192,
    "research": 65536,
    "home":     16384,
    "main":     32768,
}

# Reserve this many tokens for the response
RESPONSE_RESERVE = 2048
# When context exceeds limit - reserve, summarize oldest turns
COMPACTION_THRESHOLD = 0.85

# ── Channel → agent routing ──────────────────────────────────────────────────
CHANNEL_AGENT = {
    "discord": "chat",
    "slack":   "chat",
    "signal":  "chat",
}

# ── Slack channels ───────────────────────────────────────────────────────────
SLACK_NOTIFY_CHANNEL = "C0ATAF7NZG9"  # #nova-notifications
SLACK_CHAT_CHANNEL   = "C0AMNQ5GX70"  # #nova-chat
SLACK_CLAUDE_CHANNEL = "C0B3RSRR0DD"  # #nova-claude (Claude Code <-> Nova)
JORDAN_DM_CHANNEL    = "D0AMPB3F4T0"  # Jordan DM

# ── Discord ──────────────────────────────────────────────────────────────────
DISCORD_GUILD_ID     = 1496985100657623210
DISCORD_CHAT_CHANNEL = 1496990647062761483   # #nova-chat
DISCORD_NOTIF_CHANNEL = 1496990332250886246  # #nova-notifications

# ── Degraded mode (startup grace period) ─────────────────────────────────────
STARTUP_GRACE = 30  # seconds — during this window, respond without memory/tools

# ── Privacy policy enforcement (hard blocklist — NEVER goes to cloud) ────────
PRIVACY_BLOCKLIST = [
    # Personal identifiers
    r"jordan|koch|kochj|amy|mccain",
    # Home network
    r"192\.168\.|10\.0\.|unifi|synology|nas",
    # Financial
    r"bank|credit card|amex|account number|ssn|salary",
    # Work
    r"work_internal|dtoc|enterprise tech",
    # Health
    r"healthkit|medical|diagnosis|prescription",
    # Credentials
    r"password|token|api.key|secret|keychain",
]

# ── Memory injection timeout ─────────────────────────────────────────────────
MEMORY_TIMEOUT = 5.0

# ── Agent fault isolation ────────────────────────────────────────────────────
CRASH_WINDOW = 300  # 5 minutes
CRASH_THRESHOLD = 3  # 3 crashes in window → disable
DISABLE_DURATION = 300  # disable for 5 minutes

# ── Claude Code bridge ───────────────────────────────────────────────────────
CLAUDE_BRIDGE_SESSION = "claude-bridge-persistent"


def is_private_content(messages: list) -> bool:
    """Hard check: does any message contain blocklisted content?
    This runs BEFORE the intent router and overrides it — if content matches
    any pattern, it NEVER goes to OpenRouter regardless of routing decisions.
    """
    text = " ".join(m.get("content", "") for m in messages).lower()
    return any(re.search(p, text) for p in PRIVACY_BLOCKLIST)


# ── Keychain helpers ─────────────────────────────────────────────────────────

def keychain(service: str, account: str = "nova") -> str:
    # Portable resolution for the fleet (#502). Order:
    #   1. macOS Keychain  — Mac Studio .6 (source of truth today)
    #   2. fleet pgcrypto store (nova_secrets) — the Linux cluster nodes read here
    #   3. env NOVA_<SERVICE> — last resort (mirrors nova_config)
    # Backward-compatible: .6 still reads the Keychain first.
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-a", account, "-s", service, "-w"],
            capture_output=True, text=True,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    try:
        import nova_secrets
        return nova_secrets.get_secret(service)
    except (Exception, SystemExit):
        # SystemExit: nova_secrets sys.exit()s when NOVA_SECRET_KEY is absent — a keyless
        # node must fall through to env, not crash the gateway. (except Exception misses it.)
        pass
    return os.environ.get(service.replace("-", "_").upper(), "")


def load_tokens() -> dict:
    return {
        "slack_bot":    keychain("nova-slack-bot-token"),
        "slack_app":    keychain("nova-slack-app-token"),
        "discord":      keychain("nova-discord-token"),
        "openrouter":   keychain("nova-openrouter-api-key"),
    }
