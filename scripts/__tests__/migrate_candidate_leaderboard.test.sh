#!/usr/bin/env bash
# scripts/__tests__/migrate_candidate_leaderboard.test.sh
#
# Verifies the #771 candidate_leaderboard migration on an EPHEMERAL postgres:16
# Docker container. The harness builds a minimal faithful schema, loads the migration twice,
# and exercises AC1-AC6 without ever connecting to the production dora database.
#
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_candidate_leaderboard.test.sh
# or against a different image/migration path via the MIG / IMAGE env vars.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-23_candidate_leaderboard.sql}"
CONTAINER="${CONTAINER:-candidate771_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-candidate771test}"
DB=candidate771

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #771 candidate_leaderboard migration test (ephemeral $IMAGE) ═══"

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
CREATE TABLE runs (
  id uuid PRIMARY KEY,
  profit_factor double precision,
  max_drawdown double precision
);
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  name varchar,
  status text,
  run_id uuid,
  winner_mode varchar,
  strategy_type_id integer,
  instrument_id varchar,
  best_session varchar,
  session_verdict_kind varchar CHECK (
    session_verdict_kind IS NULL OR session_verdict_kind IN
      ('discovered','baseline','sentinel','fdr_rejected')
  ),
  session_grid_version integer,
  session_oos_pvalue double precision,
  oos_trade_count integer,
  trades_per_tradeable_day double precision
);
CREATE TABLE winner_firm_scores (
  winner_id uuid NOT NULL,
  firm varchar NOT NULL,
  news_safe boolean,
  news_pct_pnl double precision,
  contract_compatible boolean,
  eval_score double precision,
  pa_score double precision
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid NOT NULL,
  sim_account_id integer NOT NULL,
  execution_status varchar NOT NULL CHECK (
    execution_status IN ('pending','verifying','execution_verified','exec_failed','quarantined','grandfathered')
  ),
  execution_verified_at timestamp without time zone,
  is_enabled boolean,
  role varchar NOT NULL
);
CREATE TABLE forward_test_bench (
  id serial PRIMARY KEY,
  winner_id uuid NOT NULL,
  enrolled_at timestamp without time zone NOT NULL,
  graduated_eval_at timestamp without time zone,
  graduated_pa_at timestamp without time zone,
  forward_score_eval numeric,
  forward_score_pa numeric,
  sim_trade_count integer NOT NULL,
  status varchar,
  retire_reason text
);

INSERT INTO runs(id, profit_factor, max_drawdown) VALUES
 ('aaaaaaaa-0000-0000-0000-000000000001', 2.50, 1000),
 ('aaaaaaaa-0000-0000-0000-000000000002', 1.80, 1200),
 ('aaaaaaaa-0000-0000-0000-000000000003', 2.10, 900),
 ('aaaaaaaa-0000-0000-0000-000000000004', 1.60, 1100),
 ('aaaaaaaa-0000-0000-0000-000000000005', 1.40, 1300),
 ('aaaaaaaa-0000-0000-0000-000000000006', 1.90, 950),
 ('aaaaaaaa-0000-0000-0000-000000000007', 3.00, 800),
 ('aaaaaaaa-0000-0000-0000-000000000008', 1.20, 1600),
 ('aaaaaaaa-0000-0000-0000-000000000009', 2.20, 700),
 ('aaaaaaaa-0000-0000-0000-000000000010', 1.70, 1250),
 ('aaaaaaaa-0000-0000-0000-000000000011', 2.40, 850);

