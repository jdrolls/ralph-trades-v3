#!/bin/bash
# Winner freshness population watchdog (issue #1278)
#
# Alerts when too much of the non-archived winner population has stale
# fresh_score_at values. A max(fresh_score_at)-keyed check is blind to this:
# the daily --live refresh keeps the seated winners current and therefore masks
# a failed full-population refresh on every max-based dashboard/check.
#
# Runs on ralph-discovery. It preserves the defensive alert-delivery and query
# parsing conventions of firm_score_staleness_watchdog.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
STATE_DIR="${RALPH_STATE_DIR:-${HOME}/.ralph-state}"
STATE_FILE="$STATE_DIR/winner-freshness-alerted-at"
STALE_DAYS="${RALPH_WINNER_STALE_DAYS:-14}"
PCT_THRESHOLD="${RALPH_WINNER_STALE_PCT_THRESHOLD:-25}"
MIN_POPULATION="${RALPH_WINNER_MIN_POPULATION:-100}"
# Overridable so the stub harness can inject a fake psql.
PSQL_BIN="${RALPH_PSQL_BIN:-psql}"

validate_non_negative_integer() {
    local name="$1" value="$2"
    if ! [[ "$value" =~ ^(0|[1-9][0-9]*)$ ]]; then
        echo "FATAL: $name must be a non-negative integer without leading zeros; got '$value'" >&2
        exit 1
    fi
}

# Validate before any query: these values are interpolated into SQL/arithmetic.
validate_non_negative_integer "RALPH_WINNER_STALE_DAYS" "$STALE_DAYS"
validate_non_negative_integer "RALPH_WINNER_STALE_PCT_THRESHOLD" "$PCT_THRESHOLD"
validate_non_negative_integer "RALPH_WINNER_MIN_POPULATION" "$MIN_POPULATION"
if (( PCT_THRESHOLD > 100 )); then
    echo "FATAL: RALPH_WINNER_STALE_PCT_THRESHOLD must be <= 100; got '$PCT_THRESHOLD'" >&2
    exit 1
fi

EXIT_CODE=0
mkdir -p "$STATE_DIR" || EXIT_CODE=$?
if [[ "$EXIT_CODE" -ne 0 ]]; then
    echo "FATAL: cannot create state dir $STATE_DIR (exit=$EXIT_CODE)" >&2
    exit "$EXIT_CODE"
fi

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
PGHOST_VAL="127.0.0.1"
PGPORT_VAL="5432"
PGUSER_VAL="ralph"
PGPASS_VAL="ralph"
PGDB_VAL="ralph"
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    PGHOST_VAL=$(grep '^POSTGRES_HOST=' "$ENV_FILE" | cut -d= -f2- || echo "$PGHOST_VAL")
    PGPORT_VAL=$(grep '^POSTGRES_PORT=' "$ENV_FILE" | cut -d= -f2- || echo "$PGPORT_VAL")
    PGUSER_VAL=$(grep '^POSTGRES_USER=' "$ENV_FILE" | cut -d= -f2- || echo "$PGUSER_VAL")
    PGPASS_VAL=$(grep '^POSTGRES_PASSWORD=' "$ENV_FILE" | cut -d= -f2- || echo "$PGPASS_VAL")
    PGDB_VAL=$(grep '^POSTGRES_DB=' "$ENV_FILE" | cut -d= -f2- || echo "$PGDB_VAL")
fi
PGHOST_VAL="${PGHOST_VAL:-127.0.0.1}"
PGPORT_VAL="${PGPORT_VAL:-5432}"
PGUSER_VAL="${PGUSER_VAL:-ralph}"
PGPASS_VAL="${PGPASS_VAL:-ralph}"
PGDB_VAL="${PGDB_VAL:-ralph}"

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "FATAL: Telegram creds missing/empty in $ENV_FILE — refusing to run a silent watchdog" >&2
    exit 1
fi

