#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-08-10_1538_copy_path_canary_lease.test.sh
#
# Issue #1538 — the copy-path canary's ownership lease, and the backfill of the
# canary follower fills the old tagging cap refused to stamp.
#
# Proved on EPHEMERAL postgres:16 databases — ZERO risk to the production `ralph`
# DB. Python tests can only assert a SQL *string*; only a real Postgres proves
# that the bounded-expiry CHECK actually refuses an over-long lease. That
# constraint is the single guarantee in this design that does NOT depend on
# client code behaving, so it is the one that most needs a real engine.
#
# AC1  the migration creates the lease table and its partial index
# AC2  a normal lease INSERTs
# AC3  a lease longer than 15 minutes is REJECTED by the database itself
# AC4  a lease with expires_at <= acquired_at is REJECTED
# AC5  blank run_id / account / symbol_root are REJECTED
# AC6  a lower-case symbol_root is REJECTED (the reconciler matches exactly)
# AC7  run_id is unique — two concurrent runs cannot share an identity
# AC8  the reconciler's exact lookup returns an active lease...
# AC9  ...and returns NOTHING once it is released
# AC10 ...and returns NOTHING once it has expired
# AC11 the backfill re-classifies the 2026-08-10 incident's two follower rows
# AC12 the backfill leaves the sim-master (leader) rows alone
# AC13 the backfill leaves unrelated `mirror` rows outside its windows alone
# AC14 re-running the whole migration is a clean, idempotent no-op
# AC15 the backfill REFUSES (and rolls back) when a window holds more rows than
#      a canary round trip can explain
#
# Auto-removes the container on exit.
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_2026-08-10_1538_copy_path_canary_lease.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-10_1538_copy_path_canary_lease.sql"
CONTAINER="ralph-1538-canary-lease-test-$$"

[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found at $MIGRATION"; exit 1; }

FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# ── Ephemeral postgres. No published port: reached only via `docker exec`, so it
#    cannot collide with (or be mistaken for) a host-level 5432 prod connection.
echo "── booting ephemeral postgres:16 ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=postgres \
    postgres:16 >/dev/null
for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 \
    || { echo "FAIL: postgres never became ready"; exit 1; }

psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -tAqX -c "$2"; }
psql_f() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 -f -; }
# Returns 0 when the statement is REJECTED. Used for every fail-closed check, so
# a statement that silently succeeds can never read as a pass.
refuses() {
    if docker exec -i "$CONTAINER" psql -U postgres -d "$1" -tAqX -v ON_ERROR_STOP=1 \
        -c "$2" >/dev/null 2>&1; then
        return 1
    fi
    return 0
}

DB=canary_lease
docker exec "$CONTAINER" createdb -U postgres "$DB" >/dev/null

# ── Minimal stand-in for the two production tables this migration touches.
#    Only the columns the migration reads/writes; a full schema.sql load would
#    add minutes and prove nothing extra about THIS migration.
psql_f "$DB" <<'SQL'
CREATE TABLE nt_executions (
    id             SERIAL PRIMARY KEY,
    account        TEXT NOT NULL,
    instrument     TEXT NOT NULL,
    side           TEXT NOT NULL,
    quantity       INTEGER NOT NULL,
    nt_time        TIMESTAMPTZ NOT NULL,
    classification TEXT,
    reconciled_at  TIMESTAMPTZ
);

-- The four runs the canary log proves it owned, entry + exit each, exactly as
-- production held them before this migration.
INSERT INTO nt_executions (account, instrument, side, quantity, nt_time, classification) VALUES
  ('BX-M103090050562',  'MNQ SEP26', 'Long',  1, '2026-08-05 12:45:11.017+00', 'mirror'),
  ('BX-M103090050562',  'MNQ SEP26', 'Short', 1, '2026-08-05 12:45:45.773+00', 'mirror'),
  ('TDFYSL50948981871', 'M2K SEP26', 'Long',  1, '2026-08-06 12:45:10.675+00', 'mirror'),
  ('TDFYSL50948981871', 'M2K SEP26', 'Short', 1, '2026-08-06 12:46:08.096+00', 'mirror'),
  ('APEX2573690000058', 'NQ SEP26',  'Long',  1, '2026-08-07 12:45:11.599+00', 'mirror'),
  ('APEX2573690000058', 'NQ SEP26',  'Short', 1, '2026-08-07 12:47:38.331+00', 'mirror'),
  ('BX-M103090050562',  'GC DEC26',  'Long',  1, '2026-08-10 12:45:10.952+00', 'mirror'),
  ('BX-M103090050562',  'GC DEC26',  'Short', 1, '2026-08-10 12:46:03.501+00', 'mirror'),
  -- The sim-master legs of the 2026-08-10 incident: must NOT be touched.
  ('SimCT-Bulenox-2',   'GC DEC26',  'Long',  1, '2026-08-10 12:45:11.048+00', 'pre_session_test'),
  ('SimCT-Bulenox-2',   'GC DEC26',  'Short', 1, '2026-08-10 12:46:03.944+00', 'pre_session_test'),
  -- Genuine live mirror flow, same follower and symbol, outside every window.
  ('BX-M103090050562',  'GC DEC26',  'Long',  2, '2026-08-10 14:05:00+00',     'mirror'),
  ('BX-M103090050562',  'MNQ SEP26', 'Short', 1, '2026-08-05 13:41:00+00',     'mirror');
