#!/usr/bin/env bash
# scripts/__tests__/migrate_2026-08-07_1486_candidate_leaderboard_edge_status.test.sh
#
# Verifies the #1486 candidate_leaderboard migration on an EPHEMERAL postgres:16
# Docker container. Never connects to the production ralph database.
#
# The test is DIFFERENTIAL by construction: it first applies the migration this one
# supersedes (#1460 sl_floor), snapshots that view's column set and row set, then applies
# #1486 and asserts exactly what changed:
#   AC1  migration applies cleanly (its own self-verify passes) and is idempotent
#   AC2  view exposes `edge_status`
#   AC3  edge_rejected / edge_rejected_final rows absent from the default SELECT,
#        on BOTH the non-apex and the apex branch
#   AC4  discovered + edge_validated rows survive with their verdict passed through
#   AC5  DIFFERENTIAL — the new column set is exactly the old set plus edge_status
#        (no column-not-found regression for the dashboard / FindStrategy read path)
#   AC6  DIFFERENTIAL — the only rows the change removed are the rejected ones
#   AC7  the #1460 sub-floor and disqualified exclusions still hold (no silently
#        dropped protection)
#
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_2026-08-07_1486_candidate_leaderboard_edge_status.test.sh

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-08-07_1486_candidate_leaderboard_edge_status.sql}"
PRIOR_MIG="${PRIOR_MIG:-$REPO_ROOT/scripts/migrate_2026-08-06_candidate_leaderboard_sl_floor.sql}"
CONTAINER="${CONTAINER:-candidate1486_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-candidate1486test}"
DB=candidate1486

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
q()    { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAc "$1"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ]       || die "migration not found: $MIG"
[ -f "$PRIOR_MIG" ] || die "prior migration not found: $PRIOR_MIG"

echo "═══ #1486 candidate_leaderboard edge_status migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful schema + seed ──
# firm is varchar(50) deliberately: that type pin is why the view must be DROP+CREATE
# rather than CREATE OR REPLACE (#1466).
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE runs (
  id uuid PRIMARY KEY,
  profit_factor real,
  max_drawdown real,
  optimization_score double precision
);
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  name varchar,
  status text NOT NULL,
  run_id uuid NOT NULL,
  winner_mode varchar,
  strategy_type_id text,
  instrument_id text,
  best_session varchar,
  session_verdict_kind varchar,
  session_grid_version integer,
  session_oos_pvalue double precision,
  oos_trade_count integer,
  trades_per_tradeable_day double precision,
  sl_floor_status varchar NOT NULL DEFAULT 'unknown'
    CHECK (sl_floor_status IN ('pass','fail','unknown')),
  edge_status varchar NOT NULL DEFAULT 'discovered'
    CONSTRAINT winners_edge_status_chk
    CHECK (edge_status IN ('discovered','edge_validated','edge_rejected','edge_rejected_final')),
  apex_potential_score double precision,
  apex_pass_rate double precision,
  apex_avg_days double precision,
  fresh_score_at timestamp without time zone,
  fresh_data_end timestamp without time zone
);
CREATE TABLE winner_firm_scores (
  winner_id uuid NOT NULL,
  firm varchar(50) NOT NULL,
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
  is_enabled boolean,
  role varchar
);
CREATE TABLE forward_test_bench (
  id serial PRIMARY KEY,
  winner_id uuid NOT NULL,
  enrolled_at timestamp without time zone NOT NULL,
  graduated_eval_at timestamp without time zone,
  graduated_pa_at timestamp without time zone,
  forward_score_eval numeric,
  forward_score_pa numeric,
  sim_trade_count integer,
  status varchar
);
CREATE FUNCTION current_session_grid_version() RETURNS integer
  LANGUAGE sql IMMUTABLE AS $fn$ SELECT 3 $fn$;

INSERT INTO runs(id, profit_factor, max_drawdown, optimization_score) VALUES
 ('aaaaaaaa-0000-0000-0000-000000000001', 2.50, 1000, 90),
 ('aaaaaaaa-0000-0000-0000-000000000002', 1.80, 1200, 85),
 ('aaaaaaaa-0000-0000-0000-000000000003', 2.10,  900, 80),
 ('aaaaaaaa-0000-0000-0000-000000000004', 1.60, 1100, 75),
 ('aaaaaaaa-0000-0000-0000-000000000005', 1.40, 1300, 70),
 ('aaaaaaaa-0000-0000-0000-000000000006', 1.90,  950, 65);

