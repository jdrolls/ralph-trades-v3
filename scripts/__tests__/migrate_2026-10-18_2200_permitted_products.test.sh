#!/usr/bin/env bash
# Isolated PostgreSQL behaviour test for issue #2200 (part b): per-firm product
# entitlement + activation gate. Docker-gated; never touches a real database.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
M1943="$REPO_ROOT/scripts/migrate_2026-09-16_1943_assignment_authorization.sql"
M1963="$REPO_ROOT/scripts/migrate_2026-09-17_1963_operator_direct.sql"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-10-18_2200_permitted_products.sql"
CONTAINER="permitted-products-2200-test-$$"
PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "SKIP: docker unavailable — #2200 database behaviour is unverified."
  exit 0
fi
for f in "$M1943" "$M1963" "$MIGRATION"; do [ -f "$f" ] || { echo "FAIL: missing $f"; exit 1; }; done
psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -Atq -c "$1" 2>&1; }
psql_try() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -Atq -c "$1" 2>&1; }
apply() { docker exec -e PGOPTIONS='-c client_min_messages=warning' "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -q -f "$1" 2>&1; }

echo "── booting ephemeral postgres (container=$CONTAINER) ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=t -e POSTGRES_USER=postgres -e POSTGRES_DB=ralph postgres:16 >/dev/null || { echo "FAIL: could not start postgres"; exit 1; }
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 && break; sleep 1; done
sleep 1
docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 || { echo "FAIL: postgres never became ready"; exit 1; }

OUT=$(docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -q <<'SQL' 2>&1
CREATE ROLE ralph LOGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TABLE winners (id uuid PRIMARY KEY,name text,strategy_type_id text,instrument_id text,parameters jsonb,edge_status text,edge_gate_version text,assignment_eligible boolean NOT NULL DEFAULT true,contract_size real DEFAULT 1,base_timeframe text,required_timeframes text[]);
CREATE TABLE sim_accounts (id integer PRIMARY KEY,name text NOT NULL,tradovate_account_id text NOT NULL,environment text DEFAULT 'demo',broker_account_name text,role text DEFAULT 'copy_master',is_active boolean DEFAULT true);
CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY,firm text NOT NULL,account_name text,account_size integer,drawdown_type text,winner_id uuid,sim_account_id integer REFERENCES sim_accounts(id),strategy_type text,instrument text,status text NOT NULL DEFAULT 'eval',apex_trail_type text,eval_start_date timestamp,updated_at timestamp DEFAULT now());
CREATE TABLE live_strategies (id integer PRIMARY KEY,winner_id uuid NOT NULL REFERENCES winners(id),sim_account_id integer NOT NULL REFERENCES sim_accounts(id),is_enabled boolean DEFAULT false,contract_size numeric DEFAULT 1,max_positions integer DEFAULT 1,session_start time,session_end time,trading_days text DEFAULT 'Mon,Tue,Wed,Thu,Fri',daily_loss_limit numeric DEFAULT 500,max_drawdown numeric DEFAULT 2000,execution_status text DEFAULT 'pending',execution_verified_at timestamp,execution_evidence_reset_at timestamp,role text DEFAULT 'live',entry_timing_mode text DEFAULT 'signal_close',executor_revision text DEFAULT 'stable',daily_pnl numeric DEFAULT 0,historical_pnl numeric DEFAULT 0,current_position integer DEFAULT 0,orphan_quarantined_at timestamp);
CREATE TABLE firm_instrument_policy (firm text,symbol text,state text);
CREATE TABLE ft_pipeline_config (id boolean PRIMARY KEY DEFAULT true,invariant_enforced boolean DEFAULT true,grandfather_cutover_at timestamp,grandfather_ttl_days integer DEFAULT 60);
CREATE OR REPLACE FUNCTION live_strategies_verification_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;
CREATE TRIGGER trg_live_strategies_verification_guard BEFORE INSERT OR UPDATE ON live_strategies FOR EACH ROW EXECUTE FUNCTION live_strategies_verification_guard_fn();
INSERT INTO ft_pipeline_config VALUES (true,true,NULL,60);
INSERT INTO firm_instrument_policy VALUES ('tradeify','ZN','disallowed');
INSERT INTO winners(id,name,strategy_type_id,instrument_id,parameters,edge_status,edge_gate_version) VALUES
 ('22000000-0000-0000-0000-00000000000b','ZB','orb','ZB.v.0','{}','edge_validated','edge-2.1'),
 ('22000000-0000-0000-0000-00000000000e','ES','orb','ES.v.0','{}','edge_validated','edge-2.1'),
 ('22000000-0000-0000-0000-00000000000a','ZN','orb','ZN.v.0','{}','edge_validated','edge-2.1'),
 ('22000000-0000-0000-0000-00000000000c','CL','orb','CL.v.0','{}','edge_validated','edge-2.1');
INSERT INTO sim_accounts(id,name,tradovate_account_id,broker_account_name) VALUES
 (101,'SimCT-Bulenox-2','TV101','SimCT-Bulenox-2'),(102,'SimCT-Bulenox-3','TV102','SimCT-Bulenox-3'),
 (103,'SimCT-Tradeify-1','TV103','SimCT-Tradeify-1'),(104,'SimCT-Bulenox-4','TV104','SimCT-Bulenox-4'),
 (105,'SimCT-Apex-1','TV105','SimCT-Apex-1');
INSERT INTO prop_farm_accounts(firm,account_name,account_size,sim_account_id,status) VALUES
 ('bulenox','BX-M103090050562',50000,101,'funded'),
 ('Bulenox','BX103090-OTHER',50000,102,'funded'),
 ('tradeify','TDFY-1',50000,103,'funded'),
 ('bulenox','BX-BLOWN',50000,104,'blown'),
 ('apex','APEX-1',50000,105,'funded');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,execution_status,role) VALUES
 (220001,'22000000-0000-0000-0000-00000000000b',101,false,'execution_verified','live'),
 (220002,'22000000-0000-0000-0000-00000000000e',101,false,'execution_verified','live'),
 (220003,'22000000-0000-0000-0000-00000000000b',102,true ,'execution_verified','live'),
 (220004,'22000000-0000-0000-0000-00000000000a',103,false,'execution_verified','live'),
 (220005,'22000000-0000-0000-0000-00000000000b',104,false,'execution_verified','live'),
 (220006,'22000000-0000-0000-0000-00000000000c',101,false,'execution_verified','live'),
 (220007,'22000000-0000-0000-0000-00000000000e',102,false,'pending','live'),
 (220008,'22000000-0000-0000-0000-00000000000b',105,true ,'execution_verified','live');
