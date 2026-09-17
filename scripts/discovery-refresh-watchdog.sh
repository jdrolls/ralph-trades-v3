#!/bin/bash
# #1952 independent positive-liveness deadline check.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$(dirname "$SCRIPT_DIR")/engine}"
PYTHON="${DISCOVERY_REFRESH_PYTHON:-$ENGINE_DIR/.venv/bin/python3}"
RUN_ROOT="${DISCOVERY_REFRESH_RUN_ROOT:-$ENGINE_DIR/state/discovery_refresh}"
RECEIPT="${DISCOVERY_REFRESH_RECEIPT:-$ENGINE_DIR/data/discovery_receipts/latest.json}"
MAX_AGE_HOURS="${DISCOVERY_REFRESH_MAX_AGE_HOURS:-26}"
MAX_SOURCE_AGE_HOURS="${DISCOVERY_REFRESH_MAX_SOURCE_AGE_HOURS:-38}"
MAX_ACTIVE_RUN_HOURS="${DISCOVERY_REFRESH_MAX_ACTIVE_RUN_HOURS:-14}"
ALERT_MARKER="$RUN_ROOT/.watchdog-alerted"

RESULT="$($PYTHON - "$RUN_ROOT" "$RECEIPT" "$MAX_AGE_HOURS" "$MAX_SOURCE_AGE_HOURS" "$MAX_ACTIVE_RUN_HOURS" <<'PY'
import json, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path
root, receipt_path = Path(sys.argv[1]), Path(sys.argv[2])
max_hours, max_source_hours, max_active_hours = map(float, sys.argv[3:6])
if not receipt_path.is_file(): print('FAIL|missing data-ready receipt'); raise SystemExit
receipt = json.loads(receipt_path.read_text()); generation = receipt.get('generation_id')
now = datetime.now(timezone.utc)
def age_hours(value):
    return (now - datetime.fromisoformat(value.replace('Z', '+00:00'))).total_seconds() / 3600
published_completed_at = []
for path in root.glob('*/completion.json'):
    try:
        value = json.loads(path.read_text())
        if value.get('status') == 'published':
            published_completed_at.append(
                datetime.fromisoformat(value['completed_at'].replace('Z', '+00:00'))
            )
    except Exception as exc:
        print(f'WARN|cannot read published completion {path.parent.name}: {exc}', file=sys.stderr)
latest_published_at = max(published_completed_at, default=None)
active = []
for progress in root.glob('*/progress.sqlite3'):
    if (progress.parent / 'completion.json').is_file():
        continue
    try:
        with sqlite3.connect(progress, timeout=1) as db:
            row = db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()
        if not row:
            raise RuntimeError('started_at metadata is missing')
        started_at = datetime.fromisoformat(json.loads(row[0]).replace('Z', '+00:00'))
        # A run interrupted before a later successful publication is no longer
        # an active liveness threat. Its frozen identity cannot be resumed by a
        # new publication, but the newer completion proves the scheduled
        # pipeline recovered; only runs started after that completion remain
        # eligible for the active-run deadline alarm.  The refresh wrapper's
        # process-wide flock prevents a newer publication from masking a
        # concurrently hung refresh.
        if latest_published_at is not None and latest_published_at >= started_at:
            continue
        if (now - started_at).total_seconds() / 3600 > max_active_hours:
            active.append(f'{progress.parent.name} active beyond {max_active_hours:g}h')
    except Exception:
        active.append(f'{progress.parent.name} active-run metadata unreadable')
if active: print('FAIL|active run deadline exceeded: ' + '; '.join(active)); raise SystemExit
completions=[]
for path in root.glob('*/completion.json'):
    try:
        value=json.loads(path.read_text())
        if value.get('status')=='published': completions.append(value)
    except Exception: pass
if not completions: print('FAIL|no successful scheduled publication'); raise SystemExit
latest=max(completions,key=lambda value:value.get('completed_at',''))
age=age_hours(latest['completed_at'])
if age>max_hours: print(f'FAIL|last successful publication is {age:.1f}h old'); raise SystemExit
cutoff = receipt.get('session_cutoff') or receipt.get('dataset', {}).get('session_cutoff_utc')
if not isinstance(cutoff, str): print('FAIL|receipt has no source session cutoff'); raise SystemExit
source_age=age_hours(cutoff)
if source_age>max_source_hours: print(f'FAIL|source session cutoff is {source_age:.1f}h old'); raise SystemExit
print(f"OK|publication={latest.get('publication_id')} age_hours={age:.1f} source_age_hours={source_age:.1f} generation={generation}")
PY
)" || RESULT="FAIL|watchdog interpreter/check failed"
if [[ "$RESULT" == OK\|* ]]; then
    echo "$RESULT"
    if [[ -e "$ALERT_MARKER" ]]; then
        RECOVERY_CODE=0
        "$SCRIPT_DIR/notify.sh" --type discovery_refresh_watchdog_recovered --subject discovery_refresh \
            --severity INFO --source scripts/discovery-refresh-watchdog.sh \
            --message "✅ <b>Discovery refresh liveness recovered</b>: ${RESULT#OK|}" \
            --parse-mode HTML --timeout 30 >/dev/null 2>&1 || RECOVERY_CODE=$?
        if [[ "$RECOVERY_CODE" -eq 0 ]]; then
            rm -f "$ALERT_MARKER"
        else
            echo "watchdog recovery alert delivery failed (notify.sh rc=$RECOVERY_CODE); preserving marker" >&2
        fi
    fi
    exit 0
fi
echo "$RESULT" >&2
if [[ ! -e "$ALERT_MARKER" ]]; then
    mkdir -p "$RUN_ROOT"
    ALERT_CODE=0
    "$SCRIPT_DIR/notify.sh" --type discovery_refresh_stale --subject discovery_refresh \
        --severity CRITICAL --source scripts/discovery-refresh-watchdog.sh \
        --message "❌ <b>Discovery refresh deadline missed</b>: ${RESULT#FAIL|}" \
        --parse-mode HTML --timeout 30 >/dev/null 2>&1 || ALERT_CODE=$?
    if [[ "$ALERT_CODE" -eq 0 ]]; then
        : > "$ALERT_MARKER"
    else
        echo "watchdog alert delivery failed (notify.sh rc=$ALERT_CODE); marker not written" >&2
    fi
fi
exit 1
