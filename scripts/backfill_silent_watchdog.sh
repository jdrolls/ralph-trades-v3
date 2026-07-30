#!/bin/bash
# Active-instrument parquet coverage watchdog (issues #223, #1199, #1342).
#
# Every active symbol is authoritative: one globally fresh file cannot hide a
# thin, stale-ended, missing, or unreadable sibling cache.
#
# Suppression carries MAGNITUDE (issue #1342). The pre-#1342 fingerprint hashed a
# per-symbol boolean (`SYM:thin`), so a symbol degrading 299d → 27d produced an
# identical fingerprint and was suppressed — the worst days of a three-week
# live-money outage were silent while a mild residual set later fired. State is
# now a JSON snapshot of the last ALERTED bands and spans, and the run re-alerts
# on severity change, span loss, hard-floor persistence, or a heartbeat.
#
# Severity bands (worst wins per symbol):
#   target   — span below RALPH_MIN_SPAN_DAYS (the coverage target)   → WARNING
#   degraded — span below RALPH_DEGRADED_SPAN_DAYS                    → WARNING
#   critical — span below RALPH_HARD_FLOOR_SPAN_DAYS (the floor that  → CRITICAL
#              excludes the instrument from the weekend sweep), or a
#              missing/unreadable parquet
# A symbol backing an enabled live_strategies seat escalates ONE band and names
# its seat + account, so a money-path instrument can never be reported as a
# cosmetic shortfall.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
CACHE_DIR="${RALPH_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
STATE_DIR="${RALPH_STATE_DIR:-${HOME}/.ralph-state}"
STATE_FILE="${RALPH_WATCHDOG_STATE_FILE:-$STATE_DIR/backfill-silent-alerted-at}"
PSQL="${RALPH_WATCHDOG_PSQL:-psql}"
PYTHON="${RALPH_WATCHDOG_PYTHON:-$ENGINE_DIR/.venv/bin/python}"
# The decision module is stdlib-only, so it can run under any real interpreter. Kept
# separately overridable so a stub harness can fake the pandas measurement step while
# still exercising the REAL suppression logic.
DECIDE_PYTHON="${RALPH_WATCHDOG_DECIDE_PYTHON:-$PYTHON}"
MIN_SPAN_DAYS="${RALPH_MIN_SPAN_DAYS:-300}"
DEGRADED_SPAN_DAYS="${RALPH_DEGRADED_SPAN_DAYS:-120}"
# Keep this aligned with WEEKEND_REFRESH_HARD_FLOOR_DAYS: the number that drops an
# instrument out of the weekend sweep is the number that must page.
HARD_FLOOR_SPAN_DAYS="${RALPH_HARD_FLOOR_SPAN_DAYS:-60}"
MAX_DATA_END_AGE_DAYS="${RALPH_MAX_DATA_END_AGE_DAYS:-3}"
# Re-alert when a symbol loses this many days of span versus the last ALERTED
# snapshot, even if its band did not change.
SPAN_DROP_DAYS="${RALPH_WATCHDOG_SPAN_DROP_DAYS:-30}"
# Re-surface a persistent WARNING-tier outage after this many consecutive
# suppressed runs (0 disables). The timer is daily, so 7 ≈ weekly.
HEARTBEAT_RUNS="${RALPH_WATCHDOG_HEARTBEAT_RUNS:-7}"
# CRITICAL and escalation-blind runs re-fire no more often than this. 20h (not
# 24h) so a fixed-time daily timer never skips a day to clock jitter.
CRITICAL_REFIRE_HOURS="${RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS:-20}"
# Which enabled live_strategies roles escalate. Default `live` = the money path;
# the ~75 enabled `bench` (forward-test) seats are deliberately excluded because
# escalating them would re-create the alert fatigue this issue exists to remove.
SEAT_ROLES="${RALPH_WATCHDOG_SEAT_ROLES:-live}"

for _setting in RALPH_MIN_SPAN_DAYS:MIN_SPAN_DAYS RALPH_DEGRADED_SPAN_DAYS:DEGRADED_SPAN_DAYS \
    RALPH_HARD_FLOOR_SPAN_DAYS:HARD_FLOOR_SPAN_DAYS RALPH_MAX_DATA_END_AGE_DAYS:MAX_DATA_END_AGE_DAYS \
    RALPH_WATCHDOG_SPAN_DROP_DAYS:SPAN_DROP_DAYS RALPH_WATCHDOG_HEARTBEAT_RUNS:HEARTBEAT_RUNS \
    RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS:CRITICAL_REFIRE_HOURS; do
    _env_name="${_setting%%:*}"
    _var_name="${_setting#*:}"
    # Reject `nan`/`inf`/garbage: Python's float() accepts them and would silently
    # disable a band comparison, turning this watchdog back into a silent one.
    if ! [[ "${!_var_name}" =~ ^(0|[1-9][0-9]*)(\.[0-9]+)?$ ]]; then
        echo "FATAL: ${_env_name} must be a non-negative number (got '${!_var_name}')" >&2
        exit 1
    fi