INSERT INTO winners (
  id, name, status, run_id, winner_mode, strategy_type_id, instrument_id,
  best_session, session_verdict_kind, session_grid_version, session_oos_pvalue,
  oos_trade_count, trades_per_tradeable_day
) VALUES
 ('11111111-1111-1111-1111-111111111111', 'category top scorer', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000001', 'eval', 10, 'ES.v.0',
  'RTH', 'discovered', 3, 0.010, 40, 1.25),
 ('22222222-2222-2222-2222-222222222222', 'category lower candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000002', 'eval', 10, 'ES.v.0',
  'RTH', 'discovered', 3, 0.020, 35, 1.10),
 ('33333333-3333-3333-3333-333333333333', 'fanout candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000003', 'pa', 11, 'NQ.v.0',
  'RTH', 'discovered', 3, 0.030, 50, 1.50),
 ('44444444-4444-4444-4444-444444444444', 'stale session candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000004', 'eval', 12, 'YM.v.0',
  'RTH', 'discovered', 2, 0.040, 25, 1.05),
 ('55555555-5555-5555-5555-555555555555', 'never deployed candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000005', 'eval', 13, 'RTY.v.0',
  NULL, NULL, NULL, NULL, NULL, NULL),
 ('66666666-6666-6666-6666-666666666666', 'null news candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000006', 'pa', 14, 'CL.v.0',
  'RTH', 'discovered', 3, 0.050, 32, 1.20),
 ('77777777-7777-7777-7777-777777777777', 'disqualified candidate', 'disqualified',
  'aaaaaaaa-0000-0000-0000-000000000007', 'eval', 15, 'GC.v.0',
  'RTH', 'discovered', 3, 0.060, 20, 1.30),
 ('88888888-8888-8888-8888-888888888888', 'failed gates candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000008', 'eval', 16, 'MGC.v.0',
  'RTH', 'fdr_rejected', 3, 0.070, 18, 0.75),
 ('99999999-9999-9999-9999-999999999999', 'graduated forward candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000009', 'pa', 17, 'SI.v.0',
  'RTH', 'discovered', 3, 0.080, 45, 1.40),
 ('aaaaaaaa-1111-1111-1111-111111111111', 'execution pending candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000010', 'eval', 18, 'HG.v.0',
  'RTH', 'discovered', 3, 0.090, 28, 1.15),
 ('bbbbbbbb-2222-2222-2222-222222222222', 'active bench tie-break candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000011', 'pa', 19, 'PL.v.0',
  'RTH', 'discovered', 3, 0.100, 36, 1.35);

INSERT INTO winner_firm_scores (
  winner_id, firm, news_safe, news_pct_pnl, contract_compatible, eval_score, pa_score
) VALUES
 ('11111111-1111-1111-1111-111111111111', 'apex', true, 0.01, true, 99, 100),
 ('22222222-2222-2222-2222-222222222222', 'apex', true, 0.02, true, 50, 80),
 ('33333333-3333-3333-3333-333333333333', 'apex', true, 0.03, true, 70, 700),
 ('44444444-4444-4444-4444-444444444444', 'apex', true, 0.04, true, 65, 90),
 ('55555555-5555-5555-5555-555555555555', 'apex', true, NULL, true, 40, 60),
 ('66666666-6666-6666-6666-666666666666', 'apex', NULL, NULL, true, 55, 600),
 ('77777777-7777-7777-7777-777777777777', 'apex', true, 0.01, true, 100, 1000),
 ('88888888-8888-8888-8888-888888888888', 'apex', false, 0.55, false, 35, 50),
 ('99999999-9999-9999-9999-999999999999', 'apex', true, 0.02, NULL, 75, 800),
 ('aaaaaaaa-1111-1111-1111-111111111111', 'apex', true, 0.03, true, 58, 95),
 ('bbbbbbbb-2222-2222-2222-222222222222', 'apex', true, 0.04, true, 82, 850);

INSERT INTO live_strategies(id, winner_id, sim_account_id, execution_status, execution_verified_at, is_enabled, role) VALUES
 (1, '33333333-3333-3333-3333-333333333333', 301, 'pending', NULL, false, 'bench'),
 (2, '33333333-3333-3333-3333-333333333333', 302, 'exec_failed', NULL, false, 'bench'),
 (3, '33333333-3333-3333-3333-333333333333', 303, 'execution_verified', '2026-06-20 10:00:00', true, 'live'),
 (4, '88888888-8888-8888-8888-888888888888', 401, 'exec_failed', NULL, false, 'bench'),
 (5, '88888888-8888-8888-8888-888888888888', 402, 'quarantined', NULL, false, 'bench'),
 (6, 'aaaaaaaa-1111-1111-1111-111111111111', 501, 'pending', NULL, false, 'bench'),
 (7, 'aaaaaaaa-1111-1111-1111-111111111111', 502, 'verifying', NULL, false, 'bench');
SELECT setval(pg_get_serial_sequence('live_strategies','id'), 100);

INSERT INTO forward_test_bench(
  winner_id, enrolled_at, graduated_eval_at, graduated_pa_at,
  forward_score_eval, forward_score_pa, sim_trade_count, status, retire_reason
) VALUES
 ('33333333-3333-3333-3333-333333333333', '2026-06-10 00:00:00', NULL, NULL, 12.5, 100.5, 18, 'testing', NULL),
 ('33333333-3333-3333-3333-333333333333', '2026-06-20 00:00:00', '2026-06-21 00:00:00', NULL, 99.9, 999.9, 99, 'retired', 'clone retired'),
 ('99999999-9999-9999-9999-999999999999', '2026-06-15 00:00:00', '2026-06-18 00:00:00', NULL, 88.8, 888.8, 64, 'graduated', NULL),
 ('bbbbbbbb-2222-2222-2222-222222222222', '2026-06-12 00:00:00', NULL, NULL, 44.4, 444.4, 31, 'testing', NULL),
 ('bbbbbbbb-2222-2222-2222-222222222222', '2026-06-22 00:00:00', NULL, NULL, 11.1, 111.1, 7, 'failed', 'failed shadow row');
