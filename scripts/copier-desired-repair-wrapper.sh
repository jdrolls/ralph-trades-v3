#!/bin/bash
# copier-desired-repair-wrapper.sh — 30s desired-state copier detect/repair (#1617).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="${COPIER_REPAIR_LOG_FILE:-$ENGINE_DIR/copier_desired_repair.log}"
LOCK_FILE="${COPIER_REPAIR_LOCK_FILE:-/tmp/ralph-copier-desired-repair.lock}"
EXCLUSIONS_FILE="${COPIER_EXCLUSIONS_FILE:-$ENGINE_DIR/copier_exclusions.json}"
XML_FILE="${COPIER_XML_FILE:-}"
APPLY="${COPIER_DESIRED_REPAIR_APPLY:-0}"

if [[ "$APPLY" != "0" && "$APPLY" != "1" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: invalid COPIER_DESIRED_REPAIR_APPLY; expected 0 or 1" >> "$LOG_FILE"
    exit 2
fi

# Applying the XML locally and copying it to NinjaTrader is not an approved
# copier executor.  Keep the timer useful for read-only drift observation, but
# fail closed if anyone tries to enable the old direct-SCP path.
if [[ "$APPLY" == "1" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: apply mode disabled; typed copier executor required; refusing direct XML publish" >> "$LOG_FILE"
    exit 2
fi

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is running" >> "$LOG_FILE"
    exit 0
fi

if [[ ! -f "$EXCLUSIONS_FILE" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: no exclusion attestation at $EXCLUSIONS_FILE" >> "$LOG_FILE"
    exit 0
fi

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing" >> "$LOG_FILE"
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

SEATS_JSON="$(mktemp)"
XML_TMP="$(mktemp)"
RUN_OUT="$(mktemp)"
trap 'rm -f "$SEATS_JSON" "$XML_TMP" "$RUN_OUT"' EXIT

python3 - <<'PY' > "$SEATS_JSON"
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path("..") / "scripts"))
from copier_coverage_reconcile import load_db_state, repair_eligible_seats
seats, _, _ = load_db_state()
# Coverage loads pending seats too (#2099); repair only acts on execution-verified ones.
seats = repair_eligible_seats(seats)
print(json.dumps([
    {
        "live_strategy_id": s.live_strategy_id, "master": s.master, "instrument_id": s.instrument_id,
        "pfa_id" : s.pfa_id, "follower": s.follower, "firm": s.firm, "status": s.status,
        "eval_start_date": str(s.eval_start_date) if s.eval_start_date is not None else None,
        "role": s.role, "execution_status": s.execution_status, "account_active": s.account_active,
    } for s in seats
], default=str))
PY

if [[ -n "$XML_FILE" ]]; then
    cp "$XML_FILE" "$XML_TMP"
else
    python3 - <<'PY' > "$XML_TMP"
import sys
from pathlib import Path
sys.path.insert(0, str(Path("..") / "scripts"))
from copier_coverage_reconcile import fetch_xml
print(fetch_xml("nt-windows"), end="")
PY
fi

trap 'rm -f "$SEATS_JSON" "$XML_TMP" "$RUN_OUT"' EXIT
ARGS=(python3 -u "$SCRIPT_DIR/copier_desired_repair.py" --xml-file "$XML_TMP" --exclusions-file "$EXCLUSIONS_FILE" --seats-json "$SEATS_JSON")
EXIT_CODE=0
"${ARGS[@]}" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') copier desired repair exit=$EXIT_CODE" >> "$LOG_FILE"
exit "$EXIT_CODE"
