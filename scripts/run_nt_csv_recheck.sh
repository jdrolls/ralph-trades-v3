#!/bin/bash
# run_nt_csv_recheck.sh — invoke post_market_audit.py --nt-csv-recheck (issue #784).
#
# Re-runs ONLY the NT CSV cross-reference for a date (no backtests). The
# nightly-batch audit's CSV cross-reference runs ~5 min after the close and races
# the NT Grid CSV copy+Syncthing (~10-15 min later), so a clean day is often
# falsely AUDIT_CSV_SKIPPED. The PostMarketCheck orchestrator runs ~2h later when
# the CSV is present and calls this to upgrade the attestation cheaply.
#
# Mirrors run_full_post_market_audit.sh so an L4-restricted caller can invoke via
# the whitelisted `bash <script-path>` pattern without a cd/source/python chain.
#
# Usage:
#   bash ~/live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh [YYYY-MM-DD]
#
# Defaults date to today (UTC). Prints the recheck output (incl. exactly one
# AUDIT_CSV_RECHECK=present|absent line) to stdout.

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
exec "$VENV_PY" "$AUDIT_PY" --nt-csv-recheck --date "$AUDIT_DATE"
