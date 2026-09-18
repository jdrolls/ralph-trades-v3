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
STARTED_AT="${RALPH_POST_MARKET_AUDIT_STARTED_AT:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
STATE_FILE="$REPO_DIR/engine/state/post-market-audit-service.state"

mark_terminal_receipt() {
    local state_tmp="${STATE_FILE}.tmp.$$"
    mkdir -p "$(dirname "$STATE_FILE")" || return 1
    printf 'audit_date=%s\nstarted_at=%s\nterminal=1\n' \
        "$AUDIT_DATE" "$STARTED_AT" > "$state_tmp" || return 1
    mv -f "$state_tmp" "$STATE_FILE"
}

rc=0
bash "$SCRIPT_DIR/run_full_post_market_audit.sh" "$AUDIT_DATE" > "$ARTIFACT" 2>&1 || rc=$?

# #1155 — PREFER the audit's own authoritative Category F/I count. The legacy text-grep below
# also matched the pre-downgrade "F_BUG_*:" explanation text that post_market_audit.py retains
# on rows whose FINAL category is G_DATA_QUALITY_DEGRADED, so a bar-starved session shipped
# cat_f=28 when the real finding count was 6 (2026-07-24 artifact). The token is emitted by
# post_market_audit.py right after the FINDINGS rollup.
CAT_F="$(grep -oE '^AUDIT_CAT_F_COUNT=[0-9]+$' "$ARTIFACT" 2>/dev/null | tail -1 | cut -d= -f2)"
if [[ -z "$CAT_F" ]]; then
    # Fall back LOUDLY (never silently): a pre-#1155 artifact, or an audit that died before the
    # rollup. The legacy grep can only over-count, so the fallback stays fail-loud, not fail-open.
    echo "WARN: artifact carries no AUDIT_CAT_F_COUNT — falling back to legacy text-grep cat_f (may be inflated by downgraded rows)"
    CAT_F=$(grep -cE "CATEGORY F|F_BUG|EXECUTION-LOGIC BUG|phantom trade|missing risk-gate|direction mismatch mid" "$ARTIFACT" || true)
fi

# A grep ERROR (artifact unreadable/vanished) prints nothing — distinct from a clean
# zero match. A non-numeric count must take the ERROR path, never ship a malformed
# `cat_f=` the consumer's cat_f=[0-9]+ validation would reject as a daily fallback.
if ! [[ "$CAT_F" =~ ^[0-9]+$ ]]; then
    echo "ALARM: post-market audit artifact unreadable at $ARTIFACT (CAT_F='$CAT_F')"
    [[ "$rc" == "0" ]] && rc=1
fi

# Producer degradation markers are authoritative independently of Category F.
# A later terminal-order category can supersede a strategy's displayed data
# category, so preserve both the specific markers and generic PARTIAL verdict.
LIVE_BAR_DEGRADED=false
EXECUTION_OUTCOME_DEGRADED=false
AUDIT_PARTIAL=false
if grep -q '^AUDIT_LIVE_BAR_DEGRADED=true' "$ARTIFACT"; then
    LIVE_BAR_DEGRADED=true
fi
if grep -q '^AUDIT_EXECUTION_OUTCOME_DEGRADED=true' "$ARTIFACT"; then
    EXECUTION_OUTCOME_DEGRADED=true
fi
if grep -q '^AUDIT_VERDICT=PARTIAL$' "$ARTIFACT"; then
    AUDIT_PARTIAL=true
fi

if [[ "$rc" == "0" ]]; then
    result="PASS"
    log_result="pass"
    if [[ "$CAT_F" != "0" ]]; then
        result="FINDINGS"
        log_result="fail"
    elif [[ "$LIVE_BAR_DEGRADED" == "true" || "$EXECUTION_OUTCOME_DEGRADED" == "true" || "$AUDIT_PARTIAL" == "true" ]]; then
        result="PARTIAL"
        log_result="partial"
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
    if ! mark_terminal_receipt; then
        # The JSONL row above is already durable and remains the authority. This
        # marker failure is loud because ExecStopPost may need to deduplicate by
        # scanning that row instead of taking the fast marker path.
        echo "ALARM: terminal receipt marker write FAILED after durable JSONL append"
    fi
    exit 0
fi

verdict="AUDIT_VERDICT: result=ERROR cat_f=NA date=${AUDIT_DATE} rc=${rc}"
printf '%s\n' "$verdict" > "$VERDICT_FILE"
printf '%s\n' "$verdict"

# Preserve the audit script's failure code; surface (don't swallow) an append failure.
if ! bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch error "${AUDIT_DATE}: audit script exited ${rc}" "" "audit script exited ${rc}" "$STARTED_AT"; then
    echo "ALARM: audit-runs JSONL append FAILED on error path — consumer gate signal lost"
elif ! mark_terminal_receipt; then
    echo "ALARM: terminal receipt marker write FAILED after durable error JSONL append"
fi
exit "$rc"
