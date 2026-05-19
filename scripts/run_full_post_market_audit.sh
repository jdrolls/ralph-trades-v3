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
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
VENV_PY="$ENGINE_DIR/.venv/bin/python3"
AUDIT_PY="$SCRIPT_DIR/post_market_audit.py"

if [[ ! -x "$VENV_PY" ]]; then
    echo "ERROR: engine venv python missing at $VENV_PY" >&2
    exit 2
fi
if [[ ! -f "$AUDIT_PY" ]]; then
    echo "ERROR: post_market_audit.py missing at $AUDIT_PY" >&2
    exit 2
fi

cd "$ENGINE_DIR" || exit 2
exec "$VENV_PY" "$AUDIT_PY" --run-backtests --date "$AUDIT_DATE"
