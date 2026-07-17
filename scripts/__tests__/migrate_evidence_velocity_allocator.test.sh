#!/usr/bin/env bash
# #1099 disposable PostgreSQL 16 migration/writer contract. Never uses host psql or port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C=ft1099_allocator_test; DB=ft1099; PW=ft1099
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker rm -f "$C" >/dev/null 2>&1 || true
docker run -d --name "$C" -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
docker exec -e PGPASSWORD="$PW" "$C" psql -h 127.0.0.1 -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
q(){ docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 -tAq -c "$1"; }
must_eq(){ [ "$1" = "$2" ] || { echo "expected [$2], got [$1]" >&2; exit 1; }; }
must_fail(){ if "$@" >/dev/null 2>&1; then echo "expected command to fail: $*" >&2; exit 1; fi; }
wait_for_lock(){ local predicate="$1"; for _ in $(seq 1 100); do [ "$(q "$predicate")" = t ] && return; sleep 0.05; done; echo "timed out waiting for disposable lock" >&2; exit 1; }

# Assert disposable DB identity before any fixture DDL/write.
must_eq "$(q 'SELECT current_database() || chr(124) || inet_server_port()')" 'ft1099|5432'
p >/dev/null <<'SQL'
CREATE EXTENSION pgcrypto;
CREATE TABLE runs(id uuid PRIMARY KEY,backtest_end timestamp NOT NULL);
CREATE TABLE instruments(id text PRIMARY KEY,active boolean NOT NULL CHECK (active IN (true,false)));
CREATE TABLE winners(id uuid PRIMARY KEY,run_id uuid NOT NULL REFERENCES runs(id),instrument_id text NOT NULL REFERENCES instruments(id),parameters jsonb NOT NULL,edge_status text NOT NULL CHECK(edge_status IN ('discovered','edge_validated','edge_rejected')),net_profit numeric NOT NULL,trials_at_discovery int NOT NULL,apex_potential_score numeric,best_session text, trades_per_tradeable_day numeric);
CREATE TABLE sim_accounts(id int PRIMARY KEY,role text NOT NULL CHECK(role IN ('bench','live')),name text);
CREATE TABLE prop_farm_accounts(id serial PRIMARY KEY,sim_account_id int,status text NOT NULL CHECK(status IN ('eval','pa_active','funded')));
CREATE TABLE instrument_roll_calendar(instrument_id text NOT NULL,roll_date date NOT NULL);
CREATE TABLE instrument_sl_floor(instrument_id text PRIMARY KEY,min_sl_ticks numeric NOT NULL);
CREATE TABLE forward_test_config(firm text PRIMARY KEY,enabled boolean NOT NULL);
CREATE TABLE forward_test_bench(id serial PRIMARY KEY,winner_id uuid NOT NULL,firm text NOT NULL,sim_account_id int NOT NULL,status text NOT NULL CHECK(status IN ('testing','graduated','retired')),retire_reason text,backtest_expectancy_per_trade numeric,backtest_pa_score_at_enrollment numeric,backtest_eval_score_at_enrollment numeric,backtest_training_end_date timestamp,expected_weekly_trades numeric,firms text[] NOT NULL DEFAULT '{}',enrolled_at timestamp NOT NULL DEFAULT now(),CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify')));
CREATE TABLE live_strategies(id serial PRIMARY KEY,winner_id uuid NOT NULL,sim_account_id int NOT NULL,is_enabled boolean NOT NULL DEFAULT false,role text NOT NULL CHECK(role IN ('bench','live')),archetype_key text,matched_trades int,execution_verified_at timestamp,fail_reason text,execution_status text,t0_count int,last_signal_time timestamp,session_start time,session_end time,created_at timestamp NOT NULL DEFAULT now(),updated_at timestamp NOT NULL DEFAULT now(),UNIQUE(winner_id,sim_account_id));
CREATE TABLE live_positions(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),closed_at timestamp);
CREATE TABLE live_orders(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),filled_quantity int NOT NULL DEFAULT 0);
CREATE TABLE nt_executions(id serial PRIMARY KEY,matched_order_id int REFERENCES live_orders(id),matched_position_id int,reconciled_at timestamp);
CREATE TABLE archetype_verdicts(archetype_key text PRIMARY KEY,execution_fingerprint text NOT NULL,key_schema_version text NOT NULL,fingerprint_schema_version text NOT NULL,pooled_matched int NOT NULL DEFAULT 0,source_run_at timestamp NOT NULL,status text NOT NULL CHECK(status IN ('archetype_verified','archetype_unverified')),lifecycle_status text NOT NULL CHECK(lifecycle_status IN ('candidate_backed','certified')));
CREATE TABLE archetype_catalog_snapshots(id bigserial PRIMARY KEY,is_current boolean NOT NULL,created_at timestamp NOT NULL DEFAULT now());
CREATE TABLE archetype_catalog_targets(snapshot_id bigint NOT NULL REFERENCES archetype_catalog_snapshots(id),target_id text NOT NULL,archetype_key text NOT NULL,execution_fingerprint text NOT NULL,candidate_supply int NOT NULL DEFAULT 0,edge_validated_supply int NOT NULL DEFAULT 0,lifecycle_status text NOT NULL DEFAULT 'candidate_backed',blockers text[] NOT NULL DEFAULT '{}',lane int NOT NULL DEFAULT 0,key_schema_version text NOT NULL DEFAULT 'v1',fingerprint_schema_version text NOT NULL DEFAULT 'v1',PRIMARY KEY(snapshot_id,target_id));
INSERT INTO runs VALUES('10000000-0000-0000-0000-000000000001','2026-06-01');
INSERT INTO instruments VALUES('NQ',true),('OLD',false);
INSERT INTO instrument_sl_floor VALUES('NQ',8),('OLD',8);
INSERT INTO forward_test_config VALUES('Apex',true),('Disabled',false);
INSERT INTO sim_accounts SELECT i,'bench','sim-'||i FROM generate_series(1,40) i;
INSERT INTO winners(id,run_id,instrument_id,parameters,edge_status,net_profit,trials_at_discovery,apex_potential_score,best_session,trades_per_tradeable_day)
SELECT ('00000000-0000-0000-0000-'||lpad(i::text,12,'0'))::uuid,'10000000-0000-0000-0000-000000000001','NQ',jsonb_build_object('sl_ticks',CASE WHEN i=10 THEN 2 ELSE 12 END),'edge_validated',100,10,10,'GLOBEX',2 FROM generate_series(1,35) i;
INSERT INTO archetype_catalog_snapshots VALUES(1,true,'2026-07-17 12:00:00');
INSERT INTO archetype_catalog_targets(snapshot_id,target_id,archetype_key,execution_fingerprint,candidate_supply,edge_validated_supply,lifecycle_status,blockers,lane,key_schema_version,fingerprint_schema_version) VALUES
 (1,'t1','arc1','fp1',1,1,'candidate_backed','{}',0,'v1','v1'),(1,'t2','arc2','fp2',1,1,'candidate_backed','{}',0,'v1','v1'),(1,'t3','arc3','fp3',1,1,'candidate_backed','{}',0,'v1','v1'),(1,'t4','arc4','fp4',1,1,'candidate_backed','{}',0,'v1','v1'),(1,'cap','arc-cap','fp-cap',1,1,'candidate_backed','{}',0,'v1','v1');
