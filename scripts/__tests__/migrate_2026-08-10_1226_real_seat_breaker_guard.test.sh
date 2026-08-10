#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-08-10_1226_real_seat_breaker_guard.test.sh
#
# Issue #1226 AC3 — a real (prop-account-backed) seat must never be enabled with
# a NULL/0 daily_loss_limit or max_drawdown, because engine/src/live/risk.py:417
# treats those as "breaker DISABLED" and the funded seat then trades with no
# system-side floor at all.
#
# Proves the DB half on EPHEMERAL postgres:16 databases — ZERO risk to the
# production `ralph` DB. Python/TS unit tests can only assert a SQL *string*;
# only a real Postgres proves that a BEFORE trigger actually refuses the write,
# and — the half that matters more on a money path — that it does NOT refuse the
# executor's per-tick bookkeeping writes.
#
# AC1  pre-migration, enabling a real seat with NULL max_drawdown SUCCEEDS
#      (the hole #1226 fell through is reproduced, so the guard is load-bearing)
# AC2  the migration arms the funded seat (live_strategies 913 -> max_drawdown 2500)
# AC3  post-migration, INSERTing an enabled real seat with NULL max_drawdown is REJECTED
# AC4  post-migration, NULL daily_loss_limit on an enabled real seat is REJECTED
# AC5  clearing max_drawdown on an already-enabled real seat is REJECTED
# AC6  the disabled -> enabled transition on a disarmed real seat is REJECTED
# AC7  a bench/paper seat (no prop_farm_accounts row) keeps NULL breakers — the
#      119 enabled SimRalph rows must not regress (#565: NULL = disabled BY DESIGN)
# AC8  a seat whose only prop rows are TERMINAL (blown/closed) is not "real"
# AC9  a DISABLED real-seat row may carry NULL breakers
# AC10 the executor's bookkeeping write on a compliant real seat PASSES
# AC11 the same bookkeeping write PASSES even on an already-disarmed enabled real
#      seat — the guard must never wedge the money path on a pre-existing row
# AC12 0 is disarmed, not just NULL
# AC13 the migration REFUSES to install over another still-disarmed enabled real seat
# AC14 re-running the migration is a clean, idempotent no-op
# AC15 Part 1 REFUSES when the seat identity has drifted
# AC16 Part 1 REFUSES to re-arm a seat that is holding an open position
#
# Auto-removes the container on exit.
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_2026-08-10_1226_real_seat_breaker_guard.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-08-10_1226_real_seat_breaker_guard.sql"
CONTAINER="ralph-1226-breaker-test-$$"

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
q()  { docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -At -q "$@"; }
f()  { docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1; }
# try: run one statement, succeed/fail quietly (used for the reject/accept assertions).
try() { docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 -c "$1" >/dev/null 2>&1; }
apply_migration() {
    docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 < "$MIGRATION"
}

# DB-safety: prove out loud which database this is before any DDL.
echo "  db identity: $(docker exec -i "$CONTAINER" psql -U postgres -d postgres -At -q \
    -c "SELECT current_database() || ' port=' || coalesce(inet_server_port()::text,'unix-socket');")"

# ── The pre-migration shape, narrowed to what the migration touches. Column
#    types/nullability copied from the live `ralph` schema (\d live_strategies).
seed_db() {
    local name="$1"
    docker exec -i "$CONTAINER" psql -U postgres -d postgres -q -c "DROP DATABASE IF EXISTS $name;" >/dev/null
    docker exec -i "$CONTAINER" psql -U postgres -d postgres -q -c "CREATE DATABASE $name;" >/dev/null
    DB="$name"
    f <<'SQL'
CREATE TABLE sim_accounts (
    id   INTEGER PRIMARY KEY,
    name VARCHAR NOT NULL
);

CREATE TABLE prop_farm_accounts (
    id             INTEGER PRIMARY KEY,
    account_name   VARCHAR,
    firm           VARCHAR,
    account_size   INTEGER,
    status         VARCHAR NOT NULL,
    sim_account_id INTEGER REFERENCES sim_accounts(id)
);

CREATE TABLE live_strategies (
    id               INTEGER PRIMARY KEY,
    sim_account_id   INTEGER NOT NULL REFERENCES sim_accounts(id),
    is_enabled       BOOLEAN DEFAULT FALSE,
    role             VARCHAR(20) NOT NULL DEFAULT 'live',
    contract_size    NUMERIC DEFAULT 1.0,
    daily_loss_limit NUMERIC,
    max_drawdown     NUMERIC,
    current_position INTEGER DEFAULT 0,
    daily_pnl        NUMERIC DEFAULT 0,
    total_pnl        NUMERIC DEFAULT 0,
    updated_at       TIMESTAMP DEFAULT now()
);

CREATE TABLE live_positions (
    id               SERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL REFERENCES live_strategies(id),
    closed_at        TIMESTAMP
);

-- Seats: the funded Bulenox target, a compliant sibling real seat, a paper
-- bench seat, and a seat whose prop rows are all terminal.
INSERT INTO sim_accounts (id, name) VALUES
    (34, 'SimCT-Bulenox-2'),
    (32, 'SimCT-Bulenox-1'),
    (11, 'SimRalph-1'),
    (99, 'SimCT-Retired-9');

INSERT INTO prop_farm_accounts (id, account_name, firm, account_size, status, sim_account_id) VALUES
    (24, 'BX-M103090050562', 'bulenox', 50000, 'pa_active', 34),
    (41, 'BX-M103090070163', 'bulenox', 50000, 'pa_active', 32),
    (16, 'BX103090-04',      'bulenox', 50000, 'blown',     99),
    (13, 'BX103090-01',      'bulenox', 50000, 'closed',    99);

-- 913 is the live violator, reproduced exactly: enabled on the funded seat,
-- role=live, DLL set, max_drawdown NULL.
INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, contract_size, daily_loss_limit, max_drawdown) VALUES
    (913, 34, TRUE,  'live',  2, 500,  NULL),
    (803, 32, TRUE,  'live',  1, 500,  2500);
