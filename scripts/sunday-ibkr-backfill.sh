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

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Send STARTING Telegram FIRST, before any redirect to $LOG_FILE. If the log
# directory is missing/unwritable, the redirect fails under `set -e` and aborts
# the script — sending the alert first guarantees at least one human-visible
# signal even in that edge case. (Surfaced by silent-failure-hunter review of #181.)
send_telegram "🟡 <b>Sunday IBKR Backfill: STARTING</b>
Started at ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting Sunday IBKR backfill..." >> "$LOG_FILE"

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

# Run backfill. CAUTION: the `|| EXIT_CODE=$?` recovery operator is required because
# `set -e` would otherwise abort the script on a non-zero python3 exit before the
# EXIT_CODE capture and the failure-Telegram block can run. That bug masked four
# consecutive Sunday cron failures (issue #181). See gotcha in CLAUDE.md.
#
# --wait-for-gateway: capped to 30 min in ibkr_backfill.py (was 60).
# --reenable: re-enable instruments that successfully receive data; subscription-gated
#             ones (ZW/ZM/ZL/MBT/MET — issue #174) stay disabled if no_data returned.
# --restart-engine: restart ralph-engine to pick up new data + re-enabled instruments.
# python3 -u: unbuffered output so logs appear in real-time through any pipeline.
EXIT_CODE=0
python3 -u "$SCRIPT_DIR/ibkr_backfill.py" \
    --wait-for-gateway \
    --days 365 \
    --reenable "ZS,ZL,ZW,ZC,ZM,MET,6S" \
    --restart-engine \
    >> "$LOG_FILE" 2>&1 || EXIT_CODE=$?

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Backfill completed successfully" >> "$LOG_FILE"
    send_telegram "✅ <b>Sunday IBKR Backfill: COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
Log: ${LOG_FILE}"
else
    echo "$END_TS Backfill FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    # Include last 20 lines of the log so the operator can see WHY without SSHing.
    # Escape HTML-special characters because the log routinely contains things like
    # `<Future ...>`, `<Contract ...>`, and `<stdin>` from Python tracebacks — Telegram
    # `parse_mode=HTML` returns 400 on a stray `<` and our `curl … || true` would
    # swallow that, re-creating the silent-failure mode this fix is meant to eliminate.
    # Order matters: ampersand must be replaced first.
    LOG_TAIL_RAW="$(tail -n 20 "$LOG_FILE" 2>/dev/null || echo '(unable to read log)')"
    LOG_TAIL="$(printf '%s' "$LOG_TAIL_RAW" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')"
    send_telegram "❌ <b>Sunday IBKR Backfill: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
fi

exit "$EXIT_CODE"