INSERT INTO archetype_verdicts(archetype_key,execution_fingerprint,key_schema_version,fingerprint_schema_version,pooled_matched,source_run_at,status,lifecycle_status) VALUES
 ('arc1','fp1','v1','v1',20,'2026-07-17 12:00:00','archetype_verified','certified'),('arc2','fp2','v1','v1',0,'2026-07-17 12:00:00','archetype_verified','candidate_backed'),('arc3','fp3','v1','v1',0,'2026-07-17 12:00:00','archetype_verified','candidate_backed'),('arc4','fp4','v1','v1',0,'2026-07-17 12:00:00','archetype_verified','candidate_backed'),('arc-cap','fp-cap','v1','v1',20,'2026-07-17 12:00:00','archetype_verified','certified');
-- seats 1,4,5,6,7,8,10 are action fixtures; 9 occupies an account.
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,archetype_key) VALUES
 (1,'00000000-0000-0000-0000-000000000001',1,true,'bench','arc1'),
 (4,'00000000-0000-0000-0000-000000000004',4,true,'bench','arc4'),
 (5,'00000000-0000-0000-0000-000000000005',5,true,'bench','arc4'),
 (6,'00000000-0000-0000-0000-000000000006',6,true,'bench','arc1'),
 (7,'00000000-0000-0000-0000-000000000007',7,true,'bench','arc1'),
 (8,'00000000-0000-0000-0000-000000000008',8,true,'bench','arc1'),
 (9,'00000000-0000-0000-0000-000000000009',9,true,'bench','arc1'),
 (10,'00000000-0000-0000-0000-000000000011',11,true,'bench','arc1');
