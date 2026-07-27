#!/bin/bash
# Weekend full-population winner refresh (issue #1199).
#
# Data backfill is deliberately separate and runs on the gateway-owning host.
# This discovery-host wrapper only validates the existing stitched cache, then
# pauses the engine and runs bulk_refresh_winners.py --all unchanged.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$(dirname "$SCRIPT_DIR")/engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
CACHE_DIR="${WEEKEND_REFRESH_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
STATE_DIR="${WEEKEND_REFRESH_STATE_DIR:-$ENGINE_DIR/state}"
WORK_LOG="${WEEKEND_REFRESH_LOG:-$ENGINE_DIR/weekend_refresh.log}"
REFRESH_LOG="${WEEKEND_REFRESH_OUTPUT_LOG:-$ENGINE_DIR/weekend_refresh_output.log}"
COMPLETION_MARKER="${WEEKEND_REFRESH_COMPLETION_MARKER:-$STATE_DIR/.weekend_winner_refresh_completed}"
SKIP_IF_COMPLETED_WITHIN_HOURS="${WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS:-0}"
WEEKEND_LOCK="${WEEKEND_REFRESH_LOCK:-/tmp/ralph-weekend-refresh.lock}"
NIGHTLY_LOCK="${NIGHTLY_BATCH_LOCK:-/tmp/ralph-nightly-batch.lock}"
PSQL="${WEEKEND_REFRESH_PSQL:-psql}"
PYTHON="${WEEKEND_REFRESH_PYTHON:-$ENGINE_DIR/.venv/bin/python}"
SYSTEMCTL="${WEEKEND_REFRESH_SYSTEMCTL:-systemctl}"
ENGINE_UNIT="${WEEKEND_REFRESH_ENGINE_UNIT:-ralph-engine}"
HARD_FLOOR_DAYS="${WEEKEND_REFRESH_HARD_FLOOR_DAYS:-60}"
WARN_FLOOR_DAYS="${WEEKEND_REFRESH_WARN_FLOOR_DAYS:-300}"
MAX_NEWEST_MTIME_HOURS="${WEEKEND_REFRESH_MAX_MTIME_HOURS:-48}"
WORKERS="${WEEKEND_REFRESH_WORKERS:-14}"
REFRESH_TIMEOUT="${WEEKEND_REFRESH_TIMEOUT:-50400}" # 14h
QUIESCE_ATTEMPTS="${WEEKEND_REFRESH_QUIESCE_ATTEMPTS:-30}"
QUIESCE_SLEEP="${WEEKEND_REFRESH_QUIESCE_SLEEP:-2}"

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -n "$TELEGRAM_BOT_TOKEN" ]] || TELEGRAM_BOT_TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
    [[ -n "$TELEGRAM_CHAT_ID" ]] || TELEGRAM_CHAT_ID="$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)"
fi

timestamp() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
log() {
    mkdir -p "$(dirname "$WORK_LOG")"
    echo "[$(timestamp)] $1" | tee -a "$WORK_LOG"
}
send_telegram() {
    local msg="$1"
    local http_code curl_exit=0
    if [[ -n "$TELEGRAM_BOT_TOKEN" && -n "$TELEGRAM_CHAT_ID" ]]; then
        http_code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="$TELEGRAM_CHAT_ID" -d parse_mode="HTML" \
            --data-urlencode "text=${msg}" --max-time 30 2>/dev/null)" || curl_exit=$?
        if [[ "$curl_exit" -ne 0 ]]; then
            log "ERROR: Telegram curl failed (exit $curl_exit); notification not delivered"
            return 1
        fi
        if [[ "$http_code" != "200" ]]; then
            log "ERROR: Telegram HTTP $http_code; notification not delivered"
            return 1
        fi
    else
        log "WARNING: Telegram credentials unavailable; notification not delivered"
        return 1
    fi
}
html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}
systemctl_user() { "$SYSTEMCTL" --user "$@"; }

