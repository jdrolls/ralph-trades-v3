#!/bin/bash
# Ralph Engine Daily Health Check
# Runs via systemd timer, sends Telegram summary with alerts for anomalies.

set -euo pipefail

is_nonnegative_integer() {
    [[ "${1:-}" =~ ^[0-9]+$ ]]
}

active_workers_from_process_count() {
    local process_count="${1:-0}"

    if ! is_nonnegative_integer "$process_count" || (( process_count <= 1 )); then
        echo 0
        return
    fi

    echo $((process_count - 1))
}

worker_count_from_mode_file() {
    local mode_file="$1"

    [[ -r "$mode_file" ]] || return 1

    # health-check.sh already relies on python3 for state JSON reads below. Use
    # its JSON parser here so malformed mode files cannot be mistaken for a
    # valid worker allocation.
    python3 -c '
import json
import sys

with open(sys.argv[1]) as mode_file:
    mode = json.load(mode_file)

keys = ("eval_workers", "pa_workers", "refinement_workers")
workers = [mode[key] for key in keys]
if any(type(worker) is not int or worker < 0 for worker in workers):
    raise ValueError("worker counts must be non-negative integers")

print(sum(workers))
' "$mode_file" 2>/dev/null
}

unit_environment_value() {
    local unit_environment="$1"
    local name="$2"

    [[ -n "$unit_environment" ]] || return 1

    # `systemctl show ... -p Environment --value` returns shell-style tokens.
    # Use shlex to decode those tokens; never source or eval unit configuration.
    python3 - "$name" "$unit_environment" 2>/dev/null <<'PY'
import shlex
import sys

name, environment = sys.argv[1:]
prefix = f"{name}="
for token in shlex.split(environment, posix=True):
    if token.startswith(prefix):
        print(token[len(prefix):])
        break
else:
    raise SystemExit(1)
PY
}

configured_env_value() {
    local name="$1"
    local env_file="$2"
    local value

    value="$(printenv "$name" 2>/dev/null || true)"
    if [[ -z "$value" && -r "$env_file" ]]; then
        value="$(awk -F= -v name="$name" '$1 == name { sub(/^[^=]*=/, ""); print; exit }' "$env_file")"
    fi

    value="${value%$'\r'}"
    value="${value#\"}"
    value="${value%\"}"
    value="${value#\'}"
    value="${value%\'}"
    printf '%s\n' "$value"
}

fallback_worker_count() {
    local unit_environment="$1"
    local env_file="$2"
    local unit_eval_workers unit_pa_workers unit_legacy_workers
    local eval_workers pa_workers legacy_workers

    unit_eval_workers="$(unit_environment_value "$unit_environment" RALPH_EVAL_WORKERS || true)"
    unit_pa_workers="$(unit_environment_value "$unit_environment" RALPH_PA_WORKERS || true)"
    if is_nonnegative_integer "$unit_eval_workers" && is_nonnegative_integer "$unit_pa_workers"; then
        printf '%s|engine unit eval/PA environment\n' "$((unit_eval_workers + unit_pa_workers))"
        return
    fi

    unit_legacy_workers="$(unit_environment_value "$unit_environment" RALPH_WORKERS || true)"
    if is_nonnegative_integer "$unit_legacy_workers"; then
        printf '%s|engine unit legacy environment\n' "$unit_legacy_workers"
        return
    fi

    eval_workers="$(configured_env_value RALPH_EVAL_WORKERS "$env_file")"
    pa_workers="$(configured_env_value RALPH_PA_WORKERS "$env_file")"
    if is_nonnegative_integer "$eval_workers" && is_nonnegative_integer "$pa_workers"; then
        printf '%s|configured eval/PA environment\n' "$((eval_workers + pa_workers))"
        return
    fi

    legacy_workers="$(configured_env_value RALPH_WORKERS "$env_file")"
    if is_nonnegative_integer "$legacy_workers"; then
        printf '%s|configured legacy environment\n' "$legacy_workers"
        return
    fi

    # Mirrors engine/src/config.py's V5.1 defaults (5 eval + 7 PA). Keep this
    # explicit so a missing/malformed mode file cannot suppress monitoring.
    printf '12|engine default configuration\n'
}

expected_worker_count() {
    local mode_file="$1"
    local env_file="$2"
    local unit_environment="$3"
    local mode_workers

    if mode_workers="$(worker_count_from_mode_file "$mode_file")" && is_nonnegative_integer "$mode_workers"; then
        printf '%s|mode.json\n' "$mode_workers"
        return
    fi

    fallback_worker_count "$unit_environment" "$env_file"
}

