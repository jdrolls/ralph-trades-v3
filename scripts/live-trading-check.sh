#!/bin/bash
# Ralph Live Trading System Health Check (V4.1)
# Monitors: IB Gateway, ralph-live executor, CrossTrade API, engine,
#           NinjaTrader data subscriptions, per-strategy signals, IBKR bars
# Auto-fixes common issues, alerts via Telegram if intervention needed.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"

# Load credentials
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
    CROSSTRADE_SECRET_KEY=$(grep '^CROSSTRADE_SECRET_KEY=' "$ENV_FILE" | cut -d= -f2-)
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

run_query_full() {
    psql $DB_ARGS -c "$1" 2>/dev/null
}

send_telegram() {
    local msg="$1"
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" \
        -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" \
        > /dev/null 2>&1
}

# User-level systemctl — works from cron/sudo by targeting administrator's session
ADMIN_UID=1000
user_systemctl() {
    # Try direct first (works when running as administrator)
    systemctl --user "$@" 2>/dev/null && return
    # Fall back to targeting via XDG_RUNTIME_DIR (works from sudo/cron)
    XDG_RUNTIME_DIR="/run/user/${ADMIN_UID}" systemctl --user "$@" 2>/dev/null && return
    # Last resort: use machinectl/loginctl
    sudo -u administrator XDG_RUNTIME_DIR="/run/user/${ADMIN_UID}" systemctl --user "$@" 2>/dev/null
}

ALERTS=""
FIXES=""
ALL_OK=true
LOG_FILE="$ENGINE_DIR/live-executor.log"

# Timestamp for "last 30 min" log filtering
THIRTY_MIN_AGO=$(date -u -d '30 minutes ago' '+%Y-%m-%d %H:%M' 2>/dev/null || date -u -v-30M '+%Y-%m-%d %H:%M' 2>/dev/null || echo "")

# ============================================================
# 1. IB Gateway (market data source)
# ============================================================
IB_PORT_UP=$(ss -tlnp | grep ':4001 ' | grep -v socat | wc -l)
IB_CONTAINER=$(docker ps --filter "name=ib-gateway" --filter "status=running" --format "{{.Status}}" 2>/dev/null)

if [[ -z "$IB_CONTAINER" ]]; then
    ALERTS="${ALERTS}IB Gateway container NOT running\n"
    ALL_OK=false
    docker start ib-gateway 2>/dev/null && FIXES="${FIXES}Started ib-gateway container\n" || true
elif [[ "$IB_PORT_UP" -lt 1 ]]; then
    ALERTS="${ALERTS}IB Gateway port 4001 NOT listening (container up but API down)\n"
    ALL_OK=false
    docker restart ib-gateway 2>/dev/null && FIXES="${FIXES}Restarted ib-gateway (port 4001 was down)\n" || true
fi

IB_RECENT_TOTP=$(docker logs ib-gateway --since 30m 2>&1 | grep -c "TOTP OK clicked" || echo "0")

# ============================================================
# 2. ralph-live executor service
# ============================================================
LIVE_ACTIVE=$(sudo systemctl is-active ralph-live 2>/dev/null || echo "inactive")
LIVE_PID=$(sudo systemctl show ralph-live --property=MainPID --value 2>/dev/null || echo "0")

if [[ "$LIVE_ACTIVE" != "active" ]]; then
    ALERTS="${ALERTS}ralph-live service is ${LIVE_ACTIVE}\n"
    ALL_OK=false
    sudo systemctl restart ralph-live 2>/dev/null && FIXES="${FIXES}Restarted ralph-live service\n" || true
fi

