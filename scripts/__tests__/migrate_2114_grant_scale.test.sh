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
NULLWIN_MIG="${NULLWIN_MIG:-$REPO_ROOT/scripts/migrate_2026-07-28_verdict_grant_null_session_window.sql}"
ISSUE_MIG="${ISSUE_MIG:-$REPO_ROOT/scripts/migrate_2026-10-08_2114_grant_seat_role_and_scale.sql}"
CONTAINER="${CONTAINER:-issue2114_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-vg1238test}"
DB=issue2114

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok() { echo "  ✓ $*"; PASS=$((PASS+1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
for f in "$AUDIT_MIG" "$MIG" "$HARD_MIG" "$PIN_MIG" "$EVID_MIG" "$SESSION_MIG" "$CAP_MIG" "$GRANT_MIG" "$NULLWIN_MIG" "$ISSUE_MIG"; do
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
  current_position numeric,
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
CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY, sim_account_id integer, status text, firm text, account_size integer);
-- Fixture-only table: production supplies this relation as the already-verified floor source.
CREATE TABLE instrument_sl_floor (instrument_id text PRIMARY KEY, min_sl_ticks numeric NOT NULL);
INSERT INTO instruments(id,symbol,active) VALUES ('ES','ES',true);
SQL
ok "fixture schema loaded"

for f in "$AUDIT_MIG" "$MIG" "$HARD_MIG" "$PIN_MIG" "$EVID_MIG" "$SESSION_MIG" "$CAP_MIG" "$GRANT_MIG" "$NULLWIN_MIG" "$ISSUE_MIG"; do
  docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$f" >/dev/null 2>&1 || die "migration failed: $f"
done
ok "#375/#485/#492/#520/#530/#641/#724 chain and the #1238 + #1304 migrations loaded"
LIMITS_COUNT_BEFORE="$(psql_db -Atc "SELECT count(*) FROM firm_contract_limits")" || die "read initial #2114 seed count"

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
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%no bench-seat execution_verified verdict for winner%' THEN RAISE; END IF; END;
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

# ── #1304 fixture: a NULL/NULL bench verdict and a half-open one. ────────────
# NULL/NULL is the executor's default window (get_session_config -> RTH 09:30-16:00 ET),
# which is how 13 of 18 execution_verified bench rows are stored in production.
psql_db >/dev/null <<'SQL' || die "#1304 fixture data"
INSERT INTO winners(id,name,instrument_id,parameters,strategy_type_id,edge_status) VALUES
 ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','W10-nullwin','ES','{"sl_ticks":10}','globex','edge_validated'),
 ('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb','W11-halfopen','ES','{"sl_ticks":10}','halfopen','edge_validated');
INSERT INTO sim_accounts(id,name,role) VALUES (210,'firm-210','copy_master'), (211,'firm-211','copy_master');
INSERT INTO prop_farm_accounts(sim_account_id,status) VALUES (210,'funded'),(211,'funded');
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,
                            entry_timing_mode,session_start,session_end,trading_days)
VALUES
 ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',100,'bench',false,'execution_verified',now(),'signal_close',NULL,NULL,'Mon,Tue,Wed,Thu,Fri'),
 ('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',100,'bench',false,'execution_verified',now(),'signal_close','09:30',NULL,'Mon,Tue,Wed,Thu,Fri');
SQL
ok "#1304 fixture data loaded (NULL/NULL and half-open bench verdicts)"

# T13 — #1304: a NULL/NULL verdict grants, carries NULL forward, and audits NULL.
# The audit assertion is load-bearing: verification_grant_events.session_start/end were
# NOT NULL under #1238, so without the DROP NOT NULL this INSERT would abort the grant.
psql_db >/dev/null <<'SQL' || die "T13 NULL/NULL grant"
DO $$
DECLARE r record;
BEGIN
  SELECT * INTO r FROM grant_bench_execution_verdict('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',210,1,500,1000,'tester','globex verdict');
  IF NOT r.granted OR r.live_strategy_id IS NULL THEN RAISE EXCEPTION 'NULL/NULL verdict was not granted'; END IF;
  IF r.detail NOT LIKE '%NULL/NULL (executor default RTH 09:30-16:00 ET)%' THEN
    RAISE EXCEPTION 'detail did not name the default window: %', r.detail;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=r.live_strategy_id AND is_enabled=false
                 AND role='live' AND execution_status='execution_verified'
                 AND inherited_status='granted_from_bench'
                 AND session_start IS NULL AND session_end IS NULL) THEN
    RAISE EXCEPTION 'granted row did not carry the NULL/NULL window forward verbatim';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM verification_grant_events WHERE target_live_strategy_id=r.live_strategy_id
                 AND session_start IS NULL AND session_end IS NULL AND actor='tester') THEN
    RAISE EXCEPTION 'grant audit row missing or did not record the NULL window';
  END IF;