SQL

echo "── applying the migration ──"
psql_f "$DB" < "$MIGRATION" >/dev/null

# ── AC1 ────────────────────────────────────────────────────────────────────
[[ "$(psql_q "$DB" "SELECT to_regclass('public.copy_path_canary_leases') IS NOT NULL;")" == "t" ]] \
    && pass "AC1 lease table exists" || fail "AC1 lease table missing"
[[ "$(psql_q "$DB" "SELECT COUNT(*) FROM pg_indexes WHERE indexname='idx_copy_path_canary_leases_active';")" == "1" ]] \
    && pass "AC1 partial index exists" || fail "AC1 partial index missing"

# ── AC2 ────────────────────────────────────────────────────────────────────
psql_q "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, expires_at)
              VALUES ('run-ok', 'SimCT-Bulenox-2', 'GC', NOW() + INTERVAL '300 seconds');" >/dev/null
[[ "$(psql_q "$DB" "SELECT COUNT(*) FROM copy_path_canary_leases WHERE run_id='run-ok';")" == "1" ]] \
    && pass "AC2 a normal lease inserts" || fail "AC2 normal lease refused"

# ── AC3 — THE bounded-expiry guarantee ─────────────────────────────────────
if refuses "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, expires_at)
                  VALUES ('run-long', 'SimCT-Bulenox-2', 'GC', NOW() + INTERVAL '16 minutes');"; then
    pass "AC3 a >15-minute lease is refused BY THE DATABASE"
else
    fail "AC3 an over-long lease was accepted — suppression is not bounded"
fi

# ── AC4/AC5/AC6/AC7 — the remaining write-time refusals ────────────────────
refuses "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, acquired_at, expires_at)
               VALUES ('run-past', 'A', 'GC', NOW(), NOW() - INTERVAL '1 second');" \
    && pass "AC4 an already-expired lease is refused" || fail "AC4 backdated lease accepted"

for bad in "'',       'A',  'GC'" \
           "'run-b',  '',   'GC'" \
           "'run-c',  'A',  ''"; do
    refuses "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, expires_at)
                   VALUES ($bad, NOW() + INTERVAL '60 seconds');" \
        || fail "AC5 blank key accepted: $bad"
done
pass "AC5 blank run_id / account / symbol_root are refused"

refuses "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, expires_at)
               VALUES ('run-lower', 'A', 'gc', NOW() + INTERVAL '60 seconds');" \
    && pass "AC6 a lower-case symbol_root is refused" || fail "AC6 lower-case symbol accepted"

refuses "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, expires_at)
               VALUES ('run-ok', 'B', 'MNQ', NOW() + INTERVAL '60 seconds');" \
    && pass "AC7 run_id is unique" || fail "AC7 duplicate run_id accepted"

# ── AC8/AC9/AC10 — the reconciler's exact lookup ───────────────────────────
LOOKUP="SELECT COUNT(*) FROM copy_path_canary_leases
         WHERE account='SimCT-Bulenox-2' AND symbol_root='GC'
           AND released_at IS NULL AND expires_at > NOW();"
[[ "$(psql_q "$DB" "$LOOKUP")" == "1" ]] \
    && pass "AC8 an active lease is visible to the reconciler's lookup" \
    || fail "AC8 active lease not found by the lookup"

psql_q "$DB" "UPDATE copy_path_canary_leases SET released_at = NOW() WHERE run_id='run-ok';" >/dev/null
[[ "$(psql_q "$DB" "$LOOKUP")" == "0" ]] \
    && pass "AC9 a released lease is invisible" || fail "AC9 released lease still matched"

psql_q "$DB" "INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, acquired_at, expires_at)
              VALUES ('run-exp', 'SimCT-Bulenox-2', 'GC',
                      NOW() - INTERVAL '20 minutes', NOW() - INTERVAL '10 minutes');" >/dev/null
