#!/bin/bash
# contract-preflight-wrapper.sh — run #1455 from the engine virtualenv, then the
# Apex Copier coverage reconcile (#2099) so a stale-contract money tab pages
# before the open instead of waiting for the hourly timer.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate
EXIT_CODE=0
# Gotcha #81: capture failure in a conditional command under set -e.
python3 -u "$SCRIPT_DIR/contract_preflight.py" "$@" || EXIT_CODE=$?

# The reconcile wrapper pages CRITICAL/WARNING itself through notify.sh (and
# exits 0 on flock contention with the hourly timer). Its rc is logged only —
# it must never mask or alter the preflight's own verdict.
RECONCILE_RC=0
bash "$SCRIPT_DIR/copier-coverage-reconcile-wrapper.sh" || RECONCILE_RC=$?
echo "contract-preflight: copier coverage reconcile exit=${RECONCILE_RC} (#2099)" >&2

exit "$EXIT_CODE"
