#!/bin/bash
# Daily full-population winner refresh (issues #1199, #1276, #1277, #1343).
#
# Runs daily at 23:30 UTC since #1343 (was Friday-weekly). The historical
# "weekend" naming is retained in env vars (WEEKEND_REFRESH_*), lock/marker
# paths, unit filenames, and notification strings for compatibility — tests,
# the smoke-audit registry, and the deploy rail all key on those names.
#
# Data backfill is deliberately separate and runs on the gateway-owning host.
# This discovery-host wrapper validates the existing stitched cache, then pauses
# the engine and refreshes only the cohort whose cache passed preflight.
#
# Issue #1762: the preflight is judged by its emitted verdict (a complete PASS
# survives a non-zero exit from a native teardown abort), the preflight reader
# skips interpreter teardown via os._exit, and notification severities are
# graded (failures CRITICAL, stall WARNING, routine traffic INFO) so routine
# sweeps no longer feed the chronic-CRITICAL promoter.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$(dirname "$SCRIPT_DIR")/engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
CACHE_DIR="${WEEKEND_REFRESH_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
STATE_DIR="${WEEKEND_REFRESH_STATE_DIR:-$ENGINE_DIR/state}"
WORK_LOG="${WEEKEND_REFRESH_LOG:-$ENGINE_DIR/weekend_refresh.log}"
REFRESH_LOG="${WEEKEND_REFRESH_OUTPUT_LOG:-$ENGINE_DIR/weekend_refresh_output.log}"
COMPLETION_MARKER="${WEEKEND_REFRESH_COMPLETION_MARKER:-$STATE_DIR/.weekend_winner_refresh_completed}"
# Durable per-sweep coverage ledger (issue #1342 AC6). "Why is this winner's score
# stale?" must be answerable after the fact, so every excluded instrument and its
# reason is appended here keyed by run_id — log lines in the work log are not a
# record, they are a transcript that rotates away.
COVERAGE_LEDGER="${WEEKEND_REFRESH_COVERAGE_LEDGER:-$STATE_DIR/weekend_refresh_coverage.jsonl}"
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
MAX_EXCLUDED_PCT="${WEEKEND_REFRESH_MAX_EXCLUDED_PCT:-25}"
WORKERS="${WEEKEND_REFRESH_WORKERS:-$(nproc)}"
INCLUDE_ARCHIVED="${WEEKEND_REFRESH_INCLUDE_ARCHIVED:-true}"
REFRESH_TIMEOUT="${WEEKEND_REFRESH_TIMEOUT:-0}"
WATCHDOG_INTERVAL_SECONDS="${WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS:-300}"
HEARTBEAT_INTERVAL_SECONDS="${WEEKEND_REFRESH_HEARTBEAT_INTERVAL_SECONDS:-3600}"
STALL_MINUTES="${WEEKEND_REFRESH_STALL_MINUTES:-45}"
QUIESCE_ATTEMPTS="${WEEKEND_REFRESH_QUIESCE_ATTEMPTS:-30}"
QUIESCE_SLEEP="${WEEKEND_REFRESH_QUIESCE_SLEEP:-2}"
# Issue #1872: the discovery evidence refresh (#1952) holds both shared locks for
# hours at a time and retries every 30 min on failure, so a non-blocking flock
# skipped every daily sweep from 2026-10-03 onward without a word. Wait (bounded)
# for the locks instead — 18h leaves room before the next 23:30 trigger — and page
# when a skip leaves the last full-population sweep older than the stale threshold.
LOCK_WAIT_SECONDS="${WEEKEND_REFRESH_LOCK_WAIT_SECONDS:-64800}"
STALE_ALERT_HOURS="${WEEKEND_REFRESH_STALE_ALERT_HOURS:-48}"

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -n "$TELEGRAM_BOT_TOKEN" ]] || TELEGRAM_BOT_TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
    [[ -n "$TELEGRAM_CHAT_ID" ]] || TELEGRAM_CHAT_ID="$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)"
fi

# Validate every numeric tunable BEFORE the engine can be stopped. These values are used as
# bare arithmetic inside the EXIT handler's restart loop; under `set -u` a non-numeric value
# aborts that handler after it has already cleared its own trap, leaving a stopped engine down.
# Failing here — before anything disruptive — is the only safe place to catch it.
for _setting in WEEKEND_REFRESH_HARD_FLOOR_DAYS:HARD_FLOOR_DAYS WEEKEND_REFRESH_MAX_EXCLUDED_PCT:MAX_EXCLUDED_PCT \
    WEEKEND_REFRESH_WARN_FLOOR_DAYS:WARN_FLOOR_DAYS WEEKEND_REFRESH_MAX_MTIME_HOURS:MAX_NEWEST_MTIME_HOURS \
    WEEKEND_REFRESH_WORKERS:WORKERS WEEKEND_REFRESH_TIMEOUT:REFRESH_TIMEOUT \
    WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS:WATCHDOG_INTERVAL_SECONDS \
    WEEKEND_REFRESH_HEARTBEAT_INTERVAL_SECONDS:HEARTBEAT_INTERVAL_SECONDS \
    WEEKEND_REFRESH_STALL_MINUTES:STALL_MINUTES \
    WEEKEND_REFRESH_QUIESCE_ATTEMPTS:QUIESCE_ATTEMPTS WEEKEND_REFRESH_QUIESCE_SLEEP:QUIESCE_SLEEP \
    WEEKEND_REFRESH_LOCK_WAIT_SECONDS:LOCK_WAIT_SECONDS WEEKEND_REFRESH_STALE_ALERT_HOURS:STALE_ALERT_HOURS; do
    _env_name="${_setting%%:*}"
    _var_name="${_setting#*:}"
    # Leading zeros are rejected rather than accepted: bash arithmetic reads "08" as invalid
    # octal, which would abort the quiesce/restart loops that must survive to restart the engine.
    # This also blocks non-integer floats like `nan`, which Python's float() accepts and which
    # would silently disable the freshness comparison in the preflight heredoc.
    if ! [[ "${!_var_name}" =~ ^(0|[1-9][0-9]*)$ ]]; then
        echo "ERROR: ${_env_name} must be a non-negative integer without leading zeros (got '${!_var_name}')" >&2
        exit 1
    fi