END $$;
SQL
ok "T13 — NULL/NULL verdict grants, carries the window forward, and audits it as NULL"

# T14 — a half-open window is corruption, not a default, and stays refused.
psql_db >/dev/null <<'SQL' || die "T14 half-open window"
DO $$ BEGIN
  BEGIN PERFORM * FROM grant_bench_execution_verdict('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',211,1,1,1,'a','r'); RAISE EXCEPTION 'not refused';
  EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%half-open session window%' THEN RAISE; END IF; END;
END $$;
SQL
ok "T14 — half-open session window (one NULL bound) is refused"

# T15 — the guarded deploy path enables a NULL/NULL granted row (money-path parity with
# the three NULL/NULL seats already enabled in production).
psql_db >/dev/null <<'SQL' || die "T15 promote NULL/NULL"
DO $$
DECLARE v_id int; v_promoted boolean;
BEGIN
  SELECT id INTO v_id FROM live_strategies WHERE winner_id='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa' AND sim_account_id=210;
  SELECT promoted INTO v_promoted FROM promote_live_strategy(ARRAY[v_id], 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 1, 'test');
  IF v_promoted IS DISTINCT FROM true OR NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=v_id AND is_enabled=true AND role='live') THEN
    RAISE EXCEPTION 'promote did not enable the NULL/NULL granted row';
  END IF;
END $$;
SQL
ok "T15 — promote_live_strategy deploys the NULL/NULL granted row"

# T12 — idempotent re-apply also executes each structural self-check. Re-applied in CHAIN
# ORDER on purpose: #1238 CREATE OR REPLACEs the function, so re-running it alone would
# reinstate the NULL-window refusal #1304 removes. The post-check proves the tail wins.
for f in "$GRANT_MIG" "$NULLWIN_MIG" "$ISSUE_MIG"; do
  docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$f" >/dev/null 2>&1 || die "T12 migration re-apply: $f"
done
psql_db >/dev/null <<'SQL' || die "T12 post-reapply state"
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_proc WHERE proname='grant_bench_execution_verdict'
             AND prosrc LIKE '%has no complete session window%') THEN
    RAISE EXCEPTION 're-applying the chain reinstated the #1304 NULL-window refusal';
  END IF;
  IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='verification_grant_events'
             AND column_name IN ('session_start','session_end') AND is_nullable='NO') THEN
    RAISE EXCEPTION 're-applying the chain restored NOT NULL on the audit session columns';
  END IF;
END $$;
SQL
ok "T12 — #1238+#1304 re-apply cleanly in chain order and the #1304 tail wins"
[[ "$(psql_db -Atc "SELECT count(*) FROM firm_contract_limits")" == "$LIMITS_COUNT_BEFORE" ]] || die "#2114 re-apply changed firm-contract-limit seed count"
ok "#2114 re-apply preserves firm-contract-limit seed count"

# #2114 — provenance is based on the source seat, not the mutable row role.
psql_db >/dev/null <<'SQL' || die "#2114 setup"
INSERT INTO sim_accounts(id,name,role) VALUES (300,'bench-promoted','bench'),(301,'not-bench','copy_master'),(302,'bulenox-pa','copy_master'),(303,'bulenox-eval','copy_master'),(304,'unmapped','copy_master'),(305,'missing-limit','copy_master'),(306,'apex-eval','copy_master'),(307,'apex-pa','copy_master');
INSERT INTO prop_farm_accounts(sim_account_id,status,firm,account_size) VALUES
 (302,'pa_active','bulenox',50000),(303,'eval','bulenox',50000),(305,'eval','unknown',50000),(306,'eval','apex',50000),(307,'pa_active','apex',50000);