SELECT setval(pg_get_serial_sequence('forward_test_bench','id'), 100);
SQL
ok "minimal schema + seed loaded (11 winners, 11 firm scores, 7 live rows, 5 bench rows)"

# ── AC1: migration applies cleanly, including its structural self-verify ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "AC1 — migration did not run clean"
ok "AC1 — migration applied cleanly on the fixture (self-verify passed)"

# ── AC1: idempotency ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "AC1 — second migration run failed"
ok "AC1 — migration applies a second time cleanly (idempotent)"

# ── AC2: lower-scored same-category discovered winner is still surfaced ──
psql_db >/dev/null <<'SQL' || die "AC2 — lower-scored candidate hidden"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM candidate_leaderboard
     WHERE winner_id = '22222222-2222-2222-2222-222222222222'
       AND firm = 'apex'
       AND strategy_type_id = 10
       AND instrument_id = 'ES.v.0'
       AND eval_score = 50
       AND gate_session = 'passed'
  ) THEN
    RAISE EXCEPTION 'lower-scored discovered winner from same category is missing or not passed';
  END IF;
END $$;
SQL
ok "AC2 — lower-scored discovered winner in same category appears with gate_session=passed"

# ── AC3: anti-fan-out, including live seat aggregation ──
psql_db >/dev/null <<'SQL' || die "AC3 — anti-fan-out"
DO $$
DECLARE
  n integer;
  seats integer;
  total_view integer;
  total_base integer;
BEGIN
  SELECT count(*), max(live_seat_count) INTO n, seats
    FROM candidate_leaderboard
   WHERE winner_id = '33333333-3333-3333-3333-333333333333'
     AND firm = 'apex';
  IF n <> 1 THEN
    RAISE EXCEPTION 'fanout candidate expected exactly 1 view row, got %', n;
  END IF;
  IF seats <> 3 THEN
    RAISE EXCEPTION 'fanout candidate expected live_seat_count=3, got %', seats;
  END IF;

  SELECT count(*) INTO total_view FROM candidate_leaderboard;
  SELECT count(*) INTO total_base
    FROM winner_firm_scores wfs
    JOIN winners w ON w.id = wfs.winner_id
    JOIN runs r ON r.id = w.run_id
   WHERE w.status != 'disqualified';
  IF total_view <> total_base THEN
    RAISE EXCEPTION 'view row count % did not match base winner_firm_scores count %', total_view, total_base;
  END IF;
END $$;
SQL
ok "AC3 — no live/forward-test fan-out (fanout candidate=1 row, live_seat_count=3, total count matches base)"

# ── AC4: stale/current session-grid semantics ──
psql_db >/dev/null <<'SQL' || die "AC4 — stale/current session"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id = '44444444-4444-4444-4444-444444444444'
       AND stale_session IS TRUE
       AND gate_session = 'pending'
  ) THEN
    RAISE EXCEPTION 'grid_version=2 discovered candidate should be stale pending';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id = '22222222-2222-2222-2222-222222222222'
       AND stale_session IS FALSE
       AND gate_session = 'passed'
  ) THEN
    RAISE EXCEPTION 'grid_version=3 discovered candidate should be fresh passed';
  END IF;
END $$;
SQL
ok "AC4 — grid_version=2 => stale/pending; grid_version=3 => fresh/passed"

# ── AC5: execution verification subset semantics ──
psql_db >/dev/null <<'SQL' || die "AC5 — execution verification gates"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id = '55555555-5555-5555-5555-555555555555'
       AND gate_execution_verified = 'not_scored'
  ) THEN
    RAISE EXCEPTION 'never-deployed winner should be not_scored for execution verification';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id = '33333333-3333-3333-3333-333333333333'
       AND gate_execution_verified = 'passed'
  ) THEN
    RAISE EXCEPTION 'winner with execution_verified seat should pass execution verification';
  END IF;
END $$;
SQL
ok "AC5 — never-deployed => not_scored; execution_verified seat => passed"

# ── AC6: NULL boolean safety ──
psql_db >/dev/null <<'SQL' || die "AC6 — NULL news_safe handling"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id = '66666666-6666-6666-6666-666666666666'
       AND news_safe IS NULL
       AND gate_news_safe = 'not_scored'
  ) THEN
    RAISE EXCEPTION 'news_safe NULL should map to gate_news_safe=not_scored';
  END IF;