# Returns success only when Telegram confirmed HTTP 200 delivery.
send_telegram() {
    local msg="$1" http_code
    http_code=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" \
        -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" \
        --max-time 30 2>/dev/null) || {
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog ERROR: curl exit=$? — alert NOT delivered" >&2
        return 1
    }
    if [[ "$http_code" != "200" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog ERROR: Telegram HTTP $http_code — alert NOT delivered" >&2
        return 1
    fi
}

# One population query. The integer STALE_DAYS was validated before interpolation.
QUERY="SELECT count(*) || '|' || count(*) FILTER (WHERE fresh_score_at IS NULL OR fresh_score_at < now() - make_interval(days => ${STALE_DAYS})) || '|' || COALESCE(to_char(min(fresh_score_at), 'YYYY-MM-DD\"T\"HH24:MI:SS'), '') FROM winners WHERE status != 'archived';"

# Keep psql stderr out of parsed data; notices must never corrupt the alert key.
PSQL_ERR="$(mktemp "${TMPDIR:-/tmp}/winner-freshness-wd-err.XXXXXX")"
ROW_RAW=""
if ! ROW_RAW=$(PGPASSWORD="$PGPASS_VAL" "$PSQL_BIN" -h "$PGHOST_VAL" -p "$PGPORT_VAL" -U "$PGUSER_VAL" -d "$PGDB_VAL" -v ON_ERROR_STOP=1 -qAt -c "$QUERY" 2>"$PSQL_ERR"); then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog ERROR: psql query failed: $(cat "$PSQL_ERR" 2>/dev/null)" >&2
    rm -f "$PSQL_ERR"
    exit 1
fi
rm -f "$PSQL_ERR"

# tail always succeeds, including for blank stdout, allowing a descriptive fail-loud check.
ROW=$(printf '%s\n' "$ROW_RAW" | tail -n1)
IFS='|' read -r TOTAL STALE_COUNT OLDEST_FRESH_SCORE_AT EXTRA <<< "$ROW"
if [[ -n "${EXTRA:-}" || ! "$ROW" =~ ^[0-9]+\|[0-9]+\|[^\|]*$ || ! "$TOTAL" =~ ^[0-9]+$ || ! "$STALE_COUNT" =~ ^[0-9]+$ ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog ERROR: watchdog impaired: unexpected psql output '${ROW}'" >&2
    exit 1
fi

if (( TOTAL < MIN_POPULATION )); then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog: population ${TOTAL} below minimum ${MIN_POPULATION}; skipping."
    exit 0
fi
if (( TOTAL == 0 )); then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog: population is zero; skipping."
    exit 0
fi

STALE_PCT=$(( STALE_COUNT * 100 / TOTAL ))

if (( STALE_PCT > PCT_THRESHOLD )); then
    # A 10-point bucket tolerates one-row churn but pages again on material rot.
    BUCKET=$(( STALE_PCT / 10 * 10 ))
    SHOULD_FIRE=true
    if [[ -f "$STATE_FILE" ]] && [[ "$(cat "$STATE_FILE" 2>/dev/null || true)" == "$BUCKET" ]]; then
        SHOULD_FIRE=false
    fi

    if [[ "$SHOULD_FIRE" == "true" ]]; then
        MSG="🚨 <b>Winner freshness stale share ${STALE_PCT}% (threshold ${PCT_THRESHOLD}%)</b>%0A%0A"
        MSG="${MSG}Stale winners: ${STALE_COUNT}/${TOTAL}%0A"
        MSG="${MSG}Staleness window: ${STALE_DAYS} days%0A"
        MSG="${MSG}Oldest fresh_score_at vintage: ${OLDEST_FRESH_SCORE_AT:-none} UTC%0A%0A"
        MSG="${MSG}The daily --live refresh keeps seated winners fresh, masking this%0A"
        MSG="${MSG}population-wide failure on max()-based dashboards (issue #1278).%0A%0A"
        MSG="${MSG}Recovery:%0A"
        MSG="${MSG}<code>ssh ralph-discovery journalctl --user -u ralph-weekend-refresh -n 60</code>%0A"
        MSG="${MSG}<code>ssh ralph-discovery systemctl --user start ralph-weekend-refresh</code>%0A%0A"
        MSG="${MSG}This alert will not repeat until the stale share crosses another 10-point bucket or recovers."
        if send_telegram "$MSG"; then
            echo "$BUCKET" > "$STATE_FILE"
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog FIRED: ${STALE_COUNT}/${TOTAL} stale (${STALE_PCT}%, bucket ${BUCKET})."
        else
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog FIRE-FAILED: alert delivery failed; state file unchanged so next run will retry." >&2
        fi
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog: stale ${STALE_PCT}% but bucket ${BUCKET} already alerted; suppressing."
    fi
else
    if [[ -f "$STATE_FILE" ]]; then
        rm -f "$STATE_FILE"
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog: recovered (${STALE_PCT}% <= ${PCT_THRESHOLD}%); cleared state file."
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') winner-freshness-watchdog: healthy (${STALE_PCT}% <= ${PCT_THRESHOLD}%)."
    fi
fi

exit 0
