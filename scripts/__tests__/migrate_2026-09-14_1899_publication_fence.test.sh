#!/usr/bin/env bash
# Hermetic PostgreSQL contract test for the #1899 publication follow-up.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE="$ROOT/scripts/migrate_2026-09-14_1899_economic_epochs.sql"
MIGRATION="$ROOT/scripts/migrate_2026-09-14_1899_publication_fence.sql"
STAGING="$ROOT/scripts/migrate_2026-09-14_1899_publication_staging.sql"
CANDIDATE="$ROOT/scripts/migrate_2026-09-14_1899_z_candidate_publication.sql"
ABANDON="$ROOT/scripts/migrate_2026-09-14_1899_zz_prepared_epoch_abandonment.sql"
CONTAINER="ralph-1899-fence-test-$$"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

[[ -f "$BASE" && -f "$MIGRATION" && -f "$STAGING" && -f "$CANDIDATE" && -f "$ABANDON" ]] || { echo 'FAIL: migration missing' >&2; exit 1; }
EXPECTED_ORDER="$(printf '%s\n' "$BASE" "$MIGRATION" "$STAGING" "$CANDIDATE" "$ABANDON")"
ACTUAL_ORDER="$(printf '%s\n' "$BASE" "$MIGRATION" "$STAGING" "$CANDIDATE" "$ABANDON" | sort)"
[[ "$ACTUAL_ORDER" == "$EXPECTED_ORDER" ]] || { echo 'FAIL: #1899 migrations are not lexically ordered' >&2; exit 1; }
! grep -Eiq '(^|[^a-z_])(UPDATE|DELETE)[[:space:]]+(public\.)?(live_strategies|prop_farm_accounts)' "$MIGRATION" \
  || { echo 'FAIL: migration writes a money-path account table' >&2; exit 1; }
! grep -Eiq '(^|[^a-z_])(UPDATE|DELETE)[[:space:]]+(public\.)?(live_strategies|prop_farm_accounts)' "$STAGING" \
  || { echo 'FAIL: staging migration writes a money-path account table' >&2; exit 1; }
! grep -Eiq '(^|[^a-z_])(UPDATE|DELETE)[[:space:]]+(public\.)?(live_strategies|prop_farm_accounts)' "$ABANDON" \
  || { echo 'FAIL: abandonment migration writes a money-path account table' >&2; exit 1; }

docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null
p() { docker exec -e PGPASSWORD=test -i "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }
q() { p -tAq -c "$1"; }
expect() { [[ "$1" == "$2" ]] || { echo "FAIL: expected [$2], got [$1]" >&2; exit 1; }; }

p >/dev/null <<'SQL'
CREATE ROLE ralph;
CREATE ROLE dora_ro;
CREATE TABLE runs (
    id UUID PRIMARY KEY,
    optimization_mode TEXT NOT NULL,
    profit_factor REAL,
    max_drawdown REAL
);
CREATE TABLE winners (
    id UUID PRIMARY KEY,
    winner_mode TEXT NOT NULL CHECK (winner_mode IN ('eval', 'pa')),
    run_id UUID NOT NULL REFERENCES runs(id),
    name TEXT,
    strategy_type_id TEXT,
    instrument_id TEXT,
    status TEXT NOT NULL DEFAULT 'validated',
    sl_floor_status TEXT NOT NULL DEFAULT 'pass',
    edge_status TEXT NOT NULL DEFAULT 'edge_validated',
    best_session TEXT,
    session_verdict_kind TEXT,
    session_grid_version INTEGER,
    session_oos_pvalue DOUBLE PRECISION,
    oos_trade_count INTEGER,
    trades_per_tradeable_day DOUBLE PRECISION
);
CREATE TABLE winner_firm_scores (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    firm TEXT NOT NULL,
    account_size INTEGER NOT NULL,
    eval_score DOUBLE PRECISION,
    pa_score DOUBLE PRECISION,
    eval_pass_rate DOUBLE PRECISION,
    pa_survival_rate DOUBLE PRECISION,
    eval_avg_days DOUBLE PRECISION,
    pa_avg_cycles DOUBLE PRECISION,
    news_safe BOOLEAN,
    news_pct_pnl DOUBLE PRECISION,
    contract_compatible BOOLEAN,
    scored_at TIMESTAMPTZ,
    data_end_timestamp TIMESTAMPTZ,
    error_message TEXT,
    score_version SMALLINT NOT NULL DEFAULT 1,
    UNIQUE (winner_id, firm, account_size)
);
CREATE TABLE live_strategies (
    winner_id UUID NOT NULL REFERENCES winners(id),
    execution_status TEXT
);
CREATE TABLE forward_test_bench (
    winner_id UUID NOT NULL REFERENCES winners(id),
    graduated_eval_at TIMESTAMPTZ,
    graduated_pa_at TIMESTAMPTZ,
    forward_score_eval NUMERIC,
    forward_score_pa NUMERIC,
    sim_trade_count INTEGER,
    status TEXT,
    enrolled_at TIMESTAMPTZ
);
CREATE FUNCTION current_session_grid_version() RETURNS INTEGER
LANGUAGE sql IMMUTABLE AS 'SELECT 1';
INSERT INTO runs VALUES
  ('10000000-0000-0000-0000-000000000001', 'pa', 1.5, 1000),
  ('10000000-0000-0000-0000-000000000002', 'eval', 1.6, 900);
INSERT INTO winners
    (id, winner_mode, run_id, name, strategy_type_id, instrument_id,
     best_session, session_verdict_kind, session_grid_version,
     trades_per_tradeable_day)
VALUES
  ('00000000-0000-0000-0000-000000000001', 'pa',
   '10000000-0000-0000-0000-000000000001', 'pa-winner', 'trend', 'NQ',
   'RTH', 'discovered', 1, 2),
  ('00000000-0000-0000-0000-000000000002', 'eval',
   '10000000-0000-0000-0000-000000000002', 'eval-winner', 'orb', 'ES',
   'RTH', 'discovered', 1, 2);
INSERT INTO winner_firm_scores (winner_id, firm, account_size, eval_score)
VALUES ('00000000-0000-0000-0000-000000000001', 'legacy', 50000, 10);
SQL
p < "$BASE" >/dev/null
p < "$MIGRATION" >/dev/null
p < "$MIGRATION" >/dev/null
p < "$STAGING" >/dev/null
p < "$STAGING" >/dev/null
p < "$MIGRATION" >/dev/null
p < "$CANDIDATE" >/dev/null
p < "$CANDIDATE" >/dev/null
p < "$ABANDON" >/dev/null
p < "$ABANDON" >/dev/null

expect "$(q "SELECT has_table_privilege('ralph','economic_model_epochs','SELECT') AND has_table_privilege('ralph','economic_model_epoch_events','SELECT') AND has_table_privilege('ralph','winner_economic_evaluations','SELECT,INSERT') AND has_table_privilege('ralph','economic_evaluation_attempts','SELECT,INSERT')")" 't'
expect "$(q "SELECT has_sequence_privilege('ralph','winner_economic_evaluations_id_seq','USAGE') AND has_sequence_privilege('ralph','economic_evaluation_attempts_attempt_id_seq','USAGE')")" 't'
expect "$(q "SELECT NOT has_table_privilege('ralph','winner_economic_evaluations','UPDATE,DELETE,TRUNCATE') AND NOT has_function_privilege('ralph','public.ralph_activate_economic_model_epoch(bigint,text,text)','EXECUTE')")" 't'
expect "$(q "SELECT NOT has_function_privilege('ralph','public.ralph_abandon_prepared_economic_model_epoch(text,text,text)','EXECUTE')")" 't'
expect "$(q "SELECT has_table_privilege('ralph','winner_firm_score_epoch_results','SELECT,INSERT,UPDATE') AND has_sequence_privilege('ralph','winner_firm_score_epoch_results_id_seq','USAGE') AND NOT has_table_privilege('ralph','winner_firm_score_epoch_results','DELETE,TRUNCATE')")" 't'
expect "$(q "SELECT has_table_privilege('dora_ro','winner_firm_scores_current','SELECT') AND has_table_privilege('dora_ro','candidate_leaderboard','SELECT') AND NOT has_table_privilege('dora_ro','winner_economic_evaluations','INSERT')")" 't'
expect "$(q "SELECT prosecdef FROM pg_proc WHERE oid='public.retain_1899_winner_firm_score_snapshot()'::regprocedure")" 't'

ABANDONED="$(q "SELECT ralph_prepare_economic_model_epoch('abandoned-before-activation','firm-score:eval-pass-plus-pa-net-cash:v1','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','obsolete-commit','obsolete-snapshot','obsolete-hash','2026-09-13 00:00+00')")"
if p -c "SELECT ralph_abandon_prepared_economic_model_epoch('abandoned-before-activation','test',NULL)" >/dev/null 2>&1; then
    echo 'FAIL: abandoned a prepared epoch without a reason' >&2; exit 1
fi
expect "$(q "SELECT ralph_abandon_prepared_economic_model_epoch('abandoned-before-activation','test','source revision superseded before activation')")" "$ABANDONED"
expect "$(q "SELECT state FROM economic_model_epoch_current_state WHERE id=$ABANDONED")" 'abandoned'
if p -c "SELECT ralph_activate_economic_model_epoch($ABANDONED,'test','must stay terminal')" >/dev/null 2>&1; then
    echo 'FAIL: activated an abandoned epoch' >&2; exit 1
fi

EPOCH="$(q "SELECT ralph_prepare_economic_model_epoch('firm-score-v1','firm-score:eval-pass-plus-pa-net-cash:v1','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','commit-a','snapshot-a','hash-a','2026-09-14 00:00+00')")"
WINNER="$(q "SELECT id FROM winners WHERE winner_mode='pa' LIMIT 1")"
ATTEMPT="$(q "INSERT INTO economic_evaluation_attempts (attempt_key,epoch_id,status,reason,optimization_mode) VALUES ('candidate-a',$EPOCH,'deferred','awaiting corrected evaluator','pa') RETURNING attempt_id")"
q "INSERT INTO economic_evaluation_attempts (attempt_key,epoch_id,status,reason,optimization_mode,available_at) VALUES ('candidate-a',$EPOCH,'deferred','awaiting corrected evaluator','pa',clock_timestamp() + interval '1 minute') ON CONFLICT (epoch_id,attempt_key,status) DO NOTHING"
expect "$(q "SELECT count(*) FROM economic_evaluation_attempts WHERE epoch_id=$EPOCH AND attempt_key='candidate-a' AND status='deferred'")" '1'
EVAL="$(q "INSERT INTO winner_economic_evaluations (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,horizon_days,currency,model_version,cost_model_version,fill_model_version,rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,source_revision,data_as_of,evaluated_at,available_at,objective_identity,optimization_mode,net_received_cash,integrity_status,provenance) VALUES ('eval-a','$WINNER',$EPOCH,'tradeify','select','flex','fresh_pa_conditional',50000,90,'USD','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','tradeify-select-v1','snapshot-a','hash-a','commit-a','2026-09-14 00:00+00','2026-09-14 01:00+00','2026-09-14 02:00+00','pa:net_received_cash:v1','pa',4321,'valid','{\"dataset_hash\":\"dataset-pa\"}') RETURNING id")"
q "INSERT INTO winner_economic_evaluations (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,horizon_days,currency,model_version,cost_model_version,fill_model_version,rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,source_revision,data_as_of,evaluated_at,available_at,objective_identity,optimization_mode,integrity_status,provenance) VALUES ('eval-a-refresh','$WINNER',$EPOCH,'tradeify','select','flex','fresh_pa_conditional',50000,90,'USD','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','tradeify-select-v1','snapshot-a','hash-a','commit-a','2026-09-14 00:00+00','2026-09-15 01:00+00','2026-09-15 02:00+00','pa:net_received_cash:v1','pa','valid','{\"dataset_hash\":\"dataset-refresh\"}')"
WINNER2="$(q "SELECT id FROM winners WHERE winner_mode='eval' LIMIT 1")"
EVAL2="$(q "INSERT INTO winner_economic_evaluations (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,horizon_days,currency,model_version,cost_model_version,fill_model_version,rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,source_revision,data_as_of,evaluated_at,available_at,objective_identity,optimization_mode,integrity_status,provenance) VALUES ('eval-b','$WINNER2',$EPOCH,'apex','eval','standard','new_eval_attempt',50000,30,'USD','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','apex-eval-v1','snapshot-a','hash-a','commit-a','2026-09-14 00:00+00','2026-09-14 01:00+00','2026-09-14 02:00+00','eval:pass_rate:v1','eval','valid','{\"dataset_hash\":\"dataset-eval\"}') RETURNING id")"
EVAL_BAD_MODE="$(q "INSERT INTO winner_economic_evaluations (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,horizon_days,currency,model_version,cost_model_version,fill_model_version,rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,source_revision,data_as_of,evaluated_at,available_at,objective_identity,optimization_mode,integrity_status,provenance) VALUES ('eval-b-wrong-mode','$WINNER2',$EPOCH,'apex','funded','standard','fresh_pa_conditional',50000,90,'USD','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','apex-pa-v1','snapshot-a','hash-a','commit-a','2026-09-14 00:00+00','2026-09-14 01:00+00','2026-09-14 02:00+00','pa:net_received_cash:v1','pa','valid','{\"dataset_hash\":\"dataset-wrong-mode\"}') RETURNING id")"
EVAL_PARTIAL="$(q "INSERT INTO winner_economic_evaluations (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,horizon_days,currency,model_version,cost_model_version,fill_model_version,rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,source_revision,data_as_of,evaluated_at,available_at,objective_identity,optimization_mode,integrity_status,provenance) VALUES ('eval-partial','$WINNER',$EPOCH,'partial-firm','funded','standard','fresh_pa_conditional',50000,90,'USD','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','partial-v1','snapshot-a','hash-a','commit-a','2026-09-14 00:00+00','2026-09-14 01:00+00','2026-09-14 02:00+00','pa:net_received_cash:v1','pa','partial','{\"dataset_hash\":\"dataset-partial\"}') RETURNING id")"
expect "$(q "SELECT status FROM economic_evaluation_attempts WHERE attempt_id=$ATTEMPT")" 'deferred'

if p -c "INSERT INTO winner_firm_score_epoch_results (winner_id,firm,account_size,economic_epoch_id,economic_evaluation_id,economic_objective_identity,economic_provenance,economic_evaluated_at,economic_available_at,economic_publication_status) VALUES ('$WINNER','timestamp-mismatch',50000,$EPOCH,$EVAL,'pa:net_received_cash:v1','{}','2026-09-14 00:00+00','2026-09-14 01:00+00','published')" >/dev/null 2>&1; then
    echo 'FAIL: cache publication backdated an immutable evaluation' >&2; exit 1
fi
if p -c "INSERT INTO winner_firm_score_epoch_results (winner_id,firm,account_size,economic_epoch_id,economic_evaluation_id,economic_objective_identity,economic_provenance,economic_evaluated_at,economic_available_at,economic_publication_status) VALUES ('$WINNER2','mode-mismatch',50000,$EPOCH,$EVAL_BAD_MODE,'pa:net_received_cash:v1','{}','2026-09-14 01:00+00','2026-09-14 02:00+00','published')" >/dev/null 2>&1; then
    echo 'FAIL: published PA evaluation for an Eval winner' >&2; exit 1
fi
if p -c "INSERT INTO winner_firm_score_epoch_results (winner_id,firm,account_size,economic_epoch_id,economic_evaluation_id,economic_objective_identity,economic_provenance,economic_evaluated_at,economic_available_at,economic_publication_status) VALUES ('$WINNER','partial-firm',50000,$EPOCH,$EVAL_PARTIAL,'pa:net_received_cash:v1','{}','2026-09-14 01:00+00','2026-09-14 02:00+00','published')" >/dev/null 2>&1; then
    echo 'FAIL: published partial economic evaluation as current' >&2; exit 1
fi
p >/dev/null <<SQL
INSERT INTO winner_firm_score_epoch_results (
  winner_id, firm, account_size, eval_score, pa_score, score_version,
  economic_epoch_id, economic_evaluation_id, economic_objective_identity,
  economic_provenance, economic_evaluated_at, economic_available_at,
  economic_publication_status
) VALUES ('$WINNER','tradeify',50000,90,1234,9,$EPOCH,$EVAL,'pa:net_received_cash:v1','{}',
          '2026-09-14 01:00+00','2026-09-14 02:00+00','published');
INSERT INTO winner_firm_score_epoch_results (
  winner_id, firm, account_size, eval_score, score_version,
  economic_epoch_id, economic_evaluation_id, economic_objective_identity,
  economic_provenance, economic_evaluated_at, economic_available_at,
  economic_publication_status
) VALUES ('$WINNER2','apex',50000,80,9,$EPOCH,$EVAL2,'eval:pass_rate:v1','{}',
          '2026-09-14 01:00+00','2026-09-14 02:00+00','published');
SQL
expect "$(q "SELECT economic_publication_status FROM winner_firm_scores WHERE firm='legacy'")" 'legacy_unavailable'
expect "$(q 'SELECT count(*) FROM winner_firm_scores_current')" '0'
expect "$(q "SELECT count(*) FROM winner_economic_evaluations WHERE epoch_id=$EPOCH AND optimization_mode IN ('eval','pa')")" '5'

q "SELECT ralph_activate_economic_model_epoch($EPOCH,'test','cutover')" >/dev/null
expect "$(q 'SELECT count(*) FROM economic_active_model_epoch')" '1'
expect "$(q 'SELECT count(*) FROM winner_firm_scores_current')" '2'
expect "$(q 'SELECT count(*) FROM candidate_leaderboard')" '2'
expect "$(q "SELECT count(*) FROM candidate_leaderboard WHERE firm='legacy'")" '0'
expect "$(q "SELECT pa_score::integer FROM candidate_leaderboard WHERE firm='tradeify'")" '4321'
expect "$(q "SELECT economic_publication_epoch_key FROM candidate_leaderboard WHERE firm='tradeify'")" 'firm-score-v1'
expect "$(q "SELECT EXISTS (SELECT 1 FROM pg_depend d JOIN pg_rewrite rw ON rw.oid=d.objid WHERE rw.ev_class='candidate_leaderboard'::regclass AND d.refobjid='winner_firm_scores_current'::regclass)")" 't'
if p -c "UPDATE winner_firm_score_epoch_results SET eval_score=91 WHERE firm='tradeify' AND economic_epoch_id=$EPOCH" >/dev/null 2>&1; then
    echo 'FAIL: active staging score replacement bypassed fence' >&2; exit 1
fi
if p -c "INSERT INTO winner_firm_scores (winner_id,firm,account_size,economic_epoch_id) VALUES ('$WINNER','wrong',50000,999999)" >/dev/null 2>&1; then
    echo 'FAIL: wrong-epoch writer bypassed fence' >&2; exit 1
fi
expect "$(q 'SELECT count(*) FROM winner_firm_score_snapshot_history_1899')" '0'

EPOCH2="$(q "SELECT ralph_prepare_economic_model_epoch('epoch-b','firm-score:eval-pass-plus-pa-net-cash:v1','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','commit-b','snapshot-b','hash-b','2026-09-14 03:00+00')")"
expect "$(q "SELECT ralph_prepare_economic_model_epoch('epoch-b','firm-score:eval-pass-plus-pa-net-cash:v1','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','commit-b','snapshot-b','hash-b','2026-09-14 03:00+00')")" "$EPOCH2"
if p -c "SELECT ralph_prepare_economic_model_epoch('epoch-c','objective-v3','model-v3','cost-v3','fill-v3','rules-v3','commit-c','snapshot-c','hash-c','2026-09-14 03:00+00')" >/dev/null 2>&1; then
    echo 'FAIL: accepted two distinct prepared epochs' >&2; exit 1
fi
EVAL3="$(q "INSERT INTO winner_economic_evaluations (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,horizon_days,currency,model_version,cost_model_version,fill_model_version,rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,source_revision,data_as_of,evaluated_at,available_at,objective_identity,optimization_mode,net_received_cash,integrity_status,provenance) VALUES ('eval-c','$WINNER',$EPOCH2,'tradeify','select','flex','fresh_pa_conditional',50000,90,'USD','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','tradeify-select-v2','snapshot-b','hash-b','commit-b','2026-09-14 03:00+00','2026-09-14 04:00+00','2026-09-14 05:00+00','pa:net_received_cash:v1','pa',8765,'valid','{\"dataset_hash\":\"dataset-b\"}') RETURNING id")"
q "INSERT INTO winner_firm_score_epoch_results (winner_id,firm,account_size,eval_score,pa_score,score_version,economic_epoch_id,economic_evaluation_id,economic_objective_identity,economic_provenance,economic_evaluated_at,economic_available_at,economic_publication_status) VALUES ('$WINNER','tradeify',50000,77,2222,10,$EPOCH2,$EVAL3,'pa:net_received_cash:v1','{\"dataset_hash\":\"dataset-b\"}','2026-09-14 04:00+00','2026-09-14 05:00+00','published')"
# B may be computed and staged while A remains the sole published epoch.
expect "$(q 'SELECT count(*) FROM winner_firm_scores_current')" '2'
expect "$(q "SELECT count(*) FROM winner_firm_scores_current WHERE economic_epoch_id=$EPOCH")" '2'
q "SELECT ralph_activate_economic_model_epoch($EPOCH2,'test','replacement')" >/dev/null
expect "$(q 'SELECT count(*) FROM economic_active_model_epoch')" '1'
expect "$(q "SELECT id FROM economic_active_model_epoch")" "$EPOCH2"
expect "$(q 'SELECT count(*) FROM winner_firm_scores_current')" '1'
expect "$(q "SELECT count(*) FROM winner_firm_scores_current WHERE economic_epoch_id=$EPOCH2")" '1'
expect "$(q 'SELECT count(*) FROM candidate_leaderboard')" '1'
expect "$(q "SELECT pa_score::integer FROM candidate_leaderboard WHERE firm='tradeify'")" '8765'
if p -c "UPDATE winner_firm_score_epoch_results SET economic_epoch_id=$EPOCH WHERE winner_id='$WINNER' AND firm='tradeify'" >/dev/null 2>&1; then
    echo 'FAIL: delayed prior-epoch cache write bypassed active-epoch fence' >&2; exit 1
fi
q "SELECT ralph_rollback_economic_model_epoch($EPOCH2,'test','verification')" >/dev/null
expect "$(q 'SELECT count(*) FROM winner_firm_scores_current')" '2'
expect "$(q 'SELECT count(*) FROM candidate_leaderboard')" '2'
expect "$(q "SELECT pa_score::integer FROM candidate_leaderboard WHERE firm='tradeify'")" '4321'
expect "$(q "SELECT count(*) FROM winner_firm_scores_current WHERE economic_epoch_id=$EPOCH")" '2'
expect "$(q "SELECT count(*) FROM winner_firm_scores_current WHERE economic_epoch_id=$EPOCH2")" '0'
expect "$(q "SELECT state FROM economic_model_epoch_current_state WHERE id=$EPOCH2")" 'rolled_back'
expect "$(q "SELECT state FROM economic_model_epoch_current_state WHERE id=$EPOCH")" 'activated'
if p -c "SELECT ralph_prepare_economic_model_epoch('epoch-b','firm-score:eval-pass-plus-pa-net-cash:v1','firm-economic-evaluation-v2','round-trip-cost/v2','explicit-baseline-fill/v3','firm-simulation-v3-declared-equity-path','commit-b','snapshot-b','hash-b','2026-09-14 03:00+00')" >/dev/null 2>&1; then
    echo 'FAIL: accepted re-prepare of rolled-back epoch' >&2; exit 1
fi
p < "$MIGRATION" >/dev/null
expect "$(q "SELECT pg_get_viewdef('winner_firm_scores_current'::regclass) LIKE '%winner_firm_score_epoch_results%'")" 't'
expect "$(q "SELECT pg_get_viewdef('candidate_leaderboard'::regclass) LIKE '%winner_firm_scores_current%'")" 't'

echo 'PASS migrate_2026-09-14_1899_publication_fence'
