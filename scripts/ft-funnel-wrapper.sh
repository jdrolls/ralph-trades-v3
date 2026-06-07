#!/bin/bash
# ft-funnel-wrapper.sh — morning cron wrapper for scripts/ft_funnel.py (issue #489, PRD §9.6)
#
# Posts the daily FT-pipeline funnel surface to Telegram each morning: verified / pending
# (with the concrete trades-or-regimes-remaining blocker) / failed (with the T0 reason),
# ranked by action-needed, verified-and-idle + grandfathered demoted. The previous evening's
# P1 edge-validate (23:45 UTC) + P2 execution-verify (22:45 UTC) scorers have already written
# winners.edge_status / live_strategies.execution_status by the time this reads them.
#
# Scheduled via systemd: ralph-ft-funnel.timer (daily 13:00 UTC ~= 07:00 MDT) — Jonathan's
# morning. ft_funnel.py is READ-ONLY (no DB writes).
#
# The funnel message IS the success surface: ft_funnel.py prints a delimited
# ===FT_FUNNEL_MSG_*=== block which this wrapper forwards VERBATIM (already HTML-escaped) as
# the COMPLETED Telegram. On a load error ft_funnel.py exits 1 and this wrapper FAILEDs
# (silence-is-diagnostic) — a DB hiccup never degrades to a silent empty "all clear" funnel.
#
# HARDENING: identical gotcha #81 (EXIT_CODE capture) + STARTING-before-redirect + lockfile +
# timeout + HTML-escaped-tail discipline as scripts/execution-verify-wrapper.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/ft_funnel.log"
LOCK_FILE="/tmp/ralph-ft-funnel.lock"
RUN_TIMEOUT="${FT_FUNNEL_TIMEOUT:-600}"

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
    local msg="$1"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="$TELEGRAM_CHAT_ID" \
            -d parse_mode="HTML" \
            --data-urlencode "text=${msg}" \
            > /dev/null 2>&1 || true
    fi
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

send_telegram "🟡 <b>FT Funnel (morning): STARTING</b>
Started: ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting FT-pipeline funnel (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>FT Funnel (morning): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run ft_funnel.py.
Fix the venv and re-run: <code>scripts/ft-funnel-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/ft_funnel.py" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the result Telegram fires.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# The morning surface = the delimited funnel message block, forwarded verbatim (already HTML).
FUNNEL_MSG="$(awk '/^===FT_FUNNEL_MSG_START===$/{f=1;next} /^===FT_FUNNEL_MSG_END===$/{f=0} f' "$RUN_OUT")"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS FT funnel completed (exit 0)" >> "$LOG_FILE"
    if [[ -n "$FUNNEL_MSG" ]]; then
        send_telegram "$FUNNEL_MSG"
    else
        # Exit 0 but no message block — surface the raw SUMMARY rather than going silent.
        SUMMARY="$(grep -E '^SUMMARY ' "$RUN_OUT" || echo '(no funnel output — see log)')"
        send_telegram "🔭 <b>FT Funnel (morning)</b>
<pre>$(html_escape "$SUMMARY")</pre>"
    fi
else
    echo "$END_TS FT funnel FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-ft-funnel FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>FT Funnel (morning): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>FT Funnel (morning): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
