#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-09-09_1778_execution_slot_collision_guard.test.sh
#
# Issue #1778 — the 2026-09-08 post-market audit found two ENABLED live_strategies
# rows on one execution slot: sid 1105 (role='live', execution_verified) and sid
# 1204 (role='bench', verifying), both SI.v.0 on sim_accounts 41 (SimRalph-24).
# Root cause: refresh_bench's seat picker defined "occupied" as role='bench' AND
# is_enabled, so after STEP 6 promoted 1105 in place to role='live' its seat
# looked FREE and the next enrollment double-booked it. Third recurrence of the
# #569 detector class; the write side had no backstop at all.
#
# Proves the DB half on EPHEMERAL postgres:16 databases — ZERO risk to the
# production `ralph` DB. A TS/Python unit test can only assert a SQL *string*;
# only a real Postgres proves a BEFORE trigger actually refuses the write, and —
# the half that matters more on a money path — that it does NOT refuse the
# executor's per-tick bookkeeping writes or the in-place STEP 6 promotion.
#
# AC1  pre-migration, the hole is real: two enabled SI rows share seat 41 AND a
#      third enabled SI row INSERTs onto the seat unchallenged
# AC2  the migration moves sid 1204 + FTB 1040 to seat 2; 1105 and 321 keep seat 41
# AC3  post-migration, zero enabled (seat, base) collisions remain fleet-wide
# AC4  moving the bench SI row BACK onto the live holder's seat is REJECTED
# AC5  moving the LIVE holder onto the bench occupant's seat is REJECTED
# AC6  INSERTing a NEW enabled SI row onto an occupied seat is REJECTED
# AC7  re-enabling a DISABLED duplicate on an occupied slot is REJECTED (while
#      the disabled INSERT itself is accepted — inert rows own no slot)
# AC8  a DIFFERENT-base row on an occupied seat is still ACCEPTED (the invariant
#      is seat+base, not seat; the fleet legally hosts multi-instrument accounts)
# AC9  micro-aliasing: ES @ 0.5 collides with an MES occupant; ES @ 1.0 does not
# AC10 no-slot rows (fractional, non-mapped instrument) never collide
# AC11 a contract-size change that re-bases a row onto an occupied base is
#      REJECTED (the UPDATE OF contract_size path is adjudicated)
# AC12 bookkeeping writes on both money rows still PASS — never in the per-tick path
# AC13 an in-place STEP 6 promotion (role flip, same seat) still PASSES
# AC14 the migration REFUSES when an unrelated enabled collision exists
#      elsewhere in the fleet, and rolls the repair back with it
# AC15 re-running the migration is a clean, idempotent no-op; exactly one trigger
# AC16 Part 2 REFUSES when the target-seat identity has drifted
# AC17 Part 2 REFUSES to move a seat under an open position
# AC18 Part 2 REFUSES while a capacity-probe lease owns either SimRalph seat
# AC19 Part 2 REFUSES when the target seat is no longer free
# AC20 Part 2 REFUSES a half-moved pair (one row moved, the other left behind)
# AC21 Part 2 REFUSES when the collided row's identity has drifted
# AC22 uq_ev_enabled_bench_account is still load-bearing (bench+bench same seat,
#      different bases → unique_violation from the index, not silenced)
# AC23 falsy size hydrates full: YM @ 0.0 owns the YM slot (float(size or 1.0))
# AC24 banker's rounding: YM @ 0.05 owns NO slot next to a MYM occupant; YM @
#      0.15 re-bases to MYM and is rejected next to the same occupant
# AC25 INSERT .. ON CONFLICT against the row's own (winner, seat) does not
#      self-collide — the upsert resolves into the existing row
# AC26 two concurrent INSERTs (different winners, same seat + base) cannot both
#      commit — the seat row-lock serializes the collision scan
#
# Auto-removes the container on exit.
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_2026-09-09_1778_execution_slot_collision_guard.test.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-09-09_1778_execution_slot_collision_guard.sql"
CONTAINER="ralph-1778-slot-test-$$"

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

