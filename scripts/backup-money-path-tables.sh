#!/bin/bash
# Money-Path Table Backup (daily)
#
# Nightly pg_dump of the small, reconstruction-IMPOSSIBLE money-path tables so
# an accidental DROP/TRUNCATE is recoverable in minutes instead of being lost.
#
# Scheduled via systemd: ralph-db-backup.timer (daily 06:00 UTC = ~midnight MT).
# After gzip: JSON manifest (per-table counts), schema-only dump, off-host copy.
# Weekly isolated restore: ralph-db-restore-drill.timer (Sun 07:00 UTC). See
# docs/BACKUP_RESTORE.md — never restore these dumps onto production.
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
#   wrapper is that fix. #1707 expands the table set, adds schema+manifest,
#   off-host copy, and an isolated restore drill.
#
# READ-ONLY against prod — INTENTIONAL: pg_dump issues only SELECT/COPY, never
#   DDL or writes. Dump + counts run as `sudo -n -u postgres` because `ralph`
#   cannot LOCK/SELECT owner-only tables (gotcha #101). This is the OPPOSITE of
#   the destructive `-h localhost` that caused #585. `--strict-names` makes a
#   missing/renamed requested table a HARD ERROR (non-zero) rather than a
#   silently-skipped subset.
#
# RESTORE (operator): isolated docker drill only — see docs/BACKUP_RESTORE.md.
#   Never gunzip | psql into the live `ralph` database on port 5432.
#
# Routine STARTING/COMPLETED states are journal-only; FAILED remains loud on
# Telegram. A STRUCTURAL restore guard
# (pg_dump completion marker + per-table CREATE+COPY presence) treats a
# truncated / partial-set / no-marker dump as FAILURE — a backup you can't
# restore from is worse than no backup.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$SCRIPT_DIR/.."
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
BACKUP_DIR="$REPO_DIR/backups/money-path"
LOG_FILE="$BACKUP_DIR/backup-money-path.log"
LOCK_FILE="/tmp/ralph-db-backup.lock"

# Retention: keep this many days of dumps. Validate numeric — a bogus override
# must NOT reach `find -mtime +<bogus>`, which errors and (under set -e/pipefail)
# could abort AFTER a good dump, muting both the COMPLETED and FAILED alerts.
RETENTION_DAYS="${RALPH_BACKUP_RETENTION_DAYS:-30}"
if ! [[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]]; then RETENTION_DAYS=30; fi

# DB connection — matches the documented CLAUDE.md creds (ralph/ralph/ralph on
# localhost). pg_dump is read-only so the prod target is correct + safe.
PGHOST="${RALPH_BACKUP_PGHOST:-localhost}"
PGUSER="${RALPH_BACKUP_PGUSER:-ralph}"
PGDATABASE="${RALPH_BACKUP_PGDATABASE:-ralph}"
export PGPASSWORD="${RALPH_BACKUP_PGPASSWORD:-ralph}"

backup_psql() {
    if [[ -n "${RALPH_BACKUP_PSQL:-}" ]]; then
        # shellcheck disable=SC2086
        $RALPH_BACKUP_PSQL "$@"
    else
        # Peer-auth as postgres: ralph cannot SELECT/LOCK owner-only tables (gotcha #101).
        sudo -n -u postgres psql -d "$PGDATABASE" "$@"
    fi
}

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
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type money_path_backup_failed --subject money_path_tables --severity CRITICAL \
        --source "scripts/backup-money-path-tables.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

