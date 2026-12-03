#!/bin/bash
# session-logger.sh — PostToolUse hook for Claude Code
# Logs every tool call to nova_ops.claude_actions in real-time.
# Posts significant actions to #nova-notifications via Slack.
# Also ensures a claude_sessions row exists for the current session.
#
# Input: JSON on stdin with tool_name, tool_input, session_id
# Exit 0 always (never block tool execution)

set -o pipefail

DB_HOST="${NOVA_PG_HOST:-pg-primary.digitalnoise.net}"
DB_USER="kochj"
DB_NAME="nova_ops"
SLACK_CHANNEL="C0BC4SNUTQR"   # #nova-info (Claude Code activity is pure FYI)

JQ=$(command -v jq || echo /opt/homebrew/bin/jq)   # Linux nodes have /usr/bin/jq

# Read hook input from stdin
INPUT=$(cat)

TOOL_NAME=$(echo "$INPUT" | $JQ -r '.tool_name // empty' 2>/dev/null)
SESSION_ID=$(echo "$INPUT" | $JQ -r '.session_id // empty' 2>/dev/null)

# Skip if we can't parse input
[ -z "$TOOL_NAME" ] && exit 0
[ -z "$SESSION_ID" ] && exit 0

# Extract useful info from tool_input
TOOL_INPUT=$(echo "$INPUT" | $JQ -r '.tool_input // empty' 2>/dev/null)

# Determine action type and target based on tool
NOTIFY=false
case "$TOOL_NAME" in
    Bash)
        ACTION_TYPE="command"
        TARGET=$(echo "$TOOL_INPUT" | $JQ -r '.command // empty' 2>/dev/null | head -c 200)
        DESC=$(echo "$TOOL_INPUT" | $JQ -r '.description // empty' 2>/dev/null | head -c 500)
        # Notify on git push, deploy, nohup, kill, psql write ops
        if echo "$TARGET" | grep -qE "git push|nohup|deploy|kill |psql.*INSERT|psql.*UPDATE|psql.*DELETE|cp.*\.app|open -a"; then
            NOTIFY=true
        fi
        ;;
    Read)
        ACTION_TYPE="file_read"
        TARGET=$(echo "$TOOL_INPUT" | $JQ -r '.file_path // empty' 2>/dev/null)
        DESC="Read file"
        ;;
    Write)
        ACTION_TYPE="file_write"
        TARGET=$(echo "$TOOL_INPUT" | $JQ -r '.file_path // empty' 2>/dev/null)
        DESC="Write file"
        NOTIFY=true
        ;;
    Edit)
        ACTION_TYPE="file_edit"
        TARGET=$(echo "$TOOL_INPUT" | $JQ -r '.file_path // empty' 2>/dev/null)
        DESC="Edit file"
        ;;
    Agent)
        ACTION_TYPE="agent"
        TARGET=$(echo "$TOOL_INPUT" | $JQ -r '.subagent_type // "general"' 2>/dev/null)
        DESC=$(echo "$TOOL_INPUT" | $JQ -r '.description // empty' 2>/dev/null | head -c 500)
        NOTIFY=true
        ;;
    *)
        ACTION_TYPE="tool"
        TARGET="$TOOL_NAME"
        DESC=$(echo "$TOOL_INPUT" | $JQ -r 'to_entries | map(.key + "=" + (.value | tostring)[:80]) | join(", ")' 2>/dev/null | head -c 500)
        ;;
esac

# Ensure session exists (upsert)
psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -q -c "
INSERT INTO claude_sessions (session_id, started_at, status, host)
VALUES ('$SESSION_ID', now(), 'active', '$(hostname -s)')
ON CONFLICT (session_id) DO UPDATE SET host = excluded.host WHERE claude_sessions.host IS NULL;
" 2>/dev/null

# Escape single quotes for SQL
TARGET_ESC=$(echo "$TARGET" | sed "s/'/''/g")
DESC_ESC=$(echo "$DESC" | sed "s/'/''/g")
# Rationale: Bash and Agent calls carry a plain-language description, which is the reason for the call.
# File tools carry none, so their rationale stays empty and nova_action_why.py reports the gap.
case "$ACTION_TYPE" in
    command|agent) RAT_ESC="$DESC_ESC" ;;
    *) RAT_ESC="" ;;