worker_count_is_short() {
    local active_workers="$1"
    local expected_workers="$2"

    is_nonnegative_integer "$active_workers" && is_nonnegative_integer "$expected_workers" \
        && (( active_workers < expected_workers - 1 ))
}

worker_shortfall_alert() {
    local active_workers="$1"
    local expected_workers="$2"

    printf 'WORKER SHORTFALL - %s worker(s) active (expected %s)\n' "$active_workers" "$expected_workers"
}

# issue #1186 — pure helper so the seated backtest-coverage floor is hermetically
# testable (mirrors worker_shortfall_alert). Emits an alert line when the count of
# seated winners missing a winner_fresh_trades payload exceeds the floor; empty
# (healthy) otherwise. A non-integer missing count (e.g. an empty run_query result
# from a DB hiccup) is treated as healthy so a transient DB failure cannot spam.
seated_coverage_alert() {
    local missing="$1"
    local total="$2"
    local floor="$3"

    is_nonnegative_integer "$missing" || return 0
    (( missing > floor )) || return 0
    printf 'SEATED BACKTEST COVERAGE - %s/%s seated winners missing fresh_trades (floor %s); check --seated winner refresh (issue #1186)' \
        "$missing" "${total:-?}" "$floor"
}

# issue #1199 — ratio-based full-population freshness floor. The completed
# weekend-sweep marker gates this check so daily health runs cannot page before
# the first authoritative --all sweep has completed.
population_coverage_alert() {
    local fresh="$1"
    local total="$2"
    local floor="$3"
    local sweep_complete="$4"
    local percent

    [[ "$sweep_complete" == "1" ]] || return 0
    is_nonnegative_integer "$fresh" || return 0
    is_nonnegative_integer "$total" || return 0
    is_nonnegative_integer "$floor" || return 0
    (( total > 0 && fresh <= total && floor <= 100 )) || return 0
    (( fresh * 100 < total * floor )) || return 0

    percent="$(awk -v fresh="$fresh" -v total="$total" 'BEGIN { printf "%.1f", fresh * 100 / total }')"
    printf 'WINNER POPULATION COVERAGE - %s/%s fresh (%s%%), below %s%% floor in 8-day window; check weekend full-population sweep (issue #1199)' \
        "$fresh" "$total" "$percent" "$floor"
}

# issue #1199 — a timer merged into scripts/systemd/ can remain silently inert
# when nobody enables it on its target box. Compare declared target units with
# user-systemd's enabled state so that install drift pages an identifiable box;
# unknown boxes stay silent because their intended schedule cannot be known.
detect_ralph_box() {
    # RALPH_BOX env override wins (lets the unit file / tests pin it explicitly).
    if [[ -n "${RALPH_BOX:-}" ]]; then printf '%s' "$RALPH_BOX"; return 0; fi
    # ORDER IS LOAD-BEARING: ralph-live also carries a RETIRED user ralph-engine.service
    # (see issue #675), so the money-path system unit must be tested FIRST or the live
    # box misidentifies itself as discovery.
    if systemctl cat ralph-live.service >/dev/null 2>&1; then printf 'live'; return 0; fi
    if systemctl --user cat ralph-engine.service >/dev/null 2>&1; then printf 'discovery'; return 0; fi
    printf 'unknown'
}