# With routine STARTING pages removed, an unhandled `set -e` abort must still
# produce the promised failure-only signal. This covers setup failures before
# the guarded pg_dump block (lock creation, mkdir, redirects, etc.). Explicit
# failure branches set FAILURE_ALERTED to avoid a duplicate EXIT-trap page.
FAILURE_ALERTED=0
COUNTS_FILE=""
on_exit() {
    local rc="$1"
    rm -f "${COUNTS_FILE:-}"
    if [[ "$rc" -ne 0 && "${FAILURE_ALERTED:-0}" -eq 0 ]]; then
        send_telegram "❌ <b>Money-Path Backup: FAILED</b>
Unhandled setup/runtime failure (exit ${rc}) before the normal failure report.
Host: $(hostname) · inspect the ralph-db-backup journal."
    fi
}
trap 'on_exit $?' EXIT

# shellcheck source=lib/money-path-backup-tables.sh
source "$SCRIPT_DIR/lib/money-path-backup-tables.sh"
MONEY_PATH_TABLES=("${MONEY_PATH_BACKUP_TABLES[@]}")
[[ ${#MONEY_PATH_TABLES[@]} -gt 0 ]] || { echo "money-path backup table list is empty" >&2; exit 1; }

# Prevent concurrent runs (e.g. a manual run while the timer fires). Define it
# after the failure trap so even an unwritable /tmp/lock path fails loud.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    { [ -d "$BACKUP_DIR" ] && echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"; } || true
    exit 0
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
STAMP="$(date -u '+%Y%m%d_%H%M%S')"
OUT_SQL="$BACKUP_DIR/ralph_moneypath_${STAMP}.sql"
OUT_GZ="${OUT_SQL}.gz"
OUT_SCHEMA_SQL="$BACKUP_DIR/ralph_moneypath_${STAMP}.schema.sql"
OUT_SCHEMA_GZ="${OUT_SCHEMA_SQL}.gz"
OUT_MANIFEST="$BACKUP_DIR/ralph_moneypath_${STAMP}.manifest.json"

mkdir -p "$BACKUP_DIR"
echo "$START_TS STARTING money-path backup → $OUT_GZ (tables: ${MONEY_PATH_TABLES[*]})" >> "$LOG_FILE" || true

# Build the -t flags.
TABLE_FLAGS=()
for t in "${MONEY_PATH_TABLES[@]}"; do
    TABLE_FLAGS+=( -t "$t" )
done

# EXIT_CODE=0 explicitly — `set -e + EXIT_CODE=$?` is the documented silent-
# failure trap (gotcha #81); `EXIT_CODE=0; ... || EXIT_CODE=$?` is the fix.
# --strict-names: a missing/renamed requested table is a HARD error, not a
#   silently-skipped subset. --clean --if-exists: idempotently restorable.
# Data dump as postgres by default — `ralph` cannot LOCK owner-only tables
# (gotcha #101: production_capability_*, sim_recovery_*, evidence-velocity
# reconciliation). Overridable so stub harnesses keep intercepting `pg_dump`.
DUMP_CMD="${RALPH_BACKUP_DUMP_CMD:-sudo -n -u postgres pg_dump}"
EXIT_CODE=0
# shellcheck disable=SC2086
$DUMP_CMD -d "$PGDATABASE" \
    --no-owner --no-privileges --clean --if-exists --strict-names \
    "${TABLE_FLAGS[@]}" \
    > "$OUT_SQL" 2>> "$LOG_FILE" || EXIT_CODE=$?

# STRUCTURAL restore guard — a substring name-match proves a string exists, not
# that the dump is complete and restorable. Require BOTH:
#   (a) pg_dump's trailing completion marker (proves the dump was not truncated)
#   (b) for EVERY table: a `CREATE TABLE public.<t>` AND a `COPY public.<t>`
#       block (proves schema + a data section landed — emitted even for a
#       legitimately zero-row table like prop_farm_payouts, so this does NOT
#       false-fail empty tables; detecting "unexpectedly empty" is the canary's
#       job, not the backup's).
COMPLETE_OK=0
if [ "$EXIT_CODE" -eq 0 ] && [ -s "$OUT_SQL" ]; then
    grep -q 'PostgreSQL database dump complete' "$OUT_SQL" && COMPLETE_OK=1
fi
GUARD_OK=0
MISSING_TABLES=""
if [ "$COMPLETE_OK" -eq 1 ]; then
    GUARD_OK=1
    for t in "${MONEY_PATH_TABLES[@]}"; do
        if ! grep -qE "^CREATE TABLE public\.${t} " "$OUT_SQL" || ! grep -qE "^COPY public\.${t} " "$OUT_SQL"; then
            GUARD_OK=0
            MISSING_TABLES="$MISSING_TABLES $t"
        fi
    done
fi

# Per-table counts from the dump's COPY blocks — not live SELECT count(*).
# A row can land in alert_fires between COPY and count(*), which would make
# the isolated restore fail an otherwise-good dump (observed #1707 drill).
COUNTS_FILE="$(mktemp)"
if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ] && [ -s "$OUT_SQL" ]; then
    for t in "${MONEY_PATH_TABLES[@]}"; do
        COUNT_RAW="$(awk -v t="$t" '
            $0 ~ "^COPY public\\." t " " { copying = 1; next }
            copying && $0 == "\\." { print n+0; found = 1; exit }
            copying { n++ }
            END { if (!found) print 0 }
        ' "$OUT_SQL")"
        COUNT_RAW="$(printf '%s' "$COUNT_RAW" | tr -d '[:space:]')"
        if ! [[ "$COUNT_RAW" =~ ^[0-9]+$ ]]; then
            EXIT_CODE=1
            echo "manifest count failed for $t (value='${COUNT_RAW}')" >> "$LOG_FILE" || true
            break
        fi
        printf '%s\t%s\n' "$t" "$COUNT_RAW" >> "$COUNTS_FILE"
    done
fi

if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ]; then
    gzip -f "$OUT_SQL" || EXIT_CODE=$?
fi

if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ]; then
    {
        echo '{'
        echo "  \"stamp\": \"${STAMP}\","
        echo "  \"created_at\": \"$(date -u '+%Y-%m-%dT%H:%M:%SZ')\","
        echo "  \"pghost\": \"${PGHOST}\","
        echo "  \"pgdatabase\": \"${PGDATABASE}\","
        echo "  \"dump\": \"$(basename "$OUT_GZ")\","
        echo "  \"schema\": \"$(basename "$OUT_SCHEMA_GZ")\","
        echo '  "tables": {'
        first=1
        for t in "${MONEY_PATH_TABLES[@]}"; do
            COUNT_RAW="$(awk -F'\t' -v t="$t" '$1==t {print $2; exit}' "$COUNTS_FILE")"
            if [ "$first" -eq 1 ]; then first=0; else echo ','; fi
            printf '    "%s": %s' "$t" "$COUNT_RAW"
        done
        echo
        echo '  }'
        echo '}'
    } > "$OUT_MANIFEST" || EXIT_CODE=$?
