#!/usr/bin/env bash
# Verifies #1238 on an ephemeral postgres:16 container only. Never connects to host postgres.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
AUDIT_MIG="${AUDIT_MIG:-$REPO_ROOT/scripts/migrate_2026-05-26_live_strategies_audit.sql}"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-06_ft_verification_pipeline.sql}"
HARD_MIG="${HARD_MIG:-$REPO_ROOT/scripts/migrate_2026-06-07_ft_p1_hardening.sql}"
PIN_MIG="${PIN_MIG:-$REPO_ROOT/scripts/migrate_2026-06-07_ft_grandfather_winner_pin.sql}"
EVID_MIG="${EVID_MIG:-$REPO_ROOT/scripts/migrate_2026-06-07_ft_verdict_evidence_reset.sql}"
SESSION_MIG="${SESSION_MIG:-$REPO_ROOT/scripts/migrate_2026-06-16_session_aware_verification_guard.sql}"
CAP_MIG="${CAP_MIG:-$REPO_ROOT/scripts/migrate_2026-06-20_promotion_diversity_caps.sql}"
GRANT_MIG="${GRANT_MIG:-$REPO_ROOT/scripts/migrate_2026-07-24_bench_to_live_verdict_grant.sql}"
CONTAINER="${CONTAINER:-vg1238_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-vg1238test}"
DB=vg1238

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok() { echo "  ✓ $*"; PASS=$((PASS+1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
for f in "$AUDIT_MIG" "$MIG" "$HARD_MIG" "$PIN_MIG" "$EVID_MIG" "$SESSION_MIG" "$CAP_MIG" "$GRANT_MIG"; do
  [ -f "$f" ] || die "migration not found: $f"
done

echo "═══ #1238 verdict-grant migration test (ephemeral $IMAGE) ═══"
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# Mandatory DB identity proof before any fixture DDL/write: this is the Docker-only test DB.
echo "DB identity (must be ephemeral $DB, never prod):"
psql_db -c "SELECT current_database(), inet_server_port();" || die "DB identity probe"

# Minimal faithful fixture used by the #485-chain harness, plus #1238-only tables/columns.
psql_db >/dev/null <<'SQL' || die "fixture schema"
CREATE TABLE winners (
  id uuid PRIMARY KEY,
  name varchar,
  created_at timestamp without time zone NOT NULL DEFAULT now(),
  status text,
  instrument_id text,
  parameters jsonb NOT NULL DEFAULT '{}'::jsonb,
  strategy_type_id text
);
CREATE TABLE instruments (id text PRIMARY KEY, symbol text, active boolean NOT NULL DEFAULT true);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  sim_account_id integer,
  role varchar,
  is_enabled boolean NOT NULL DEFAULT false,
  session_start time,
  session_end time,
  trading_days varchar,
  entry_timing_mode varchar NOT NULL DEFAULT 'signal_close',
  max_positions integer,
  contract_size numeric,
  daily_loss_limit numeric,
  max_drawdown numeric,
  verification_pin boolean NOT NULL DEFAULT false,
  inherited_status text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (winner_id, sim_account_id)
);
CREATE TABLE forward_test_bench (
  id serial PRIMARY KEY,
  winner_id uuid,
  sim_account_id integer,
  backtest_training_end_date date,
  status text,
  sim_trade_count integer
);
CREATE TABLE live_positions (id serial PRIMARY KEY, live_strategy_id integer, closed_at timestamp without time zone);
CREATE TABLE sim_accounts (id integer PRIMARY KEY, name text, role text);
CREATE TABLE prop_farm_accounts (sim_account_id integer, status text);
-- Fixture-only table: production supplies this relation as the already-verified floor source.
CREATE TABLE instrument_sl_floor (instrument_id text PRIMARY KEY, min_sl_ticks numeric NOT NULL);
INSERT INTO instruments(id,symbol,active) VALUES ('ES','ES',true);
SQL
ok "fixture schema loaded"

for f in "$AUDIT_MIG" "$MIG" "$HARD_MIG" "$PIN_MIG" "$EVID_MIG" "$SESSION_MIG" "$CAP_MIG" "$GRANT_MIG"; do
  docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$f" >/dev/null 2>&1 || die "migration failed: $f"
done
ok "#375/#485/#492/#520/#530/#641/#724 chain and #1238 migration loaded"

# Enforce the real trigger chain; every verified fixture INSERT is verified-from-birth and disabled.
psql_db >/dev/null <<'SQL' || die "fixture grant data"
UPDATE ft_pipeline_config SET invariant_enforced=true WHERE id=true;
INSERT INTO instrument_sl_floor VALUES ('ES', 8);
INSERT INTO winners(id,name,instrument_id,parameters,strategy_type_id,edge_status) VALUES
 ('11111111-1111-1111-1111-111111111111','W1','ES','{"sl_ticks":10}','orb','edge_validated'),
 ('22222222-2222-2222-2222-222222222222','W2','ES','{"sl_ticks":10}','mean','edge_validated'),
 ('33333333-3333-3333-3333-333333333333','W3','ES','{"sl_ticks":10}','breakout','edge_validated'),
 ('44444444-4444-4444-4444-444444444444','W4','ES','{"sl_ticks":10}','trend','edge_validated'),
 ('55555555-5555-5555-5555-555555555555','W5','ES','{"sl_ticks":10}','range','discovered'),
 ('66666666-6666-6666-6666-666666666666','W6','ES','{"sl_ticks":10}','revert','edge_validated'),
 ('77777777-7777-7777-7777-777777777777','W7','ES','{"sl_ticks":7}','scalp','edge_validated'),
 ('88888888-8888-8888-8888-888888888888','W8','NO_FLOOR','{"sl_ticks":10}','swing','edge_validated'),
 ('99999999-9999-9999-9999-999999999999','W9','ES','{"sl_ticks":10}','other','edge_validated');
INSERT INTO sim_accounts(id,name,role) VALUES
 (100,'bench-100','bench'), (200,'firm-200','copy_master'), (201,'firm-201','copy_master'),
 (202,'firm-202','copy_master'), (203,'firm-203','copy_master'), (204,'firm-204','copy_master'),
 (205,'firm-205','copy_master'), (206,'firm-206','copy_master'), (207,'firm-207','copy_master'),
 (208,'firm-208','copy_master'), (209,'firm-209','copy_master');
INSERT INTO prop_farm_accounts(sim_account_id,status) VALUES
 (200,'funded'),(201,'funded'),(202,'funded'),(203,'funded'),(204,'funded'),(205,'funded'),
 (206,'blown'),(207,'funded'),(208,'funded'),(209,'funded');
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,
                            entry_timing_mode,session_start,session_end,trading_days)
VALUES
 ('11111111-1111-1111-1111-111111111111',100,'bench',false,'execution_verified',now(),'signal_close','09:30','16:00','Mon,Tue,Wed,Thu,Fri'),
 ('33333333-3333-3333-3333-333333333333',100,'bench',false,'execution_verified',now()-interval '40 days','next_bar_open','09:30','16:00','Mon,Tue,Wed,Thu,Fri'),
 ('44444444-4444-4444-4444-444444444444',100,'bench',false,'execution_verified',now(),'signal_close','09:30','16:00','Mon,Tue,Wed,Thu,Fri'),
 ('66666666-6666-6666-6666-666666666666',100,'bench',false,'execution_verified',now(),'signal_close','09:30','16:00','Mon,Tue,Wed,Thu,Fri');
INSERT INTO forward_test_bench(winner_id,sim_account_id,status,sim_trade_count,backtest_training_end_date)
 VALUES ('11111111-1111-1111-1111-111111111111',100,'graduated',42,current_date);
SQL
ok "#1238 fixture data loaded (bench verdict, floor, firm seats, PFA rows)"

# T1 — grant is disabled but verified, provenance/session/audit are copied exactly.
psql_db >/dev/null <<'SQL' || die "T1 happy path"
DO $$
DECLARE r record;
BEGIN
  SELECT * INTO r FROM grant_bench_execution_verdict('11111111-1111-1111-1111-111111111111',200,1,500,1000,'tester','bench verdict') ;
  IF NOT r.granted OR r.live_strategy_id IS NULL THEN RAISE EXCEPTION 'grant did not return granted=true'; END IF;
  IF NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=r.live_strategy_id AND is_enabled=false
                 AND role='live' AND execution_status='execution_verified'
                 AND inherited_status='granted_from_bench' AND session_start='09:30' AND session_end='16:00') THEN
    RAISE EXCEPTION 'granted row did not preserve required state/provenance/window';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM verification_grant_events WHERE target_live_strategy_id=r.live_strategy_id
                 AND actor='tester' AND reason='bench verdict' AND source_bench_status='graduated'
                 AND source_sim_trade_count=42) THEN RAISE EXCEPTION 'grant audit missing or wrong'; END IF;
