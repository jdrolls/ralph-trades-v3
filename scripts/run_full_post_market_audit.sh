#!/bin/bash
# run_full_post_market_audit.sh — invoke post_market_audit.py with NT CSV
# cross-reference + backtests. Wrapper exists so L4-restricted callers can
# invoke the full audit via the whitelisted `bash <script-path>` pattern
# without composing `cd && source && python3 ...` chains.
#
# Usage:
#   bash ~/live/ralph-trades-v3/scripts/run_full_post_market_audit.sh [YYYY-MM-DD]
#
# Defaults date to today (UTC). Prints full audit output to stdout.

set -uo pipefail

AUDIT_DATE="${1:-$(date -u +%Y-%m-%d)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ENGINE_DIR="$REPO_DIR/engine"
VENV_PY="$ENGINE_DIR/.venv/bin/python3"
AUDIT_PY="$SCRIPT_DIR/post_market_audit.py"
LOCK_FILE="${RALPH_POST_MARKET_AUDIT_LOCK:-$ENGINE_DIR/state/post-market-audit.lock}"

if [[ ! -x "$VENV_PY" ]]; then
    echo "ERROR: engine venv python missing at $VENV_PY" >&2
    exit 2
fi
if [[ ! -f "$AUDIT_PY" ]]; then
    echo "ERROR: post_market_audit.py missing at $AUDIT_PY" >&2
    exit 2
fi

# The forensic fallback and the scheduled producer share this entry point. A
# non-blocking host-local lock prevents a late consumer from launching a second
# full-population replay while the producer is still using the money-path box.
# EX_TEMPFAIL (75) tells callers this is transient contention, not a clean audit.
if ! command -v flock >/dev/null 2>&1; then
    echo "ERROR: flock is required to serialize post-market audits" >&2
    exit 2
fi
mkdir -p "$(dirname "$LOCK_FILE")" || exit 2
exec 9>"$LOCK_FILE" || exit 2
if ! flock -n 9; then
    echo "ERROR: post-market audit already running (lock=$LOCK_FILE)" >&2
    exit 75
fi

cd "$ENGINE_DIR" || exit 2
exec "$VENV_PY" "$AUDIT_PY" --run-backtests --date "$AUDIT_DATE"
