#!/usr/bin/env bash
# #1212 disposable owner-migration contract. Never contacts host/default PostgreSQL.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C=ft1212_lane_capacity_test; DB=ft1212; PW=ft1212; RUNTIME=ralph; RUNTIME_PW=ft1212_runtime
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker rm -f "$C" >/dev/null 2>&1 || true
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
PORT="$(docker port "$C" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[ -n "$PORT" ] && [ "$PORT" != 5432 ] || { echo 'expected dynamic non-5432 loopback fixture port' >&2; exit 1; }
docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
q(){ docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 -tAq -c "$1"; }
rp(){ docker exec -e PGPASSWORD="$RUNTIME_PW" "$C" psql -X -h 127.0.0.1 -U "$RUNTIME" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
eq(){ [ "$1" = "$2" ] || { echo "expected [$2], got [$1]" >&2; exit 1; }; }
# DB-safety receipt before any fixture DDL/write. Host publication is dynamic/non-5432.
echo "fixture host port: $PORT"
p -c 'SELECT current_database(), inet_server_port();'
eq "$(q "SELECT current_database() || '|' || inet_server_port()")" 'ft1212|5432'

p >/dev/null <<'SQL'
CREATE EXTENSION pgcrypto;
CREATE TABLE runs(id uuid PRIMARY KEY,backtest_end timestamptz NOT NULL);
CREATE TABLE instruments(id text PRIMARY KEY,active boolean NOT NULL);
CREATE TABLE winners(id uuid PRIMARY KEY,run_id uuid REFERENCES runs(id),instrument_id text REFERENCES instruments(id),strategy_type_id text NOT NULL,parameters jsonb NOT NULL DEFAULT '{}'::jsonb,edge_status text NOT NULL DEFAULT 'edge_validated',net_profit numeric NOT NULL DEFAULT 1,trials_at_discovery int NOT NULL DEFAULT 1,apex_potential_score numeric DEFAULT 1,best_session text DEFAULT 'GLOBEX',trades_per_tradeable_day numeric DEFAULT 1,session_verdict_kind text DEFAULT 'discovered',session_grid_version int DEFAULT 1);
CREATE FUNCTION current_session_grid_version() RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT 1';
CREATE TABLE sim_accounts(id int PRIMARY KEY,role text NOT NULL DEFAULT 'bench',is_active boolean NOT NULL DEFAULT true,name text);
CREATE TABLE prop_farm_accounts(id serial PRIMARY KEY,sim_account_id int NOT NULL,status text NOT NULL,winner_id uuid);
CREATE TABLE instrument_roll_calendar(instrument_id text NOT NULL,roll_date date NOT NULL);
CREATE TABLE instrument_sl_floor(instrument_id text PRIMARY KEY,min_sl_ticks numeric NOT NULL);
CREATE TABLE forward_test_config(firm text PRIMARY KEY,enabled boolean NOT NULL);
CREATE TABLE forward_test_bench(id int PRIMARY KEY,winner_id uuid NOT NULL,firm text NOT NULL DEFAULT 'Apex',sim_account_id int NOT NULL,status text NOT NULL CHECK(status IN ('testing','graduated','retired')),retire_reason text,retired_at timestamptz,backtest_expectancy_per_trade numeric,backtest_pa_score_at_enrollment numeric,backtest_eval_score_at_enrollment numeric,backtest_training_end_date timestamptz,expected_weekly_trades numeric,firms text[] NOT NULL DEFAULT '{}',enrolled_at timestamptz NOT NULL DEFAULT now(),CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified','allocator_replacement','allocator_rollback')));
CREATE TABLE live_strategies(id int PRIMARY KEY,winner_id uuid NOT NULL,sim_account_id int NOT NULL,is_enabled boolean NOT NULL DEFAULT false,role text NOT NULL,verification_pin boolean NOT NULL DEFAULT false,archetype_key text,matched_trades int NOT NULL DEFAULT 0,execution_verified_at timestamptz,fail_reason text,execution_status text,t0_count int,last_signal_time timestamptz,session_start time,session_end time,created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),execution_evidence_reset_at timestamptz,l3_demoted_at timestamptz,l3_demote_reason text,unmatched_bt int,unmatched_live int,UNIQUE(winner_id,sim_account_id));
CREATE TABLE live_positions(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),closed_at timestamptz);
CREATE TABLE live_orders(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),filled_quantity int NOT NULL DEFAULT 0);
CREATE TABLE nt_executions(id serial PRIMARY KEY,matched_order_id int REFERENCES live_orders(id),matched_position_id int,reconciled_at timestamptz);
CREATE TABLE live_risk_block_events(id serial PRIMARY KEY,live_strategy_id int,last_blocked_at timestamptz);
CREATE TABLE archetype_verdicts(archetype_key text PRIMARY KEY,execution_fingerprint text NOT NULL,key_schema_version text NOT NULL,fingerprint_schema_version text NOT NULL,pooled_matched int NOT NULL DEFAULT 0,verified_seats int NOT NULL DEFAULT 0,source_run_at timestamptz NOT NULL DEFAULT now(),status text NOT NULL DEFAULT 'archetype_verified',lifecycle_status text NOT NULL DEFAULT 'candidate_backed');
CREATE TABLE archetype_catalog_snapshots(id bigint PRIMARY KEY,is_current boolean NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),snapshot_hash text NOT NULL DEFAULT 'sha256:fixture');
CREATE TABLE archetype_catalog_targets(snapshot_id bigint NOT NULL REFERENCES archetype_catalog_snapshots(id),target_id text NOT NULL,archetype_key text NOT NULL,execution_fingerprint text NOT NULL,candidate_supply int NOT NULL DEFAULT 0,edge_validated_supply int NOT NULL DEFAULT 0,lifecycle_status text NOT NULL DEFAULT 'candidate_backed',blockers text[] NOT NULL DEFAULT '{}',lane int NOT NULL DEFAULT 0,key_schema_version text NOT NULL DEFAULT 'v1',fingerprint_schema_version text NOT NULL DEFAULT 'v1',strategy_type_id text NOT NULL,instrument_id text NOT NULL,target_identity jsonb NOT NULL DEFAULT '{"strategy_type_id":"st","instrument_id":"NQ","contract_scale":"1","bracket_band":"1"}',contract_scale text NOT NULL DEFAULT '1',bracket_band text NOT NULL DEFAULT '1',candidate_winner_ids jsonb NOT NULL DEFAULT '[]',edge_candidate_winner_ids jsonb NOT NULL DEFAULT '[]',identity_unavailable boolean NOT NULL DEFAULT false,PRIMARY KEY(snapshot_id,target_id));
INSERT INTO runs VALUES('10000000-0000-0000-0000-000000000001','2026-01-01'); INSERT INTO instruments VALUES('NQ',true); INSERT INTO instrument_sl_floor VALUES('NQ',1); INSERT INTO forward_test_config VALUES('Apex',true);
SQL
# Install the real #1099 audit surface before seeding the clean paired fixture.
p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null

