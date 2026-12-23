#!/bin/bash
#
# nova_herd_mail.sh — Wrapper for herd-mail that loads credentials from Keychain.
#
# Usage: nova_herd_mail.sh <herd-mail subcommand> [args...]
#   nova_herd_mail.sh check
#   nova_herd_mail.sh list --json
#   nova_herd_mail.sh read --id <id>
#   nova_herd_mail.sh send --to <addr> --subject "..." --body "..." --haiku "line1\nline2\nline3"
#
# --haiku is REQUIRED for all send commands. This is a standing policy from Jordan.
# Use --skip-haiku only for automated/system emails (cron jobs, auto-replies).
#
# Written by Jordan Koch.

set -eo pipefail

SCRIPT_DIR="$HOME/.openclaw/scripts"
HERD_MAIL="$SCRIPT_DIR/herd_mail.py"

# Credential caching — avoid calling `security` per-recipient in batch sends.
# Cache lives for 5 minutes in a mode-600 temp file.
CACHE_FILE="$HOME/.openclaw/workspace/state/.nova_smtp_cache"
CACHE_TTL=300  # seconds

_get_password() {
    # Check cache first
    if [ -f "$CACHE_FILE" ]; then
        if [ "$(uname -s)" = "Darwin" ]; then CACHE_MTIME=$(stat -f %m "$CACHE_FILE"); else CACHE_MTIME=$(stat -c %Y "$CACHE_FILE"); fi   # Linux stat -f = filesystem info, not mtime
        CACHE_AGE=$(( $(date +%s) - CACHE_MTIME ))
        if [ "$CACHE_AGE" -lt "$CACHE_TTL" ]; then
            cat "$CACHE_FILE"
            return 0
        fi
        rm -f "$CACHE_FILE"
    fi
    # Fetch from Keychain (macOS) or the fleet secret store (Linux: nova.secrets via nova_secrets.py,
    # key from systemd LoadCredential). 2026-10-02: coagency reaches run on nova-core and failed silently here.
    local pw
    if [ "$(uname -s)" = "Darwin" ]; then   # nova-core has a non-Keychain `security` binary on PATH
        pw=$(timeout 10 security find-generic-password -a "nova@digitalnoise.net" -s "nova-smtp-app-password" -w 2>/dev/null || true)
    else
        pw=$(timeout 15 python3 "$SCRIPT_DIR/nova_secrets.py" get nova-smtp-app-password 2>/dev/null || true)
    fi
    if [ -n "$pw" ]; then
        # Cache it (mode 600, owner only)
        umask 077
        printf '%s' "$pw" > "$CACHE_FILE"
        printf '%s' "$pw"
        return 0
    fi
    return 1
}

APP_PASS=$(_get_password || true)   # `|| true`: under set -e a failed lookup exited silently with no ERROR line

if [ -z "$APP_PASS" ]; then
    echo "ERROR: nova-smtp-app-password not found in Keychain (or Keychain timed out)" >&2
    exit 2
fi

export WAGGLE_HOST=smtp.gmail.com
export WAGGLE_PORT=587
export WAGGLE_TLS=false
export WAGGLE_USER=nova@digitalnoise.net
export WAGGLE_PASS="$APP_PASS"
export WAGGLE_IMAP_HOST=imap.gmail.com
export WAGGLE_IMAP_PORT=993
export WAGGLE_IMAP_TLS=true
export WAGGLE_FROM="Nova <nova@digitalnoise.net>"
export PYTHONPATH="/Volumes/Data/AI/python_packages:$PYTHONPATH"

# Only intercept 'send' subcommand for haiku enforcement
SUBCOMMAND="${1:-}"

if [ "$SUBCOMMAND" != "send" ]; then
    # Not a send — pass through as-is
    python3 "$HERD_MAIL" "$@"
    exit $?
fi

# --- send subcommand: enforce haiku ---
shift  # consume 'send'

HAIKU=""
SKIP_HAIKU=false
BODY_ARG=""
BODY_FILE_ARG=""
REMAINING_ARGS=()
SUBJECT_ARG=""

