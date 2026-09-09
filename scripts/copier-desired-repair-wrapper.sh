#!/bin/bash
# copier-desired-repair-wrapper.sh — 30s desired-state copier detect/repair (#1617).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/copier_desired_repair.log"
LOCK_FILE="/tmp/ralph-copier-desired-repair.lock"
EXCLUSIONS_FILE="${COPIER_EXCLUSIONS_FILE:-$ENGINE_DIR/copier_exclusions.json}"
XML_FILE="${COPIER_XML_FILE:-}"
APPLY="${COPIER_DESIRED_REPAIR_APPLY:-0}"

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
from copier_coverage_reconcile import load_db_state
seats, _, _ = load_db_state()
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

OUT_XML="$(mktemp)"
trap 'rm -f "$SEATS_JSON" "$XML_TMP" "$RUN_OUT" "$OUT_XML"' EXIT
ARGS=(python3 -u "$SCRIPT_DIR/copier_desired_repair.py" --xml-file "$XML_TMP" --exclusions-file "$EXCLUSIONS_FILE" --seats-json "$SEATS_JSON")
if [[ "$APPLY" == "1" ]]; then
    ARGS+=(--apply --write-xml "$OUT_XML")
fi
EXIT_CODE=0
"${ARGS[@]}" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true
if [[ "$APPLY" == "1" && "$EXIT_CODE" -eq 0 && -s "$OUT_XML" ]]; then
    PUBLISH=0
    python3 - "$OUT_XML" <<'PY' || PUBLISH=$?
import pathlib, subprocess, sys
src = pathlib.Path(sys.argv[1])
if not src.read_bytes().strip():
    raise SystemExit("refusing to publish empty copier XML")
dest = r"nt-windows:C:\Users\Administrator\Documents\NinjaTrader 8\workspaces\CopyTrading.xml"
raise SystemExit(subprocess.run(["scp", str(src), dest], check=False).returncode)
PY
    EXIT_CODE="$PUBLISH"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') published repaired XML to nt-windows exit=$PUBLISH" >> "$LOG_FILE"
fi
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') copier desired repair exit=$EXIT_CODE" >> "$LOG_FILE"
exit "$EXIT_CODE"
