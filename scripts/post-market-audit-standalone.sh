#!/bin/bash
# post-market-audit-standalone.sh — ralph-live money-path audit baseline (#821).
#
# The in-batch wrapper deliberately owns artifact + JSONL production but sends no
# Telegram. This standalone ralph-live job supplies the one daily baseline that
# PMC's ORCHESTRATOR mode expects, without duplicating audit business logic.

set -uo pipefail

AUDIT_DATE="${1:-$(date -u +%Y-%m-%d)}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
VERDICT_FILE="$REPO_DIR/engine/post_market_audit_verdict.txt"
STATE_FILE="$REPO_DIR/engine/state/post-market-audit-service.state"
mkdir -p "$(dirname "$STATE_FILE")"
printf 'audit_date=%s\nstarted_at=%s\nterminal=0\n' \
    "$AUDIT_DATE" "$STARTED_AT" > "$STATE_FILE"

# Capture stdout so the verdict can be relayed, then print it unchanged so the
# systemd journal retains the wrapper's complete operator-facing audit output.
audit_output=""
rc=0
audit_output="$(RALPH_POST_MARKET_AUDIT_STARTED_AT="$STARTED_AT" \
    bash "$SCRIPT_DIR/post-market-audit-wrapper.sh" "$AUDIT_DATE")" || rc=$?
[[ -n "$audit_output" ]] && printf '%s\n' "$audit_output"

verdict_line=""
while IFS= read -r line; do
    if [[ "$line" == AUDIT_VERDICT:* ]]; then
        verdict_line="$line"
        break
    fi
done <<< "$audit_output"

# The wrapper persists this before it emits stdout; retain that durable fallback
# for systemd/journal oddities without reimplementing its artifact or JSONL work.
# Guard on date=$AUDIT_DATE (matches nightly-batch.sh's staleness discipline) so a
# stale verdict file from a prior day can never be relayed as today's baseline.
if [[ -z "$verdict_line" && -f "$VERDICT_FILE" ]]; then
    file_verdict="$(grep -m1 '^AUDIT_VERDICT:' "$VERDICT_FILE" || true)"
    if [[ "$file_verdict" == *"date=${AUDIT_DATE}"* ]]; then
        verdict_line="$file_verdict"
    elif [[ -n "$file_verdict" ]]; then
        echo "WARN: verdict file is stale (not date=${AUDIT_DATE}); baseline Telegram skipped" >&2
    fi
fi

if [[ -z "$verdict_line" ]]; then
    echo "WARN: post-market audit produced no AUDIT_VERDICT line; Telegram baseline skipped" >&2
elif [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    # The journal remains a visible second channel when the unit lacks its .env.
    echo "WARN: Telegram creds are unset; skipping post-market audit baseline Telegram" >&2
else
    telegram_rc=0
    # --timeout bounds a hung Telegram call (feedback_curl_silent_telegram_failure;
    # matches nightly-batch.sh's send_telegram()) so a network stall can't eat into
    # the audit's TimeoutStartSec budget after the audit itself already completed.
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type post_market_audit_baseline --subject "$AUDIT_DATE" --severity DIGEST \
        --source scripts/post-market-audit-standalone.sh --message "$verdict_line" \
        --parse-mode none --timeout 15 || telegram_rc=$?
    if [[ "$telegram_rc" != "0" ]]; then
        echo "WARN: post-market audit Telegram transport failed (rc=$telegram_rc)" >&2
    fi
fi

# A notification failure must not hide the underlying audit's real outcome.
exit "$rc"