ENGINE_WAS_RUNNING=false
DISRUPTIVE_RUN_STARTED=false
PREFLIGHT_FAILURE_REPORTED=false
cleanup_and_restart_engine() {
    local exit_code=$?
    trap - EXIT
    if [[ "$DISRUPTIVE_RUN_STARTED" == "true" && "$ENGINE_WAS_RUNNING" == "true" ]]; then
        log "Restarting $ENGINE_UNIT..."
        local restart_exit=0
        systemctl_user start "$ENGINE_UNIT" 2>>"$WORK_LOG" || restart_exit=$?
        if [[ "$restart_exit" -ne 0 ]]; then
            log "ERROR: $ENGINE_UNIT restart failed (exit $restart_exit)"
            send_telegram "❌ <b>Weekend Refresh: Engine restart FAILED</b>%0AManual intervention: <code>systemctl --user start ${ENGINE_UNIT}</code>"
            [[ "$exit_code" -ne 0 ]] || exit_code="$restart_exit"
        fi
    fi
    if [[ "$exit_code" -ne 0 && "$PREFLIGHT_FAILURE_REPORTED" != "true" ]]; then
        send_telegram "❌ <b>Weekend Refresh: FAILED</b>%0AExit code: ${exit_code}%0ACheck log: ${WORK_LOG}"
    fi
    exit "$exit_code"
}
trap cleanup_and_restart_engine EXIT
if [[ "$SKIP_IF_COMPLETED_WITHIN_HOURS" =~ ^[0-9]+$ ]] \
    && (( 10#$SKIP_IF_COMPLETED_WITHIN_HOURS > 0 )) \
    && [[ -e "$COMPLETION_MARKER" ]]; then
    MARKER_MTIME="$(stat -c %Y "$COMPLETION_MARKER" 2>/dev/null || stat -f %m "$COMPLETION_MARKER" 2>/dev/null)"
    if [[ "$MARKER_MTIME" =~ ^[0-9]+$ ]]; then
        MARKER_AGE_SECONDS=$(( $(date +%s) - MARKER_MTIME ))
        if (( MARKER_AGE_SECONDS < 10#$SKIP_IF_COMPLETED_WITHIN_HOURS * 3600 )); then
            MARKER_AGE_HOURS="$(awk -v seconds="$MARKER_AGE_SECONDS" 'BEGIN { printf "%.1f", seconds / 3600 }')"
            log "SKIPPED: full-population sweep completed ${MARKER_AGE_HOURS}h ago (within ${SKIP_IF_COMPLETED_WITHIN_HOURS}h catch-up window)"
            exit 0
        fi
    fi
fi
trap 'log "Received SIGTERM"; exit 143' TERM
trap 'log "Received SIGINT"; exit 130' INT

# Hold both locks for the process lifetime. Pathnames are not cleanup targets;
# closing these descriptors releases the kernel-owned locks.
exec 8>"$WEEKEND_LOCK"
if ! flock -n 8; then
    log "SKIPPED: another weekend refresh holds $WEEKEND_LOCK"
    exit 0
fi
exec 9>"$NIGHTLY_LOCK"
if ! flock -n 9; then
    log "SKIPPED: nightly batch holds $NIGHTLY_LOCK"
    exit 0
fi

# Exact --all population: every non-archived winner, including winners whose
# instrument is now inactive. Query failure and an empty cohort are fatal.
COHORT_SQL="SELECT DISTINCT split_part(instrument_id, '.', 1) FROM winners WHERE status != 'archived' ORDER BY 1"
COHORT_SYMBOLS=""
QUERY_EXIT=0
COHORT_SYMBOLS="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc "$COHORT_SQL" 2>>"$WORK_LOG")" || QUERY_EXIT=$?
if [[ "$QUERY_EXIT" -ne 0 || -z "${COHORT_SYMBOLS//[[:space:]]/}" ]]; then
    log "ERROR: cache preflight could not load the non-archived winner cohort (exit $QUERY_EXIT)"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0ACould not query the non-archived winner cohort (exit ${QUERY_EXIT}). Engine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    [[ "$QUERY_EXIT" -ne 0 ]] || QUERY_EXIT=1
    exit "$QUERY_EXIT"
fi
COHORT_ARGS=()
while IFS= read -r symbol; do
    [[ -n "$symbol" ]] && COHORT_ARGS+=("$symbol")
done <<<"$COHORT_SYMBOLS"

PREFLIGHT_OUTPUT=""
PREFLIGHT_EXIT=0
PREFLIGHT_OUTPUT="$("$PYTHON" - "$CACHE_DIR" "$HARD_FLOOR_DAYS" "$WARN_FLOOR_DAYS" "$MAX_NEWEST_MTIME_HOURS" "${COHORT_ARGS[@]}" <<'PY'
import sys
import time
from pathlib import Path

import pandas as pd

cache_dir = Path(sys.argv[1])
hard_floor = float(sys.argv[2])
warn_floor = float(sys.argv[3])
max_mtime_hours = float(sys.argv[4])
symbols = sys.argv[5:]
errors = []
warnings = []
mtimes = []

for symbol in symbols:
    path = cache_dir / f"{symbol}_stitched.parquet"
    if not path.is_file():
        errors.append(f"{symbol}: missing {path.name}")
        continue
    try:
        frame = pd.read_parquet(path, columns=[])
        if len(frame.index) == 0:
            raise ValueError("empty parquet")
        index = pd.to_datetime(frame.index, utc=True, errors="raise")
        span_days = (index.max() - index.min()).total_seconds() / 86400
        mtimes.append(path.stat().st_mtime)
    except Exception as exc:
        errors.append(f"{symbol}: unreadable {path.name}: {exc}")
        continue
    if span_days < hard_floor:
        errors.append(f"{symbol}: span {span_days:.1f}d is below hard floor {hard_floor:.1f}d")
    elif span_days < warn_floor:
        warnings.append(f"{symbol}: span {span_days:.1f}d is below target {warn_floor:.1f}d")
    else:
        print(f"OK|{symbol}|span={span_days:.1f}d")

if mtimes:
    newest_age_hours = (time.time() - max(mtimes)) / 3600
    if newest_age_hours >= max_mtime_hours:
        errors.append(
            f"newest cohort parquet is {newest_age_hours:.1f}h old "
            f"(must be <{max_mtime_hours:.1f}h)"
        )
    else:
        print(f"OK|newest-cache|age={newest_age_hours:.1f}h")
else:
    errors.append("no readable cohort parquet files")

for warning in warnings:
    print(f"WARNING|{warning}")
for error in errors:
    print(f"ERROR|{error}")
raise SystemExit(1 if errors else 0)
PY
)" || PREFLIGHT_EXIT=$?

while IFS= read -r line; do
    [[ -n "$line" ]] && log "Cache preflight: $line"
done <<<"$PREFLIGHT_OUTPUT"
if [[ "$PREFLIGHT_EXIT" -ne 0 ]]; then
    log "ERROR: cache preflight failed; engine was not queried or stopped"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0A<pre>$(html_escape "$PREFLIGHT_OUTPUT")</pre>%0AEngine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit "$PREFLIGHT_EXIT"
fi

log "Weekend Winner Refresh — cache preflight passed"
send_telegram "🚀 <b>Weekend Winner Refresh STARTING</b>%0ACache preflight passed. Sequence: stop engine → full-population refresh → restart engine"

ENGINE_STATE=""
ENGINE_STATE_EXIT=0
ENGINE_STATE="$(systemctl_user show "$ENGINE_UNIT" -p ActiveState --value 2>>"$WORK_LOG")" || ENGINE_STATE_EXIT=$?
if [[ "$ENGINE_STATE_EXIT" -ne 0 || ( "$ENGINE_STATE" != "active" && "$ENGINE_STATE" != "inactive" && "$ENGINE_STATE" != "failed" ) ]]; then
    log "ERROR: cannot establish $ENGINE_UNIT state (exit $ENGINE_STATE_EXIT, state=${ENGINE_STATE:-unknown}); refusing to refresh"
    exit 1
elif [[ "$ENGINE_STATE" == "active" ]]; then
    ENGINE_WAS_RUNNING=true
    log "$ENGINE_UNIT is running and will be stopped"
else
    log "$ENGINE_UNIT is not running (state=$ENGINE_STATE)"
fi

DISRUPTIVE_RUN_STARTED=true
if [[ "$ENGINE_WAS_RUNNING" == "true" ]]; then
    log "Stopping $ENGINE_UNIT..."
    STOP_EXIT=0
    systemctl_user stop "$ENGINE_UNIT" 2>>"$WORK_LOG" || STOP_EXIT=$?
    if [[ "$STOP_EXIT" -ne 0 ]]; then
        log "ERROR: systemd stop failed (exit $STOP_EXIT); refusing to refresh"
        exit "$STOP_EXIT"
    fi
    QUIESCED=false
    for ((attempt = 1; attempt <= QUIESCE_ATTEMPTS; attempt++)); do
        ENGINE_STATE=""
        ENGINE_STATE_EXIT=0
        ENGINE_STATE="$(systemctl_user show "$ENGINE_UNIT" -p ActiveState --value 2>>"$WORK_LOG")" || ENGINE_STATE_EXIT=$?
        if [[ "$ENGINE_STATE_EXIT" -eq 0 && ( "$ENGINE_STATE" == "inactive" || "$ENGINE_STATE" == "failed" ) ]]; then
            QUIESCED=true
            break
        fi
        sleep "$QUIESCE_SLEEP"
    done
    if [[ "$QUIESCED" != "true" ]]; then
        log "ERROR: $ENGINE_UNIT did not quiesce after systemd stop; refusing to refresh"
        exit 1
    fi
fi

mkdir -p "$STATE_DIR"
log "Starting bulk_refresh_winners.py --all with $WORKERS workers (timeout ${REFRESH_TIMEOUT}s)"
REFRESH_START=$(date +%s)
timeout "$REFRESH_TIMEOUT" "$PYTHON" "$SCRIPT_DIR/bulk_refresh_winners.py" \
    --all --workers "$WORKERS" --trigger weekly \
    2>&1 | tee "$REFRESH_LOG" | tail -300 >>"$WORK_LOG"
REFRESH_EXIT=${PIPESTATUS[0]}
REFRESH_MIN=$(( ($(date +%s) - REFRESH_START) / 60 ))

if [[ "$REFRESH_EXIT" -ne 0 ]]; then
    if [[ "$REFRESH_EXIT" -eq 124 ]]; then
        log "ERROR: full-population refresh timed out after ${REFRESH_MIN}m"
    else
        log "ERROR: full-population refresh failed after ${REFRESH_MIN}m (exit $REFRESH_EXIT)"
    fi
    exit "$REFRESH_EXIT"
fi

touch "$COMPLETION_MARKER"
log "Weekend full-population refresh complete (${REFRESH_MIN}m); completion marker written"
send_telegram "✅ <b>Weekend Winner Refresh Complete</b>%0AFull population refreshed in ${REFRESH_MIN}m. Engine restart follows."
exit 0