INSERT INTO forward_test_bench(winner_id,firm,sim_account_id,status,backtest_expectancy_per_trade,backtest_pa_score_at_enrollment,backtest_eval_score_at_enrollment,backtest_training_end_date,expected_weekly_trades,firms) SELECT winner_id,'Apex',sim_account_id,'testing',10,10,10,'2026-06-01',14,ARRAY['Apex'] FROM live_strategies;
-- Deliberate pre-existing mismatch: migration must observe it, never repair it.
INSERT INTO forward_test_bench(winner_id,firm,sim_account_id,status,backtest_expectancy_per_trade,backtest_pa_score_at_enrollment,backtest_eval_score_at_enrollment,backtest_training_end_date,expected_weekly_trades,firms)
VALUES('00000000-0000-0000-0000-000000000035','Apex',40,'testing',10,10,10,'2026-06-01',14,ARRAY['Apex']);
INSERT INTO live_positions(live_strategy_id,closed_at) VALUES(5,NULL);
SELECT setval('live_strategies_id_seq',100,true);
SQL
before_checksum="$(q "SELECT md5(string_agg(x,'|' ORDER BY x)) FROM (SELECT id::text||':'||edge_status||':'||parameters::text x FROM winners WHERE id='00000000-0000-0000-0000-000000000035' UNION ALL SELECT id::text||':'||role FROM sim_accounts WHERE id=40) s")"
must_eq "$(q "SELECT (pg_get_constraintdef(oid) LIKE '%edge_rejected_post_verify%')::text FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass AND conname='bench_retire_reason_chk'")" true
must_eq "$(q "SELECT (pg_get_constraintdef(oid) LIKE '%allocator_release_certified%')::text FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass AND conname='bench_retire_reason_chk'")" false

# Every allocator input dependency missing from preflight must refuse before allocator DDL.
p >/dev/null <<'SQL'
DROP TABLE live_orders CASCADE;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
CREATE TABLE live_orders(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),filled_quantity int NOT NULL DEFAULT 0);
SQL
p >/dev/null <<'SQL'
ALTER TABLE live_orders DROP COLUMN filled_quantity;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE live_orders ADD COLUMN filled_quantity int NOT NULL DEFAULT 0;
DROP TABLE nt_executions;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
CREATE TABLE nt_executions(id serial PRIMARY KEY,matched_order_id int REFERENCES live_orders(id),matched_position_id int,reconciled_at timestamp);
ALTER TABLE nt_executions DROP COLUMN matched_order_id;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE nt_executions ADD COLUMN matched_order_id int REFERENCES live_orders(id);
ALTER TABLE nt_executions DROP COLUMN matched_position_id;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE nt_executions ADD COLUMN matched_position_id int;
ALTER TABLE nt_executions DROP COLUMN reconciled_at;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE nt_executions ADD COLUMN reconciled_at timestamp;
ALTER TABLE live_strategies DROP COLUMN execution_status;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE live_strategies ADD COLUMN execution_status text;
ALTER TABLE live_strategies DROP COLUMN t0_count;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE live_strategies ADD COLUMN t0_count int;
ALTER TABLE live_strategies DROP COLUMN last_signal_time;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE live_strategies ADD COLUMN last_signal_time timestamp;
ALTER TABLE archetype_catalog_targets DROP COLUMN candidate_supply;
SQL
must_fail p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
must_eq "$(q "SELECT to_regclass('public.evidence_velocity_plans') IS NULL")" t
p >/dev/null <<'SQL'
ALTER TABLE archetype_catalog_targets ADD COLUMN candidate_supply int NOT NULL DEFAULT 0;
SQL

