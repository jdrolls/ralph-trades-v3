#!/usr/bin/env bash
# Isolated PostgreSQL behaviour test for issue #1963.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE_MIGRATION="$REPO_ROOT/scripts/migrate_2026-09-16_1943_assignment_authorization.sql"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-09-17_1963_operator_direct.sql"
CONTAINER="operator-direct-1963-test-$$"
HOST_PORT="${FT_1963_TEST_PORT:-55464}"
PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "SKIP: docker unavailable — #1963 database behaviour is unverified."
  exit 0
fi
[ -f "$BASE_MIGRATION" ] || { echo "FAIL: #1943 migration not found"; exit 1; }
[ -f "$MIGRATION" ] || { echo "FAIL: #1963 migration not found"; exit 1; }
psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -Atq -c "$1" 2>&1; }
psql_try() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -Atq -c "$1" 2>&1; }

echo "── booting ephemeral postgres (container=$CONTAINER port=$HOST_PORT) ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=t -e POSTGRES_USER=postgres -e POSTGRES_DB=ralph -p "${HOST_PORT}:5432" postgres:16 >/dev/null || { echo "FAIL: could not start postgres"; exit 1; }
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 && break; sleep 1; done
docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 || { echo "FAIL: postgres never became ready"; exit 1; }

docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -q <<'SQL' >/tmp/operator-direct-1963-schema.log 2>&1
CREATE ROLE ralph LOGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TABLE winners (id uuid PRIMARY KEY,name text,strategy_type_id text,instrument_id text,parameters jsonb,edge_status text,edge_gate_version text,assignment_eligible boolean NOT NULL DEFAULT true,contract_size real DEFAULT 1,base_timeframe text,required_timeframes text[]);
CREATE TABLE sim_accounts (id integer PRIMARY KEY,name text NOT NULL,tradovate_account_id text NOT NULL,environment text DEFAULT 'demo',broker_account_name text,role text DEFAULT 'copy_master',is_active boolean DEFAULT true);
CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY,firm text NOT NULL,account_name text,account_size integer,drawdown_type text,winner_id uuid,sim_account_id integer REFERENCES sim_accounts(id),strategy_type text,instrument text,status text NOT NULL DEFAULT 'eval',apex_trail_type text,eval_start_date timestamp,updated_at timestamp DEFAULT now());
CREATE TABLE live_strategies (id integer PRIMARY KEY,winner_id uuid NOT NULL REFERENCES winners(id),sim_account_id integer NOT NULL REFERENCES sim_accounts(id),is_enabled boolean DEFAULT false,contract_size numeric DEFAULT 1,max_positions integer DEFAULT 1,session_start time,session_end time,trading_days text DEFAULT 'Mon,Tue,Wed,Thu,Fri',daily_loss_limit numeric DEFAULT 500,max_drawdown numeric DEFAULT 2000,execution_status text DEFAULT 'pending',execution_verified_at timestamp,execution_evidence_reset_at timestamp,role text DEFAULT 'live',entry_timing_mode text DEFAULT 'signal_close',executor_revision text DEFAULT 'stable',daily_pnl numeric DEFAULT 0,historical_pnl numeric DEFAULT 0);
CREATE TABLE live_positions (id serial PRIMARY KEY,live_strategy_id integer,closed_at timestamp);
CREATE TABLE live_orders (id serial PRIMARY KEY,live_strategy_id integer,status text);
CREATE TABLE firm_instrument_policy (firm text,symbol text,state text);
CREATE TABLE nt_executions (id serial PRIMARY KEY,account text,instrument text,nt_time timestamp);
CREATE TABLE ft_pipeline_config (id boolean PRIMARY KEY DEFAULT true,invariant_enforced boolean DEFAULT true,grandfather_cutover_at timestamp,grandfather_ttl_days integer DEFAULT 60);
CREATE OR REPLACE FUNCTION live_strategies_verification_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;
CREATE TRIGGER trg_live_strategies_verification_guard BEFORE INSERT OR UPDATE ON live_strategies FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();
INSERT INTO ft_pipeline_config VALUES (true,true,NULL,60);
INSERT INTO winners VALUES
 ('19630000-0000-0000-0000-000000000001','Rejected','orb','ES','{}','edge_rejected','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000002','Validated','orb','ES','{}','edge_validated','edge-2.1',true,1,'1m',ARRAY['1m']);