# ── The pre-migration shape, narrowed to what the migration touches. Identity
#    pins match production row-for-row (sids 1105/1204/321, seat 41 SimRalph-24,
#    seat 2 SimRalph-2, FTB 1040). Column types/nullability copied from the live
#    `ralph` schema.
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
    id            UUID PRIMARY KEY,
    name          VARCHAR,
    instrument_id TEXT
);

CREATE TABLE forward_test_bench (
    id             SERIAL PRIMARY KEY,
    winner_id      UUID NOT NULL,
    firm           VARCHAR,
    status         VARCHAR NOT NULL DEFAULT 'testing',
    sim_account_id INTEGER REFERENCES sim_accounts(id),
    enrolled_at    TIMESTAMP DEFAULT now()
);
-- The evidence-velocity partial unique indexes prod carries (uq_ev_active_bench_*).
CREATE UNIQUE INDEX uq_ev_active_bench_winner ON forward_test_bench (winner_id)
    WHERE status IN ('testing','graduated');
CREATE UNIQUE INDEX uq_ev_active_bench_account ON forward_test_bench (sim_account_id)
    WHERE status IN ('testing','graduated');

CREATE TABLE live_strategies (
    id               INTEGER PRIMARY KEY,
    winner_id        UUID NOT NULL,
    sim_account_id   INTEGER NOT NULL REFERENCES sim_accounts(id),
    is_enabled       BOOLEAN DEFAULT FALSE,
    role             VARCHAR(20) NOT NULL DEFAULT 'live',
    execution_status VARCHAR NOT NULL DEFAULT 'pending',
    contract_size    NUMERIC DEFAULT 1.0,
    current_position INTEGER DEFAULT 0,
    daily_pnl        NUMERIC DEFAULT 0,
    total_pnl        NUMERIC DEFAULT 0,
    updated_at       TIMESTAMP DEFAULT now()
);

-- The three live_strategies constraints prod carries that shape these writes.
CREATE UNIQUE INDEX uq_ev_enabled_bench_account ON live_strategies (sim_account_id)
    WHERE role = 'bench' AND is_enabled;
CREATE UNIQUE INDEX uq_ev_enabled_bench_winner ON live_strategies (winner_id)
    WHERE role = 'bench' AND is_enabled;
ALTER TABLE live_strategies
    ADD CONSTRAINT uniq_live_strategies_winner_seat UNIQUE (winner_id, sim_account_id);

CREATE TABLE live_positions (
    id               SERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL REFERENCES live_strategies(id),
    closed_at        TIMESTAMP
);

CREATE TABLE copy_path_canary_leases (
    id          SERIAL PRIMARY KEY,
    account     VARCHAR NOT NULL,
    run_id      VARCHAR NOT NULL,
    released_at TIMESTAMP,
    expires_at  TIMESTAMP NOT NULL
);

-- Seats: the collided bench seat, the free target seat, a scratch bench seat,
-- a test seat, and an unlabelled seat.
INSERT INTO sim_accounts (id, name, role) VALUES
    (41, 'SimRalph-24', 'bench'),
    (2,  'SimRalph-2',  'bench'),
    (5,  'SimRalph-4',  'bench'),
    (9,  'SimRalph-test','test'),
    (98, 'SimCT-Unlabelled', NULL);

