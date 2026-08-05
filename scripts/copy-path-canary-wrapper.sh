#!/bin/bash
# copy-path-canary-wrapper.sh — daily rotating copy-path canary (#1268).
#
# Ships inert: the canary places real orders only when COPY_PATH_CANARY_ENABLED=1
# is present in engine/.env. Without it every run reports SKIP and trades nothing.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/copy_path_canary.log"
LOCK_FILE="/tmp/ralph-copy-path-canary.lock"
# Budget must exceed hold (150s) + mirror wait (60s) + flatten/verify round trips.
RUN_TIMEOUT="${COPY_PATH_CANARY_TIMEOUT:-420}"

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    for setting in COPY_PATH_CANARY_ENABLED COPY_PATH_CANARY_INSTRUMENT COPY_PATH_CANARY_HOLD_SECONDS \
                   COPY_PATH_CANARY_MIRROR_WAIT_SECONDS COPY_PATH_CANARY_LEADER_WAIT_SECONDS \
                   COPY_PATH_CANARY_MARGIN_SECONDS; do
        if [[ -z "${!setting+x}" ]]; then
            value=$(grep "^${setting}=" "$ENV_FILE" | cut -d= -f2- || true)
            [[ -n "$value" ]] && export "$setting=$value"
        fi
    done
fi

send_telegram() {
    local msg="$1" alert_type="${2:-copy_path_canary}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject copy_path_canary --severity "$severity" \
        --source "scripts/copy-path-canary-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# A canary that silently skips is worse than no canary, so a MISSING flock is a
# broken deploy that pages — not a quiet exit 0. Only a genuinely held lock
# (a still-running sibling) is a legitimate skip.
if ! command -v flock > /dev/null 2>&1; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: flock not found — cannot serialise runs" >> "$LOG_FILE"
    send_telegram "❌ <b>Copy-Path-Canary (#1268): ABORTED</b>
flock is not installed on $(hostname) — the canary cannot guarantee a single
run and refuses to place orders. The copy path is UNMONITORED until fixed."
    exit 1
fi

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting copy-path canary (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"
if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Copy-Path-Canary (#1268): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run copy_path_canary.py."
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Copy-Path-Canary (#1268): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the canary executed. Host: $(hostname)"; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate
EXIT_CODE=0
# Gotcha #81: `set -e` aborts before a bare `EXIT_CODE=$?` line can capture a
# non-zero exit, so the capture MUST ride on the `||` of the command itself.
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/copy_path_canary.py" "$@" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

# An un-flattenable real position outranks every other signal here.
CRITICAL="$(grep -E '^🚨 SYSTEM-CRITICAL: copy-path-canary' "$RUN_OUT" || true)"
ALARMS="$(grep -E '^🚨 ALARM: copy-path-canary' "$RUN_OUT" || true)"
WARNINGS="$(grep -E '^⚠️ WARNING: copy-path-canary' "$RUN_OUT" || true)"
# #1428: an unroutable / unverifiable copier route exits 0 and prints no 🚨 line,
# so without this it would be perfectly silent — and this wrapper's whole premise
# is that a canary which silently skips is worse than no canary. The copy path is
# UNMONITORED on these runs, which is the condition worth a page.
ROUTE_SKIPS="$(grep -E '^SUMMARY:.*verdict=SKIP_(NO_COPIER_ROUTE|ROUTE_UNVERIFIABLE)' "$RUN_OUT" || true)"
# The body must never be an empty <pre>: WARNINGS is blank on a pure route skip.
WARN_BODY="$(printf '%s\n%s' "$WARNINGS" "$ROUTE_SKIPS" | grep -v '^$' || true)"

if [[ -n "$CRITICAL" ]]; then
    send_telegram "🆘 <b>Copy-Path-Canary (#1268): SYSTEM-CRITICAL</b>
A canary position could NOT be verified flat. Check the account NOW.
<b>${SUMMARY}</b>
<pre>$(html_escape "$CRITICAL")</pre>
Time: ${END_TS} · Host: $(hostname)" copy_path_canary_system_critical CRITICAL
elif [[ -n "$ALARMS" ]]; then
    send_telegram "🚨 <b>Copy-Path-Canary (#1268): ALARM</b>
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Time: ${END_TS} · Host: $(hostname)"
elif [[ -n "$WARN_BODY" ]]; then
    send_telegram "⚠️ <b>Copy-Path-Canary (#1268): WARNING</b>
<b>${SUMMARY}</b>
<pre>$(html_escape "$WARN_BODY")</pre>
Time: ${END_TS} · Host: $(hostname)" copy_path_canary WARNING
fi

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Copy-path canary completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
else
    echo "$END_TS Copy-path canary FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        # A timeout can strand an open position: the canary never reached its
        # flatten-and-verify block, so this is always operator-actionable.
        send_telegram "🆘 <b>Copy-Path-Canary (#1268): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
A canary position may still be OPEN — verify both legs are flat.
<pre>${LOG_TAIL}</pre>"
    elif [[ -z "$ALARMS" && -z "$CRITICAL" && -z "$WARNINGS" ]]; then
        send_telegram "❌ <b>Copy-Path-Canary (#1268): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>"
    fi
fi
exit "$EXIT_CODE"