# ============================================================
# 3. IBKR bars loaded per instrument
# ============================================================
BARS_LOADED=0
BARS_DETAIL=""
if [[ -f "$LOG_FILE" ]]; then
    # Check which instruments have bars in the last 200 log lines
    BARS_LOADED=$(tail -200 "$LOG_FILE" | grep -c "ibkr_bars_loaded" || echo "0")

    # Get per-instrument bar status from most recent startup
    LAST_START_LINE=$(grep -n "executor_starting" "$LOG_FILE" | tail -1 | cut -d: -f1)
    if [[ -n "$LAST_START_LINE" ]]; then
        BARS_DETAIL=$(tail -n +"$LAST_START_LINE" "$LOG_FILE" | grep "ibkr_bars_loaded" | sed 's/.*instrument=\([^ ]*\) bars=\([0-9]*\)/\1: \2 bars/' | sort -u)
    fi

    # Get expected instruments from executor startup
    EXPECTED_INSTRUMENTS=$(tail -n +"${LAST_START_LINE:-1}" "$LOG_FILE" | grep "executor_starting" | tail -1 | grep -oP "instruments=\[.*?\]" || echo "")

    if [[ "$BARS_LOADED" -eq 0 && "$LIVE_ACTIVE" == "active" ]]; then
        ALERTS="${ALERTS}Executor running but NO bars loaded — check IB Gateway\n"
        ALL_OK=false
    fi

    # Check for IBKR connection errors in last 30 min
    if [[ -n "$THIRTY_MIN_AGO" ]]; then
        IBKR_CONN_REFUSED=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep -c "ibkr_connection_refused" || echo "0")
    IBKR_CONN_REFUSED="${IBKR_CONN_REFUSED//[^0-9]/}"
    IBKR_CONN_REFUSED="${IBKR_CONN_REFUSED:-0}"
    else
        IBKR_CONN_REFUSED=$(tail -200 "$LOG_FILE" | grep -c "ibkr_connection_refused" || echo "0")
    fi

    if [[ "$IBKR_CONN_REFUSED" -gt 10 ]]; then
        ALERTS="${ALERTS}IBKR connection refused ${IBKR_CONN_REFUSED}x (last 30min) — gateway may be restarting\n"
        ALL_OK=false
    fi
else
    ALERTS="${ALERTS}Executor log file missing: ${LOG_FILE}\n"
    ALL_OK=false
fi

# ============================================================
# 4. CrossTrade API connectivity
# ============================================================
CT_STATUS="unknown"
if [[ -n "${CROSSTRADE_SECRET_KEY:-}" ]]; then
    CT_RESPONSE=$(curl -s -o /dev/null -w '%{http_code}' \
        'https://app.crosstrade.io/v1/api/positions' \
        -H "Authorization: Bearer ${CROSSTRADE_SECRET_KEY}" \
        --max-time 10 2>/dev/null || echo "000")
    if [[ "$CT_RESPONSE" == "200" ]]; then
        CT_STATUS="ok"
    else
        CT_STATUS="fail (HTTP ${CT_RESPONSE})"
        ALERTS="${ALERTS}CrossTrade API unreachable (HTTP ${CT_RESPONSE})\n"
        ALL_OK=false
    fi
else
    CT_STATUS="no key"
    ALERTS="${ALERTS}CROSSTRADE_SECRET_KEY not set in .env\n"
    ALL_OK=false
fi

# ============================================================
# 5. NinjaTrader market data rejections (per strategy)
# ============================================================
REJECTION_DETAIL=""
NT_DATA_ALERT=false
if [[ -f "$LOG_FILE" && -n "$THIRTY_MIN_AGO" ]]; then
    # Count "Market data unavailable" rejections per strategy in last 30 min
    RECENT_REJECTIONS=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep "order_rejected.*Market data unavailable" || true)
    if [[ -n "$RECENT_REJECTIONS" ]]; then
        NT_DATA_ALERT=true
        ALL_OK=false
        # Extract per-strategy counts
        REJECTION_DETAIL=$(echo "$RECENT_REJECTIONS" | grep -oP "strategy_id=\d+ error=Market data unavailable for '\K[^']*" | sort | uniq -c | sort -rn | while read cnt instr; do
            echo "  ${instr}: ${cnt} rejections"
        done)
        ALERTS="${ALERTS}NinjaTrader data unavailable — orders rejected:\n${REJECTION_DETAIL}\nFix: Open charts in NinjaTrader for these instruments\n"
    fi