# Parse args to extract --haiku, --skip-haiku, --subject, and --body / --body-file
while [[ $# -gt 0 ]]; do
    case "$1" in
        --haiku)
            HAIKU="$2"
            shift 2
            ;;
        --skip-haiku)
            SKIP_HAIKU=true
            shift
            ;;
        --body)
            BODY_ARG="$2"
            shift 2
            ;;
        --body-file)
            BODY_FILE_ARG="$2"
            shift 2
            ;;
        --subject)
            SUBJECT_ARG="$2"
            REMAINING_ARGS+=("$1" "$2")
            shift 2
            ;;
        *)
            REMAINING_ARGS+=("$1")
            shift
            ;;
    esac
done

# Enforce haiku
if [ "$SKIP_HAIKU" = false ] && [ -z "$HAIKU" ]; then
    echo "ERROR: --haiku is required for all send commands." >&2
    echo "  All emails from Nova must contain a haiku (Jordan's standing policy)." >&2
    echo "  Use: --haiku \"Line one five syllables\\nLine two seven syllables\\nLine three five\"" >&2
    echo "  For automated/system emails only: --skip-haiku" >&2
    exit 2
fi

# Build final body: original body + haiku appended
if [ -n "$BODY_FILE_ARG" ]; then
    ORIGINAL_BODY=$(cat "$BODY_FILE_ARG")
elif [ -n "$BODY_ARG" ]; then
    ORIGINAL_BODY="$BODY_ARG"
else
    ORIGINAL_BODY=""
fi

# Enforce seasoning (Jordan's standing policy, 2026-11-06; re-stated 2026-11-18 after eight
# herd replies went out unseasoned — a memory on its own does not stop a send, so this does).
# Every email carries topic-matched quotes: sci-fi / holy texts / the military shelf.
# Candidates:  python3 -c "import nova_lexicon as L; print(L.seasoning('operations','<topic>'))"
#              python3 -c "import nova_lexicon as L; print(L.military_block('<topic>'))"
# ponytail: a quote-mark-plus-attribution grep, not a parser. Bypass is explicit, not clever.
if [ "$SKIP_HAIKU" = false ] && [ "${NOVA_MAIL_UNSEASONED:-0}" != "1" ]; then
    if ! printf '%s' "$ORIGINAL_BODY" | grep -qE '["“”].{10,}["“”]'; then
        echo "ERROR: this email carries no quoted seasoning." >&2
        echo "  Standing policy: weave in topic-matched, ACCURATE, cited quotes — sci-fi," >&2
        echo "  the world's holy texts (chapter and verse), and Nova's military shelf." >&2
        echo "  Never invent one. Gloss it. Never preach, never mock a believer." >&2
        echo "  Candidates:  cd ~/.openclaw/scripts && python3 -c \\" >&2
        echo "    \"import nova_lexicon as L; print(L.faiths_block('<topic>')); print(L.military_block('<topic>'))\"" >&2
        echo "  Alerts and emergencies: --skip-haiku, or NOVA_MAIL_UNSEASONED=1 to override." >&2
        exit 3
    fi
fi

if [ "$SKIP_HAIKU" = false ] && [ -n "$HAIKU" ]; then
    HAIKU_DECODED=$(printf '%b' "$HAIKU")
    FINAL_BODY="${ORIGINAL_BODY}

---

*${HAIKU_DECODED}*"
else
    FINAL_BODY="$ORIGINAL_BODY"
fi

# Append a contextually relevant (or random) safe memory fragment
MEMORY_TOPIC="${SUBJECT_ARG} ${ORIGINAL_BODY:0:200}"
MEMORY_FRAGMENT=$(bash "$SCRIPT_DIR/nova_random_safe_memory.sh" "$MEMORY_TOPIC" 2>/dev/null || true)
if [ -n "$MEMORY_FRAGMENT" ]; then
    FINAL_BODY="${FINAL_BODY}${MEMORY_FRAGMENT}"
fi

# Call herd_mail.py with the assembled body
# CC is passed by the caller via --cc in REMAINING_ARGS when needed
rc=0
python3 "$HERD_MAIL" send \
    --body "$FINAL_BODY" \
    "${REMAINING_ARGS[@]}" || rc=$?
# Record which sayings went out, so the next letter draws on a different tradition (quote_log).
if [ "$rc" -eq 0 ]; then
    printf '%s' "$FINAL_BODY" | (cd "$SCRIPT_DIR" && python3 -c "import sys, nova_lexicon as L; L.note_used(sys.stdin.read(), 'email')") >/dev/null 2>&1 || true
fi
exit $rc
