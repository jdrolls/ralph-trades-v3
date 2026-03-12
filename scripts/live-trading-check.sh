#!/bin/bash
# Ralph Live Trading System Health Check
# Monitors: IB Gateway, ralph-live executor, Tradovate auth, market data
# Auto-fixes common issues, alerts via Telegram if intervention needed.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"

# Load Telegram credentials
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "ERROR: Telegram credentials not found in $ENV_FILE"
    exit 1
fi

export PGPASSWORD=ralph
DB_ARGS="-h localhost -U ralph -d ralph -t -A"

run_query() {
    psql $DB_ARGS -c "$1" 2>/dev/null | head -1 | tr -d ' '
}

send_telegram() {
    local msg="$1"
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" \
        -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" \
        > /dev/null 2>&1
}

ALERTS=""
FIXES=""
ALL_OK=true

# ============================================================
# 1. IB Gateway (market data source)
# ============================================================
IB_PORT_UP=$(ss -tlnp | grep ':4001 ' | grep -v socat | wc -l)
IB_CONTAINER=$(docker ps --filter "name=ib-gateway" --filter "status=running" --format "{{.Status}}" 2>/dev/null)

if [[ -z "$IB_CONTAINER" ]]; then
    ALERTS="${ALERTS}IB Gateway container NOT running\n"
    ALL_OK=false
    # Auto-fix: start container
    docker start ib-gateway 2>/dev/null && FIXES="${FIXES}Started ib-gateway container\n" || true
elif [[ "$IB_PORT_UP" -lt 1 ]]; then
    ALERTS="${ALERTS}IB Gateway port 4001 NOT listening (container up but API down)\n"
    ALL_OK=false
    # Auto-fix: restart container
    docker restart ib-gateway 2>/dev/null && FIXES="${FIXES}Restarted ib-gateway (port 4001 was down)\n" || true
fi

# Check IB Gateway logs for recent TOTP success or errors
IB_RECENT_TOTP=$(docker logs ib-gateway --since 30m 2>&1 | grep -c "TOTP OK clicked" || echo "0")
IB_RECENT_ERROR=$(docker logs ib-gateway --since 30m 2>&1 | grep -c "server error" || echo "0")

# ============================================================
# 2. ralph-live executor service
# ============================================================
LIVE_ACTIVE=$(sudo systemctl is-active ralph-live 2>/dev/null || echo "inactive")
LIVE_PID=$(sudo systemctl show ralph-live --property=MainPID --value 2>/dev/null || echo "0")

if [[ "$LIVE_ACTIVE" != "active" ]]; then
    ALERTS="${ALERTS}ralph-live service is ${LIVE_ACTIVE}\n"
    ALL_OK=false
    # Auto-fix: restart service
    sudo systemctl restart ralph-live 2>/dev/null && FIXES="${FIXES}Restarted ralph-live service\n" || true
fi