# Migration itself prints identity/columns/CHECKs before DDL; apply twice for idempotence.
p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null
p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null
must_eq "$(q "SELECT count(*) FROM evidence_velocity_baseline_audits WHERE bench_without_live=1 AND ledger_divergence=1 AND NOT is_clean")" 2

# The same immutable plan is recorded twice. Trigger persistence normalizes freshness and all lanes/blockers.
p >/dev/null <<'SQL'
INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES
('p-main','bounded_write','2026-07-17T12:00:00Z',$$ {"schema_version":"evidence-velocity-plan/v2","freshness":{"fresh":true,"blockers":[]},"target_allocations":[
{"target_id":"t1","archetype_key":"arc1","fingerprint":"fp1","priority":1,"lanes":[{"lane":1,"winner_id":"00000000-0000-0000-0000-000000000001","sim_account_id":"1","blocker":null,"reason":"selected"},{"lane":2,"winner_id":null,"sim_account_id":null,"blocker":"candidate_supply","reason":"candidate_supply"},{"lane":3,"winner_id":null,"sim_account_id":null,"blocker":"candidate_supply","reason":"candidate_supply"},{"lane":4,"winner_id":null,"sim_account_id":null,"blocker":"candidate_supply","reason":"candidate_supply"}],"blockers":["candidate_supply"]},
{"target_id":"t2","archetype_key":"arc2","fingerprint":"fp2","priority":2,"lanes":[{"lane":1,"winner_id":"00000000-0000-0000-0000-000000000002","sim_account_id":"3","blocker":null,"reason":"selected"},{"lane":2,"winner_id":null,"sim_account_id":null,"blocker":"candidate_supply","reason":"candidate_supply"},{"lane":3,"winner_id":null,"sim_account_id":null,"blocker":"candidate_supply","reason":"candidate_supply"},{"lane":4,"winner_id":null,"sim_account_id":null,"blocker":"candidate_supply","reason":"candidate_supply"}],"blockers":["candidate_supply"]},
{"target_id":"t3","archetype_key":"arc3","fingerprint":"fp3","priority":3,"lanes":[{"lane":1,"winner_id":"00000000-0000-0000-0000-000000000002","sim_account_id":"4","blocker":null,"reason":"selected"},{"lane":2,"winner_id":null,"sim_account_id":null,"blocker":"capacity","reason":"capacity"},{"lane":3,"winner_id":null,"sim_account_id":null,"blocker":"capacity","reason":"capacity"},{"lane":4,"winner_id":null,"sim_account_id":null,"blocker":"capacity","reason":"capacity"}],"blockers":["capacity"]},
{"target_id":"t4","archetype_key":"arc4","fingerprint":"fp4","priority":4,"lanes":[{"lane":1,"winner_id":"00000000-0000-0000-0000-000000000010","sim_account_id":"10","blocker":null,"reason":"selected"},{"lane":2,"winner_id":null,"sim_account_id":null,"blocker":"stop_legality","reason":"stop_legality"},{"lane":3,"winner_id":null,"sim_account_id":null,"blocker":"stop_legality","reason":"stop_legality"},{"lane":4,"winner_id":null,"sim_account_id":null,"blocker":"stop_legality","reason":"stop_legality"}],"blockers":["stop_legality"]}
],"actions":[],"summary":{},"max_changes":10} $$::jsonb) ON CONFLICT(plan_hash) DO NOTHING;
INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) SELECT plan_hash,mode,input_as_of,body FROM evidence_velocity_plans WHERE plan_hash='p-main' ON CONFLICT(plan_hash) DO NOTHING;
INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1','release_certified',1,'00000000-0000-0000-0000-000000000001','fp1','{"classification":"certified"}'),
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'stale-fp','release_certified',4,'00000000-0000-0000-0000-000000000004','wrong','{"classification":"certified"}'),
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'open','release_certified',5,'00000000-0000-0000-0000-000000000005','fp4','{"classification":"certified"}'),
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'replace','replace_candidate',6,'00000000-0000-0000-0000-000000000006','fp1','{"classification":"fidelity_failed","candidate_winner_id":"00000000-0000-0000-0000-000000000002","target_id":"t2","sim_account_id":3,"firm":"Apex"}'),
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'dup','replace_candidate',7,'00000000-0000-0000-0000-000000000007','fp1','{"classification":"fidelity_failed","candidate_winner_id":"00000000-0000-0000-0000-000000000002","target_id":"t3","sim_account_id":4,"firm":"Apex"}'),
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'occupied','replace_candidate',8,'00000000-0000-0000-0000-000000000008','fp1','{"classification":"fidelity_failed","candidate_winner_id":"00000000-0000-0000-0000-000000000003","target_id":"t3","sim_account_id":9,"firm":"Apex"}'),
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'post-budget-rotation','replace_candidate',6,'00000000-0000-0000-0000-000000000006','fp-repair','{"classification":"fidelity_failed","defect_signature":"fidelity/t0"}'),
 ((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'illegal','replace_candidate',10,'00000000-0000-0000-0000-000000000011','fp1','{"classification":"fidelity_failed","candidate_winner_id":"00000000-0000-0000-0000-000000000010","target_id":"t4","sim_account_id":10,"firm":"Apex"}')
ON CONFLICT(plan_id,action_key) DO NOTHING;
INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body)
SELECT 'p-stale',mode,input_as_of,jsonb_set(body,'{freshness}','{"fresh":false,"blockers":["catalog_stale"]}'::jsonb)
  FROM evidence_velocity_plans WHERE plan_hash='p-main';
INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES
((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-stale'),'stale-plan','release_certified',1,'00000000-0000-0000-0000-000000000001','fp1','{"classification":"certified"}');
SQL
must_eq "$(q "SELECT count(*) FROM evidence_velocity_plans WHERE plan_hash='p-main'")" 1
must_eq "$(q "SELECT count(*) FROM evidence_velocity_target_allocations WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main')")" 16
must_eq "$(q "SELECT count(*) FROM evidence_velocity_producer_freshness WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main')")" 3
must_eq "$(q "SELECT count(*) FROM evidence_velocity_actions WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main')")" 8
must_fail q "UPDATE evidence_velocity_plans SET body='{}'::jsonb WHERE plan_hash='p-main'"
must_fail q "UPDATE evidence_velocity_actions SET payload='{}'::jsonb WHERE action_key='release-1'"
must_fail q "UPDATE evidence_velocity_target_allocations SET reason='tampered' WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main') AND target_id='t1' AND lane=1"
must_fail q "UPDATE evidence_velocity_producer_freshness SET is_fresh=false WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main') AND producer='catalog'"
must_fail q "DELETE FROM evidence_velocity_target_allocations WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main') AND target_id='t1' AND lane=1"

# Baseline drift blocks every seat writer before it can change a bench/live row.
must_fail q "SELECT * FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1')"
must_fail q "SELECT * FROM apply_evidence_velocity_replacement((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'replace','00000000-0000-0000-0000-000000000002','t2',3)"
must_eq "$(q "SELECT status||':'||is_enabled::text FROM forward_test_bench b JOIN live_strategies ls ON ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id WHERE b.winner_id='00000000-0000-0000-0000-000000000001' AND b.sim_account_id=1")" testing:true
must_eq "$(q "SELECT count(*) FROM evidence_velocity_actions WHERE action_key IN ('release-1','replace') AND applied_at IS NOT NULL")" 0

# Test-only reconciliation of the deliberately seeded baseline mismatch; migration never does this.
p >/dev/null <<'SQL'
INSERT INTO live_strategies(winner_id,sim_account_id,is_enabled,role,archetype_key)
VALUES('00000000-0000-0000-0000-000000000035',40,true,'bench','arc1');
SQL
q 'SELECT assert_evidence_velocity_clean_baseline()' >/dev/null

# Repair cycles are independent verified observations and cannot silently reset after three.
for n in 1 2 3; do must_eq "$(q "SELECT recorded::text FROM record_evidence_velocity_repair_cycle(1,1,'fp-repair','fidelity/t0','verified_failed','issue-1099-$n')")" true; done
must_eq "$(q "SELECT recorded::text FROM record_evidence_velocity_repair_cycle(1,1,'fp-repair','fidelity/t0','verified_failed','issue-1099-4')")" false
must_eq "$(q "SELECT recorded::text FROM record_evidence_velocity_repair_cycle(1,1,'fp-repair','fidelity/t0','post_budget_rotation','issue-1099-rotate')")" true
must_fail q "UPDATE evidence_velocity_repair_cycles SET outcome='verified_fixed' WHERE durable_issue_reference='issue-1099-1'"

# A stale persisted plan is refused before it can mutate the exact otherwise-certified seat.
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-stale'),'stale-plan')")" false
must_eq "$(q "SELECT detail FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-stale'),'stale-plan')")" 'stale: persisted plan is not write-fresh'

# The advisory transaction lock and the exact seat row lock both reject a concurrent writer.
p >/dev/null <<'SQL' &
BEGIN;
SELECT pg_advisory_xact_lock(1163218053);
SELECT pg_sleep(2);
COMMIT;
SQL
lock_pid=$!
wait_for_lock "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND classid=0 AND objid=1163218053 AND granted)"
must_fail q "SET lock_timeout='50ms'; SELECT * FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1')"
wait "$lock_pid"
p >/dev/null <<'SQL' &
BEGIN;
SELECT id FROM live_strategies WHERE id=1 FOR UPDATE;
SELECT pg_sleep(2);
COMMIT;
SQL
lock_pid=$!
wait_for_lock "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation='live_strategies'::regclass AND mode='RowShareLock' AND granted)"
must_fail q "SET lock_timeout='50ms'; SELECT * FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1')"
wait "$lock_pid"

# Certified release: success, exact retry, stale fingerprint, and open-position refusal.
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1')")" true
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1')")" false
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'stale-fp')")" false
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'open')")" false
must_eq "$(q 'SELECT status FROM forward_test_bench WHERE sim_account_id=1')" retired
must_eq "$(q 'SELECT is_enabled::text FROM live_strategies WHERE id=1')" false

