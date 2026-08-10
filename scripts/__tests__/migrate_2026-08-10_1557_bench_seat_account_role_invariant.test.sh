#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-08-10_1557_bench_seat_account_role_invariant.test.sh
#
# Issue #1557 — live_strategies 407 was role='bench' while being the ONLY enabled
# row on sim_accounts 24 (SimCT-Tradeify-1, role='copy_master'), the copy master
# bound to an active tradeify eval. The label made a money-path seat invisible to
# the guards that key on role='live' and enrolled it in the bench machinery that
# nearly disabled it (#1555 / PR #1556).
#
# Proves the DB half on EPHEMERAL postgres:16 databases — ZERO risk to the
# production `ralph` DB. A TS/Python unit test can only assert a SQL *string*;
# only a real Postgres proves a BEFORE trigger actually refuses the write, and —
# the half that matters more on a money path — that it does NOT refuse the
# executor's per-tick bookkeeping writes.
#
# AC1  pre-migration, an enabled role=bench row on a copy_master account is
#      ACCEPTED (the hole #1557 fell through is reproduced, so the guard is
#      load-bearing)
# AC2  the migration relabels live_strategies 407 bench -> live
# AC3  the relabelled seat still satisfies executor.py:1673 (execution_verified),
#      i.e. the eval keeps a signal source
# AC4  post-migration, INSERTing a role=bench row on a copy_master account is
#      REJECTED at creation time
# AC5  the same INSERT on a role=test account is REJECTED
# AC6  a role=bench row on a role=bench account is still ACCEPTED (the ~105
#      enabled SimRalph bench seats must not regress)
# AC7  a role=live row on a copy_master account is still ACCEPTED (the guard is
#      bench-only; it is not a second opinion on live seats)
# AC8  relabelling 407 back to bench on the copy master is REJECTED
# AC9  moving an existing bench row from a bench seat onto a copy_master seat is
#      REJECTED
# AC10 re-enabling a pre-existing DISABLED bench row on a copy_master account is
#      REJECTED
# AC11 bookkeeping writes on that same pre-existing disabled row still PASS — the
#      guard must never wedge a row nobody can fix retroactively
# AC12 bookkeeping writes on the relabelled money-path row 407 still PASS
# AC13 a bench row on a sim account whose role is NULL is REJECTED (fail closed)
# AC14 the migration REFUSES to install while another ENABLED bench row sits on a
#      non-bench account, and rolls the relabel back with it
# AC15 re-running the migration is a clean, idempotent no-op
# AC16 Part 1 REFUSES when the seat identity has drifted
# AC17 Part 1 REFUSES to relabel a seat holding an open position
# AC18 Part 1 REFUSES when ft_pipeline_config.invariant_enforced is ON and the
#      winner is not edge_validated (rather than letting the FT guard abort)
#
# Auto-removes the container on exit.
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_2026-08-10_1557_bench_seat_account_role_invariant.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-10_1557_bench_seat_account_role_invariant.sql"
CONTAINER="ralph-1557-bench-seat-test-$$"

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

DB=base   # overridden per fixture

# -q matters: without it psql appends its command tag to the captured value.
q()   { docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -At -q "$@"; }
f()   { docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1; }
try() { docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 -c "$1" >/dev/null 2>&1; }
apply_migration() {
    docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 < "$MIGRATION"
}
apply_migration_expect_fail() {
    if docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 < "$MIGRATION" >/dev/null 2>&1; then
        return 1
    fi
    return 0
}

# DB-safety: prove out loud which database this is before any DDL.
echo "  db identity: $(docker exec -i "$CONTAINER" psql -U postgres -d postgres -At -q \
    -c "SELECT current_database() || ' port=' || coalesce(inet_server_port()::text,'unix-socket');")"