-- w1 discovered           → visible (not yet decided is NOT rejected)
-- w2 edge_validated       → visible
-- w3 edge_rejected        → EXCLUDED by #1486
-- w4 edge_rejected_final  → EXCLUDED by #1486
-- w5 discovered, sub-floor→ EXCLUDED by #1460 (regression guard)
-- w6 discovered, disqualified → EXCLUDED pre-#1486 (regression guard)
INSERT INTO winners (
  id, name, status, run_id, winner_mode, strategy_type_id, instrument_id,
  best_session, session_verdict_kind, session_grid_version, session_oos_pvalue,
  oos_trade_count, trades_per_tradeable_day, sl_floor_status, edge_status,
  apex_potential_score, apex_pass_rate, apex_avg_days, fresh_score_at, fresh_data_end
) VALUES
 ('11111111-1111-1111-1111-111111111111', 'discovered candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000001', 'eval', 'donchian', 'ES.v.0',
  'RTH', 'discovered', 3, 0.010, 40, 1.25, 'pass', 'discovered',
  91, 0.7, 4.0, '2026-08-01 00:00:00', '2026-07-31 00:00:00'),
 ('22222222-2222-2222-2222-222222222222', 'edge validated candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000002', 'pa', 'orb', 'NQ.v.0',
  'RTH', 'discovered', 3, 0.020, 35, 1.10, 'pass', 'edge_validated',
  86, 0.6, 5.0, '2026-08-01 00:00:00', '2026-07-31 00:00:00'),
 ('33333333-3333-3333-3333-333333333333', 'edge rejected candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000003', 'eval', 'stop_breakout', 'CL.v.0',
  'RTH', 'discovered', 3, 0.030, 50, 1.50, 'pass', 'edge_rejected',
  81, 0.5, 6.0, '2026-08-01 00:00:00', '2026-07-31 00:00:00'),
 ('44444444-4444-4444-4444-444444444444', 'edge rejected final candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000004', 'pa', 'trend_mtf', 'GC.v.0',
  'RTH', 'discovered', 3, 0.040, 25, 1.05, 'pass', 'edge_rejected_final',
  76, 0.4, 7.0, '2026-08-01 00:00:00', '2026-07-31 00:00:00'),
 ('55555555-5555-5555-5555-555555555555', 'sub floor candidate', 'validated',
  'aaaaaaaa-0000-0000-0000-000000000005', 'eval', 'donchian', 'YM.v.0',
  'RTH', 'discovered', 3, 0.050, 30, 1.20, 'fail', 'discovered',
  71, 0.3, 8.0, '2026-08-01 00:00:00', '2026-07-31 00:00:00'),
 ('66666666-6666-6666-6666-666666666666', 'disqualified candidate', 'disqualified',
  'aaaaaaaa-0000-0000-0000-000000000006', 'eval', 'orb', 'RTY.v.0',
  'RTH', 'discovered', 3, 0.060, 20, 1.30, 'pass', 'discovered',
  66, 0.2, 9.0, '2026-08-01 00:00:00', '2026-07-31 00:00:00');

-- One non-apex firm row per winner so BOTH view branches carry every fixture winner.
INSERT INTO winner_firm_scores (
  winner_id, firm, news_safe, news_pct_pnl, contract_compatible, eval_score, pa_score,
  account_size, eval_pass_rate, pa_survival_rate, eval_avg_days, pa_avg_cycles,
  scored_at, data_end_timestamp
)
SELECT id, 'bulenox', true, 0.01, true, 88, 89, 50000, 0.9, 0.8, 4.1, 2.6,
       '2026-08-02 00:00:00', '2026-08-01 00:00:00'
  FROM winners;
SQL
ok "minimal schema + seed loaded (6 winners × {bulenox, apex} branches)"

# ── baseline: the migration #1486 supersedes ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$PRIOR_MIG" >/dev/null 2>&1 \
  || die "baseline #1460 migration did not apply on the fixture"
BEFORE_COLS="$(q "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns WHERE table_name='candidate_leaderboard';")"
BEFORE_ROWS="$(q "SELECT string_agg(winner_id || ':' || firm, ',' ORDER BY winner_id, firm) FROM candidate_leaderboard;")"
[ -n "$BEFORE_COLS" ] || die "baseline view produced no columns"
ok "baseline #1460 view captured ($(echo "$BEFORE_ROWS" | tr ',' '\n' | wc -l | tr -d ' ') rows)"

# ── AC1: migration applies cleanly, including its structural + behavioural self-verify ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC1 — migration did not run clean"
ok "AC1 — migration applied cleanly on the fixture (self-verify passed)"

docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC1 — second migration run failed"
ok "AC1 — migration applies a second time cleanly (idempotent)"

