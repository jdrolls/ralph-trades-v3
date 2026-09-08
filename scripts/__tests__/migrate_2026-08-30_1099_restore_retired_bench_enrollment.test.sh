#!/usr/bin/env bash
# #1099 disposable owner-migration contract. Never contacts host/default PostgreSQL.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C=ft1099_restore_enrollment_test; PW=ft1099; RUNTIME=ralph; RUNTIME_PW=ft1099_runtime
MIG="$ROOT/scripts/migrate_2026-08-30_1099_restore_retired_bench_enrollment.sql"
ALLOC="$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql"
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker rm -f "$C" >/dev/null 2>&1 || true
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
PORT="$(docker port "$C" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[ -n "$PORT" ] && [ "$PORT" != 5432 ] || { echo 'expected dynamic non-5432 fixture port' >&2; exit 1; }
# DB-safety receipt before the role DDL: this is the new disposable container only.
docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'SELECT current_database(), inet_server_port();'
docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE $RUNTIME LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null
eq(){ [ "$1" = "$2" ] || { echo "expected [$2], got [$1]" >&2; exit 1; }; }
use_db(){ DB="$1"; p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }; q(){ docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 -tAq -c "$1"; }; rp(){ docker exec -e PGPASSWORD="$RUNTIME_PW" "$C" psql -X -h 127.0.0.1 -U "$RUNTIME" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }; }
receipt(){ q "SELECT current_database() || '|' || inet_server_port()"; }
state(){ q "SELECT md5(concat_ws('|', (SELECT to_jsonb(b)::text FROM forward_test_bench b WHERE id=479), (SELECT to_jsonb(s)::text FROM live_strategies s WHERE id=629), (SELECT count(*)::text FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1099:%')))"; }
refuse(){ local want="$1" before out rc; before="$(state)"; set +e; out="$(p < "$MIG" 2>&1)"; rc=$?; set -e; [ "$rc" -ne 0 ] || { echo 'expected #1099 refusal' >&2; exit 1; }; printf '%s\n' "$out" | grep -Fq "$want" || { printf '%s\n' "$out" >&2; exit 1; }; eq "$(state)" "$before"; }