SQL
)
[ $? -eq 0 ] && pass "base fixture loaded" || { fail "base fixture failed: $OUT"; exit 1; }

for m in "$M1943" "$M1963"; do
  docker cp "$m" "$CONTAINER:/tmp/$(basename "$m")" >/dev/null
  OUT=$(apply "/tmp/$(basename "$m")") || { fail "prerequisite $(basename "$m") failed: $OUT"; exit 1; }
done
pass "#1943 + #1963 prerequisites applied"
docker cp "$MIGRATION" "$CONTAINER:/tmp/m2200.sql" >/dev/null
OUT=$(apply /tmp/m2200.sql) && pass "#2200 migration applied cleanly" || { fail "#2200 migration failed: $OUT"; exit 1; }
OUT=$(apply /tmp/m2200.sql) && pass "#2200 migration is safely repeatable" || fail "#2200 reapply failed: $OUT"
[ "$(psql_q "SELECT count(*) FROM firm_permitted_products")" = "1" ] && pass "re-apply did not duplicate the seed" || fail "seed duplicated"

denials() { psql_q "SELECT jsonb_array_length(live_strategy_product_permission_denials(winner_id, sim_account_id)) FROM live_strategies WHERE id=$1"; }

# The #1943 activation eligibility contract is NOT redefined by #2200.
[ "$(psql_q "SELECT count(*) FROM pg_proc WHERE proname='live_strategy_activation_eligibility_for_values' AND prosrc LIKE '%product%'")" = "0" ] && pass "activation eligibility body untouched (no product gate inside)" || fail "activation eligibility was modified"
[ "$(psql_q "SELECT live_strategy_activation_eligibility_for_values(220001, jsonb_build_object('is_enabled', TRUE))->>'normal_eligible'")" = "true" ] && pass "eligibility semantics unchanged for a denied seat (gate lives at the edges)" || fail "eligibility changed"