SQL
}

echo "── AC1: pre-migration, the hole is real ──"
seed_db base
GOT=$(q -c "SELECT count(*) FROM live_strategies WHERE id=913 AND is_enabled AND max_drawdown IS NULL;")
[[ "$GOT" == "1" ]] \
    && pass "an enabled real seat with NULL max_drawdown is accepted pre-migration (AC1)" \
    || fail "fixture did not reproduce the disarmed funded seat (got $GOT)"

echo "── applying the migration ──"
apply_migration

echo "── AC2: the funded seat is armed ──"
GOT=$(q -c "SELECT max_drawdown FROM live_strategies WHERE id=913;")
[[ "$GOT" == "2500" ]] \
    && pass "live_strategies 913 armed with max_drawdown=2500 (AC2)" \
    || fail "913 max_drawdown is '$GOT', expected 2500 (AC2)"

GOT=$(q -c "SELECT contract_size FROM live_strategies WHERE id=913;")
[[ "$GOT" == "2" ]] \
    && pass "contract_size left untouched — the repair arms a breaker, it does not re-size a live seat" \
    || fail "contract_size changed to '$GOT'; the migration must not re-size the seat"

echo "── AC3/AC4/AC12: a disarmed real seat cannot be enabled ──"
if try "INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown) VALUES (9001, 34, TRUE, 'live', 500, NULL);"; then
    fail "INSERT of an enabled real seat with NULL max_drawdown was ACCEPTED (AC3)"
else
    pass "enabled real seat with NULL max_drawdown is rejected (AC3)"
fi

if try "INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown) VALUES (9002, 34, TRUE, 'live', NULL, 2500);"; then
    fail "INSERT of an enabled real seat with NULL daily_loss_limit was ACCEPTED (AC4)"
else
    pass "enabled real seat with NULL daily_loss_limit is rejected (AC4)"
fi

if try "INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown) VALUES (9003, 34, TRUE, 'live', 500, 0);"; then
    fail "max_drawdown=0 was ACCEPTED — risk.py treats 0 as disabled too (AC12)"
else
    pass "max_drawdown=0 is rejected, matching risk.py's mdd_enabled semantics (AC12)"
fi

if try "INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown) VALUES (9004, 34, TRUE, 'bench', 500, NULL);"; then
    fail "role='bench' bypassed the guard on a FUNDED seat (AC3) — risk.py alarms on the account, not the role"
else
    pass "role='bench' on a funded seat does not bypass the guard (AC3)"
fi

echo "── AC5/AC6: a live seat cannot be disarmed, and a disarmed one cannot be switched on ──"
if try "UPDATE live_strategies SET max_drawdown = NULL WHERE id = 913;"; then
    fail "clearing max_drawdown on the enabled funded seat was ACCEPTED (AC5)"
else
    pass "clearing max_drawdown on an enabled real seat is rejected (AC5)"
fi

f <<'SQL'
INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown)
VALUES (9005, 34, FALSE, 'live', 500, NULL);
SQL
if try "UPDATE live_strategies SET is_enabled = TRUE WHERE id = 9005;"; then
    fail "the disabled->enabled transition on a disarmed real seat was ACCEPTED (AC6)"
else
    pass "disabled->enabled on a disarmed real seat is rejected (AC6)"
fi
pass "a DISABLED real-seat row may hold NULL breakers (AC9) — row 9005 inserted fine"

echo "── AC7/AC8: paper seats and terminal-status seats are untouched ──"
if try "INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown) VALUES (9006, 11, TRUE, 'bench', NULL, NULL);"; then
    pass "a bench/paper seat with NULL breakers is still allowed (AC7)"
else
    fail "the guard regressed the 119 enabled SimRalph bench rows (AC7)"
fi