END $$;
SQL
ok "AC6 — news_safe NULL maps to gate_news_safe=not_scored"

# ── Gate coverage: session verdict arms ──
psql_db >/dev/null <<'SQL' || die "gate_session — all arms"
DO $$
DECLARE
  actual text;
BEGIN
  SELECT gate_session INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '55555555-5555-5555-5555-555555555555';
  IF actual IS DISTINCT FROM 'not_scored' THEN
    RAISE EXCEPTION 'NULL session_verdict_kind expected gate_session=not_scored, got %', actual;
  END IF;

  SELECT gate_session INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '22222222-2222-2222-2222-222222222222';
  IF actual IS DISTINCT FROM 'passed' THEN
    RAISE EXCEPTION 'fresh discovered session expected gate_session=passed, got %', actual;
  END IF;

  SELECT gate_session INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '44444444-4444-4444-4444-444444444444';
  IF actual IS DISTINCT FROM 'pending' THEN
    RAISE EXCEPTION 'stale discovered session expected gate_session=pending, got %', actual;
  END IF;

  SELECT gate_session INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '88888888-8888-8888-8888-888888888888';
  IF actual IS DISTINCT FROM 'failed' THEN
    RAISE EXCEPTION 'fdr_rejected session expected gate_session=failed, got %', actual;
  END IF;
END $$;
SQL
ok "gate_session — NULL => not_scored, fresh discovered => passed, stale discovered => pending, fdr_rejected => failed"

# ── Gate coverage: daily activity arms ──
psql_db >/dev/null <<'SQL' || die "gate_daily — all arms"
DO $$
DECLARE
  actual text;
BEGIN
  SELECT gate_daily INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '88888888-8888-8888-8888-888888888888';
  IF actual IS DISTINCT FROM 'failed' THEN
    RAISE EXCEPTION 'trades_per_tradeable_day < 1.0 expected gate_daily=failed, got %', actual;
  END IF;

  SELECT gate_daily INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '22222222-2222-2222-2222-222222222222';
  IF actual IS DISTINCT FROM 'passed' THEN
    RAISE EXCEPTION 'trades_per_tradeable_day >= 1.0 expected gate_daily=passed, got %', actual;
  END IF;

  SELECT gate_daily INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '55555555-5555-5555-5555-555555555555';
  IF actual IS DISTINCT FROM 'not_scored' THEN
    RAISE EXCEPTION 'NULL trades_per_tradeable_day expected gate_daily=not_scored, got %', actual;
  END IF;
END $$;
SQL
ok "gate_daily — <1.0 => failed, >=1.0 => passed, NULL => not_scored"

# ── Gate coverage: forward-test arms ──
psql_db >/dev/null <<'SQL' || die "gate_forward_test — all arms"
DO $$
DECLARE
  actual text;
BEGIN
  SELECT gate_forward_test INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '99999999-9999-9999-9999-999999999999';
  IF actual IS DISTINCT FROM 'passed' THEN
    RAISE EXCEPTION 'graduated bench row expected gate_forward_test=passed, got %', actual;
  END IF;

  SELECT gate_forward_test INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '33333333-3333-3333-3333-333333333333';
  IF actual IS DISTINCT FROM 'pending' THEN
    RAISE EXCEPTION 'non-graduated bench row expected gate_forward_test=pending, got %', actual;
  END IF;

  SELECT gate_forward_test INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '22222222-2222-2222-2222-222222222222';
  IF actual IS DISTINCT FROM 'not_scored' THEN
    RAISE EXCEPTION 'missing bench row expected gate_forward_test=not_scored, got %', actual;
  END IF;
END $$;
SQL
ok "gate_forward_test — graduated => passed, active non-graduated => pending, no bench row => not_scored"

# ── Gate coverage: contract compatibility arms ──
psql_db >/dev/null <<'SQL' || die "gate_contract_compatible — all arms"
DO $$
DECLARE
  actual text;
BEGIN
  SELECT gate_contract_compatible INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '22222222-2222-2222-2222-222222222222';
  IF actual IS DISTINCT FROM 'passed' THEN
    RAISE EXCEPTION 'contract_compatible true expected gate_contract_compatible=passed, got %', actual;
  END IF;

  SELECT gate_contract_compatible INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '88888888-8888-8888-8888-888888888888';
  IF actual IS DISTINCT FROM 'failed' THEN
    RAISE EXCEPTION 'contract_compatible false expected gate_contract_compatible=failed, got %', actual;
  END IF;

  SELECT gate_contract_compatible INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '99999999-9999-9999-9999-999999999999';
  IF actual IS DISTINCT FROM 'not_scored' THEN
    RAISE EXCEPTION 'contract_compatible NULL expected gate_contract_compatible=not_scored, got %', actual;
  END IF;
