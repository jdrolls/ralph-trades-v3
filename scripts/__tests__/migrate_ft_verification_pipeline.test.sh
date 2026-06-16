#!/usr/bin/env bash
# scripts/__tests__/migrate_ft_verification_pipeline.test.sh
#
# Verifies the #485 FT-pipeline schema migration on an EPHEMERAL postgres:16
# Docker container — ZERO risk to the production `ralph` DB (which the `ralph`
# role cannot even createdb on). Spins a throwaway container, loads a minimal-but-
# faithful schema + the #375 audit migration + the #485 migration, then exercises
# every acceptance criterion. Auto-removes the container on exit.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/migrate_ft_verification_pipeline.test.sh
# or against a different image/migration path via the MIG / AUDIT_MIG / IMAGE env vars.
#
# Maps to issue #485 acceptance criteria:
#   AC1  migration runs clean on a local fixture (psql exit 0 + its own DO verify)
#   AC3a invariant rejects role='live' AND is_enabled AND NOT (verified|grandfathered)
#   AC3b illegal execution_status transitions rejected (e.g. pending->execution_verified)
#   AC4  grandfather backfill marks pre-existing live rows EXPLICITLY (not silently)
#   AC4  flag default FALSE => migration is a pass-through (no behavior change / no outage)
#   AC5  promote_live_strategy refuses unscoped + >cap, holds the advisory lock, audits

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-06_ft_verification_pipeline.sql}"
HARD_MIG="${HARD_MIG:-$REPO_ROOT/scripts/migrate_2026-06-07_ft_p1_hardening.sql}"   # #492 P1 hardening
PIN_MIG="${PIN_MIG:-$REPO_ROOT/scripts/migrate_2026-06-07_ft_grandfather_winner_pin.sql}"  # #520 identity pin
EVID_MIG="${EVID_MIG:-$REPO_ROOT/scripts/migrate_2026-06-07_ft_verdict_evidence_reset.sql}"  # #530 verdict-evidence reset
SESSION_MIG="${SESSION_MIG:-$REPO_ROOT/scripts/migrate_2026-06-16_session_aware_verification_guard.sql}"  # #641 session-aware identity
AUDIT_MIG="${AUDIT_MIG:-$REPO_ROOT/scripts/migrate_2026-05-26_live_strategies_audit.sql}"
CONTAINER="${CONTAINER:-ft485_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-ft485test}"
DB=ft485

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"
[ -f "$HARD_MIG" ] || die "#492 hardening migration not found: $HARD_MIG"
[ -f "$PIN_MIG" ]  || die "#520 identity-pin migration not found: $PIN_MIG"
[ -f "$EVID_MIG" ] || die "#530 verdict-evidence-reset migration not found: $EVID_MIG"
[ -f "$SESSION_MIG" ] || die "#641 session-aware-guard migration not found: $SESSION_MIG"
[ -f "$AUDIT_MIG" ] || die "audit migration not found: $AUDIT_MIG"