# ── AC2: view exposes edge_status ──
[ "$(q "SELECT count(*) FROM information_schema.columns WHERE table_name='candidate_leaderboard' AND column_name='edge_status';")" = "1" ] \
  || die "AC2 — candidate_leaderboard does not expose edge_status"
ok "AC2 — view exposes edge_status"

# ── AC3: rejected verdicts absent from the default SELECT, on BOTH branches ──
[ "$(q "SELECT count(*) FROM candidate_leaderboard WHERE edge_status IN ('edge_rejected','edge_rejected_final');")" = "0" ] \
  || die "AC3 — rejected-verdict rows still visible"
for w in 33333333-3333-3333-3333-333333333333 44444444-4444-4444-4444-444444444444; do
  for f in bulenox apex; do
    [ "$(q "SELECT count(*) FROM candidate_leaderboard WHERE winner_id='$w' AND firm='$f';")" = "0" ] \
      || die "AC3 — rejected winner $w still visible on the $f branch"
  done
done
ok "AC3 — edge_rejected + edge_rejected_final excluded on both the non-apex and apex branches"

# ── AC4: discovered + edge_validated survive, verdict passed through ──
[ "$(q "SELECT count(*) FROM candidate_leaderboard WHERE winner_id='11111111-1111-1111-1111-111111111111' AND edge_status='discovered';")" = "2" ] \
  || die "AC4 — discovered winner missing (or wrong verdict) on one of the branches"
[ "$(q "SELECT count(*) FROM candidate_leaderboard WHERE winner_id='22222222-2222-2222-2222-222222222222' AND edge_status='edge_validated';")" = "2" ] \
  || die "AC4 — edge_validated winner missing (or wrong verdict) on one of the branches"
[ "$(q "SELECT string_agg(DISTINCT edge_status, ',' ORDER BY edge_status) FROM candidate_leaderboard;")" = "discovered,edge_validated" ] \
  || die "AC4 — unexpected edge_status vocabulary in the view"
ok "AC4 — discovered (not-yet-decided) and edge_validated rows survive with their verdict"

# ── AC5 (DIFFERENTIAL): new column set == old column set + edge_status ──
AFTER_COLS="$(q "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns WHERE table_name='candidate_leaderboard';")"
EXPECTED_COLS="$(printf '%s\nedge_status\n' "$(echo "$BEFORE_COLS" | tr ',' '\n')" | grep -v '^$' | sort | paste -sd, -)"
[ "$AFTER_COLS" = "$EXPECTED_COLS" ] \
  || die "AC5 — column set changed beyond adding edge_status.
  before: $BEFORE_COLS
   after: $AFTER_COLS"
ok "AC5 — column set is exactly the #1460 set plus edge_status (no consumer column dropped)"

# ── AC6 (DIFFERENTIAL): the only rows removed are the rejected ones ──
AFTER_ROWS="$(q "SELECT string_agg(winner_id || ':' || firm, ',' ORDER BY winner_id, firm) FROM candidate_leaderboard;")"
REMOVED="$(comm -23 <(echo "$BEFORE_ROWS" | tr ',' '\n' | sort) <(echo "$AFTER_ROWS" | tr ',' '\n' | sort) | paste -sd, -)"
ADDED="$(comm -13 <(echo "$BEFORE_ROWS" | tr ',' '\n' | sort) <(echo "$AFTER_ROWS" | tr ',' '\n' | sort) | paste -sd, -)"
EXPECTED_REMOVED="33333333-3333-3333-3333-333333333333:apex,33333333-3333-3333-3333-333333333333:bulenox,44444444-4444-4444-4444-444444444444:apex,44444444-4444-4444-4444-444444444444:bulenox"
[ "$REMOVED" = "$EXPECTED_REMOVED" ] || die "AC6 — removed row set is not exactly the rejected winners: '$REMOVED'"
[ -z "$ADDED" ] || die "AC6 — migration ADDED rows that were not previously visible: '$ADDED'"
ok "AC6 — exactly the 4 rejected-verdict rows disappeared; nothing new appeared"

# ── AC7: prior protections still hold (nothing silently un-blocked) ──
[ "$(q "SELECT count(*) FROM candidate_leaderboard WHERE winner_id='55555555-5555-5555-5555-555555555555';")" = "0" ] \
  || die "AC7 — #1460 sub-floor exclusion regressed"
[ "$(q "SELECT count(*) FROM candidate_leaderboard WHERE winner_id='66666666-6666-6666-6666-666666666666';")" = "0" ] \
  || die "AC7 — disqualified exclusion regressed"
ok "AC7 — #1460 sub-floor and disqualified exclusions still hold"

echo "═══ ALL $PASS CHECKS PASSED ═══"