done
unset _setting _env_name _var_name
if (( QUIESCE_ATTEMPTS < 1 )); then
    echo "ERROR: WEEKEND_REFRESH_QUIESCE_ATTEMPTS must be at least 1" >&2
    exit 1
fi
if [[ "$INCLUDE_ARCHIVED" != "true" && "$INCLUDE_ARCHIVED" != "false" ]]; then
    echo "ERROR: WEEKEND_REFRESH_INCLUDE_ARCHIVED must be true or false (got '$INCLUDE_ARCHIVED')" >&2
    exit 1
fi

timestamp() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
log() {
    mkdir -p "$(dirname "$WORK_LOG")"
    echo "[$(timestamp)] $1" | tee -a "$WORK_LOG"
}
# Severity is graded per message (issue #1762): genuine failures stay CRITICAL,
# the stall warning is WARNING, and routine traffic (start/heartbeat/completion)
# is INFO — otherwise every nightly sweep feeds the chronic-CRITICAL promoter
# (#1312) four "unresolved CRITICAL" fires even when nothing is wrong.
send_telegram() {
    local msg="$1"
    local sev="${2:-CRITICAL}"
    # Issue #1781: lifecycle traffic must not be counted as an unresolved
    # failure by R1/R2, so non-failure callers classify themselves. Default is
    # 'actionable' (on the helper, gotcha #105) so every failure site — which
    # must keep paging — needs no change.
    local outcome="${3:-actionable}"
    if [[ -n "$TELEGRAM_BOT_TOKEN" && -n "$TELEGRAM_CHAT_ID" ]]; then
        if ! TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
            "$SCRIPT_DIR/notify.sh" \
            --type weekend_winner_refresh_alert --subject winner_refresh --severity "$sev" \
            --source scripts/weekend_winner_refresh.sh --message "$msg" \
            --outcome "$outcome" \
            --parse-mode HTML --timeout 30; then
            log "ERROR: Telegram delivery failed; notification not delivered"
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
json_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\n\r\t'
}
systemctl_user() { "$SYSTEMCTL" --user "$@"; }

log "Refresh configuration: workers=${WORKERS} include_archived=${INCLUDE_ARCHIVED} timeout=${REFRESH_TIMEOUT}s"