fi

# Schema-only dump (full public schema). Overridable for stubs.
# Default uses peer-auth postgres to avoid ralph LOCK failures on owner-only
# tables (gotcha #101).
if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ]; then
    SCHEMA_CMD="${RALPH_BACKUP_SCHEMA_DUMP_CMD:-sudo -n -u postgres pg_dump --schema-only --no-owner --no-privileges -d ${PGDATABASE}}"
    # shellcheck disable=SC2086
    $SCHEMA_CMD > "$OUT_SCHEMA_SQL" 2>> "$LOG_FILE" || EXIT_CODE=$?
    if [ "$EXIT_CODE" -eq 0 ] && [ -s "$OUT_SCHEMA_SQL" ]; then
        gzip -f "$OUT_SCHEMA_SQL" || EXIT_CODE=$?
    else
        [ "$EXIT_CODE" -eq 0 ] && EXIT_CODE=1
        rm -f "$OUT_SCHEMA_SQL" 2>/dev/null || true
    fi
fi

# Off-host copy. A failed sync fails the backup only when REQUIRED=1; the
# already-good dump+schema+manifest stay on disk either way.
OFFHOST_RC=0
if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ]; then
    RALPH_BACKUP_DIR="$BACKUP_DIR" \
        bash "$SCRIPT_DIR/sync-money-path-backup-offhost.sh" --dump "$OUT_GZ" \
        >> "$LOG_FILE" 2>&1 || OFFHOST_RC=$?
    if [ "$OFFHOST_RC" -ne 0 ] && [ "${RALPH_BACKUP_OFFHOST_REQUIRED:-0}" = "1" ]; then
        EXIT_CODE="$OFFHOST_RC"
    fi
