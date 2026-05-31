#!/bin/bash
# Weekend Winner Refresh Orchestrator — V4.1.9
#
# Runs every Friday 22:00 UTC (1 hour after futures market close).
# Full sequence:
#   1. Pre-flight checks (markets closed, no open positions)
#   2. Stop ralph-engine (free CPU/memory for refresh)
#   3. Run IBKR backfill (fresh data, ~2-3 hours)
#   4. Run bulk_refresh_winners.py --all (~2 hours with 14 workers)
#   5. Restart ralph-engine
#
# Safety: EXIT trap guarantees engine restart even on crash/timeout.
# Telegram: sends start, progress, completion, and error alerts.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"

WORK_LOG="$ENGINE_DIR/weekend_refresh.log"
LOCK_FILE="/tmp/ralph-weekend-refresh.lock"

# Load Telegram credentials
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
fi

timestamp() {
    date -u '+%Y-%m-%dT%H:%M:%SZ'
}

log() {
    echo "[$(timestamp)] $1" | tee -a "$WORK_LOG"
}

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

ENGINE_WAS_RUNNING=false

cleanup_and_restart_engine() {
    local exit_code=$?
    log "Cleanup: exit_code=$exit_code"

    if [[ "$ENGINE_WAS_RUNNING" == "true" ]]; then
        log "Restarting ralph-engine..."
        if systemctl --user start ralph-engine 2>>"$WORK_LOG"; then
            log "ralph-engine restarted successfully"
        else
            log "ERROR: ralph-engine restart failed"
            send_telegram "❌ <b>Weekend Refresh: Engine restart FAILED</b>\nManual intervention required: <code>systemctl --user start ralph-engine</code>"
        fi
    fi

    # Release lock
    rm -f "$LOCK_FILE"

    if [[ "$exit_code" -ne 0 ]]; then
        send_telegram "❌ <b>Weekend Refresh: FAILED</b>\nExit code: ${exit_code}\nCheck log: ${WORK_LOG}"
    fi

    exit "$exit_code"
}

trap cleanup_and_restart_engine EXIT
trap 'log "Received SIGTERM, cleaning up"; exit 143' TERM
trap 'log "Received SIGINT, cleaning up"; exit 130' INT

# ═══════════════════════════════════════════════════════════════════════════
# Lock (prevent concurrent runs)
# ═══════════════════════════════════════════════════════════════════════════
if [[ -f "$LOCK_FILE" ]]; then
    EXISTING_PID=$(cat "$LOCK_FILE" 2>/dev/null || echo "")
    if [[ -n "$EXISTING_PID" ]] && kill -0 "$EXISTING_PID" 2>/dev/null; then
        log "Another instance is running (PID $EXISTING_PID), exiting"
        exit 0
    fi
    log "Stale lock file, removing"
    rm -f "$LOCK_FILE"
fi
echo $$ > "$LOCK_FILE"

# ═══════════════════════════════════════════════════════════════════════════
# Pre-flight checks
# ═══════════════════════════════════════════════════════════════════════════
log "═══════════════════════════════════════════════════════════════════════"
log "Weekend Winner Refresh — Starting"
log "═══════════════════════════════════════════════════════════════════════"

send_telegram "🚀 <b>Weekend Winner Refresh Started</b>
$(timestamp)
Sequence: stop engine → IBKR backfill → bulk refresh → restart engine"

# Check: no open live positions (safety)
OPEN_POS=$(PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -tAc \
    "SELECT COUNT(*) FROM live_positions WHERE closed_at IS NULL" 2>/dev/null || echo "0")
OPEN_POS="${OPEN_POS:-0}"
log "Open live positions: $OPEN_POS"
if [[ "$OPEN_POS" -gt 0 ]]; then
    log "WARNING: $OPEN_POS open live positions — refresh doesn't affect them, continuing"
fi

# Check: engine currently running?
if systemctl --user is-active ralph-engine > /dev/null 2>&1; then
    ENGINE_WAS_RUNNING=true
    log "ralph-engine is running (will stop for refresh)"
else
    log "ralph-engine is not running"
fi

# ═══════════════════════════════════════════════════════════════════════════
# Step 1: Stop engine
# ═══════════════════════════════════════════════════════════════════════════
if [[ "$ENGINE_WAS_RUNNING" == "true" ]]; then
    log "Stopping ralph-engine..."
    if ! systemctl --user stop ralph-engine 2>>"$WORK_LOG"; then
        log "WARNING: systemctl stop failed, trying pkill"
        pkill -f 'src.coordinator --workers' 2>/dev/null || true
    fi

    # Wait for workers to fully terminate
    for i in $(seq 1 30); do
        WORKERS=$(pgrep -f 'src.coordinator --workers' 2>/dev/null | wc -l)
        if [[ "$WORKERS" -eq 0 ]]; then
            break
        fi
        sleep 2
    done

    WORKERS=$(pgrep -f 'src.coordinator --workers' 2>/dev/null | wc -l)
    if [[ "$WORKERS" -gt 0 ]]; then
        log "WARNING: $WORKERS workers still running, sending SIGKILL"
        pkill -9 -f 'src.coordinator --workers' 2>/dev/null || true
        sleep 2
    fi
    log "Engine stopped. Free memory:"
    free -h | tee -a "$WORK_LOG"
fi

# ═══════════════════════════════════════════════════════════════════════════
# Step 2: IBKR Backfill (updates parquet cache)
# ═══════════════════════════════════════════════════════════════════════════
log ""
log "─── Step 2: IBKR Backfill ─────────────────────────────────────────────"
BACKFILL_LOG="$ENGINE_DIR/ibkr_backfill.log"

