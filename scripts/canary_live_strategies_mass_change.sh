#!/usr/bin/env bash
# canary_live_strategies_mass_change.sh — issue #375 catastrophic-disable canary.
#
# Polls the live_strategies_audit table (installed by
# scripts/migrate_2026-05-26_live_strategies_audit.sql) for any single transaction
# in the last $WINDOW_MIN minutes that flipped more than $THRESHOLD rows'
# is_enabled column. Fires a Telegram alert when found so the operator hears
# about a mass-disable BEFORE the executor's 38-second hot-reload silently
# unsubscribes every active instrument (the 2026-05-25 13:34:05 incident
# pattern that prompted this script).
#
# Recommended cron: every 2 minutes during market hours (and every 10 minutes
# off-hours so a Sunday-evening incident is still caught quickly):
#   */2 13-21 * * 1-5  bash $HOME/live/ralph-trades-v3/scripts/canary_live_strategies_mass_change.sh
#   */10 * * * 0,6     bash $HOME/live/ralph-trades-v3/scripts/canary_live_strategies_mass_change.sh
#
# Idempotent: we de-dup by storing the highest-seen audit-row id in
# $STATE_FILE, so a transaction is only ever alerted once.
#
# Usage:
#   canary_live_strategies_mass_change.sh                  # default — used by cron
#   canary_live_strategies_mass_change.sh --dry-run        # log + skip Telegram
#   canary_live_strategies_mass_change.sh --threshold 5    # lower mass threshold
#   canary_live_strategies_mass_change.sh --window-min 30  # widen lookback
#
# Environment:
#   THRESHOLD          mass-change row count       (default: 10 — per issue #375)
#   WINDOW_MIN         lookback window in minutes  (default: 15)
#   PGHOST/PGUSER/PGDATABASE   postgres connection (defaults: localhost / ralph / ralph)
#   PGPASSWORD         password (default: ralph)
#   TELEGRAM_BOT_TOKEN bot token                   (sourced from engine/.env if unset)
#   TELEGRAM_CHAT_ID   destination chat            (sourced from engine/.env if unset)
#   STATE_FILE         de-dup high-water-mark file (default: /var/tmp/ralph-canary-ls.id)
#
# Exit codes:
#   0 — no mass change detected
#   1 — mass change detected, alert sent (or attempted)
#   2 — bad arg / config error
#   3 — DB query failed (silent-failure of the canary itself — also alerted)

set -uo pipefail

# ─── defaults ────────────────────────────────────────────────────────────
THRESHOLD="${THRESHOLD:-10}"
WINDOW_MIN="${WINDOW_MIN:-15}"
PGHOST="${PGHOST:-localhost}"
PGUSER="${PGUSER:-ralph}"
PGDATABASE="${PGDATABASE:-ralph}"
PGPASSWORD="${PGPASSWORD:-ralph}"
STATE_FILE="${STATE_FILE:-/var/tmp/ralph-canary-ls.id}"

DRY_RUN=0

# ─── arg parsing ─────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --threshold)
            THRESHOLD="$2"
            shift 2
            ;;
        --window-min)
            WINDOW_MIN="$2"
            shift 2
            ;;
        --help|-h)
            sed -n '2,40p' "$0" >&2
            exit 0
            ;;
        *)
            echo "canary: unknown arg '$1'" >&2
            exit 2
            ;;
    esac
done

# ─── source telegram creds from engine/.env if unset ─────────────────────
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$(dirname "$SCRIPT_DIR")/engine/.env"
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" && -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
fi
if [[ -z "${TELEGRAM_CHAT_ID:-}" && -f "$ENV_FILE" ]]; then
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
fi

# ─── helpers ─────────────────────────────────────────────────────────────
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log() { echo "[$(ts)] canary: $*" >&2; }

# Telegram send through the repository delivery chokepoint.
send_telegram() {
    local msg="$1" alert_type severity
    if [[ "$DRY_RUN" == "1" ]]; then
        log "DRY-RUN: would send Telegram: ${msg:0:120}"
        return 0
    fi
    if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
        log "ERROR: missing TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID — cannot alert"
        return 1
    fi
    case "$msg" in
        *"DB unreachable"*) alert_type="canary_db_unreachable"; severity="WARNING" ;;
        *"audit table missing"*) alert_type="canary_audit_table_missing"; severity="WARNING" ;;
        *"query failed"*) alert_type="canary_query_failed"; severity="WARNING" ;;
        *) alert_type="canary_live_strategies_mass_change"; severity="CRITICAL" ;;
    esac
    if ! TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type "$alert_type" --subject - --severity "$severity" \
        --source scripts/canary_live_strategies_mass_change.sh --message "$msg" \
        --parse-mode HTML --timeout 15; then
        log "ERROR: telegram send failed"
        return 1
    fi
    log "telegram sent ok"
}

run_query() {
    PGPASSWORD="$PGPASSWORD" psql -h "$PGHOST" -U "$PGUSER" -d "$PGDATABASE" \
        --no-align --tuples-only --quiet --csv -c "$1"
}