# provision <database> [preaudit] creates a fully isolated fixture, prints and verifies
# receipts before fixture DDL/writes, and installs the REAL allocator audit migration.
provision(){
  local db="$1" mode="${2:-clean}"
  # Receipt before CREATE DATABASE: this is the ephemeral container's postgres DB, never host PostgreSQL.
  docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'SELECT current_database(), inet_server_port();'
  docker exec -e PGPASSWORD="$PW" "$C" psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $db" >/dev/null
  use_db "$db"
  echo "fixture host port: $PORT"
  p -c 'SELECT current_database(), inet_server_port();'
  eq "$(receipt)" "$db|5432"
  p >/dev/null <<'SQL'
CREATE TABLE runs(id uuid PRIMARY KEY,backtest_end timestamp NOT NULL);
CREATE TABLE instruments(id text PRIMARY KEY,active boolean NOT NULL);
CREATE TABLE winners(id uuid PRIMARY KEY,run_id uuid NOT NULL REFERENCES runs(id),instrument_id text NOT NULL REFERENCES instruments(id),parameters jsonb NOT NULL DEFAULT '{}'::jsonb,edge_status text NOT NULL CHECK(edge_status IN ('discovered','edge_validated','edge_rejected')),net_profit numeric NOT NULL DEFAULT 1,trials_at_discovery int NOT NULL DEFAULT 1,apex_potential_score numeric,best_session text,trades_per_tradeable_day numeric);
CREATE TABLE sim_accounts(id int PRIMARY KEY,role text NOT NULL CHECK(role IN ('bench','live')),is_active boolean NOT NULL DEFAULT true,name text);
CREATE TABLE prop_farm_accounts(id serial PRIMARY KEY,sim_account_id int NOT NULL,status text NOT NULL);
CREATE TABLE instrument_roll_calendar(instrument_id text NOT NULL,roll_date date NOT NULL);
CREATE TABLE instrument_sl_floor(instrument_id text PRIMARY KEY,min_sl_ticks numeric NOT NULL);
CREATE TABLE forward_test_config(firm text PRIMARY KEY,enabled boolean NOT NULL);
CREATE TABLE forward_test_bench(
 id int PRIMARY KEY,winner_id uuid NOT NULL,firm text NOT NULL,sim_account_id int NOT NULL,
 status text NOT NULL CHECK(status IN ('testing','graduated','retired')),retire_reason text,retired_at timestamp,
 forward_score_pa numeric,forward_score_eval numeric,graduated_pa_at timestamp,graduated_eval_at timestamp,
 backtest_expectancy_per_trade numeric NOT NULL,backtest_pa_score_at_enrollment numeric,backtest_eval_score_at_enrollment numeric,
 backtest_training_end_date timestamp,expected_weekly_trades numeric,firms text[] NOT NULL DEFAULT '{}',
 sim_trade_count int NOT NULL DEFAULT 0,sim_session_count int NOT NULL DEFAULT 0,sim_eligible_session_count int NOT NULL DEFAULT 0,
 last_fill_at timestamp,quarantine_events int NOT NULL DEFAULT 0,dll_breaches int NOT NULL DEFAULT 0,
 enrolled_at timestamp NOT NULL DEFAULT now(),upstream_demoted_at timestamp,
 CONSTRAINT bench_retire_reason_chk CHECK(retire_reason IS NULL OR retire_reason IN ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified'))
);
CREATE TABLE live_strategies(id int PRIMARY KEY,winner_id uuid NOT NULL,sim_account_id int NOT NULL,is_enabled boolean NOT NULL DEFAULT false,role text NOT NULL CHECK(role IN ('bench','live')),archetype_key text,matched_trades int,execution_verified_at timestamp,fail_reason text,execution_status text,t0_count int,last_signal_time timestamp,session_start time,session_end time,created_at timestamp NOT NULL DEFAULT now(),updated_at timestamp NOT NULL DEFAULT now(),UNIQUE(winner_id,sim_account_id));
CREATE TABLE live_positions(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),closed_at timestamp);
CREATE TABLE live_orders(id serial PRIMARY KEY,live_strategy_id int NOT NULL REFERENCES live_strategies(id),filled_quantity int NOT NULL DEFAULT 0);
CREATE TABLE nt_executions(id serial PRIMARY KEY,matched_order_id int REFERENCES live_orders(id),matched_position_id int,reconciled_at timestamp);
CREATE TABLE archetype_verdicts(archetype_key text PRIMARY KEY,execution_fingerprint text NOT NULL,key_schema_version text NOT NULL,fingerprint_schema_version text NOT NULL,pooled_matched int NOT NULL DEFAULT 0,source_run_at timestamp NOT NULL,status text NOT NULL,lifecycle_status text NOT NULL);
CREATE TABLE archetype_catalog_snapshots(id bigserial PRIMARY KEY,is_current boolean NOT NULL,created_at timestamp NOT NULL DEFAULT now());
CREATE TABLE archetype_catalog_targets(snapshot_id bigint NOT NULL REFERENCES archetype_catalog_snapshots(id),target_id text NOT NULL,archetype_key text NOT NULL,execution_fingerprint text NOT NULL,candidate_supply int NOT NULL DEFAULT 0,edge_validated_supply int NOT NULL DEFAULT 0,lifecycle_status text NOT NULL DEFAULT 'candidate_backed',blockers text[] NOT NULL DEFAULT '{}',lane int NOT NULL DEFAULT 0,key_schema_version text NOT NULL DEFAULT 'v1',fingerprint_schema_version text NOT NULL DEFAULT 'v1',PRIMARY KEY(snapshot_id,target_id));
CREATE TABLE evidence_velocity_ledger_reconciliation_decisions (
 decision_key text PRIMARY KEY,repair_phase text NOT NULL CHECK(repair_phase IN ('repair','rollback_test')),
 decision_type text NOT NULL CHECK(decision_type IN ('retire_upstream_demoted','retire_rotated_out','reenable_l2_bench','release_promoted_live')),
 bench_id integer NOT NULL,live_strategy_id integer NOT NULL,winner_id uuid NOT NULL,sim_account_id integer NOT NULL,
 source_evidence jsonb NOT NULL CHECK(jsonb_typeof(source_evidence)='object'),before_state jsonb NOT NULL CHECK(jsonb_typeof(before_state)='object'),after_state jsonb NOT NULL CHECK(jsonb_typeof(after_state)='object'),provenance jsonb NOT NULL CHECK(jsonb_typeof(provenance)='object'),repair_txid bigint NOT NULL DEFAULT txid_current(),repair_actor name NOT NULL DEFAULT current_user,repaired_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE OR REPLACE FUNCTION evidence_velocity_ledger_reconciliation_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'evidence velocity ledger reconciliation decisions are immutable'; END $$;
CREATE TRIGGER trg_evidence_velocity_ledger_reconciliation_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_ledger_reconciliation_decisions FOR EACH ROW EXECUTE FUNCTION evidence_velocity_ledger_reconciliation_immutable();
INSERT INTO runs VALUES('10000000-0000-0000-0000-000000000001','2026-01-01'); INSERT INTO instruments VALUES('NQ',true); INSERT INTO instrument_sl_floor VALUES('NQ',8); INSERT INTO forward_test_config VALUES('apex',true);
INSERT INTO sim_accounts VALUES(138,'bench',true,'SimRalph-117');
INSERT INTO winners VALUES('a170bb16-9753-4e24-b110-d20d20a27125','10000000-0000-0000-0000-000000000001','NQ','{}','edge_validated',1,1,1,'GLOBEX',1);
INSERT INTO forward_test_bench(id,winner_id,firm,sim_account_id,status,retire_reason,retired_at,forward_score_pa,forward_score_eval,graduated_pa_at,graduated_eval_at,backtest_expectancy_per_trade,backtest_pa_score_at_enrollment,backtest_eval_score_at_enrollment,backtest_training_end_date,expected_weekly_trades,firms,sim_trade_count,sim_session_count,sim_eligible_session_count,last_fill_at,quarantine_events,dll_breaches,enrolled_at,upstream_demoted_at) VALUES(479,'a170bb16-9753-4e24-b110-d20d20a27125','apex',138,'retired','rotated_out','2026-08-01',2,3,'2026-07-01','2026-07-02',11.5,22,33,'2026-06-01',7,'{apex}',9,8,7,'2026-08-02',2,1,'2026-07-15','2026-07-03');
INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,archetype_key,matched_trades,execution_verified_at,fail_reason,execution_status,t0_count,last_signal_time,session_start,session_end) VALUES(629,'a170bb16-9753-4e24-b110-d20d20a27125',138,true,'bench','NQ|test',5,NULL,NULL,'verifying',0,'2026-08-02','09:30','16:00');
SQL
  if [ "$mode" = preaudit ]; then
    p >/dev/null <<'SQL'
INSERT INTO sim_accounts(id,role,is_active,name) SELECT x,'bench',true,'extra-'||x FROM generate_series(901,904) x;
INSERT INTO winners(id,run_id,instrument_id,edge_status) SELECT ('00000000-0000-0000-0000-'||lpad(x::text,12,'0'))::uuid,'10000000-0000-0000-0000-000000000001','NQ','edge_validated' FROM generate_series(901,904) x;
INSERT INTO forward_test_bench(id,winner_id,firm,sim_account_id,status,backtest_expectancy_per_trade,backtest_training_end_date,firms) SELECT x,('00000000-0000-0000-0000-'||lpad(x::text,12,'0'))::uuid,'apex',x,'testing',1,'2026-01-01','{apex}' FROM generate_series(901,904) x;
SQL
  fi
  p < "$ALLOC" >/dev/null
  p -c "GRANT ALL ON sim_accounts TO $RUNTIME; GRANT ALL ON evidence_velocity_ledger_reconciliation_decisions TO $RUNTIME; GRANT EXECUTE ON FUNCTION evidence_velocity_ledger_reconciliation_immutable() TO $RUNTIME" >/dev/null
}