# One run_id per sweep, stamped before anything can exclude an instrument, so the
# preflight record and the outcome record join.
RUN_ID="$(date -u '+%Y%m%dT%H%M%SZ')-$$"
COHORT_TOTAL=""
COHORT_EXCLUDED=""
COHORT_COVERED=""
COHORT_WINNERS_TOTAL=""
REFRESH_TOTAL=0
SURVIVING_CSV=""
EXCLUDED_SYMBOLS=()
EXCLUDED_REASONS=()
record_coverage() {
    local phase="$1" outcome="$2" refreshed="$3"
    local entries="" i
    mkdir -p "$(dirname "$COVERAGE_LEDGER")" 2>/dev/null || true
    for ((i = 0; i < ${#EXCLUDED_SYMBOLS[@]}; i++)); do
        [[ -n "$entries" ]] && entries+=","
        entries+="{\"symbol\":\"$(json_escape "${EXCLUDED_SYMBOLS[i]}")\",\"reason\":\"$(json_escape "${EXCLUDED_REASONS[i]}")\"}"
    done
    if ! printf '{"run_id":"%s","recorded_at":"%s","phase":"%s","outcome":"%s","instruments_total":%s,"instruments_covered":%s,"instruments_excluded":%s,"instruments_covered_list":"%s","excluded":[%s],"winners_targeted":%s,"winners_refreshed":%s,"cohort_winners_total":%s}\n' \
        "$RUN_ID" "$(timestamp)" "$phase" "$outcome" \
        "${COHORT_TOTAL:-0}" "${COHORT_COVERED:-0}" "${COHORT_EXCLUDED:-0}" \
        "$(json_escape "$SURVIVING_CSV")" "$entries" \
        "${REFRESH_TOTAL:-0}" "${refreshed:-0}" "${COHORT_WINNERS_TOTAL:-0}" >>"$COVERAGE_LEDGER" 2>>"$WORK_LOG"; then
        log "WARNING: could not append the ${phase} coverage record to $COVERAGE_LEDGER"
    fi
}

WATCHDOG_PID=""
stop_watchdog() {
    if [[ -n "$WATCHDOG_PID" ]]; then
        kill "$WATCHDOG_PID" 2>/dev/null || true
        wait "$WATCHDOG_PID" 2>/dev/null || true
        WATCHDOG_PID=""
    fi
}

ENGINE_WAS_RUNNING=false
DISRUPTIVE_RUN_STARTED=false
PREFLIGHT_FAILURE_REPORTED=false
cleanup_and_restart_engine() {
    local exit_code=$?
    local restart_exit=0 attempt ENGINE_STATE ENGINE_STATE_EXIT
    trap - EXIT
    stop_watchdog
    if [[ "$DISRUPTIVE_RUN_STARTED" == "true" && "$ENGINE_WAS_RUNNING" == "true" ]]; then
        log "Restarting $ENGINE_UNIT..."
        systemctl_user start "$ENGINE_UNIT" 2>>"$WORK_LOG" || restart_exit=$?
        if [[ "$restart_exit" -eq 0 ]]; then
            for ((attempt = 1; attempt <= QUIESCE_ATTEMPTS; attempt++)); do
                ENGINE_STATE=""
                ENGINE_STATE_EXIT=0
                ENGINE_STATE="$(systemctl_user show "$ENGINE_UNIT" -p ActiveState --value 2>>"$WORK_LOG")" || ENGINE_STATE_EXIT=$?
                if [[ "$ENGINE_STATE_EXIT" -eq 0 && "$ENGINE_STATE" == "active" ]]; then
                    break
                fi
                sleep "$QUIESCE_SLEEP"
            done
            if [[ "${ENGINE_STATE:-}" != "active" || "$ENGINE_STATE_EXIT" -ne 0 ]]; then
                restart_exit=1
                log "ERROR: $ENGINE_UNIT restart did not become active (exit $ENGINE_STATE_EXIT, state=${ENGINE_STATE:-unknown})"
            fi
        else
            log "ERROR: $ENGINE_UNIT restart failed (exit $restart_exit)"
        fi
        if [[ "$restart_exit" -ne 0 ]]; then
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
# Checked before the locks and again after them (#1872): a catch-up run that waited
# out the daily sweep must not start a second full-population pass behind it.
skip_if_recently_completed() {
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
}
skip_if_recently_completed
trap 'log "Received SIGTERM"; exit 143' TERM
trap 'log "Received SIGINT"; exit 130' INT

# A skip is only harmless while the last full-coverage sweep is still fresh; once it is
# older than STALE_ALERT_HOURS (or there has never been one) the skip itself is the
# failure and must page instead of exiting 0 into silence (#1872).
skip_for_lock() {
    local holder="$1" lock_path="$2" marker_mtime="" age_hours="never"
    log "SKIPPED: ${holder} held $lock_path for ${LOCK_WAIT_SECONDS}s"
    # Partial sweeps also rewrite the marker; only a full-coverage one proves freshness.
    if [[ -e "$COMPLETION_MARKER" ]] && grep -q '"coverage":"full"' "$COMPLETION_MARKER" 2>/dev/null; then
        marker_mtime="$(stat -c %Y "$COMPLETION_MARKER" 2>/dev/null || stat -f %m "$COMPLETION_MARKER" 2>/dev/null)"
    fi
    if [[ "$marker_mtime" =~ ^[0-9]+$ ]]; then
        if (( $(date +%s) - marker_mtime < STALE_ALERT_HOURS * 3600 )); then
            exit 0
        fi
        age_hours="$(awk -v seconds="$(( $(date +%s) - marker_mtime ))" 'BEGIN { printf "%.1f", seconds / 3600 }')h"
    fi
    log "ERROR: winner refresh starved by ${holder}; last full-population sweep: ${age_hours} ago (threshold ${STALE_ALERT_HOURS}h)"
    if send_telegram "❌ <b>Weekend Refresh STARVED</b>%0A$(html_escape "$holder") held <code>$(html_escape "$lock_path")</code> for ${LOCK_WAIT_SECONDS}s. Last full-population sweep: ${age_hours} ago (threshold ${STALE_ALERT_HOURS}h). Engine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit 75
}

# Hold both locks for the process lifetime. Pathnames are not cleanup targets;
# closing these descriptors releases the kernel-owned locks.
exec 8>"$WEEKEND_LOCK"
if ! flock -w "$LOCK_WAIT_SECONDS" 8; then
    skip_for_lock "another weekend/discovery refresh" "$WEEKEND_LOCK"
fi
exec 9>"$NIGHTLY_LOCK"
if ! flock -w "$LOCK_WAIT_SECONDS" 9; then
    skip_for_lock "nightly batch" "$NIGHTLY_LOCK"
fi
skip_if_recently_completed

# Exact --all population follows INCLUDE_ARCHIVED and includes winners whose instrument
# is now inactive. Query failure and an empty cohort are fatal.
if [[ "$INCLUDE_ARCHIVED" == "true" ]]; then
    INCLUDE_ARCHIVED_ARGS=(--include-archived)
    COHORT_STATUS_PREDICATE="WHERE TRUE"
    COHORT_POPULATION_LABEL="archived included"
else
    INCLUDE_ARCHIVED_ARGS=()
    COHORT_STATUS_PREDICATE="WHERE status != 'archived'"
    COHORT_POPULATION_LABEL="non-archived only"
fi
COHORT_SQL="SELECT DISTINCT split_part(instrument_id, '.', 1) FROM winners ${COHORT_STATUS_PREDICATE} ORDER BY 1"
COHORT_SYMBOLS=""
QUERY_EXIT=0
COHORT_SYMBOLS="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc "$COHORT_SQL" 2>>"$WORK_LOG")" || QUERY_EXIT=$?
if [[ "$QUERY_EXIT" -ne 0 || -z "${COHORT_SYMBOLS//[[:space:]]/}" ]]; then
    log "ERROR: cache preflight could not load the winner cohort (${COHORT_POPULATION_LABEL}; exit $QUERY_EXIT)"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0ACould not query the winner cohort (${COHORT_POPULATION_LABEL}; exit ${QUERY_EXIT}). Engine was not touched."; then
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
import os
import sys
import time
from pathlib import Path

import pandas as pd

cache_dir = Path(sys.argv[1])
hard_floor = float(sys.argv[2])
warn_floor = float(sys.argv[3])
max_mtime_hours = float(sys.argv[4])
symbols = sys.argv[5:]
exclusions = []
warnings = []
mtimes = []
surviving = []
global_fatals = []

for symbol in symbols:
    path = cache_dir / f"{symbol}_stitched.parquet"
    if not path.is_file():
        exclusions.append((symbol, f"missing {path.name}"))
        continue
    try:
        frame = pd.read_parquet(path, columns=[])
        if len(frame.index) == 0:
            raise ValueError("empty parquet")
        index = pd.to_datetime(frame.index, utc=True, errors="raise")
        span_days = (index.max() - index.min()).total_seconds() / 86400
        file_mtime = path.stat().st_mtime
    except Exception as exc:
        exclusions.append((symbol, f"unreadable {path.name}: {exc}"))
        continue
    if span_days < hard_floor:
        exclusions.append((symbol, f"span {span_days:.1f}d is below hard floor {hard_floor:.1f}d"))
    else:
        surviving.append(symbol)
        # Only SURVIVING files feed the global freshness check. Counting the mtime of an
        # excluded file would let one freshly-written but too-short parquet hold max(mtimes)
        # current while every instrument actually being scored is stale, so the global
        # fail-closed gate would pass on data none of the refreshed instruments use.
        mtimes.append(file_mtime)
        if span_days < warn_floor:
            warnings.append(f"{symbol}: span {span_days:.1f}d is below target {warn_floor:.1f}d")
        else:
            print(f"OK|{symbol}|span={span_days:.1f}d")

if mtimes:
    newest_age_hours = (time.time() - max(mtimes)) / 3600
    if newest_age_hours >= max_mtime_hours:
        global_fatals.append(
            f"newest cohort parquet is {newest_age_hours:.1f}h old "
            f"(must be <{max_mtime_hours:.1f}h)"
        )
    else:
        print(f"OK|newest-cache|age={newest_age_hours:.1f}h")
else:
    global_fatals.append("no surviving cohort parquet files")

for warning in warnings:
    print(f"WARNING|{warning}")
for symbol, reason in exclusions:
    print(f"EXCLUDE|{symbol}|{reason}")
for error in global_fatals:
    print(f"ERROR|{error}")
print(f"SURVIVING|{','.join(surviving)}")
print(f"COHORT|{len(symbols)}|{len(exclusions)}")
# Exit via os._exit after an explicit flush: pandas→pyarrow 24 C++ thread-pool
# teardown has a race at interpreter shutdown that aborts the process AFTER the
# verdict is on the wire ("terminate called without an active exception", exit
# 134 — issue #1762), and the wrapper then fails closed on a verdict that
# passed. Skipping interpreter teardown removes the race for this short-lived
# reader; nothing here needs atexit handlers or object destructors.
sys.stdout.flush()
sys.stderr.flush()
os._exit(1 if global_fatals else 0)
PY
)" || PREFLIGHT_EXIT=$?

SURVIVING_CSV=""
COHORT_TOTAL=""
COHORT_EXCLUDED=""
EXCLUDED_DETAILS=()
PREFLIGHT_VERDICT_INVALID=false
PREFLIGHT_FATAL_REPORTED=false
while IFS= read -r line; do
    [[ -n "$line" ]] && log "Cache preflight: $line"
    case "$line" in
        ERROR\|*) PREFLIGHT_FATAL_REPORTED=true ;;
        EXCLUDE\|*)
            exclusion="${line#EXCLUDE|}"
            exclusion_symbol="${exclusion%%|*}"
            exclusion_reason="${exclusion#*|}"
            if [[ -z "$exclusion_symbol" || "$exclusion_reason" == "$exclusion" ]]; then
                PREFLIGHT_VERDICT_INVALID=true
            else
                EXCLUDED_DETAILS+=("$exclusion_symbol: $exclusion_reason")
                EXCLUDED_SYMBOLS+=("$exclusion_symbol")
                EXCLUDED_REASONS+=("$exclusion_reason")
            fi
            ;;
        SURVIVING\|*) SURVIVING_CSV="${line#SURVIVING|}" ;;
        COHORT\|*)
            cohort_counts="${line#COHORT|}"
            COHORT_TOTAL="${cohort_counts%%|*}"
            COHORT_EXCLUDED="${cohort_counts#*|}"
            [[ "$COHORT_EXCLUDED" == "$cohort_counts" ]] && PREFLIGHT_VERDICT_INVALID=true
            ;;
    esac