INSERT INTO sim_accounts VALUES (101,'Master-101','TV101','demo','Broker-101','copy_master',true);
INSERT INTO prop_farm_accounts(firm,account_name,account_size,sim_account_id,status) VALUES ('apex','Follower-101',50000,101,'funded');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,execution_status,role,session_start,session_end)
 VALUES (196301,'19630000-0000-0000-0000-000000000001',101,false,'execution_verified','live','09:30','16:00'),
        (196302,'19630000-0000-0000-0000-000000000002',101,false,'execution_verified','live','09:30','16:00');
SQL
[ ! -s /tmp/operator-direct-1963-schema.log ] && pass "base fixture loaded" || { fail "base fixture failed"; cat /tmp/operator-direct-1963-schema.log; exit 1; }

docker cp "$BASE_MIGRATION" "$CONTAINER:/tmp/base.sql" >/dev/null
docker cp "$MIGRATION" "$CONTAINER:/tmp/migration.sql" >/dev/null
OUT=$(docker exec "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /tmp/base.sql 2>&1)
[ $? -eq 0 ] && pass "#1943 prerequisite migration applied" || { fail "#1943 prerequisite failed: $OUT"; exit 1; }
OUT=$(docker exec "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /tmp/migration.sql 2>&1)
[ $? -eq 0 ] && pass "#1963 migration applied cleanly" || { fail "#1963 migration failed: $OUT"; exit 1; }
OUT=$(docker exec "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /tmp/migration.sql 2>&1)
[ $? -eq 0 ] && pass "migration is safely repeatable" || { fail "migration reapply failed: $OUT"; exit 1; }

[ "$(psql_q "SELECT count(*) FROM live_strategy_gate_taxonomy WHERE gate_class='evidence_lifecycle_assignment' AND operator_direct_allowed")" -ge 9 ] && pass "all evidence gates are direct-authorizable" || fail "evidence taxonomy incomplete"
[ "$(psql_q "SELECT count(*) FROM live_strategy_gate_taxonomy WHERE gate_class='operational' AND NOT operator_direct_allowed")" -ge 4 ] && pass "operational taxonomy is non-waivable" || fail "operational taxonomy incomplete"
[ "$(psql_q "SELECT live_strategy_authorization_gate_codes_valid('operator_direct', ARRAY['winner_edge_unknown','edge_rejection_terminal','execution_status_unknown'])")" = "t" ] && pass "direct tier accepts issue-listed evidence gates" || fail "direct evidence gate validation failed"
[ "$(psql_q "SELECT live_strategy_authorization_gate_codes_valid('operator_direct', ARRAY['broker_not_ready'])")" = "f" ] && pass "direct tier rejects operational gates" || fail "direct tier accepted operational gate"
[ "$(psql_q "SELECT live_strategy_authorization_gate_codes_valid('operator_direct', ARRAY[]::text[])")" = "t" ] && pass "direct tier permits empty warning set" || fail "direct tier rejected empty warning set"

# Existing ordinary semantics remain the two historical gates.
psql_q "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT id,1,'ordinary-1963',winner_id,sim_account_id,ARRAY['edge_rejected'],(SELECT edge_status FROM winners WHERE id=winner_id),execution_status,live_strategy_configuration_snapshot(id),live_strategy_configuration_fingerprint(id),'operator','ordinary compatibility' FROM live_strategies WHERE id=196301;" >/dev/null
[ "$(psql_q "SELECT authorization_tier FROM live_strategy_execution_authorizations WHERE idempotency_key='ordinary-1963'")" = "ordinary_override" ] && pass "legacy grant defaults to ordinary_override" || fail "legacy tier default changed"
OUT=$(psql_try "INSERT INTO live_strategy_execution_authorizations(live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT id,2,'ordinary-bad-1963',winner_id,sim_account_id,ARRAY['edge_status_unknown'],(SELECT edge_status FROM winners WHERE id=winner_id),execution_status,live_strategy_configuration_snapshot(id),live_strategy_configuration_fingerprint(id),'operator','bad ordinary' FROM live_strategies WHERE id=196301;")
[ $? -ne 0 ] && pass "ordinary tier rejects newly direct-only evidence gate" || fail "ordinary tier accepted direct-only evidence gate"

# Direct grants may persist before/without current evidence warnings and make
# the exact authorization revision visible to the shared eligibility result.
psql_q "INSERT INTO live_strategy_execution_authorizations(authorization_tier,live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 'operator_direct',id,1,'direct-empty-1963',winner_id,sim_account_id,ARRAY[]::text[],(SELECT edge_status FROM winners WHERE id=winner_id),execution_status,live_strategy_configuration_snapshot(id),live_strategy_configuration_fingerprint(id),'operator','explicit direct activation' FROM live_strategies WHERE id=196302;" >/dev/null
psql_q "UPDATE live_strategies SET is_enabled=true WHERE id=196302;" >/dev/null
[ "$(psql_q "SELECT live_strategy_entry_eligibility(196302)->>'authorization_tier'")" = "operator_direct" ] && pass "empty direct authorization is active and visible" || fail "empty direct authorization was not active"
[ "$(psql_q "SELECT live_strategy_entry_eligibility(196302)->>'authorization_revision'")" = "1" ] && pass "direct authorization revision is returned" || fail "direct authorization revision missing"
OUT=$(docker exec "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /tmp/migration.sql 2>&1)
[ $? -eq 0 ] && pass "migration reapply remains safe after a direct grant" || { fail "reapply after direct grant failed: $OUT"; exit 1; }

# Exercise the real #1943 promotion trigger, not just the shared policy helper,
# across every issue-listed evidence/lifecycle gate. The direct grant is
# created while disabled; enabling must succeed without rewriting evidence.
OUT=$(psql_try "
INSERT INTO winners(id,name,strategy_type_id,instrument_id,parameters,edge_status,edge_gate_version,assignment_eligible,contract_size,base_timeframe,required_timeframes) VALUES
 ('19630000-0000-0000-0000-000000000010','Edge missing','orb','ES','{}',NULL,'edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000011','Edge rejected','orb','ES','{}','edge_rejected','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000012','Edge terminal','orb','ES','{}','edge_rejected_final','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000013','Edge discovered','orb','ES','{}','discovered','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000014','Assignment ineligible','orb','ES','{}','edge_validated','edge-2.1',false,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000015','Execution pending','orb','ES','{}','edge_validated','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000016','Execution failed','orb','ES','{}','edge_validated','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000017','Execution quarantined','orb','ES','{}','edge_validated','edge-2.1',true,1,'1m',ARRAY['1m']),
 ('19630000-0000-0000-0000-000000000018','Execution unknown','orb','ES','{}','edge_validated','edge-2.1',true,1,'1m',ARRAY['1m']);
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,execution_status,role,session_start,session_end) VALUES
 (196310,'19630000-0000-0000-0000-000000000010',101,false,'execution_verified','live','09:30','16:00'),
 (196311,'19630000-0000-0000-0000-000000000011',101,false,'execution_verified','live','09:30','16:00'),
 (196312,'19630000-0000-0000-0000-000000000012',101,false,'execution_verified','live','09:30','16:00'),
 (196313,'19630000-0000-0000-0000-000000000013',101,false,'execution_verified','live','09:30','16:00'),
 (196314,'19630000-0000-0000-0000-000000000014',101,false,'execution_verified','live','09:30','16:00'),
 (196315,'19630000-0000-0000-0000-000000000015',101,false,'pending','live','09:30','16:00'),
 (196316,'19630000-0000-0000-0000-000000000016',101,false,'exec_failed','live','09:30','16:00'),
 (196317,'19630000-0000-0000-0000-000000000017',101,false,'quarantined','live','09:30','16:00'),
 (196318,'19630000-0000-0000-0000-000000000018',101,false,NULL,'live','09:30','16:00');
INSERT INTO live_strategy_execution_authorizations(
 authorization_tier,live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,
 allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,
 configuration_fingerprint,actor,reason)
SELECT 'operator_direct',ls.id,1,'direct-matrix-'||ls.id,ls.winner_id,ls.sim_account_id,
       ARRAY(SELECT gate FROM unnest(live_strategy_gate_codes(ls.id)) gate
             JOIN live_strategy_gate_taxonomy taxonomy ON taxonomy.gate_code=gate
             WHERE taxonomy.operator_direct_allowed ORDER BY gate),
       w.edge_status,ls.execution_status,live_strategy_configuration_snapshot(ls.id),
       live_strategy_configuration_fingerprint(ls.id),'operator','direct evidence matrix'
  FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id
 WHERE ls.id BETWEEN 196310 AND 196318;
UPDATE live_strategies SET is_enabled=true WHERE id BETWEEN 196310 AND 196318;
")
[ $? -eq 0 ] && pass "real promotion guard admits every direct-authorized evidence state" || fail "direct evidence-state enable matrix failed: $OUT"
[ "$(psql_q "SELECT count(*) FROM live_strategies WHERE id BETWEEN 196310 AND 196318 AND is_enabled")" = "9" ] && pass "all direct evidence-state assignments are enabled" || fail "evidence-state assignment remained disabled"
[ "$(psql_q "SELECT count(*) FROM live_strategy_entry_eligibility(196316) e WHERE e->>'authorization_tier'='operator_direct' AND (e->>'eligible')::boolean")" = "1" ] && pass "failed execution evidence remains eligible only through direct authorization" || fail "failed execution evidence did not use direct authorization"
[ "$(psql_q "SELECT count(*) FROM live_strategy_entry_eligibility(196317) e WHERE e->>'authorization_tier'='operator_direct' AND (e->>'eligible')::boolean")" = "1" ] && pass "quarantined execution evidence remains eligible only through direct authorization" || fail "quarantined execution evidence did not use direct authorization"
[ "$(psql_q "SELECT execution_status FROM live_strategies WHERE id=196316")" = "exec_failed" ] && pass "direct activation did not falsify failed execution evidence" || fail "failed execution evidence was rewritten"

# Drive the actual Bun orchestrator against the isolated database and a Copier
# fixture. No executor is running, so the deterministic expected result is a
# one-second timeout *after* enablement. A replay must retain assignment/auth IDs.
# Give the selected winner a measured stop so the optional floor SELECT really
# runs; this fixture intentionally has no floor table.
psql_q "UPDATE winners SET parameters='{\"sl_ticks\":10}'::jsonb WHERE name='Edge rejected';" >/dev/null
COPIER_XML="${TMPDIR:-/tmp}/operator-direct-1963-$$-$RANDOM.xml"
cat >"$COPIER_XML" <<'XML'
<Workspace><ApexCopierRootNode><Controls><account>Broker-101</account><instrument>ES DEC26</instrument></Controls><Account1><account>Follower-101</account><onoff>true</onoff></Account1></ApexCopierRootNode></Workspace>
XML
set +e
CLI_OUT=$(DATABASE_URL="postgres://postgres:t@127.0.0.1:${HOST_PORT}/ralph" POSTGRES_HOST=127.0.0.1 POSTGRES_PORT="$HOST_PORT" POSTGRES_DB=ralph POSTGRES_USER=postgres POSTGRES_PASSWORD=t \
  "$HOME/.bun/bin/bun" "$REPO_ROOT/scripts/operator-activate.ts" --strategy "Edge rejected" --master "Broker-101" --follower "Follower-101" --firm apex --authorize --replace --timeout-seconds 1 --copier-xml-file "$COPIER_XML")
CLI_RC=$?
set +e
[ "$CLI_RC" -eq 1 ] && [ "$(printf '%s' "$CLI_OUT" | jq -r '.verdict')" = "timeout" ] && [ "$(printf '%s' "$CLI_OUT" | jq -r '.enabled')" = "true" ] && pass "CLI enables exact assignment before bounded ACK timeout" || fail "CLI integration result was unexpected: rc=$CLI_RC output=$CLI_OUT"
[ "$(printf '%s' "$CLI_OUT" | jq -r '.warnings[]?' | rg -c '^stop_floor_proxy:floor_lookup_failed;broker_rejection_risk$')" = "1" ] && pass "missing optional floor table is reported after commit without veto" || fail "missing floor telemetry did not produce a distinct warning: $CLI_OUT"
CLI_ASSIGNMENT=$(printf '%s' "$CLI_OUT" | jq -r '.assignmentId')
CLI_REVISION=$(printf '%s' "$CLI_OUT" | jq -r '.authorizationRevision')
# A prior matching ACK must not satisfy a new invocation/re-enable attempt.
psql_q "INSERT INTO live_strategy_runtime_acknowledgements(live_strategy_id,configuration_fingerprint,authorization_id,authorization_revision,state,observed_at)
 SELECT a.live_strategy_id,a.configuration_fingerprint,a.id,a.authorization_revision,'loaded',now()-interval '1 minute'
 FROM live_strategy_execution_authorizations a WHERE a.live_strategy_id=${CLI_ASSIGNMENT} AND a.revoked_at IS NULL
 ON CONFLICT (live_strategy_id) DO UPDATE SET configuration_fingerprint=excluded.configuration_fingerprint,
 authorization_id=excluded.authorization_id,authorization_revision=excluded.authorization_revision,state=excluded.state,observed_at=excluded.observed_at;" >/dev/null
set +e
CLI_REPLAY=$(DATABASE_URL="postgres://postgres:t@127.0.0.1:${HOST_PORT}/ralph" POSTGRES_HOST=127.0.0.1 POSTGRES_PORT="$HOST_PORT" POSTGRES_DB=ralph POSTGRES_USER=postgres POSTGRES_PASSWORD=t \
  "$HOME/.bun/bin/bun" "$REPO_ROOT/scripts/operator-activate.ts" --strategy "Edge rejected" --master "Broker-101" --follower "Follower-101" --firm apex --authorize --replace --timeout-seconds 1 --copier-xml-file "$COPIER_XML")
CLI_REPLAY_RC=$?
set +e
[ "$CLI_REPLAY_RC" -eq 1 ] && [ "$(printf '%s' "$CLI_REPLAY" | jq -r '.verdict')" = "timeout" ] && [ "$(printf '%s' "$CLI_REPLAY" | jq -r '.runtimeAcknowledged')" = "false" ] && [ "$(printf '%s' "$CLI_REPLAY" | jq -r '.assignmentId')" = "$CLI_ASSIGNMENT" ] && [ "$(printf '%s' "$CLI_REPLAY" | jq -r '.authorizationRevision')" = "$CLI_REVISION" ] && pass "CLI replay is idempotent and rejects stale ACK evidence" || fail "CLI replay changed identity or accepted stale ACK: $CLI_REPLAY"
[ "$(psql_q "SELECT count(*) FROM live_strategy_execution_authorizations WHERE live_strategy_id=${CLI_ASSIGNMENT} AND revoked_at IS NULL")" = "1" ] && pass "CLI replay retains exactly one active authorization" || fail "CLI replay duplicated active authorization"
psql_q "UPDATE live_strategies SET is_enabled=false WHERE id=${CLI_ASSIGNMENT};" >/dev/null
set +e
CLI_REENABLE=$(DATABASE_URL="postgres://postgres:t@127.0.0.1:${HOST_PORT}/ralph" POSTGRES_HOST=127.0.0.1 POSTGRES_PORT="$HOST_PORT" POSTGRES_DB=ralph POSTGRES_USER=postgres POSTGRES_PASSWORD=t \
  "$HOME/.bun/bin/bun" "$REPO_ROOT/scripts/operator-activate.ts" --strategy "Edge rejected" --master "Broker-101" --follower "Follower-101" --firm apex --authorize --replace --timeout-seconds 1 --copier-xml-file "$COPIER_XML")
CLI_REENABLE_RC=$?
set +e
[ "$CLI_REENABLE_RC" -eq 1 ] && [ "$(printf '%s' "$CLI_REENABLE" | jq -r '.enabled')" = "true" ] && [ "$(psql_q "SELECT count(*) FROM live_strategy_operator_events WHERE live_strategy_id=${CLI_ASSIGNMENT} AND action='activate_direct'")" = "2" ] && pass "re-enabling a disabled replay records a fresh deployment event" || fail "re-enable audit was missing: $CLI_REENABLE"
psql_try "UPDATE live_strategies SET is_enabled=false,daily_loss_limit=-10 WHERE id=${CLI_ASSIGNMENT};" >/dev/null
set +e
CLI_CORRUPT=$(DATABASE_URL="postgres://postgres:t@127.0.0.1:${HOST_PORT}/ralph" POSTGRES_HOST=127.0.0.1 POSTGRES_PORT="$HOST_PORT" POSTGRES_DB=ralph POSTGRES_USER=postgres POSTGRES_PASSWORD=t \
  "$HOME/.bun/bin/bun" "$REPO_ROOT/scripts/operator-activate.ts" --strategy "Edge rejected" --master "Broker-101" --follower "Follower-101" --firm apex --authorize --replace --timeout-seconds 1 --copier-xml-file "$COPIER_XML")
CLI_CORRUPT_RC=$?
set +e
[ "$CLI_CORRUPT_RC" -eq 1 ] && [ "$(printf '%s' "$CLI_CORRUPT" | jq -r '.verdict')" = "blocked_operational" ] && [ "$(printf '%s' "$CLI_CORRUPT" | jq -r '.operationalState[]?' | rg -c 'existing daily_loss_limit or max_drawdown cannot be negative')" = "1" ] && [ "$(psql_q "SELECT is_enabled FROM live_strategies WHERE id=${CLI_ASSIGNMENT}")" = "f" ] && pass "legacy replacement rejects corrupt persisted DLL before enablement" || fail "legacy replacement enabled or misclassified corrupt DLL: $CLI_CORRUPT"
psql_q "UPDATE live_strategies SET daily_loss_limit=500 WHERE id=${CLI_ASSIGNMENT};" >/dev/null
rm -f "$COPIER_XML"

OUT=$(psql_try "INSERT INTO live_strategy_execution_authorizations(authorization_tier,live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 'operator_direct',id,2,'direct-operational-1963',winner_id,sim_account_id,ARRAY['broker_not_ready'],(SELECT edge_status FROM winners WHERE id=winner_id),execution_status,live_strategy_configuration_snapshot(id),live_strategy_configuration_fingerprint(id),'operator','bad direct' FROM live_strategies WHERE id=196302;")
[ $? -ne 0 ] && pass "direct authorization rejects operational gate" || fail "direct authorization accepted operational gate"
psql_q "INSERT INTO live_strategy_operator_events(live_strategy_id,action,actor,reason,payload) VALUES (196302,'activate_direct','operator','direct activation','{\"authorization_tier\":\"operator_direct\",\"warnings\":[]}');" >/dev/null
psql_q "INSERT INTO live_strategy_operator_events(live_strategy_id,action,actor,reason,payload) VALUES (196302,'activate_direct_acknowledged','executor','loaded','{\"runtime_acknowledged\":true}');" >/dev/null
psql_q "INSERT INTO live_strategy_operator_events(live_strategy_id,action,actor,reason,payload) VALUES (196302,'activate_direct_timeout','executor','timeout','{\"runtime_acknowledged\":false}');" >/dev/null
[ "$(psql_q "SELECT count(*) FROM live_strategy_operator_events WHERE live_strategy_id=196302 AND action LIKE 'activate_direct%'")" = "3" ] && pass "direct activation outcome vocabulary is appendable" || fail "direct activation event vocabulary missing"
OUT=$(psql_try "UPDATE live_strategy_operator_events SET reason='tampered' WHERE live_strategy_id=196302;")
[ $? -ne 0 ] && pass "direct activation history remains append-only" || fail "direct activation history was mutable"

echo
echo "── #1963 database contract: $PASS passed, $FAIL failed ──"
[ "$FAIL" -eq 0 ] && echo "ALL PASSED — operator-direct authorization verified in isolated PostgreSQL." && exit 0
echo "SOME FAILED"; exit 1