[[ "$(psql_q "$DB" "$LOOKUP")" == "0" ]] \
    && pass "AC10 an expired lease is invisible" || fail "AC10 expired lease still matched"

# ── AC11/AC12/AC13 — the backfill ──────────────────────────────────────────
[[ "$(psql_q "$DB" "SELECT COUNT(*) FROM nt_executions
                     WHERE account='BX-M103090050562'
                       AND SPLIT_PART(instrument,' ',1)='GC'
                       AND nt_time::date='2026-08-10'
                       AND classification='copy_path_canary_mirror';")" == "2" ]] \
    && pass "AC11 the 2026-08-10 incident's two follower rows are re-classified" \
    || fail "AC11 incident rows not re-classified"

[[ "$(psql_q "$DB" "SELECT COUNT(*) FROM nt_executions
                     WHERE classification='copy_path_canary_mirror';")" == "8" ]] \
    && pass "AC11 all four logged runs backfilled (8 rows)" \
    || fail "AC11 wrong number of rows backfilled"

[[ "$(psql_q "$DB" "SELECT COUNT(*) FROM nt_executions
                     WHERE account='SimCT-Bulenox-2' AND classification='pre_session_test';")" == "2" ]] \
    && pass "AC12 sim-master leader rows untouched" || fail "AC12 leader rows were rewritten"

[[ "$(psql_q "$DB" "SELECT COUNT(*) FROM nt_executions
                     WHERE classification='mirror';")" == "2" ]] \
    && pass "AC13 genuine mirror rows outside the windows untouched" \
    || fail "AC13 out-of-window mirror rows were rewritten"

# ── AC14 — idempotence ─────────────────────────────────────────────────────
BEFORE="$(psql_q "$DB" "SELECT string_agg(id || ':' || COALESCE(classification,'-'), ',' ORDER BY id) FROM nt_executions;")"
psql_f "$DB" < "$MIGRATION" >/dev/null
AFTER="$(psql_q "$DB" "SELECT string_agg(id || ':' || COALESCE(classification,'-'), ',' ORDER BY id) FROM nt_executions;")"
[[ "$BEFORE" == "$AFTER" ]] \
    && pass "AC14 re-running the migration is a no-op" || fail "AC14 re-run changed rows"

# ── AC15 — the over-match guard, on a fresh database ───────────────────────
DB2=canary_lease_overmatch
docker exec "$CONTAINER" createdb -U postgres "$DB2" >/dev/null
psql_f "$DB2" <<'SQL'
CREATE TABLE nt_executions (
    id             SERIAL PRIMARY KEY,
    account        TEXT NOT NULL,
    instrument     TEXT NOT NULL,
    side           TEXT NOT NULL,
    quantity       INTEGER NOT NULL,
    nt_time        TIMESTAMPTZ NOT NULL,
    classification TEXT,
    reconciled_at  TIMESTAMPTZ
);
-- THREE rows in one canary window: more than a round trip can explain, so the
-- migration must refuse rather than guess which two are the canary's.
INSERT INTO nt_executions (account, instrument, side, quantity, nt_time, classification) VALUES
  ('BX-M103090050562', 'GC DEC26', 'Long',  1, '2026-08-10 12:45:10.952+00', 'mirror'),
  ('BX-M103090050562', 'GC DEC26', 'Short', 1, '2026-08-10 12:46:03.501+00', 'mirror'),
  ('BX-M103090050562', 'GC DEC26', 'Long',  1, '2026-08-10 12:47:00+00',     'mirror');
SQL

if docker exec -i "$CONTAINER" psql -U postgres -d "$DB2" -qX -v ON_ERROR_STOP=1 -f - \
        < "$MIGRATION" >/dev/null 2>&1; then
    fail "AC15 the migration accepted an unattributable window"
else
    pass "AC15 an unattributable window aborts the migration"
fi
# The whole migration is one transaction, so the refusal must leave NOTHING
# behind — not the table, and not a partial backfill.
[[ "$(psql_q "$DB2" "SELECT COUNT(*) FROM nt_executions WHERE classification='mirror';")" == "3" ]] \
    && pass "AC15 the aborted migration rolled back its backfill" \
    || fail "AC15 a partial backfill survived the abort"
[[ "$(psql_q "$DB2" "SELECT to_regclass('public.copy_path_canary_leases') IS NULL;")" == "t" ]] \
    && pass "AC15 the aborted migration rolled back its DDL" \
    || fail "AC15 the lease table survived the abort"

echo
if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo "✅ ALL CHECKS PASSED"
    exit 0
fi
echo "❌ $FAIL_COUNT CHECK(S) FAILED"
exit 1