# ── The pre-migration shape, narrowed to what the migration touches. Column
#    types/nullability copied from the live `ralph` schema (\d live_strategies,
#    \d sim_accounts). sim_accounts.role is left NULLable so the fail-closed
#    branch (AC13) can be exercised.
seed_db() {
    local name="$1"
    docker exec -i "$CONTAINER" psql -U postgres -d postgres -q -c "DROP DATABASE IF EXISTS $name;" >/dev/null
    docker exec -i "$CONTAINER" psql -U postgres -d postgres -q -c "CREATE DATABASE $name;" >/dev/null
    DB="$name"
    f <<'SQL'
CREATE TABLE sim_accounts (
    id        INTEGER PRIMARY KEY,
    name      VARCHAR NOT NULL,
    role      VARCHAR(20),
    is_active BOOLEAN DEFAULT TRUE
);

CREATE TABLE winners (
    id          UUID PRIMARY KEY,
    name        VARCHAR,
    edge_status VARCHAR
);

CREATE TABLE prop_farm_accounts (
    id             INTEGER PRIMARY KEY,
    account_name   VARCHAR,
    firm           VARCHAR,
    status         VARCHAR NOT NULL,
    sim_account_id INTEGER REFERENCES sim_accounts(id)
);

CREATE TABLE ft_pipeline_config (
    id                 BOOLEAN PRIMARY KEY,
    invariant_enforced BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE live_strategies (
    id               INTEGER PRIMARY KEY,
    winner_id        UUID NOT NULL,
    sim_account_id   INTEGER NOT NULL REFERENCES sim_accounts(id),
    is_enabled       BOOLEAN DEFAULT FALSE,
    role             VARCHAR(20) NOT NULL DEFAULT 'live',
    execution_status VARCHAR NOT NULL DEFAULT 'pending',
    daily_loss_limit NUMERIC,
    max_drawdown     NUMERIC,
    current_position INTEGER DEFAULT 0,
    daily_pnl        NUMERIC DEFAULT 0,
    total_pnl        NUMERIC DEFAULT 0,
    updated_at       TIMESTAMP DEFAULT now()
);

-- The two partial unique indexes prod carries, so the fixture cannot accept a
-- shape prod would reject.
CREATE UNIQUE INDEX uq_ev_enabled_bench_account ON live_strategies (sim_account_id)
    WHERE role = 'bench' AND is_enabled;
CREATE UNIQUE INDEX uq_ev_enabled_bench_winner ON live_strategies (winner_id)
    WHERE role = 'bench' AND is_enabled;

CREATE TABLE live_positions (
    id               SERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL REFERENCES live_strategies(id),
    closed_at        TIMESTAMP
);

INSERT INTO ft_pipeline_config (id, invariant_enforced) VALUES (TRUE, FALSE);

-- Seats: the copy master under investigation, a sibling copy master, a real
-- bench seat, a test seat, and a seat with no role at all.
INSERT INTO sim_accounts (id, name, role) VALUES
    (24, 'SimCT-Tradeify-1', 'copy_master'),
    (72, 'SimCT-Tradeify-3', 'copy_master'),
    (4,  'SimRalph-1',       'bench'),
    (5,  'SimRalph-4',       'bench'),
    (22, 'SimRalph-test',    'test'),
    (98, 'SimCT-Unlabelled', NULL);

INSERT INTO winners (id, name, edge_status) VALUES
    ('4464da8c-dd6c-43c0-ac4f-255ea107de00', 'Ultra Hawk-9e7f', 'edge_rejected'),
    ('a170bb16-0000-4000-8000-000000000001', 'Sibling-1111',    'edge_validated'),
    ('bbbbbbbb-0000-4000-8000-000000000002', 'Sibling-2222',    'edge_validated'),
    ('cccccccc-0000-4000-8000-000000000003', 'Sibling-3333',    'edge_validated');

INSERT INTO prop_farm_accounts (id, account_name, firm, status, sim_account_id) VALUES
    (61, 'TDFYSL50820595056', 'tradeify', 'eval',  24),
    (60, 'TDFYSL50854545642', 'tradeify', 'blown', 24);

-- 407 is the violator, reproduced exactly: the ONLY enabled row on copy master
-- 24, labelled bench, execution_verified, breakers armed.
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role,
                             execution_status, daily_loss_limit, max_drawdown) VALUES
    (407, '4464da8c-dd6c-43c0-ac4f-255ea107de00', 24, TRUE,  'bench', 'execution_verified', 2000, 2000),
    -- an inert disabled legacy bench row on the sibling copy master (prod has 10)
    (364, 'a170bb16-0000-4000-8000-000000000001', 72, FALSE, 'bench', 'pending',            NULL, NULL),
    -- a healthy bench seat on a real bench account
    (500, 'bbbbbbbb-0000-4000-8000-000000000002', 4,  TRUE,  'bench', 'verifying',          NULL, NULL);
SQL
}

echo "── AC1: pre-migration, the hole is real ──"
seed_db base
GOT=$(q -c "SELECT count(*) FROM live_strategies ls JOIN sim_accounts sa ON sa.id=ls.sim_account_id WHERE ls.id=407 AND ls.is_enabled AND ls.role='bench' AND sa.role='copy_master';")
[[ "$GOT" == "1" ]] \
    && pass "an enabled role=bench row on a copy_master account is accepted pre-migration (AC1)" \
    || fail "fixture did not reproduce the bench-on-copy_master seat (got $GOT)"

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role) VALUES (9100, 'bbbbbbbb-0000-4000-8000-000000000002', 72, FALSE, 'bench');"; then
    pass "pre-migration a NEW bench row lands on a copy_master account unchallenged (AC1)"
