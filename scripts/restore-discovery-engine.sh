#!/bin/bash
# Restore an engine stopped by discovery-refresh-wrapper, including a systemd
# hard-kill path where the wrapper's EXIT trap cannot execute.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$(dirname "$SCRIPT_DIR")/engine}"
STATE_ROOT="${DISCOVERY_REFRESH_RUN_ROOT:-$ENGINE_DIR/state/discovery_refresh}"
ENGINE_UNIT="${DISCOVERY_REFRESH_ENGINE_UNIT:-ralph-engine}"
MARKER="${DISCOVERY_REFRESH_ENGINE_OWNERSHIP_MARKER:-$STATE_ROOT/.engine-owned-by-discovery-refresh}"
LOG_FILE="${DISCOVERY_REFRESH_LOG:-$ENGINE_DIR/discovery_refresh.log}"

log() {
    mkdir -p "$(dirname "$LOG_FILE")"
    printf '[%s] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >> "$LOG_FILE"
}

[[ -f "$MARKER" ]] || exit 0

if systemctl --user is-active --quiet "$ENGINE_UNIT"; then
    rm -f -- "$MARKER"
    log "Engine ${ENGINE_UNIT} was already active; cleared stale ownership marker"
    exit 0
fi

if systemctl --user start "$ENGINE_UNIT" && systemctl --user is-active --quiet "$ENGINE_UNIT"; then
    rm -f -- "$MARKER"
    log "Restored engine ${ENGINE_UNIT} after discovery refresh termination"
    exit 0
fi

log "ERROR: unable to restore engine ${ENGINE_UNIT}; ownership marker retained"
exit 1
