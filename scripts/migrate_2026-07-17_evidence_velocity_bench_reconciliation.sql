-- #1112 exact owner repair for the nine observed bench/live inverse-ledger rows.
-- This is intentionally not a runtime writer. Apply only as the database owner.
-- The probes are outside BEGIN so an operator sees the database and port before DDL.
SELECT current_database(), inet_server_port();
SELECT conrelid::regclass::text AS table_name, conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid IN ('forward_test_bench'::regclass, 'live_strategies'::regclass)
ORDER BY 1, 2;

BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';

DO $$
DECLARE
  missing text;
  a record;
  decisions integer;
  baseline_count bigint;
  expected_keys text[] := ARRAY[
    '1112:bench109:live237','1112:bench110:live238','1112:bench111:live239',
    '1112:bench112:live240','1112:bench113:live241','1112:bench115:live244',
    '1112:bench126:live259','1112:bench136:live269','1112:bench239:live381'];
BEGIN
  PERFORM pg_advisory_xact_lock(1163218053);
  -- SHARE conflicts with the ROW EXCLUSIVE lock taken by INSERT/UPDATE/DELETE.
  -- Keep this ahead of every absence/occupancy check so a prop link or enabled
  -- occupant cannot appear between validation and the exact nine-row repair.
  LOCK TABLE prop_farm_accounts, live_strategies IN SHARE MODE;

  SELECT string_agg(t||'.'||c, ', ' ORDER BY t,c) INTO missing
  FROM (VALUES
    ('forward_test_bench','id'),('forward_test_bench','winner_id'),('forward_test_bench','sim_account_id'),('forward_test_bench','status'),('forward_test_bench','retire_reason'),('forward_test_bench','retired_at'),
    ('live_strategies','id'),('live_strategies','winner_id'),('live_strategies','sim_account_id'),('live_strategies','role'),('live_strategies','is_enabled'),('live_strategies','execution_status'),
    ('live_strategies','execution_evidence_reset_at'),('live_strategies','l3_demoted_at'),('live_strategies','l3_demote_reason'),
    ('sim_accounts','id'),('sim_accounts','role'),('sim_accounts','is_active'),
    ('winners','id'),('winners','edge_status'),('prop_farm_accounts','sim_account_id'),
    ('live_positions','live_strategy_id'),('live_positions','closed_at'),
    ('l3_fidelity_events','id'),('l3_fidelity_events','live_strategy_id'),('l3_fidelity_events','action')
  ) req(t,c)
  LEFT JOIN information_schema.columns ic ON ic.table_schema='public' AND ic.table_name=req.t AND ic.column_name=req.c
  WHERE ic.column_name IS NULL;
  IF missing IS NOT NULL THEN RAISE EXCEPTION '#1112 refused: required source columns missing: %', missing; END IF;
  IF to_regprocedure('audit_evidence_velocity_allocator()') IS NULL
     OR to_regprocedure('assert_evidence_velocity_audit()') IS NULL THEN
    RAISE EXCEPTION '#1112 refused: #1099 allocator audit functions are not installed';
  END IF;
  SELECT count(*) INTO baseline_count FROM evidence_velocity_baseline_audits;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass
                 AND conname='bench_retire_reason_chk'
                 AND pg_get_constraintdef(oid) LIKE '%upstream_demoted%'
                 AND pg_get_constraintdef(oid) LIKE '%rotated_out%'
                 AND pg_get_constraintdef(oid) LIKE '%allocator_release_certified%') THEN
    RAISE EXCEPTION '#1112 refused: forward_test_bench retire-reason closed set is not installed';
  END IF;

  -- Deterministic row-lock order across every exact mutable input. These also
  -- protect all four receipt snapshots during the idempotent-reapply checks.
  PERFORM 1 FROM sim_accounts WHERE id IN (49,50,51,52,53,14,3,42,7) ORDER BY id FOR UPDATE;
  IF (SELECT count(*) FROM sim_accounts WHERE id IN (49,50,51,52,53,14,3,42,7)) <> 9 THEN RAISE EXCEPTION '#1112 refused: exact sim-account set is incomplete'; END IF;
  PERFORM 1 FROM winners WHERE id IN ('19a32192-0b72-42d7-acab-28d400c0cf2c','4133f62e-6429-4061-bfb0-7ffc96a677d1','8b5a8914-60a7-4878-8bca-8df846887f49','da4859fd-7de8-4654-b549-34506965dc2c','b19b669d-0af2-484f-b5e1-87bddb197fee','a6d9c189-d52e-451a-863f-8c3478d722fb','a879aabc-bf1e-43d8-add0-288c61f5097e','03635502-eed5-4ade-b2f2-540e416bd44e','0316d6b2-4cd9-4d3b-8310-779ec212066a') ORDER BY id FOR UPDATE;
  PERFORM 1 FROM forward_test_bench WHERE id IN (109,110,111,112,113,115,126,136,239) ORDER BY id FOR UPDATE;
  PERFORM 1 FROM live_strategies WHERE id IN (237,238,239,240,241,244,259,269,381) ORDER BY id FOR UPDATE;
  PERFORM 1 FROM l3_fidelity_events WHERE id=28 FOR UPDATE;

  CREATE TABLE IF NOT EXISTS evidence_velocity_ledger_reconciliation_decisions (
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
  DROP TRIGGER IF EXISTS trg_evidence_velocity_ledger_reconciliation_immutable ON evidence_velocity_ledger_reconciliation_decisions;
  CREATE TRIGGER trg_evidence_velocity_ledger_reconciliation_immutable
    BEFORE UPDATE OR DELETE ON evidence_velocity_ledger_reconciliation_decisions
    FOR EACH ROW EXECUTE FUNCTION evidence_velocity_ledger_reconciliation_immutable();
  REVOKE ALL ON TABLE evidence_velocity_ledger_reconciliation_decisions FROM PUBLIC;
  REVOKE ALL ON FUNCTION evidence_velocity_ledger_reconciliation_immutable() FROM PUBLIC;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_ledger_reconciliation_decisions FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_ledger_reconciliation_immutable() FROM ralph';
  END IF;

  SELECT count(*) INTO decisions FROM evidence_velocity_ledger_reconciliation_decisions;
  IF decisions > 0 THEN
    IF decisions <> 9 OR (SELECT array_agg(decision_key ORDER BY decision_key) FROM evidence_velocity_ledger_reconciliation_decisions)
       IS DISTINCT FROM expected_keys THEN
      RAISE EXCEPTION '#1112 refused: partial or mismatched prior reconciliation decision set';
    END IF;
    IF EXISTS (SELECT 1 FROM evidence_velocity_ledger_reconciliation_decisions WHERE repair_phase<>'repair') THEN
      RAISE EXCEPTION '#1112 refused: prior reconciliation is not the exact repair set';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM l3_fidelity_events WHERE id=28 AND live_strategy_id=259 AND action='demoted') THEN
      RAISE EXCEPTION '#1112 refused: idempotent L3 event 28 action/seat drift';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=259
                   AND l3_demoted_at=timestamp '2026-07-15 20:07:25.430599'
                   AND execution_evidence_reset_at=timestamp '2026-07-15 20:07:25.430599') THEN
      RAISE EXCEPTION '#1112 refused: idempotent L3 epoch drift';
    END IF;
    IF EXISTS (
      SELECT 1 FROM evidence_velocity_ledger_reconciliation_decisions d
      LEFT JOIN forward_test_bench b ON b.id=d.bench_id
      LEFT JOIN live_strategies s ON s.id=d.live_strategy_id
      LEFT JOIN sim_accounts sa ON sa.id=d.sim_account_id
      LEFT JOIN winners w ON w.id=d.winner_id
      WHERE b.id IS NULL OR s.id IS NULL OR sa.id IS NULL OR w.id IS NULL
         OR to_jsonb(b) IS DISTINCT FROM d.after_state->'bench'
         OR to_jsonb(s) IS DISTINCT FROM d.after_state->'live'
         OR to_jsonb(sa) IS DISTINCT FROM d.after_state->'account'
         OR to_jsonb(w) IS DISTINCT FROM d.after_state->'winner'
    ) THEN
      RAISE EXCEPTION '#1112 refused: exact prior reconciliation state has drifted';
    END IF;
    PERFORM assert_evidence_velocity_audit();
    RAISE NOTICE '#1112 idempotent: exact nine decision receipts already applied';
    RETURN;
  END IF;

  SELECT * INTO a FROM audit_evidence_velocity_allocator();
  IF ROW(a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence)
     IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,9::bigint,0::bigint,9::bigint) THEN
    RAISE EXCEPTION '#1112 refused: initial audit must be exactly (0,0,0,0,9,0,9), got (%,%,%,%,%,%,%)',
      a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence;
  END IF;

  IF EXISTS (SELECT 1 FROM sim_accounts WHERE id IN (49,50,51,52,53,14,3,42,7) AND (role<>'bench' OR NOT is_active)) THEN
    RAISE EXCEPTION '#1112 refused: target account role/activity drift';
  END IF;
  IF EXISTS (SELECT 1 FROM prop_farm_accounts WHERE sim_account_id IN (49,50,51,52,53,14,3,42,7)) THEN
    RAISE EXCEPTION '#1112 refused: target has a prop-account link';
  END IF;
  IF EXISTS (SELECT 1 FROM live_positions p JOIN live_strategies s ON s.id=p.live_strategy_id
             WHERE p.closed_at IS NULL AND (s.id IN (237,238,239,240,241,244,259,269,381) OR s.sim_account_id IN (49,50,51,52,53,14,3,42,7))) THEN
    RAISE EXCEPTION '#1112 refused: target exact/account-wide open position exists';
  END IF;
  IF EXISTS (SELECT 1 FROM live_strategies WHERE sim_account_id IN (49,50,51,52,53,14,3,42,7) AND is_enabled AND id NOT IN (381)) THEN
    RAISE EXCEPTION '#1112 refused: competing enabled occupant exists';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM l3_fidelity_events WHERE id=28 AND live_strategy_id=259 AND action='demoted') THEN
    RAISE EXCEPTION '#1112 refused: L3 event 28 provenance drift';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM winners WHERE id IN ('19a32192-0b72-42d7-acab-28d400c0cf2c','4133f62e-6429-4061-bfb0-7ffc96a677d1','8b5a8914-60a7-4878-8bca-8df846887f49','da4859fd-7de8-4654-b549-34506965dc2c','b19b669d-0af2-484f-b5e1-87bddb197fee') AND edge_status='edge_rejected') THEN
    RAISE EXCEPTION '#1112 refused: upstream-demoted winner evidence drift';
  END IF;
  IF (SELECT count(*) FROM winners WHERE id IN ('19a32192-0b72-42d7-acab-28d400c0cf2c','4133f62e-6429-4061-bfb0-7ffc96a677d1','8b5a8914-60a7-4878-8bca-8df846887f49','da4859fd-7de8-4654-b549-34506965dc2c','b19b669d-0af2-484f-b5e1-87bddb197fee') AND edge_status='edge_rejected') <> 5 THEN
    RAISE EXCEPTION '#1112 refused: upstream-demoted winner count drift';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=259 AND winner_id='a879aabc-bf1e-43d8-add0-288c61f5097e' AND sim_account_id=3 AND role='bench' AND NOT is_enabled AND execution_status='verifying' AND l3_demoted_at=timestamp '2026-07-15 20:07:25.430599' AND l3_demote_reason IS NOT NULL AND execution_evidence_reset_at=timestamp '2026-07-15 20:07:25.430599') THEN
    RAISE EXCEPTION '#1112 refused: L3-demoted bench 259 state drift';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM live_strategies WHERE id=381 AND winner_id='0316d6b2-4cd9-4d3b-8310-779ec212066a' AND sim_account_id=7 AND role='live' AND is_enabled AND execution_status='execution_verified') THEN
    RAISE EXCEPTION '#1112 refused: promoted live 381 state drift';
  END IF;

  -- Exact manifest checks: no fuzzy predicates and no bulk update.
  IF NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=109 AND winner_id='19a32192-0b72-42d7-acab-28d400c0cf2c' AND sim_account_id=49 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=110 AND winner_id='4133f62e-6429-4061-bfb0-7ffc96a677d1' AND sim_account_id=50 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=111 AND winner_id='8b5a8914-60a7-4878-8bca-8df846887f49' AND sim_account_id=51 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=112 AND winner_id='da4859fd-7de8-4654-b549-34506965dc2c' AND sim_account_id=52 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=113 AND winner_id='b19b669d-0af2-484f-b5e1-87bddb197fee' AND sim_account_id=53 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=115 AND winner_id='a6d9c189-d52e-451a-863f-8c3478d722fb' AND sim_account_id=14 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=126 AND winner_id='a879aabc-bf1e-43d8-add0-288c61f5097e' AND sim_account_id=3 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=136 AND winner_id='03635502-eed5-4ade-b2f2-540e416bd44e' AND sim_account_id=42 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=239 AND winner_id='0316d6b2-4cd9-4d3b-8310-779ec212066a' AND sim_account_id=7 AND status='graduated' AND retire_reason IS NULL AND retired_at IS NULL) THEN
    RAISE EXCEPTION '#1112 refused: closed bench manifest identity/state drift';
  END IF;
  IF (SELECT count(*) FROM live_strategies WHERE id IN (237,238,239,240,241,244,269) AND role='bench' AND NOT is_enabled) <> 7 THEN
    RAISE EXCEPTION '#1112 refused: retired bench live-seat state drift';
  END IF;
  IF (SELECT count(*) FROM (VALUES
        (237,'19a32192-0b72-42d7-acab-28d400c0cf2c'::uuid,49),
        (238,'4133f62e-6429-4061-bfb0-7ffc96a677d1'::uuid,50),
        (239,'8b5a8914-60a7-4878-8bca-8df846887f49'::uuid,51),
        (240,'da4859fd-7de8-4654-b549-34506965dc2c'::uuid,52),
        (241,'b19b669d-0af2-484f-b5e1-87bddb197fee'::uuid,53),
        (244,'a6d9c189-d52e-451a-863f-8c3478d722fb'::uuid,14),
        (259,'a879aabc-bf1e-43d8-add0-288c61f5097e'::uuid,3),
        (269,'03635502-eed5-4ade-b2f2-540e416bd44e'::uuid,42),
        (381,'0316d6b2-4cd9-4d3b-8310-779ec212066a'::uuid,7)
      ) m(id,winner_id,sim_account_id)
      JOIN live_strategies s USING(id,winner_id,sim_account_id)) <> 9 THEN
    RAISE EXCEPTION '#1112 refused: closed live-seat manifest identity drift';
  END IF;

  CREATE TEMP TABLE _1112_before(decision_key text primary key, bench_id int, live_id int, kind text, source jsonb, before_state jsonb) ON COMMIT DROP;
  INSERT INTO _1112_before
  SELECT '1112:bench'||b.id||':live'||s.id,b.id,s.id,
         CASE b.id WHEN 109 THEN 'retire_upstream_demoted' WHEN 110 THEN 'retire_upstream_demoted' WHEN 111 THEN 'retire_upstream_demoted' WHEN 112 THEN 'retire_upstream_demoted' WHEN 113 THEN 'retire_upstream_demoted' WHEN 115 THEN 'retire_rotated_out' WHEN 126 THEN 'reenable_l2_bench' WHEN 136 THEN 'retire_rotated_out' ELSE 'release_promoted_live' END,
         CASE WHEN b.id BETWEEN 109 AND 113 THEN jsonb_build_object('source_psql_tx',5854791,'winner_edge_status','edge_rejected') WHEN b.id IN (115,136) THEN jsonb_build_object('source_psql_tx',6774556,'historical_batch','rotation_retirement') WHEN b.id=126 THEN jsonb_build_object('l3_event_id',28,'preserve_l3_fields',true,'preserve_evidence_reset_epoch',true) ELSE jsonb_build_object('promotion_live_strategy_id',381,'preserve_enabled_live',true) END,
         jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s),'account',to_jsonb(sa),'winner',to_jsonb(w))
  FROM forward_test_bench b JOIN live_strategies s ON s.id = CASE b.id WHEN 109 THEN 237 WHEN 110 THEN 238 WHEN 111 THEN 239 WHEN 112 THEN 240 WHEN 113 THEN 241 WHEN 115 THEN 244 WHEN 126 THEN 259 WHEN 136 THEN 269 WHEN 239 THEN 381 END
    JOIN sim_accounts sa ON sa.id=b.sim_account_id JOIN winners w ON w.id=b.winner_id
  WHERE b.id IN (109,110,111,112,113,115,126,136,239);
  IF (SELECT count(*) FROM _1112_before) <> 9 THEN RAISE EXCEPTION '#1112 refused: before-state capture was not nine rows'; END IF;

  UPDATE forward_test_bench SET status='retired', retire_reason='upstream_demoted', retired_at=clock_timestamp()
   WHERE id=109 AND winner_id='19a32192-0b72-42d7-acab-28d400c0cf2c' AND sim_account_id=49 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 109'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='upstream_demoted', retired_at=clock_timestamp() WHERE id=110 AND winner_id='4133f62e-6429-4061-bfb0-7ffc96a677d1' AND sim_account_id=50 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 110'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='upstream_demoted', retired_at=clock_timestamp() WHERE id=111 AND winner_id='8b5a8914-60a7-4878-8bca-8df846887f49' AND sim_account_id=51 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 111'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='upstream_demoted', retired_at=clock_timestamp() WHERE id=112 AND winner_id='da4859fd-7de8-4654-b549-34506965dc2c' AND sim_account_id=52 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 112'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='upstream_demoted', retired_at=clock_timestamp() WHERE id=113 AND winner_id='b19b669d-0af2-484f-b5e1-87bddb197fee' AND sim_account_id=53 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 113'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='rotated_out', retired_at=clock_timestamp() WHERE id=115 AND winner_id='a6d9c189-d52e-451a-863f-8c3478d722fb' AND sim_account_id=14 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 115'; END IF;
  UPDATE live_strategies SET is_enabled=true,updated_at=now() WHERE id=259 AND winner_id='a879aabc-bf1e-43d8-add0-288c61f5097e' AND sim_account_id=3 AND role='bench' AND NOT is_enabled AND execution_status='verifying'; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench seat 259'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='rotated_out', retired_at=clock_timestamp() WHERE id=136 AND winner_id='03635502-eed5-4ade-b2f2-540e416bd44e' AND sim_account_id=42 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost bench 136'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=239 AND winner_id='0316d6b2-4cd9-4d3b-8310-779ec212066a' AND sim_account_id=7 AND status='graduated' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1112 lost graduated bench 239'; END IF;

  IF NOT EXISTS (SELECT 1 FROM live_strategies s JOIN _1112_before x ON x.live_id=s.id WHERE s.id=259 AND ((to_jsonb(s) - 'is_enabled'::text) - 'updated_at'::text) = (((x.before_state -> 'live')::jsonb - 'is_enabled'::text) - 'updated_at'::text)) THEN RAISE EXCEPTION '#1112 late invariant: L3/evidence fields changed'; END IF;
  IF NOT EXISTS (SELECT 1 FROM live_strategies s JOIN _1112_before x ON x.live_id=s.id WHERE s.id=381 AND to_jsonb(s)=x.before_state->'live') THEN RAISE EXCEPTION '#1112 late invariant: promoted live seat changed'; END IF;
  SELECT * INTO a FROM audit_evidence_velocity_allocator();
  IF ROW(a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence) IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,0::bigint) THEN RAISE EXCEPTION '#1112 late invariant: post-audit is not zero'; END IF;

  INSERT INTO evidence_velocity_ledger_reconciliation_decisions(decision_key,repair_phase,decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,before_state,after_state,provenance)
  SELECT x.decision_key,'repair',x.kind,x.bench_id,x.live_id,b.winner_id,b.sim_account_id,x.source,x.before_state,
    jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s),'account',to_jsonb(sa),'winner',to_jsonb(w)),
    jsonb_build_object('issue',1112,'manifest','closed-exact-nine','owner_only',true)
  FROM _1112_before x JOIN forward_test_bench b ON b.id=x.bench_id JOIN live_strategies s ON s.id=x.live_id JOIN sim_accounts sa ON sa.id=b.sim_account_id JOIN winners w ON w.id=b.winner_id;
  GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>9 THEN RAISE EXCEPTION '#1112 late invariant: decision insert count was % not 9',decisions; END IF;
  IF (SELECT count(*) FROM evidence_velocity_baseline_audits) <> baseline_count THEN
    RAISE EXCEPTION '#1112 late invariant: install baseline audit changed';
  END IF;
  PERFORM assert_evidence_velocity_audit();
  RAISE NOTICE '#1112 applied: nine immutable reconciliation decisions; audit (0,0,0,0,0,0,0)';
END $$;

COMMIT;
