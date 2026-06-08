#!/bin/bash
# archetype-verify-wrapper.sh — cron wrapper for scripts/archetype_verify.py (issue #526)
#
# Wires the SHADOW archetype-level execution-fidelity producer (#524, PRD §16)
# onto a daily timer so archetype_shadow_verdicts accumulates the pooled/inherit
# diagnostic the gated cutover (#527) will read. This is read-by-nothing on the
# money path: archetype_verify writes ONLY archetype_shadow_verdicts, never
# live_strategies.execution_status, and its INHERITANCE_ENABLED master switch is
# OFF (the script refuses to run if it is ever flipped True before the write-back
# path exists).
#
# Scheduled via systemd: ralph-archetype-verify.timer (Mon..Fri 23:55 UTC) —
# AFTER ralph-execution-verify.timer (22:45, writes the per-seat matched/t0/t1/t2/
# regime evidence this producer pools) AND after ralph-edge-validate.timer (23:45,
# writes winners.edge_status the inheritance decision reads). Running last in the
# chain keeps both inputs fresh. Because the output is read-by-nothing, exact
# timing is not money-critical — ordering-after-the-producers is the only real
# constraint.
#
# HARDENING: identical gotcha #81 (EXIT_CODE capture) + STARTING-before-redirect +
# lockfile + HTML-escaped-tail discipline as scripts/execution-verify-wrapper.sh.
#
# ALARM contract differs from execution_verify: archetype_verify RETURNS NON-ZERO
# on a systemic break (mass-skip >= SKIP_ALARM_FRACTION, shadow-write failure, or
# INHERITANCE_ENABLED-without-writeback). So the EXIT_CODE != 0 FAILED branch below
# already escalates those — there is no "exit 0 but ALARM" path to special-case.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/archetype_verify.log"
LOCK_FILE="/tmp/ralph-archetype-verify.lock"
RUN_TIMEOUT="${ARCHETYPE_VERIFY_TIMEOUT:-3600}"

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

send_telegram "🟡 <b>Archetype-Verify (shadow): STARTING</b>
Started: ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting archetype-verify shadow producer (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Archetype-Verify (shadow): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run archetype_verify.py.
Fix the venv and re-run: <code>scripts/archetype-verify-wrapper.sh</code>"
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
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/archetype_verify.py" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the
# result Telegram fires — losing the COMPLETED/FAILED signal is the exact
# silent-failure mode this wrapper exists to prevent.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Funnel surface — the producer's SUMMARY "loaded_seats=.. recorded_seats=.. .." line.
SUMMARY="$(grep -E '^SUMMARY ' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Archetype-verify completed (exit 0)" >> "$LOG_FILE"
    send_telegram "✅ <b>Archetype-Verify (shadow): COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
<b>Funnel:</b> <pre>$(html_escape "$SUMMARY")</pre>"
else
    echo "$END_TS Archetype-verify FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-archetype-verify FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Archetype-Verify (shadow): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
The shadow run is fully re-derived each pass (no per-row durability needed — read-by-nothing); next run reprocesses cleanly.
Raise <code>ARCHETYPE_VERIFY_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>Archetype-Verify (shadow): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}
A non-zero exit here means a systemic break (mass-skip, shadow-write failure, or INHERITANCE_ENABLED-without-writeback) — NOT a benign empty cohort.

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
