#!/bin/bash
# firm-backfill-watchdog — polls for firm_score_worker shards,
# restarts ralph-engine once all are done.
#
# Intended for the 8-shard parallel backfill window on 2026-04-18.
# Launch via tmux: tmux new-session -d -s firm-watchdog ...
#
# Exits 0 after restarting the engine. Safe to re-run (idempotent).

set -u

LOG="/home/administrator/logs/firm-backfill-watchdog-$(date +%Y%m%d-%H%M).log"
MAX_WAIT_HOURS="${MAX_WAIT_HOURS:-10}"
POLL_SECS="${POLL_SECS:-60}"
SERVICE="ralph-engine"

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

log() {
    echo "[$(ts)] $*" | tee -a "${LOG}"
}

log "watchdog starting; service=${SERVICE}; max_wait=${MAX_WAIT_HOURS}h; poll=${POLL_SECS}s"

DEADLINE=$(( $(date +%s) + MAX_WAIT_HOURS * 3600 ))

while true; do
    NOW=$(date +%s)
    if [ "${NOW}" -ge "${DEADLINE}" ]; then
        log "hit max-wait ceiling (${MAX_WAIT_HOURS}h); giving up"
        exit 2
    fi

    # Count running shard workers. Only counts processes with --shard arg,
    # so a non-shard nightly scorer won't confuse us.
    RUNNING=$(pgrep -cf 'firm_score_worker\.py .*--shard' || true)
    log "running shards: ${RUNNING:-0}"

    if [ "${RUNNING:-0}" = "0" ]; then
        log "all shards done — starting ${SERVICE}"
        # Unmask first (harmless if it was never masked)
        systemctl --user unmask "${SERVICE}" 2>&1 | tee -a "${LOG}" || true
        systemctl --user start "${SERVICE}" 2>&1 | tee -a "${LOG}"
        sleep 5
        systemctl --user is-active "${SERVICE}" 2>&1 | tee -a "${LOG}"
        log "done"
        exit 0
    fi

    sleep "${POLL_SECS}"
done