INSERT INTO winners (id, name, instrument_id) VALUES
    ('3c6fc807-db61-435b-b733-05a2e0345d49', 'Hyper Tiger-4306',        'SI.v.0'),
    ('6d8e9acb-281b-41bf-88a6-749ece1df07e', 'Lightning Defender-c013', 'SI.v.0'),
    ('aaaaaaaa-0000-4000-8000-000000000321', 'RTY Holder-0321',         'RTY.v.0'),
    ('bbbbbbbb-0000-4000-8000-0000000000b1', 'MES Holder-00b1',         'MES.v.0'),
    ('cccccccc-0000-4000-8000-0000000000c1', 'ES Frac-00c1',            'ES.v.0'),
    ('dddddddd-0000-4000-8000-0000000000d1', 'GC Full-00d1',            'GC.v.0'),
    ('eeeeeeee-0000-4000-8000-0000000000e1', 'MGC Full-00e1',           'MGC.v.0'),
    ('abababab-0000-4000-8000-0000000000f1', 'ZN NoSlot-00f1',          'ZN.v.0'),
    ('cdcdcdcd-0000-4000-8000-0000000000f2', 'ZN NoSlot-00f2',          'ZN.v.0'),
    ('12341234-0000-4000-8000-0000000001a1', 'NQ Dup-01a1',             'NQ.v.0'),
    ('43214321-0000-4000-8000-0000000001a2', 'NQ Dup-01a2',             'NQ.v.0'),
    ('56785678-0000-4000-8000-0000000001a3', 'SI Dup-01a3',             'SI.v.0'),
    ('e1e1e1e1-0000-4000-8000-0000000001b1', 'YM Zero-01b1',            'YM.v.0'),
    ('e2e2e2e2-0000-4000-8000-0000000001b2', 'YM Frac-01b2',            'YM.v.0'),
    ('e3e3e3e3-0000-4000-8000-0000000001b3', 'MYM Holder-01b3',         'MYM.v.0');

-- The #1778 state, reproduced exactly: verified live SI row + verifying bench
-- SI row + an enabled RTY row (different base — legal) all on seat 41.
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role,
                             execution_status, contract_size) VALUES
    (1105, '3c6fc807-db61-435b-b733-05a2e0345d49', 41, TRUE,  'live',  'execution_verified', 1),
    (1204, '6d8e9acb-281b-41bf-88a6-749ece1df07e', 41, TRUE,  'bench', 'verifying',          1),
    (321,  'aaaaaaaa-0000-4000-8000-000000000321', 41, TRUE,  'live',  'execution_verified', 1);

INSERT INTO forward_test_bench (id, winner_id, firm, status, sim_account_id) VALUES
    (1040, '6d8e9acb-281b-41bf-88a6-749ece1df07e', 'goat', 'testing', 41),
    (999,  'aaaaaaaa-0000-4000-8000-000000000321', 'apex', 'retired', 41);
SELECT setval('forward_test_bench_id_seq', 2000);
SQL
}

echo "── AC1: pre-migration, the hole is real ──"
seed_db base
GOT=$(q -c "
SELECT count(*) FROM live_strategies ls
JOIN winners w ON w.id = ls.winner_id
WHERE ls.sim_account_id = 41 AND ls.is_enabled
  AND upper(split_part(w.instrument_id, '.', 1)) = 'SI';")
[[ "$GOT" == "2" ]] \
    && pass "two enabled SI rows share seat 41 pre-migration (AC1)" \
    || fail "fixture did not reproduce the #1778 collision (got $GOT, expected 2) (AC1)"

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9100, '56785678-0000-4000-8000-0000000001a3', 41, TRUE, 'live', 'verifying', 1);"; then
    pass "pre-migration a NEW enabled SI row lands on the occupied seat unchallenged (AC1)"
else
    fail "fixture rejected the pre-migration INSERT for an unrelated reason (AC1)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id = 9100;
SQL

echo "── applying the migration ──"
apply_migration

echo "── AC2: the repair landed exactly where pinned ──"
GOT=$(q -c "SELECT sim_account_id || '/' || role || '/' || is_enabled FROM live_strategies WHERE id=1204;")
[[ "$GOT" == "2/bench/true" ]] \
    && pass "sid 1204 moved to seat 2, still an enabled bench row (AC2)" \
    || fail "sid 1204 is '$GOT', expected 2/bench/true (AC2)"

GOT=$(q -c "SELECT sim_account_id || '/' || status FROM forward_test_bench WHERE id=1040;")
[[ "$GOT" == "2/testing" ]] \
    && pass "FTB 1040 moved with its live_strategies row (AC2)" \
    || fail "FTB 1040 is '$GOT', expected 2/testing (AC2)"

