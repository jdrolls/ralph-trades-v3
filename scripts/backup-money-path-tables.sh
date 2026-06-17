#!/bin/bash
# Money-Path Table Backup (daily)
#
# Nightly pg_dump of the small, reconstruction-IMPOSSIBLE money-path tables so
# an accidental DROP/TRUNCATE is recoverable in minutes instead of being lost.
#
# Scheduled via systemd: ralph-db-backup.timer (daily 06:00 UTC = ~midnight MT).
#
# WHY THIS EXISTS — issue #585 (P0, 2026-06-12):
#   A review/test agent in a parallel /FixIssue wave pointed psql at
#   `-h localhost` (the default port = PROD on dora) assuming an ephemeral
#   docker container, and ran `DROP TABLE prop_farm_accounts CASCADE`. The
#   table was DROPPED + RECREATED as a fixture. Recovery took an emergency
#   same-hour reconstruction from journals because — per the incident report —
#   "No usable dumps: latest backups/*.sql is 2026-01-24; the 03:00 UTC
#   auto-backup.sh cron is a GIT push, not a pg_dump." A P0 money-path table
#   loss was NEARLY UNRECOVERABLE. The root-cause-hardening action item from
#   #585 / #588 item 5 is "a pg_dump nightly of small money-path tables". This
#   wrapper is that fix.
#
# READ-ONLY against prod — INTENTIONAL: pg_dump issues only SELECT/COPY, never
#   DDL or writes, so `-h localhost` (prod) is the correct, safe target here.
#   This is the OPPOSITE of the destructive `-h localhost` that caused #585;
#   the DB-Safety rule forbids destructive DDL against the default port, which
#   pg_dump never does.
#
# RESTORE (operator):
#   gunzip -c backups/money-path/ralph_moneypath_<UTC>.sql.gz | \
#     PGPASSWORD=ralph psql -h localhost -U ralph -d ralph
#   The dump uses --clean --if-exists so a single table can be cherry-picked
#   from the .sql, or the whole money-path set restored wholesale.
#
# LOUD or nothing — STARTING / COMPLETED / FAILED to Telegram + journal, and a
# silent-empty-dump GUARD (gotcha-class #81 / feedback_silent_failures_cluster):
# a dump that "succeeds" but contains 0 of the critical table is treated as a
# FAILURE, because a backup you can't restore from is worse than no backup.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$SCRIPT_DIR/.."
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
BACKUP_DIR="$REPO_DIR/backups/money-path"
LOG_FILE="$BACKUP_DIR/backup-money-path.log"
LOCK_FILE="/tmp/ralph-db-backup.lock"

# Retention: keep this many days of dumps. A daily dump of ~44MB raw (gzip
# ~8-12MB) × 30 ≈ <400MB — negligible on dora. Override via env for testing.
RETENTION_DAYS="${RALPH_BACKUP_RETENTION_DAYS:-30}"

# DB connection — matches the documented CLAUDE.md creds (ralph/ralph/ralph on
# localhost). pg_dump is read-only so the prod target is correct + safe.
PGHOST="${RALPH_BACKUP_PGHOST:-localhost}"
PGUSER="${RALPH_BACKUP_PGUSER:-ralph}"
PGDATABASE="${RALPH_BACKUP_PGDATABASE:-ralph}"
export PGPASSWORD="${RALPH_BACKUP_PGPASSWORD:-ralph}"

# Curated money-path table set — small + critical + reconstruction-impossible.
# Deliberately EXCLUDES optimizer_state (319MB, engine-regenerable) and
# nt_account_snapshots (228MB append log). prop_farm_accounts is FIRST because
# it is the table #585 lost and the silent-empty-dump guard keys on it.
MONEY_PATH_TABLES=(
    prop_farm_accounts
    prop_farm_payouts
    sim_accounts
    forward_test_bench
    live_strategies
    live_positions
    bandit_weights
    winners
    nt_executions
)
# The table whose presence in the dump PROVES the dump is non-empty + valid.
GUARD_TABLE="prop_farm_accounts"

mkdir -p "$BACKUP_DIR"

# Prevent concurrent runs (e.g. a manual run while the timer fires). Lock is
# released automatically on exit (fd 9 closes).
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