else
    fail "fixture rejected the pre-migration INSERT for an unrelated reason (AC1)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id = 9100;
SQL

echo "── applying the migration ──"
apply_migration

echo "── AC2/AC3: the seat is relabelled and keeps its signal ──"
GOT=$(q -c "SELECT role FROM live_strategies WHERE id=407;")
[[ "$GOT" == "live" ]] \
    && pass "live_strategies 407 relabelled bench -> live (AC2)" \
    || fail "407 role is '$GOT', expected live (AC2)"

GOT=$(q -c "SELECT is_enabled || '/' || execution_status FROM live_strategies WHERE id=407;")
[[ "$GOT" == "true/execution_verified" ]] \
    && pass "407 stays enabled + execution_verified, so executor.py:1673 still loads it (AC3)" \
    || fail "407 is '$GOT'; the relabel must not take the eval's seat off the fleet (AC3)"

GOT=$(q -c "SELECT count(*) FROM live_strategies WHERE sim_account_id=24 AND is_enabled;")
[[ "$GOT" == "1" ]] \
    && pass "the copy master still has exactly one enabled signal source (AC3)" \
    || fail "copy master 24 has $GOT enabled rows, expected 1 (AC3)"

echo "── AC4/AC5/AC13: a bench row cannot land on a non-bench account ──"
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role) VALUES (9101, 'bbbbbbbb-0000-4000-8000-000000000002', 24, TRUE, 'bench');"; then
    fail "an enabled bench row was ACCEPTED onto copy master 24 (AC4)"
else
    pass "bench row on a copy_master account is rejected at creation (AC4)"
fi

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role) VALUES (9102, 'bbbbbbbb-0000-4000-8000-000000000002', 24, FALSE, 'bench');"; then
    fail "a DISABLED bench row was ACCEPTED onto copy master 24 — the guard must fire at creation, not at enable (AC4)"
else
    pass "even a disabled bench row cannot be created on a copy_master account (AC4)"
fi

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role) VALUES (9103, 'bbbbbbbb-0000-4000-8000-000000000002', 22, FALSE, 'bench');"; then
    fail "a bench row was ACCEPTED onto the role=test account (AC5)"
else
    pass "bench row on a role=test account is rejected (AC5)"
fi

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role) VALUES (9104, 'bbbbbbbb-0000-4000-8000-000000000002', 98, FALSE, 'bench');"; then
    fail "a bench row was ACCEPTED onto a sim account with NULL role — the guard failed OPEN (AC13)"
else
    pass "a sim account with no role is not a proven bench seat; rejected (AC13)"
fi

echo "── AC6/AC7: the guard is bench-only and does not regress the fleet ──"
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role) VALUES (9105, 'cccccccc-0000-4000-8000-000000000003', 5, TRUE, 'bench');"; then
    pass "a bench row on a role=bench account is still accepted (AC6)"
else
    fail "the guard regressed the ~105 enabled SimRalph bench seats (AC6)"
fi

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, daily_loss_limit, max_drawdown) VALUES (9106, 'a170bb16-0000-4000-8000-000000000001', 72, TRUE, 'live', 'execution_verified', 1000, 1000);"; then
    pass "a role=live row on a copy_master account is untouched by this guard (AC7)"
else
    fail "the guard adjudicated a role=live row; it is bench-only (AC7)"
fi

echo "── AC8/AC9/AC10: the condition cannot be re-created by UPDATE either ──"
if try "UPDATE live_strategies SET role='bench' WHERE id=407;"; then
    fail "407 was relabelled back to bench on the copy master (AC8)"
else
    pass "relabelling the money-path seat back to bench is rejected (AC8)"
fi

if try "UPDATE live_strategies SET sim_account_id=24 WHERE id=500;"; then
    fail "an existing bench row was MOVED onto the copy master (AC9)"
else
    pass "moving a bench row onto a non-bench seat is rejected (AC9)"
fi

if try "UPDATE live_strategies SET is_enabled=TRUE WHERE id=364;"; then
    fail "a pre-existing disabled bench-on-copy_master row was RE-ENABLED (AC10)"
else
    pass "re-enabling an inert legacy bench-on-copy_master row is rejected (AC10)"
fi

