#!/usr/bin/env bash
# #1112 disposable owner-migration contract. Never contacts host/default PostgreSQL.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C=ft1112_bench_ledger_test; DB=ft1112; PW=ft1112
RUNTIME=ralph; RUNTIME_PW=ft1112_runtime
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
business_checksum(){ q "SELECT md5(concat_ws('|',
  coalesce((SELECT jsonb_agg(to_jsonb(b) ORDER BY b.id)::text FROM forward_test_bench b WHERE b.id IN (109,110,111,112,113,115,126,136,239)),'null'),
  coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY s.id)::text FROM live_strategies s WHERE s.id IN (237,238,239,240,241,244,259,269,381)),'null'),
  coalesce((SELECT jsonb_agg(to_jsonb(a) ORDER BY a.id)::text FROM sim_accounts a WHERE a.id IN (49,50,51,52,53,14,3,42,7)),'null'),
  coalesce((SELECT jsonb_agg(to_jsonb(w) ORDER BY w.id)::text FROM winners w WHERE w.id IN ('19a32192-0b72-42d7-acab-28d400c0cf2c','4133f62e-6429-4061-bfb0-7ffc96a677d1','8b5a8914-60a7-4878-8bca-8df846887f49','da4859fd-7de8-4654-b549-34506965dc2c','b19b669d-0af2-484f-b5e1-87bddb197fee','a6d9c189-d52e-451a-863f-8c3478d722fb','a879aabc-bf1e-43d8-add0-288c61f5097e','03635502-eed5-4ade-b2f2-540e416bd44e','0316d6b2-4cd9-4d3b-8310-779ec212066a')),'null'),
  coalesce((SELECT jsonb_agg(to_jsonb(p) ORDER BY p.id)::text FROM prop_farm_accounts p),'null'),
  coalesce((SELECT jsonb_agg(to_jsonb(p) ORDER BY p.id)::text FROM live_positions p),'null'),
  coalesce((SELECT jsonb_agg(to_jsonb(e) ORDER BY e.id)::text FROM l3_fidelity_events e WHERE e.id=28),'null')))"; }
refuse(){ local want="$1" expected="${2:-0}" before out rc; before="$(business_checksum)"; set +e; out="$(p < "$ROOT/scripts/migrate_2026-07-17_evidence_velocity_bench_reconciliation.sql" 2>&1)"; rc=$?; set -e; [ "$rc" -ne 0 ] || { echo 'expected #1112 migration refusal' >&2; exit 1; }; printf '%s\n' "$out" | grep -Fq "$want" || { printf '%s\n' "$out" >&2; exit 1; }; eq "$(q 'SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions' 2>/dev/null || echo 0)" "$expected"; eq "$(business_checksum)" "$before"; }

