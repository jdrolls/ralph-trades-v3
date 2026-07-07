#!/usr/bin/env bash
# Verifies issue #941: candidate_leaderboard emits Apex-native candidates without
# winner_firm_scores rows and uses winners.fresh_* as the Apex freshness source.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-07-07_apex_native_candidate_leaderboard.sql}"
CONTAINER="${CONTAINER:-candidate941_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-candidate941test}"
DB=candidate941
PASS=0

psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok() { echo "  ✓ $*"; PASS=$((PASS+1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ #941 Apex-native candidate_leaderboard migration test ($IMAGE) ═══"
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE runs (
  id uuid PRIMARY KEY,
  profit_factor double precision,
  max_drawdown double precision,
  optimization_score double precision
);
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  name varchar,
  status text,
  run_id uuid,
  winner_mode varchar,
  strategy_type_id varchar,
  instrument_id varchar,
  apex_potential_score double precision,
  apex_pass_rate real,
  apex_avg_days real,
  fresh_score_at timestamp without time zone,
  fresh_data_end timestamp without time zone,
  best_session varchar,
  session_verdict_kind varchar,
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
  pa_score double precision,
  account_size integer,
  eval_pass_rate double precision,
  pa_survival_rate double precision,
  eval_avg_days double precision,
  pa_avg_cycles double precision,
  scored_at timestamp without time zone,
  data_end_timestamp timestamp without time zone
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid NOT NULL,
  sim_account_id integer NOT NULL,
  execution_status varchar NOT NULL,
  is_enabled boolean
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
  status varchar
);
CREATE FUNCTION current_session_grid_version() RETURNS integer LANGUAGE sql IMMUTABLE AS $$ SELECT 3 $$;

INSERT INTO runs(id, profit_factor, max_drawdown, optimization_score) VALUES
 ('aaaaaaaa-0000-0000-0000-000000000001', 2.10, 900, 96.0),
 ('aaaaaaaa-0000-0000-0000-000000000002', 1.70, 1200, 84.0),
 ('aaaaaaaa-0000-0000-0000-000000000003', 1.20, 1800, 76.0),
 ('aaaaaaaa-0000-0000-0000-000000000004', 2.80, 700, -1.0);

INSERT INTO winners(
  id, name, status, run_id, winner_mode, strategy_type_id, instrument_id,
  apex_potential_score, apex_pass_rate, apex_avg_days, fresh_score_at, fresh_data_end,
  best_session, session_verdict_kind, session_grid_version, session_oos_pvalue,
  oos_trade_count, trades_per_tradeable_day
) VALUES
 ('11111111-1111-1111-1111-111111111111', 'Apex Native Fresh', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000001', 'eval', 'orb', 'ES.v.0',
  97.5, 0.91, 4.2, '2026-07-06 12:00:00', '2026-07-05 00:00:00',
  'RTH', 'discovered', 3, 0.001, 88, 2.5),
 ('22222222-2222-2222-2222-222222222222', 'Apex Native Stale', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000002', 'eval', 'trend', 'NQ.v.0',
  88.0, 0.82, 5.5, '2026-04-10 12:00:00', '2026-04-09 00:00:00',
  'RTH', 'discovered', 3, 0.002, 75, 1.7),
 ('33333333-3333-3333-3333-333333333333', 'Bulenox External', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000003', 'eval', 'mr', 'YM.v.0',
  77.0, 0.70, 7.0, '2026-07-04 10:00:00', '2026-07-03 00:00:00',
  'RTH', 'discovered', 3, 0.003, 66, 1.3),
 ('44444444-4444-4444-4444-444444444444', 'Apex Negative Score', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000004', 'eval', 'bb_squeeze', 'RTY.v.0',
  -5.0, 0.10, 20.0, '2026-07-06 12:00:00', '2026-07-05 00:00:00',
  'RTH', 'discovered', 3, 0.004, 44, 1.2);

INSERT INTO winner_firm_scores(
  winner_id, firm, news_safe, news_pct_pnl, contract_compatible, eval_score, pa_score,
  account_size, eval_pass_rate, pa_survival_rate, eval_avg_days, pa_avg_cycles,
  scored_at, data_end_timestamp
) VALUES
 ('33333333-3333-3333-3333-333333333333', 'bulenox', true, 0.01, true, 76, 42,
  50000, 0.76, 0.20, 6.1, 1.2, '2026-07-04 11:00:00', '2026-07-03 00:00:00');
SQL
ok "minimal schema seeded with zero winner_firm_scores rows for apex"

docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "migration run"
ok "migration applied cleanly"

docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 || die "second migration run"
ok "migration is idempotent"

psql_db >/dev/null <<'SQL' || die "apex rows/freshness"
DO $$
DECLARE
  apex_wfs_count integer;
  apex_candidate_count integer;
  fresh_data_end timestamp;
  fresh_scored_at timestamp;
BEGIN
  SELECT COUNT(*) INTO apex_wfs_count FROM winner_firm_scores WHERE firm='apex';
  IF apex_wfs_count <> 0 THEN
    RAISE EXCEPTION 'fixture expected zero apex winner_firm_scores rows, got %', apex_wfs_count;
  END IF;

  SELECT COUNT(*) INTO apex_candidate_count
    FROM candidate_leaderboard
   WHERE firm='apex' AND winner_mode='eval' AND account_size=50000;
  IF apex_candidate_count <> 2 THEN
    RAISE EXCEPTION 'expected two positive-score Apex-native eval candidates, got %', apex_candidate_count;
  END IF;

  SELECT data_end_timestamp, scored_at INTO fresh_data_end, fresh_scored_at
    FROM candidate_leaderboard
   WHERE winner_id='11111111-1111-1111-1111-111111111111';
  IF fresh_data_end IS DISTINCT FROM '2026-07-05 00:00:00'::timestamp THEN
    RAISE EXCEPTION 'Apex data_end should come from winners.fresh_data_end, got %', fresh_data_end;
  END IF;
  IF fresh_scored_at IS DISTINCT FROM '2026-07-06 12:00:00'::timestamp THEN
    RAISE EXCEPTION 'Apex scored_at should come from winners.fresh_score_at, got %', fresh_scored_at;
  END IF;
END $$;
SQL
ok "Apex candidates appear without wfs rows and use winners.fresh_* freshness"

psql_db >/dev/null <<'SQL' || die "apex gates"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id='11111111-1111-1111-1111-111111111111'
       AND firm='apex'
       AND gate_session='passed'
       AND gate_daily='passed'
       AND gate_contract_compatible='passed'
       AND gate_news_safe='passed'
       AND eval_score=96.0
       AND eval_pass_rate=0.91
       AND eval_avg_days=4.2
  ) THEN
    RAISE EXCEPTION 'Apex native candidate did not carry score/display fields and passing gates';
  END IF;

  IF EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id='44444444-4444-4444-4444-444444444444'
       AND firm='apex'
  ) THEN
    RAISE EXCEPTION 'non-positive Apex score should not enter candidate_leaderboard';
  END IF;
END $$;
SQL
ok "Apex native row preserves gates and excludes non-positive Apex scores"

psql_db >/dev/null <<'SQL' || die "non-apex preserved"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM candidate_leaderboard
     WHERE winner_id='33333333-3333-3333-3333-333333333333'
       AND firm='bulenox'
       AND data_end_timestamp='2026-07-03 00:00:00'::timestamp
       AND scored_at='2026-07-04 11:00:00'::timestamp
       AND eval_score=76
  ) THEN
    RAISE EXCEPTION 'non-Apex winner_firm_scores-backed row was not preserved';
  END IF;
END $$;
SQL
ok "non-Apex rows still use winner_firm_scores scoring/freshness"

echo "═══ ALL $PASS CHECKS PASSED ═══"
