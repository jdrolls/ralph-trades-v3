#!/bin/bash
# post-market-audit-wrapper.sh — deterministic in-batch post-market audit.
# Emits a verdict file + JSONL audit entry, intentionally no Telegram.

set -uo pipefail

AUDIT_DATE="${1:-$(date -u +%Y-%m-%d)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# Script-relative like nightly-batch's ENGINE_DIR — survives a relocated checkout
# (review finding: $HOME-hardcoded paths only coincide by host convention).
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ARTIFACT_DIR="$REPO_DIR/logs/post-market-audit"
mkdir -p "$ARTIFACT_DIR"
ARTIFACT="$ARTIFACT_DIR/${AUDIT_DATE}.log"
VERDICT_FILE="$REPO_DIR/engine/post_market_audit_verdict.txt"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

rc=0
bash "$SCRIPT_DIR/run_full_post_market_audit.sh" "$AUDIT_DATE" > "$ARTIFACT" 2>&1 || rc=$?

CAT_F=$(grep -cE "CATEGORY F|F_BUG|EXECUTION-LOGIC BUG|phantom trade|missing risk-gate|direction mismatch mid" "$ARTIFACT" || true)

# A grep ERROR (artifact unreadable/vanished) prints nothing — distinct from a clean
# zero match. A non-numeric count must take the ERROR path, never ship a malformed
# `cat_f=` the consumer's cat_f=[0-9]+ validation would reject as a daily fallback.
if ! [[ "$CAT_F" =~ ^[0-9]+$ ]]; then
    echo "ALARM: post-market audit artifact unreadable at $ARTIFACT (CAT_F='$CAT_F')"
    [[ "$rc" == "0" ]] && rc=1
fi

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

    # The JSONL row is the CONSUMER'S GATE SIGNAL (PMC skill Step -2 keys on it).
    # A swallowed append failure here means the skill silently falls back to manual
    # mode every day with the root cause never named — escalate loudly instead:
    # ALARM token in the batch log + non-zero exit so the batch marks the job ❌.
    if ! bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch "$log_result" "${AUDIT_DATE}: in-batch audit complete, cat_f=${CAT_F}, artifact=${ARTIFACT}" "" "" "$STARTED_AT"; then
        echo "ALARM: audit-runs JSONL append FAILED — consumer gate signal lost (PMC skill will fall back to manual mode)"
        exit 1
    fi
    exit 0
fi

verdict="AUDIT_VERDICT: result=ERROR cat_f=NA date=${AUDIT_DATE} rc=${rc}"
printf '%s\n' "$verdict" > "$VERDICT_FILE"
printf '%s\n' "$verdict"

# Preserve the audit script's failure code; surface (don't swallow) an append failure.
if ! bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch error "${AUDIT_DATE}: audit script exited ${rc}" "" "audit script exited ${rc}" "$STARTED_AT"; then
    echo "ALARM: audit-runs JSONL append FAILED on error path — consumer gate signal lost"
fi
exit "$rc"