echo "═══ #485 FT-pipeline migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful schema + seed ──
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  name varchar,
  created_at timestamp without time zone NOT NULL DEFAULT now(),
  status text
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  sim_account_id integer,
  role varchar,
  is_enabled boolean NOT NULL DEFAULT false,
  -- #641: session-identity columns (already on prod from the #598/#599 session-window era).
  -- The session-aware verification guard references all three at trigger-fire time (plpgsql is
  -- late-bound), so the fixture must carry them or every UPDATE would error "record has no field".
  session_start time,
  session_end time,
  trading_days varchar,
  updated_at timestamp without time zone DEFAULT now()
);
CREATE TABLE forward_test_bench (
  id serial PRIMARY KEY,
  winner_id uuid,
  backtest_training_end_date date
);
-- minimal live_positions (gotcha #83 guard target for begin_grandfather_verification)
CREATE TABLE live_positions (
  id serial PRIMARY KEY,
  live_strategy_id integer,
  closed_at timestamp without time zone
);
INSERT INTO winners(id,name,created_at) VALUES
 ('11111111-1111-1111-1111-111111111111','W1','2026-01-01 00:00:00'),
 ('22222222-2222-2222-2222-222222222222','W2','2026-02-01 00:00:00');
INSERT INTO forward_test_bench(winner_id,backtest_training_end_date) VALUES
 ('11111111-1111-1111-1111-111111111111','2026-03-15');
-- row 1: a CURRENTLY-LIVE seat (grandfather target). row 2: a bench seat.
INSERT INTO live_strategies(id,winner_id,sim_account_id,role,is_enabled) VALUES
 (1,'11111111-1111-1111-1111-111111111111',101,'live',true),
 (2,'22222222-2222-2222-2222-222222222222',102,'bench',true);
SELECT setval(pg_get_serial_sequence('live_strategies','id'), 100);
SQL
ok "minimal schema + seed loaded (2 winners, 2 live_strategies, 1 bench row)"

# ── load the #375 audit migration so promote writes get audited ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$AUDIT_MIG" >/dev/null 2>&1 || die "#375 audit migration"
ok "#375 audit migration loaded"

# ── AC1: the #485 migration runs clean (its own DO-block verify must pass) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "AC1 — #485 migration did not run clean"
ok "AC1 — #485 migration ran clean on the fixture"

# ── idempotency: the migration must be safe to re-run (ADD COLUMN IF NOT EXISTS etc.) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "idempotency — second run of #485 migration failed"
ok "idempotency — #485 migration re-runs clean (no duplicate columns/constraints/grandfathers)"

# ── #492: the hardening migration runs clean on top of #485 (its own DO verify must pass) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$HARD_MIG" >/dev/null 2>&1 || die "#492 — hardening migration did not run clean"
ok "#492 — P1 hardening migration ran clean on top of #485"

# ── #492 idempotency: hardening migration is safe to re-run ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$HARD_MIG" >/dev/null 2>&1 || die "#492 idempotency — second run of hardening migration failed"
ok "#492 idempotency — hardening migration re-runs clean (guarded CHECK/FK/column adds)"

# ── #520: the identity-pin migration runs clean on top of #492 (its own DO verify must pass) ──
# Loaded HERE so the pin is active for the ENTIRE remaining suite — the existing #492
# begin_grandfather_verification / winner-swap-leak / continuation tests below double as
# regression coverage that the pin does NOT break the blessed paths.
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$PIN_MIG" >/dev/null 2>&1 || die "#520 — identity-pin migration did not run clean"
ok "#520 — identity-pin migration ran clean on top of #492 (source self-verify passed)"

# ── #520 idempotency: identity-pin migration is safe to re-run ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$PIN_MIG" >/dev/null 2>&1 || die "#520 idempotency — second run of identity-pin migration failed"
ok "#520 idempotency — identity-pin migration re-runs clean (CREATE OR REPLACE fn + trigger)"

# ── #530: the verdict-evidence-reset migration runs clean on top of #520 (its own DO verify) ──
# Loaded HERE so the evidence-reset is active for the remaining suite (its self-verify also
# asserts the #520 identity-pin branches survived the CREATE OR REPLACE — guard-drift check).
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$EVID_MIG" >/dev/null 2>&1 || die "#530 — verdict-evidence-reset migration did not run clean"
ok "#530 — verdict-evidence-reset migration ran clean on top of #520 (self-verify + guard-drift check passed)"

# ── #530 idempotency: verdict-evidence-reset migration is safe to re-run ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$EVID_MIG" >/dev/null 2>&1 || die "#530 idempotency — second run of verdict-evidence-reset migration failed"
ok "#530 idempotency — verdict-evidence-reset migration re-runs clean (CREATE OR REPLACE fn + trigger)"

# ── #641: the session-aware-guard migration runs clean on top of #530 (its own DO verify) ──
# Loaded HERE so the session pin is active for the ENTIRE remaining suite — every existing
# #492/#520/#530 test below thus DOUBLES as a guard-drift regression: it proves the #641
# CREATE OR REPLACE did not break any prior guard term (winner/seat swaps still rejected, the
# blessed re-verify still allowed, the #530 epoch still stamps on a winner/sim change, etc.).
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$SESSION_MIG" >/dev/null 2>&1 || die "#641 — session-aware-guard migration did not run clean"
ok "#641 — session-aware-guard migration ran clean on top of #530 (source self-verify + guard-drift check passed)"

# ── #641 idempotency: session-aware-guard migration is safe to re-run ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$SESSION_MIG" >/dev/null 2>&1 || die "#641 idempotency — second run of session-aware-guard migration failed"
ok "#641 idempotency — session-aware-guard migration re-runs clean (CREATE OR REPLACE fn + trigger)"

# ── AC4: grandfather backfill is EXPLICIT; bench row stays pending; flag default FALSE ──
psql_db >/dev/null <<'SQL' || die "AC4 — grandfather/flag state"
DO $$
BEGIN
  IF (SELECT execution_status FROM live_strategies WHERE id=1) <> 'grandfathered' THEN
    RAISE EXCEPTION 'live row 1 not grandfathered';
  END IF;
  IF (SELECT execution_status FROM live_strategies WHERE id=2) <> 'pending' THEN
    RAISE EXCEPTION 'bench row 2 not pending';
  END IF;
  IF (SELECT invariant_enforced FROM ft_pipeline_config WHERE id=true) <> false THEN
    RAISE EXCEPTION 'flag should default false';
  END IF;
  IF (SELECT count(*) FROM winners WHERE discovery_data_end IS NULL) <> 0 THEN
    RAISE EXCEPTION 'discovery_data_end not fully backfilled';
  END IF;
  -- W1 backfilled from bench training-end 2026-03-15; W2 from created_at 2026-02-01
  IF (SELECT discovery_data_end::date FROM winners WHERE id='11111111-1111-1111-1111-111111111111') <> '2026-03-15' THEN
    RAISE EXCEPTION 'W1 discovery_data_end should be bench training-end 2026-03-15';
  END IF;
  IF (SELECT discovery_data_end::date FROM winners WHERE id='22222222-2222-2222-2222-222222222222') <> '2026-02-01' THEN
    RAISE EXCEPTION 'W2 discovery_data_end should fall back to created_at 2026-02-01';
  END IF;
END $$;
SQL
ok "AC4 — row1 grandfathered (explicit), row2 pending, flag=false, discovery_data_end backfilled correctly"

# ── AC4: with flag FALSE the guard is a PURE PASS-THROUGH (no behavior change / no outage) ──
psql_db >/dev/null <<'SQL' || die "AC4 — pass-through"
-- An illegal cross-product (bench W2 'discovered' -> live+enabled, exec still pending)
-- MUST be allowed while the flag is off, proving the migration is a no-op on the fleet.
UPDATE live_strategies SET role='live', is_enabled=true WHERE id=2;
-- revert
UPDATE live_strategies SET role='bench' WHERE id=2;
SQL
ok "AC4 — flag=false => guard pass-through (illegal write allowed, no enforcement)"

# ── enable enforcement for the remaining assertions ──
psql_db >/dev/null <<'SQL' || die "enable flag"
UPDATE ft_pipeline_config SET invariant_enforced=true, updated_at=now() WHERE id=true;
SQL
ok "enforcement enabled (invariant_enforced=true)"

# ── AC3a: invariant rejects live+enabled with non-verified/non-grandfathered exec ──
psql_db >/dev/null <<'SQL' || die "AC3a — invariant (exec not verified)"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET role='live', is_enabled=true WHERE id=2; -- exec=pending
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%FT-pipeline invariant%' THEN
      RAISE EXCEPTION 'wrong error (expected invariant): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'invariant did NOT reject live+enabled pending row'; END IF;
END $$;
SQL
ok "AC3a — invariant rejects role=live+is_enabled+execution_status=pending"

# ── AC3a: invariant rejects exec=verified but winner NOT edge_validated ──
psql_db >/dev/null <<'SQL' || die "AC3a — invariant (winner not validated)"
-- legally move bench row 2 pending->verifying->execution_verified (role still bench: not gated)
UPDATE live_strategies SET execution_status='verifying' WHERE id=2;
UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=2;
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET role='live', is_enabled=true WHERE id=2; -- W2 still 'discovered'
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%requires its winner edge_validated%' THEN
      RAISE EXCEPTION 'wrong error (expected edge_validated): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'invariant did NOT reject verified row with un-validated winner'; END IF;
END $$;
SQL
ok "AC3a — invariant rejects execution_verified row whose winner is not edge_validated"

# ── invariant ALLOWS the legal cross-product (verified + edge_validated) ──
psql_db >/dev/null <<'SQL' || die "invariant legal allow"
UPDATE winners SET edge_status='edge_validated', edge_validated_at=now()
 WHERE id='22222222-2222-2222-2222-222222222222';
UPDATE live_strategies SET role='live', is_enabled=true WHERE id=2; -- verified + validated => OK
DO $$
BEGIN
  IF (SELECT role FROM live_strategies WHERE id=2) <> 'live' THEN
    RAISE EXCEPTION 'legal promotion was not applied';
  END IF;
END $$;
UPDATE live_strategies SET role='bench', is_enabled=true WHERE id=2; -- revert for later tests
SQL
ok "invariant ALLOWS legal live+enabled (execution_verified + winner edge_validated)"

# ── AC3a (INSERT path): a direct INSERT of an unverified live row is rejected under enforcement ──
# The guard is BEFORE INSERT OR UPDATE; the executor/canary/manual-psql INSERT path is exactly
# the leak this DB backstop exists to stop. (Forge #1 + pr-test #1.)
psql_db >/dev/null <<'SQL' || die "AC3a — INSERT-path invariant"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
     VALUES ('22222222-2222-2222-2222-222222222222',150,'live',true,'pending');
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%FT-pipeline invariant%' THEN
      RAISE EXCEPTION 'wrong error (expected invariant): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'invariant did NOT reject a direct INSERT of a live+pending row'; END IF;
END $$;
SQL
ok "AC3a — invariant rejects a direct INSERT of role=live+is_enabled+pending (INSERT path)"

# ── AC3a: a fresh INSERT cannot SELF-GRANDFATHER onto a real seat (grandfathered is UPDATE-only) ──
psql_db >/dev/null <<'SQL' || die "AC3a — grandfathered INSERT bypass closed"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
     VALUES ('22222222-2222-2222-2222-222222222222',151,'live',true,'grandfathered');
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%FT-pipeline invariant%' THEN
      RAISE EXCEPTION 'wrong error (expected invariant): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'invariant did NOT reject a self-grandfathered INSERT (bypass open!)'; END IF;
END $$;
SQL
ok "AC3a — invariant rejects a self-grandfathered INSERT (grandfathered exemption is UPDATE-only)"

# ── AC4 (flag-on half): a pre-existing grandfathered live seat stays legal under enforcement ──
# This is the "zero unintended disables" half — the executor's routine UPDATEs to the 7
# grandfathered live rows must keep passing once the flag flips. (pr-test #4.)
psql_db >/dev/null <<'SQL' || die "AC4 — grandfathered legal under enforcement"
UPDATE live_strategies SET updated_at=now() WHERE id=1; -- id=1 is grandfathered+live+enabled
DO $$
BEGIN
  IF (SELECT role FROM live_strategies WHERE id=1) <> 'live'
     OR (SELECT is_enabled FROM live_strategies WHERE id=1) <> true THEN
    RAISE EXCEPTION 'grandfathered live seat was wrongly disabled under enforcement';
  END IF;
END $$;
SQL
ok "AC4 — grandfathered live seat passes routine UPDATE under enforcement (no false outage)"

# ── AC3b: illegal transition (pending -> execution_verified, skipping verifying) rejected ──
psql_db >/dev/null <<'SQL' || die "AC3b — transition skip"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',103,'bench',true,'pending') RETURNING id INTO rid;
  BEGIN
    UPDATE live_strategies SET execution_status='execution_verified' WHERE id=rid; -- skips 'verifying'
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%transition guard%' THEN
      RAISE EXCEPTION 'wrong error (expected transition guard): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'transition guard did NOT reject pending->execution_verified'; END IF;
END $$;
SQL
ok "AC3b — transition guard rejects pending -> execution_verified (illegal skip)"

# ── AC3b: legal transitions (pending->verifying->execution_verified->quarantined) allowed ──
psql_db >/dev/null <<'SQL' || die "AC3b — legal transitions"
-- reuse the row 103 just inserted (id captured via \gset would be lost; query it)
DO $$
DECLARE rid int;
BEGIN
  SELECT id INTO rid FROM live_strategies WHERE sim_account_id=103;
  UPDATE live_strategies SET execution_status='verifying'          WHERE id=rid; -- legal
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid; -- legal
  UPDATE live_strategies SET execution_status='quarantined'        WHERE id=rid; -- legal demote
  IF (SELECT execution_status FROM live_strategies WHERE id=rid) <> 'quarantined' THEN
    RAISE EXCEPTION 'legal transition chain failed';
  END IF;
END $$;
SQL
ok "AC3b — legal chain pending->verifying->execution_verified->quarantined allowed"

# ── AC5: promote_live_strategy refuses an UNSCOPED call ──
psql_db >/dev/null <<'SQL' || die "AC5 — unscoped refuse"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    PERFORM * FROM promote_live_strategy(NULL::integer[]);
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%no unscoped promotion%' THEN
      RAISE EXCEPTION 'wrong error (expected unscoped refuse): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'promote did NOT refuse unscoped call'; END IF;
END $$;
SQL
ok "AC5 — promote_live_strategy refuses NULL/unscoped target list"

# ── AC5: promote refuses a >cap (>p_max_rows) transaction ──
psql_db >/dev/null <<'SQL' || die "AC5 — cap refuse"
-- create 6 bench rows for W1, then ask to promote all 6 with p_max_rows=5
DO $$
DECLARE i int;
BEGIN
  FOR i IN 1..6 LOOP
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
      VALUES ('11111111-1111-1111-1111-111111111111', 200+i, 'bench', true, 'pending');
  END LOOP;
END $$;
DO $$
DECLARE caught boolean := false; ids int[];
BEGIN
  SELECT array_agg(id) INTO ids FROM live_strategies WHERE sim_account_id BETWEEN 201 AND 206;
  IF array_length(ids,1) <> 6 THEN RAISE EXCEPTION 'setup: expected 6 rows, got %', array_length(ids,1); END IF;
  BEGIN
    PERFORM * FROM promote_live_strategy(ids, NULL, 5);
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%exceeds cap%' THEN
      RAISE EXCEPTION 'wrong error (expected cap refuse): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'promote did NOT refuse a >cap transaction'; END IF;
END $$;
SQL
ok "AC5 — promote_live_strategy refuses a >p_max_rows transaction"

# ── AC5: p_winner_id scoping narrows the affected set (a foreign-winner id is filtered out) ──
psql_db >/dev/null <<'SQL' || die "AC5 — p_winner_id scoping"
DO $$
DECLARE w1row int; w2row int; r record; n_rows int := 0; w2_seen boolean := false;
BEGIN
  -- both winners are edge_validated by now; build one verified row each
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',501,'bench',false,'verifying') RETURNING id INTO w1row;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=w1row;
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('22222222-2222-2222-2222-222222222222',502,'bench',false,'verifying') RETURNING id INTO w2row;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=w2row;
  UPDATE winners SET edge_status='edge_validated' WHERE id='22222222-2222-2222-2222-222222222222';

  -- pass BOTH ids but scope to W1: only the W1 row may appear in the result / be promoted
  FOR r IN SELECT * FROM promote_live_strategy(ARRAY[w1row, w2row],
                                               '11111111-1111-1111-1111-111111111111', 5, 'scope') LOOP
    n_rows := n_rows + 1;
    IF r.id = w2row THEN w2_seen := true; END IF;
  END LOOP;
  IF n_rows <> 1 OR w2_seen THEN
    RAISE EXCEPTION 'p_winner_id scoping failed: rows=% w2_seen=% (expected 1 row, W2 filtered out)', n_rows, w2_seen;
  END IF;
  IF (SELECT role FROM live_strategies WHERE id=w2row) = 'live' THEN
    RAISE EXCEPTION 'foreign-winner row was wrongly promoted despite p_winner_id scope';
  END IF;
END $$;
SQL
ok "AC5 — promote_live_strategy honors p_winner_id scope (foreign-winner id filtered out)"

# ── AC5: promote PROMOTES an eligible row and SKIPS an ineligible one; write is AUDITED ──
psql_db >/dev/null <<'SQL' || die "AC5 — eligible/ineligible + audit"
DO $$
DECLARE elig int; ineli int; r record; n_true int := 0; n_false int := 0;
BEGIN
  -- eligible: a verified row whose winner is edge_validated (W1)
  UPDATE winners SET edge_status='edge_validated', edge_validated_at=now()
   WHERE id='11111111-1111-1111-1111-111111111111';
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',301,'bench',false,'pending') RETURNING id INTO elig;
  UPDATE live_strategies SET execution_status='verifying'          WHERE id=elig;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=elig;
  -- an ineligible row (pending) for the same winner
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',302,'bench',false,'pending') RETURNING id INTO ineli;

  FOR r IN SELECT * FROM promote_live_strategy(ARRAY[elig, ineli], NULL, 5, 'test') LOOP
    IF r.promoted THEN n_true := n_true + 1; ELSE n_false := n_false + 1; END IF;
  END LOOP;
  IF n_true <> 1 OR n_false <> 1 THEN
    RAISE EXCEPTION 'expected 1 promoted + 1 skipped, got % promoted / % skipped', n_true, n_false;
  END IF;
  IF (SELECT role FROM live_strategies WHERE id=elig) <> 'live'
     OR (SELECT is_enabled FROM live_strategies WHERE id=elig) <> true THEN
    RAISE EXCEPTION 'eligible row not actually promoted to live+enabled';
  END IF;
  IF (SELECT role FROM live_strategies WHERE id=ineli) = 'live' THEN
    RAISE EXCEPTION 'ineligible row was wrongly promoted';
  END IF;
  -- audited: the promotion UPDATE landed an audit row (role -> live) via the #375 trigger
  IF (SELECT count(*) FROM live_strategies_audit
       WHERE row_id=elig AND after_state->>'role'='live') < 1 THEN
    RAISE EXCEPTION 'promotion was NOT captured by the audit trigger';
  END IF;
END $$;
SQL
ok "AC5 — promote: eligible->live+enabled, ineligible skipped, write captured by #375 audit"

# ── AC5: promote_live_strategy HOLDS the advisory lock for its transaction (2-session probe) ──
LOCK_KEY=1163218053  # must match pg_advisory_xact_lock() in promote_live_strategy() (migration)
# session A: promote an eligible row inside an open tx, then sleep, holding the xact lock
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c \
  "INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
     VALUES ('11111111-1111-1111-1111-111111111111',401,'bench',false,'verifying');
   UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE sim_account_id=401;" >/dev/null
( docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c \
   "BEGIN; SELECT promote_live_strategy(ARRAY[(SELECT id FROM live_strategies WHERE sim_account_id=401)],NULL,5,'lock'); SELECT pg_sleep(4); COMMIT;" >/dev/null 2>&1 ) &
SESSA=$!
sleep 1.5
HELD=$(docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -tAc \
  "SELECT pg_try_advisory_xact_lock($LOCK_KEY)")
[ "$HELD" = "f" ] || die "AC5 — advisory lock NOT held during promote (pg_try returned '$HELD', expected f)"
wait $SESSA
# after A commits, the lock is free again
FREE=$(docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -tAc \
  "SELECT pg_try_advisory_xact_lock($LOCK_KEY)")
[ "$FREE" = "t" ] || die "AC5 — advisory lock not released after commit (got '$FREE', expected t)"
ok "AC5 — promote_live_strategy holds advisory lock $LOCK_KEY for its tx, releases on commit"

# ═══════════════════════════════════════════════════════════════════════════
# #492 — P1 pre-cutover hardening (enforcement is ON from here)
# ═══════════════════════════════════════════════════════════════════════════

# ── #492-2: CHECK execution_verified ⇒ execution_verified_at NOT NULL ──
psql_db >/dev/null <<'SQL' || die "#492 — verified_at CHECK"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',610,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;   -- legal
  BEGIN
    -- verified WITHOUT execution_verified_at must violate the column CHECK
    UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=NULL WHERE id=rid;
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%live_strategies_verified_at_chk%' AND SQLERRM NOT LIKE '%check constraint%' THEN
      RAISE EXCEPTION 'wrong error (expected verified_at CHECK): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'verified_at CHECK did NOT reject execution_verified with NULL execution_verified_at'; END IF;
END $$;
SQL
ok "#492-2 — CHECK rejects execution_verified with NULL execution_verified_at"

# ── #492-2: CHECK exec_failed ⇒ fail_reason NOT NULL ──
psql_db >/dev/null <<'SQL' || die "#492 — fail_reason CHECK"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',611,'bench',false,'pending') RETURNING id INTO rid;
  BEGIN
    UPDATE live_strategies SET execution_status='exec_failed', fail_reason=NULL WHERE id=rid; -- legal transition, bad CHECK
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%live_strategies_fail_reason_chk%' AND SQLERRM NOT LIKE '%check constraint%' THEN
      RAISE EXCEPTION 'wrong error (expected fail_reason CHECK): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'fail_reason CHECK did NOT reject exec_failed with NULL fail_reason'; END IF;
END $$;
SQL
ok "#492-2 — CHECK rejects exec_failed with NULL fail_reason"

# ── #492-5 (minor): the #485 vocab CHECK still rejects an out-of-vocab status ('live'/'bogus') ──
psql_db >/dev/null <<'SQL' || die "#492 — vocab CHECK"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
     VALUES ('11111111-1111-1111-1111-111111111111',612,'bench',false,'bogus');
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%execution_status_chk%' AND SQLERRM NOT LIKE '%check constraint%' THEN
      RAISE EXCEPTION 'wrong error (expected vocab CHECK): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'vocab CHECK did NOT reject execution_status=bogus'; END IF;
END $$;
SQL
ok "#492-5 — vocab CHECK rejects out-of-vocab execution_status ('bogus'/'live' not allowed)"

# ── #492-3: winner_id → winners.id FK rejects an orphan winner_id ──
psql_db >/dev/null <<'SQL' || die "#492 — winner_id FK"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
     VALUES ('99999999-9999-9999-9999-999999999999',613,'bench',false,'pending'); -- no such winner
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%winner_id_fkey%' AND SQLERRM NOT LIKE '%foreign key%' THEN
      RAISE EXCEPTION 'wrong error (expected FK): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'winner_id FK did NOT reject an orphan winner_id'; END IF;
END $$;
SQL
ok "#492-3 — winner_id FK rejects an orphan winner_id (split-table join structurally enforced)"

# ── #492-1: grandfather TTL — an EXPIRED exemption gates even a continuation ──
# row 1 is a continuously-live grandfathered seat. With cutover stamped 90 days ago and
# ttl=60, the exemption has lapsed, so a routine UPDATE must now be rejected.
psql_db >/dev/null <<'SQL' || die "#492 — grandfather TTL expiry"
UPDATE ft_pipeline_config SET grandfather_cutover_at = now() - interval '90 days', grandfather_ttl_days = 60 WHERE id = true;
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET updated_at = now() WHERE id = 1; -- live+enabled+grandfathered continuation
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%grandfather exemption EXPIRED%' THEN
      RAISE EXCEPTION 'wrong error (expected TTL expiry): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'TTL did NOT gate an expired grandfathered continuation'; END IF;
END $$;
-- restore: clear cutover so the exemption is valid again for the remaining tests
UPDATE ft_pipeline_config SET grandfather_cutover_at = NULL WHERE id = true;
SQL
ok "#492-1 — grandfather TTL gates a continuation once the exemption window lapses"

# ── #492-1: continuation of an UNEXPIRED grandfathered seat is still honored ──
psql_db >/dev/null <<'SQL' || die "#492 — grandfather continuation honored"
UPDATE live_strategies SET updated_at = now() WHERE id = 1; -- cutover NULL ⇒ unexpired ⇒ pass
DO $$
BEGIN
  IF (SELECT role FROM live_strategies WHERE id=1) <> 'live'
     OR (SELECT is_enabled FROM live_strategies WHERE id=1) <> true THEN
    RAISE EXCEPTION 'unexpired grandfathered continuation was wrongly gated';
  END IF;
END $$;
SQL
ok "#492-1 — unexpired grandfathered continuation passes routine UPDATE (no false outage)"

# ── #492-1: re-enable gate — a disabled grandfathered seat cannot re-enter live unverified ──
psql_db >/dev/null <<'SQL' || die "#492 — grandfather re-enable gate"
UPDATE live_strategies SET is_enabled = false WHERE id = 1; -- deliberate disable (allowed: not live+enabled)
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET is_enabled = true WHERE id = 1; -- re-enable, exec still 'grandfathered'
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%honored only as a CONTINUATION%' THEN
      RAISE EXCEPTION 'wrong error (expected re-enable gate): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 're-enable gate did NOT reject is_enabled false->true on a grandfathered seat'; END IF;
END $$;
SQL
ok "#492-1 — re-enable gate rejects a grandfathered seat toggled is_enabled false->true (the indefinite-unverified hole)"

# ── #492-6: begin_grandfather_verification refuses gotcha #83 (open position) ──
psql_db >/dev/null <<'SQL' || die "#492 — forced-verify open-position guard"
INSERT INTO live_positions(live_strategy_id, closed_at) VALUES (1, NULL); -- open position on seat 1
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    PERFORM * FROM begin_grandfather_verification(ARRAY[1], 10, 'test');
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%OPEN live_positions%' THEN
      RAISE EXCEPTION 'wrong error (expected #83 open-position guard): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'forced-verify did NOT refuse a seat with an open position'; END IF;
END $$;
UPDATE live_positions SET closed_at = now() WHERE live_strategy_id = 1; -- close it for the next test
SQL
ok "#492-6 — begin_grandfather_verification refuses a seat with an OPEN live_positions row (gotcha #83)"

# ── #492-6: begin_grandfather_verification refuses an unscoped call ──
psql_db >/dev/null <<'SQL' || die "#492 — forced-verify unscoped refuse"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    PERFORM * FROM begin_grandfather_verification(NULL::integer[]);
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%no unscoped walk%' THEN
      RAISE EXCEPTION 'wrong error (expected unscoped refuse): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'forced-verify did NOT refuse an unscoped call'; END IF;
END $$;
SQL
ok "#492-6 — begin_grandfather_verification refuses a NULL/unscoped target list"

# ── #492-1: begin_grandfather_verification walks a grandfathered seat onto the verifying path ──
psql_db >/dev/null <<'SQL' || die "#492 — forced-verify happy path"
DO $$
DECLARE r record; n int := 0;
BEGIN
  FOR r IN SELECT * FROM begin_grandfather_verification(ARRAY[1], 10, 'walk') LOOP
    n := n + 1;
    IF NOT r.started THEN RAISE EXCEPTION 'walk did not start seat 1: %', r.reason; END IF;
  END LOOP;
  IF n <> 1 THEN RAISE EXCEPTION 'expected 1 walked row, got %', n; END IF;
  IF (SELECT execution_status FROM live_strategies WHERE id=1) <> 'verifying'
     OR (SELECT is_enabled FROM live_strategies WHERE id=1) <> false THEN
    RAISE EXCEPTION 'seat 1 not walked to verifying+disabled (got status=%, enabled=%)',
      (SELECT execution_status FROM live_strategies WHERE id=1),
      (SELECT is_enabled FROM live_strategies WHERE id=1);
  END IF;
END $$;
SQL
ok "#492-1 — begin_grandfather_verification takes a grandfathered seat offline onto execution_status=verifying"

# mint_gf <sim_account_id> <winner_id> → mints a fresh grandfathered+live+enabled seat with the
# given sim_account_id (look it up afterwards by that sim_account_id). A grandfathered seat cannot
# be minted under enforcement (INSERT-grandfathered is rejected, and no UPDATE may transition INTO
# grandfathered), so we briefly drop the flag — the guard is a pure pass-through while
# invariant_enforced=false — insert, then restore enforcement.
mint_gf() {
  psql_db -q >/dev/null <<MGF
UPDATE ft_pipeline_config SET invariant_enforced=false WHERE id=true;
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
  VALUES ('$2',$1,'live',true,'grandfathered');
UPDATE ft_pipeline_config SET invariant_enforced=true WHERE id=true;
MGF
}
W1='11111111-1111-1111-1111-111111111111'
# a deliberately UNVALIDATED winner (edge_status='discovered') for the winner-swap leak test
psql_db -q >/dev/null <<'SQL'
INSERT INTO winners(id,name,created_at,edge_status) VALUES ('33333333-3333-3333-3333-333333333333','W3-discovered',now(),'discovered');
SQL

# ── #492-2: CHECK legal-pass — verified+at and failed+reason COMMIT (CHECK not inverted/too-strict) ──
psql_db >/dev/null <<'SQL' || die "#492 — CHECK legal-pass"
DO $$
DECLARE a int; b int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',620,'bench',false,'pending') RETURNING id INTO a;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=a;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=a; -- must commit
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',621,'bench',false,'pending') RETURNING id INTO b;
  UPDATE live_strategies SET execution_status='exec_failed', fail_reason='legit reason' WHERE id=b; -- must commit
  IF (SELECT execution_status FROM live_strategies WHERE id=a) <> 'execution_verified'
     OR (SELECT execution_status FROM live_strategies WHERE id=b) <> 'exec_failed' THEN
    RAISE EXCEPTION 'legal-pass: CHECKs wrongly rejected a verified+at / failed+reason row';
  END IF;
END $$;
SQL
ok "#492-2 — CHECKs allow the legal case (execution_verified+at, exec_failed+reason commit)"

# ── #492-1 (Forge #1 CRITICAL): grandfathered continuation REJECTS a winner_id swap to an unvalidated winner ──
mint_gf 630 "$W1"
psql_db >/dev/null <<'SQL' || die "#492 — winner-swap leak"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    -- seat 630 was minted with a VALID winner; swapping it to W3 (discovered) on a continuation
    -- must NOT be honored by the exemption (the leak Forge proved).
    UPDATE live_strategies SET winner_id='33333333-3333-3333-3333-333333333333'
     WHERE sim_account_id=630 AND execution_status='grandfathered';
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%UNCHANGED winner_id%' AND SQLERRM NOT LIKE '%CONTINUATION%' THEN
      RAISE EXCEPTION 'wrong error (expected winner-pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: grandfathered continuation accepted a winner_id swap to an unvalidated winner'; END IF;
  -- the seat must still hold its ORIGINAL valid winner (the swap was rejected, not partially applied)
  IF (SELECT winner_id FROM live_strategies WHERE sim_account_id=630) <> '11111111-1111-1111-1111-111111111111' THEN
    RAISE EXCEPTION 'winner_id was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#492-1 — grandfathered continuation rejects a winner_id swap to an unvalidated winner (Forge #1 leak closed)"

# ═══════════════════════════════════════════════════════════════════════════
# #520 — identity pin: a verification verdict is strategy-specific
# (closes the grandfather-EXIT and stay-execution_verified identity-swap paths
#  the gf_continuation pin does not reach). Enforcement is ON here.
# ═══════════════════════════════════════════════════════════════════════════

# ── #520-1 (ISC-1): LEAVING grandfathered with a winner_id swap is REJECTED ──
# A grandfathered seat transitioning grandfathered->verifying while swapping winner_id must
# be rejected by the identity pin (the verified branch would otherwise only re-check the NEW
# winner's edge_status, not that it is the same strategy the seat was grandfathered with).
mint_gf 670 "$W1"
psql_db >/dev/null <<'SQL' || die "#520 — grandfather-exit winner swap"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET execution_status='verifying', winner_id='22222222-2222-2222-2222-222222222222'
     WHERE sim_account_id=670;
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%identity pin (#520)%' OR SQLERRM NOT LIKE '%leaving grandfathered%' THEN
      RAISE EXCEPTION 'wrong error (expected #520 grandfather-exit pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: grandfathered seat left grandfathered with a swapped winner_id'; END IF;
  -- not partially applied: identity + status unchanged after the rejection
  IF (SELECT winner_id FROM live_strategies WHERE sim_account_id=670) <> '11111111-1111-1111-1111-111111111111'
     OR (SELECT execution_status FROM live_strategies WHERE sim_account_id=670) <> 'grandfathered' THEN
    RAISE EXCEPTION '#520-1: row was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#520-1 — leaving grandfathered with a winner_id swap is rejected (verification stays strategy-specific)"

# ── #520-2 (ISC-2): LEAVING grandfathered with a sim_account_id swap is REJECTED ──
mint_gf 671 "$W1"
psql_db >/dev/null <<'SQL' || die "#520 — grandfather-exit seat swap"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET execution_status='verifying', sim_account_id=999671 WHERE sim_account_id=671;
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%identity pin (#520)%' THEN
      RAISE EXCEPTION 'wrong error (expected #520 seat-swap pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: grandfathered seat left grandfathered with a swapped sim_account_id'; END IF;
  -- not partially applied: identity + status unchanged after the rejection
  IF (SELECT sim_account_id FROM live_strategies WHERE sim_account_id=671) IS NULL
     OR (SELECT execution_status FROM live_strategies WHERE sim_account_id=671) <> 'grandfathered' THEN
    RAISE EXCEPTION '#520-2: row was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#520-2 — leaving grandfathered with a sim_account_id swap is rejected"

# ── #520-3 (ISC-3): an execution_verified seat may NOT swap winner_id while STAYING verified ──
# The "follow-on write" path: a seat legitimately reaches execution_verified for W1, then a
# later write re-points it at W2 (also edge_validated) while keeping execution_verified —
# inheriting a verdict earned by another strategy. Must be rejected.
psql_db >/dev/null <<'SQL' || die "#520 — stay-verified winner swap"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',672,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  BEGIN
    UPDATE live_strategies SET winner_id='22222222-2222-2222-2222-222222222222' WHERE id=rid; -- stays verified
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%identity pin (#520)%' OR SQLERRM NOT LIKE '%staying execution_verified%' THEN
      RAISE EXCEPTION 'wrong error (expected #520 stay-verified pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: execution_verified seat swapped winner_id while staying verified'; END IF;
  IF (SELECT winner_id FROM live_strategies WHERE id=rid) <> '11111111-1111-1111-1111-111111111111' THEN
    RAISE EXCEPTION '#520-3: winner_id was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#520-3 — execution_verified seat rejects a winner_id swap while staying execution_verified (no verdict inheritance)"

# ── #520-3b (ISC-3, 4th matrix cell): stay-execution_verified + sim_account_id swap REJECTED ──
psql_db >/dev/null <<'SQL' || die "#520 — stay-verified seat swap"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',6720,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  BEGIN
    UPDATE live_strategies SET sim_account_id=996720 WHERE id=rid; -- stays verified, seat swap
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%identity pin (#520)%' OR SQLERRM NOT LIKE '%staying execution_verified%' THEN
      RAISE EXCEPTION 'wrong error (expected #520 stay-verified seat-swap pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: execution_verified seat swapped sim_account_id while staying verified'; END IF;
  IF (SELECT sim_account_id FROM live_strategies WHERE id=rid) <> 6720 THEN
    RAISE EXCEPTION '#520-3b: sim_account_id was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#520-3b — execution_verified seat rejects a sim_account_id swap while staying execution_verified (4th matrix cell)"

# ── #520-5 (NULL semantics): a NULL->non-NULL winner_id change on a verified row is REJECTED ──
# winner_id is nullable; the pin uses IS DISTINCT FROM (NULL-safe). A naive `<>` regression would
# silently MISS NULL->value (NULL <> value is NULL/false). This is the witness for that edge.
psql_db >/dev/null <<'SQL' || die "#520 — NULL->non-NULL winner change"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES (NULL,675,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  BEGIN
    UPDATE live_strategies SET winner_id='11111111-1111-1111-1111-111111111111' WHERE id=rid; -- NULL->value, stays verified
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%identity pin (#520)%' THEN
      RAISE EXCEPTION 'wrong error (expected #520 NULL->value pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: NULL->non-NULL winner_id swap slipped past the pin (IS DISTINCT FROM regression?)'; END IF;
  IF (SELECT winner_id FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#520-5: winner_id was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#520-5 — NULL->non-NULL winner_id change on a verified row is rejected (IS DISTINCT FROM NULL-safety witness)"

# ── #520-4 (ISC-4): the LEGIT re-verify path is ALLOWED — drop OUT of verified, THEN swap ──
# execution_verified -> verifying WITH a winner change is permitted: the verdict is dropped, so
# the new strategy will be re-verified from scratch (the issue's "force a fresh verifying cycle").
psql_db >/dev/null <<'SQL' || die "#520 — re-verify cycle allowed"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',673,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  -- drop out of verified AND change winner in the same write => allowed (re-verify)
  UPDATE live_strategies SET execution_status='verifying', winner_id='22222222-2222-2222-2222-222222222222' WHERE id=rid;
  IF (SELECT execution_status FROM live_strategies WHERE id=rid) <> 'verifying'
     OR (SELECT winner_id FROM live_strategies WHERE id=rid) <> '22222222-2222-2222-2222-222222222222' THEN
    RAISE EXCEPTION '#520-4: legit re-verify (verified->verifying + winner change) was wrongly gated';
  END IF;
END $$;
SQL
ok "#520-4 — execution_verified -> verifying WITH a winner change is allowed (forces a fresh re-verify cycle)"

# ── #520-7 (ISC-7): flag OFF => the identity pin is a PURE PASS-THROUGH (no behavior change) ──
psql_db >/dev/null <<'SQL' || die "#520 — flag-off pass-through"
UPDATE ft_pipeline_config SET invariant_enforced=false WHERE id=true;
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',674,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  -- with the flag OFF this stay-verified winner swap (rejected under enforcement) must be ALLOWED
  UPDATE live_strategies SET winner_id='22222222-2222-2222-2222-222222222222' WHERE id=rid;
  IF (SELECT winner_id FROM live_strategies WHERE id=rid) <> '22222222-2222-2222-2222-222222222222' THEN
    RAISE EXCEPTION '#520-7: flag-off pass-through failed (swap not applied)';
  END IF;
END $$;
UPDATE ft_pipeline_config SET invariant_enforced=true WHERE id=true;  -- restore enforcement for later tests
SQL
ok "#520-7 — flag OFF => identity pin is a pure pass-through (swap allowed), enforcement restored"

# ════════════════════════════════════════════════════════════════════════════
# #530 — verdict-evidence EPOCH on identity change (the two-write provenance hole).
# The scorer (execution_verify.py) RECOMPUTES from live_positions over a rolling window and
# OVERWRITES the stored counts, so zeroing stored columns would be cosmetic. Instead the guard
# stamps execution_evidence_reset_at on any winner_id/sim_account_id change; the scorer floors
# its window at GREATEST(window_start, epoch). These tests prove the TRIGGER stamps the epoch
# correctly (SQL-observable); that the SCORER respects it is proven in
# engine/tests/test_execution_verify.py (_effective_window_start + the verify_seat threading).
# Enforcement is ON here (#520-7 restored it); the epoch is flag-INDEPENDENT (#530-5 proves it).
# ════════════════════════════════════════════════════════════════════════════

# ── #530-1 (core): a winner swap while a seat STAYS verifying STAMPS the evidence epoch, so the
#    scorer's next recompute floors out the OLD winner's fills (two-write inheritance hole). ──
psql_db >/dev/null <<'SQL' || die "#530-1 — winner swap during verifying stamps the epoch"
DO $$
DECLARE rid int; before_ts timestamp;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',5301,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  -- accrue a verdict for W1 (winner unchanged => no stamp yet)
  UPDATE live_strategies SET t1_count=15, matched_trades=25 WHERE id=rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#530-1: epoch was stamped by a NON-identity write (false positive)';
  END IF;
  -- W#1 (the manual swap): re-point to W2 while STAYING verifying — #520 RAISEs do NOT fire
  -- (OLD is verifying, neither grandfathered nor execution_verified) but the epoch MUST advance.
  UPDATE live_strategies SET winner_id='22222222-2222-2222-2222-222222222222' WHERE id=rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#530-1: epoch was NOT stamped on the verifying-stage winner swap (inheritance hole open)';
  END IF;
END $$;
SQL
ok "#530-1 — a winner swap while verifying stamps execution_evidence_reset_at (two-write boundary set)"

# ── #530-2 (blessed re-verify, #520-4 shape): execution_verified->verifying WITH a winner change
#    is ALLOWED *and* stamps the epoch so the new strategy re-accrues only from post-swap fills. ──
psql_db >/dev/null <<'SQL' || die "#530-2 — blessed re-verify stamps the epoch"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',5302,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now(),
         t1_count=10, matched_trades=20 WHERE id=rid;
  -- drop OUT of verified AND change winner in the same write => allowed (re-verify) + epoch stamped
  UPDATE live_strategies SET execution_status='verifying', winner_id='22222222-2222-2222-2222-222222222222' WHERE id=rid;
  IF (SELECT execution_status FROM live_strategies WHERE id=rid) <> 'verifying'
     OR (SELECT winner_id FROM live_strategies WHERE id=rid) <> '22222222-2222-2222-2222-222222222222' THEN
    RAISE EXCEPTION '#530-2: blessed re-verify (verified->verifying + winner change) was wrongly gated';
  END IF;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#530-2: re-verify did NOT stamp the epoch (would re-accrue the new winner on old fills)';
  END IF;
END $$;
SQL
ok "#530-2 — blessed re-verify (verified->verifying + winner change) is allowed AND stamps the epoch"

# ── #530-3: a sim_account_id swap while verifying also stamps the epoch (seat-identity move) ──
psql_db >/dev/null <<'SQL' || die "#530-3 — sim_account_id swap during verifying stamps the epoch"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',5303,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET sim_account_id=995303 WHERE id=rid;   -- seat swap, stays verifying
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#530-3: sim_account_id swap did NOT stamp the epoch';
  END IF;
END $$;
SQL
ok "#530-3 — a sim_account_id swap while verifying stamps the evidence epoch"

# ── #530-4 (legit scorer preserved): the routine verifying->execution_verified write with the
#    winner UNCHANGED must NOT stamp the epoch (no false boundary) and must keep the counts. ──
psql_db >/dev/null <<'SQL' || die "#530-4 — legit scorer path does not stamp the epoch"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',5304,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying', t1_count=12, matched_trades=20 WHERE id=rid;
  -- scorer write: status advances, counts advance, winner UNCHANGED => no epoch, counts preserved
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now(),
         t1_count=13, matched_trades=22 WHERE id=rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#530-4: epoch was stamped by the legit scorer write (false positive)';
  END IF;
  IF (SELECT matched_trades FROM live_strategies WHERE id=rid) <> 22
     OR (SELECT t1_count FROM live_strategies WHERE id=rid) <> 13
     OR (SELECT execution_verified_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#530-4: legit scorer write was clobbered';
  END IF;
END $$;
SQL
ok "#530-4 — legit scorer path (verifying->verified, winner unchanged) does NOT stamp the epoch"

# ── #530-5 (flag-INDEPENDENT): the epoch must advance whether or not enforcement is on — the
#    scorer runs regardless of the flag. With the flag OFF, an identity swap STILL stamps it. ──
psql_db >/dev/null <<'SQL' || die "#530-5 — epoch stamp is flag-independent"
UPDATE ft_pipeline_config SET invariant_enforced=false WHERE id=true;
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',5305,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET winner_id='22222222-2222-2222-2222-222222222222' WHERE id=rid; -- swap, flag OFF
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#530-5: epoch was NOT stamped with the flag off (scorer would mis-accrue pre-cutover)';
  END IF;
  -- the swap itself still applied (pure pass-through for enforcement): winner changed
  IF (SELECT winner_id FROM live_strategies WHERE id=rid) <> '22222222-2222-2222-2222-222222222222' THEN
    RAISE EXCEPTION '#530-5: flag-off swap was wrongly gated';
  END IF;
END $$;
UPDATE ft_pipeline_config SET invariant_enforced=true WHERE id=true;  -- restore enforcement for later tests
SQL
ok "#530-5 — epoch stamp is flag-INDEPENDENT (fires with enforcement off; swap still applies)"

# ── #530-6 (single-write fabrication self-heal armed): swapping winner AND landing
#    execution_verified in ONE statement is NOT rejected at write time (OLD=verifying escapes the
#    #520 pins, by the issue's design), but it STAMPS the epoch — so the scorer's next recompute
#    finds zero post-epoch fills and un-verifies it (the #485 manual-DML self-heal). ──
psql_db >/dev/null <<'SQL' || die "#530-6 — single-write swap-to-verified stamps the epoch (self-heal armed)"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',5306,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying', t1_count=11, matched_trades=19 WHERE id=rid;
  UPDATE live_strategies
     SET winner_id='22222222-2222-2222-2222-222222222222',
         execution_status='execution_verified', execution_verified_at=now()
   WHERE id=rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#530-6: single-write swap-to-verified did NOT stamp the epoch (no self-heal boundary)';
  END IF;
END $$;
SQL
ok "#530-6 — single-write swap-to-execution_verified stamps the epoch (scorer self-heal armed)"

# ════════════════════════════════════════════════════════════════════════════
# #521 — executor position-open vs begin_grandfather_verification: the shared advisory lock
# (pg_advisory_xact_lock(1163218053)) the executor (_create_position) now takes serializes the
# two, so a real fill can't silently land on a seat the walk just disabled. These reproduce the
# SQL-level interleaving the executor's Python change relies on (begin_grandfather_verification
# itself is unchanged — the executor is the side that now respects the lock).
# ════════════════════════════════════════════════════════════════════════════

# ── #521-A (executor wins the advisory lock): the executor txn takes pg_advisory_xact_lock(
#    1163218053), inserts a position, and holds the txn open. A concurrent
#    begin_grandfather_verification BLOCKS on that same lock; once the executor commits, the walk
#    acquires the lock and its gotcha-#83 open-position check — on a snapshot AFTER the commit —
#    sees the position and REFUSES (no orphan). This is the interleaving a FOR UPDATE row-lock can
#    NOT cover: the walk's NOT EXISTS subquery on live_positions uses its own statement snapshot
#    under READ COMMITTED, so only the shared advisory lock forces the walk to see the commit. ──
mint_gf 5210 "$W1"
SID521A=$(psql_db -tA -c "SELECT id FROM live_strategies WHERE sim_account_id=5210")
# session E (executor pattern): take the shared advisory xact lock, insert a position, then take a
# distinct SESSION advisory lock (999,521) as a readiness barrier, then hold the txn open ~6s.
( docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 >/dev/null 2>&1 <<SQLE
BEGIN;
SELECT pg_advisory_xact_lock(1163218053);
INSERT INTO live_positions(live_strategy_id, closed_at) VALUES ($SID521A, NULL);
SELECT pg_advisory_lock(999, 521);
SELECT pg_sleep(6);
COMMIT;
SELECT pg_advisory_unlock(999, 521);
SQLE
) &
EPID=$!
# Deterministic barrier: wait until E holds the readiness lock — taken only AFTER E holds the
# shared advisory lock + inserted the (uncommitted) position. No timing guess.
HELD=0
for _ in $(seq 1 60); do
  HELD=$(psql_db -tA -c "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=999 AND objid=521 AND granted")
  [ "$HELD" = "1" ] && break
  sleep 0.2
done
[ "$HELD" = "1" ] || { kill "$EPID" 2>/dev/null; die "#521-A setup: session E never reached the readiness barrier"; }
# session W (the walk): blocks on the shared advisory lock until E commits, then its open-position
# check sees the committed position → RAISEs "refused ... OPEN live_positions" (no disable).
W_ERR=$(psql_db -tA -c "SELECT started FROM begin_grandfather_verification(ARRAY[$SID521A]::int[],10,'race521A')" 2>&1)
wait $EPID
echo "$W_ERR" | grep -qiE "OPEN live_positions|gotcha #83|refused" \
  || die "#521-A — walk did NOT refuse on the concurrently-committed position (got: '$W_ERR')"
psql_db >/dev/null <<SQLA || die "#521-A — seat disabled despite a concurrent committed open (ORPHAN)"
DO \$\$
BEGIN
  IF (SELECT is_enabled FROM live_strategies WHERE id=$SID521A) <> true
     OR (SELECT execution_status FROM live_strategies WHERE id=$SID521A) <> 'grandfathered' THEN
    RAISE EXCEPTION '#521-A: seat $SID521A was walked/disabled despite a concurrent committed open position (ORPHAN)';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM live_positions WHERE live_strategy_id=$SID521A AND closed_at IS NULL) THEN
    RAISE EXCEPTION '#521-A: the executor position vanished';
  END IF;
END \$\$;
SQLA
ok "#521-A — executor advisory lock makes the walk REFUSE on the committed position (no orphan)"

# ── #521-B (the walk wins the lock): after the walk disables a seat, the executor's is_enabled
#    read (taken on a fresh snapshot under the advisory lock) sees is_enabled=false — the signal
#    _create_position uses to book the real fill + alert the operator instead of silently landing
#    on a live seat. ──
mint_gf 5211 "$W1"
SID521B=$(psql_db -tA -c "SELECT id FROM live_strategies WHERE sim_account_id=5211")
psql_db >/dev/null -c "SELECT started FROM begin_grandfather_verification(ARRAY[$SID521B]::int[],10,'race521B')" || die "#521-B — walk failed"
ENABLED_B=$(psql_db -tA -c "SELECT is_enabled FROM live_strategies WHERE id=$SID521B")
[ "$ENABLED_B" = "f" ] || die "#521-B — executor read did not see is_enabled=false after the walk (got: '$ENABLED_B')"
ok "#521-B — after the walk disables a seat, the executor's is_enabled read sees false (books+alerts)"

# ── #521-C (NEGATIVE CONTROL — proves the lock choice is load-bearing): the REJECTED design (a
#    `SELECT ... FOR UPDATE` row-lock WITHOUT the shared advisory lock) ORPHANS. The walk blocks
#    on the row-lock, but under READ COMMITTED its NOT EXISTS(live_positions) subquery is a
#    CROSS-TABLE qual that EvalPlanQual evaluates against the walk's ORIGINAL statement snapshot
#    (EPQ re-checks only the locked target row) — so it MISSES the executor's just-committed
#    position and DISABLES the seat anyway → disabled seat + open position = orphan. This is the
#    exact interleaving the advisory lock (#521-A) fixes; if someone "simplifies" the executor
#    back to a row-lock, THIS test fails (the orphan stops reproducing only with the advisory lock). ──
mint_gf 5212 "$W1"
SID521C=$(psql_db -tA -c "SELECT id FROM live_strategies WHERE sim_account_id=5212")
( docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 >/dev/null 2>&1 <<SQLC
BEGIN;
SELECT is_enabled FROM live_strategies WHERE id=$SID521C FOR UPDATE;   -- row-lock ONLY (no advisory lock)
INSERT INTO live_positions(live_strategy_id, closed_at) VALUES ($SID521C, NULL);
SELECT pg_advisory_lock(999, 522);
SELECT pg_sleep(6);
COMMIT;
SELECT pg_advisory_unlock(999, 522);
SQLC
) &
EPID=$!
HELD=0
for _ in $(seq 1 60); do
  HELD=$(psql_db -tA -c "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=999 AND objid=522 AND granted")
  [ "$HELD" = "1" ] && break
  sleep 0.2
done
[ "$HELD" = "1" ] || { kill "$EPID" 2>/dev/null; die "#521-C setup: session E never reached the readiness barrier"; }
W_OUT_C=$(psql_db -tA -c "SELECT started FROM begin_grandfather_verification(ARRAY[$SID521C]::int[],10,'race521C')")
wait $EPID
# The orphan MUST reproduce under the row-lock-only design: the walk disabled the seat AND the
# executor's position is still open. If this stops being an orphan, the row-lock became
# sufficient (it isn't) or the harness drifted — either way investigate before trusting #521-A.
psql_db >/dev/null <<SQLCV || die "#521-C — row-lock-only did NOT orphan (negative control broke; #521-A may be passing for the wrong reason)"
DO \$\$
BEGIN
  IF (SELECT is_enabled FROM live_strategies WHERE id=$SID521C) <> false
     OR (SELECT execution_status FROM live_strategies WHERE id=$SID521C) <> 'verifying' THEN
    RAISE EXCEPTION '#521-C: expected the row-lock-only design to ORPHAN (seat disabled+verifying), but seat is enabled=% status=%',
      (SELECT is_enabled FROM live_strategies WHERE id=$SID521C),
      (SELECT execution_status FROM live_strategies WHERE id=$SID521C);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM live_positions WHERE live_strategy_id=$SID521C AND closed_at IS NULL) THEN
    RAISE EXCEPTION '#521-C: the executor position vanished';
  END IF;
END \$\$;
SQLCV
[ "$W_OUT_C" = "t" ] || die "#521-C — expected the walk to disable the seat (started=true) under the row-lock-only design (got: '$W_OUT_C')"
ok "#521-C — NEGATIVE CONTROL: the FOR-UPDATE-only design ORPHANS (proves the advisory lock in #521-A is load-bearing)"

# ── #492-1: walk a LIVE+ENABLED grandfathered seat offline (exercises the true is_enabled true->false transition) ──
mint_gf 631 "$W1"
psql_db >/dev/null <<'SQL' || die "#492 — walk live seat offline"
DO $$
DECLARE r record; n int := 0; gid int;
BEGIN
  SELECT id INTO gid FROM live_strategies WHERE sim_account_id=631;
  IF (SELECT is_enabled FROM live_strategies WHERE id=gid) <> true THEN RAISE EXCEPTION 'setup: seat not live+enabled'; END IF;
  FOR r IN SELECT * FROM begin_grandfather_verification(ARRAY[gid], 10, 'walklive') LOOP
    n := n + 1; IF NOT r.started THEN RAISE EXCEPTION 'walk did not start: %', r.reason; END IF;
  END LOOP;
  IF n <> 1 THEN RAISE EXCEPTION 'expected 1 walked row, got %', n; END IF;
  IF (SELECT execution_status FROM live_strategies WHERE id=gid) <> 'verifying'
     OR (SELECT is_enabled FROM live_strategies WHERE id=gid) <> false THEN
    RAISE EXCEPTION 'live+enabled seat not walked offline to verifying';
  END IF;
END $$;
SQL
ok "#492-1 — begin_grandfather_verification walks a LIVE+ENABLED grandfathered seat offline (true->false transition)"

# ── #492-6: begin_grandfather_verification SKIPS a non-grandfathered seat (no error, started=false) ──
psql_db >/dev/null <<'SQL' || die "#492 — forced-verify non-grandfathered skip"
DO $$
DECLARE r record; bid int; started_seen boolean := true;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',632,'bench',false,'pending') RETURNING id INTO bid;
  FOR r IN SELECT * FROM begin_grandfather_verification(ARRAY[bid], 10, 'skip') LOOP
    started_seen := r.started;
    IF r.reason NOT LIKE '%only grandfathered seats are walked%' THEN
      RAISE EXCEPTION 'wrong skip reason: %', r.reason;
    END IF;
  END LOOP;
  IF started_seen THEN RAISE EXCEPTION 'non-grandfathered seat was NOT skipped'; END IF;
  IF (SELECT execution_status FROM live_strategies WHERE id=bid) <> 'pending' THEN
    RAISE EXCEPTION 'non-grandfathered seat was mutated';
  END IF;
END $$;
SQL
ok "#492-6 — begin_grandfather_verification skips a non-grandfathered seat (started=false, no mutation)"

# ── #492-6: begin_grandfather_verification refuses a >cap batch ──
for i in $(seq 1 11); do mint_gf $((640+i)) "$W1"; done
psql_db >/dev/null <<'SQL' || die "#492 — forced-verify cap"
DO $$
DECLARE caught boolean := false; ids int[];
BEGIN
  SELECT array_agg(id) INTO ids FROM live_strategies WHERE sim_account_id BETWEEN 641 AND 651 AND execution_status='grandfathered';
  IF array_length(ids,1) <> 11 THEN RAISE EXCEPTION 'setup: expected 11 grandfathered, got %', array_length(ids,1); END IF;
  BEGIN
    PERFORM * FROM begin_grandfather_verification(ids, 10, 'cap');
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%exceeds cap of 10%' THEN RAISE EXCEPTION 'wrong error (expected cap): %', SQLERRM; END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'forced-verify did NOT refuse a >cap batch'; END IF;
END $$;
SQL
ok "#492-6 — begin_grandfather_verification refuses a batch exceeding the hard cap (10)"

# ── #492-1: fresh INSERT of live+enabled+grandfathered under the REWRITTEN guard is rejected ──
psql_db >/dev/null <<'SQL' || die "#492 — fresh grandfathered INSERT (rewritten guard)"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
     VALUES ('11111111-1111-1111-1111-111111111111',660,'live',true,'grandfathered'); -- no OLD ⇒ not a continuation
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%CONTINUATION%' THEN RAISE EXCEPTION 'wrong error (expected continuation gate): %', SQLERRM; END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'rewritten guard did NOT reject a fresh self-grandfathered INSERT'; END IF;
END $$;
SQL
ok "#492-1 — rewritten guard rejects a fresh live+grandfathered INSERT (continuation requires OLD live+enabled)"

# ── #492-1: ttl_days<=0 is the never-expire escape hatch (even with cutover stamped in the past) ──
mint_gf 661 "$W1"
psql_db >/dev/null <<'SQL' || die "#492 — ttl<=0 never-expire"
UPDATE ft_pipeline_config SET grandfather_cutover_at = now() - interval '500 days', grandfather_ttl_days = 0 WHERE id=true;
DO $$
DECLARE gid int;
BEGIN
  SELECT id INTO gid FROM live_strategies WHERE sim_account_id=661;
  UPDATE live_strategies SET updated_at=now() WHERE id=gid; -- ttl=0 ⇒ never-expire ⇒ continuation passes
  IF (SELECT role FROM live_strategies WHERE id=gid) <> 'live' THEN RAISE EXCEPTION 'ttl=0 never-expire continuation was gated'; END IF;
END $$;
UPDATE ft_pipeline_config SET grandfather_cutover_at = NULL, grandfather_ttl_days = 60 WHERE id=true; -- restore
SQL
ok "#492-1 — grandfather_ttl_days<=0 never-expires (escape hatch), even past the cutover window"

# ── #492-3 (Forge #3): deleting the config row must NOT revive an expired grandfather exemption ──
mint_gf 662 "$W1"
psql_db >/dev/null <<'SQL' || die "#492 — config-missing fail-closed"
UPDATE ft_pipeline_config SET grandfather_cutover_at = now() - interval '90 days', grandfather_ttl_days = 60 WHERE id=true; -- expired
DO $$
DECLARE caught boolean := false; gid int;
BEGIN
  SELECT id INTO gid FROM live_strategies WHERE sim_account_id=662;
  DELETE FROM ft_pipeline_config WHERE id=true;  -- abnormal: config row gone
  BEGIN
    UPDATE live_strategies SET updated_at=now() WHERE id=gid; -- expired exemption + missing config ⇒ must reject
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%EXPIRED%' AND SQLERRM NOT LIKE '%CONTINUATION%' THEN
      RAISE EXCEPTION 'wrong error (expected fail-closed expiry): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'FAIL-OPEN: deleting config revived an expired grandfather exemption'; END IF;
END $$;
-- restore the config row for the remaining tests
INSERT INTO ft_pipeline_config(id,invariant_enforced,grandfather_ttl_days) VALUES (true,true,60)
  ON CONFLICT (id) DO UPDATE SET invariant_enforced=true, grandfather_cutover_at=NULL, grandfather_ttl_days=60;
SQL
ok "#492-3 — a missing config row treats grandfather exemptions as EXPIRED (no fail-open revival)"

# ── #492-5: promote cap boundary — p_max_rows=0 refused ──
psql_db >/dev/null <<'SQL' || die "#492 — promote p_max_rows=0"
DO $$
DECLARE caught boolean := false; anyid int;
BEGIN
  SELECT id INTO anyid FROM live_strategies LIMIT 1;
  BEGIN
    PERFORM * FROM promote_live_strategy(ARRAY[anyid], NULL, 0);
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%p_max_rows must be >= 1%' THEN
      RAISE EXCEPTION 'wrong error (expected p_max_rows>=1): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'promote did NOT refuse p_max_rows=0'; END IF;
END $$;
SQL
ok "#492-5 — promote_live_strategy refuses p_max_rows=0 (cap lower boundary)"

# ── #492-5: promote cap boundary — hard_cap (10) overrides a requested p_max_rows=50 ──
psql_db >/dev/null <<'SQL' || die "#492 — promote hard_cap override"
DO $$
DECLARE i int; ids int[]; caught boolean := false;
BEGIN
  FOR i IN 1..11 LOOP
    INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
      VALUES ('11111111-1111-1111-1111-111111111111', 700+i, 'bench', false, 'pending');
  END LOOP;
  SELECT array_agg(id) INTO ids FROM live_strategies WHERE sim_account_id BETWEEN 701 AND 711;
  IF array_length(ids,1) <> 11 THEN RAISE EXCEPTION 'setup: expected 11 rows, got %', array_length(ids,1); END IF;
  BEGIN
    -- requests 50, but hard_cap=10 makes 11-in-scope exceed the effective cap
    PERFORM * FROM promote_live_strategy(ids, NULL, 50);
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%exceeds cap of 10%' THEN
      RAISE EXCEPTION 'wrong error (expected hard_cap=10 override): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'hard_cap did NOT override p_max_rows=50 (11 rows should exceed cap 10)'; END IF;
END $$;
SQL
ok "#492-5 — promote hard_cap=10 overrides a requested p_max_rows=50 (11 rows in scope refused)"

# ── #492-4: concurrent-promote serialization (2-session race via advisory lock) ──
# Two simultaneous promote calls each hold the same advisory xact lock + pg_sleep(3). Serialized
# by the lock the pair finishes in ~6s; if the lock did NOT serialize them they would overlap and
# finish in ~3s. Threshold >=5s leaves a wide margin against docker-exec jitter while cleanly
# separating serialized (~6s) from parallel (~3s). Also asserts both eligible seats promoted.
psql_db >/dev/null <<'SQL' || die "#492 — concurrent setup"
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
 VALUES ('11111111-1111-1111-1111-111111111111',801,'bench',false,'verifying');
UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE sim_account_id=801;
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
 VALUES ('22222222-2222-2222-2222-222222222222',802,'bench',false,'verifying');
UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE sim_account_id=802;
SQL
RACE_START=$(date +%s)
( docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c \
   "BEGIN; SELECT promote_live_strategy(ARRAY[(SELECT id FROM live_strategies WHERE sim_account_id=801)],NULL,5,'raceA'); SELECT pg_sleep(3); COMMIT;" >/dev/null 2>&1 ) &
P1=$!
( docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c \
   "BEGIN; SELECT promote_live_strategy(ARRAY[(SELECT id FROM live_strategies WHERE sim_account_id=802)],NULL,5,'raceB'); SELECT pg_sleep(3); COMMIT;" >/dev/null 2>&1 ) &
P2=$!
wait $P1; wait $P2
RACE_ELAPSED=$(( $(date +%s) - RACE_START ))
[ "$RACE_ELAPSED" -ge 5 ] || die "#492 — concurrent promotes did NOT serialize (elapsed ${RACE_ELAPSED}s; expected >=5s for two lock-serialized 3s txns, ~3s if parallel)"
PROMOTED=$(docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -d "$DB" -tAc \
  "SELECT count(*) FROM live_strategies WHERE sim_account_id IN (801,802) AND role='live' AND is_enabled=true")
[ "$PROMOTED" = "2" ] || die "#492 — expected both raced seats promoted exactly once (got role=live count=$PROMOTED)"
ok "#492-4 — two concurrent promote_live_strategy calls serialize on the advisory lock (${RACE_ELAPSED}s, parallel would be ~3s) and both seats promote"

# ── #492-5: post-cutover re-run idempotency — hardening migration re-applies clean with flag ON ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$HARD_MIG" >/dev/null 2>&1 || die "#492 — post-cutover re-run of hardening migration failed"
ok "#492-5 — hardening migration re-runs clean post-cutover (invariant_enforced=true)"

# ── #492-3: the winner_id FK orphan pre-check RAISEs LOUDLY (never silently skips) — separate DB ──
# A pre-existing orphan winner_id must BLOCK the migration with a diagnosable message (the
# migration's headline "probe + RAISE, never NOT VALID" guarantee). Proven on a fresh DB seeded
# with an orphan before the hardening migration runs.
ORPHDB=ft492_orphan
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $ORPHDB" >/dev/null || die "#492 — createdb orphan"
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$ORPHDB" -v ON_ERROR_STOP=1 >/dev/null <<'SQL' || die "#492 — orphan schema/seed"
CREATE TABLE winners (id uuid PRIMARY KEY, name varchar, created_at timestamp without time zone NOT NULL DEFAULT now(), status text);
CREATE TABLE live_strategies (id serial PRIMARY KEY, winner_id uuid, sim_account_id integer, role varchar, is_enabled boolean NOT NULL DEFAULT false, updated_at timestamp without time zone DEFAULT now());
CREATE TABLE forward_test_bench (id serial PRIMARY KEY, winner_id uuid, backtest_training_end_date date);
CREATE TABLE live_positions (id serial PRIMARY KEY, live_strategy_id integer, closed_at timestamp without time zone);
INSERT INTO winners(id,name) VALUES ('11111111-1111-1111-1111-111111111111','W1');
-- a valid row AND an ORPHAN row (winner_id has no matching winners.id)
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled) VALUES
 ('11111111-1111-1111-1111-111111111111',101,'bench',false),
 ('99999999-9999-9999-9999-999999999999',102,'bench',false);
SQL
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$ORPHDB" -v ON_ERROR_STOP=1 < "$AUDIT_MIG" >/dev/null 2>&1 || die "#492 — orphan: audit migration"
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$ORPHDB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "#492 — orphan: #485 migration"
ORPH_OUT=$(docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$ORPHDB" -v ON_ERROR_STOP=1 < "$HARD_MIG" 2>&1)
ORPH_RC=$?
[ "$ORPH_RC" -ne 0 ] || die "#492 — orphan pre-check did NOT fail the migration (orphan winner_id was silently allowed)"
echo "$ORPH_OUT" | grep -q "orphan winner_id" || die "#492 — migration failed but NOT with the orphan-winner_id message: $ORPH_OUT"
ok "#492-3 — winner_id FK orphan pre-check RAISEs loudly and BLOCKS the migration (never silent NOT VALID)"

# ════════════════════════════════════════════════════════════════════════════
# #641 — SESSION-aware verification guard: the a-priori verified-tier identity is
# (winner_id, sim_account_id, SESSION window = session_start/session_end/trading_days).
# A nightly re-score that flips best_session has NO winner/sim change, so without #641 the
# #520 pin never fires and the #530 epoch never advances → a verdict earned on the OLD window
# would silently bless a NEW, un-slippage-gated window. Enforcement is ON here (#492-3 restored it).
# Every #492/#520/#530 test ABOVE already passed under the #641 fn (loaded right after #530), so
# they double as guard-drift regression; these add the session axis directly.
#
# IMPORTANT: the "#492-5 post-cutover re-run of HARD_MIG" test above re-applies the #492 p1
# migration, whose CREATE OR REPLACE reverts the guard fn to the bare #492 definition (dropping
# the #520 pins / #530 epoch / #641 session axis). The existing #520/#530 tests run BEFORE that
# re-run so they don't notice; this section runs AFTER it, so re-assert the FULL merged guard fn
# (SESSION_MIG contains #492+#520+#530+#641) before exercising the session axis. Idempotent.
# ════════════════════════════════════════════════════════════════════════════
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$SESSION_MIG" >/dev/null 2>&1 || die "#641 — re-assert session-aware guard fn after the #492-5 HARD_MIG re-run"
psql_db >/dev/null -c "UPDATE ft_pipeline_config SET invariant_enforced=true, grandfather_cutover_at=NULL, grandfather_ttl_days=60 WHERE id=true;" || die "#641 — enforce setup"
W1='11111111-1111-1111-1111-111111111111'

# ── #641-1 (core): execution_verified seat may NOT change session_start while STAYING verified ──
psql_db >/dev/null <<'SQL' || die "#641-1 — verified session_start change"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64100,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  BEGIN
    UPDATE live_strategies SET session_start='10:00:00' WHERE id=rid;  -- session re-point, stays verified
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%session-aware #641%' OR SQLERRM NOT LIKE '%staying execution_verified%' THEN
      RAISE EXCEPTION 'wrong error (expected #641 stay-verified session pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: execution_verified seat re-pointed its session while staying verified'; END IF;
  IF (SELECT session_start FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#641-1: session_start was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#641-1 — execution_verified seat rejects a session_start change while staying verified (verdict is session-specific)"

# ── #641-2 (core): LEAVING grandfathered with a trading_days change is REJECTED ──
mint_gf 64101 "$W1"
psql_db >/dev/null <<'SQL' || die "#641-2 — grandfather-exit session change"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    UPDATE live_strategies SET execution_status='verifying', trading_days='Sun,Mon,Tue,Wed,Thu'
     WHERE sim_account_id=64101;  -- leaves grandfathered AND re-points session
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%session-aware #641%' OR SQLERRM NOT LIKE '%leaving grandfathered%' THEN
      RAISE EXCEPTION 'wrong error (expected #641 grandfather-exit session pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: grandfathered seat left grandfathered with a session re-point'; END IF;
  -- mint_gf leaves trading_days NULL in the fixture, so assert it did NOT take the attempted value
  -- ('Sun,Mon,Tue,Wed,Thu') — IS NOT DISTINCT FROM is NULL-safe (a `<>` here would be NULL→never fire).
  IF (SELECT trading_days FROM live_strategies WHERE sim_account_id=64101) IS NOT DISTINCT FROM 'Sun,Mon,Tue,Wed,Thu'
     OR (SELECT execution_status FROM live_strategies WHERE sim_account_id=64101) <> 'grandfathered' THEN
    RAISE EXCEPTION '#641-2: row was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#641-2 — leaving grandfathered with a trading_days change is rejected (session is identity)"

# ── #641-3 (epoch): a session change while a seat STAYS verifying STAMPS the evidence epoch ──
# OLD=verifying escapes both #520 RAISE branches by design, but the #530-style epoch MUST advance
# so the scorer re-accrues only post-change fills (the session-window inheritance hole).
psql_db >/dev/null <<'SQL' || die "#641-3 — session change stamps the epoch"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64102,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying', t1_count=14, matched_trades=25 WHERE id=rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#641-3: epoch was stamped by a NON-identity write (false positive)';
  END IF;
  UPDATE live_strategies SET session_end='16:30:00' WHERE id=rid;  -- session re-point, stays verifying
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#641-3: epoch was NOT stamped on a session-window change (inheritance hole open)';
  END IF;
END $$;
SQL
ok "#641-3 — a session-window change while verifying stamps execution_evidence_reset_at (re-accrue boundary set)"

# ── #641-4 (gf_continuation broken): a grandfathered+live+enabled seat may NOT re-point its session ──
mint_gf 64103 "$W1"
psql_db >/dev/null <<'SQL' || die "#641-4 — grandfather continuation session re-point"
DO $$
DECLARE caught boolean := false;
BEGIN
  BEGIN
    -- stays grandfathered+live+enabled but changes session_start → not a valid continuation
    UPDATE live_strategies SET session_start='09:00:00' WHERE sim_account_id=64103 AND execution_status='grandfathered';
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%CONTINUATION%' OR SQLERRM NOT LIKE '%UNCHANGED winner_id%' THEN
      RAISE EXCEPTION 'wrong error (expected #641 continuation session pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: grandfathered continuation accepted a session re-point (un-slippage-gated window rides the exemption)'; END IF;
  IF (SELECT session_start FROM live_strategies WHERE sim_account_id=64103) IS NOT NULL THEN
    RAISE EXCEPTION '#641-4: session_start was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#641-4 — grandfathered continuation rejects a session re-point (a-priori identity includes session)"

# ── #641-5 (a-priori, all three cols): session_end AND trading_days each gate a verified seat ──
# Proves v_identity_changed keys on all three session columns (session_start covered by #641-1).
psql_db >/dev/null <<'SQL' || die "#641-5 — session_end / trading_days each gate"
DO $$
DECLARE a int; b int; n_caught int := 0;
BEGIN
  -- session_end change
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64104,'bench',false,'pending') RETURNING id INTO a;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=a;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=a;
  BEGIN
    UPDATE live_strategies SET session_end='15:30:00' WHERE id=a;
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM LIKE '%session-aware #641%' THEN n_caught := n_caught + 1; ELSE RAISE EXCEPTION 'session_end wrong err: %', SQLERRM; END IF;
  END;
  -- trading_days change
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64105,'bench',false,'pending') RETURNING id INTO b;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=b;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=b;
  BEGIN
    UPDATE live_strategies SET trading_days='Mon,Tue,Wed,Thu' WHERE id=b;
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM LIKE '%session-aware #641%' THEN n_caught := n_caught + 1; ELSE RAISE EXCEPTION 'trading_days wrong err: %', SQLERRM; END IF;
  END;
  IF n_caught <> 2 THEN RAISE EXCEPTION '#641-5: expected BOTH session_end and trading_days to gate (got % of 2)', n_caught; END IF;
  -- not partially applied: both rejected writes left their session columns at the pre-update NULL
  IF (SELECT session_end FROM live_strategies WHERE id=a) IS NOT NULL
     OR (SELECT trading_days FROM live_strategies WHERE id=b) IS NOT NULL THEN
    RAISE EXCEPTION '#641-5: a session column was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#641-5 — session_end AND trading_days each independently gate a verified seat (all three session cols in the a-priori identity)"

# ── #641-6 (blessed re-verify allowed + epoch): verified->verifying WITH a session change is ALLOWED and stamps the epoch ──
psql_db >/dev/null <<'SQL' || die "#641-6 — re-verify with session change"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64106,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now(),
         t1_count=9, matched_trades=18 WHERE id=rid;
  -- drop OUT of verified AND re-point session in the same write => allowed (re-verify) + epoch stamped
  UPDATE live_strategies SET execution_status='verifying', session_start='08:00:00', session_end='17:00:00' WHERE id=rid;
  IF (SELECT execution_status FROM live_strategies WHERE id=rid) <> 'verifying'
     OR (SELECT session_start FROM live_strategies WHERE id=rid) <> '08:00:00' THEN
    RAISE EXCEPTION '#641-6: blessed re-verify (verified->verifying + session change) was wrongly gated';
  END IF;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#641-6: re-verify did NOT stamp the epoch (would re-accrue the new window on old fills)';
  END IF;
END $$;
SQL
ok "#641-6 — execution_verified -> verifying WITH a session change is allowed AND stamps the epoch (fresh re-verify)"

# ── #641-7 (flag OFF): the session pin is a PURE PASS-THROUGH, but the epoch is flag-INDEPENDENT ──
psql_db >/dev/null <<'SQL' || die "#641-7 — flag-off pass-through + flag-independent epoch"
UPDATE ft_pipeline_config SET invariant_enforced=false WHERE id=true;
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64107,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  -- flag OFF: the stay-verified session re-point (rejected under enforcement) MUST be allowed...
  UPDATE live_strategies SET session_start='11:00:00' WHERE id=rid;
  IF (SELECT session_start FROM live_strategies WHERE id=rid) <> '11:00:00' THEN
    RAISE EXCEPTION '#641-7: flag-off pass-through failed (session change not applied)';
  END IF;
  -- ...AND the epoch must still be stamped (flag-independent, scorer runs regardless of the flag)
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NULL THEN
    RAISE EXCEPTION '#641-7: epoch was NOT stamped with the flag off (scorer would mis-accrue pre-cutover)';
  END IF;
END $$;
UPDATE ft_pipeline_config SET invariant_enforced=true WHERE id=true;  -- restore enforcement
SQL
ok "#641-7 — flag OFF => session pin is a pure pass-through (no live behavior change) but the epoch still stamps (flag-independent)"

# ── #641-8 (no false positive): a session-UNCHANGED scorer write does NOT stamp the epoch / is NOT gated ──
psql_db >/dev/null <<'SQL' || die "#641-8 — session-unchanged write not gated"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status)
   VALUES ('11111111-1111-1111-1111-111111111111',64108,'bench',false,'pending') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying', t1_count=12, matched_trades=20 WHERE id=rid;
  -- routine scorer write: counts/status advance, winner+sim+session ALL unchanged => no epoch, no gate
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now(),
         t1_count=13, matched_trades=22 WHERE id=rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#641-8: epoch was stamped by a session-unchanged scorer write (false positive)';
  END IF;
  IF (SELECT execution_status FROM live_strategies WHERE id=rid) <> 'execution_verified' THEN
    RAISE EXCEPTION '#641-8: a session-unchanged verified write was wrongly gated';
  END IF;
END $$;
SQL
ok "#641-8 — a session-UNCHANGED scorer write does not stamp the epoch and is not gated (no false positive)"

# ── #641-9 (NULL-safety witness): a NULL->non-NULL session_start change on a verified seat is REJECTED ──
# Every prod seat has session_start NULL today, so the FIRST real re-point is NULL->value. A naive
# `<>` (NULL <> value = NULL/false) would MISS it; IS DISTINCT FROM catches it. This is the witness.
psql_db >/dev/null <<'SQL' || die "#641-9 — NULL->non-NULL session_start"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,session_start)
   VALUES ('11111111-1111-1111-1111-111111111111',64109,'bench',false,'pending',NULL) RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  BEGIN
    UPDATE live_strategies SET session_start='09:30:00' WHERE id=rid;  -- NULL->value, stays verified
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%session-aware #641%' THEN
      RAISE EXCEPTION 'wrong error (expected #641 NULL->value session pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: NULL->non-NULL session_start re-point slipped past the pin (IS DISTINCT FROM regression?)'; END IF;
  IF (SELECT session_start FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#641-9: session_start was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#641-9 — NULL->non-NULL session_start change on a verified seat is rejected (IS DISTINCT FROM NULL-safety witness)"

# ── #641-10 (value->NULL session CLEAR): clearing a verified seat's session is REJECTED ──
# The symmetric direction of #641-9 — locks the IS DISTINCT FROM symmetry. A value->NULL change is
# an identity change too: a verdict earned on a specific window must not survive reverting the seat
# to the default/24-5 window silently. A naive `<>` would miss value->NULL (value <> NULL = NULL/false).
psql_db >/dev/null <<'SQL' || die "#641-10 — value->NULL session clear"
DO $$
DECLARE caught boolean := false; rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,session_start)
   VALUES ('11111111-1111-1111-1111-111111111111',64110,'bench',false,'pending','09:30:00') RETURNING id INTO rid;
  UPDATE live_strategies SET execution_status='verifying' WHERE id=rid;
  UPDATE live_strategies SET execution_status='execution_verified', execution_verified_at=now() WHERE id=rid;
  BEGIN
    UPDATE live_strategies SET session_start=NULL WHERE id=rid;  -- value->NULL clear, stays verified
  EXCEPTION WHEN OTHERS THEN
    caught := true;
    IF SQLERRM NOT LIKE '%session-aware #641%' THEN
      RAISE EXCEPTION 'wrong error (expected #641 value->NULL session pin): %', SQLERRM;
    END IF;
  END;
  IF NOT caught THEN RAISE EXCEPTION 'LEAK: value->NULL session clear slipped past the pin (IS DISTINCT FROM symmetry broken?)'; END IF;
  IF (SELECT session_start FROM live_strategies WHERE id=rid) IS DISTINCT FROM '09:30:00'::time THEN
    RAISE EXCEPTION '#641-10: session_start was mutated despite rejection';
  END IF;
END $$;
SQL
ok "#641-10 — value->NULL session clear on a verified seat is rejected (IS DISTINCT FROM symmetry witness)"

# ── #641-11 (INSERT-path): a fresh row carrying a non-default session is NOT gated and NOT epoch-stamped ──
# v_identity_changed is UPDATE-only (OLD is NULL on INSERT), so a brand-new bench seat may carry any
# session window — it is a new candidate, not a re-point of an existing verdict. Correct by design;
# this witnesses that the guard does not over-fire on the INSERT path.
psql_db >/dev/null <<'SQL' || die "#641-11 — INSERT-path non-default session"
DO $$
DECLARE rid int;
BEGIN
  INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,session_start,session_end,trading_days)
   VALUES ('11111111-1111-1111-1111-111111111111',64111,'bench',false,'pending','08:00:00','17:00:00','Sun,Mon,Tue,Wed,Thu') RETURNING id INTO rid;
  IF (SELECT execution_evidence_reset_at FROM live_strategies WHERE id=rid) IS NOT NULL THEN
    RAISE EXCEPTION '#641-11: a fresh INSERT with a non-default session wrongly stamped the epoch';
  END IF;
  IF (SELECT session_start FROM live_strategies WHERE id=rid) <> '08:00:00'
     OR (SELECT trading_days FROM live_strategies WHERE id=rid) <> 'Sun,Mon,Tue,Wed,Thu' THEN
    RAISE EXCEPTION '#641-11: a fresh INSERT with a non-default session was gated/mutated';
  END IF;
END $$;
SQL
ok "#641-11 — a fresh INSERT carrying a non-default session is not gated and not epoch-stamped (new candidate, not a re-point)"

echo "═══ ALL $PASS CHECKS PASSED ═══"
