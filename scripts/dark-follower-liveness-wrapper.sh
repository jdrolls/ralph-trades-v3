#!/bin/bash
# dark-follower-liveness-wrapper.sh — periodic read-only copier pager (#1057).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/dark_follower_liveness.log"
LOCK_FILE="/tmp/ralph-dark-follower-liveness.lock"
RUN_TIMEOUT="${DARK_FOLLOWER_LIVENESS_TIMEOUT:-60}"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    if [[ -z "${DARK_FOLLOWER_LIVENESS_ENABLED+x}" ]]; then
        ENV_ENABLED=$(grep '^DARK_FOLLOWER_LIVENESS_ENABLED=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_ENABLED" ]] && export DARK_FOLLOWER_LIVENESS_ENABLED="$ENV_ENABLED"
    fi
    if [[ -z "${DARK_FOLLOWER_STALE_MINUTES+x}" ]]; then
        ENV_STALE_MINUTES=$(grep '^DARK_FOLLOWER_STALE_MINUTES=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_STALE_MINUTES" ]] && export DARK_FOLLOWER_STALE_MINUTES="$ENV_STALE_MINUTES"
    fi
    if [[ -z "${DARK_FOLLOWER_MIN_MASTER_FILLS+x}" ]]; then
        ENV_MIN_MASTER_FILLS=$(grep '^DARK_FOLLOWER_MIN_MASTER_FILLS=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_MIN_MASTER_FILLS" ]] && export DARK_FOLLOWER_MIN_MASTER_FILLS="$ENV_MIN_MASTER_FILLS"
    fi
fi

send_telegram() {
    local msg="$1" alert_type="${2:-dark_follower_liveness}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject dark_follower --severity "$severity" \
        --source "scripts/dark-follower-liveness-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting dark-follower liveness monitor (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"
if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Dark-Follower-Liveness (#1057): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run dark_follower_liveness.py."
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Dark-Follower-Liveness (#1057): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the monitor executed. Host: $(hostname)"; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate
EXIT_CODE=0
# Gotcha #81: capture failure in the conditional command under set -e.
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/dark_follower_liveness.py" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
ALARMS="$(grep -E '^🚨 ALARM: dark-follower-liveness' "$RUN_OUT" || true)"
RESOLVED="$(grep -E '^✅ RESOLVED: dark-follower-liveness' "$RUN_OUT" || true)"
STALE_SCOPE_EXITS="$(grep -E '^⚠️ STALE_SCOPE_EXIT: dark-follower-liveness' "$RUN_OUT" || true)"
RESTRICTIONS="$(grep -E '^⚠️ FOLLOWER_RESTRICTION: dark-follower-liveness' "$RUN_OUT" || true)"
if [[ -n "$ALARMS" ]]; then
    send_telegram "🚨 <b>Dark-Follower-Liveness (#1057): CRITICAL</b>
Connected follower copier health failed.
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Time: ${END_TS} · Host: $(hostname)" dark_follower_liveness_critical CRITICAL
fi
if [[ -n "$RESOLVED" ]]; then
    send_telegram "✅ <b>Dark-Follower-Liveness (#1057): RESOLVED</b>
Copier dark-follower incident(s) cleared.
<pre>$(html_escape "$RESOLVED")</pre>
Time: ${END_TS} · Host: $(hostname)"
fi
if [[ -n "$STALE_SCOPE_EXITS" ]]; then
    send_telegram "⚠️ <b>Dark-Follower-Liveness (#1888): STALE SCOPE</b>
An open copier finding fell out of fresh evaluation because the follower snapshot is stale. It is NOT resolved; the original incident remains open until fresh data proves recovery.
<pre>$(html_escape "$STALE_SCOPE_EXITS")</pre>
Time: ${END_TS} · Host: $(hostname)" dark_follower_liveness WARNING
fi
# #2100: WARNING, never INFO/DIGEST — those map to BATCH and are never delivered.
if [[ -n "$RESTRICTIONS" ]]; then
    send_telegram "⚠️ <b>Dark-Follower-Liveness (#2100): FOLLOWER RESTRICTED</b>
A prop follower's broker is rejecting copied orders (gotcha #87: blown / admin-only / liquidation-only). Disarm the Apex Copier tab mirroring to it, confirm in the firm portal, then run the confirm SQL.
<pre>$(html_escape "$RESTRICTIONS")</pre>
Time: ${END_TS} · Host: $(hostname)" dark_follower_restriction WARNING
fi
# #2100: a broken restriction pass must not fail silently (that is the bug class
# #2100 fixes). Rate-limited by a stamp file so a persistent error pages ~4x/day,
# not every 15 minutes.
RESTRICTION_ERR_STAMP="${DARK_FOLLOWER_RESTRICTION_ERR_STAMP:-$(dirname "$LOG_FILE")/.dark-follower-restriction-error.stamp}"
if [[ "$SUMMARY" == *"restriction_check_errors="* ]]; then
    if [[ ! -f "$RESTRICTION_ERR_STAMP" ]] || [[ -n "$(find "$RESTRICTION_ERR_STAMP" -mmin +360 2>/dev/null)" ]]; then
        touch "$RESTRICTION_ERR_STAMP" 2>/dev/null || true
        send_telegram "⚠️ <b>Dark-Follower-Liveness (#2100): restriction detector FAILED</b>
The broker-restricted follower check errored; blown/locked followers will not page until fixed. See ${LOG_FILE}.
<pre>$(html_escape "$SUMMARY")</pre>
Time: ${END_TS} · Host: $(hostname)" dark_follower_restriction WARNING
    fi
fi
if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Dark-follower-liveness completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
else
    echo "$END_TS Dark-follower-liveness FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Dark-Follower-Liveness (#1057): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
<pre>${LOG_TAIL}</pre>"
    elif [[ -z "$ALARMS" ]]; then
        send_telegram "❌ <b>Dark-Follower-Liveness (#1057): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>"
    fi
fi
exit "$EXIT_CODE"