# Denials resolver (what the API pre-check reads).
[ "$(denials 220001)" = "1" ] && pass "ZB on Bulenox follower is denied (1336 shape)" || fail "ZB/Bulenox denials=$(denials 220001)"
[ "$(psql_q "SELECT live_strategy_product_permission_denials(winner_id, sim_account_id)#>>'{0,account_name}' FROM live_strategies WHERE id=220001")" = "BX-M103090050562" ] && pass "denial names the follower" || fail "denial does not name follower"
[ "$(psql_q "SELECT live_strategy_product_permission_denials(winner_id, sim_account_id)#>>'{0,scope}' FROM live_strategies WHERE id=220001")" = "firm" ] && pass "denial scope is firm" || fail "denial scope wrong"
# The exact query api/src/lib/follower-product-guard.ts runs after a prop-farm write.
GUARD_SQL=$(sed -n '/const rows = await q`/,/ORDER BY ls.id/p' "$REPO_ROOT/api/src/lib/follower-product-guard.ts" | sed '1s/.*q`//' | sed "s/\${propFarmAccountId}/(SELECT id FROM prop_farm_accounts WHERE account_name='BX103090-OTHER')/")
[ "$(psql_q "SELECT string_agg(live_strategy_id::text||':'||product_root, ',') FROM ($GUARD_SQL) g")" = "220003:ZB" ] && pass "prop-farm guard query names the enabled denied seat" || fail "guard query wrong: $(psql_q "SELECT count(*) FROM ($GUARD_SQL) g")"
[ "$(denials 220002)" = "0" ] && pass "ES on the same Bulenox master is not denied" || fail "ES denied"
[ "$(denials 220006)" = "0" ] && pass "unknown product (CL on Bulenox) is allowed" || fail "unknown product denied"
[ "$(psql_q "SELECT follower_product_permission('bulenox','x','CL.v.0')->>'scope'")" = "unknown" ] && pass "resolver reports unknown scope" || fail "unknown scope wrong"
[ "$(denials 220004)" = "1" ] && pass "ZN on Tradeify (#1324 ban) is denied" || fail "Tradeify ZN not denied"
[ "$(psql_q "SELECT follower_product_permission('Tradeify',NULL,'ZN.v.0')->>'scope'")" = "firm_instrument_policy" ] && pass "firm_instrument_policy scope reported" || fail "#1324 scope wrong"
[ "$(denials 220005)" = "0" ] && pass "blown follower does not block" || fail "blown follower blocked"
[ "$(psql_q "SELECT live_strategy_authorization_gate_codes_valid('operator_direct', ARRAY['product_not_permissioned'])")" = "f" ] && pass "operator_direct cannot waive product gate" || fail "operator_direct can waive product gate"
[ "$(psql_q "SELECT live_strategy_authorization_gate_codes_valid('ordinary_override', ARRAY['product_not_permissioned'])")" = "f" ] && pass "ordinary_override cannot waive product gate" || fail "ordinary_override can waive product gate"

# Activation edges: enable / enabled INSERT / re-point are refused by name.
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=220001")
if [ $? -ne 0 ] && echo "$OUT" | grep -q "product_not_permissioned"; then pass "direct enable refused with product_not_permissioned"; else fail "direct enable not refused: $OUT"; fi
OUT=$(psql_try "INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,execution_status,role) VALUES (220099,'22000000-0000-0000-0000-00000000000b',101,true,'execution_verified','live')")
if [ $? -ne 0 ] && echo "$OUT" | grep -q "product_not_permissioned"; then pass "enabled INSERT refused"; else fail "enabled INSERT not refused: $OUT"; fi
OUT=$(psql_try "UPDATE live_strategies SET sim_account_id=101 WHERE id=220008")
if [ $? -ne 0 ] && echo "$OUT" | grep -q "product_not_permissioned"; then pass "re-point of an enabled seat onto a denied follower refused"; else fail "re-point not refused: $OUT"; fi
OUT=$(psql_try "UPDATE live_strategies SET role='bench', is_enabled=true WHERE id=220001")
[ $? -eq 0 ] && pass "bench role is not product-gated" || fail "bench enable refused: $OUT"
psql_q "UPDATE live_strategies SET is_enabled=false, role='live' WHERE id=220001" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=220002")
[ $? -eq 0 ] && pass "ES direct enable still allowed" || fail "ES enable refused: $OUT"
# Continuation: an already-enabled denied seat is not disturbed.
OUT=$(psql_try "UPDATE live_strategies SET contract_size=2 WHERE id=220003")
[ $? -eq 0 ] && pass "already-enabled denied seat config update unaffected" || fail "continuation update refused: $OUT"
[ "$(psql_q "SELECT live_strategy_entry_eligibility(220003)->>'eligible'")" = "true" ] && pass "entry (continuation) eligibility unchanged" || fail "entry eligibility changed"

# Security-review regression: an operator_direct-authorized PENDING enabled seat
# must keep accepting executor state writes after a deny row appears for it.
OUT=$(psql_try "INSERT INTO live_strategy_execution_authorizations(authorization_tier,live_strategy_id,authorization_revision,idempotency_key,winner_id,sim_account_id,allowed_gate_codes,edge_status_snapshot,execution_status_snapshot,configuration_snapshot,configuration_fingerprint,actor,reason) SELECT 'operator_direct',id,1,'direct-2200-pending',winner_id,sim_account_id,ARRAY['execution_verification_pending'],'edge_validated',execution_status,live_strategy_configuration_snapshot(id),live_strategy_configuration_fingerprint(id),'operator','pending direct activation' FROM live_strategies WHERE id=220007")
[ $? -eq 0 ] && pass "operator_direct grant for pending seat inserted" || fail "grant insert failed: $OUT"
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=220007")
[ $? -eq 0 ] && pass "pending seat enabled under operator_direct" || fail "pending direct enable failed: $OUT"
OUT=$(psql_try "UPDATE live_strategies SET daily_pnl=12.5 WHERE id=220007")
[ $? -eq 0 ] && pass "executor write succeeds before deny row" || fail "pre-deny executor write failed: $OUT"
psql_q "INSERT INTO firm_permitted_products(firm,product_root,permitted,source,observed_at) VALUES ('bulenox','ES',false,'observed_reject',now())" >/dev/null
[ "$(denials 220007)" = "1" ] && pass "deny row now covers the pending seat" || fail "deny row not effective"
OUT=$(psql_try "UPDATE live_strategies SET daily_pnl=13.75, current_position=1, orphan_quarantined_at=now() WHERE id=220007")
[ $? -eq 0 ] && pass "executor state write on denied override seat succeeds (continuation intact)" || fail "executor write RAISED after deny row: $OUT"
[ "$(psql_q "SELECT live_strategy_entry_eligibility(220007)->>'override_eligible'")" = "true" ] && pass "override entry eligibility unchanged by deny row" || fail "override eligibility changed"
psql_q "UPDATE live_strategies SET is_enabled=false WHERE id=220007" >/dev/null
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=220007")
if [ $? -ne 0 ] && echo "$OUT" | grep -q "product_not_permissioned"; then pass "re-enable of the now-denied seat refused"; else fail "re-enable not refused: $OUT"; fi
psql_q "DELETE FROM firm_permitted_products WHERE product_root='ES'" >/dev/null

# Per-account override wins over the firm default.
psql_q "INSERT INTO firm_permitted_products(firm,account_name,product_root,permitted,source,observed_at) VALUES ('bulenox','bx-m103090050562 ','ZB',true,'operator',now())" >/dev/null
[ "$(denials 220001)" = "0" ] && pass "account-scoped permit overrides the firm denial" || fail "account override ignored"
OUT=$(psql_try "UPDATE live_strategies SET is_enabled=true WHERE id=220001")
[ $? -eq 0 ] && pass "enable allowed once the account is entitled" || fail "entitled enable refused: $OUT"
[ "$(psql_q "SELECT follower_product_permission('bulenox','BX103090-OTHER','ZB.v.0')->>'permitted'")" = "false" ] && pass "override is scoped to its own account" || fail "override leaked to other account"
OUT=$(psql_try "INSERT INTO firm_permitted_products(firm,account_name,product_root,permitted,source,observed_at) VALUES ('bulenox','BX-M103090050562','ZB',false,'observed_reject',now())")
[ $? -ne 0 ] && pass "normalized per-account uniqueness enforced" || fail "duplicate account row accepted"
OUT=$(psql_try "INSERT INTO firm_permitted_products(firm,product_root,permitted,source,observed_at) VALUES ('Bulenox','ZB',false,'operator',now())")
[ $? -ne 0 ] && pass "non-normalized firm rejected" || fail "non-normalized firm accepted"
OUT=$(psql_try "INSERT INTO firm_permitted_products(firm,product_root,permitted,source,observed_at) VALUES ('bulenox','NQ',false,'guess',now())")
[ $? -ne 0 ] && pass "unknown source rejected" || fail "unknown source accepted"

# Grants for the service role.
[ "$(psql_q "SELECT has_table_privilege('ralph','firm_permitted_products','SELECT,INSERT,UPDATE')")" = "t" ] && pass "ralph can read/write firm_permitted_products" || fail "ralph grants missing"
[ "$(psql_q "SELECT has_sequence_privilege('ralph','firm_permitted_products_id_seq','USAGE')")" = "t" ] && pass "ralph sequence grant" || fail "ralph sequence grant missing"

echo "── #2200 permitted-products: PASS=$PASS FAIL=$FAIL ──"
[ "$FAIL" -eq 0 ]
