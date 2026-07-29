#!/bin/bash
# dark-seat-auto-disable-wrapper.sh — guarded daily copier-dark actuator (#1243).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/dark_seat_auto_disable.log"
LOCK_FILE="/tmp/ralph-dark-seat-auto-disable.lock"
RUN_TIMEOUT="${DARK_SEAT_AUTO_DISABLE_TIMEOUT:-60}"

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
    for setting in DARK_SEAT_AUTO_DISABLE_ENABLED DARK_SEAT_DISABLE_SESSIONS DARK_SEAT_DISABLE_MIN_MASTER_FILLS DARK_SEAT_DISABLE_MAX_DISABLES; do
        if [[ -z "${!setting+x}" ]]; then
            value=$(grep "^${setting}=" "$ENV_FILE" | cut -d= -f2- || true)
            [[ -n "$value" ]] && export "$setting=$value"
        fi
    done
fi

send_telegram() {
    local msg="$1" alert_type="${2:-dark_seat_auto_disable}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject dark_seat_auto_disable --severity "$severity" \
        --source "scripts/dark-seat-auto-disable-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting dark-seat auto-disable (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"
if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Dark-Seat-Auto-Disable (#1243): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run dark_seat_auto_disable.py."
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Dark-Seat-Auto-Disable (#1243): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the actuator executed. Host: $(hostname)" dark_seat_auto_disable_aborted CRITICAL; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate
EXIT_CODE=0
# Gotcha #81: capture failure in the conditional command under set -e.
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/dark_seat_auto_disable.py" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
ALARMS="$(grep -E '^🚨 ALARM: dark-seat-auto-disable' "$RUN_OUT" || true)"
if [[ -n "$ALARMS" ]]; then
    send_telegram "🚨 <b>Dark-Seat-Auto-Disable (#1243): CRITICAL</b>
Copier-dark live seat safety action requires attention.
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Time: ${END_TS} · Host: $(hostname)"
fi
if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Dark-seat-auto-disable completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
else
    echo "$END_TS Dark-seat-auto-disable FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Dark-Seat-Auto-Disable (#1243): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
<pre>${LOG_TAIL}</pre>"
    elif [[ -z "$ALARMS" ]]; then
        send_telegram "❌ <b>Dark-Seat-Auto-Disable (#1243): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>"
    fi
fi
exit "$EXIT_CODE"