done <<<"$PREFLIGHT_OUTPUT"
# Judge the preflight by its EMITTED VERDICT, not its exit code alone (issue
# #1762): the reader can complete a full PASS verdict and still die with a
# non-zero exit in native teardown. A complete PASS verdict is only trusted
# when every structural marker is present and no fatal was reported — a crash
# that loses buffered output, or any ERROR| line, fails CLOSED below exactly
# as before. The wrapper refreshes on verdict evidence, never on absence of it.
if [[ "$PREFLIGHT_EXIT" -ne 0 ]]; then
    if [[ "$PREFLIGHT_FATAL_REPORTED" == "true" || "$PREFLIGHT_VERDICT_INVALID" == "true" \
        || ! "$COHORT_TOTAL" =~ ^[0-9]+$ || ! "$COHORT_EXCLUDED" =~ ^[0-9]+$ \
        || "$COHORT_TOTAL" -eq 0 || "$COHORT_EXCLUDED" -gt "$COHORT_TOTAL" \
        || -z "$SURVIVING_CSV" ]]; then
        log "ERROR: cache preflight failed (exit $PREFLIGHT_EXIT); engine was not queried or stopped"
        if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0AExit code: ${PREFLIGHT_EXIT}.%0A<pre>$(html_escape "$PREFLIGHT_OUTPUT")</pre>%0AEngine was not touched."; then
            PREFLIGHT_FAILURE_REPORTED=true
        fi
        exit "$PREFLIGHT_EXIT"
    fi
    log "WARNING: cache preflight process aborted (exit $PREFLIGHT_EXIT) AFTER emitting a complete PASS verdict; proceeding on the emitted verdict"
    send_telegram "⚠️ <b>Weekend Refresh: preflight aborted after PASS verdict</b>%0AExit code: ${PREFLIGHT_EXIT}.%0ASweep proceeding on the emitted verdict — the crash itself needs investigation." WARNING || true