cd "$ENGINE_DIR"
source .venv/bin/activate

BACKFILL_START=$(date +%s)
log "Starting IBKR backfill (90 days, 20-day chunks)"

if timeout 21600 python3 -u "$SCRIPT_DIR/ibkr_backfill.py" \
    --wait-for-gateway \
    --days 90 \
    2>&1 | tee -a "$BACKFILL_LOG" | tail -200 >> "$WORK_LOG"; then
    BACKFILL_END=$(date +%s)
    BACKFILL_MIN=$(( (BACKFILL_END - BACKFILL_START) / 60 ))
    log "Backfill completed in ${BACKFILL_MIN} minutes"
else
    BACKFILL_EXIT=$?
    log "ERROR: Backfill failed (exit $BACKFILL_EXIT)"
    send_telegram "⚠ <b>Weekend Refresh: Backfill FAILED</b> (exit $BACKFILL_EXIT)
Continuing to winner refresh with existing data..."
    # Don't abort — we can still refresh with existing data
fi

# ═══════════════════════════════════════════════════════════════════════════
# Step 3: Bulk winner refresh (parallel)
# ═══════════════════════════════════════════════════════════════════════════
log ""
log "─── Step 3: Bulk Winner Refresh ───────────────────────────────────────"

WORKERS=${WEEKEND_REFRESH_WORKERS:-14}

# V4.1.16 (issue #426): the internal `timeout` is the ONLY ceiling (systemd
# TimeoutStartSec=0). Empirically the full ~9.4k-winner rescore committed 7,040
# winners in the 10h budget (~11.7/min across 14 workers) before exit 124 —
# ~13.5h is needed for the whole set under v6.0.0 Databento full-history.
# Default to 14h with headroom; override via env without editing the unit.
# Workers commit per-winner, so a partial run is NOT lost: the next weekly run's
# `--stale-days` filter skips winners scored since, so coverage compounds.
REFRESH_TIMEOUT=${WEEKEND_REFRESH_TIMEOUT:-50400}   # 14h (was 36000 = 10h)
log "Starting bulk refresh with $WORKERS parallel workers (timeout ${REFRESH_TIMEOUT}s)"

REFRESH_START=$(date +%s)
REFRESH_LOG="$ENGINE_DIR/weekend_refresh_output.log"

# gotcha #81 family: capture the REAL exit code of `timeout` explicitly via
# PIPESTATUS[0]. The prior `if <pipeline>; else REFRESH_EXIT=$?` form happened to
# report 124 correctly ONLY because `set -o pipefail` is active and $? was read
# with no intervening command — both fragile preconditions. PIPESTATUS[0] is
# unambiguous regardless of pipefail or future refactors, and lets us branch
# success / timeout(124) / other-failure with a step-named alert for each.
timeout "$REFRESH_TIMEOUT" python3 "$SCRIPT_DIR/bulk_refresh_winners.py" \
    --all \
    --workers "$WORKERS" \
    --trigger weekly \
    2>&1 | tee "$REFRESH_LOG" | tail -300 >> "$WORK_LOG"
REFRESH_EXIT=${PIPESTATUS[0]}

REFRESH_END=$(date +%s)
REFRESH_MIN=$(( (REFRESH_END - REFRESH_START) / 60 ))

if [[ "$REFRESH_EXIT" -eq 0 ]]; then
    log "Bulk refresh completed in ${REFRESH_MIN} minutes"
elif [[ "$REFRESH_EXIT" -eq 124 ]]; then
    log "ERROR: Step 3 Bulk Winner Refresh TIMED OUT after ${REFRESH_MIN} min (exit 124)"
    send_telegram "❌ <b>Weekend Refresh: Step 3 (Bulk Winner Refresh) TIMED OUT</b>
Exit 124 after ${REFRESH_MIN} min (budget ${REFRESH_TIMEOUT}s).
Partial scores were committed per-winner; next weekly run resumes the rest.
Raise <code>WEEKEND_REFRESH_TIMEOUT</code> if this recurs. Engine restart via EXIT trap."
    exit 124
else
    log "ERROR: Step 3 Bulk Winner Refresh FAILED after ${REFRESH_MIN} min (exit $REFRESH_EXIT)"
    send_telegram "❌ <b>Weekend Refresh: Step 3 (Bulk Winner Refresh) FAILED</b>
Exit ${REFRESH_EXIT} after ${REFRESH_MIN} min.
Engine restart via EXIT trap."
    exit "$REFRESH_EXIT"
fi

# ═══════════════════════════════════════════════════════════════════════════
# Step 4: Engine restart (handled by EXIT trap)
# ═══════════════════════════════════════════════════════════════════════════
log ""
log "─── Step 4: Engine restart (via trap) ────────────────────────────────"

# Summary
TOTAL_END=$(date +%s)
TOTAL_START_FILE="/tmp/weekend_refresh_start.$$"
echo "$BACKFILL_START" > "$TOTAL_START_FILE"
TOTAL_MIN=$(( (TOTAL_END - BACKFILL_START) / 60 ))
rm -f "$TOTAL_START_FILE"

log "Weekend refresh sequence complete (${TOTAL_MIN} min total)"

# Send success summary (engine restart happens in trap)
send_telegram "✅ <b>Weekend Winner Refresh Complete</b>
Backfill: ${BACKFILL_MIN:-?} min
Refresh: ${REFRESH_MIN:-?} min
Total: ${TOTAL_MIN} min
Engine will now restart..."

exit 0
