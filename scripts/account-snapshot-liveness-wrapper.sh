#!/bin/bash
# account-snapshot-liveness-wrapper.sh — periodic pager for issue #1055.
#
# A dark-but-flat funded follower can stop posting NT snapshots without producing
# a copy-trade divergence. This wrapper runs the read-only, page-only monitor on
# a tight cadence; it never changes a trading account or execution state.
#
# The Python producer always writes `SUMMARY: accounts_checked=.. findings=..
# ok=.. errors=..`; this consumer pages on the exact account-snapshot-liveness
# ALARM/RESOLVED lines. A finding exits 0, so the ALARM grep is the page trigger.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/account_snapshot_liveness.log"
LOCK_FILE="/tmp/ralph-account-snapshot-liveness.lock"
# One bounded fleet SELECT should complete quickly. Override the 60-second
# wall-clock cap with ACCOUNT_SNAPSHOT_LIVENESS_TIMEOUT for diagnosed slow hosts.
RUN_TIMEOUT="${ACCOUNT_SNAPSHOT_LIVENESS_TIMEOUT:-60}"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    # Shell environment wins; otherwise make the two monitor controls from .env
    # visible to Python, which consumes them directly (no duplicate CLI defaults).
    if [[ -z "${ACCOUNT_SNAPSHOT_LIVENESS_ENABLED+x}" ]]; then
        ENV_ENABLED=$(grep '^ACCOUNT_SNAPSHOT_LIVENESS_ENABLED=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_ENABLED" ]] && export ACCOUNT_SNAPSHOT_LIVENESS_ENABLED="$ENV_ENABLED"
    fi
    if [[ -z "${ACCOUNT_SNAPSHOT_STALE_MINUTES+x}" ]]; then
        ENV_STALE_MINUTES=$(grep '^ACCOUNT_SNAPSHOT_STALE_MINUTES=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_STALE_MINUTES" ]] && export ACCOUNT_SNAPSHOT_STALE_MINUTES="$ENV_STALE_MINUTES"
    fi
fi

send_telegram() {
    local msg="$1" alert_type="${2:-account_snapshot_liveness}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject "-" --severity "$severity" \
        --source "scripts/account-snapshot-liveness-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting account-snapshot liveness monitor (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Account-Snapshot-Liveness (#1055): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run account_snapshot_liveness.py.
Fix the venv and re-run: <code>scripts/account-snapshot-liveness-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

RUN_OUT="$(mktemp)"
# RAN flips only after the monitor executes. If `set -e` aborts before then (for
# example a partial venv or failed cd), this EXIT trap pages ABORTED. The wrapper
# is intentionally quiet at start on its 15-minute cadence, so without the trap
# that pre-run failure would be invisible; a clean exit never pages because rc=0.
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Account-Snapshot-Liveness (#1055): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the monitor executed — suspect venv activate / cd / mktemp. Host: $(hostname)"; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

EXIT_CODE=0
# Gotcha #81: under set -e, capture the timeout/python status in its conditional
# command; a bare `$?` assignment after a failed redirected command never runs.
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/account_snapshot_liveness.py" \
    > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
ALARMS="$(grep -E '^🚨 ALARM: account-snapshot-liveness' "$RUN_OUT" || true)"
RESOLVED="$(grep -E '^✅ RESOLVED: account-snapshot-liveness' "$RUN_OUT" || true)"

if [[ -n "$ALARMS" ]]; then
    send_telegram "🚨 <b>Account-Snapshot-Liveness (#1055): CRITICAL</b>
An active account stopped posting NT snapshots while peer accounts remain fresh.
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Time: ${END_TS} · Host: $(hostname)"
fi

if [[ -n "$RESOLVED" ]]; then
    send_telegram "✅ <b>Account-Snapshot-Liveness (#1055): RESOLVED</b>
Account snapshot liveness incident(s) cleared.
<pre>$(html_escape "$RESOLVED")</pre>
Time: ${END_TS} · Host: $(hostname)"
fi

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Account-snapshot-liveness completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
else
    echo "$END_TS Account-snapshot-liveness FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-account-snapshot-liveness FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Account-Snapshot-Liveness (#1055): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}). Raise <code>ACCOUNT_SNAPSHOT_LIVENESS_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    elif [[ -z "$ALARMS" ]]; then
        send_telegram "❌ <b>Account-Snapshot-Liveness (#1055): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>" account_snapshot_liveness_failed CRITICAL
    fi
fi

exit "$EXIT_CODE"
