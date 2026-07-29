#!/bin/bash
# l3-monitor-wrapper.sh — #725 AC-7 cron wrapper for the L3 post-promotion fidelity monitor.
#
# Runs scripts/execution_verify.py --live-monitor, which re-scores the LIVE fleet
# (role='live' AND is_enabled) with the SAME T0/T1/P&L engine the bench L2 scorer uses
# and auto-demotes a breached canary back to L2/quarantined.
#
# SAFETY — auto-demote is config-gated:
#   * #1074 arms ft_pipeline_config.l3_monitor_autodemote_enabled by default. This wrapper
#     deliberately does NOT pass --enable-autodemote, so an explicit FALSE remains the
#     emergency observe-only kill switch. In that mode the monitor audits would-be demotes
#     (l3_fidelity_events) and mutates NOTHING.
#   * The demote itself (when enabled) goes through demote_live_strategy(), which takes the
#     shared advisory lock 1163218053 and REFUSES to disable a seat with an open position (#83).
#
# HARDENING: identical gotcha #81 (EXIT_CODE capture under set -e) + STARTING-before-redirect
# + alarm-escalation + lockfile discipline as scripts/execution-verify-wrapper.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/l3_monitor.log"
LOCK_FILE="/tmp/ralph-l3-monitor.lock"
RUN_TIMEOUT="${L3_MONITOR_TIMEOUT:-1500}"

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
    local msg="$1" alert_type="${2:-l3_monitor}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject - --severity "$severity" \
        --source scripts/l3-monitor-wrapper.sh --message "$msg" --parse-mode HTML \
        --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

send_telegram "🟡 <b>L3 Fidelity Monitor (P4): STARTING</b>
Started: ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting L3 post-promotion fidelity monitor (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>L3 Fidelity Monitor (P4): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run execution_verify.py --live-monitor.
Fix the venv and re-run: <code>scripts/l3-monitor-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG" l3_monitor_aborted CRITICAL
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/execution_verify.py" --live-monitor \
    --workers "${L3_MONITOR_WORKERS:-1}" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# The monitor's SUMMARY line (distinct from the bench scorer's by the autodemote= token).
SUMMARY="$(grep -E '^total=.*autodemote=' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no L3 monitor summary line — see log)"

# The monitor prints "ALARM: l3_monitor ..." on a systemic break but may exit 0.
ALARM="$(grep -F 'ALARM: l3_monitor' "$RUN_OUT" || true)"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS L3 fidelity monitor completed (exit 0)" >> "$LOG_FILE"
    if [[ -n "$ALARM" ]]; then
        send_telegram "🚨 <b>L3 Fidelity Monitor (P4): SYSTEMIC ALARM</b>
Run exited 0 but raised an l3_monitor ALARM (unmonitorable fleet / write failure).
<pre>$(html_escape "$ALARM")</pre>
$(html_escape "$SUMMARY")"
    else
        send_telegram "✅ <b>L3 Fidelity Monitor (P4): COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
<b>Summary:</b> <pre>$(html_escape "$SUMMARY")</pre>"
    fi
else
    echo "$END_TS L3 fidelity monitor FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-l3-monitor FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>L3 Fidelity Monitor (P4): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
Demotes commit per-seat as they land; re-runs next cycle.
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>L3 Fidelity Monitor (P4): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