fi
if [[ "$PREFLIGHT_VERDICT_INVALID" == "true" || ! "$COHORT_TOTAL" =~ ^[0-9]+$ || ! "$COHORT_EXCLUDED" =~ ^[0-9]+$ || "$COHORT_TOTAL" -eq 0 || "$COHORT_EXCLUDED" -gt "$COHORT_TOTAL" || ! "$MAX_EXCLUDED_PCT" =~ ^[0-9]+$ ]]; then
    log "ERROR: cache preflight emitted an invalid verdict; engine was not queried or stopped"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0AInvalid cache preflight verdict. Engine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit 1
fi
EXCLUDED_PCT=$(( COHORT_EXCLUDED * 100 / COHORT_TOTAL ))
COHORT_COVERED=$(( COHORT_TOTAL - COHORT_EXCLUDED ))
EXCLUDED_SUMMARY="none"
if [[ "${#EXCLUDED_DETAILS[@]}" -gt 0 ]]; then
    EXCLUDED_SUMMARY="$(IFS='; '; echo "${EXCLUDED_DETAILS[*]}")"
    log "WARNING: excluding ${EXCLUDED_SUMMARY} (${COHORT_EXCLUDED}/${COHORT_TOTAL}, ${EXCLUDED_PCT}%)"
fi
if [[ -z "$SURVIVING_CSV" ]]; then
    log "ERROR: cache preflight left no surviving instruments; engine was not queried or stopped"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0ANo surviving instruments after exclusions: <pre>$(html_escape "$EXCLUDED_SUMMARY")</pre>%0AEngine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit 1
fi
# SURVIVING_CSV is interpolated into the watchdog's cohort-sizing SQL below, so constrain it to
# the instrument-root alphabet before it is trusted anywhere.
if [[ ! "$SURVIVING_CSV" =~ ^[A-Za-z0-9_]+(,[A-Za-z0-9_]+)*$ ]]; then
    log "ERROR: cache preflight returned a malformed surviving cohort ('${SURVIVING_CSV}'); engine was not queried or stopped"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0AMalformed surviving cohort: <pre>$(html_escape "$SURVIVING_CSV")</pre>%0AEngine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit 1