END $$;
SQL
ok "gate_contract_compatible — true => passed, false => failed, NULL => not_scored"

# ── Gate coverage: news safety arms ──
psql_db >/dev/null <<'SQL' || die "gate_news_safe — all arms"
DO $$
DECLARE
  actual text;
BEGIN
  SELECT gate_news_safe INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '22222222-2222-2222-2222-222222222222';
  IF actual IS DISTINCT FROM 'passed' THEN
    RAISE EXCEPTION 'news_safe true expected gate_news_safe=passed, got %', actual;
  END IF;

  SELECT gate_news_safe INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '88888888-8888-8888-8888-888888888888';
  IF actual IS DISTINCT FROM 'failed' THEN
    RAISE EXCEPTION 'news_safe false expected gate_news_safe=failed, got %', actual;
  END IF;

  SELECT gate_news_safe INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '66666666-6666-6666-6666-666666666666';
  IF actual IS DISTINCT FROM 'not_scored' THEN
    RAISE EXCEPTION 'news_safe NULL expected gate_news_safe=not_scored, got %', actual;
  END IF;
END $$;
SQL
ok "gate_news_safe — true => passed, false => failed, NULL => not_scored"

# ── Gate coverage: execution verification arms ──
psql_db >/dev/null <<'SQL' || die "gate_execution_verified — all arms"
DO $$
DECLARE
  actual text;
BEGIN
  SELECT gate_execution_verified INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '33333333-3333-3333-3333-333333333333';
  IF actual IS DISTINCT FROM 'passed' THEN
    RAISE EXCEPTION 'execution_verified seat expected gate_execution_verified=passed, got %', actual;
  END IF;

  SELECT gate_execution_verified INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '88888888-8888-8888-8888-888888888888';
  IF actual IS DISTINCT FROM 'failed' THEN
    RAISE EXCEPTION 'all failed/quarantined seats expected gate_execution_verified=failed, got %', actual;
  END IF;

  SELECT gate_execution_verified INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = 'aaaaaaaa-1111-1111-1111-111111111111';
  IF actual IS DISTINCT FROM 'pending' THEN
    RAISE EXCEPTION 'all pending/verifying seats expected gate_execution_verified=pending, got %', actual;
  END IF;

  SELECT gate_execution_verified INTO actual
    FROM candidate_leaderboard
   WHERE winner_id = '55555555-5555-5555-5555-555555555555';
  IF actual IS DISTINCT FROM 'not_scored' THEN
    RAISE EXCEPTION 'no live seats expected gate_execution_verified=not_scored, got %', actual;
  END IF;
END $$;
SQL
ok "gate_execution_verified — verified => passed, failed/quarantined => failed, pending/verifying => pending, no seats => not_scored"

# ── FIX 1: selected_ftb prefers active bench row over newer failed row ──
psql_db >/dev/null <<'SQL' || die "selected_ftb — active row beats newer failed row"
DO $$
DECLARE
  actual_status text;
  actual_gate text;
  actual_score numeric;
  actual_trades integer;
BEGIN
  SELECT ft_status, gate_forward_test, ft_forward_score_eval, ft_sim_trade_count
    INTO actual_status, actual_gate, actual_score, actual_trades
    FROM candidate_leaderboard
   WHERE winner_id = 'bbbbbbbb-2222-2222-2222-222222222222';

  IF actual_status IS DISTINCT FROM 'testing' THEN
    RAISE EXCEPTION 'active bench tie-break expected ft_status=testing, got %', actual_status;
  END IF;
  IF actual_gate IS DISTINCT FROM 'pending' THEN
    RAISE EXCEPTION 'active non-graduated bench row expected gate_forward_test=pending, got %', actual_gate;
  END IF;
  IF actual_score IS DISTINCT FROM 44.4 THEN
    RAISE EXCEPTION 'active bench tie-break expected ft_forward_score_eval=44.4, got %', actual_score;
  END IF;
  IF actual_trades IS DISTINCT FROM 31 THEN
    RAISE EXCEPTION 'active bench tie-break expected ft_sim_trade_count=31, got %', actual_trades;
  END IF;
END $$;
SQL
ok "selected_ftb — active bench row beats newer failed row and drives gate_forward_test"

echo "═══ ALL $PASS CHECKS PASSED ═══"
