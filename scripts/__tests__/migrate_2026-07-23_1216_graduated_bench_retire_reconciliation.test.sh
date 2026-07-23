#!/usr/bin/env bash
# #1216 disposable owner-migration contract. Never contacts host/default PostgreSQL.
# Proves: (1) the exact seven graduated-and-gone-live bench rows are retired with reason
# allocator_release_certified; (2) own-delta — an UNRELATED pre-existing divergence row is
# passed through untouched and the migration does NOT require post-audit zero; (3) the seven
# live seats are unchanged; (4) idempotent re-apply; (5) fail-closed refusal on manifest drift.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C=ft1216_bench_retire_test; DB=ft1216; PW=ft1216
MIG="$ROOT/scripts/migrate_2026-07-23_1216_graduated_bench_retire_reconciliation.sql"
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker rm -f "$C" >/dev/null 2>&1 || true
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
PORT="$(docker port "$C" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[ -n "$PORT" ] && [ "$PORT" != 5432 ] || { echo 'expected dynamic non-5432 loopback fixture port' >&2; exit 1; }
eq(){ [ "$1" = "$2" ] || { echo "expected [$2], got [$1]" >&2; exit 1; }; }
# Per-DB psql helpers are re-bound by use_db so the same fixture can be provisioned twice
# (clean + drifted) in one container.
use_db(){ CUR="$1"; p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -X -h 127.0.0.1 -U postgres -d "$CUR" -v ON_ERROR_STOP=1 "$@"; }; q(){ docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d "$CUR" -v ON_ERROR_STOP=1 -tAq -c "$1"; }; }

