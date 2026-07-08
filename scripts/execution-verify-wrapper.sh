#!/bin/bash
# execution-verify-wrapper.sh — P2 cron wrapper for scripts/execution_verify.py (issue #497)
#
# Wires the per-seat execution-fidelity scorer (#487, PRD §7/§9.2) onto a daily
# timer so live seats actually reach `live_strategies.execution_status=
# 'execution_verified'`. Until this runs, the P5 cutover (#488) cannot promote
# anything (dora 2026-06-06: eligible=0, waiting=0).
#
# Scheduled via systemd: ralph-execution-verify.timer (Mon..Fri 22:45 UTC) —
# after the 21:00 UTC futures close + settle, so the trading day's fills are in
# `nt_executions` (the ground-truth source the scorer pairs against).
#
# SAFETY — the 7 grandfathered live seats are NEVER touched (issue #497 / #488
# decision: zero trading outage):
#   * execution_verify._load_seats default query selects only
#     `execution_status IN ('pending','verifying') AND != 'grandfathered'`.
#     This wrapper adds `--include-failed` so exec_failed bench seats are
#     re-verifiable triage; quarantined/grandfathered rows remain excluded.
#   * execution_verify._persist short-circuits on `current_status='grandfathered'`.
#   This wrapper never uses --strategy-id targeting a grandfathered seat or any
#   grandfather override — so grandfathered seats stay grandfathered.
#
# DESIGN (PRD §9.2): execution_verify.py is fail-SAFE — any uncomputable/missing/
# NaT/non-finite mark, a backtest error, or a DB error DEFERS ('verifying'),
# NEVER passes. PRD §9.1/§9.2 envision eventually folding this into PostMarketCheck;
# a dedicated timer is the decoupled, independently-observable wiring chosen here,
# and folding into the post-market pipeline is a deferred follow-up.
#
# HARDENING: identical gotcha #81 + STARTING-before-redirect + alarm-escalation +
# lockfile + HTML-escaped-tail discipline as scripts/daily-ibkr-backfill.sh.
#
# CROSS-SEAT FILLS (#704 step 3): the scorer runs with --cross-seat-fills ON by
# default (unions winner_id-identical sibling fills so bench seats inherit history
# to reach min_matched). Kill-switch: EXECUTION_VERIFY_CROSS_SEAT=0 disables it
# without a code change. See the invocation block below.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/execution_verify.log"
LOCK_FILE="/tmp/ralph-execution-verify.lock"
RUN_TIMEOUT="${EXECUTION_VERIFY_TIMEOUT:-3600}"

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
        curl -s --max-time 15 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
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

send_telegram "🟡 <b>Execution-Verify (P2): STARTING</b>
Started: ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting execution-verify per-seat scorer (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Execution-Verify (P2): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run execution_verify.py.
Fix the venv and re-run: <code>scripts/execution-verify-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

# #704 step 3: cross-seat fills wired ON by default. The scorer unions live fills
# across all seats (enabled OR disabled) sharing a seat's winner_id, so a freshly
# enrolled bench seat inherits a winner-identical sibling's fill history to reach
# min_matched. Steps 1 (fill linkage #505/#508) and 2 (skip-uncomputable round-
# trips, #690/PR#705) shipped first, per money-path discipline. Kill-switch:
# export EXECUTION_VERIFY_CROSS_SEAT=0 to revert to own-seat-only fills WITHOUT a
# code change/redeploy. Grandfathered-seat safety is unaffected (default args).
CROSS_SEAT_FLAG="--cross-seat-fills"
# Explicit if/fi (not `[[ … ]] && …`) so the default-ON path can't trip the
# gotcha-#81 `set -e` class this wrapper's header warns about.
if [[ "${EXECUTION_VERIFY_CROSS_SEAT:-1}" == "0" ]]; then
    CROSS_SEAT_FLAG=""
fi

EXIT_CODE=0
# shellcheck disable=SC2086 # CROSS_SEAT_FLAG is intentionally word-split (flag or empty)
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/execution_verify.py" --workers "${EXECUTION_VERIFY_WORKERS:-1}" --include-failed $CROSS_SEAT_FLAG > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the
# result Telegram fires — losing the COMPLETED/FAILED signal is the exact
# silent-failure mode this wrapper exists to prevent.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Minimal §9.6 funnel surface — the scorer's SUMMARY "total=.. verified=.. ..." line.
SUMMARY="$(grep -E '^total=' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

# Systemic-break alarm (execution_verify prints "ALARM: systemic ..." but exits 0).
ALARM="$(grep -F 'ALARM: systemic execution verification' "$RUN_OUT" || true)"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Execution-verify completed (exit 0)" >> "$LOG_FILE"
    if [[ -n "$ALARM" ]]; then
        send_telegram "🚨 <b>Execution-Verify (P2): SYSTEMIC-BREAK ALARM</b>
Run exited 0 but the error-defer fraction exceeded threshold — suspect a config/loader/data break, NOT benign 'no fills yet'.
<pre>$(html_escape "$ALARM")</pre>
$(html_escape "$SUMMARY")"
    else
        send_telegram "✅ <b>Execution-Verify (P2): COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
<b>Funnel:</b> <pre>$(html_escape "$SUMMARY")</pre>"
    fi
else
    echo "$END_TS Execution-verify FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-execution-verify FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Execution-Verify (P2): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
Per-seat commit (issue #512) persists each verdict as it lands — completed seats are kept; only the in-flight seat is re-scored next run.
Raise <code>EXECUTION_VERIFY_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>Execution-Verify (P2): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