echo "── AC11/AC12: the guard stays out of the executor's money path ──"
if try "UPDATE live_strategies SET daily_pnl=-40, current_position=0, updated_at=now() WHERE id=364;"; then
    pass "bookkeeping write on the pre-existing legacy row still passes — no wedge (AC11)"
else
    fail "the guard blocked a bookkeeping write on a row nobody can fix retroactively (AC11)"
fi

if try "UPDATE live_strategies SET daily_pnl=-120, total_pnl=-120, current_position=1, updated_at=now() WHERE id=407;"; then
    pass "executor bookkeeping write on the relabelled money-path seat passes (AC12)"
else
    fail "the guard blocked the executor's per-tick write on seat 407 (AC12)"
fi

echo "── AC14: the migration refuses to install over another enabled offender ──"
seed_db offender
f <<'SQL'
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status)
VALUES (9200, 'a170bb16-0000-4000-8000-000000000001', 72, TRUE, 'bench', 'verifying');
SQL
if apply_migration_expect_fail; then
    pass "the migration refuses to install while another enabled bench row sits on a copy master (AC14)"
else
    fail "the migration installed the guard over a live offender (AC14)"
fi
GOT=$(q -c "SELECT role FROM live_strategies WHERE id=407;")
[[ "$GOT" == "bench" ]] \
    && pass "the failed run rolled the 407 relabel back with it — no half-applied state (AC14)" \
    || fail "407 is '$GOT' after a REFUSED migration; the transaction leaked (AC14)"

echo "── AC15: idempotence ──"
seed_db idem
apply_migration
apply_migration
GOT=$(q -c "SELECT role FROM live_strategies WHERE id=407;")
[[ "$GOT" == "live" ]] \
    && pass "re-running the migration is a clean no-op (AC15)" \
    || fail "second run left 407 as '$GOT' (AC15)"
GOT=$(q -c "SELECT count(*) FROM pg_trigger WHERE tgrelid='live_strategies'::regclass AND tgname='trg_live_strategies_bench_seat_account';")
[[ "$GOT" == "1" ]] \
    && pass "exactly one guard trigger after two runs (AC15)" \
    || fail "$GOT guard triggers installed after two runs (AC15)"

echo "── AC16: identity drift ──"
seed_db drift
f <<'SQL'
UPDATE sim_accounts SET name = 'SimCT-SomethingElse' WHERE id = 24;
SQL
if apply_migration_expect_fail; then
    pass "Part 1 refuses when the seat identity has drifted (AC16)"
else
    fail "the migration relabelled a row on an unrecognised seat (AC16)"
fi

seed_db drift_role
f <<'SQL'
UPDATE sim_accounts SET role = 'bench' WHERE id = 24;
SQL
if apply_migration_expect_fail; then
    pass "Part 1 refuses when seat 24 is no longer a copy_master — the premise moved (AC16)"
else
    fail "the migration relabelled 407 on a seat that is now a bench account (AC16)"
fi

echo "── AC17: open position ──"
seed_db openpos
f <<'SQL'
INSERT INTO live_positions (live_strategy_id, closed_at) VALUES (407, NULL);
SQL
if apply_migration_expect_fail; then
    pass "Part 1 refuses to relabel a seat holding an open position (AC17)"
else
    fail "the migration moved the reload fingerprint under an open trade (AC17)"
fi

echo "── AC18: FT invariant armed with a non-validated winner ──"
seed_db armed
f <<'SQL'
UPDATE ft_pipeline_config SET invariant_enforced = TRUE WHERE id = TRUE;
SQL
if apply_migration_expect_fail; then
    pass "Part 1 refuses when invariant_enforced is ON and the winner is not edge_validated (AC18)"
else
    fail "the migration made a live+enabled seat under an armed FT invariant with an edge_rejected winner (AC18)"
fi

seed_db armed_ok
f <<'SQL'
UPDATE ft_pipeline_config SET invariant_enforced = TRUE WHERE id = TRUE;
UPDATE winners SET edge_status = 'edge_validated' WHERE id = '4464da8c-dd6c-43c0-ac4f-255ea107de00';
SQL
apply_migration
GOT=$(q -c "SELECT role FROM live_strategies WHERE id=407;")
[[ "$GOT" == "live" ]] \
    && pass "with the invariant armed AND the winner validated, the relabel proceeds (AC18)" \
    || fail "the precheck blocked a legal relabel; 407 is '$GOT' (AC18)"

echo
if [[ $FAIL_COUNT -eq 0 ]]; then
    echo "✅ ALL CHECKS PASSED — #1557 bench-seat account invariant"
    exit 0
fi
echo "❌ $FAIL_COUNT check(s) FAILED"
exit 1