fi

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [ "$EXIT_CODE" -eq 0 ] && [ "$GUARD_OK" -eq 1 ] && [ -s "$OUT_GZ" ] && [ -s "$OUT_MANIFEST" ] && [ -s "$OUT_SCHEMA_GZ" ]; then
    SIZE="$(du -h "$OUT_GZ" 2>/dev/null | cut -f1 || echo '?')"
    # Retention prune — ONLY our own prefix, never anything else. Guarded so a
    # find/pipe failure (under set -e/pipefail) can never abort AFTER the dump
    # succeeded and mute the COMPLETED alert. Exclude *.schema.sql.gz from the
    # data-dump glob (that name also matches *.sql.gz).
    PRUNED="$( (
        find "$BACKUP_DIR" -maxdepth 1 -name 'ralph_moneypath_*.sql.gz' ! -name '*.schema.sql.gz' -type f -mtime "+${RETENTION_DAYS}" -print -delete
        find "$BACKUP_DIR" -maxdepth 1 -name 'ralph_moneypath_*.schema.sql.gz' -type f -mtime "+${RETENTION_DAYS}" -print -delete
        find "$BACKUP_DIR" -maxdepth 1 -name 'ralph_moneypath_*.manifest.json' -type f -mtime "+${RETENTION_DAYS}" -print -delete
        find "$BACKUP_DIR" -maxdepth 1 -name 'ralph_moneypath_*.offhost' -type f -mtime "+${RETENTION_DAYS}" -print -delete
    ) 2>/dev/null | wc -l | tr -d ' ' || echo 0 )"
    PRUNED="${PRUNED:-0}"
    echo "$END_TS COMPLETED money-path backup ($SIZE), pruned ${PRUNED} file(s) older than ${RETENTION_DAYS}d (offhost_rc=${OFFHOST_RC})" >> "$LOG_FILE" || true
else
    # Keep a structurally-good data dump on disk even if manifest/schema/offhost
    # failed — the dump itself is still restorable. Remove only a partial .sql
    # or empty/invalid gzip from the dump step.
    if [ "$GUARD_OK" -ne 1 ] || [ ! -s "$OUT_GZ" ]; then
        rm -f "$OUT_SQL" "$OUT_GZ" 2>/dev/null || true
    fi
    [ "$EXIT_CODE" -eq 0 ] && EXIT_CODE=1   # guard-fail with pg_dump exit 0
    REASON="exit=$EXIT_CODE"
    [ "$COMPLETE_OK" -eq 0 ] && REASON="$REASON dump_incomplete(no_completion_marker)"
    [ -n "$MISSING_TABLES" ] && REASON="$REASON missing_table_section:${MISSING_TABLES# }"
    [ ! -s "$OUT_MANIFEST" ] && REASON="$REASON manifest_missing"
    [ ! -s "$OUT_SCHEMA_GZ" ] && REASON="$REASON schema_dump_missing"
    [ "$OFFHOST_RC" -ne 0 ] && REASON="$REASON offhost_rc=$OFFHOST_RC"
    echo "$END_TS FAILED money-path backup ($REASON)" >> "$LOG_FILE" || true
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
    FAILURE_ALERTED=1
    send_telegram "❌ <b>Money-Path Backup: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Reason: ${REASON}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
fi

exit "$EXIT_CODE"
