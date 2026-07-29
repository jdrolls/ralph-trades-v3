#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source ~/live/ralph-trades-v3/engine/.env
MSG="🌱 *Prop Farm Reminder*

Buy your second Tradeify Select 50K account:
• Use code DASH for \$99
• Strategy: *Cosmic Dragon* (orb YM 5m)
• Winner ID: 7763bd69
• Set up SimCT-Tradeify-2 in NinjaTrader
• Link copy trader for Wednesday trading
• [View Strategy](http://ralph.rhds.dev/explorer/7763bd69-f856-41e3-abe7-58a2be6048be)"

TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
  "$SCRIPT_DIR/notify.sh" \
  --type prop_farm_reminder --subject prop_farm --severity INFO \
  --source scripts/prop-farm-reminder.sh --message "$MSG" \
  --parse-mode Markdown --timeout 15