# DB-safety receipt before any fixture DDL/write. The published host port is dynamic/non-5432;
# inet_server_port is PostgreSQL's in-container listener, and the database name is disposable.
echo "fixture host port: $PORT"
p -c 'SELECT current_database(), inet_server_port();'
eq "$(q "SELECT current_database() || '|' || inet_server_port()")" 'ft1112|5432'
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
CREATE TABLE forward_test_bench(id int PRIMARY KEY,winner_id uuid NOT NULL,firm text NOT NULL,sim_account_id int NOT NULL,status text NOT NULL CHECK(status IN ('testing','graduated','retired')),retire_reason text,retired_at timestamp,backtest_expectancy_per_trade numeric,backtest_pa_score_at_enrollment numeric,backtest_eval_score_at_enrollment numeric,backtest_training_end_date timestamp,expected_weekly_trades numeric,firms text[] NOT NULL DEFAULT '{}',enrolled_at timestamp NOT NULL DEFAULT now(),CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify')));
CREATE TABLE live_strategies(id int PRIMARY KEY,winner_id uuid NOT NULL,sim_account_id int NOT NULL,is_enabled boolean NOT NULL DEFAULT false,role text NOT NULL CHECK(role IN ('bench','live')),archetype_key text,matched_trades int,execution_verified_at timestamp,fail_reason text,execution_status text,t0_count int,last_signal_time timestamp,session_start time,session_end time,created_at timestamp NOT NULL DEFAULT now(),updated_at timestamp NOT NULL DEFAULT now(),execution_evidence_reset_at timestamp,l3_demoted_at timestamp,l3_demote_reason text,UNIQUE(winner_id,sim_account_id));
CREATE TABLE live_positions(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),closed_at timestamp);
CREATE TABLE live_orders(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),filled_quantity int NOT NULL DEFAULT 0);
CREATE TABLE nt_executions(id serial PRIMARY KEY,matched_order_id int REFERENCES live_orders(id),matched_position_id int,reconciled_at timestamp);
CREATE TABLE archetype_verdicts(archetype_key text PRIMARY KEY,execution_fingerprint text NOT NULL,key_schema_version text NOT NULL,fingerprint_schema_version text NOT NULL,pooled_matched int NOT NULL DEFAULT 0,source_run_at timestamp NOT NULL,status text NOT NULL,lifecycle_status text NOT NULL);
CREATE TABLE archetype_catalog_snapshots(id bigserial PRIMARY KEY,is_current boolean NOT NULL,created_at timestamp NOT NULL DEFAULT now());
CREATE TABLE archetype_catalog_targets(snapshot_id bigint NOT NULL REFERENCES archetype_catalog_snapshots(id),target_id text NOT NULL,archetype_key text NOT NULL,execution_fingerprint text NOT NULL,candidate_supply int NOT NULL DEFAULT 0,edge_validated_supply int NOT NULL DEFAULT 0,lifecycle_status text NOT NULL DEFAULT 'candidate_backed',blockers text[] NOT NULL DEFAULT '{}',lane int NOT NULL DEFAULT 0,key_schema_version text NOT NULL DEFAULT 'v1',fingerprint_schema_version text NOT NULL DEFAULT 'v1',PRIMARY KEY(snapshot_id,target_id));
CREATE TABLE l3_fidelity_events(id bigint PRIMARY KEY,ts timestamp NOT NULL DEFAULT now(),live_strategy_id int,winner_id uuid,verdict text NOT NULL,action text NOT NULL CHECK(action IN ('observed','demoted','deferred_open_position','skipped','healthy','sla_breach','config_error')),t0_count int,t1_count int,t2_count int,matched_trades int,coverage numeric,reason text);
INSERT INTO runs VALUES('10000000-0000-0000-0000-000000000001','2026-06-01'); INSERT INTO instruments VALUES('NQ',true); INSERT INTO instrument_sl_floor VALUES('NQ',8); INSERT INTO forward_test_config VALUES('Apex',true);
INSERT INTO sim_accounts(id,role,is_active,name) SELECT x,'bench',true,'sim-'||x FROM unnest(ARRAY[49,50,51,52,53,14,3,42,7,99]) x;
INSERT INTO winners(id,run_id,instrument_id,edge_status,parameters,net_profit,trials_at_discovery,apex_potential_score,best_session,trades_per_tradeable_day) VALUES
('19a32192-0b72-42d7-acab-28d400c0cf2c','10000000-0000-0000-0000-000000000001','NQ','edge_rejected','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('4133f62e-6429-4061-bfb0-7ffc96a677d1','10000000-0000-0000-0000-000000000001','NQ','edge_rejected','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('8b5a8914-60a7-4878-8bca-8df846887f49','10000000-0000-0000-0000-000000000001','NQ','edge_rejected','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('da4859fd-7de8-4654-b549-34506965dc2c','10000000-0000-0000-0000-000000000001','NQ','edge_rejected','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('b19b669d-0af2-484f-b5e1-87bddb197fee','10000000-0000-0000-0000-000000000001','NQ','edge_rejected','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('a6d9c189-d52e-451a-863f-8c3478d722fb','10000000-0000-0000-0000-000000000001','NQ','edge_validated','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('a879aabc-bf1e-43d8-add0-288c61f5097e','10000000-0000-0000-0000-000000000001','NQ','edge_validated','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('03635502-eed5-4ade-b2f2-540e416bd44e','10000000-0000-0000-0000-000000000001','NQ','edge_validated','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('0316d6b2-4cd9-4d3b-8310-779ec212066a','10000000-0000-0000-0000-000000000001','NQ','edge_validated','{"sl_ticks":8}',1,1,1,'GLOBEX',1),('99999999-0000-0000-0000-000000000999','10000000-0000-0000-0000-000000000001','NQ','edge_validated','{"sl_ticks":8}',1,1,1,'GLOBEX',1);
INSERT INTO forward_test_bench(id,winner_id,firm,sim_account_id,status,firms) VALUES
(109,'19a32192-0b72-42d7-acab-28d400c0cf2c','Apex',49,'testing','{Apex}'),(110,'4133f62e-6429-4061-bfb0-7ffc96a677d1','Apex',50,'testing','{Apex}'),(111,'8b5a8914-60a7-4878-8bca-8df846887f49','Apex',51,'testing','{Apex}'),(112,'da4859fd-7de8-4654-b549-34506965dc2c','Apex',52,'testing','{Apex}'),(113,'b19b669d-0af2-484f-b5e1-87bddb197fee','Apex',53,'testing','{Apex}'),(115,'a6d9c189-d52e-451a-863f-8c3478d722fb','Apex',14,'testing','{Apex}'),(126,'a879aabc-bf1e-43d8-add0-288c61f5097e','Apex',3,'testing','{Apex}'),(136,'03635502-eed5-4ade-b2f2-540e416bd44e','Apex',42,'testing','{Apex}'),(239,'0316d6b2-4cd9-4d3b-8310-779ec212066a','Apex',7,'graduated','{Apex}');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,execution_status,execution_evidence_reset_at,l3_demoted_at,l3_demote_reason) VALUES
(237,'19a32192-0b72-42d7-acab-28d400c0cf2c',49,false,'bench','verifying',NULL,NULL,NULL),(238,'4133f62e-6429-4061-bfb0-7ffc96a677d1',50,false,'bench','verifying',NULL,NULL,NULL),(239,'8b5a8914-60a7-4878-8bca-8df846887f49',51,false,'bench','verifying',NULL,NULL,NULL),(240,'da4859fd-7de8-4654-b549-34506965dc2c',52,false,'bench','verifying',NULL,NULL,NULL),(241,'b19b669d-0af2-484f-b5e1-87bddb197fee',53,false,'bench','verifying',NULL,NULL,NULL),(244,'a6d9c189-d52e-451a-863f-8c3478d722fb',14,false,'bench','verifying',NULL,NULL,NULL),(259,'a879aabc-bf1e-43d8-add0-288c61f5097e',3,false,'bench','verifying','2026-07-15 20:07:25.430599','2026-07-15 20:07:25.430599','L3 monitor demotion'),(269,'03635502-eed5-4ade-b2f2-540e416bd44e',42,false,'bench','verifying',NULL,NULL,NULL),(381,'0316d6b2-4cd9-4d3b-8310-779ec212066a',7,true,'live','execution_verified',NULL,NULL,NULL);
INSERT INTO l3_fidelity_events(id,live_strategy_id,winner_id,verdict,action,reason) VALUES(28,259,'a879aabc-bf1e-43d8-add0-288c61f5097e','verifying','demoted','L3 monitor demotion');
SQL

# Install the real prerequisite audit surface; it must observe, not heal, the deliberate nine-row gap.
p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null
eq "$(q "SELECT concat_ws(',',duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,bench_without_live,live_without_bench,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '0,0,0,0,9,0,9'

# The migration is owner-applied. Pre-existing runtime role ralph receives direct
# default artifact grants so the migration must revoke ralph, not only PUBLIC.
p -c "CREATE ROLE $RUNTIME LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null
p -c "GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON sim_accounts TO $RUNTIME; ALTER DEFAULT PRIVILEGES GRANT ALL PRIVILEGES ON TABLES TO $RUNTIME; ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO $RUNTIME" >/dev/null
eq "$(q "SELECT count(*) FROM pg_roles WHERE rolname='$RUNTIME'")" 1

# Representative loud refusals all occur before their own repair writes.
p -c "UPDATE winners SET edge_status='edge_validated' WHERE id='19a32192-0b72-42d7-acab-28d400c0cf2c'" >/dev/null; refuse 'upstream-demoted winner count drift'; p -c "UPDATE winners SET edge_status='edge_rejected' WHERE id='19a32192-0b72-42d7-acab-28d400c0cf2c'" >/dev/null
p -c "UPDATE forward_test_bench SET status='retired',retire_reason='rotated_out' WHERE id=109" >/dev/null; refuse 'initial audit must be exactly'; p -c "UPDATE forward_test_bench SET status='testing',retire_reason=NULL WHERE id=109" >/dev/null
p -c 'UPDATE sim_accounts SET is_active=false WHERE id=49' >/dev/null; refuse 'target account role/activity drift'; p -c 'UPDATE sim_accounts SET is_active=true WHERE id=49' >/dev/null
p -c "UPDATE forward_test_bench SET retired_at='2026-07-10' WHERE id=109" >/dev/null; refuse 'closed bench manifest identity/state drift'; p -c 'UPDATE forward_test_bench SET retired_at=NULL WHERE id=109' >/dev/null
p -c "UPDATE forward_test_bench SET sim_account_id=99 WHERE id=109" >/dev/null; refuse 'closed bench manifest identity/state drift'; p -c 'UPDATE forward_test_bench SET sim_account_id=49 WHERE id=109' >/dev/null
p -c "UPDATE forward_test_bench SET retire_reason='decay' WHERE id=115" >/dev/null; refuse 'closed bench manifest identity/state drift'; p -c 'UPDATE forward_test_bench SET retire_reason=NULL WHERE id=115' >/dev/null
p -c "INSERT INTO prop_farm_accounts(sim_account_id,status) VALUES(49,'funded')" >/dev/null; refuse 'target has a prop-account link'; p -c 'DELETE FROM prop_farm_accounts WHERE sim_account_id=49' >/dev/null
p -c 'INSERT INTO live_positions(live_strategy_id,closed_at) VALUES(237,NULL)' >/dev/null; refuse 'target exact/account-wide open position exists'; p -c 'DELETE FROM live_positions WHERE live_strategy_id=237' >/dev/null
p -c "INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,execution_status) VALUES(999,'99999999-0000-0000-0000-000000000999',49,true,'live','execution_verified')" >/dev/null; refuse 'competing enabled occupant exists'; p -c 'DELETE FROM live_strategies WHERE id=999' >/dev/null
p -c "UPDATE live_strategies SET l3_demoted_at='2026-07-15 20:07:25.430600' WHERE id=259" >/dev/null; refuse 'L3-demoted bench 259 state drift'; p -c "UPDATE live_strategies SET l3_demoted_at='2026-07-15 20:07:25.430599' WHERE id=259" >/dev/null
p -c "UPDATE live_strategies SET role='bench' WHERE id=381" >/dev/null; refuse 'initial audit must be exactly'; p -c "UPDATE live_strategies SET role='live' WHERE id=381" >/dev/null

# A trigger makes the L3 preservation assertion fail after all nine guarded updates; atomic rollback is observable.
p >/dev/null <<'SQL'
CREATE FUNCTION _1112_late_failure() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.id=259 AND NEW.is_enabled THEN NEW.l3_demote_reason:='tampered'; END IF; RETURN NEW; END $$;
CREATE TRIGGER _1112_late_failure BEFORE UPDATE ON live_strategies FOR EACH ROW EXECUTE FUNCTION _1112_late_failure();
SQL
refuse 'late invariant: L3/evidence fields changed'
eq "$(q "SELECT status||':'||is_enabled FROM forward_test_bench b JOIN live_strategies s ON s.id=259 WHERE b.id=126")" 'testing:false'
p -c 'DROP TRIGGER _1112_late_failure ON live_strategies; DROP FUNCTION _1112_late_failure()' >/dev/null

# Lock contention is a bounded, loud refusal before the successful apply.
docker exec -e PGPASSWORD="$PW" "$C" sh -c "psql -X -h 127.0.0.1 -U postgres -d $DB -v ON_ERROR_STOP=1 -c \"BEGIN; SELECT pg_advisory_xact_lock(1163218053); SELECT pg_sleep(4); COMMIT;\"" >/dev/null 2>&1 &
sleep 0.3; refuse 'canceling statement due to lock timeout'; wait
docker exec -e PGPASSWORD="$PW" "$C" sh -c "psql -X -h 127.0.0.1 -U postgres -d $DB -v ON_ERROR_STOP=1 -c \"BEGIN; SELECT id FROM sim_accounts WHERE id=49 FOR UPDATE; SELECT pg_sleep(4); COMMIT;\"" >/dev/null 2>&1 &
sleep 0.3; refuse 'canceling statement due to lock timeout'; wait
docker exec -e PGPASSWORD="$PW" "$C" sh -c "psql -X -h 127.0.0.1 -U postgres -d $DB -v ON_ERROR_STOP=1 -c \"BEGIN; INSERT INTO prop_farm_accounts(sim_account_id,status) VALUES(49,'funded'); SELECT pg_sleep(4); ROLLBACK;\"" >/dev/null 2>&1 &
sleep 0.3; refuse 'canceling statement due to lock timeout'; wait
docker exec -e PGPASSWORD="$PW" "$C" sh -c "psql -X -h 127.0.0.1 -U postgres -d $DB -v ON_ERROR_STOP=1 -c \"BEGIN; INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,execution_status) VALUES(998,'99999999-0000-0000-0000-000000000999',49,true,'live','execution_verified'); SELECT pg_sleep(4); ROLLBACK;\"" >/dev/null 2>&1 &
sleep 0.3; refuse 'canceling statement due to lock timeout'; wait

p < "$ROOT/scripts/migrate_2026-07-17_evidence_velocity_bench_reconciliation.sql"
eq "$(q 'SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions')" 9
eq "$(q "SELECT concat_ws(',',duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,bench_without_live,live_without_bench,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '0,0,0,0,0,0,0'
eq "$(q "SELECT string_agg(id||':'||status||':'||coalesce(retire_reason,''),',' ORDER BY id) FROM forward_test_bench WHERE id IN (109,110,111,112,113,115,136,239)")" '109:retired:upstream_demoted,110:retired:upstream_demoted,111:retired:upstream_demoted,112:retired:upstream_demoted,113:retired:upstream_demoted,115:retired:rotated_out,136:retired:rotated_out,239:retired:allocator_release_certified'
eq "$(q "SELECT count(*) FROM forward_test_bench WHERE id IN (109,110,111,112,113,115,136,239) AND retired_at IS NOT NULL")" 8
eq "$(q "SELECT is_enabled||':'||execution_status||':'||(l3_demote_reason IS NOT NULL)||':'||(execution_evidence_reset_at='2026-07-15 20:07:25.430599')||':'||(l3_demoted_at='2026-07-15 20:07:25.430599') FROM live_strategies WHERE id=259")" 'true:verifying:true:true:true'
eq "$(q "SELECT role||':'||is_enabled||':'||execution_status FROM live_strategies WHERE id=381")" 'live:true:execution_verified'
checksum="$(q "SELECT md5(string_agg(decision_key||before_state::text||after_state::text,'|' ORDER BY decision_key)) FROM evidence_velocity_ledger_reconciliation_decisions")"

# Each idempotent drift refusal preserves the exact business state it observed.
applied_business_checksum="$(business_checksum)"
p -c "UPDATE sim_accounts SET name='drifted-account' WHERE id=49" >/dev/null; refuse 'exact prior reconciliation state has drifted' 9; p -c "UPDATE sim_accounts SET name='sim-49' WHERE id=49" >/dev/null
p -c "UPDATE winners SET best_session='RTH' WHERE id='19a32192-0b72-42d7-acab-28d400c0cf2c'" >/dev/null; refuse 'exact prior reconciliation state has drifted' 9; p -c "UPDATE winners SET best_session='GLOBEX' WHERE id='19a32192-0b72-42d7-acab-28d400c0cf2c'" >/dev/null
p -c "UPDATE l3_fidelity_events SET live_strategy_id=381,action='observed' WHERE id=28" >/dev/null; refuse 'idempotent L3 event 28 action/seat drift' 9; p -c "UPDATE l3_fidelity_events SET live_strategy_id=259,action='demoted' WHERE id=28" >/dev/null
p -c "UPDATE live_strategies SET execution_evidence_reset_at='2026-07-15 20:07:25.430600' WHERE id=259" >/dev/null; refuse 'idempotent L3 epoch drift' 9; p -c "UPDATE live_strategies SET execution_evidence_reset_at='2026-07-15 20:07:25.430599' WHERE id=259" >/dev/null
eq "$(business_checksum)" "$applied_business_checksum"
p < "$ROOT/scripts/migrate_2026-07-17_evidence_velocity_bench_reconciliation.sql" >/dev/null
eq "$(q "SELECT md5(string_agg(decision_key||before_state::text||after_state::text,'|' ORDER BY decision_key)) FROM evidence_velocity_ledger_reconciliation_decisions")" "$checksum"

# Immutability, owner custody, and no runtime/public artifact access. The
# source-table grant proves the artifact revoke does not restrict app sources.
if p -c "UPDATE evidence_velocity_ledger_reconciliation_decisions SET provenance='{}'::jsonb WHERE decision_key='1112:bench109:live237'" >/dev/null 2>&1; then echo 'immutable UPDATE unexpectedly succeeded' >&2; exit 1; fi
eq "$(q "SELECT concat_ws(',',has_table_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_decisions','SELECT'),has_table_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_decisions','INSERT'),has_table_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_decisions','UPDATE'),has_table_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_decisions','DELETE'),has_table_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_decisions','TRUNCATE'))")" 'f,f,f,f,f'
eq "$(q "SELECT has_function_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_immutable()','EXECUTE')")" f
eq "$(q "SELECT count(*) FROM information_schema.table_privileges WHERE table_schema='public' AND table_name='evidence_velocity_ledger_reconciliation_decisions' AND grantee='PUBLIC'")" 0
eq "$(q "SELECT count(*) FROM information_schema.routine_privileges WHERE routine_schema='public' AND routine_name='evidence_velocity_ledger_reconciliation_immutable' AND grantee='PUBLIC'")" 0
eq "$(q "SELECT tableowner FROM pg_tables WHERE schemaname='public' AND tablename='evidence_velocity_ledger_reconciliation_decisions'")" postgres
eq "$(q "SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid='public.evidence_velocity_ledger_reconciliation_immutable()'::regprocedure")" postgres
eq "$(q "SELECT concat_ws(',',has_table_privilege('$RUNTIME','public.sim_accounts','SELECT'),has_table_privilege('$RUNTIME','public.sim_accounts','INSERT'),has_table_privilege('$RUNTIME','public.sim_accounts','UPDATE'),has_table_privilege('$RUNTIME','public.sim_accounts','DELETE'),has_table_privilege('$RUNTIME','public.sim_accounts','TRUNCATE'))")" 't,t,t,t,t'
if rp -c 'SELECT * FROM evidence_velocity_ledger_reconciliation_decisions' >/dev/null 2>&1; then echo 'runtime SELECT unexpectedly succeeded' >&2; exit 1; fi
rp -c 'SELECT count(*) FROM sim_accounts' >/dev/null

# Test-only rollback transaction: restore only repair-owned fields from immutable snapshots,
# append rollback receipts, prove the historical state, then rollback the transaction itself.
p >/dev/null <<'SQL'
BEGIN;
UPDATE forward_test_bench b SET status=x.before_state->'bench'->>'status',retire_reason=x.before_state->'bench'->>'retire_reason',retired_at=(x.before_state->'bench'->>'retired_at')::timestamp
FROM evidence_velocity_ledger_reconciliation_decisions x WHERE x.bench_id=b.id AND b.id IN (109,110,111,112,113,115,136,239);
UPDATE live_strategies s SET is_enabled=(x.before_state->'live'->>'is_enabled')::boolean
FROM evidence_velocity_ledger_reconciliation_decisions x WHERE x.live_strategy_id=s.id AND s.id=259;
INSERT INTO evidence_velocity_ledger_reconciliation_decisions(decision_key,repair_phase,decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,before_state,after_state,provenance)
SELECT '1112:test-rollback:'||decision_key,'rollback_test',decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,after_state,before_state,jsonb_build_object('test_only',true) FROM evidence_velocity_ledger_reconciliation_decisions;
DO $$ DECLARE a record; BEGIN SELECT * INTO a FROM audit_evidence_velocity_allocator(); IF a.bench_without_live<>9 OR a.ledger_divergence<>9 THEN RAISE EXCEPTION 'test rollback did not restore fixture divergence'; END IF; END $$;
ROLLBACK;
SQL
eq "$(q 'SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions')" 9

# Partial receipts are refused rather than treated as a no-op.
p -c "ALTER TABLE evidence_velocity_ledger_reconciliation_decisions DISABLE TRIGGER USER; DELETE FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key='1112:bench109:live237'; ALTER TABLE evidence_velocity_ledger_reconciliation_decisions ENABLE TRIGGER USER" >/dev/null
refuse 'partial or mismatched prior reconciliation decision set' 8
echo 'PASS: #1112 evidence-velocity bench reconciliation migration contract'