unit_install_drift_alert() {
    local missing="$1"   # space-separated unit names expected on this box but not enabled
    local box="$2"       # discovery | live | unknown
    local units=()

    read -r -a units <<< "$missing"
    (( ${#units[@]} > 0 )) || return 0
    [[ -n "$box" && "$box" != "unknown" ]] || return 0

    printf 'SYSTEMD UNIT DRIFT - %s unit(s) shipped but not enabled on %s: %s; run: systemctl --user daemon-reload && systemctl --user enable --now %s (issue #1199)' \
        "${#units[@]}" "$box" "${units[*]}" "${units[*]}"
}

# Tests source the small worker-count helpers above; direct execution continues
# through the full production health check below.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return 0
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"

# Load Telegram credentials from engine .env
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "ERROR: Telegram credentials not found in $ENV_FILE"
    exit 1
fi

export PGPASSWORD=ralph
DB_ARGS="-h localhost -U ralph -d ralph -t -A -F|"

run_query() {
    psql $DB_ARGS -c "$1" 2>/dev/null | head -1 | tr -d ' '
}

# --- Collect metrics ---

# 1. Service status
ENGINE_ACTIVE=$(systemctl --user is-active ralph-engine 2>/dev/null || echo "inactive")
# Capture the service's effective Environment once. The timer that launches
# this check need not inherit RALPH_* values configured on ralph-engine.
ENGINE_UNIT_ENVIRONMENT=$(systemctl --user show ralph-engine.service -p Environment --value 2>/dev/null || true)
PROCESS_COUNT=$(ps aux | grep 'coordinator --workers' | grep -v grep | wc -l)

# 2. Run throughput (last 24h)
THROUGHPUT=$(run_query "SELECT COUNT(*), COUNT(*) FILTER (WHERE is_refinement), COUNT(*) FILTER (WHERE NOT is_refinement) FROM runs WHERE run_timestamp > NOW() - INTERVAL '24 hours'")
TOTAL_24H=$(echo "$THROUGHPUT" | cut -d'|' -f1)
REFINEMENT_24H=$(echo "$THROUGHPUT" | cut -d'|' -f2)
DISCOVERY_24H=$(echo "$THROUGHPUT" | cut -d'|' -f3)

# 3. Refinement pipeline
PIPELINE=$(run_query "SELECT COUNT(*) FILTER (WHERE refinement_status = 'pending'), COUNT(*) FILTER (WHERE refinement_status = 'in_progress'), COUNT(*) FILTER (WHERE refinement_status = 'completed'), COUNT(*) FROM winners")
PENDING=$(echo "$PIPELINE" | cut -d'|' -f1)
IN_PROGRESS=$(echo "$PIPELINE" | cut -d'|' -f2)
COMPLETED=$(echo "$PIPELINE" | cut -d'|' -f3)
TOTAL_WINNERS=$(echo "$PIPELINE" | cut -d'|' -f4)

# 4. Active workers: use process count minus 1 (coordinator).
# worker_id is always 0, so count the coordinator process family instead.
ACTIVE_WORKERS=$(active_workers_from_process_count "$PROCESS_COUNT")
EXPECTED_WORKER_INFO=$(expected_worker_count "$ENGINE_DIR/state/mode.json" "$ENV_FILE" "$ENGINE_UNIT_ENVIRONMENT")
EXPECTED_WORKERS="${EXPECTED_WORKER_INFO%%|*}"
EXPECTED_WORKERS_SOURCE="${EXPECTED_WORKER_INFO#*|}"

# 5. Stale in-progress refinements (claimed > 4 hours ago)
STALE_REFINEMENTS=$(run_query "SELECT COUNT(*) FROM winners WHERE refinement_status = 'in_progress' AND refinement_claimed_at < NOW() - INTERVAL '4 hours'")

# 6. Average runs per hour (last 24h)
RUNS_PER_HOUR=$((${TOTAL_24H:-0} / 24))

# 7. New winners discovered in last 24h
NEW_WINNERS=$(run_query "SELECT COUNT(*) FROM winners WHERE created_at > NOW() - INTERVAL '24 hours'")

# 8. Refinements completed in last 24h
COMPLETED_24H=$(run_query "SELECT COUNT(*) FROM winners WHERE refinement_status = 'completed' AND refinement_claimed_at > NOW() - INTERVAL '24 hours'")

# 9. Memory usage and pressure
MC=$(systemctl --user show ralph-engine -p MemoryCurrent --value 2>/dev/null || echo "")
MM=$(systemctl --user show ralph-engine -p MemoryMax --value 2>/dev/null || echo "")
MEM_INFO="?"
MEM_MAX="?"
MEMORY_PRESSURE_PCT=""
if [[ "$MC" =~ ^[0-9]+$ && "$MM" =~ ^[0-9]+$ && "$MM" -gt 0 ]]; then
    MEM_INFO=$(awk -v bytes="$MC" 'BEGIN {printf "%.1fG", bytes / 1024 / 1024 / 1024}' || echo "?")
    MEM_MAX=$(awk -v bytes="$MM" 'BEGIN {printf "%.1fG", bytes / 1024 / 1024 / 1024}' || echo "?")
    MEMORY_PRESSURE_PCT=$(( MC * 100 / MM ))
fi

# 10. Engine failure history
NR=$(systemctl --user show ralph-engine -p NRestarts --value 2>/dev/null || echo "")
RESULT=$(systemctl --user show ralph-engine -p Result --value 2>/dev/null || echo "")
OOM_COUNT=$(journalctl --user -u ralph-engine --since "24 hours ago" -o cat 2>/dev/null | { grep -ci "out of memory\|oom-kill" || true; } || true)
OOM_COUNT="${OOM_COUNT:-0}"
NRESTARTS_STATE_FILE="$ENGINE_DIR/state/.health_last_nrestarts"
LAST_NR=$(cat "$NRESTARTS_STATE_FILE" 2>/dev/null || echo "")

# 11. Current mode
MODE=$(python3 -c "import json; print(json.load(open('$ENGINE_DIR/state/mode.json')).get('mode','unknown'))" 2>/dev/null || echo "unknown")

# 12. Current task
CURRENT_TASK=$(python3 -c "import json; print(json.load(open('$ENGINE_DIR/state/status.json')).get('current_task','unknown'))" 2>/dev/null || echo "unknown")

# 13. Top grid size from current task (detect explosion)
GRID_CURRENT=""
if [[ "$CURRENT_TASK" == *"/"* ]]; then
    GRID_CURRENT=$(echo "$CURRENT_TASK" | grep -oP '\d+/\d+' | tail -1 || true)
fi

# --- Build alerts ---
ALERTS=""

if [[ "$ENGINE_ACTIVE" != "active" ]]; then
    ALERTS="${ALERTS}ENGINE DOWN - service is ${ENGINE_ACTIVE}\n"
fi

if [[ "${TOTAL_24H:-0}" -lt 100 ]]; then
    ALERTS="${ALERTS}LOW THROUGHPUT - only ${TOTAL_24H} runs in 24h\n"
fi

if [[ "${RUNS_PER_HOUR:-0}" -lt 10 && "${TOTAL_24H:-0}" -gt 0 ]]; then
    ALERTS="${ALERTS}SLOW PACE - ${RUNS_PER_HOUR} runs/hour\n"
fi

if [[ "${STALE_REFINEMENTS:-0}" -gt 0 ]]; then
    ALERTS="${ALERTS}STALE REFINEMENTS - ${STALE_REFINEMENTS} stuck >4h\n"
fi

if worker_count_is_short "$ACTIVE_WORKERS" "$EXPECTED_WORKERS"; then
    ALERTS="${ALERTS}$(worker_shortfall_alert "$ACTIVE_WORKERS" "$EXPECTED_WORKERS")"
fi

if [[ "$NR" =~ ^[0-9]+$ ]]; then
    if [[ "$LAST_NR" =~ ^[0-9]+$ && "$NR" -gt "$LAST_NR" ]]; then
        ALERTS="${ALERTS}ENGINE RESTARTS - NRestarts rose ${LAST_NR} -> ${NR} since last check\n"
    fi
    printf '%s\n' "$NR" > "$NRESTARTS_STATE_FILE"
fi

if [[ "$RESULT" == "oom-kill" ]]; then
    ALERTS="${ALERTS}ENGINE OOM-KILLED - systemd Result=oom-kill\n"
fi

if [[ "${OOM_COUNT:-0}" =~ ^[0-9]+$ && "${OOM_COUNT:-0}" -gt 0 ]]; then
    ALERTS="${ALERTS}ENGINE OOM EVENTS - ${OOM_COUNT} cgroup-oom kills in 24h\n"
fi

if [[ -n "$MEMORY_PRESSURE_PCT" && "$MEMORY_PRESSURE_PCT" -ge 85 ]]; then
    ALERTS="${ALERTS}MEMORY PRESSURE - ${MEMORY_PRESSURE_PCT}% of MemoryMax (${MEM_INFO}/${MEM_MAX})\n"
fi

# Check if grid size is exploding (> 100K)
if [[ -n "$GRID_CURRENT" ]]; then
    GRID_TOTAL=$(echo "$GRID_CURRENT" | cut -d'/' -f2)
    if [[ "${GRID_TOTAL:-0}" -gt 100000 ]]; then
        ALERTS="${ALERTS}GRID EXPLOSION - current task has ${GRID_TOTAL} points\n"
    fi
fi

# 14. Parquet cache staleness (3-day threshold)
PARQUET_STALE_COUNT=0
PARQUET_STALE_DETAIL=""
PARQUET_CACHE_DIR="$ENGINE_DIR/data/nt_exports/cache"
PARQUET_STALE_THRESHOLD_DAYS=3
if [[ -d "$PARQUET_CACHE_DIR" ]]; then
    NOW_EPOCH=$(date +%s)
    PARQUET_STALE_EPOCH=$((NOW_EPOCH - PARQUET_STALE_THRESHOLD_DAYS * 86400))
    for p in "$PARQUET_CACHE_DIR"/*_stitched.parquet; do
        [[ -f "$p" ]] || continue
        FILE_MTIME=$(stat -c %Y "$p" 2>/dev/null || stat -f %m "$p" 2>/dev/null || echo "0")
        FILE_MTIME="${FILE_MTIME:-0}"
        if (( FILE_MTIME < PARQUET_STALE_EPOCH )); then
            AGE_DAYS=$(( (NOW_EPOCH - FILE_MTIME) / 86400 ))
            SYM=$(basename "$p" "_stitched.parquet")
            PARQUET_STALE_DETAIL="${PARQUET_STALE_DETAIL}${SYM}(${AGE_DAYS}d) "
            PARQUET_STALE_COUNT=$((PARQUET_STALE_COUNT + 1))
        fi
    done
    if [[ "$PARQUET_STALE_COUNT" -gt 0 ]]; then
        ALERTS="${ALERTS}PARQUET STALE - ${PARQUET_STALE_COUNT} files >${PARQUET_STALE_THRESHOLD_DAYS}d: ${PARQUET_STALE_DETAIL}\n"
    fi
fi

# 15. Seated-winner backtest-history coverage (issue #1186).
# Every winner seated on a live_strategies row (any is_enabled/role) is supposed to
# carry a current winner_fresh_trades payload so its explorer "Current backtest
# evidence" panel renders. The daily --seated refresh keeps this at full coverage;
# a systemic regression (e.g. the refresh scope silently narrowing back to
# is_enabled-only) shows up here as a growing missing count. The floor tolerates a
# few seats transiently in-flight between a fresh seating and the next refresh.
# Measure the SAME population --seated refreshes: seated AND not archived. Archived
# winners are intentionally out-of-scope for the refresh, so counting them as
# "missing" would keep the alert permanently tripped (7 archived seats sit above the
# floor at steady state — verified 2026-07-22 post-deploy: non-archived missing = 0).
SEATED_COVERAGE_MISSING_FLOOR=5
SEATED_MISSING=$(run_query "SELECT COUNT(DISTINCT ls.winner_id) FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id WHERE w.status != 'archived' AND ls.winner_id NOT IN (SELECT winner_id FROM winner_fresh_trades WHERE winner_id IS NOT NULL)")
SEATED_TOTAL=$(run_query "SELECT COUNT(DISTINCT ls.winner_id) FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id WHERE w.status != 'archived'")
SEATED_ALERT="$(seated_coverage_alert "${SEATED_MISSING:-}" "${SEATED_TOTAL:-}" "$SEATED_COVERAGE_MISSING_FLOOR")"
[[ -n "$SEATED_ALERT" ]] && ALERTS="${ALERTS}${SEATED_ALERT}\n"

# 16. Full non-archived population coverage, gated until one successful weekend
# sweep has established the population. DISTINCT winners avoids join
# multiplicity and archived winners are explicitly outside the --all cohort.
POPULATION_COVERAGE_FLOOR="${WINNER_POPULATION_COVERAGE_FLOOR:-90}"
WEEKEND_SWEEP_MARKER="${WEEKEND_REFRESH_COMPLETION_MARKER:-$ENGINE_DIR/state/.weekend_winner_refresh_completed}"
POPULATION_SWEEP_COMPLETE=0
[[ -f "$WEEKEND_SWEEP_MARKER" ]] && POPULATION_SWEEP_COMPLETE=1
POPULATION_COVERAGE="$(run_query "SELECT COUNT(DISTINCT w.id) FILTER (WHERE wft.computed_at >= NOW() - INTERVAL '8 days'), COUNT(DISTINCT w.id) FROM winners w LEFT JOIN winner_fresh_trades wft ON wft.winner_id = w.id WHERE w.status != 'archived'")"
POPULATION_FRESH="$(echo "$POPULATION_COVERAGE" | cut -d'|' -f1)"
POPULATION_TOTAL="$(echo "$POPULATION_COVERAGE" | cut -d'|' -f2)"
POPULATION_ALERT="$(population_coverage_alert "${POPULATION_FRESH:-}" "${POPULATION_TOTAL:-}" "$POPULATION_COVERAGE_FLOOR" "$POPULATION_SWEEP_COMPLETE")"
[[ -n "$POPULATION_ALERT" ]] && ALERTS="${ALERTS}${POPULATION_ALERT}\n"

# 17. Declared user-systemd timers must be enabled on their assigned box.
MANIFEST="$SCRIPT_DIR/systemd/UNITS_MANIFEST.tsv"
RALPH_BOX_DETECTED="unknown"
UNIT_UNCLASSIFIED_COUNT=0
if [[ -f "$MANIFEST" ]]; then
    RALPH_BOX_DETECTED="$(detect_ralph_box)"
    UNIT_MISSING=""

    while IFS=$'\t' read -r unit box reason || [[ -n "${unit:-}" ]]; do
        [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
        if [[ "$box" == "$RALPH_BOX_DETECTED" || "$box" == "both" ]]; then
            if ! systemctl --user is-enabled "$unit" >/dev/null 2>&1; then
                UNIT_MISSING="${UNIT_MISSING:+${UNIT_MISSING} }$unit"
            fi
        fi
    done < "$MANIFEST"

    for unit_path in "$SCRIPT_DIR/systemd"/*.timer; do
        [[ -f "$unit_path" ]] || continue
        unit="$(basename "$unit_path")"
        unit_listed=0
        while IFS=$'\t' read -r manifest_unit _ || [[ -n "${manifest_unit:-}" ]]; do
            [[ -z "${manifest_unit//[[:space:]]/}" || "$manifest_unit" == \#* ]] && continue
            if [[ "$manifest_unit" == "$unit" ]]; then
                unit_listed=1
                break
            fi
        done < "$MANIFEST"
        if [[ "$unit_listed" == "0" ]]; then
            UNIT_UNCLASSIFIED_COUNT=$((UNIT_UNCLASSIFIED_COUNT + 1))
        fi
    done

    UNIT_DRIFT_ALERT="$(unit_install_drift_alert "$UNIT_MISSING" "$RALPH_BOX_DETECTED")"
    [[ -n "$UNIT_DRIFT_ALERT" ]] && ALERTS="${ALERTS}${UNIT_DRIFT_ALERT}\n"
fi

# --- Format message ---
if [[ -n "$ALERTS" ]]; then
    HEADER="RALPH ENGINE HEALTH CHECK"
else
    HEADER="Ralph Engine Daily Report"
fi

MESSAGE="${HEADER}

Mode: ${MODE}
Status: ${ENGINE_ACTIVE} (${PROCESS_COUNT} procs)
Memory: ${MEM_INFO} / ${MEM_MAX}
Task: ${CURRENT_TASK}

-- Throughput (24h) --
Total runs: ${TOTAL_24H} (${RUNS_PER_HOUR}/hr)
  Refinement: ${REFINEMENT_24H}
  Discovery: ${DISCOVERY_24H}
Active workers: ${ACTIVE_WORKERS} (expected ${EXPECTED_WORKERS}; ${EXPECTED_WORKERS_SOURCE})

-- Pipeline --
Winners: ${TOTAL_WINNERS}
  Pending: ${PENDING}
  In Progress: ${IN_PROGRESS}
  Completed: ${COMPLETED}
New winners (24h): ${NEW_WINNERS}
Refined (24h): ${COMPLETED_24H}
Parquet cache: $([[ "${PARQUET_STALE_COUNT:-0}" -gt 0 ]] && echo "${PARQUET_STALE_COUNT} STALE" || echo "ok")
Systemd units: ${RALPH_BOX_DETECTED} box, ${UNIT_UNCLASSIFIED_COUNT} unclassified"

if [[ -n "$ALERTS" ]]; then
    MESSAGE="${MESSAGE}

-- ALERTS --
$(echo -e "$ALERTS")"
fi

# --- Send Telegram ---
if [[ -n "$ALERTS" ]]; then
    NOTIFY_SEVERITY="WARNING"
else
    NOTIFY_SEVERITY="INFO"
fi
TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
    "$SCRIPT_DIR/notify.sh" --type "health_check" --subject "ralph_engine" \
    --severity "$NOTIFY_SEVERITY" --source "scripts/health-check.sh" \
    --message "<pre>${MESSAGE}</pre>" --parse-mode HTML --timeout 15 \
    > /dev/null 2>&1 || true   # parity: the original `curl -s` (no -f) never aborted
                               # this `set -e` script on an HTTP error either

echo "Health check complete"
echo "$MESSAGE"
