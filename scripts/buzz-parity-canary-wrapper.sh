#!/bin/bash
# buzz-parity-canary-wrapper.sh — periodic Telegram/Buzz alert-parity canary (#1539).
#
# Pages only on the shape that #1539 had: a source with a nonzero Telegram count
# and a ZERO Buzz count over the rolling window. Everything else is log-only.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/buzz_parity_canary.log"
LOCK_FILE="/tmp/ralph-buzz-parity-canary.lock"
RUN_TIMEOUT="${BUZZ_PARITY_CANARY_TIMEOUT:-300}"
WINDOW_HOURS="${BUZZ_PARITY_CANARY_WINDOW_HOURS:-24}"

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
fi

send_telegram() {
    local msg="$1" alert_type="${2:-buzz_parity}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject buzz_parity --severity "$severity" \
        --source "scripts/buzz-parity-canary-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting Buzz/Telegram parity canary (window ${WINDOW_HOURS}h, timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "❌ <b>Buzz Parity Canary (#1539): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run buzz_telegram_parity_canary.py." buzz_parity_aborted CRITICAL
    exit 1
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Buzz Parity Canary (#1539): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the canary executed. Host: $(hostname)" buzz_parity_aborted CRITICAL; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate
EXIT_CODE=0
# Gotcha #81: capture failure in a conditional command under set -e.
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/buzz_telegram_parity_canary.py" \
    --window-hours "$WINDOW_HOURS" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
ALARMS="$(grep -E '^🚨 ALARM: buzz-parity ' "$RUN_OUT" || true)"

if [[ -n "$ALARMS" ]]; then
    send_telegram "🚨 <b>Buzz Parity Canary (#1539): ALERTS LOST</b>
One or more alert sources reached Telegram and never reached Buzz #ralph-alerts.
This is the #1539 shape: a fail-open, fail-silent sink dropping a whole source.
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Check: <code>sudo bash scripts/provision_buzz_alert_config.sh --check</code> on this box.
Time: ${END_TS} · Host: $(hostname)" buzz_parity_lost CRITICAL
elif [[ "$EXIT_CODE" -ne 0 && "$EXIT_CODE" -ne 1 ]]; then
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [[ "$EXIT_CODE" -eq 124 ]]; then
        send_telegram "❌ <b>Buzz Parity Canary (#1539): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
<pre>${LOG_TAIL}</pre>" buzz_parity_timeout WARNING
    else
        send_telegram "❌ <b>Buzz Parity Canary (#1539): FAILED</b>
Started: ${START_TS} · Finished: ${END_TS} · Exit code: ${EXIT_CODE}
The canary could not measure parity, so parity is UNKNOWN — not clean.
<pre>${LOG_TAIL}</pre>" buzz_parity_failed WARNING
    fi
fi

echo "$END_TS Buzz parity canary finished (exit $EXIT_CODE). ${SUMMARY}" >> "$LOG_FILE"
exit "$EXIT_CODE"
