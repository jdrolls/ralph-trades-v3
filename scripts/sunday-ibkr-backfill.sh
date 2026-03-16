#!/bin/bash
# Sunday Evening IBKR Backfill
# Waits for IB Gateway, backfills all instruments, re-enables disabled instruments, restarts engine
# Cron: 30 22 * * 0  (Sunday 22:30 UTC = 5:30 PM MT / 6:30 PM ET)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$SCRIPT_DIR/../engine"
LOG_FILE="$ENGINE_DIR/ibkr_backfill.log"

echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') Starting Sunday IBKR backfill..." >> "$LOG_FILE"

cd "$ENGINE_DIR"
source .venv/bin/activate

# Run backfill with:
# --wait-for-gateway: poll until IB Gateway is online (up to 60 min)
# --reenable: re-enable the 7 instruments that were disabled due to missing data
# --restart-engine: restart ralph-engine to pick up new data + re-enabled instruments
python3 "$SCRIPT_DIR/ibkr_backfill.py" \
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
fi

exit $EXIT_CODE
