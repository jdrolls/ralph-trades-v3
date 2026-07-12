#!/bin/bash
# post-market-audit-standalone.sh — ralph-live money-path audit baseline (#821).
#
# The in-batch wrapper deliberately owns artifact + JSONL production but sends no
# Telegram. This standalone ralph-live job supplies the one daily baseline that
# PMC's ORCHESTRATOR mode expects, without duplicating audit business logic.

set -uo pipefail

AUDIT_DATE="${1:-$(date -u +%Y-%m-%d)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
VERDICT_FILE="$REPO_DIR/engine/post_market_audit_verdict.txt"

# Capture stdout so the verdict can be relayed, then print it unchanged so the
# systemd journal retains the wrapper's complete operator-facing audit output.
audit_output=""
rc=0
audit_output="$(bash "$SCRIPT_DIR/post-market-audit-wrapper.sh" "$AUDIT_DATE")" || rc=$?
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
    http_code=""
    telegram_rc=0
    # --max-time bounds a hung Telegram call (feedback_curl_silent_telegram_failure;
    # matches nightly-batch.sh's send_telegram()) so a network stall can't eat into
    # the audit's TimeoutStartSec budget after the audit itself already completed.
    http_code="$(curl -sS --max-time 15 -o /dev/null -w '%{http_code}' -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=$verdict_line")" || telegram_rc=$?
    if [[ "$telegram_rc" != "0" ]]; then
        echo "WARN: post-market audit Telegram transport failed (rc=$telegram_rc)" >&2
    elif [[ ! "$http_code" =~ ^2[0-9][0-9]$ ]]; then
        echo "WARN: post-market audit Telegram returned HTTP ${http_code:-missing}" >&2
    fi
fi

# A notification failure must not hide the underlying audit's real outcome.
exit "$rc"