# Load Telegram credentials from engine .env so a manual run from any shell
# still gets loud alerts (the systemd EnvironmentFile covers the timer path).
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
STAMP="$(date -u '+%Y%m%d_%H%M%S')"
OUT_SQL="$BACKUP_DIR/ralph_moneypath_${STAMP}.sql"
OUT_GZ="${OUT_SQL}.gz"

# STARTING line FIRST (before any failure-prone work) so silence is diagnostic.
echo "$START_TS STARTING money-path backup → $OUT_GZ (tables: ${MONEY_PATH_TABLES[*]})" >> "$LOG_FILE"

# Build the -t flags.
TABLE_FLAGS=()
for t in "${MONEY_PATH_TABLES[@]}"; do
    TABLE_FLAGS+=( -t "$t" )
done

# EXIT_CODE=0 explicitly — `set -e + EXIT_CODE=$?` is the documented silent-
# failure trap (gotcha #81); `EXIT_CODE=0; ... || EXIT_CODE=$?` is the fix.
# --clean --if-exists makes the dump idempotently restorable.
EXIT_CODE=0
pg_dump -h "$PGHOST" -U "$PGUSER" -d "$PGDATABASE" \
    --no-owner --no-privileges --clean --if-exists \
    "${TABLE_FLAGS[@]}" \
    > "$OUT_SQL" 2>> "$LOG_FILE" || EXIT_CODE=$?

# Silent-empty-dump guard: even on pg_dump exit 0, a dump missing the guard
# table is a FAILURE (a backup you can't restore from is worse than none).
GUARD_OK=0
if [ "$EXIT_CODE" -eq 0 ] && [ -s "$OUT_SQL" ]; then
    if grep -q "$GUARD_TABLE" "$OUT_SQL"; then
        GUARD_OK=1
    fi
fi

if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ]; then
    gzip -f "$OUT_SQL" || EXIT_CODE=$?
fi

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ] && [ -s "$OUT_GZ" ]; then
    SIZE="$(du -h "$OUT_GZ" 2>/dev/null | cut -f1 || echo '?')"
    # Retention prune — ONLY our own prefix, never anything else in the dir.
    PRUNED="$(find "$BACKUP_DIR" -maxdepth 1 -name 'ralph_moneypath_*.sql.gz' -type f -mtime "+${RETENTION_DAYS}" -print -delete 2>/dev/null | wc -l | tr -d ' ')"
    echo "$END_TS COMPLETED money-path backup ($SIZE), pruned ${PRUNED} dump(s) older than ${RETENTION_DAYS}d" >> "$LOG_FILE"
    send_telegram "✅ <b>Money-Path Backup: COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
File: ralph_moneypath_${STAMP}.sql.gz (${SIZE})
Tables: ${#MONEY_PATH_TABLES[@]} (incl. prop_farm_accounts, live_strategies, winners)
Pruned: ${PRUNED} dump(s) >${RETENTION_DAYS}d"
else
    # Clean up the partial/invalid .sql so it can't masquerade as a good backup.
    rm -f "$OUT_SQL" 2>/dev/null || true
    [ "$EXIT_CODE" -eq 0 ] && EXIT_CODE=1   # guard-fail with pg_dump exit 0
    REASON="exit=$EXIT_CODE"
    [ "$GUARD_OK" -eq 0 ] && REASON="$REASON guard_table_missing(${GUARD_TABLE})"
    echo "$END_TS FAILED money-path backup ($REASON)" >> "$LOG_FILE"
    # Emit to stderr so the systemd journal shows WHY directly (issue #427 pattern).
    {
        echo "ralph-db-backup FAILED $REASON at $END_TS (started $START_TS)"
        echo "--- last 20 lines of $LOG_FILE ---"
        tail -n 20 "$LOG_FILE" 2>/dev/null || echo "(unable to read log)"
    } >&2
    # HTML-escape the log tail (& first) — tracebacks contain < > that break
    # Telegram parse_mode=HTML and our `curl ... || true` would swallow the 400,
    # re-creating the silent-failure mode this wrapper exists to eliminate.
    LOG_TAIL_RAW="$(tail -n 20 "$LOG_FILE" 2>/dev/null || echo '(unable to read log)')"
    LOG_TAIL="$(printf '%s' "$LOG_TAIL_RAW" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')"
    send_telegram "❌ <b>Money-Path Backup: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Reason: ${REASON}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
fi

exit "$EXIT_CODE"