GOT=$(q -c "SELECT sim_account_id || '/' || role || '/' || execution_status FROM live_strategies WHERE id=1105;")
[[ "$GOT" == "41/live/execution_verified" ]] \
    && pass "sid 1105 (the live holder) kept its seat (AC2)" \
    || fail "sid 1105 is '$GOT', expected 41/live/execution_verified (AC2)"

GOT=$(q -c "SELECT sim_account_id FROM live_strategies WHERE id=321;")
[[ "$GOT" == "41" ]] \
    && pass "sid 321 (RTY, different base) untouched on seat 41 (AC2)" \
    || fail "sid 321 is '$GOT', expected 41 (AC2)"

echo "── AC3: zero enabled (seat, base) collisions remain ──"
GOT=$(q -c "
SELECT count(*) FROM (
  SELECT ls.sim_account_id, live_strategies_execution_base(w.instrument_id, ls.contract_size) AS base
  FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
  WHERE ls.is_enabled
    AND live_strategies_execution_base(w.instrument_id, ls.contract_size) IS NOT NULL
  GROUP BY 1, 2 HAVING count(*) > 1) d;")
[[ "$GOT" == "0" ]] \
    && pass "fleet-wide enabled slot collisions: 0 (AC3)" \
    || fail "$GOT enabled slot collisions remain (AC3)"

echo "── AC4/AC5/AC6: the slot cannot be re-created in either direction ──"
if try "UPDATE live_strategies SET sim_account_id = 41 WHERE id = 1204;"; then
    fail "the bench SI row was moved BACK onto the live holder's seat (AC4)"
else
    pass "moving the bench SI row onto seat 41 is rejected (AC4)"
fi

if try "UPDATE live_strategies SET sim_account_id = 2 WHERE id = 1105;"; then
    fail "the live holder was moved onto the bench occupant's seat (AC5)"
else
    pass "moving the live SI row onto occupied seat 2 is rejected (AC5)"
fi

if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9101, '3c6fc807-db61-435b-b733-05a2e0345d49', 2, TRUE, 'bench', 'verifying', 1);"; then
    fail "a NEW enabled SI row was ACCEPTED onto occupied seat 2 (AC6)"
else
    pass "INSERTing a new enabled SI row onto occupied seat 2 is rejected (AC6)"
fi

echo "── AC7: the inert-legacy escape hatch is not a door ──"
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9102, '3c6fc807-db61-435b-b733-05a2e0345d49', 2, FALSE, 'bench', 'pending', 1);"; then
    pass "a DISABLED duplicate INSERT on an occupied seat is accepted — inert rows own no slot (AC7)"
else
    fail "the guard wedged a disabled legacy row (AC7)"
fi
if try "UPDATE live_strategies SET is_enabled = TRUE WHERE id = 9102;"; then
    fail "the disabled duplicate was RE-ENABLED onto the occupied slot (AC7)"
else
    pass "re-enabling the disabled duplicate is rejected (AC7)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id = 9102;
SQL

echo "── AC8: different-base co-tenancy on one account stays legal ──"
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9103, 'aaaaaaaa-0000-4000-8000-000000000321', 2, TRUE, 'live', 'verifying', 1);"; then
    pass "an RTY row is accepted alongside the SI row on seat 2 (AC8)"
else
    fail "the guard forbids legal multi-instrument accounts (AC8)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id = 9103;
SQL

echo "── AC9: micro-aliasing follows executor contract-size semantics ──"
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9104, 'bbbbbbbb-0000-4000-8000-0000000000b1', 5, TRUE, 'live', 'verifying', 1);"; then
    pass "an MES full-size row lands on scratch seat 5 (AC9)"
else
    fail "fixture rejected an unrelated MES row (AC9)"
fi
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9105, 'cccccccc-0000-4000-8000-0000000000c1', 5, TRUE, 'live', 'verifying', 0.5);"; then
    fail "ES @ 0.5 (base MES) was ACCEPTED onto the MES holder's seat (AC9)"