fi

# Also check for high rejection rate (any type) in last 30 min
if [[ -f "$LOG_FILE" && -n "$THIRTY_MIN_AGO" ]]; then
    TOTAL_REJECTIONS_30M=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep -c "order_rejected" || echo "0")
    TOTAL_REJECTIONS_30M="${TOTAL_REJECTIONS_30M//[^0-9]/}"
    TOTAL_REJECTIONS_30M="${TOTAL_REJECTIONS_30M:-0}"
    TOTAL_SIGNALS_30M=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep -c "executing_signal" || echo "0")
    TOTAL_SIGNALS_30M="${TOTAL_SIGNALS_30M//[^0-9]/}"
    TOTAL_SIGNALS_30M="${TOTAL_SIGNALS_30M:-0}"
    if [[ "$TOTAL_REJECTIONS_30M" -gt 10 ]]; then
        ALERTS="${ALERTS}High rejection rate: ${TOTAL_REJECTIONS_30M} rejections / ${TOTAL_SIGNALS_30M} signals (last 30min)\n"
        ALL_OK=false
    fi
fi

# ============================================================
# 6. Database — live strategies and positions
# ============================================================
ENABLED_COUNT=$(run_query "SELECT COUNT(*) FROM live_strategies WHERE is_enabled = TRUE")
OPEN_POSITIONS=$(run_query "SELECT COUNT(*) FROM live_positions WHERE closed_at IS NULL")