END $$;
SQL
ok "T1 — happy grant is disabled+verified, copies session/provenance, and audits actor/reason"

# T2 — the existing guarded deploy path alone enables the granted candidate.
psql_db >/dev/null <<'SQL' || die "T2 promote"
DO $$
DECLARE v_id int; v_promoted boolean;
BEGIN
  SELECT id INTO v_id FROM live_strategies WHERE winner_id='11111111-1111-1111-1111-111111111111' AND sim_account_id=200;
  SELECT promoted INTO v_promoted FROM promote_live_strategy(ARRAY[v_id], '11111111-1111-1111-1111-111111111111', 1, 'test');
  IF v_promoted IS DISTINCT FROM true OR NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=v_id AND is_enabled=true AND role='live') THEN
    RAISE EXCEPTION 'promote did not enable granted row';
  END IF;
END $$;
SQL
ok "T2 — promote_live_strategy deploys the granted row through the real trigger chain"

# T3 — risk sizing is non-null and strictly positive.
psql_db >/dev/null <<'SQL' || die "T3 sizing refusal"
DO $$ DECLARE caught int := 0; BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('11111111-1111-1111-1111-111111111111',201,1,NULL,100,'a','r'); EXCEPTION WHEN OTHERS THEN IF SQLERRM LIKE 'verdict-grant refused:%' THEN caught:=caught+1; ELSE RAISE; END IF; END;
  BEGIN PERFORM * FROM grant_bench_execution_verdict('11111111-1111-1111-1111-111111111111',201,1,1,0,'a','r'); EXCEPTION WHEN OTHERS THEN IF SQLERRM LIKE 'verdict-grant refused:%' THEN caught:=caught+1; ELSE RAISE; END IF; END;
  IF caught <> 2 THEN RAISE EXCEPTION 'NULL/zero sizing was not refused'; END IF;