provision ft1099_clean
eq "$(q "SELECT concat_ws(',',duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,bench_without_live,live_without_bench,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '0,0,0,0,0,1,0'
ls_before="$(q 'SELECT to_jsonb(live_strategies)::text FROM live_strategies WHERE id=629')"
account_before="$(q 'SELECT to_jsonb(sim_accounts)::text FROM sim_accounts WHERE id=138')"
winner_before="$(q "SELECT to_jsonb(winners)::text FROM winners WHERE id='a170bb16-9753-4e24-b110-d20d20a27125'")"
static_before="$(q "SELECT (to_jsonb(forward_test_bench)-ARRAY['status','retired_at','retire_reason','enrolled_at','forward_score_pa','forward_score_eval','sim_trade_count','sim_session_count','sim_eligible_session_count','last_fill_at','quarantine_events','dll_breaches','graduated_pa_at','graduated_eval_at','upstream_demoted_at'])::text FROM forward_test_bench WHERE id=479")"
p < "$MIG" >/dev/null
eq "$(q "SELECT concat_ws(',',duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,bench_without_live,live_without_bench,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '0,0,0,0,0,0,0'
eq "$(q 'SELECT to_jsonb(live_strategies)::text FROM live_strategies WHERE id=629')" "$ls_before"
eq "$(q 'SELECT to_jsonb(sim_accounts)::text FROM sim_accounts WHERE id=138')" "$account_before"
eq "$(q "SELECT to_jsonb(winners)::text FROM winners WHERE id='a170bb16-9753-4e24-b110-d20d20a27125'")" "$winner_before"
eq "$(q "SELECT (to_jsonb(forward_test_bench)-ARRAY['status','retired_at','retire_reason','enrolled_at','forward_score_pa','forward_score_eval','sim_trade_count','sim_session_count','sim_eligible_session_count','last_fill_at','quarantine_events','dll_breaches','graduated_pa_at','graduated_eval_at','upstream_demoted_at'])::text FROM forward_test_bench WHERE id=479")" "$static_before"
eq "$(q "SELECT status||':'||(retired_at IS NULL)||':'||(retire_reason IS NULL)||':'||(enrolled_at > timestamp '2026-07-15')||':'||(forward_score_pa IS NULL)||':'||(forward_score_eval IS NULL)||':'||sim_trade_count||':'||sim_session_count||':'||sim_eligible_session_count||':'||(last_fill_at IS NULL)||':'||quarantine_events||':'||dll_breaches FROM forward_test_bench WHERE id=479")" 'testing:true:true:true:true:true:0:0:0:true:0:0'
eq "$(q "SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key='1099:bench479:live629' AND decision_type='restore_retired_enrollment' AND source_evidence->>'issue'='1099' AND provenance->>'issue'='1099'")" 1
# Reapply proves exact receipt after-state, not merely key presence.
p < "$MIG" >/dev/null
eq "$(q "SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1099:%'")" 1
# Owner custody, immutable receipt, and runtime denial survive the migration.
if p -c "UPDATE evidence_velocity_ledger_reconciliation_decisions SET provenance='{}' WHERE decision_key='1099:bench479:live629'" >/dev/null 2>&1; then echo 'receipt UPDATE unexpectedly succeeded' >&2; exit 1; fi
eq "$(q "SELECT has_table_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_decisions','SELECT')")" f
eq "$(q "SELECT has_function_privilege('$RUNTIME','public.evidence_velocity_ledger_reconciliation_immutable()','EXECUTE')")" f
if rp -c 'SELECT * FROM evidence_velocity_ledger_reconciliation_decisions' >/dev/null 2>&1; then echo 'runtime receipt SELECT unexpectedly succeeded' >&2; exit 1; fi
echo 'PASS: happy path, static preservation, live JSON preservation, receipt, idempotency, custody'

# Current production-shaped pre-audit must be rejected before any repair mutation.
provision ft1099_preaudit preaudit
eq "$(q "SELECT concat_ws(',',duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,bench_without_live,live_without_bench,ledger_divergence) FROM audit_evidence_velocity_allocator()")" '0,0,0,0,4,1,4'
refuse 'initial audit must be exactly (0,0,0,0,0,1,0)'

# Independent safety preconditions all reject atomically. Their setup is deliberately
# after the real audit installation, so each invokes the actual migration SQL.
provision ft1099_manifest
p -c "UPDATE forward_test_bench SET retire_reason='decay' WHERE id=479" >/dev/null; refuse 'FTB 479 exact identity/retired state drift'
provision ft1099_conflict
p -c "INSERT INTO forward_test_bench(id,winner_id,firm,sim_account_id,status,backtest_expectancy_per_trade,backtest_training_end_date,firms) VALUES(480,'a170bb16-9753-4e24-b110-d20d20a27125','apex',138,'testing',1,'2026-01-01','{apex}')" >/dev/null; refuse '#1099 refused'
provision ft1099_open
p -c 'INSERT INTO live_positions(live_strategy_id,closed_at) VALUES(629,NULL)' >/dev/null; refuse 'target exact/account-wide open position exists'
provision ft1099_prop
p -c "INSERT INTO prop_farm_accounts(sim_account_id,status) VALUES(138,'funded')" >/dev/null; refuse 'target winner/account has a prop-account link'
provision ft1099_occupant
p -c "INSERT INTO winners VALUES('b170bb16-9753-4e24-b110-d20d20a27125','10000000-0000-0000-0000-000000000001','NQ','{}','edge_validated',1,1,1,'GLOBEX',1); INSERT INTO live_strategies(id,winner_id,sim_account_id,is_enabled,role,execution_status) VALUES(630,'b170bb16-9753-4e24-b110-d20d20a27125',138,true,'live','execution_verified')" >/dev/null; refuse '#1099 refused'

# Bounded advisory-lock contention must fail loud without changing the fixture.
provision ft1099_lock
docker exec -e PGPASSWORD="$PW" "$C" sh -c "psql -X -h 127.0.0.1 -U postgres -d ft1099_lock -v ON_ERROR_STOP=1 -c \"BEGIN; SELECT pg_advisory_xact_lock(1163218053); SELECT pg_sleep(4); COMMIT;\"" >/dev/null 2>&1 &
sleep 0.3; refuse 'canceling statement due to lock timeout'; wait
echo 'PASS: pre-audit, manifest, occupancy, position, prop-link, and lock refusals are atomic'
echo 'ALL #1099 RESTORE-RETIRED-ENROLLMENT MIGRATION TESTS PASSED'