# Per-strategy status formatted for Telegram
STRATEGY_STATUS=$(psql $DB_ARGS -c "
SELECT '#' || ls.id || ' ' || st.name || ' ' || w.instrument_id
       || ' | ' || sa.name
       || ' | pos=' || COALESCE(ls.current_position, 0)
       || ' | day=$' || ROUND(ls.daily_pnl::numeric, 0)
       || ' | tot=$' || ROUND(ls.total_pnl::numeric, 0)
FROM live_strategies ls
JOIN winners w ON w.id = ls.winner_id
JOIN strategy_types st ON st.id = w.strategy_type_id
JOIN sim_accounts sa ON sa.id = ls.sim_account_id
WHERE ls.is_enabled = true
ORDER BY ls.id;
" 2>/dev/null | grep -v '^$' | head -20)

if [[ "${ENABLED_COUNT:-0}" -eq 0 ]]; then
    ALERTS="${ALERTS}No live strategies enabled!\n"
    ALL_OK=false
fi

# Check for stale strategies (enabled but no signal activity in 24h during weekdays)
DOW=$(date -u +%u)  # 1=Monday ... 7=Sunday
if [[ "$DOW" -ge 1 && "$DOW" -le 5 ]]; then
    # Check strategies with no trades in 3 days (uses live_positions, not in-memory state)
    # Only flag strategies >48h old that have previously traded
    STALE_STRATEGIES=$(run_query "
        SELECT COUNT(*) FROM live_strategies ls
        WHERE ls.is_enabled = true
          AND ls.created_at < NOW() - INTERVAL '48 hours'
          AND EXISTS (SELECT 1 FROM live_positions lp WHERE lp.live_strategy_id = ls.id)
          AND NOT EXISTS (
              SELECT 1 FROM live_positions lp
              WHERE lp.live_strategy_id = ls.id
                AND lp.opened_at > NOW() - INTERVAL '3 days'
          )
    ")
    if [[ "${STALE_STRATEGIES:-0}" -gt 0 ]]; then
        ALERTS="${ALERTS}${STALE_STRATEGIES} strategies with trades >3 days ago (may be stuck)\n"
        ALL_OK=false
    fi
fi

# ============================================================
# 7. Backtesting engine status
# ============================================================
ENGINE_ACTIVE=$(user_systemctl is-active ralph-engine || echo "inactive")
ENGINE_WORKERS=$(ps aux | grep 'src.coordinator --workers' | grep -v grep | wc -l | tr -d ' ')

if [[ "$ENGINE_ACTIVE" != "active" ]]; then
    # Double-check with process count — systemctl might fail but engine is running
    if [[ "$ENGINE_WORKERS" -gt 0 ]]; then
        ENGINE_ACTIVE="active (via ps)"
    else
        ALERTS="${ALERTS}ralph-engine not running (0 workers)\n"
        ALL_OK=false
        user_systemctl restart ralph-engine && FIXES="${FIXES}Restarted ralph-engine service\n" || true
    fi
fi

# Engine throughput check
RUNS_1H=$(run_query "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 hour'")
RUNS_24H=$(run_query "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '24 hours'")

if [[ "${RUNS_1H:-0}" -lt 10 && "$ENGINE_ACTIVE" == "active" ]]; then
    ALERTS="${ALERTS}Engine throughput low: only ${RUNS_1H} runs in last hour\n"
    ALL_OK=false
fi

# ============================================================
# 8. API and dashboard services
# ============================================================
# Check via process instead of systemctl (more reliable from cron)
API_PID=$(pgrep -f 'ralph-trades-v3/api.*bun' || echo "")
DASH_PID=$(pgrep -f 'ralph-trades-v3/dashboard.*next' || echo "")

if [[ -n "$API_PID" ]]; then
    API_ACTIVE="active"
else
    API_ACTIVE=$(user_systemctl is-active ralph-api || echo "inactive")
    if [[ "$API_ACTIVE" != "active" ]]; then
        ALERTS="${ALERTS}ralph-api not running\n"
        ALL_OK=false
        user_systemctl restart ralph-api && FIXES="${FIXES}Restarted ralph-api service\n" || true
    fi
fi

if [[ -n "$DASH_PID" ]]; then
    DASH_ACTIVE="active"
else
    DASH_ACTIVE=$(user_systemctl is-active ralph-dashboard || echo "inactive")
    if [[ "$DASH_ACTIVE" != "active" ]]; then
        ALERTS="${ALERTS}ralph-dashboard not running\n"
        ALL_OK=false
        user_systemctl restart ralph-dashboard && FIXES="${FIXES}Restarted ralph-dashboard service\n" || true
    fi
fi

# ============================================================
# Build report
# ============================================================
NOW=$(date '+%Y-%m-%d %H:%M %Z')

# Build status block (shared by both OK and alert)
STATUS_BLOCK="IB Gateway: ${IB_CONTAINER:+up} ${IB_CONTAINER:-DOWN}
Executor:   ${LIVE_ACTIVE} (PID ${LIVE_PID})
Engine:     ${ENGINE_ACTIVE} (${ENGINE_WORKERS} workers, ${RUNS_1H:-0}/hr)
API:        ${API_ACTIVE}
Dashboard:  ${DASH_ACTIVE}
CrossTrade: ${CT_STATUS}
Positions:  ${OPEN_POSITIONS} open"

if [[ "$ALL_OK" == true ]]; then
    if [[ "${1:-}" == "--report" ]]; then
        MESSAGE="\U00002705 <b>Ralph — All Systems OK</b>

<pre>${STATUS_BLOCK}</pre>

<b>Strategies:</b>
<pre>${STRATEGY_STATUS:-  (none enabled)}</pre>

<b>IBKR Data:</b>
<pre>${BARS_DETAIL:-  (loading...)}</pre>"
        send_telegram "$MESSAGE"
    fi
    echo "[$NOW] All systems OK"
else
    MESSAGE="\U000026A0 <b>Ralph — Issues Detected</b>

$(echo -e "$ALERTS" | sed 's/^/\U0000274C /')"

    if [[ -n "$FIXES" ]]; then
        MESSAGE="${MESSAGE}

$(echo -e "$FIXES" | sed 's/^/\U0001F527 /')"
    fi

    MESSAGE="${MESSAGE}

<pre>${STATUS_BLOCK}</pre>

<b>Strategies:</b>
<pre>${STRATEGY_STATUS:-  (none enabled)}</pre>"

    send_telegram "$MESSAGE"
    echo "[$NOW] ALERT sent — issues found"
    echo -e "$ALERTS"
fi