# Replacement is atomic across the two ledgers; duplicate, occupied, and legality failures are non-applied.
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_replacement((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'replace','00000000-0000-0000-0000-000000000002','t2',3)")" true
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_replacement((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'dup','00000000-0000-0000-0000-000000000002','t3',4)")" false
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_replacement((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'occupied','00000000-0000-0000-0000-000000000003','t3',9)")" false
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_replacement((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'illegal','00000000-0000-0000-0000-000000000010','t4',10)")" false
must_eq "$(q "SELECT count(*) FROM forward_test_bench WHERE winner_id='00000000-0000-0000-0000-000000000002' AND sim_account_id=3 AND status='testing'")" 1
must_eq "$(q "SELECT count(*) FROM live_strategies WHERE winner_id='00000000-0000-0000-0000-000000000002' AND sim_account_id=3 AND role='bench' AND is_enabled")" 1
must_eq "$(q "SELECT count(*) FROM evidence_velocity_applied_actions WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main')")" 2
must_eq "$(q "SELECT count(*) FROM evidence_velocity_rollback_manifests WHERE action_id IN (SELECT id FROM evidence_velocity_actions WHERE plan_id=(SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main') AND applied_at IS NOT NULL)")" 2
must_fail q "UPDATE evidence_velocity_applied_actions SET action_fingerprint='tampered' WHERE action_id=(SELECT id FROM evidence_velocity_actions WHERE action_key='release-1')"
must_fail q "UPDATE evidence_velocity_rollback_manifests SET before_state='{}'::jsonb WHERE action_id=(SELECT id FROM evidence_velocity_actions WHERE action_key='release-1')"

# Add nine independently certified rows; existing release+replacement consume two slots, so eight apply and the ninth is refused (>10/day).
p >/dev/null <<'SQL'
INSERT INTO live_strategies(winner_id,sim_account_id,is_enabled,role,archetype_key)
SELECT ('00000000-0000-0000-0000-'||lpad((20+i)::text,12,'0'))::uuid,20+i,true,'bench','arc-cap' FROM generate_series(1,9) i;
INSERT INTO forward_test_bench(winner_id,firm,sim_account_id,status,backtest_expectancy_per_trade,backtest_pa_score_at_enrollment,backtest_eval_score_at_enrollment,backtest_training_end_date,expected_weekly_trades,firms)
SELECT winner_id,'Apex',sim_account_id,'testing',10,10,10,'2026-06-01',14,ARRAY['Apex'] FROM live_strategies WHERE sim_account_id BETWEEN 21 AND 29;
INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload)
SELECT (SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'cap-'||id,'release_certified',id,winner_id,'fp-cap','{"classification":"certified"}'::jsonb FROM live_strategies WHERE sim_account_id BETWEEN 21 AND 29;
SQL
for id in $(q "SELECT id FROM live_strategies WHERE sim_account_id BETWEEN 21 AND 28 ORDER BY id"); do must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'cap-$id')")" true; done
last_id="$(q 'SELECT id FROM live_strategies WHERE sim_account_id=29')"
must_eq "$(q "SELECT applied::text FROM apply_evidence_velocity_release((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'cap-$last_id')")" false

# Immutable manifests restore the exact release when no conflict occurred; changed source state yields a stale rollback refusal.
must_eq "$(q "SELECT rolled_back::text FROM rollback_evidence_velocity_action((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'release-1')")" true
must_eq "$(q 'SELECT status FROM forward_test_bench WHERE sim_account_id=1')" testing
must_eq "$(q 'SELECT is_enabled::text FROM live_strategies WHERE id=1')" true
# The cap intentionally refuses further seat changes; stale rollback is still exercised by modifying the released/replaced current state through an exact fixture write.
p >/dev/null <<'SQL'
UPDATE forward_test_bench SET retire_reason='allocator_rollback' WHERE sim_account_id=6 AND status='retired';
SQL
must_eq "$(q "SELECT rolled_back::text FROM rollback_evidence_velocity_action((SELECT id FROM evidence_velocity_plans WHERE plan_hash='p-main'),'replace')")" false

# The audit is the post-apply inverse check: no duplicate winner, multi-occupancy, or ledger divergence.
must_eq "$(q 'SELECT duplicate_bench_winners||chr(44)||bench_multi_occupancy||chr(44)||duplicate_live_winners||chr(44)||live_multi_occupancy||chr(44)||bench_without_live||chr(44)||live_without_bench||chr(44)||ledger_divergence FROM audit_evidence_velocity_allocator()')" '0,0,0,0,0,0,0'
after_checksum="$(q "SELECT md5(string_agg(x,'|' ORDER BY x)) FROM (SELECT id::text||':'||edge_status||':'||parameters::text x FROM winners WHERE id='00000000-0000-0000-0000-000000000035' UNION ALL SELECT id::text||':'||role FROM sim_accounts WHERE id=40) s")"
must_eq "$after_checksum" "$before_checksum"
echo 'migration writer persistence, locks, caps, inverse audit, and rollback contracts passed on disposable PostgreSQL 16'