done
unset _setting _env_name _var_name
if [[ ! "$SEAT_ROLES" =~ ^[a-z_]+(,[a-z_]+)*$ ]]; then
    echo "FATAL: RALPH_WATCHDOG_SEAT_ROLES must be comma-separated lowercase role names (got '$SEAT_ROLES')" >&2
    exit 1
fi

mkdir -p "$STATE_DIR" || {
    exit_code=$?
    echo "FATAL: cannot create state dir $STATE_DIR (exit=$exit_code)" >&2
    exit "$exit_code"
}

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -n "$TELEGRAM_BOT_TOKEN" ]] || TELEGRAM_BOT_TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
    [[ -n "$TELEGRAM_CHAT_ID" ]] || TELEGRAM_CHAT_ID="$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)"
fi
if [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]]; then
    echo "FATAL: Telegram creds missing/empty in $ENV_FILE — refusing to run a silent watchdog" >&2
    exit 1
fi

WORK_DIR="$(mktemp -d)"
cleanup_work_dir() { rm -rf "$WORK_DIR"; }
trap cleanup_work_dir EXIT
STATE_OUT="$WORK_DIR/state.json"
DETAIL_OUT="$WORK_DIR/detail.txt"

send_telegram() {
    local msg="$1" severity="$2"
    if ! TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type active_instrument_cache_unhealthy --subject - --severity "$severity" \
        --source scripts/backfill_silent_watchdog.sh --message "$msg" \
        --parse-mode HTML --timeout 30; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog ERROR: Telegram alert NOT delivered" >&2
        return 1
    fi
    return 0
}
html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

ACTIVE_SQL="SELECT DISTINCT symbol FROM instruments WHERE active = true ORDER BY symbol"
ACTIVE_SYMBOLS=""
QUERY_EXIT=0
ACTIVE_SYMBOLS="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc "$ACTIVE_SQL")" || QUERY_EXIT=$?
if [[ "$QUERY_EXIT" -ne 0 || -z "${ACTIVE_SYMBOLS//[[:space:]]/}" ]]; then
    echo "FATAL: active-instrument query failed or returned no symbols (exit=$QUERY_EXIT)" >&2
    exit 1
fi
ACTIVE_ARGS=()
while IFS= read -r symbol; do
    [[ -n "$symbol" ]] && ACTIVE_ARGS+=("$symbol")
done <<<"$ACTIVE_SYMBOLS"

# Enabled money-path seats, keyed by instrument ROOT (the parquet cache is keyed by
# root, winners.instrument_id is root-qualified). An EMPTY result is legitimate (no
# enabled seats); a FAILED query is not — it is reported as UNAVAILABLE and the run
# then refuses to suppress blind, because a failed seat query is exactly how a
# money-path symbol would get filed as a cosmetic shortfall.
SEAT_SQL="SELECT DISTINCT split_part(w.instrument_id, '.', 1) || '|' || ls.id::text || '|'
    || COALESCE(NULLIF(sa.name, ''), 'unknown-account') || '|' || COALESCE(NULLIF(ls.role, ''), 'unknown-role')
  FROM live_strategies ls
  JOIN winners w ON w.id = ls.winner_id
  LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
  WHERE ls.is_enabled = true AND ls.role = ANY(string_to_array('${SEAT_ROLES}', ','))
  ORDER BY 1"
SEAT_ROWS=""
SEAT_EXIT=0
SEAT_ROWS="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc "$SEAT_SQL")" || SEAT_EXIT=$?
if [[ "$SEAT_EXIT" -eq 0 ]]; then
    SEAT_SPEC="$(printf '%s' "$SEAT_ROWS" | tr '\n' ';')"
else
    SEAT_SPEC="UNAVAILABLE"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog WARNING: enabled-seat query failed (exit=$SEAT_EXIT); live-seat escalation unavailable" >&2
fi

# Measurement only — the parquet read needs pandas, so it stays in the engine venv.
# Every band/severity/suppression decision lives in scripts/cache_watchdog_decide.py,
# which is stdlib-only and therefore directly testable without a parquet fixture.
MEASUREMENTS=""
MEASURE_EXIT=0
MEASUREMENTS="$("$PYTHON" - "$CACHE_DIR" "${ACTIVE_ARGS[@]}" <<'PY'
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

cache_dir = Path(sys.argv[1])
symbols = sorted(set(sys.argv[2:]))
now = datetime.now(timezone.utc)

for symbol in symbols:
    path = cache_dir / f"{symbol}_stitched.parquet"
    if not path.is_file():
        print(f"MEASURE|{symbol}|missing||")
        continue
    try:
        frame = pd.read_parquet(path, columns=[])
        if len(frame.index) == 0:
            raise ValueError("empty")
        index = pd.to_datetime(frame.index, utc=True, errors="raise")
        data_start = index.min().to_pydatetime()
        data_end = index.max().to_pydatetime()
        span_days = (data_end - data_start).total_seconds() / 86400
        end_age_days = (now - data_end).total_seconds() / 86400
    except Exception as exc:
        print(f"MEASURE|{symbol}|unreadable={type(exc).__name__}||")
        continue
    print(f"MEASURE|{symbol}|ok|{span_days:.4f}|{end_age_days:.4f}")