p >/dev/null <<'SQL'
INSERT INTO archetype_catalog_snapshots(id,is_current,snapshot_hash) VALUES(1,true,'sha256:fixture');
INSERT INTO archetype_catalog_targets(snapshot_id,target_id,archetype_key,execution_fingerprint,key_schema_version,fingerprint_schema_version,strategy_type_id,instrument_id) VALUES
(1,'sha256:4acbf11b673a3e0501c9be80257f3079afd4691636c9b7b82a4fff2dd31cef52','stoch_pop','fp-a','v1','v1','st-a','NQ'),
(1,'sha256:69075e1ffc85c021f448d5a0a6d30bafafbddec99dec71eacce0f2b93adb9684','target-b','fp-b','v1','v1','st-b','NQ'),
(1,'sha256:0cfd49e2be9066e771b7b8759b88fc7957f49a203935372085054acaedb588ed','target-c','fp-c','v1','v1','st-c','NQ'),
(1,'sha256:e693c3852fae00ddfb8443f97438eef61b2408554b15661e749bea83bcd092d7','target-d','fp-d','v1','v1','st-d','NQ');
INSERT INTO archetype_verdicts(archetype_key,execution_fingerprint,key_schema_version,fingerprint_schema_version) VALUES('stoch_pop','fp-a','v1','v1'),('target-b','fp-b','v1','v1'),('target-c','fp-c','v1','v1'),('target-d','fp-d','v1','v1');
INSERT INTO winners(id,run_id,instrument_id,strategy_type_id,parameters) VALUES
('0ae8b0a3-431f-4015-9275-47b2a41f7ad2','10000000-0000-0000-0000-000000000001','NQ','st-a','{"sl_ticks":1}'),('0dbacd8a-c6e1-4377-b8a1-057294b232a3','10000000-0000-0000-0000-000000000001','NQ','st-a','{"sl_ticks":1}'),('39c66bb9-70ef-4cbe-b14d-d55b8d8ad310','10000000-0000-0000-0000-000000000001','NQ','st-a','{"sl_ticks":1}'),('bdb6d021-09e1-4a84-a6cf-3dbaec9f4228','10000000-0000-0000-0000-000000000001','NQ','st-b','{"sl_ticks":1}'),('686818ee-4ea6-49f2-85d6-e999de118f3f','10000000-0000-0000-0000-000000000001','NQ','st-c','{"sl_ticks":1}'),('56fffcd7-1239-4466-a03e-aa9aa996189c','10000000-0000-0000-0000-000000000001','NQ','st-d','{"sl_ticks":1}');
-- Pre-existing ledger divergence (#1216 prod shape): a graduated bench row with NO
-- live seat. The migration must pass it through UNCHANGED, not refuse on it.
INSERT INTO winners(id,run_id,instrument_id,strategy_type_id,parameters) VALUES('77777777-0000-4000-8000-000000000777','10000000-0000-0000-0000-000000000001','NQ','st-orphan','{"sl_ticks":1}');
INSERT INTO forward_test_bench(id,winner_id,sim_account_id,status) VALUES(700,'77777777-0000-4000-8000-000000000777',700,'graduated');
INSERT INTO forward_test_bench(id,winner_id,sim_account_id,status) VALUES(256,'0ae8b0a3-431f-4015-9275-47b2a41f7ad2',48,'testing'),(267,'0dbacd8a-c6e1-4377-b8a1-057294b232a3',38,'testing'),(399,'39c66bb9-70ef-4cbe-b14d-d55b8d8ad310',172,'testing'),(254,'bdb6d021-09e1-4a84-a6cf-3dbaec9f4228',6,'testing'),(334,'686818ee-4ea6-49f2-85d6-e999de118f3f',107,'testing'),(250,'56fffcd7-1239-4466-a03e-aa9aa996189c',20,'testing');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,archetype_key,execution_status,matched_trades) VALUES(382,'0ae8b0a3-431f-4015-9275-47b2a41f7ad2',48,true,'bench','stoch_pop','exec_failed',0),(410,'0dbacd8a-c6e1-4377-b8a1-057294b232a3',38,true,'bench','stoch_pop','exec_failed',0),(542,'39c66bb9-70ef-4cbe-b14d-d55b8d8ad310',172,true,'bench','stoch_pop','verifying',0),(389,'bdb6d021-09e1-4a84-a6cf-3dbaec9f4228',6,true,'bench','target-b','exec_failed',0),(477,'686818ee-4ea6-49f2-85d6-e999de118f3f',107,true,'bench','target-c','verifying',0),(392,'56fffcd7-1239-4466-a03e-aa9aa996189c',20,true,'bench','target-d','exec_failed',0);
WITH seed(target_key,stype,n) AS (VALUES ('stoch_pop','st-a',4),('target-b','st-b',4),('target-c','st-c',4),('target-d','st-d',4)), rows AS (SELECT target_key,stype,(row_number() over())::int AS x FROM seed,generate_series(1,n))
INSERT INTO winners(id,run_id,instrument_id,strategy_type_id,parameters) SELECT ('00000000-0000-4000-8000-'||lpad(x::text,12,'0'))::uuid,'10000000-0000-0000-0000-000000000001','NQ',stype,'{"sl_ticks":1}' FROM rows;
WITH seed(target_key,stype,n) AS (VALUES ('stoch_pop','st-a',4),('target-b','st-b',4),('target-c','st-c',4),('target-d','st-d',4)), rows AS (SELECT target_key,(row_number() over())::int AS x FROM seed,generate_series(1,n))
INSERT INTO forward_test_bench(id,winner_id,sim_account_id,status) SELECT 800+x,('00000000-0000-4000-8000-'||lpad(x::text,12,'0'))::uuid,800+x,'testing' FROM rows;
WITH seed(target_key,stype,n) AS (VALUES ('stoch_pop','st-a',4),('target-b','st-b',4),('target-c','st-c',4),('target-d','st-d',4)), rows AS (SELECT target_key,(row_number() over())::int AS x FROM seed,generate_series(1,n))
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,archetype_key,execution_status,matched_trades) SELECT 900+x,('00000000-0000-4000-8000-'||lpad(x::text,12,'0'))::uuid,800+x,true,'bench',target_key,'verifying',10 FROM rows;
SQL
business_checksum(){ q "SELECT md5(concat_ws('|',coalesce((SELECT jsonb_agg(to_jsonb(b) ORDER BY id)::text FROM forward_test_bench b),'null'),coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY id)::text FROM live_strategies s),'null'),coalesce((SELECT jsonb_agg(to_jsonb(p) ORDER BY id)::text FROM live_positions p),'null')))"; }
refuse(){ local want="$1" before out rc; before="$(business_checksum)"; set +e; out="$(p < "$ROOT/scripts/migrate_2026-07-23_1212_lane_capacity_reconcile.sql" 2>&1)"; rc=$?; set -e; [ "$rc" -ne 0 ] || { echo 'expected #1212 migration refusal' >&2; exit 1; }; printf '%s\n' "$out" | grep -Fq "$want" || { printf '%s\n' "$out" >&2; exit 1; }; eq "$(business_checksum)" "$before"; }
# Each refusal is loud and rolls its transaction back, preserving the business checksum.
p -c 'INSERT INTO live_positions(live_strategy_id,closed_at) VALUES(477,NULL)' >/dev/null; refuse 'open position'; p -c 'DELETE FROM live_positions WHERE live_strategy_id=477' >/dev/null
# Disabling a manifest seat changes that target's lane count, so the earlier fail-closed
# global over-capacity-set check fires before the per-row manifest check ever runs.
p -c 'UPDATE live_strategies SET is_enabled=false WHERE id=389' >/dev/null; refuse 'over-capacity target set mismatch'; p -c 'UPDATE live_strategies SET is_enabled=true WHERE id=389' >/dev/null
p -c "UPDATE live_strategies SET execution_status='execution_verified' WHERE id=542" >/dev/null; refuse 'live identity/state drift'; p -c "UPDATE live_strategies SET execution_status='verifying' WHERE id=542" >/dev/null
# ANY status transition off the pinned probe value refuses — including an exec_failed
# seat recovering to verifying (#1173 transition path), not just graduation.
p -c "UPDATE live_strategies SET execution_status='verifying' WHERE id=392" >/dev/null; refuse 'live identity/state drift'; p -c "UPDATE live_strategies SET execution_status='exec_failed' WHERE id=392" >/dev/null
# A drifted retire-reason closed set (unknown extra literal) refuses before any DROP.
p -c "ALTER TABLE forward_test_bench DROP CONSTRAINT bench_retire_reason_chk; ALTER TABLE forward_test_bench ADD CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified','allocator_replacement','allocator_rollback','mystery_reason'))" >/dev/null
refuse 'closed set drifted'
p -c "ALTER TABLE forward_test_bench DROP CONSTRAINT bench_retire_reason_chk; ALTER TABLE forward_test_bench ADD CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified','allocator_replacement','allocator_rollback'))" >/dev/null
p -c "UPDATE live_strategies SET is_enabled=false WHERE id=901" >/dev/null; refuse 'expected before-count mismatch'; p -c "UPDATE live_strategies SET is_enabled=true WHERE id=901" >/dev/null
p >/dev/null <<'SQL'
INSERT INTO archetype_catalog_targets(snapshot_id,target_id,archetype_key,execution_fingerprint,key_schema_version,fingerprint_schema_version,strategy_type_id,instrument_id) VALUES(1,'sha256:fifth','target-e','fp-e','v1','v1','st-e','NQ'); INSERT INTO archetype_verdicts(archetype_key,execution_fingerprint,key_schema_version,fingerprint_schema_version) VALUES('target-e','fp-e','v1','v1');
INSERT INTO winners(id,run_id,instrument_id,strategy_type_id,parameters) SELECT ('10000000-0000-4000-8000-'||lpad(g::text,12,'0'))::uuid,'10000000-0000-0000-0000-000000000001','NQ','st-e','{"sl_ticks":1}' FROM generate_series(1,5) g;
INSERT INTO forward_test_bench(id,winner_id,sim_account_id,status) SELECT 1100+g,('10000000-0000-4000-8000-'||lpad(g::text,12,'0'))::uuid,1100+g,'testing' FROM generate_series(1,5) g; INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,archetype_key,execution_status) SELECT 1200+g,('10000000-0000-4000-8000-'||lpad(g::text,12,'0'))::uuid,1100+g,true,'bench','target-e','exec_failed' FROM generate_series(1,5) g;
SQL
refuse 'over-capacity target set mismatch'
p -c "DELETE FROM live_strategies WHERE archetype_key='target-e'; DELETE FROM forward_test_bench WHERE id BETWEEN 1101 AND 1105; DELETE FROM winners WHERE strategy_type_id='st-e'; DELETE FROM archetype_verdicts WHERE archetype_key='target-e'; DELETE FROM archetype_catalog_targets WHERE target_id='sha256:fifth'" >/dev/null
# Runtime role exists BEFORE apply (mirrors prod: role ralph pre-exists) so the
# migration's conditional REVOKE actually executes against it.
p -c "CREATE ROLE $RUNTIME LOGIN PASSWORD '$RUNTIME_PW'; GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO $RUNTIME; ALTER DEFAULT PRIVILEGES GRANT ALL PRIVILEGES ON TABLES TO $RUNTIME" >/dev/null
# Happy path and idempotent reapply.
p < "$ROOT/scripts/migrate_2026-07-23_1212_lane_capacity_reconcile.sql"
eq "$(q "SELECT string_agg(target_id||':'||lanes,',' ORDER BY target_id) FROM (SELECT t.target_id,count(ls.id) lanes FROM archetype_catalog_targets t JOIN live_strategies ls ON ls.archetype_key=t.archetype_key AND ls.role='bench' AND ls.is_enabled JOIN winners w ON w.id=ls.winner_id AND w.strategy_type_id=t.strategy_type_id AND w.instrument_id=t.instrument_id JOIN archetype_verdicts v ON v.archetype_key=t.archetype_key AND v.execution_fingerprint=t.execution_fingerprint AND v.key_schema_version=t.key_schema_version AND v.fingerprint_schema_version=t.fingerprint_schema_version WHERE t.snapshot_id=1 GROUP BY t.target_id) x")" "sha256:0cfd49e2be9066e771b7b8759b88fc7957f49a203935372085054acaedb588ed:4,sha256:4acbf11b673a3e0501c9be80257f3079afd4691636c9b7b82a4fff2dd31cef52:4,sha256:69075e1ffc85c021f448d5a0a6d30bafafbddec99dec71eacce0f2b93adb9684:4,sha256:e693c3852fae00ddfb8443f97438eef61b2408554b15661e749bea83bcd092d7:4"
eq "$(q "SELECT count(*) FROM evidence_velocity_lane_reconciliation_decisions WHERE decision_type='retire_over_capacity'")" 6
eq "$(q "SELECT count(*) FROM forward_test_bench WHERE retire_reason='over_capacity_reconcile'")" 6
eq "$(q "SELECT count(*) FROM live_strategies WHERE id IN (382,410,542,389,477,392) AND NOT is_enabled")" 6
# Pre-existing divergence passed through untouched (#1216 pass-through gate).
eq "$(q "SELECT status||'|'||coalesce(retire_reason,'null') FROM forward_test_bench WHERE id=700")" 'graduated|null'
eq "$(q "SELECT bench_without_live||'|'||ledger_divergence FROM audit_evidence_velocity_allocator()")" '1|1'
eq "$(q "SELECT pg_get_constraintdef(oid) LIKE '%over_capacity_reconcile%' FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass AND conname='bench_retire_reason_chk'")" t
applied_checksum="$(business_checksum)"; out="$(p < "$ROOT/scripts/migrate_2026-07-23_1212_lane_capacity_reconcile.sql" 2>&1)"; printf '%s\n' "$out" | grep -Fq '#1212 idempotent'; eq "$(business_checksum)" "$applied_checksum"
# Adversarial drill: the idempotency comparator must NOT be a no-op — post-apply drift
# (a retired seat re-enabled behind the receipts' back) must refuse, and restoring the
# state must return the re-apply to a clean idempotent NOTICE.
p -c 'UPDATE live_strategies SET is_enabled=true WHERE id=382' >/dev/null; refuse 'prior reconciliation state has drifted'; p -c 'UPDATE live_strategies SET is_enabled=false WHERE id=382' >/dev/null
out="$(p < "$ROOT/scripts/migrate_2026-07-23_1212_lane_capacity_reconcile.sql" 2>&1)"; printf '%s\n' "$out" | grep -Fq '#1212 idempotent'; eq "$(business_checksum)" "$applied_checksum"
# Runtime has broad source rights but no receipt mutation rights (revoked by the migration).
if rp -c "INSERT INTO evidence_velocity_lane_reconciliation_decisions(decision_key,repair_phase,decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,before_state,after_state,provenance) VALUES('x','repair','retire_over_capacity',1,1,'00000000-0000-4000-8000-000000000001',1,'{}','{}','{}','{}')" >/dev/null 2>&1; then echo 'runtime INSERT unexpectedly succeeded' >&2; exit 1; fi
if rp -c "UPDATE evidence_velocity_lane_reconciliation_decisions SET repair_phase='repair'" >/dev/null 2>&1; then echo 'runtime UPDATE unexpectedly succeeded' >&2; exit 1; fi
if rp -c "DELETE FROM evidence_velocity_lane_reconciliation_decisions" >/dev/null 2>&1; then echo 'runtime DELETE unexpectedly succeeded' >&2; exit 1; fi
echo 'PASS: #1212 lane-capacity reconciliation migration contract'