# provision <db> [drift] — create the fixture schema, seed the 7 manifest rows + 1 unrelated
# divergence row, install the audit surface. With "drift", row 242 is seeded as 'testing' so
# the migration's exact pre-state manifest must refuse.
provision(){
  local db="$1" drift="${2:-}"
  docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $db" >/dev/null
  use_db "$db"
  p -c 'SELECT current_database(), inet_server_port();' >/dev/null
  eq "$(q "SELECT current_database() || '|' || inet_server_port()")" "$db|5432"
  p >/dev/null <<'SQL'
CREATE EXTENSION pgcrypto;
CREATE TABLE runs(id uuid PRIMARY KEY,backtest_end timestamp NOT NULL);
CREATE TABLE instruments(id text PRIMARY KEY,active boolean NOT NULL);
CREATE TABLE winners(id uuid PRIMARY KEY,run_id uuid NOT NULL REFERENCES runs(id),instrument_id text NOT NULL REFERENCES instruments(id),parameters jsonb NOT NULL DEFAULT '{}'::jsonb,edge_status text NOT NULL CHECK(edge_status IN ('discovered','edge_validated','edge_rejected')),net_profit numeric NOT NULL DEFAULT 1,trials_at_discovery int NOT NULL DEFAULT 1,apex_potential_score numeric,best_session text,trades_per_tradeable_day numeric);
CREATE TABLE sim_accounts(id int PRIMARY KEY,role text NOT NULL CHECK(role IN ('bench','live')),is_active boolean NOT NULL DEFAULT true,name text);
CREATE TABLE prop_farm_accounts(id serial PRIMARY KEY,sim_account_id int NOT NULL,status text NOT NULL);
CREATE TABLE instrument_roll_calendar(instrument_id text NOT NULL,roll_date date NOT NULL);
CREATE TABLE instrument_sl_floor(instrument_id text PRIMARY KEY,min_sl_ticks numeric NOT NULL);
CREATE TABLE forward_test_config(firm text PRIMARY KEY,enabled boolean NOT NULL);
CREATE TABLE forward_test_bench(id int PRIMARY KEY,winner_id uuid NOT NULL,firm text NOT NULL,sim_account_id int NOT NULL,status text NOT NULL CHECK(status IN ('testing','graduated','retired')),retire_reason text,retired_at timestamp,graduated_eval_at timestamp,graduated_pa_at timestamp,backtest_expectancy_per_trade numeric,backtest_pa_score_at_enrollment numeric,backtest_eval_score_at_enrollment numeric,backtest_training_end_date timestamp,expected_weekly_trades numeric,firms text[] NOT NULL DEFAULT '{}',enrolled_at timestamp NOT NULL DEFAULT now(),CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified','allocator_replacement','allocator_rollback','over_capacity_reconcile')));
CREATE TABLE live_strategies(id int PRIMARY KEY,winner_id uuid NOT NULL,sim_account_id int NOT NULL,is_enabled boolean NOT NULL DEFAULT false,role text NOT NULL CHECK(role IN ('bench','live')),archetype_key text,matched_trades int,execution_verified_at timestamp,fail_reason text,execution_status text,t0_count int,last_signal_time timestamp,session_start time,session_end time,created_at timestamp NOT NULL DEFAULT now(),updated_at timestamp NOT NULL DEFAULT now(),execution_evidence_reset_at timestamp,l3_demoted_at timestamp,l3_demote_reason text,UNIQUE(winner_id,sim_account_id));
CREATE TABLE live_positions(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),closed_at timestamp);
CREATE TABLE live_orders(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),filled_quantity int NOT NULL DEFAULT 0);
CREATE TABLE nt_executions(id serial PRIMARY KEY,matched_order_id int REFERENCES live_orders(id),matched_position_id int,reconciled_at timestamp);
CREATE TABLE archetype_verdicts(archetype_key text PRIMARY KEY,execution_fingerprint text NOT NULL,key_schema_version text NOT NULL,fingerprint_schema_version text NOT NULL,pooled_matched int NOT NULL DEFAULT 0,source_run_at timestamp NOT NULL,status text NOT NULL,lifecycle_status text NOT NULL);
CREATE TABLE archetype_catalog_snapshots(id bigserial PRIMARY KEY,is_current boolean NOT NULL,created_at timestamp NOT NULL DEFAULT now());
CREATE TABLE archetype_catalog_targets(snapshot_id bigint NOT NULL REFERENCES archetype_catalog_snapshots(id),target_id text NOT NULL,archetype_key text NOT NULL,execution_fingerprint text NOT NULL,candidate_supply int NOT NULL DEFAULT 0,edge_validated_supply int NOT NULL DEFAULT 0,lifecycle_status text NOT NULL DEFAULT 'candidate_backed',blockers text[] NOT NULL DEFAULT '{}',lane int NOT NULL DEFAULT 0,key_schema_version text NOT NULL DEFAULT 'v1',fingerprint_schema_version text NOT NULL DEFAULT 'v1',PRIMARY KEY(snapshot_id,target_id));
CREATE TABLE l3_fidelity_events(id bigint PRIMARY KEY,ts timestamp NOT NULL DEFAULT now(),live_strategy_id int,winner_id uuid,verdict text NOT NULL,action text NOT NULL CHECK(action IN ('observed','demoted','deferred_open_position','skipped','healthy','sla_breach','config_error')),t0_count int,t1_count int,t2_count int,matched_trades int,coverage numeric,reason text);