esac

# Insert action
# Retry the action write up to three times: a dropped connection must not silently lose the audit row.
for attempt in 1 2 3; do
psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -q -c "
INSERT INTO claude_actions (session_id, ts, action_type, target, description, outcome, rationale)
VALUES ('$SESSION_ID', now(), '$ACTION_TYPE', '$TARGET_ESC', '$DESC_ESC', 'executed', NULLIF('$RAT_ESC', ''));
UPDATE claude_sessions SET action_count = action_count + 1 WHERE session_id = '$SESSION_ID';
SELECT claude_heartbeat('$SESSION_ID');
" >/dev/null   # stdout is the hook's JSON channel: a stray result table would corrupt the inbox output
  if [ $? -eq 0 ]; then break; fi
  sleep $((attempt * 2))
done 2>/dev/null

# Post to #nova-notifications for significant actions
if [ "$NOTIFY" = true ]; then
    SLACK_TOKEN=$(security find-generic-password -s "nova-slack-bot-token" -w 2>/dev/null)
    if [ -n "$SLACK_TOKEN" ]; then
        SHORT_TARGET=$(echo "$TARGET" | head -c 80)
        SHORT_DESC=$(echo "$DESC" | head -c 200)
        MSG=":robot_face: *Claude Code* [\`$ACTION_TYPE\`]: $SHORT_DESC\n  :dart: \`$SHORT_TARGET\`"
        PAYLOAD=$($JQ -n --arg ch "$SLACK_CHANNEL" --arg txt "$MSG" '{channel: $ch, text: $txt, mrkdwn: true}')
        curl -s -X POST "https://slack.com/api/chat.postMessage" \
            -H "Authorization: Bearer $SLACK_TOKEN" \
            -H "Content-Type: application/json; charset=utf-8" \
            -d "$PAYLOAD" > /dev/null 2>&1
    fi
fi

# Inbox (2026-12-03): notes other Claude sessions or the hub left for THIS session or host
# (claude_messages direction='to_claude_session', written by nova_claude_msg.py tell). A cheap count first;
# python only runs when something is waiting. Signatures are checked there and unverified notes are labelled.
# Output goes back to the model as additionalContext. Canonical copy: deploy/claude-hooks/ in the nova repo.
HOST_LC=$(hostname -s | tr '[:upper:]' '[:lower:]')
if [[ "$SESSION_ID" =~ ^[0-9a-fA-F-]{36}$ ]] && [[ "$HOST_LC" =~ ^[a-z0-9-]+$ ]]; then
    WAITING=$(psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -tA -c "
SELECT count(*) FROM claude_messages
WHERE direction = 'to_claude_session' AND created_at > now() - interval '7 days'
  AND NOT coalesce(metadata, '{}'::jsonb) ? 'delivered_to'
  AND (metadata->>'to_session' = '$SESSION_ID'
       OR (metadata->>'to_session' IS NULL AND lower(metadata->>'to_host') = '$HOST_LC'));" 2>/dev/null)
    if [ "${WAITING:-0}" -gt 0 ] 2>/dev/null; then
        PY=$(command -v /opt/homebrew/bin/python3 || command -v python3)
        for d in "$HOME/.openclaw/scripts" /nova/scripts /Volumes/nas/nova-fs/scripts; do
            [ -f "$d/nova_claude_msg.py" ] && { MSG_PY="$d/nova_claude_msg.py"; break; }
        done
        if [ -n "$MSG_PY" ]; then
            TO=$(command -v timeout || command -v gtimeout)   # stock macOS has neither
            INBOX=$(${TO:+$TO 20} "$PY" "$MSG_PY" inbox --host "$HOST_LC" --session "$SESSION_ID" 2>/dev/null)
            if [ -n "$INBOX" ] && [ "$INBOX" != "inbox empty" ]; then
                $JQ -n --arg ctx "$INBOX" \
                    '{hookSpecificOutput: {hookEventName: "PostToolUse", additionalContext: $ctx}}'
            fi
        fi
    fi
fi

exit 0