fi
# The ceiling must be measured in WINNERS, not instrument roots. Roots carry wildly unequal
# populations — ES and NQ alone hold ~2,600 of ~28,000 winners (archived included, the
# default population since #1343; ~20,000 non-archived) — so a root-share
# ceiling would happily pass a sweep that skipped most of the population and then write a
# completion marker as if it were full. Size both cohorts here, BEFORE the engine is touched,
# so the gate and the watchdog denominator come from the same measurement.
count_stale_winners() {
    # Must mirror the scorer's own selection exactly (bulk_refresh_winners.py --all):
    # same archived predicate (INCLUDE_ARCHIVED) and same stale key (recent_score_at,
    # default --stale-days 1) — otherwise the exclusion ceiling and the watchdog
    # denominator are measured against a different population than the one refreshed.
    local predicate="$1" raw
    raw="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc \
        "SELECT count(*) FROM winners ${COHORT_STATUS_PREDICATE}
         AND (recent_score_at IS NULL OR recent_score_at < NOW() - INTERVAL '1 days')${predicate}" \
        2>>"$WORK_LOG")" || return 1
    raw="${raw//[[:space:]]/}"
    [[ "$raw" =~ ^[0-9]+$ ]] || return 1
    printf '%s' "$raw"
}
# Winners this run actually re-scored, measured from the rows the scorer wrote rather
# than inferred from "the process exited 0" (issue #1342 AC5). No EXTRACT() here — the
# progress watchdog's two-column query is a different consumer.
count_refreshed_winners() {
    local raw
    raw="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc \
        "SELECT count(*) FROM winner_score_history
         WHERE trigger_type = 'weekly' AND computed_at >= '${REFRESH_START_TIMESTAMP}'" \
        2>>"$WORK_LOG")" || return 1
    raw="${raw//[[:space:]]/}"
    [[ "$raw" =~ ^[0-9]+$ ]] || return 1
    printf '%s' "$raw"
}
COHORT_WINNERS_TOTAL=""
COHORT_WINNERS_TOTAL="$(count_stale_winners "")" || COHORT_WINNERS_TOTAL=""
REFRESH_TOTAL="$(count_stale_winners " AND split_part(instrument_id, '.', 1) = ANY(string_to_array('${SURVIVING_CSV}', ','))")" || REFRESH_TOTAL=""
if ! [[ "$COHORT_WINNERS_TOTAL" =~ ^[0-9]+$ && "$REFRESH_TOTAL" =~ ^[0-9]+$ && "$COHORT_WINNERS_TOTAL" -gt 0 && "$REFRESH_TOTAL" -le "$COHORT_WINNERS_TOTAL" ]]; then
    # A gate that cannot measure must fail CLOSED. Falling back to the coarse instrument-root
    # share would let a transient DB fault stop the engine and refresh a cohort excluding far
    # more of the population than the ceiling allows — the exact silent-partial-coverage failure
    # #1276 exists to prevent. The Sat/Sun catch-up retries, so aborting costs hours, not a week.
    log "ERROR: could not size the winner cohort (total='${COHORT_WINNERS_TOTAL:-empty}', surviving='${REFRESH_TOTAL:-empty}'); engine was not queried or stopped"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0ACould not size the winner cohort, so the exclusion ceiling cannot be enforced. Engine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit 1
fi
EXCLUDED_WINNERS=$(( COHORT_WINNERS_TOTAL - REFRESH_TOTAL ))
EXCLUDED_WINNER_PCT=$(( EXCLUDED_WINNERS * 100 / COHORT_WINNERS_TOTAL ))
log "Refresh cohort size: ${REFRESH_TOTAL}/${COHORT_WINNERS_TOTAL} stale winners (${COHORT_POPULATION_LABEL}; ${EXCLUDED_WINNER_PCT}% excluded by winner count) across ${SURVIVING_CSV}"
# Record coverage BEFORE the exclusion ceiling can abort the run: an aborted sweep is
# exactly the case where "which instruments were dropped, and why" has to survive.
record_coverage preflight planned 0
# Compare products rather than the rounded-down percentage: 26/101 excluded floors to 25 and
# would slip under a 25% ceiling despite a true rate of 25.74%.
if (( EXCLUDED_WINNERS * 100 > MAX_EXCLUDED_PCT * COHORT_WINNERS_TOTAL )); then
    log "ERROR: excluded winner share ${EXCLUDED_WINNER_PCT}% (${EXCLUDED_WINNERS}/${COHORT_WINNERS_TOTAL}) exceeds ceiling ${MAX_EXCLUDED_PCT}%; engine was not queried or stopped"
    if send_telegram "❌ <b>Weekend Refresh PREFLIGHT FAILED</b>%0AExcluded ${EXCLUDED_WINNERS} winners (${EXCLUDED_WINNER_PCT}%), above the ${MAX_EXCLUDED_PCT}% ceiling.%0AInstruments: <pre>$(html_escape "$EXCLUDED_SUMMARY")</pre>%0AEngine was not touched."; then
        PREFLIGHT_FAILURE_REPORTED=true
    fi
    exit 1
fi

log "Weekend Winner Refresh — cache preflight passed; instruments covered ${COHORT_COVERED} of ${COHORT_TOTAL}; surviving cohort: $SURVIVING_CSV"
send_telegram "🚀 <b>Weekend Winner Refresh STARTING</b>%0AInstruments covered ${COHORT_COVERED} of ${COHORT_TOTAL} (${EXCLUDED_PCT}% excluded)%0ACohort: $(html_escape "$SURVIVING_CSV")%0AExcluded: $(html_escape "$EXCLUDED_SUMMARY")%0ATargeting ${REFRESH_TOTAL} of ${COHORT_WINNERS_TOTAL} stale winners. Sequence: stop engine → refresh → restart engine" INFO 'lifecycle_start'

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

