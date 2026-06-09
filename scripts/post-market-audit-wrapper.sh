#!/bin/bash
# post-market-audit-wrapper.sh — deterministic in-batch post-market audit.
# Emits a verdict file + JSONL audit entry, intentionally no Telegram.

set -uo pipefail

AUDIT_DATE="${1:-$(date -u +%Y-%m-%d)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ARTIFACT_DIR="$HOME/live/ralph-trades-v3/logs/post-market-audit"
mkdir -p "$ARTIFACT_DIR"
ARTIFACT="$ARTIFACT_DIR/${AUDIT_DATE}.log"
VERDICT_FILE="$HOME/live/ralph-trades-v3/engine/post_market_audit_verdict.txt"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

rc=0
bash "$SCRIPT_DIR/run_full_post_market_audit.sh" "$AUDIT_DATE" > "$ARTIFACT" 2>&1 || rc=$?

CAT_F=$(grep -cE "CATEGORY F|F_BUG|EXECUTION-LOGIC BUG|phantom trade|missing risk-gate|direction mismatch mid" "$ARTIFACT" || true)

if [[ "$rc" == "0" ]]; then
    result="PASS"
    log_result="pass"
    if [[ "$CAT_F" != "0" ]]; then
        result="FINDINGS"
        log_result="fail"
    fi

    verdict="AUDIT_VERDICT: result=${result} cat_f=${CAT_F} date=${AUDIT_DATE} artifact=${ARTIFACT}"
    printf '%s\n' "$verdict" > "$VERDICT_FILE"
    printf '%s\n' "$verdict"

    # Audit JSONL is observability only; verdict file/stdout define wrapper outcome.
    bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch "$log_result" "${AUDIT_DATE}: in-batch audit complete, cat_f=${CAT_F}, artifact=${ARTIFACT}" "" "" "$STARTED_AT" || true
    exit 0
fi

verdict="AUDIT_VERDICT: result=ERROR cat_f=NA date=${AUDIT_DATE} rc=${rc}"
printf '%s\n' "$verdict" > "$VERDICT_FILE"
printf '%s\n' "$verdict"

# Audit JSONL is observability only; preserve the audit script's failure code.
bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch error "${AUDIT_DATE}: audit script exited ${rc}" "" "audit script exited ${rc}" "$STARTED_AT" || true
exit "$rc"
