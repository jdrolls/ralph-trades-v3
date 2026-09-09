#!/usr/bin/env bash
# enable_pg_stat_statements.sh — issue #1824.
#
# Enable pg_stat_statements: append it to shared_preload_libraries, restart
# postgres, CREATE EXTENSION, verify. shared_preload_libraries ONLY takes
# effect on a full postmaster restart, and a restart is FORBIDDEN while the
# book is not flat: a postmaster restart severs every live executor
# connection, so any live_positions row with closed_at IS NULL means
# real-money risk. The gate below must pass (zero open rows) before ANY
# change is made — zero changes precede it. The book reliably flattens during
# the 21:00–22:00 UTC futures maintenance halt (verified 6 consecutive days
# as of issue #1824).
#
# IDEMPOTENT: if shared_preload_libraries already contains pg_stat_statements
# AND the extension exists, takes a no-restart fast path (ALREADY ENABLED)
# and only re-verifies.
#
# Gotcha discipline (docs/GOTCHAS.md):
#   #81  — under `set -euo pipefail` exit codes are captured with
#          `RC=0; cmd || RC=$?`, NEVER `cmd; RC=$?` (set -e aborts first).
#   #98  — SQL goes to psql on STDIN, never as an argv argument (no nested
#          quote mangling through the channel string).
#   #106/#111 — the first step echoes current_database(),
#          inet_server_port(), version() so the operator proves the target
#          before anything is written.
#   #107 — this script runs ON the DB box by design via a superuser channel;
#          there is deliberately NO hostname-based locality branching here.
#
# Overridable channels (so the hermetic docker test runs without sudo):
#   PSQL_ADMIN     default: sudo -n -u postgres psql -X -d ralph -v ON_ERROR_STOP=1
#                  Used for every query/DDL. SQL is piped to its STDIN; when
#                  overriding with `docker exec`, include `-i` so stdin flows.
#   PG_RESTART_CMD default: sudo -n systemctl restart postgresql
#                  Used exactly once, between ALTER SYSTEM and CREATE EXTENSION.
#
# Exit codes: 0 ok / no-op (already enabled) · 2 gate blocked (open positions)
#             · 3 gate or other pre-change query failed (fail closed)
#             · 4 restart / readiness failure · 5 post-restart verification
#             failure. Every failure path prints a loud message; there are no
#             silent fallbacks. If the restart itself fails, the ALTER SYSTEM
#             value is already persisted (inactive until next restart) — the
#             script reports that state honestly instead of claiming success.

set -euo pipefail

PSQL_ADMIN="${PSQL_ADMIN:-sudo -n -u postgres psql -X -d ralph -v ON_ERROR_STOP=1}"
PG_RESTART_CMD="${PG_RESTART_CMD:-sudo -n systemctl restart postgresql}"
READINESS_TIMEOUT_SECS="${READINESS_TIMEOUT_SECS:-60}"

EXIT_OK=0
EXIT_GATE_BLOCKED=2
EXIT_QUERY_FAILED=3
EXIT_RESTART_FAILED=4
EXIT_VERIFY_FAILED=5

# Run one SQL string through the admin channel with the SQL on STDIN (gotcha
# #98). -tAq: bare rows, quiet.
# shellcheck disable=SC2086  # $PSQL_ADMIN is an intentionally word-split channel string
admin_sql() {
    printf '%s\n' "$1" | $PSQL_ADMIN -tAq -f -
}

# Multi-statement SQL (e.g. DO blocks) arrives on this function's STDIN and is
# passed straight through to psql stdin — same gotcha-#98 contract as admin_sql.
# shellcheck disable=SC2086
admin_stdin() {
    $PSQL_ADMIN -tAq -f -
}

die() {
    printf 'ERROR: %s\n' "$1" >&2
    exit "$2"
}

sql_quote() { # escape a value for single-quoted SQL literal use
    printf '%s' "$1" | sed "s/'/''/g"
}

