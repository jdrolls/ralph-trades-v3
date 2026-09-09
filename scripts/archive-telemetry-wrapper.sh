#!/bin/bash
# archive-telemetry-wrapper.sh — bounded copy-verify-delete of aged NT telemetry (#1705).
#
# Copies aged nt_account_snapshots / nt_tick_heartbeats into telemetry_archive,
# verifies the cold copy, then deletes the hot rows. Dry-run unless
# TELEMETRY_ARCHIVE_APPLY=1. Kill switch TELEMETRY_ARCHIVE_ENABLED=0 skips.
# winner_score_history is never in scope.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="${TELEMETRY_ARCHIVE_LOG:-$ENGINE_DIR/telemetry_archive.log}"
LOCK_FILE="/tmp/ralph-telemetry-archive.lock"
RUN_TIMEOUT="${TELEMETRY_ARCHIVE_TIMEOUT:-240}"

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
fi

send_telegram() {
    local msg="$1" severity="${2:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type telemetry_archive --subject telemetry_archive --severity "$severity" \
        --source "scripts/archive-telemetry-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting telemetry archive (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

ENABLED="${TELEMETRY_ARCHIVE_ENABLED:-1}"
if [[ "$ENABLED" != "1" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: TELEMETRY_ARCHIVE_ENABLED=$ENABLED" >> "$LOG_FILE"
    exit 0
fi

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Telemetry-Archive (#1705): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run archive_telemetry.py."
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG" CRITICAL
    exit 1
fi

APPLY_FLAG=(--dry-run)
if [[ "${TELEMETRY_ARCHIVE_APPLY:-0}" == "1" ]]; then
    APPLY_FLAG=(--apply)
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Telemetry-Archive (#1705): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before archive_telemetry.py executed. Host: $(hostname)" CRITICAL; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

export RALPH_DB_LOCAL="${RALPH_DB_LOCAL:-1}"

EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/archive_telemetry.py" \
    "${APPLY_FLAG[@]}" \
    > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS telemetry-archive completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
else
    echo "$END_TS telemetry-archive FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Telemetry-Archive (#1705): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
<pre>${LOG_TAIL}</pre>" CRITICAL
    else
        send_telegram "❌ <b>Telemetry-Archive (#1705): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>" CRITICAL
    fi
fi

exit "$EXIT_CODE"