PY
)" || MEASURE_EXIT=$?
if [[ "$MEASURE_EXIT" -ne 0 || -z "${MEASUREMENTS//[[:space:]]/}" ]]; then
    echo "FATAL: parquet measurement failed (exit=$MEASURE_EXIT) — refusing to run a silent watchdog" >&2
    exit 1
fi

INSPECTION=""
INSPECT_EXIT=0
INSPECTION="$(printf '%s\n' "$MEASUREMENTS" | "$DECIDE_PYTHON" "$SCRIPT_DIR/cache_watchdog_decide.py" \
    --target-days "$MIN_SPAN_DAYS" --degraded-days "$DEGRADED_SPAN_DAYS" \
    --hard-floor-days "$HARD_FLOOR_SPAN_DAYS" --max-end-age-days "$MAX_DATA_END_AGE_DAYS" \
    --span-drop-days "$SPAN_DROP_DAYS" --heartbeat-runs "$HEARTBEAT_RUNS" \
    --critical-refire-hours "$CRITICAL_REFIRE_HOURS" \
    --state-in "$STATE_FILE" --state-out "$STATE_OUT" --detail-out "$DETAIL_OUT" \
    --seats "$SEAT_SPEC")" || INSPECT_EXIT=$?
if [[ "$INSPECT_EXIT" -ne 0 && "$INSPECT_EXIT" -ne 1 ]]; then
    echo "FATAL: cache_watchdog_decide.py rejected the measurements (exit=$INSPECT_EXIT)" >&2
    exit 1
fi

VERDICT="$(printf '%s\n' "$INSPECTION" | sed -n 's/^VERDICT|//p' | head -1)"
SEVERITY="$(printf '%s\n' "$INSPECTION" | sed -n 's/^SEVERITY|//p' | head -1)"
REASON="$(printf '%s\n' "$INSPECTION" | sed -n 's/^REASON|//p' | head -1)"
SUMMARY="$(printf '%s\n' "$INSPECTION" | sed -n 's/^SUMMARY|//p' | head -1)"
ONELINE="$(printf '%s\n' "$INSPECTION" | sed -n 's/^ONELINE|//p' | head -1)"

if [[ "$INSPECT_EXIT" -eq 0 ]]; then
    if [[ "$VERDICT" != "healthy" ]]; then
        echo "FATAL: parquet inspection exited clean without a healthy verdict" >&2
        exit 1
    fi
    if [[ -f "$STATE_FILE" ]]; then
        rm -f "$STATE_FILE"
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: all active-symbol caches healthy; cleared outage state."
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: all active-symbol caches healthy."
    fi
    exit 0
fi
DETAIL=""
[[ -f "$DETAIL_OUT" ]] && DETAIL="$(cat "$DETAIL_OUT")"
if [[ -z "$ONELINE" || -z "$DETAIL" || ! -s "$STATE_OUT" ]] \
    || [[ "$VERDICT" != "fire" && "$VERDICT" != "suppress" ]] \
    || [[ "$SEVERITY" != "WARNING" && "$SEVERITY" != "CRITICAL" ]]; then
    echo "FATAL: parquet inspection failed without a structured verdict" >&2
    exit 1
fi

if [[ "$VERDICT" == "suppress" ]]; then
    # Persist the incremented suppressed-run counter so the heartbeat can fire; the
    # ALERTED snapshot inside it is unchanged.
    mv "$STATE_OUT" "$STATE_FILE"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: unchanged active-symbol outage suppressed (severity=$SEVERITY; $SUMMARY) ($ONELINE)."
    exit 0
fi

if [[ "$SEVERITY" == "CRITICAL" ]]; then
    HEADLINE="🚨 <b>Active Instrument Cache CRITICAL</b>"
else
    HEADLINE="⚠️ <b>Active Instrument Cache Degraded</b>"
fi
MSG="$HEADLINE
Why now: $(html_escape "$REASON")
Scope: $(html_escape "$SUMMARY")
<pre>$(html_escape "$DETAIL")</pre>
Bands: target &lt;${MIN_SPAN_DAYS}d · degraded &lt;${DEGRADED_SPAN_DAYS}d · hard floor &lt;${HARD_FLOOR_SPAN_DAYS}d (excluded from the weekend sweep); data end must be ≤${MAX_DATA_END_AGE_DAYS}d old. A symbol backing an enabled live seat escalates one band."
if send_telegram "$MSG" "$SEVERITY"; then
    mv "$STATE_OUT" "$STATE_FILE"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog FIRED [$SEVERITY]: $REASON | $ONELINE"
else
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog FIRE-FAILED: alert delivery failed; state unchanged so next run retries." >&2
fi

exit 0