INSERT INTO winners(id,name,instrument_id,parameters,strategy_type_id,edge_status) VALUES
 ('cccccccc-cccc-cccc-cccc-cccccccccccc','W12','ES','{"sl_ticks":10}','orb','edge_validated'),
 ('dddddddd-dddd-dddd-dddd-dddddddddddd','W13','ES','{"sl_ticks":10}','orb','edge_validated');
INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,entry_timing_mode,session_start,session_end,contract_size)
 VALUES ('cccccccc-cccc-cccc-cccc-cccccccccccc',300,'live',false,'execution_verified',now(),'signal_close','09:30','16:00',1),
 ('dddddddd-dddd-dddd-dddd-dddddddddddd',301,'bench',false,'execution_verified',now(),'signal_close','09:30','16:00',1);
SQL
ok "#2114 fixture has promoted-role verdict and firm accounts"
psql_db >/dev/null <<'SQL' || die "#2114 grant seat role"
DO $$ DECLARE r record; BEGIN
 SELECT * INTO r FROM grant_bench_execution_verdict('cccccccc-cccc-cccc-cccc-cccccccccccc',302,1,500,1000,'tester','seat role') ;
 IF NOT r.granted OR NOT EXISTS (SELECT 1 FROM verification_grant_events WHERE target_live_strategy_id=r.live_strategy_id) THEN RAISE EXCEPTION 'bench-seat source did not grant/audit'; END IF;
 BEGIN PERFORM * FROM grant_bench_execution_verdict('dddddddd-dddd-dddd-dddd-dddddddddddd',303,1,500,1000,'tester','wrong seat'); RAISE EXCEPTION 'non-bench seat granted';
 EXCEPTION WHEN OTHERS THEN IF SQLERRM NOT LIKE '%bench-seat execution_verified%' THEN RAISE; END IF; END;
END $$;
SQL
ok "#2114 grant accepts promoted row on bench seat and refuses bench-role row on non-bench seat"

# Guard-specific refusal helper: every rejected scale must leave both state and audit unchanged.
psql_db >/dev/null <<'SQL' || die "#2114 refusal assertion helper"
CREATE OR REPLACE FUNCTION assert_scale_refusal(p_id int, p_size numeric, p_actor text, p_reason text, p_fragment text, p_case text)
RETURNS void AS $$
DECLARE v_size numeric; v_events int;
BEGIN
  SELECT contract_size INTO v_size FROM live_strategies WHERE id=p_id;
  SELECT count(*) INTO v_events FROM live_strategy_scale_events;
  BEGIN
    PERFORM * FROM scale_live_strategy(p_id,p_size,p_actor,p_reason);
    RAISE EXCEPTION 'unexpected success: %', p_case;
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM NOT LIKE '%' || p_fragment || '%' THEN RAISE; END IF;
  END;
  IF (SELECT contract_size FROM live_strategies WHERE id=p_id) IS DISTINCT FROM v_size THEN
    RAISE EXCEPTION 'refusal changed contract_size: %', p_case;
  END IF;
  IF (SELECT count(*) FROM live_strategy_scale_events) <> v_events THEN
    RAISE EXCEPTION 'refusal wrote audit row: %', p_case;
  END IF;
END;
$$ LANGUAGE plpgsql;
SQL

