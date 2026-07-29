#!/bin/bash
# session-grid-score-wrapper.sh — cron wrapper for scripts/session_grid_score.py (#598)
#
# Invoked by scripts/nightly-batch.sh as the `session-grid` job. RE-RANK RESEARCH
# ONLY: the scorer drains the multi-day session-grid re-score backlog and writes the
# additive winners.best_session columns no picker/executor reads. No live-trading change.
#
# WHY A WRAPPER (not inlined like winner-refresh): session_grid_score.py prints two
# systemic-break markers — "🚨 ALARM ..." (error-defer fraction over threshold) and
# "🚨 ... persist anomaly ..." — but ALWAYS returns exit 0 (a per-winner anomaly is
# re-scored next run, not a batch failure). Inlined, the batch would see rc==0 → green
# ✅ → NEVER page, and a systematically-failing multi-week re-score would look healthy
# forever (silent-failure-hunter HIGH, #598). This wrapper is the alarm-paging shield —
# identical role to edge-validate-wrapper.sh's "🚨 WARNING" grep — surfacing the alarm
# to Telegram EVEN when the scorer exits 0.
#
# SIGNAL-TO-NOISE (research-only nightly job): pages ONLY on (a) a 🚨 alarm at exit 0,
# or (b) a real crash (non-0, non-124). It stays Telegram-SILENT on the happy path and
# on the expected partial-timeout (rc=124) — the bounded nightly drain hitting its cap is
# the DESIGNED outcome (PARTIAL_OK in the batch), banks committed SAVEPOINT chunks, and
# resumes next night; telegramming that every night would be pure noise. The batch logs
# job START / PARTIAL / COMPLETED itself; this wrapper only adds the two paging signals.
#
# HARDENING (matches scripts/edge-validate-wrapper.sh canonical pattern):
#   - gotcha #81: NO `set -e` + EXIT_CODE=$?; use `|| EXIT_CODE=$?`.
#   - inner `timeout` (SESSION_GRID_TIMEOUT, default 1500s) < the batch's OUTER cap
#     (job_timeout 1800s) so the inner self-times-out CLEANLY first, returning 124 the
#     batch classifies PARTIAL — no implicit haircut, no outer SIGKILL race.
#   - flock so a manual run never overlaps the batch's run.
#   - HTML-escaped log tail in the paged messages (Python tracebacks contain </>/& which
#     would silently 400 a parse_mode=HTML send).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="${SESSION_GRID_LOG:-$ENGINE_DIR/session_grid_score.log}"
LOCK_FILE="${SESSION_GRID_LOCK:-/tmp/ralph-session-grid-score.lock}"
# Inner timeout (s). The batch's job_timeout (1800) is the OUTER cap; this inner timeout
# fires first so a bounded nightly drain yields a clean 124 the batch names PARTIAL.
RUN_TIMEOUT="${SESSION_GRID_TIMEOUT:-1500}"
CHUNK_SIZE="${SESSION_GRID_CHUNK_SIZE:-25}"
# #613: --workers parallelizes the per-winner backtest compute. Defaults to 1 (serial,
# byte-identical) OUTSIDE the batch; the nightly batch sets SESSION_GRID_WORKERS because it
# pauses ralph-engine for its duration → the cores are free. The scorer caps eff at os.cpu_count.
WORKERS="${SESSION_GRID_WORKERS:-1}"
# Overridable for the stub-harness (defaults to the engine venv python).
PYBIN="${SESSION_GRID_PY:-$ENGINE_DIR/.venv/bin/python3}"

# Prevent concurrent runs. Lock released automatically when fd 9 closes on exit.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

# Load Telegram creds from engine .env so a manual run from any shell still pages
# (EnvironmentFile in the unit covers the timer/batch path).
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -z "$TELEGRAM_BOT_TOKEN" ]] && TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    [[ -z "$TELEGRAM_CHAT_ID" ]] && TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
            "$SCRIPT_DIR/notify.sh" \
            --type session_grid_score_alert --subject session_grid --severity CRITICAL \
            --source scripts/session-grid-score-wrapper.sh --message "$msg" \
            --parse-mode HTML --timeout 15 --silent-on-missing-creds \
            > /dev/null 2>&1 || true
    fi
}

html_escape() {
    # Order matters: ampersand first.
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting session-grid re-score drain (timeout ${RUN_TIMEOUT}s, chunk ${CHUNK_SIZE})..." >> "$LOG_FILE"

# Capture run output to a temp file so we can (a) append to the log, (b) grep for the
# systemic-break alarm, (c) extract the SUMMARY line. No pipe → no PIPESTATUS fragility.
RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

EXIT_CODE=0
timeout "$RUN_TIMEOUT" "$PYBIN" -u "$SCRIPT_DIR/session_grid_score.py" \
    --chunk-size "$CHUNK_SIZE" --workers "$WORKERS" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort before the paging block (losing the
# alarm/FAILED signal is the exact silent-failure mode this wrapper exists to prevent).
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E 'SUMMARY: processed=' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
# Systemic-break alarm: the scorer prints "🚨 ALARM ..." (error-defer fraction) and/or
# "🚨 ... persist anomaly ..." but exits 0. Catch BOTH with a 🚨 marker grep.
ALARM="$(grep -F '🚨' "$RUN_OUT" || true)"

if [ "$EXIT_CODE" -eq 0 ]; then
    if [[ -n "$ALARM" ]]; then
        echo "$END_TS session-grid completed exit 0 WITH systemic-break alarm" >> "$LOG_FILE"
        # THIRD CHANNEL (#610, Forge LOW): echo the alarm marker to stderr so the systemd
        # journal captures it INDEPENDENTLY of the other two channels — send_telegram swallows
        # curl failures (|| true), and the >>"$LOG_FILE" appends are best-effort (an unwritable
        # log dir is non-fatal by design). A journal line survives both an unreachable Telegram
        # AND an unwritable log, so the exit-0 systemic-break signal is never fully lost.
        echo "🚨 ralph-session-grid SYSTEMIC-BREAK ALARM (exit 0) at $END_TS — see $LOG_FILE" >&2
        # Producer/consumer signal-emission: surface the alarm even on success.
        send_telegram "🚨 <b>Session-Grid (#598): SYSTEMIC-BREAK ALARM</b>
Re-score exited 0 but flagged a systemic error-defer rate and/or persist anomaly — suspect a config/loader/data break, NOT benign 'no OOS data yet'. (Research-only: best_session columns; no live impact.)
<pre>$(html_escape "$ALARM")</pre>
<pre>$(html_escape "$SUMMARY")</pre>"
    else
        # Happy path: log quietly, NO Telegram (research-only nightly drain).
        echo "$END_TS session-grid completed (exit 0). $SUMMARY" >> "$LOG_FILE"
    fi
elif [ "$EXIT_CODE" -eq 124 ]; then
    # Expected partial-timeout: the bounded nightly drain hit its cap. The batch
    # classifies this PARTIAL and the default cohort resumes next night. Log only.
    echo "$END_TS session-grid TIMED OUT (124) after ${RUN_TIMEOUT}s — PARTIAL, resumes next run" >> "$LOG_FILE"
else
    echo "$END_TS session-grid FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-session-grid FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    send_telegram "❌ <b>Session-Grid (#598): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
fi

exit "$EXIT_CODE"
