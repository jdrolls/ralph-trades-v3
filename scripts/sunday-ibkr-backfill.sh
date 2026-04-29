#!/bin/bash
# Sunday Evening IBKR Backfill
# Waits for IB Gateway, backfills all instruments, re-enables disabled instruments, restarts engine
# Cron: 30 22 * * 0  (Sunday 22:30 UTC = 5:30 PM MT / 6:30 PM ET)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$SCRIPT_DIR/../engine"
LOG_FILE="$ENGINE_DIR/ibkr_backfill.log"
ENV_FILE="$ENGINE_DIR/.env"

# Load Telegram credentials
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            -d chat_id="$TELEGRAM_CHAT_ID" \
            -d parse_mode="HTML" \
            --data-urlencode "text=${msg}" \
            > /dev/null 2>&1 || true
    fi
}

echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') Starting Sunday IBKR backfill..." >> "$LOG_FILE"

# Pre-flight: verify IB Gateway is reachable before spending time in .venv activation.
IB_HOST="127.0.0.1"
IB_PORT="4001"
if ! nc -z -w5 "$IB_HOST" "$IB_PORT" 2>/dev/null; then
    MSG="❌ <b>Sunday IBKR Backfill: ABORTED</b>
IB Gateway not reachable at ${IB_HOST}:${IB_PORT} — backfill skipped.
Start IB Gateway and re-run manually: <code>scripts/sunday-ibkr-backfill.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: IB Gateway not reachable — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

cd "$ENGINE_DIR"
source .venv/bin/activate

# Run backfill with:
# --wait-for-gateway: poll until IB Gateway is online (up to 60 min)
# --reenable: re-enable the 7 instruments that were disabled due to missing data
# --restart-engine: restart ralph-engine to pick up new data + re-enabled instruments
# python3 -u: force unbuffered output so logs appear in real-time through any pipeline
python3 -u "$SCRIPT_DIR/ibkr_backfill.py" \
    --wait-for-gateway \
    --days 365 \
    --reenable "ZS,ZL,ZW,ZC,ZM,MET,6S" \
    --restart-engine \
    >> "$LOG_FILE" 2>&1

EXIT_CODE=$?

if [ $EXIT_CODE -eq 0 ]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') Backfill completed successfully" >> "$LOG_FILE"
else
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') Backfill FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    send_telegram "❌ <b>Sunday IBKR Backfill FAILED</b>
Exit code: ${EXIT_CODE}
Check log: ${LOG_FILE}"
fi

exit $EXIT_CODE
