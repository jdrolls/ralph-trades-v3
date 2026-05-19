#!/bin/bash
# send_post_market_telegram.sh — send a single Telegram message via the Ralph
# bot credentials in engine/.env. Wrapper exists so L4-restricted callers can
# emit a Telegram notification without composing curl inline.
#
# Usage: bash send_post_market_telegram.sh <verdict> <bug_count> <issues> <strategies> <trades>
#
# Example: bash send_post_market_telegram.sh FAIL 1 "#301" 25 79

set -uo pipefail

VERDICT="${1:?VERDICT required}"
BUG_COUNT="${2:?BUG_COUNT required}"
ISSUES="${3:-}"
STRATEGIES="${4:?STRATEGIES required}"
TRADES="${5:?TRADES required}"
AUDIT_DATE="${6:-$(date -u +%Y-%m-%d)}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$(dirname "$SCRIPT_DIR")/engine/.env"

if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "ERROR: TELEGRAM_BOT_TOKEN/CHAT_ID not in $ENV_FILE" >&2
    exit 2
fi

case "$VERDICT" in
    PASS)
        ICON="✅"
        FIDELITY="PASS — 0 execution bugs"
        ;;
    PARTIAL)
        ICON="⚠️"
        FIDELITY="PARTIAL — $BUG_COUNT execution bug(s) (single-layer attestation)"
        ;;
    FAIL|*)
        ICON="⚠️"
        FIDELITY="FAIL — $BUG_COUNT execution bug(s) filed: $ISSUES"
        ;;
esac

MSG="$ICON Post-Market Audit — $AUDIT_DATE
Fidelity: $FIDELITY
Traded: $STRATEGIES strategies, $TRADES trades
📄 MEMORY/REPORTS/post-market/$AUDIT_DATE.md"

HTTP=$(curl -s -o /tmp/tg_resp.$$ -w '%{http_code}' \
    -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
    --data-urlencode "text=${MSG}")
RC=$?

if [[ "$RC" -ne 0 ]]; then
    echo "ERROR: curl exit $RC" >&2
    cat /tmp/tg_resp.$$ >&2
    rm -f /tmp/tg_resp.$$
    exit 1
fi

if [[ "$HTTP" != "200" ]]; then
    echo "ERROR: Telegram HTTP $HTTP" >&2
    cat /tmp/tg_resp.$$ >&2
    rm -f /tmp/tg_resp.$$
    exit 1
fi

rm -f /tmp/tg_resp.$$
echo "telegram_sent: $ICON $VERDICT $AUDIT_DATE bugs=$BUG_COUNT issues=$ISSUES"
