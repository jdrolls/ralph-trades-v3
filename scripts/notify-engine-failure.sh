#!/bin/bash
# Ralph Engine Failure Notification
# Invoked by ralph-engine-onfailure.service when a user unit fails.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$SCRIPT_DIR/../engine/.env"
UNIT_NAME="${1:-ralph-engine.service}"

# Load Telegram credentials from engine .env
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "ERROR: Telegram credentials not found in $ENV_FILE"
    exit 1
fi

# 1. Service failure details
NRESTARTS=$(systemctl --user show "$UNIT_NAME" -p NRestarts --value 2>/dev/null || echo "unavailable")
RESULT=$(systemctl --user show "$UNIT_NAME" -p Result --value 2>/dev/null || echo "unavailable")
JOURNAL=$(journalctl --user -u "$UNIT_NAME" -n 15 -o cat --no-pager 2>/dev/null || echo "(journal unavailable)")
TIMESTAMP=$(date -u '+%Y-%m-%d %H:%M:%S UTC')

MESSAGE="🚨 ${UNIT_NAME} FAILED

Unit: ${UNIT_NAME}
Result: ${RESULT:-unavailable}
NRestarts: ${NRESTARTS:-unavailable}
Time: ${TIMESTAMP}

-- Recent journal --
${JOURNAL:-\(journal unavailable\)}"

# 2. Send Telegram alert
TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
    "$SCRIPT_DIR/notify.sh" --type "engine_failure" --subject "$UNIT_NAME" \
    --severity CRITICAL --source "scripts/notify-engine-failure.sh" \
    --message "<pre>${MESSAGE}</pre>" --parse-mode HTML --timeout 15 \
    > /dev/null
