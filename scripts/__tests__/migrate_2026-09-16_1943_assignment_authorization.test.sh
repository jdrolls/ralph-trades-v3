#!/usr/bin/env bash
# Isolated PostgreSQL behaviour test for issue #1943.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-09-16_1943_assignment_authorization.sql"
CONTAINER="assignment-auth-1943-test-$$"
HOST_PORT="${FT_1943_TEST_PORT:-55463}"
PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "SKIP: docker unavailable — #1943 database behaviour is unverified."
  exit 0
fi
[ -f "$MIGRATION" ] || { echo "FAIL: migration not found"; exit 1; }
psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -Atq -c "$1" 2>&1; }
psql_try() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -Atq -c "$1" 2>&1; }
echo "── booting ephemeral postgres (container=$CONTAINER port=$HOST_PORT) ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=t -e POSTGRES_USER=postgres -e POSTGRES_DB=ralph -p "${HOST_PORT}:5432" postgres:16 >/dev/null || { echo "FAIL: could not start postgres"; exit 1; }
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 && break; sleep 1; done
docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 || { echo "FAIL: postgres never became ready"; exit 1; }
echo "  target database: $(psql_q 'SELECT current_database(), inet_server_port();') (ephemeral)"
docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -q <<'SQL' >/tmp/assignment-auth-1943-schema.log 2>&1
CREATE ROLE ralph LOGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TABLE winners (id uuid PRIMARY KEY,name text,strategy_type_id text,instrument_id text,parameters jsonb,edge_status text NOT NULL,edge_gate_version text,assignment_eligible boolean NOT NULL DEFAULT true,contract_size real DEFAULT 1,base_timeframe text,required_timeframes text[]);
CREATE TABLE sim_accounts (id integer PRIMARY KEY,name text NOT NULL,tradovate_account_id text NOT NULL,environment text DEFAULT 'demo',broker_account_name text,role text DEFAULT 'copy_master',is_active boolean DEFAULT true);
CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY,firm text NOT NULL,account_name text,account_size integer,drawdown_type text,winner_id uuid,sim_account_id integer REFERENCES sim_accounts(id),strategy_type text,instrument text,status text NOT NULL DEFAULT 'eval',apex_trail_type text);
CREATE TABLE live_strategies (id integer PRIMARY KEY,winner_id uuid NOT NULL REFERENCES winners(id),sim_account_id integer NOT NULL REFERENCES sim_accounts(id),is_enabled boolean DEFAULT false,contract_size numeric DEFAULT 1,max_positions integer DEFAULT 1,session_start time,session_end time,trading_days text DEFAULT 'Mon,Tue,Wed,Thu,Fri',daily_loss_limit numeric DEFAULT 500,max_drawdown numeric DEFAULT 2000,execution_status text DEFAULT 'pending',execution_verified_at timestamp,execution_evidence_reset_at timestamp,role text DEFAULT 'live',entry_timing_mode text DEFAULT 'signal_close',executor_revision text DEFAULT 'stable',daily_pnl numeric DEFAULT 0,historical_pnl numeric DEFAULT 0);
CREATE TABLE ft_pipeline_config (id boolean PRIMARY KEY DEFAULT true,invariant_enforced boolean DEFAULT true,grandfather_cutover_at timestamp,grandfather_ttl_days integer DEFAULT 60);
CREATE OR REPLACE FUNCTION live_strategies_verification_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;
CREATE TRIGGER trg_live_strategies_verification_guard BEFORE INSERT OR UPDATE ON live_strategies FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();
INSERT INTO ft_pipeline_config VALUES (true,true,NULL,60);
INSERT INTO winners VALUES ('19430000-0000-0000-0000-000000000001','Rejected','orb','ES','{"sl_ticks":10}','edge_rejected','edge-2.1',true,1,'1m',ARRAY['1m']),('19430000-0000-0000-0000-000000000002','Validated','orb','ES','{"sl_ticks":10}','edge_validated','edge-2.1',true,1,'1m',ARRAY['1m']),('19430000-0000-0000-0000-000000000003','Terminal','orb','ES','{"sl_ticks":10}','edge_rejected_final','edge-2.1',true,1,'1m',ARRAY['1m']);
INSERT INTO sim_accounts VALUES (101,'Master-101','TV101','demo','Broker-101','copy_master',true),(102,'Master-102','TV102','demo','Broker-102','copy_master',true),(103,'Master-103','TV103','demo','Broker-103','copy_master',true),(104,'Master-104','TV104','demo','Broker-104','copy_master',true),(105,'Master-105','TV105','demo','Broker-105','copy_master',true);
INSERT INTO prop_farm_accounts(firm,account_name,account_size,sim_account_id,status) VALUES ('apex','Follower-101',50000,101,'funded'),('apex','Follower-102',50000,102,'funded');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,execution_status,role,session_start,session_end) VALUES (194301,'19430000-0000-0000-0000-000000000001',101,false,'execution_verified','live','09:30','16:00'),(194302,'19430000-0000-0000-0000-000000000002',102,false,'execution_verified','live','09:30','16:00'),(194303,'19430000-0000-0000-0000-000000000001',103,false,'pending','live','09:30','16:00'),(194304,'19430000-0000-0000-0000-000000000003',104,false,'execution_verified','live','09:30','16:00'),(194305,'19430000-0000-0000-0000-000000000001',105,false,'execution_verified','live','09:30','16:00'),(194306,'19430000-0000-0000-0000-000000000001',101,false,'execution_verified','live','09:30','16:00');
SQL
[ ! -s /tmp/assignment-auth-1943-schema.log ] && pass "base fixture loaded" || { fail "base fixture failed"; cat /tmp/assignment-auth-1943-schema.log; exit 1; }
docker cp "$MIGRATION" "$CONTAINER:/tmp/migration.sql" >/dev/null
MIG_OUT=$(docker exec "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /tmp/migration.sql 2>&1)
[ $? -eq 0 ] && pass "migration applied cleanly" || { fail "migration failed: $MIG_OUT"; exit 1; }
MIG_REAPPLY_OUT=$(docker exec "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /tmp/migration.sql 2>&1)
[ $? -eq 0 ] && pass "migration is safely repeatable" || { fail "migration reapply failed: $MIG_REAPPLY_OUT"; exit 1; }
FP=$(psql_q "SELECT live_strategy_configuration_fingerprint(194301);")
SNAP=$(psql_q "SELECT live_strategy_configuration_snapshot(194301);")
echo "$FP" | grep -Eq '^sha256:[0-9a-f]{64}$' && pass "canonical SHA-256 fingerprint emitted" || fail "fingerprint format invalid: $FP"
echo "$SNAP" | grep -q 'active_followers' && pass "snapshot includes active follower route" || fail "snapshot omitted follower route"
AUTH_OUT=$(psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,edge_gate_version,evidence_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT ls.id,1,'req-1943-a',ls.winner_id,ls.sim_account_id,ARRAY['edge_rejected'],w.edge_status,ls.execution_status,w.edge_gate_version,'{}'::jsonb,live_strategy_configuration_snapshot(ls.id),live_strategy_configuration_fingerprint(ls.id),'owner@example','explicit review' FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id WHERE ls.id=194301;")
[ "$(psql_q "SELECT count(*) FROM live_strategy_execution_authorizations WHERE idempotency_key='req-1943-a';")" = "1" ] || { fail "initial authorization insert failed: $AUTH_OUT"; exit 1; }
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194301;")
[ $? -eq 0 ] && pass "exact edge_rejected override permits activation" || fail "valid override was rejected: $OUT"
[ "$(psql_q 'SELECT live_strategy_activation_eligible(194301);')" = "t" ] && pass "strict activation eligibility reports true" || fail "strict activation eligibility false"
[ "$(psql_q 'SELECT live_strategy_entry_eligible(194301);')" = "t" ] && pass "entry wrapper reports active authorized assignment" || fail "entry wrapper false"
psql_q "UPDATE winners SET assignment_eligible=false WHERE id='19430000-0000-0000-0000-000000000002';" >/dev/null
[ "$(psql_q 'SELECT live_strategy_activation_eligible(194302);')" = "f" ] && pass "assignment-ineligible winner blocks strict activation" || fail "assignment-ineligible winner passed strict activation"
psql_q "UPDATE winners SET assignment_eligible=true WHERE id='19430000-0000-0000-0000-000000000002';" >/dev/null
OUT=$(psql_try "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 194301,2,'req-1943-a',winner_id,sim_account_id,ARRAY['edge_rejected'],'edge_rejected','execution_verified',live_strategy_configuration_snapshot(194301),live_strategy_configuration_fingerprint(194301),'owner','duplicate' FROM live_strategies WHERE id=194301;")
[ $? -ne 0 ] && pass "duplicate idempotency key is rejected" || fail "duplicate idempotency key was accepted"
OUT=$(psql_try "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 194302,1,'req-1943-unknown',winner_id,sim_account_id,ARRAY['unknown_gate'],'edge_validated','execution_verified',live_strategy_configuration_snapshot(194302),live_strategy_configuration_fingerprint(194302),'owner','bad' FROM live_strategies WHERE id=194302;")
[ $? -ne 0 ] && pass "unknown gate code is rejected" || fail "unknown gate code was accepted"
AUTH_OUT=$(psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 194303,1,'req-1943-pending',winner_id,sim_account_id,ARRAY['edge_rejected','execution_verification_pending'],'edge_rejected','pending',live_strategy_configuration_snapshot(194303),live_strategy_configuration_fingerprint(194303),'owner','pending review' FROM live_strategies WHERE id=194303;")
[ "$(psql_q "SELECT count(*) FROM live_strategy_execution_authorizations WHERE idempotency_key='req-1943-pending';")" = "1" ] || { fail "pending authorization insert failed: $AUTH_OUT"; exit 1; }
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194303;")
[ $? -eq 0 ] && pass "pending verification override permits exact activation" || fail "pending override rejected: $OUT"
OUT=$(psql_try "UPDATE live_strategies SET execution_status='exec_failed' WHERE id=194303;")
[ $? -eq 0 ] && [ "$(psql_q 'SELECT live_strategy_entry_eligible(194303);')" = "f" ] && pass "failure transition persists and blocks overridden seat" || fail "failure transition was masked or remained eligible: $OUT"
psql_q "UPDATE live_strategies SET execution_status='pending' WHERE id=194303;" >/dev/null
psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 194304,1,'req-1943-terminal',winner_id,sim_account_id,ARRAY['edge_rejected'],'edge_rejected_final','execution_verified',live_strategy_configuration_snapshot(194304),live_strategy_configuration_fingerprint(194304),'owner','terminal review' FROM live_strategies WHERE id=194304;" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194304;")
[ $? -ne 0 ] && pass "terminal edge rejection remains blocked" || fail "terminal edge rejection bypassed guard"

# Expiry is fail-closed at read time and is materialized before a replacement
# grant so the active-assignment uniqueness invariant remains usable.
psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason,expires_at) SELECT 194306,1,'req-1943-expired',winner_id,sim_account_id,ARRAY['edge_rejected'],'edge_rejected','execution_verified',live_strategy_configuration_snapshot(194306),live_strategy_configuration_fingerprint(194306),'owner','expired test',now()-interval '1 minute' FROM live_strategies WHERE id=194306;" >/dev/null
[ "$(psql_q "SELECT (live_strategy_entry_eligibility(194306)->>'authorization_state');")" = "expired" ] && pass "expired authorization is reported as expired" || fail "expired authorization was not reported"
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194306;")
[ $? -ne 0 ] && pass "expired authorization blocks activation" || fail "expired authorization allowed activation"
psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 194306,2,'req-1943-expired-replacement',winner_id,sim_account_id,ARRAY['edge_rejected'],'edge_rejected','execution_verified',live_strategy_configuration_snapshot(194306),live_strategy_configuration_fingerprint(194306),'owner','replacement' FROM live_strategies WHERE id=194306;" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194306;")
[ $? -eq 0 ] && pass "replacement grant supersedes expired authorization" || fail "replacement grant was blocked: $OUT"
psql_q "UPDATE live_strategy_execution_authorizations SET revoked_at=now(),revoked_by='owner@example',revoked_reason='operator revoke' WHERE live_strategy_id=194301;" >/dev/null
psql_q "UPDATE live_strategies SET is_enabled=false WHERE id=194301;" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194301;")
[ $? -ne 0 ] && pass "revoked authorization blocks re-enable" || fail "revoked authorization allowed re-enable"
psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 194301,2,'req-1943-a2',winner_id,sim_account_id,ARRAY['edge_rejected'],'edge_rejected','execution_verified',live_strategy_configuration_snapshot(194301),live_strategy_configuration_fingerprint(194301),'owner','fresh review' FROM live_strategies WHERE id=194301;" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET contract_size=2,is_enabled=true WHERE id=194301;")
[ $? -ne 0 ] && pass "same-request configuration swap fails fingerprint check" || fail "configuration swap bypassed fingerprint"
psql_q "UPDATE ft_pipeline_config SET invariant_enforced=false WHERE id=TRUE;" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=194305;")
[ $? -ne 0 ] && pass "invariant-off prospective activation remains strict" || fail "invariant-off prospective activation bypassed strict policy"
docker exec "$CONTAINER" psql -U postgres -d ralph -q -c "ALTER TABLE live_strategies DISABLE TRIGGER trg_live_strategies_verification_guard; UPDATE live_strategies SET is_enabled=true WHERE id=194305; ALTER TABLE live_strategies ENABLE TRIGGER trg_live_strategies_verification_guard;" >/dev/null 2>&1
[ "$(psql_q 'SELECT live_strategy_entry_eligible(194305);')" = "t" ] && pass "legacy enabled no-history seat remains entry eligible" || fail "legacy continuation was lost"
[ "$(psql_q 'SELECT live_strategy_entry_eligible(194301);')" = "f" ] && pass "authorized seat uses strict state after revoke/mismatch" || fail "revoked history still bypasses strict state"
psql_q "INSERT INTO live_strategy_runtime_acknowledgements(live_strategy_id,configuration_fingerprint,authorization_revision,state,observed_at) VALUES (194303,live_strategy_configuration_fingerprint(194303),1,'loaded',now());" >/dev/null
psql_q "INSERT INTO live_strategy_operator_events(live_strategy_id,action,actor,reason) VALUES (194303,'activate_override','owner@example','test');" >/dev/null
OUT=$(psql_try "SET ROLE ralph; INSERT INTO live_strategy_runtime_acknowledgements(live_strategy_id,configuration_fingerprint,authorization_revision,state,observed_at) SELECT live_strategy_id,configuration_fingerprint,authorization_revision,state,now() FROM live_strategy_runtime_acknowledgements WHERE live_strategy_id=194303 ON CONFLICT (live_strategy_id) DO UPDATE SET observed_at=EXCLUDED.observed_at;")
[ $? -eq 0 ] && [ "$(psql_q 'SELECT count(*) FROM live_strategy_runtime_acknowledgements WHERE live_strategy_id=194303;')" = "1" ] && pass "service role can refresh one bounded runtime acknowledgement" || fail "service-role runtime acknowledgement upsert failed: $OUT"
OUT=$(psql_try "UPDATE live_strategy_operator_events SET reason='changed' WHERE live_strategy_id=194303;")
[ $? -ne 0 ] && pass "operator history is append-only" || fail "operator history updated"
echo
echo "── #1943 database contract: $PASS passed, $FAIL failed ──"
[ "$FAIL" -eq 0 ] && echo "ALL PASSED — assignment authorization verified in isolated PostgreSQL." && exit 0
echo "SOME FAILED"; exit 1