watchdog() {
    # run_epoch drives elapsed/rate/ETA arithmetic; run_stamp is the SQL-literal form of the
    # same instant and is ONLY ever interpolated into the query. Keep them distinct — feeding
    # the timestamp string into $(( )) aborts the whole watchdog on its first poll.
    local run_epoch="$1" run_stamp="$2" total="$3" last_heartbeat=0 stalled=false
    local query_output="" query_exit=0 processed="" since_commit="" now=0 elapsed=0 rate="" eta=""
    while true; do
        query_exit=0
        query_output="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc "SELECT count(*), COALESCE(EXTRACT(EPOCH FROM (NOW() - MAX(computed_at)))::bigint, -1) FROM winner_score_history WHERE trigger_type = 'weekly' AND computed_at >= '${run_stamp}'" 2>>"$WORK_LOG")" || query_exit=$?
        if [[ "$query_exit" -ne 0 || ! "$query_output" =~ ^[[:space:]]*[0-9]+\|[-]?[0-9]+[[:space:]]*$ ]]; then
            log "ERROR: refresh watchdog progress query failed (exit $query_exit, output=${query_output:-empty}); refresh continues"
        else
            query_output="${query_output//[[:space:]]/}"
            processed="${query_output%%|*}"
            since_commit="${query_output#*|}"
            now="$(date +%s)"
            elapsed=$(( now - run_epoch ))
            rate="$(awk -v done="$processed" -v seconds="$elapsed" 'BEGIN { printf "%.1f", done * 60 / (seconds > 0 ? seconds : 1) }')"
            eta="unknown"
            if (( total > processed && processed > 0 )); then
                eta="$(awk -v remaining="$((total - processed))" -v done="$processed" -v seconds="$elapsed" 'BEGIN { printf "%.1fm", remaining * seconds / done / 60 }')"
            elif (( total == processed )); then
                eta="0.0m"
            fi
            log "Refresh watchdog: processed ${processed}/${total}; rate ${rate} winners/min; ETA ${eta}; last commit ${since_commit}s ago"
            if (( now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS )); then
                send_telegram "ℹ️ <b>Weekend Refresh heartbeat</b>%0AProcessed ${processed}/${total}; ${rate} winners/min; ETA ${eta}." INFO 'lifecycle_progress' || true
                last_heartbeat="$now"
            fi
            # since_commit is -1 until the run's FIRST winner commits. Falling back to elapsed
            # keeps a refresh that hangs before writing anything from being invisible to the
            # stall detector — that hang is exactly the failure mode the timeout used to catch.
            if (( since_commit < 0 )); then
                since_commit="$elapsed"
            fi
            if (( since_commit > STALL_MINUTES * 60 )); then
                if [[ "$stalled" != "true" ]]; then
                    send_telegram "⚠️ <b>Weekend Refresh STALL</b>%0ANo weekly score commit for ${since_commit}s; refresh remains running." WARNING || true
                    stalled=true
                fi
            else
                stalled=false
            fi
        fi
        sleep "$WATCHDOG_INTERVAL_SECONDS"
    done
}

mkdir -p "$STATE_DIR"
# Numeric tunables were validated at the top of the script, before the engine could be stopped.
if [[ "$REFRESH_TIMEOUT" -eq 0 ]]; then
    log "Starting bulk_refresh_winners.py --all with $WORKERS workers (unbounded)"
else
    log "Starting bulk_refresh_winners.py --all with $WORKERS workers (timeout ${REFRESH_TIMEOUT}s)"
fi
REFRESH_START=$(date +%s)
REFRESH_START_TIMESTAMP="$(date -u '+%Y-%m-%d %H:%M:%S+00')"
# REFRESH_TOTAL was measured before the engine was stopped, alongside the exclusion ceiling.
if (( WATCHDOG_INTERVAL_SECONDS > 0 )); then
    watchdog "$REFRESH_START" "$REFRESH_START_TIMESTAMP" "$REFRESH_TOTAL" &
    WATCHDOG_PID=$!
fi
# Run the scorer in the BACKGROUND and `wait` on it rather than calling it in the foreground.
# Bash defers trapped signals until a foreground command finishes, so with an unbounded ~30h
# run a `systemctl stop` (KillMode=mixed → SIGTERM to this shell only) would be swallowed until
# TimeoutStopSec expired and systemd SIGKILLed the whole cgroup — skipping the EXIT trap and
# leaving the trading engine stopped. `wait` IS interruptible, so the TERM handler below runs
# promptly, kills the scorer, and lets cleanup_and_restart_engine bring the engine back.
run_refresh() {
    if [[ "$REFRESH_TIMEOUT" -eq 0 ]]; then
        "$PYTHON" "$SCRIPT_DIR/bulk_refresh_winners.py" \
            --all --workers "$WORKERS" --trigger weekly --instruments "$SURVIVING_CSV" --stale-first \
            ${INCLUDE_ARCHIVED_ARGS[@]+"${INCLUDE_ARCHIVED_ARGS[@]}"} \
            2>&1 | tee "$REFRESH_LOG" | tail -300 >>"$WORK_LOG"
    else
        timeout "$REFRESH_TIMEOUT" "$PYTHON" "$SCRIPT_DIR/bulk_refresh_winners.py" \
            --all --workers "$WORKERS" --trigger weekly --instruments "$SURVIVING_CSV" --stale-first \
            ${INCLUDE_ARCHIVED_ARGS[@]+"${INCLUDE_ARCHIVED_ARGS[@]}"} \
            2>&1 | tee "$REFRESH_LOG" | tail -300 >>"$WORK_LOG"
    fi
    exit "${PIPESTATUS[0]}"
}
# Enable job control so the backgrounded scorer lands in its OWN process group (PGID ==
# REFRESH_PID). Signalling only the subshell PID would leave `timeout`, python, its worker pool,
# `tee` and `tail` alive — cleanup would then restart the engine while the scorer kept running
# and writing. Killing the negative PID signals the whole group.
set -m
run_refresh &
REFRESH_PID=$!
set +m
stop_refresh() {
    [[ -n "$REFRESH_PID" ]] || return 0
    kill -TERM -- "-$REFRESH_PID" 2>/dev/null || kill -TERM "$REFRESH_PID" 2>/dev/null || true
    # Give the pool a moment to unwind, then make sure nothing in the group survives.
    local waited=0
    while (( waited < 30 )) && kill -0 -- "-$REFRESH_PID" 2>/dev/null; do
        sleep 1
        waited=$(( waited + 1 ))
    done
    # Only escalate if the ORIGINAL group is still alive. An unconditional group SIGKILL can
    # land on an unrelated process group if TERM already emptied this one and the PGID was
    # recycled in between.
    if kill -0 -- "-$REFRESH_PID" 2>/dev/null; then
        kill -KILL -- "-$REFRESH_PID" 2>/dev/null || true
    fi
}
trap 'log "Received SIGTERM; stopping refresh"; stop_refresh; exit 143' TERM
trap 'log "Received SIGINT; stopping refresh"; stop_refresh; exit 130' INT
REFRESH_EXIT=0
wait "$REFRESH_PID" || REFRESH_EXIT=$?
REFRESH_PID=""
trap 'log "Received SIGTERM"; exit 143' TERM
trap 'log "Received SIGINT"; exit 130' INT
stop_watchdog
REFRESH_MIN=$(( ($(date +%s) - REFRESH_START) / 60 ))