if try "INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown) VALUES (9007, 99, TRUE, 'live', NULL, NULL);"; then
    pass "a seat whose prop rows are all blown/closed is not 'real' (AC8)"
else
    fail "terminal prop statuses were treated as a real account (AC8) — diverges from executor.py:1595-1602"
fi

echo "── AC10/AC11: the guard stays out of the executor's money path ──"
if try "UPDATE live_strategies SET daily_pnl = -120, total_pnl = -120, current_position = 1, updated_at = now() WHERE id = 913;"; then
    pass "executor bookkeeping write on a compliant real seat passes (AC10)"
else
    fail "the guard blocked the executor's per-tick write on a COMPLIANT seat (AC10)"
fi

# A row that was already disarmed before the guard existed (or that arrives via
# the prop_farm_accounts-side path the header records as a residual) must still
# accept bookkeeping writes — refusing them would wedge the executor mid-trade,
# which is strictly worse than the missing breaker.
f <<'SQL'
ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_real_seat_breaker;
INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown)
VALUES (9008, 34, TRUE, 'live', 500, NULL);
ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_real_seat_breaker;
SQL
if try "UPDATE live_strategies SET daily_pnl = -50, current_position = 0, updated_at = now() WHERE id = 9008;"; then
    pass "bookkeeping write on a pre-existing disarmed row still passes — no executor wedge (AC11)"
else
    fail "the guard wedges the executor on a pre-existing disarmed row (AC11)"
fi
# ...but ARMING it must still be possible, and DISARMING it further must not be.
if try "UPDATE live_strategies SET max_drawdown = 2500 WHERE id = 9008;"; then
    pass "arming a disarmed row is allowed (the remediation path stays open)"
else
    fail "the guard blocked the very repair it demands"
fi

echo "── AC14: idempotence ──"
if apply_migration >/dev/null 2>&1; then
    GOT=$(q -c "SELECT max_drawdown FROM live_strategies WHERE id=913;")
    [[ "$GOT" == "2500" ]] \
        && pass "re-running the migration is a clean no-op (AC14)" \
        || fail "re-run changed 913 max_drawdown to '$GOT' (AC14)"
else
    fail "re-running the migration failed — not idempotent (AC14)"
fi

echo "── AC13: refuses to install over another disarmed enabled real seat ──"
seed_db dirty
f <<'SQL'
-- A SECOND funded seat left disarmed. Installing the guard while it exists would
-- hide it until its next breaker write.
INSERT INTO live_strategies (id, sim_account_id, is_enabled, role, daily_loss_limit, max_drawdown)
VALUES (804, 32, TRUE, 'live', 500, NULL);
UPDATE live_strategies SET is_enabled = FALSE WHERE id = 803;
SQL
if apply_migration >/dev/null 2>&1; then
    fail "the migration installed the guard while another real seat was still disarmed (AC13)"
else
    pass "the migration refuses to install over a still-disarmed real seat (AC13)"
fi
GOT=$(q -c "SELECT count(*) FROM pg_trigger WHERE tgname='trg_live_strategies_real_seat_breaker';")
[[ "$GOT" == "0" ]] \
    && pass "and it left no trigger behind — the whole file is one transaction (AC13)" \
    || fail "a failed run still installed the trigger (AC13)"
GOT=$(q -c "SELECT coalesce(max_drawdown::text,'NULL') FROM live_strategies WHERE id=913;")
[[ "$GOT" == "NULL" ]] \
    && pass "and it rolled the Part 1 repair back too (AC13)" \
    || fail "a failed run committed the Part 1 repair ('$GOT') (AC13)"

echo "── AC15: identity drift is refused ──"
seed_db drift
f <<'SQL'
UPDATE sim_accounts SET name = 'SimCT-SomeoneElse' WHERE id = 34;
SQL
if apply_migration >/dev/null 2>&1; then
    fail "the migration armed a seat whose identity had drifted (AC15)"
else
    pass "identity drift on sim_accounts 34 is refused (AC15)"
fi

seed_db drift2
f <<'SQL'
UPDATE prop_farm_accounts SET account_size = 100000 WHERE id = 24;
SQL
if apply_migration >/dev/null 2>&1; then
    fail "the migration applied the 50k trailing DD to a 100k account (AC15)"
else
    pass "an account_size mismatch is refused — 2500 is the 50k figure (AC15)"
fi

echo "── AC16: refuses to move the breaker under an open position ──"
seed_db openpos
f <<'SQL'
INSERT INTO live_positions (live_strategy_id, closed_at) VALUES (913, NULL);
SQL
if apply_migration >/dev/null 2>&1; then
    fail "the migration re-armed a seat holding an OPEN position (AC16)"
else
    pass "an open live_positions row blocks the repair (AC16)"
fi

echo
if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo "✅ ALL CHECKS PASSED"
    exit 0
fi
echo "❌ $FAIL_COUNT CHECK(S) FAILED"
exit 1