else
    pass "ES @ 0.5 resolves to base MES and is rejected (AC9)"
fi
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9106, 'cccccccc-0000-4000-8000-0000000000c1', 5, TRUE, 'live', 'verifying', 1.0);"; then
    pass "ES @ 1.0 (base ES) is accepted — full size does not translate to the micro (AC9)"
else
    fail "the guard over-aliased: ES @ 1.0 was rejected (AC9)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id IN (9104, 9106);
SQL

echo "── AC10: no-slot rows never collide ──"
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9107, 'abababab-0000-4000-8000-0000000000f1', 5, TRUE, 'live', 'verifying', 0.5),
               (9108, 'cdcdcdcd-0000-4000-8000-0000000000f2', 5, TRUE, 'live', 'verifying', 0.5);"; then
    pass "two fractional ZN rows (unmapped → no dispatch slot) coexist on one seat (AC10)"
else
    fail "the guard collided rows that own no execution slot (AC10)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id IN (9107, 9108);
SQL

echo "── AC11: contract-size changes are adjudicated ──"
f <<'SQL'
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size) VALUES
    (9109, 'eeeeeeee-0000-4000-8000-0000000000e1', 5, TRUE, 'live', 'verifying', 1),
    (9110, 'dddddddd-0000-4000-8000-0000000000d1', 5, TRUE, 'live', 'verifying', 1);
SQL
if try "UPDATE live_strategies SET contract_size = 0.5 WHERE id = 9110;"; then
    fail "GC @ 1.0 was re-based to MGC onto the MGC holder's seat (AC11)"
else
    pass "shrinking GC to 0.5 (base MGC) onto an occupied MGC seat is rejected (AC11)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id IN (9109, 9110);
SQL

echo "── AC12/AC13: the guard stays out of the executor's and promotion's way ──"
if try "UPDATE live_strategies SET daily_pnl = -120, total_pnl = -120, current_position = 1, updated_at = now()
        WHERE id IN (1105, 1204);"; then
    pass "bookkeeping writes on both money rows pass (AC12)"
else
    fail "the guard blocked the executor's per-tick write (AC12)"
fi

if try "UPDATE live_strategies SET role = 'live' WHERE id = 1204;"; then
    pass "in-place STEP 6 promotion (role flip, same seat) passes (AC13)"
else
    fail "the guard wedged the promotion path (AC13)"
fi
if try "UPDATE live_strategies SET role = 'bench' WHERE id = 1204;"; then
    pass "role revert passes (AC13)"
else
    fail "the role flip could not be reverted in the fixture (AC13)"
fi

echo "── AC14: the migration refuses over an unrelated fleet offender ──"
seed_db offender
f <<'SQL'
-- An UNRELATED enabled NQ+NQ pair on seat 9. The first row is bench (so the
-- fixture respects uq_ev_enabled_bench_account), the second live (which the
-- bench-only index cannot see) — exactly the blind spot this migration closes.
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size) VALUES
    (9200, '12341234-0000-4000-8000-0000000001a1', 9, TRUE, 'bench', 'verifying', 1),
    (9201, '43214321-0000-4000-8000-0000000001a2', 9, TRUE, 'live',  'verifying', 1);
SQL
if apply_migration_expect_fail; then
    pass "the migration refuses to install while another enabled collision exists (AC14)"
else
    fail "the migration installed the guard over a live offender (AC14)"
fi
GOT=$(q -c "SELECT sim_account_id FROM live_strategies WHERE id=1204;")
[[ "$GOT" == "41" ]] \
    && pass "the failed run rolled the repair back with it — no half-applied state (AC14)" \
    || fail "sid 1204 is '$GOT' after a REFUSED migration; the transaction leaked (AC14)"

echo "── AC15: idempotence ──"
seed_db idem
apply_migration
apply_migration
GOT=$(q -c "SELECT sim_account_id FROM live_strategies WHERE id=1204;")
[[ "$GOT" == "2" ]] \
    && pass "re-running the migration is a clean no-op (AC15)" \
    || fail "second run left sid 1204 as '$GOT' (AC15)"