# AC replay: the grant is promoted by the existing guarded path, then scaled on PA.
psql_db >/dev/null <<'SQL' || die "#2114 scale refusals and success"
DO $$
DECLARE v_id int; before_events int; r record;
BEGIN
 SELECT id INTO v_id FROM live_strategies WHERE winner_id='cccccccc-cccc-cccc-cccc-cccccccccccc' AND sim_account_id=302;
 SELECT * INTO r FROM promote_live_strategy(ARRAY[v_id], 'cccccccc-cccc-cccc-cccc-cccccccccccc', 1, 'test');
 IF r.promoted IS DISTINCT FROM true THEN RAISE EXCEPTION 'AC replay promotion failed'; END IF;
 SELECT count(*) INTO before_events FROM live_strategy_scale_events;
 PERFORM assert_scale_refusal(v_id,2,' ','r','actor must be non-empty','blank actor');
 PERFORM assert_scale_refusal(v_id,2,'a',' ','reason must be non-empty','blank reason');
 PERFORM assert_scale_refusal(v_id,1.5,'a','r','positive whole number','fractional size');
 PERFORM assert_scale_refusal(v_id,0,'a','r','positive whole number','zero size');
 PERFORM assert_scale_refusal(v_id,-1,'a','r','positive whole number','negative size');
 PERFORM assert_scale_refusal(v_id,1,'a','r','unchanged','unchanged size');
 UPDATE live_strategies SET current_position=1 WHERE id=v_id;
 PERFORM assert_scale_refusal(v_id,2,'a','r','current_position is not flat','non-flat position');
 UPDATE live_strategies SET current_position=0 WHERE id=v_id; INSERT INTO live_positions(live_strategy_id,closed_at) VALUES(v_id,NULL);
 PERFORM assert_scale_refusal(v_id,2,'a','r','open live_positions row','open position row');
 UPDATE live_positions SET closed_at=now() WHERE live_strategy_id=v_id;
 IF (SELECT count(*) FROM live_strategy_scale_events) <> before_events OR (SELECT contract_size FROM live_strategies WHERE id=v_id) <> 1 THEN RAISE EXCEPTION 'refusal mutated state'; END IF;
 SELECT * INTO r FROM scale_live_strategy(v_id,2,'tester','approved PA scale');
 IF r.new_contract_size<>2 OR (SELECT count(*) FROM live_strategy_scale_events)<>before_events+1 OR NOT EXISTS(SELECT 1 FROM live_strategies WHERE id=v_id AND contract_size=2 AND role='live' AND is_enabled=true AND execution_status='execution_verified') THEN RAISE EXCEPTION 'success did not preserve state/audit exactly once'; END IF;
 PERFORM assert_scale_refusal(v_id,7,'a','too high','exceeds effective firm maximum','PA maximum');
END $$;
SQL
ok "#2114 scale refuses unsafe inputs/positions and audits bounded PA success"
# Explicit missing-account/eval-limit cases remain separate so each refusal leaves no audit row.
psql_db >/dev/null <<'SQL' || die "#2114 remaining scale gates"
DO $$ DECLARE u uuid:='eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'; a int; b int; c int; d int; e int; r record; BEGIN
 INSERT INTO winners(id,name,instrument_id,parameters,strategy_type_id,edge_status) VALUES(u,'W14','ES','{"sl_ticks":10}','orb','edge_validated');
 INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,contract_size) VALUES(u,304,'live',false,'execution_verified',now(),1) RETURNING id INTO a;
 INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,contract_size) VALUES(u,305,'live',false,'execution_verified',now(),1) RETURNING id INTO b;
 INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,contract_size) VALUES(u,303,'live',false,'execution_verified',now(),1) RETURNING id INTO c;
 INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,contract_size) VALUES(u,306,'live',false,'execution_verified',now(),1) RETURNING id INTO d;
 INSERT INTO live_strategies(winner_id,sim_account_id,role,is_enabled,execution_status,execution_verified_at,contract_size) VALUES(u,307,'live',false,'execution_verified',now(),1) RETURNING id INTO e;
 PERFORM assert_scale_refusal(a,2,'a','r','no active prop account mapped','unmapped seat');
 PERFORM assert_scale_refusal(b,2,'a','r','firm contract limit is missing','missing firm limit');
 PERFORM assert_scale_refusal(c,7,'a','r','exceeds effective firm maximum','bulenox eval maximum');
 SELECT * INTO r FROM scale_live_strategy(d,5,'a','Apex eval scale');
 IF r.max_contracts <> 6 OR r.new_contract_size <> 5 THEN RAISE EXCEPTION 'Apex eval did not route to max 6'; END IF;
 PERFORM assert_scale_refusal(e,5,'a','r','exceeds effective firm maximum','Apex PA max 4');
 SELECT * INTO r FROM scale_live_strategy(e,4,'a','Apex PA scale');
 IF r.max_contracts <> 4 OR r.new_contract_size <> 4 THEN RAISE EXCEPTION 'Apex PA did not route to max 4'; END IF;
END $$;
SQL
ok "#2114 refuses unmapped/missing-limit/eval scaling and routes Apex 50K eval/PA limits"

echo "═══ ALL $PASS ASSERTIONS PASSED ═══"