# Build the ALTER SYSTEM value as one quoted SQL literal PER list element.
# A single literal containing a comma is NOT sufficient: ALTER SYSTEM wraps
# the whole string in an extra quoting layer (postgresql.auto.conf gets
# shared_preload_libraries = '"a,b"'), which the GUC list parser then reads
# back as ONE library filename — the postmaster FATALs at boot with
# 'could not access file "a,b"' (verified against postgres:16). Passing each
# element as its own literal ('a', 'b') round-trips correctly.
build_alter_system_value() {
    local list="$1" elem first=1 out=""
    while IFS= read -r elem; do
        elem="${elem#"${elem%%[![:space:]]*}"}" # ltrim
        elem="${elem%"${elem##*[![:space:]]}"}" # rtrim
        [[ -z "$elem" ]] && continue
        elem="${elem//\'/\'\'}"                 # SQL-escape single quotes
        if (( first )); then out="'$elem'"; first=0; else out="$out, '$elem'"; fi
    done <<<"${list//,/$'\n'}"
    printf '%s' "$out"
}

# Verification block. $1 = postmaster start time captured BEFORE the restart;
# pass an empty string to skip the restart-actually-happened check (ALREADY
# ENABLED fast path). Sets globals V_PRELOAD / V_STMT_COUNT / V_START_AFTER
# for the summary. Returns non-zero on any failed check.
run_verification() {
    local before_ts="$1"
    local preload_after ext_row after_ts newer rc
    rc=0
    V_PRELOAD="?" V_STMT_COUNT="?" V_START_AFTER="?"

    preload_after="$(admin_sql "SHOW shared_preload_libraries;")" \
        || { echo "ERROR: verification: cannot read shared_preload_libraries" >&2; return 1; }
    V_PRELOAD="$preload_after"
    if ! grep -q 'pg_stat_statements' <<<"$preload_after"; then
        echo "ERROR: verification: shared_preload_libraries='$preload_after' does not contain pg_stat_statements" >&2
        rc=1
    fi

    V_STMT_COUNT="$(admin_sql "SELECT count(*) FROM pg_stat_statements;")" \
        || { echo "ERROR: verification: SELECT from pg_stat_statements failed — library did not actually load into the running postmaster" >&2; return 1; }
    echo "pg_stat_statements statements tracked: $V_STMT_COUNT"

    ext_row="$(admin_sql "SELECT extname FROM pg_extension WHERE extname='pg_stat_statements';")" \
        || { echo "ERROR: verification: cannot read pg_extension" >&2; return 1; }
    if [[ -z "$ext_row" ]]; then
        echo "ERROR: verification: pg_extension has no pg_stat_statements row" >&2
        rc=1
    fi

    if [[ -n "$before_ts" ]]; then
        after_ts="$(admin_sql "SELECT pg_postmaster_start_time();")" \
            || { echo "ERROR: verification: cannot read pg_postmaster_start_time()" >&2; return 1; }
        V_START_AFTER="$after_ts"
        echo "postmaster_start_time before: $before_ts"
        echo "postmaster_start_time after:  $after_ts"
        newer="$(admin_sql "SELECT pg_postmaster_start_time() > '$(sql_quote "$before_ts")';")" \
            || { echo "ERROR: verification: cannot compare postmaster start times" >&2; return 1; }
        if [[ "$newer" != "t" ]]; then
            echo "ERROR: verification: pg_postmaster_start_time() is not newer than the pre-change value — the restart did NOT actually happen" >&2
            rc=1
        fi
    fi

    return "$rc"
}

print_summary() {
    echo "---- summary (issue #1824) ----"
    echo "outcome:                  $1"
    echo "shared_preload_libraries: ${V_PRELOAD-?}"
    echo "statements tracked:       ${V_STMT_COUNT-?}"
    echo "postmaster_start_time:    ${V_START_AFTER-?}"
    echo "next: collect evidence with scripts/collect_pg_workload_evidence.sql"
    echo "      (pg_stat_statements counters reset on every server restart)."
}

echo "== enable_pg_stat_statements (issue #1824) =="
echo "PSQL_ADMIN channel: $PSQL_ADMIN"

# ---- Step 1: target context (gotchas #106/#111 — prove the target first) ----
RC=0
TARGET_CTX="$(admin_sql "SELECT current_database(), inet_server_port(), version();")" || RC=$?
[[ $RC -eq 0 ]] || die "cannot reach postgres through the PSQL_ADMIN channel — refusing to touch anything" "$EXIT_QUERY_FAILED"
echo "Target: $TARGET_CTX"

# ---- Step 2: idempotent fast path (no gate needed, nothing is changed) ----
RC=0
PRELOAD_NOW="$(admin_sql "SHOW shared_preload_libraries;")" || RC=$?
[[ $RC -eq 0 ]] || die "cannot read shared_preload_libraries — refusing to proceed blind" "$EXIT_QUERY_FAILED"

RC=0
EXT_PRESENT="$(admin_sql "SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements';")" || RC=$?
[[ $RC -eq 0 ]] || die "cannot read pg_extension — refusing to proceed blind" "$EXIT_QUERY_FAILED"

if grep -q 'pg_stat_statements' <<<"$PRELOAD_NOW" && [[ -n "$EXT_PRESENT" ]]; then
    echo "ALREADY ENABLED: shared_preload_libraries='$PRELOAD_NOW' and extension present — no restart, no gate needed."
    if run_verification ""; then
        print_summary "no-op — pg_stat_statements already enabled and verified"
        exit "$EXIT_OK"
    fi
    die "verification failed on the ALREADY ENABLED fast path" "$EXIT_VERIFY_FAILED"
fi

# ---- Step 3: flat-book gate (MUST pass before any change) ----
RC=0
GATE_COUNT="$(admin_sql "SELECT count(*) FROM live_positions WHERE closed_at IS NULL;")" || RC=$?
if [[ $RC -ne 0 ]]; then
    die "gate query FAILED (live_positions missing or unreadable) — fail closed, nothing was changed (never proceed degraded)" "$EXIT_QUERY_FAILED"
fi
if ! [[ "$GATE_COUNT" =~ ^[0-9]+$ ]]; then
    die "gate query returned malformed output ('$GATE_COUNT') — fail closed, nothing was changed" "$EXIT_QUERY_FAILED"
fi
if (( GATE_COUNT > 0 )); then
    echo "REFUSING: ${GATE_COUNT} open live_positions row(s); postgres restart forbidden (issue #1824 gate)" >&2
    echo "Window: the book reliably flattens during the 21:00-22:00 UTC futures maintenance halt." >&2
    exit "$EXIT_GATE_BLOCKED"
fi
echo "Gate passed: 0 open live_positions rows — book is flat."

# ---- Step 4: capture the pre-restart marker (restart proof for verification) ----
RC=0
START_TIME_BEFORE="$(admin_sql "SELECT pg_postmaster_start_time();")" || RC=$?
[[ $RC -eq 0 ]] || die "cannot read pg_postmaster_start_time() — refusing to restart without a before-marker" "$EXIT_QUERY_FAILED"
echo "postmaster_start_time (before): $START_TIME_BEFORE"

# ---- Step 5: merge pg_stat_statements into shared_preload_libraries ----
if [[ -z "$PRELOAD_NOW" ]]; then
    NEW_PRELOAD="pg_stat_statements"
elif grep -q 'pg_stat_statements' <<<"$PRELOAD_NOW"; then
    NEW_PRELOAD="$PRELOAD_NOW" # already configured; extension still missing → restart + CREATE EXTENSION below
else
    NEW_PRELOAD="${PRELOAD_NOW},pg_stat_statements" # append; preserve existing entries
fi
RC=0
admin_sql "ALTER SYSTEM SET shared_preload_libraries = $(build_alter_system_value "$NEW_PRELOAD");" || RC=$?
[[ $RC -eq 0 ]] || die "ALTER SYSTEM SET shared_preload_libraries failed — no restart attempted, no active change made" "$EXIT_QUERY_FAILED"
echo "shared_preload_libraries -> '$NEW_PRELOAD' (persisted to postgresql.auto.conf)"

# ---- Step 6: restart (exit captured per gotcha #81; never fall open) ----
RC=0
# shellcheck disable=SC2086  # channel string is intentionally word-split
$PG_RESTART_CMD || RC=$?
if [[ $RC -ne 0 ]]; then
    die "postgres restart command failed (rc=$RC) — FAILING LOUD, not falling open. Note: the ALTER SYSTEM value is persisted but NOT active until a successful restart; inspect and retry manually." "$EXIT_RESTART_FAILED"
fi
echo "Restart command completed (rc=0)."

# ---- Step 7: readiness wait (up to READINESS_TIMEOUT_SECS) ----
echo "Waiting for postgres to accept connections (up to ${READINESS_TIMEOUT_SECS}s)..."
READY=0
for _ in $(seq 1 "$READINESS_TIMEOUT_SECS"); do
    if admin_sql "SELECT 1;" >/dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 1
done
[[ $READY -eq 1 ]] || die "postgres not accepting connections after ${READINESS_TIMEOUT_SECS}s — fail closed" "$EXIT_RESTART_FAILED"

# ---- Step 8: create the extension (post-restart) ----
RC=0
admin_sql "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;" || RC=$?
[[ $RC -eq 0 ]] || die "CREATE EXTENSION pg_stat_statements failed after restart" "$EXIT_VERIFY_FAILED"

# ---- Step 9: conditional grant — let the ops/runtime role read the evidence
#      without superuser; skipped loudly when the role is absent ----
RC=0
admin_stdin <<'SQL' || RC=$?
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        GRANT pg_monitor TO ralph;
        RAISE NOTICE 'granted pg_monitor to role ralph (pg_stat_statements evidence access without superuser)';
    ELSE
        RAISE NOTICE 'role ralph absent; skipping pg_monitor grant';
    END IF;
END
$$;
SQL
[[ $RC -eq 0 ]] || die "pg_monitor grant DO block failed" "$EXIT_VERIFY_FAILED"

# ---- Step 10: verification (fail closed) ----
if ! run_verification "$START_TIME_BEFORE"; then
    die "verification FAILED — see errors above" "$EXIT_VERIFY_FAILED"
fi

# ---- Step 11: summary ----
print_summary "enabled successfully (restart verified)"
exit "$EXIT_OK"