END $$;
SQL
ok "T3 — NULL/zero daily-loss-limit or drawdown is refused"

# T4–T11 — each failure remains a loud, grep-able verdict-grant refusal.
psql_db >/dev/null <<'SQL' || die "T4 no bench verdict"
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('22222222-2222-2222-2222-222222222222',203,1,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%no bench execution_verified verdict for winner%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T4 — absent bench execution_verified verdict is refused"

psql_db >/dev/null <<'SQL' || die "T5 stale verdict"
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('33333333-3333-3333-3333-333333333333',204,1,1,1,'a','r',30); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%stale verdict%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T5 — stale bench verdict is refused"

psql_db >/dev/null <<'SQL' || die "T6 enabled seat"
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,session_start,session_end)
 VALUES ('99999999-9999-9999-9999-999999999999',205,'live',true,'execution_verified',now(),'09:30','16:00');
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('44444444-4444-4444-4444-444444444444',205,1,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%already has an enabled strategy%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T6 — target seat with another enabled strategy is refused"

psql_db >/dev/null <<'SQL' || die "T7 non-edge winner"
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('55555555-5555-5555-5555-555555555555',201,1,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%edge_status=edge_validated%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T7 — non-edge_validated winner is refused"

psql_db >/dev/null <<'SQL' || die "T8 contract size"
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('11111111-1111-1111-1111-111111111111',201,2,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%exactly 1%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T8 — contract_size other than one lot is refused"

psql_db >/dev/null <<'SQL' || die "T9 blown PFA"
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('66666666-6666-6666-6666-666666666666',206,1,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%blown/closed%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T9 — blown prop-farm target is refused"

psql_db >/dev/null <<'SQL' || die "T10 duplicate"
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,session_start,session_end)
 VALUES ('11111111-1111-1111-1111-111111111111',207,'live',false,'execution_verified',now(),'09:30','16:00');
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('11111111-1111-1111-1111-111111111111',207,1,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%row already exists%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T10 — duplicate winner/target row is refused"

psql_db >/dev/null <<'SQL' || die "T11 floor failures"
DO $$ DECLARE caught int := 0; BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('77777777-7777-7777-7777-777777777777',208,1,1,1,'a','r'); EXCEPTION WHEN OTHERS THEN IF SQLERRM LIKE '%stop-loss floor%' THEN caught:=caught+1; ELSE RAISE; END IF; END;
  BEGIN PERFORM * FROM grant_bench_execution_verdict('88888888-8888-8888-8888-888888888888',209,1,1,1,'a','r'); EXCEPTION WHEN OTHERS THEN IF SQLERRM LIKE '%stop-loss floor%' THEN caught:=caught+1; ELSE RAISE; END IF; END;
  IF caught <> 2 THEN RAISE EXCEPTION 'sub-floor/missing-floor cases were not both refused'; END IF;
END $$;
SQL
ok "T11 — sub-floor and missing-floor winners fail closed"

# T12 — idempotent re-apply also executes its structural self-check.
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$GRANT_MIG" >/dev/null 2>&1 || die "T12 grant migration re-apply"
ok "T12 — grant migration re-applies cleanly and self-check passes"

echo "═══ ALL $PASS ASSERTIONS PASSED ═══"