# ─── load de-dup high-water-mark ─────────────────────────────────────────
LAST_SEEN_ID=0
if [[ -f "$STATE_FILE" ]]; then
    LAST_SEEN_ID=$(cat "$STATE_FILE" 2>/dev/null || echo 0)
fi
# Defensive: must be an int.
if ! [[ "$LAST_SEEN_ID" =~ ^[0-9]+$ ]]; then
    log "WARN: state file '$STATE_FILE' contained non-int '$LAST_SEEN_ID' — resetting to 0"
    LAST_SEEN_ID=0
fi

# ─── pre-flight: audit table must exist ──────────────────────────────────
EXISTS=$(run_query "SELECT to_regclass('public.live_strategies_audit') IS NOT NULL")
if [[ $? -ne 0 ]]; then
    log "ERROR: DB query failed during pre-flight"
    send_telegram "⚠️ <b>Ralph canary: DB unreachable</b> — live_strategies mass-change canary cannot run. Investigate."
    exit 3
fi
if [[ "$EXISTS" != "t" ]]; then
    log "ERROR: live_strategies_audit table does not exist — apply migrate_2026-05-26_live_strategies_audit.sql"
    send_telegram "⚠️ <b>Ralph canary: audit table missing</b> — apply scripts/migrate_2026-05-26_live_strategies_audit.sql on dora."
    exit 3
fi

# ─── core check: any tx in window flipped >threshold rows' is_enabled ────
# Group audit rows by txid; count rows where is_enabled was in the changed
# column set. Filter to txs with > THRESHOLD such rows, in last WINDOW_MIN
# minutes, with audit_id > LAST_SEEN_ID (de-dup).
QUERY=$(cat <<SQL
WITH suspect_tx AS (
    SELECT txid,
           MIN(id) AS min_audit_id,
           MAX(id) AS max_audit_id,
           MIN(changed_at) AS first_at,
           COUNT(*) AS row_count,
           MIN(session_user_name) AS session_user,
           MIN(application_name) AS application_name,
           MIN(host(client_addr)) AS client_addr
      FROM live_strategies_audit
     WHERE changed_at >= NOW() - INTERVAL '${WINDOW_MIN} minutes'
       AND operation = 'UPDATE'
       AND 'is_enabled' = ANY(changed_columns)
       AND id > ${LAST_SEEN_ID}
     GROUP BY txid
    HAVING COUNT(*) > ${THRESHOLD}
)
SELECT txid, max_audit_id, first_at, row_count,
       session_user, COALESCE(application_name, ''), COALESCE(client_addr, '')
  FROM suspect_tx
 ORDER BY first_at;
SQL
)

RESULT=$(run_query "$QUERY")
RC=$?
if [[ $RC -ne 0 ]]; then
    log "ERROR: DB query failed during canary check"
    send_telegram "⚠️ <b>Ralph canary: query failed</b> — live_strategies mass-change canary errored. Investigate."
    exit 3
fi

if [[ -z "$RESULT" ]]; then
    log "OK: no mass-change in last ${WINDOW_MIN}min (threshold=${THRESHOLD}, last_seen_id=${LAST_SEEN_ID})"
    exit 0
fi

# ─── mass change detected — build + send alert ───────────────────────────
log "ALERT: mass-change detected; rows below"
echo "$RESULT" >&2

# Pick the largest tx for the alert subject line; report all in the body.
MAX_ROWS=0
SUMMARY="🚨 <b>Ralph mass live_strategies disable detected</b>%0A"
SUMMARY+="<b>Threshold:</b> >${THRESHOLD} rows in single tx, last ${WINDOW_MIN}min%0A%0A"

NEW_HIGH_WATER=$LAST_SEEN_ID
while IFS=',' read -r txid max_audit_id first_at row_count session_user app_name client_addr; do
    [[ -z "$txid" ]] && continue
    if [[ "$max_audit_id" -gt "$NEW_HIGH_WATER" ]]; then
        NEW_HIGH_WATER=$max_audit_id
    fi
    if [[ "$row_count" -gt "$MAX_ROWS" ]]; then
        MAX_ROWS=$row_count
    fi
    SUMMARY+="• tx=${txid} rows=${row_count} at=${first_at} user=${session_user}"
    [[ -n "$app_name" ]] && SUMMARY+=" app=${app_name}"
    [[ -n "$client_addr" ]] && SUMMARY+=" ip=${client_addr}"
    SUMMARY+="%0A"
done <<< "$RESULT"

SUMMARY+="%0A<b>Recovery:</b> %0A"
SUMMARY+="1. <code>SELECT * FROM live_strategies_audit WHERE txid IN (...) ORDER BY id;</code> to see which strategies were disabled.%0A"
SUMMARY+="2. If unintended: <code>UPDATE live_strategies SET is_enabled=true WHERE id IN (...);</code> — but verify no open positions first (gotcha #83).%0A"
SUMMARY+="3. Wait 30-60s for executor hot-reload; check <code>journalctl --user -u ralph-live -n 50</code>."

send_telegram "$SUMMARY"

# Persist new high-water mark so the same tx never alerts twice.
echo "$NEW_HIGH_WATER" > "$STATE_FILE"
log "saved state high_water=$NEW_HIGH_WATER"

exit 1
