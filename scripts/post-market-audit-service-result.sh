#!/usr/bin/env bash
# Persist a terminal producer receipt when systemd, rather than the wrapper,
# terminates the standalone post-market audit (#1969).

set -uo pipefail

SERVICE_RESULT_VALUE="${SERVICE_RESULT:-unknown}"
[[ "$SERVICE_RESULT_VALUE" == "success" ]] && exit 0

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
VERDICT_FILE="$REPO_DIR/engine/post_market_audit_verdict.txt"
STATE_FILE="$REPO_DIR/engine/state/post-market-audit-service.state"
AUDIT_LOG="${RALPH_AUDIT_LOG:-$REPO_DIR/logs/audit-runs.jsonl}"
STATE_AUDIT_DATE="$(sed -n 's/^audit_date=//p' "$STATE_FILE" 2>/dev/null | head -1)"
STATE_STARTED_AT="$(sed -n 's/^started_at=//p' "$STATE_FILE" 2>/dev/null | head -1)"
[[ "$STATE_AUDIT_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] \
    || STATE_AUDIT_DATE=""
[[ "$STATE_STARTED_AT" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] \
    || STATE_STARTED_AT=""
AUDIT_DATE="${RALPH_POST_MARKET_AUDIT_DATE:-${STATE_AUDIT_DATE:-$(date -u +%Y-%m-%d)}}"
STARTED_AT="${RALPH_POST_MARKET_AUDIT_STARTED_AT:-${STATE_STARTED_AT:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}}"
EXIT_CODE_VALUE="${EXIT_CODE:-unknown}"
EXIT_STATUS_VALUE="${EXIT_STATUS:-unknown}"
DETAIL="service_result=${SERVICE_RESULT_VALUE} exit_code=${EXIT_CODE_VALUE} exit_status=${EXIT_STATUS_VALUE}"
VERDICT="AUDIT_VERDICT: result=ERROR cat_f=NA date=${AUDIT_DATE} ${DETAIL}"

# The JSONL row is the consumer's durable authority. Check it by this exact
# invocation's start timestamp before appending so a kill between the wrapper's
# append and its marker update cannot create a duplicate error row. The state
# marker supplies the timestamp but is never itself accepted as proof.
if [[ -f "$AUDIT_LOG" ]] && awk -v started_at="$STARTED_AT" '
    index($0, "\"started_at\":\"" started_at "\"") &&
    index($0, "\"check_type\":\"post_market\"") &&
    index($0, "\"source\":\"nightly-batch\"") { found = 1 }
    END { exit(found ? 0 : 1) }
' "$AUDIT_LOG"; then
    exit 0
fi

printf '%s\n' "$VERDICT" > "$VERDICT_FILE"
printf '%s\n' "$VERDICT" >&2
if ! bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch error \
    "${AUDIT_DATE}: standalone producer terminated (${DETAIL}); partial artifact retained" \
    "" "$DETAIL" "$STARTED_AT"; then
    echo "ALARM: failed to persist post-market audit systemd failure receipt" >&2
    exit 1
fi