GOT=$(q -c "SELECT count(*) FROM pg_trigger WHERE tgrelid='live_strategies'::regclass AND tgname='trg_live_strategies_execution_slot';")
[[ "$GOT" == "1" ]] \
    && pass "exactly one guard trigger after two runs (AC15)" \
    || fail "$GOT guard triggers installed after two runs (AC15)"

echo "── AC16: target-seat identity drift ──"
seed_db drift
f <<'SQL'
UPDATE sim_accounts SET name = 'SimRalph-Renamed' WHERE id = 2;
SQL
if apply_migration_expect_fail; then
    pass "Part 2 refuses when the target seat's name has drifted (AC16)"
else
    fail "the migration moved sid 1204 onto an unrecognised seat (AC16)"
fi

echo "── AC17: open position ──"
seed_db openpos
f <<'SQL'
INSERT INTO live_positions (live_strategy_id, closed_at) VALUES (1204, NULL);
SQL
if apply_migration_expect_fail; then
    pass "Part 2 refuses to move a seat under an open position (AC17)"
else
    fail "the migration moved the reload fingerprint under an open trade (AC17)"
fi

echo "── AC18: capacity-probe lease ownership ──"
seed_db probe
f <<'SQL'
INSERT INTO copy_path_canary_leases (account, run_id, expires_at)
VALUES ('SimRalph-2', 'capacity-probe:test', now() + interval '1 hour');
SQL
if apply_migration_expect_fail; then
    pass "Part 2 refuses while a capacity-probe lease owns the target seat (AC18)"
else
    fail "the migration collided with an active probe lease (AC18)"
fi

echo "── AC19: target seat no longer free ──"
seed_db occupied
f <<'SQL'
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size) VALUES
    (9300, 'bbbbbbbb-0000-4000-8000-0000000000b1', 2, TRUE, 'bench', 'verifying', 1);
SQL
if apply_migration_expect_fail; then
    pass "Part 2 refuses when the target seat hosts an enabled row (AC19)"
else
    fail "the migration double-booked the target seat (AC19)"
fi

echo "── AC20: half-moved pair ──"
seed_db halfmove
f <<'SQL'
UPDATE forward_test_bench SET sim_account_id = 2 WHERE id = 1040;
SQL
if apply_migration_expect_fail; then
    pass "Part 2 refuses a half-moved pair instead of papering over it (AC20)"
else
    fail "the migration accepted a half-moved FTB/LS state (AC20)"
fi

echo "── AC21: collided-row identity drift ──"
seed_db driftinst
f <<'SQL'
UPDATE winners SET instrument_id = 'GC.v.0' WHERE id = '6d8e9acb-281b-41bf-88a6-749ece1df07e';
SQL
if apply_migration_expect_fail; then
    pass "Part 2 refuses when the collided row's instrument has drifted (AC21)"
else
    fail "the migration moved a row whose instrument no longer matches the issue (AC21)"
fi

echo "── AC22: uq_ev_enabled_bench_account is still load-bearing ──"
seed_db base
apply_migration
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9400, 'abababab-0000-4000-8000-0000000000f1', 2, TRUE, 'bench', 'verifying', 1);"; then
    fail "a second ENABLED bench row was accepted on one seat — the bench unique index regressed (AC22)"
else
    pass "the bench-seat unique index still forbids two enabled bench rows per seat (AC22)"
fi

echo "── AC23: falsy size hydrates to a full contract ──"
seed_db base
apply_migration
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9500, 'e1e1e1e1-0000-4000-8000-0000000001b1', 5, TRUE, 'live', 'verifying', 0);"; then
    pass "a YM row with contract_size=0 lands on scratch seat 5 (AC23)"
else
    fail "fixture rejected the falsy-size YM row for an unrelated reason (AC23)"
fi
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9501, 'e2e2e2e2-0000-4000-8000-0000000001b2', 5, TRUE, 'live', 'verifying', 1.0);"; then
    fail "YM @ 1.0 was ACCEPTED alongside YM @ 0.0 — falsy size did not hydrate to a full slot (AC23)"