# Check executor log for recent activity and errors
LOG_FILE="$ENGINE_DIR/live-executor.log"
if [[ -f "$LOG_FILE" ]]; then
    # Last log line timestamp
    LAST_LOG=$(tail -1 "$LOG_FILE" 2>/dev/null | grep -oP '^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}' || echo "")

    # Count connection timeouts in last 30 min
    THIRTY_MIN_AGO=$(date -u -d '30 minutes ago' '+%Y-%m-%d %H:%M' 2>/dev/null || date -u -v-30M '+%Y-%m-%d %H:%M' 2>/dev/null || echo "")
    if [[ -n "$THIRTY_MIN_AGO" ]]; then
        TIMEOUT_COUNT=$(grep "ibkr_connection_timeout" "$LOG_FILE" | awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' | wc -l)
    else
        TIMEOUT_COUNT=$(tail -100 "$LOG_FILE" | grep -c "ibkr_connection_timeout" || echo "0")
    fi

    # Check if bars are being loaded
    BARS_LOADED=$(tail -200 "$LOG_FILE" | grep -c "ibkr_bars_loaded" || echo "0")

    # Check for recent signals/trades
    SIGNALS_TODAY=$(tail -500 "$LOG_FILE" | grep -c "executing_signal" || echo "0")

    if [[ "$TIMEOUT_COUNT" -gt 10 ]]; then
        ALERTS="${ALERTS}Executor has ${TIMEOUT_COUNT} IB Gateway timeouts (last 30min)\n"
        ALL_OK=false
        # Auto-fix: restart executor to reconnect
        sudo systemctl restart ralph-live 2>/dev/null && FIXES="${FIXES}Restarted ralph-live (excessive timeouts)\n" || true
    fi

    if [[ "$BARS_LOADED" -eq 0 && "$LIVE_ACTIVE" == "active" ]]; then
        ALERTS="${ALERTS}Executor running but NO bars loaded — check IB Gateway\n"
        ALL_OK=false
    fi
else
    ALERTS="${ALERTS}Executor log file missing: ${LOG_FILE}\n"
    ALL_OK=false
fi

# ============================================================
# 3. Database — live strategies and recent orders
# ============================================================
ENABLED_COUNT=$(run_query "SELECT COUNT(*) FROM live_strategies WHERE is_enabled = TRUE")
ORDERS_TODAY=$(run_query "SELECT COUNT(*) FROM live_orders WHERE created_at >= CURRENT_DATE")
REJECTED_TODAY=$(run_query "SELECT COUNT(*) FROM live_orders WHERE created_at >= CURRENT_DATE AND status = 'Rejected'")
FILLED_TODAY=$(run_query "SELECT COUNT(*) FROM live_orders WHERE created_at >= CURRENT_DATE AND status = 'Filled'")

if [[ "${ENABLED_COUNT:-0}" -eq 0 ]]; then
    ALERTS="${ALERTS}No live strategies enabled!\n"
    ALL_OK=false
fi

if [[ "${REJECTED_TODAY:-0}" -gt 0 && "${FILLED_TODAY:-0}" -eq 0 ]]; then
    ALERTS="${ALERTS}All orders today REJECTED (${REJECTED_TODAY} rejected, 0 filled)\n"
    ALL_OK=false
fi

# ============================================================
# 4. Tradovate auth check (can we get a token?)
# ============================================================
TRADOVATE_OK="unknown"
cd "$ENGINE_DIR" 2>/dev/null
if [[ -f ".venv/bin/python" ]]; then
    TRADOVATE_OK=$(.venv/bin/python -c "
import asyncio, sys
sys.path.insert(0, '.')
async def check():
    try:
        from src.tradovate.auth import TradovateAuth
        auth = TradovateAuth()
        token = await auth.get_token()
        print('ok' if token else 'fail')
    except Exception as e:
        print(f'fail: {e}')
asyncio.run(check())
" 2>/dev/null || echo "fail")
fi

if [[ "$TRADOVATE_OK" != "ok" ]]; then
    ALERTS="${ALERTS}Tradovate auth failed: ${TRADOVATE_OK}\n"
    ALL_OK=false
fi

# ============================================================
# Build report
# ============================================================
NOW=$(date '+%Y-%m-%d %H:%M %Z')

if [[ "$ALL_OK" == true ]]; then
    # All good — only send at scheduled report times (not every check)
    # Check if called with --report flag for scheduled reports
    if [[ "${1:-}" == "--report" ]]; then
        MESSAGE="<b>Ralph Live Trading — All Systems OK</b>
<pre>
Time: ${NOW}
IB Gateway: up (port 4001)
Executor: ${LIVE_ACTIVE} (PID ${LIVE_PID})
Strategies: ${ENABLED_COUNT} enabled
Tradovate: authenticated
Orders today: ${ORDERS_TODAY} (${FILLED_TODAY} filled, ${REJECTED_TODAY} rejected)
IB TOTP logins (30m): ${IB_RECENT_TOTP}
</pre>"
        send_telegram "$MESSAGE"
    fi
    echo "[$NOW] All systems OK"
else
    # Problems found — always alert
    MESSAGE="<b>RALPH LIVE TRADING ALERT</b>

<b>Issues:</b>
<pre>$(echo -e "$ALERTS")</pre>"

    if [[ -n "$FIXES" ]]; then
        MESSAGE="${MESSAGE}
<b>Auto-fixes applied:</b>
<pre>$(echo -e "$FIXES")</pre>"
    fi

    MESSAGE="${MESSAGE}
<b>Status:</b>
<pre>
Time: ${NOW}
IB Gateway: container=${IB_CONTAINER:-DOWN} port4001=${IB_PORT_UP}
Executor: ${LIVE_ACTIVE} (PID ${LIVE_PID})
Strategies: ${ENABLED_COUNT} enabled
Tradovate: ${TRADOVATE_OK}
Orders today: ${ORDERS_TODAY} (${FILLED_TODAY} filled, ${REJECTED_TODAY} rejected)
</pre>"

    send_telegram "$MESSAGE"
    echo "[$NOW] ALERT sent — issues found"
    echo -e "$ALERTS"
fi
