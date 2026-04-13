#!/bin/bash
source ~/live/ralph-trades-v3/engine/.env
MSG="🌱 *Prop Farm Reminder*

Buy your second Tradeify Select 50K account:
• Use code DASH for \$99
• Strategy: *Cosmic Dragon* (orb YM 5m)
• Winner ID: 7763bd69
• Set up SimCT-Tradeify-2 in NinjaTrader
• Link copy trader for Wednesday trading
• [View Strategy](http://ralph.rhds.dev/explorer/7763bd69-f856-41e3-abe7-58a2be6048be)"

curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
  -d chat_id="${TELEGRAM_CHAT_ID}" \
  -d parse_mode="Markdown" \
  -d text="$MSG"