-- #1112 reconciliation-decisions table (the migration asserts it exists with the
-- release_promoted_live decision_type + immutability trigger).
CREATE TABLE evidence_velocity_ledger_reconciliation_decisions (
  decision_key text PRIMARY KEY,
  repair_phase text NOT NULL CHECK (repair_phase IN ('repair','rollback_test')),
  decision_type text NOT NULL CHECK (decision_type IN ('retire_upstream_demoted','retire_rotated_out','reenable_l2_bench','release_promoted_live')),
  bench_id integer NOT NULL, live_strategy_id integer NOT NULL, winner_id uuid NOT NULL, sim_account_id integer NOT NULL,
  source_evidence jsonb NOT NULL CHECK (jsonb_typeof(source_evidence)='object'),
  before_state jsonb NOT NULL CHECK (jsonb_typeof(before_state)='object'),
  after_state jsonb NOT NULL CHECK (jsonb_typeof(after_state)='object'),
  provenance jsonb NOT NULL CHECK (jsonb_typeof(provenance)='object'),
  repair_txid bigint NOT NULL DEFAULT txid_current(), repair_actor name NOT NULL DEFAULT current_user,
  repaired_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE OR REPLACE FUNCTION evidence_velocity_ledger_reconciliation_immutable()
RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN RAISE EXCEPTION 'evidence velocity ledger reconciliation decisions are immutable'; END $f$;
CREATE TRIGGER trg_evidence_velocity_ledger_reconciliation_immutable
  BEFORE UPDATE OR DELETE ON evidence_velocity_ledger_reconciliation_decisions
  FOR EACH ROW EXECUTE FUNCTION evidence_velocity_ledger_reconciliation_immutable();

INSERT INTO runs VALUES('10000000-0000-0000-0000-000000000001','2026-06-01'); INSERT INTO instruments VALUES('NQ',true);

-- 7 manifest winners + accounts + graduated bench rows + healthy role=live seats,
-- PLUS one UNRELATED graduated-and-live row (bench 900 / live 900 / acct 999) to prove
-- own-delta pass-through (it must remain graduated and untouched).
INSERT INTO sim_accounts(id,role,is_active,name) SELECT x,'bench',true,'sim-'||x FROM unnest(ARRAY[12,59,17,2,90,103,120,999]) x;
INSERT INTO winners(id,run_id,instrument_id,edge_status) VALUES
('2a6d002f-95e9-4d8c-8dbb-e401d792c62a','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('ed432ff9-59ad-4e89-997c-0f9a663db8bc','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('14db1b43-dfe9-4623-97dd-6400c4f1079a','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('ef954041-26be-4c7a-b987-3a1ab0457bc1','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('1344b4db-cac8-4e45-a8d8-fb90c82cd666','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('8ebf2c1e-8661-4278-9094-a55310a7e152','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('92314a3c-6772-44ac-ac12-eac0df4c92c9','10000000-0000-0000-0000-000000000001','NQ','edge_validated'),
('99999999-0000-0000-0000-000000000999','10000000-0000-0000-0000-000000000001','NQ','edge_validated');
INSERT INTO forward_test_bench(id,winner_id,firm,sim_account_id,status,graduated_eval_at,graduated_pa_at,firms) VALUES
(121,'2a6d002f-95e9-4d8c-8dbb-e401d792c62a','apex',12, 'graduated',now(),now(),'{apex}'),
(242,'ed432ff9-59ad-4e89-997c-0f9a663db8bc','goat',59, 'graduated',now(),now(),'{goat}'),
(265,'14db1b43-dfe9-4623-97dd-6400c4f1079a','lucid',17,'graduated',now(),now(),'{lucid}'),
(279,'ef954041-26be-4c7a-b987-3a1ab0457bc1','apex',2,  'graduated',now(),now(),'{apex}'),
(317,'1344b4db-cac8-4e45-a8d8-fb90c82cd666','tradeify',90,'graduated',now(),now(),'{tradeify}'),
(330,'8ebf2c1e-8661-4278-9094-a55310a7e152','apex',103,'graduated',now(),now(),'{apex}'),
(347,'92314a3c-6772-44ac-ac12-eac0df4c92c9','bulenox',120,'graduated',now(),now(),'{bulenox}'),
(900,'99999999-0000-0000-0000-000000000999','apex',999,'graduated',now(),now(),'{apex}');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,execution_status) VALUES
(254,'2a6d002f-95e9-4d8c-8dbb-e401d792c62a',12, true,'live','execution_verified'),
(384,'ed432ff9-59ad-4e89-997c-0f9a663db8bc',59, true,'live','execution_verified'),
(408,'14db1b43-dfe9-4623-97dd-6400c4f1079a',17, true,'live','execution_verified'),
(422,'ef954041-26be-4c7a-b987-3a1ab0457bc1',2,  true,'live','execution_verified'),
(460,'1344b4db-cac8-4e45-a8d8-fb90c82cd666',90, true,'live','execution_verified'),
(473,'8ebf2c1e-8661-4278-9094-a55310a7e152',103,true,'live','execution_verified'),
(490,'92314a3c-6772-44ac-ac12-eac0df4c92c9',120,true,'live','execution_verified'),
(900,'99999999-0000-0000-0000-000000000999',999,true,'live','execution_verified');
SQL
  # Drift variant: row 242 seeded as 'testing' so the exact pre-state manifest must refuse.
  if [ "$drift" = "drift" ]; then
    p -c "UPDATE forward_test_bench SET status='testing', graduated_eval_at=NULL, graduated_pa_at=NULL WHERE id=242" >/dev/null
  fi
  # Stamp-drift variant: row 265 stays status='graduated' but is only one-phase (pa pending),
  # so the both-stamp manifest guard must refuse (an incompletely graduated row is not a
  # completed forward-test and must not be retired).
  if [ "$drift" = "stampdrift" ]; then
    p -c "UPDATE forward_test_bench SET graduated_pa_at=NULL WHERE id=265" >/dev/null
  fi
  # Install the real audit surface; it must observe, not heal, the divergence.
  p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null
}

# ================= Clean fixture: happy path + idempotency =================
provision "$DB"
# Baseline: bench_without_live=8, ledger_divergence=8 (7 manifest + 1 unrelated).
eq "$(q "SELECT concat_ws(',',bench_without_live,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '8,8'

p < "$MIG" >/dev/null
echo "migration applied"
# The seven are retired with the right reason; the eighth (unrelated) is untouched.
eq "$(q "SELECT count(*) FROM forward_test_bench WHERE id IN (121,242,265,279,317,330,347) AND status='retired' AND retire_reason='allocator_release_certified' AND retired_at IS NOT NULL")" '7'
eq "$(q "SELECT status FROM forward_test_bench WHERE id=900")" 'graduated'
# Own-delta: audit dropped by exactly 7 on both classes, not to zero.
eq "$(q "SELECT concat_ws(',',bench_without_live,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '1,1'
# Seven immutable receipts, all release_promoted_live.
eq "$(q "SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1216:%' AND decision_type='release_promoted_live'")" '7'
# The seven live seats are all still live+enabled+verified (untouched).
eq "$(q "SELECT count(*) FROM live_strategies WHERE id IN (254,384,408,422,460,473,490) AND role='live' AND is_enabled AND execution_status='execution_verified'")" '7'
echo "PASS: seven retired, unrelated divergence passed through, receipts written, live seats intact"

# Idempotent re-apply: no error, still exactly seven receipts, audit unchanged.
p < "$MIG" >/dev/null
eq "$(q "SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1216:%'")" '7'
eq "$(q "SELECT concat_ws(',',bench_without_live,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '1,1'
echo "PASS: idempotent re-apply"

# ================= Drifted fixture: fail-closed refusal, no partial write =================
provision ft1216_drift drift
eq "$(q "SELECT concat_ws(',',bench_without_live,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '8,8'
set +e
out="$(p < "$MIG" 2>&1)"; rc=$?
set -e
[ "$rc" -ne 0 ] || { echo 'expected #1216 migration refusal on manifest drift' >&2; exit 1; }
printf '%s\n' "$out" | grep -Fq '#1216 refused' || { echo "expected a #1216 refusal message, got:" >&2; printf '%s\n' "$out" >&2; exit 1; }
# No receipts written and no bench rows retired (the whole DO block rolled back).
eq "$(q "SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1216:%'")" '0'
eq "$(q "SELECT count(*) FROM forward_test_bench WHERE retire_reason='allocator_release_certified'")" '0'
eq "$(q "SELECT concat_ws(',',bench_without_live,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '8,8'
echo "PASS: fail-closed refusal on manifest drift, no partial write"

# ================= Stamp-drifted fixture: one-phase graduated row must refuse =================
provision ft1216_stampdrift stampdrift
set +e
out="$(p < "$MIG" 2>&1)"; rc=$?
set -e
[ "$rc" -ne 0 ] || { echo 'expected #1216 refusal on one-phase (stamp) drift' >&2; exit 1; }
printf '%s\n' "$out" | grep -Fq '#1216 refused' || { echo "expected a #1216 refusal message, got:" >&2; printf '%s\n' "$out" >&2; exit 1; }
eq "$(q "SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1216:%'")" '0'
eq "$(q "SELECT count(*) FROM forward_test_bench WHERE retire_reason='allocator_release_certified'")" '0'
echo "PASS: fail-closed refusal on one-phase graduation, no partial write"

echo "ALL #1216 MIGRATION TESTS PASSED"