REFRESHED_WINNERS="$(count_refreshed_winners)" || REFRESHED_WINNERS="unknown"

if [[ "$REFRESH_EXIT" -ne 0 ]]; then
    record_coverage outcome failed "$([[ "$REFRESHED_WINNERS" =~ ^[0-9]+$ ]] && printf '%s' "$REFRESHED_WINNERS" || printf 0)"
    if [[ "$REFRESH_EXIT" -eq 124 ]]; then
        log "ERROR: full-population refresh timed out after ${REFRESH_MIN}m"
        if send_telegram "❌ <b>Weekend Refresh FAILED: timed out</b>%0ARefresh exceeded the explicit ${REFRESH_TIMEOUT}s timeout after ${REFRESH_MIN}m."; then PREFLIGHT_FAILURE_REPORTED=true; fi
    elif [[ "$REFRESH_EXIT" -ge 128 ]]; then
        REFRESH_SIGNAL=$(( REFRESH_EXIT - 128 ))
        log "ERROR: full-population refresh was killed by signal ${REFRESH_SIGNAL} after ${REFRESH_MIN}m"
        if send_telegram "❌ <b>Weekend Refresh FAILED: killed by signal</b>%0ASignal ${REFRESH_SIGNAL} after ${REFRESH_MIN}m."; then PREFLIGHT_FAILURE_REPORTED=true; fi
    else
        log "ERROR: full-population refresh failed after ${REFRESH_MIN}m (exit $REFRESH_EXIT)"
        if send_telegram "❌ <b>Weekend Refresh FAILED: process error</b>%0AExit ${REFRESH_EXIT} after ${REFRESH_MIN}m."; then PREFLIGHT_FAILURE_REPORTED=true; fi
    fi
    exit "$REFRESH_EXIT"
fi

# A sweep that skipped instruments is NOT a completed full-population refresh and must
# not be reportable as one (issue #1342 AC5). The marker still gets written — the Sat/Sun
# catch-up window is keyed on it — but it now carries the coverage verdict, and the
# notification headline states partial coverage instead of a bare green check.
if (( COHORT_EXCLUDED > 0 )); then
    COVERAGE_OUTCOME="partial"
    COMPLETION_SEVERITY="WARNING"
    COMPLETION_HEADLINE="⚠️ <b>Weekend Winner Refresh PARTIAL — ${COHORT_EXCLUDED} instrument(s) skipped</b>"
else
    COVERAGE_OUTCOME="full"
    COMPLETION_SEVERITY="INFO"
    COMPLETION_HEADLINE="✅ <b>Weekend Winner Refresh COMPLETE — full population</b>"
fi
record_coverage outcome "$COVERAGE_OUTCOME" "$([[ "$REFRESHED_WINNERS" =~ ^[0-9]+$ ]] && printf '%s' "$REFRESHED_WINNERS" || printf 0)"
printf '{"run_id":"%s","completed_at":"%s","coverage":"%s","instruments_covered":%s,"instruments_total":%s,"winners_refreshed":"%s"}\n' \
    "$RUN_ID" "$(timestamp)" "$COVERAGE_OUTCOME" "$COHORT_COVERED" "$COHORT_TOTAL" "$REFRESHED_WINNERS" \
    >"$COMPLETION_MARKER" 2>>"$WORK_LOG" || touch "$COMPLETION_MARKER"
log "Weekend winner refresh finished ${COVERAGE_OUTCOME} coverage in ${REFRESH_MIN}m: instruments covered ${COHORT_COVERED} of ${COHORT_TOTAL} (${COHORT_EXCLUDED} excluded), winners refreshed ${REFRESHED_WINNERS} of ${REFRESH_TOTAL} targeted (${COHORT_WINNERS_TOTAL} stale in full population); coverage recorded in ${COVERAGE_LEDGER} under run ${RUN_ID}"
send_telegram "${COMPLETION_HEADLINE}%0AInstruments covered ${COHORT_COVERED} of ${COHORT_TOTAL} (${EXCLUDED_PCT}% excluded) in ${REFRESH_MIN}m%0AWinners refreshed: ${REFRESHED_WINNERS} of ${REFRESH_TOTAL} targeted (${COHORT_WINNERS_TOTAL} stale in full population)%0AExcluded: $(html_escape "$EXCLUDED_SUMMARY")%0ACoverage ledger: ${COVERAGE_LEDGER} run ${RUN_ID}. Engine restart follows." "$COMPLETION_SEVERITY" 'lifecycle_success'
exit 0