else
    pass "YM @ 0.0 owns the full YM slot; a second YM row is rejected (AC23)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id IN (9500, 9501);
SQL

echo "── AC24: banker's rounding on the micro-quantity gate ──"
seed_db base
apply_migration
f <<'SQL'
INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size) VALUES
    (9510, 'e3e3e3e3-0000-4000-8000-0000000001b3', 5, TRUE, 'live', 'verifying', 1);
SQL
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9511, 'e1e1e1e1-0000-4000-8000-0000000001b1', 5, TRUE, 'live', 'verifying', 0.05);"; then
    pass "YM @ 0.05 (round(0.5)=0 → no slot) coexists with the MYM occupant (AC24)"
else
    fail "the guard over-claimed a micro slot the executor will not dispatch (AC24)"
fi
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9512, 'e2e2e2e2-0000-4000-8000-0000000001b2', 5, TRUE, 'live', 'verifying', 0.15);"; then
    fail "YM @ 0.15 (round(1.5)=2 → MYM) was ACCEPTED onto the MYM holder's seat (AC24)"
else
    pass "YM @ 0.15 re-bases to MYM and is rejected (AC24)"
fi
f <<'SQL'
DELETE FROM live_strategies WHERE id IN (9510, 9511);
SQL

echo "── AC25: the upsert conflict target is not a sibling ──"
seed_db base
apply_migration
if try "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9520, '6d8e9acb-281b-41bf-88a6-749ece1df07e', 2, TRUE, 'bench', 'verifying', 1)
        ON CONFLICT (winner_id, sim_account_id)
        DO UPDATE SET contract_size = EXCLUDED.contract_size, updated_at = now();"; then
    pass "re-upserting an enabled row onto its own (winner, seat) passes (AC25)"
else
    fail "the guard self-collided on INSERT .. ON CONFLICT — the enroll upsert path is wedged (AC25)"
fi
GOT=$(q -c "SELECT count(*) FROM live_strategies WHERE winner_id='6d8e9acb-281b-41bf-88a6-749ece1df07e' AND sim_account_id=2;")
[[ "$GOT" == "1" ]] \
    && pass "the upsert resolved into exactly the existing row (AC25)" \
    || fail "the upsert created a duplicate row ($GOT rows) (AC25)"

echo "── AC26: concurrent INSERTs cannot both claim the slot ──"
seed_db base
apply_migration
docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 \
    -c "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9600, '12341234-0000-4000-8000-0000000001a1', 5, TRUE, 'live', 'verifying', 1);" >/dev/null 2>&1 &
P1=$!
docker exec -i "$CONTAINER" psql -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 \
    -c "INSERT INTO live_strategies (id, winner_id, sim_account_id, is_enabled, role, execution_status, contract_size)
        VALUES (9601, '43214321-0000-4000-8000-0000000001a2', 5, TRUE, 'live', 'verifying', 1);" >/dev/null 2>&1 &
P2=$!
R1=0
R2=0
wait $P1 || R1=$?
wait $P2 || R2=$?
if [[ $((R1 + R2)) -eq 1 ]]; then
    pass "two concurrent same-slot INSERTs: exactly one committed, one was refused (AC26)"
else
    fail "concurrent same-slot INSERTs ended rc1=$R1 rc2=$R2 (expected exactly one refusal) (AC26)"
fi
GOT=$(q -c "SELECT count(*) FROM live_strategies WHERE id IN (9600, 9601);")
[[ "$GOT" == "1" ]] \
    && pass "exactly one of the racing rows persists (AC26)" \
    || fail "$GOT racing rows persisted (expected 1) (AC26)"

echo
if [[ $FAIL_COUNT -eq 0 ]]; then
    echo "✅ ALL CHECKS PASSED — #1778 execution-slot collision guard"
    exit 0
fi
echo "❌ $FAIL_COUNT check(s) FAILED"
exit 1
