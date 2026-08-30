-- #1099 owner-only repair: restore the one retired bench enrollment that still has
-- its enabled, verifying bench companion. This intentionally never calls reconcile
-- and never updates live_strategies.
--
-- Receipt probes are outside BEGIN so the owner sees the target database and port
-- before any DDL or write.
SELECT current_database(), inet_server_port();
SELECT conrelid::regclass::text AS table_name, conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid IN ('forward_test_bench'::regclass,
                   'evidence_velocity_ledger_reconciliation_decisions'::regclass)
ORDER BY 1, 2;

BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';

DO $$
DECLARE
  missing text;
  a record;
  n integer;
  decision_constraint name;
  decision_definition text;
  decision_literals text[];
  old_decision_literals constant text[] := ARRAY[
    'retire_upstream_demoted', 'retire_rotated_out',
    'reenable_l2_bench', 'release_promoted_live'];
  allowed_decision_literals constant text[] := ARRAY[
    'retire_upstream_demoted', 'retire_rotated_out',
    'reenable_l2_bench', 'release_promoted_live', 'restore_retired_enrollment'];
  receipt_key constant text := '1099:bench479:live629';
  target_winner constant uuid := 'a170bb16-9753-4e24-b110-d20d20a27125';
BEGIN
  PERFORM pg_advisory_xact_lock(1163218053);
  -- SHARE conflicts with runtime INSERT/UPDATE/DELETE, so the full audit and all
  -- absence checks describe one stable ledger state.
  LOCK TABLE forward_test_bench, live_strategies, sim_accounts, winners,
             prop_farm_accounts, live_positions,
             evidence_velocity_ledger_reconciliation_decisions IN SHARE MODE;

  SELECT string_agg(t||'.'||c, ', ' ORDER BY t,c) INTO missing
  FROM (VALUES
    ('forward_test_bench','id'),('forward_test_bench','winner_id'),('forward_test_bench','firm'),('forward_test_bench','sim_account_id'),
    ('forward_test_bench','status'),('forward_test_bench','retire_reason'),('forward_test_bench','retired_at'),('forward_test_bench','enrolled_at'),
    ('forward_test_bench','forward_score_pa'),('forward_test_bench','forward_score_eval'),('forward_test_bench','sim_trade_count'),
    ('forward_test_bench','sim_session_count'),('forward_test_bench','sim_eligible_session_count'),('forward_test_bench','last_fill_at'),
    ('forward_test_bench','quarantine_events'),('forward_test_bench','dll_breaches'),('forward_test_bench','graduated_pa_at'),
    ('forward_test_bench','graduated_eval_at'),('forward_test_bench','upstream_demoted_at'),
    ('live_strategies','id'),('live_strategies','winner_id'),('live_strategies','sim_account_id'),('live_strategies','role'),
    ('live_strategies','is_enabled'),('live_strategies','execution_status'),
    ('sim_accounts','id'),('sim_accounts','role'),('sim_accounts','is_active'),
    ('winners','id'),('winners','edge_status'),
    ('prop_farm_accounts','sim_account_id'),('live_positions','live_strategy_id'),('live_positions','closed_at')
  ) req(t,c)
  LEFT JOIN information_schema.columns ic
    ON ic.table_schema='public' AND ic.table_name=req.t AND ic.column_name=req.c
  WHERE ic.column_name IS NULL;
  IF missing IS NOT NULL THEN RAISE EXCEPTION '#1099 refused: required source columns missing: %', missing; END IF;

  IF to_regprocedure('audit_evidence_velocity_allocator()') IS NULL
     OR to_regprocedure('assert_evidence_velocity_audit()') IS NULL THEN
    RAISE EXCEPTION '#1099 refused: #1099 allocator audit functions are not installed';
  END IF;
  IF to_regclass('public.evidence_velocity_ledger_reconciliation_decisions') IS NULL THEN
    RAISE EXCEPTION '#1099 refused: reconciliation decision receipt table is not installed';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger
                 WHERE tgrelid='evidence_velocity_ledger_reconciliation_decisions'::regclass
                   AND tgname='trg_evidence_velocity_ledger_reconciliation_immutable'
                   AND NOT tgisinternal) THEN
    RAISE EXCEPTION '#1099 refused: immutable reconciliation receipt trigger is not installed';
  END IF;

  -- New-literal guard: inspect the existing closed set before replacing it with
  -- the same vocabulary plus restore_retired_enrollment. Refuse unknown/pruned
  -- vocabularies rather than silently changing another owner's contract.
  SELECT conname, pg_get_constraintdef(oid)
    INTO decision_constraint, decision_definition
    FROM pg_constraint
   WHERE conrelid='evidence_velocity_ledger_reconciliation_decisions'::regclass
     AND contype='c'
     AND pg_get_constraintdef(oid) LIKE '%decision_type%';
  IF decision_constraint IS NULL THEN
    RAISE EXCEPTION '#1099 refused: decision_type closed-set constraint is missing';
  END IF;
  SELECT array_agg(DISTINCT m[1] ORDER BY m[1]) INTO decision_literals
    FROM regexp_matches(decision_definition, '''([^'']+)''', 'g') AS m;
  IF NOT (old_decision_literals <@ COALESCE(decision_literals, ARRAY[]::text[]))
     OR NOT (COALESCE(decision_literals, ARRAY[]::text[]) <@ allowed_decision_literals) THEN
    RAISE EXCEPTION '#1099 refused: decision_type closed-set vocabulary is not the known preservable set: %', decision_definition;
  END IF;
  IF NOT ('restore_retired_enrollment' = ANY(COALESCE(decision_literals, ARRAY[]::text[]))) THEN
    EXECUTE format('ALTER TABLE public.evidence_velocity_ledger_reconciliation_decisions DROP CONSTRAINT %I', decision_constraint);
    ALTER TABLE evidence_velocity_ledger_reconciliation_decisions
      ADD CONSTRAINT evidence_velocity_ledger_decision_type_v2_chk
      CHECK (decision_type IN ('retire_upstream_demoted','retire_rotated_out',
                               'reenable_l2_bench','release_promoted_live',
                               'restore_retired_enrollment'));
  END IF;

  -- Preserve owner-only custody even if default privileges were later broadened.
  REVOKE ALL ON TABLE evidence_velocity_ledger_reconciliation_decisions FROM PUBLIC;
  REVOKE ALL ON FUNCTION evidence_velocity_ledger_reconciliation_immutable() FROM PUBLIC;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_ledger_reconciliation_decisions FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_ledger_reconciliation_immutable() FROM ralph';
  END IF;

  -- Deterministic exact mutable-input locks. The table locks above protect the
  -- absence checks; these locks protect receipt-state comparisons and target rows.
  PERFORM 1 FROM sim_accounts WHERE id=138 FOR UPDATE;
  PERFORM 1 FROM winners WHERE id=target_winner FOR UPDATE;
  PERFORM 1 FROM forward_test_bench WHERE id=479 FOR UPDATE;
  PERFORM 1 FROM live_strategies WHERE id=629 FOR UPDATE;

  SELECT count(*) INTO n
    FROM evidence_velocity_ledger_reconciliation_decisions
   WHERE decision_key LIKE '1099:%';
  IF n > 0 THEN
    IF n <> 1 OR NOT EXISTS (
      SELECT 1 FROM evidence_velocity_ledger_reconciliation_decisions d
       WHERE d.decision_key=receipt_key AND d.repair_phase='repair'
         AND d.decision_type='restore_retired_enrollment'
         AND d.bench_id=479 AND d.live_strategy_id=629
         AND d.winner_id=target_winner AND d.sim_account_id=138
    ) THEN
      RAISE EXCEPTION '#1099 refused: partial or mismatched prior #1099 receipt set';
    END IF;
    IF EXISTS (
      SELECT 1 FROM evidence_velocity_ledger_reconciliation_decisions d
      LEFT JOIN forward_test_bench b ON b.id=d.bench_id
      LEFT JOIN live_strategies s ON s.id=d.live_strategy_id
      LEFT JOIN sim_accounts sa ON sa.id=d.sim_account_id
      LEFT JOIN winners w ON w.id=d.winner_id
      WHERE d.decision_key=receipt_key
        AND (b.id IS NULL OR s.id IS NULL OR sa.id IS NULL OR w.id IS NULL
          OR to_jsonb(b) IS DISTINCT FROM d.after_state->'bench'
          OR to_jsonb(s) IS DISTINCT FROM d.after_state->'live'
          OR to_jsonb(sa) IS DISTINCT FROM d.after_state->'account'
          OR to_jsonb(w) IS DISTINCT FROM d.after_state->'winner')
    ) THEN
      RAISE EXCEPTION '#1099 refused: exact prior #1099 reconciliation state has drifted';
    END IF;
    SELECT * INTO a FROM audit_evidence_velocity_allocator();
    IF ROW(a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence)
       IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,0::bigint) THEN
      RAISE EXCEPTION '#1099 refused: idempotent post-audit is not zero';
    END IF;
    PERFORM assert_evidence_velocity_audit();
    RAISE NOTICE '#1099 idempotent: exact restore receipt already applied';
    RETURN;
  END IF;

  SELECT * INTO a FROM audit_evidence_velocity_allocator();
  IF ROW(a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence)
     IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,1::bigint,0::bigint) THEN
    RAISE EXCEPTION '#1099 refused: initial audit must be exactly (0,0,0,0,0,1,0), got (%,%,%,%,%,%,%)',
      a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence;
  END IF;

  IF NOT EXISTS (SELECT 1 FROM forward_test_bench
                 WHERE id=479 AND winner_id=target_winner AND sim_account_id=138
                   AND status='retired' AND retire_reason='rotated_out' AND retired_at IS NOT NULL) THEN
    RAISE EXCEPTION '#1099 refused: FTB 479 exact identity/retired state drift';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM live_strategies
                 WHERE id=629 AND winner_id=target_winner AND sim_account_id=138
                   AND role='bench' AND is_enabled AND execution_status='verifying') THEN
    RAISE EXCEPTION '#1099 refused: LS 629 exact identity/enabled verifying state drift';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM sim_accounts WHERE id=138 AND role='bench' AND is_active) THEN
    RAISE EXCEPTION '#1099 refused: account 138 role/activity drift';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM winners WHERE id=target_winner AND edge_status='edge_validated') THEN
    RAISE EXCEPTION '#1099 refused: winner edge-status drift';
  END IF;
  IF EXISTS (SELECT 1 FROM forward_test_bench WHERE sim_account_id=138 AND status IN ('testing','graduated')) THEN
    RAISE EXCEPTION '#1099 refused: conflicting active FTB enrollment exists on account 138';
  END IF;
  IF EXISTS (
    SELECT 1 FROM prop_farm_accounts p
    WHERE p.sim_account_id=138
       OR EXISTS (SELECT 1 FROM live_strategies s WHERE s.sim_account_id=p.sim_account_id AND s.winner_id=target_winner)
  ) THEN
    RAISE EXCEPTION '#1099 refused: target winner/account has a prop-account link';
  END IF;
  IF EXISTS (
    SELECT 1 FROM live_positions p JOIN live_strategies s ON s.id=p.live_strategy_id
     WHERE p.closed_at IS NULL AND (s.id=629 OR s.sim_account_id=138)
  ) THEN
    RAISE EXCEPTION '#1099 refused: target exact/account-wide open position exists';
  END IF;
  IF EXISTS (SELECT 1 FROM live_strategies
             WHERE sim_account_id=138 AND is_enabled AND id<>629) THEN
    RAISE EXCEPTION '#1099 refused: competing enabled occupant exists';
  END IF;

  CREATE TEMP TABLE _1099_before (
    before_state jsonb NOT NULL,
    bench_static jsonb NOT NULL,
    live_before jsonb NOT NULL
  ) ON COMMIT DROP;
  INSERT INTO _1099_before(before_state,bench_static,live_before)
  SELECT jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s),'account',to_jsonb(sa),'winner',to_jsonb(w)),
         to_jsonb(b) - ARRAY['status','retired_at','retire_reason','enrolled_at',
           'forward_score_pa','forward_score_eval','sim_trade_count','sim_session_count',
           'sim_eligible_session_count','last_fill_at','quarantine_events','dll_breaches',
           'graduated_pa_at','graduated_eval_at','upstream_demoted_at'],
         to_jsonb(s)
    FROM forward_test_bench b
    JOIN live_strategies s ON s.id=629
    JOIN sim_accounts sa ON sa.id=b.sim_account_id
    JOIN winners w ON w.id=b.winner_id
   WHERE b.id=479;
  IF (SELECT count(*) FROM _1099_before) <> 1 THEN
    RAISE EXCEPTION '#1099 refused: exact before-state capture failed';
  END IF;

  -- The only business-row write: exact retired row, identity, account, and old
  -- terminal state all remain in the predicate. LS 629 is deliberately untouched.
  UPDATE forward_test_bench
     SET status='testing', retired_at=NULL, retire_reason=NULL, enrolled_at=clock_timestamp(),
         forward_score_pa=NULL, forward_score_eval=NULL,
         sim_trade_count=0, sim_session_count=0, sim_eligible_session_count=0,
         last_fill_at=NULL, quarantine_events=0, dll_breaches=0,
         graduated_pa_at=NULL, graduated_eval_at=NULL, upstream_demoted_at=NULL
   WHERE id=479 AND winner_id=target_winner AND sim_account_id=138
     AND status='retired' AND retire_reason='rotated_out' AND retired_at IS NOT NULL;
  GET DIAGNOSTICS n=ROW_COUNT;
  IF n<>1 THEN RAISE EXCEPTION '#1099 lost exact FTB 479 during restore'; END IF;

  IF EXISTS (SELECT 1 FROM live_strategies s CROSS JOIN _1099_before x
             WHERE s.id=629 AND to_jsonb(s) IS DISTINCT FROM x.live_before) THEN
    RAISE EXCEPTION '#1099 late invariant: LS 629 changed';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM forward_test_bench b CROSS JOIN _1099_before x
                 WHERE b.id=479
                   AND to_jsonb(b) - ARRAY['status','retired_at','retire_reason','enrolled_at',
                     'forward_score_pa','forward_score_eval','sim_trade_count','sim_session_count',
                     'sim_eligible_session_count','last_fill_at','quarantine_events','dll_breaches',
                     'graduated_pa_at','graduated_eval_at','upstream_demoted_at'] = x.bench_static
                   AND b.status='testing' AND b.retired_at IS NULL AND b.retire_reason IS NULL
                   AND b.enrolled_at > (x.before_state->'bench'->>'enrolled_at')::timestamp
                   AND b.forward_score_pa IS NULL AND b.forward_score_eval IS NULL
                   AND b.sim_trade_count=0 AND b.sim_session_count=0 AND b.sim_eligible_session_count=0
                   AND b.last_fill_at IS NULL AND b.quarantine_events=0 AND b.dll_breaches=0
                   AND b.graduated_pa_at IS NULL AND b.graduated_eval_at IS NULL AND b.upstream_demoted_at IS NULL) THEN
    RAISE EXCEPTION '#1099 late invariant: FTB 479 fresh epoch/static snapshot assertion failed';
  END IF;

  SELECT * INTO a FROM audit_evidence_velocity_allocator();
  IF ROW(a.duplicate_bench_winners,a.bench_multi_occupancy,a.duplicate_live_winners,a.live_multi_occupancy,a.bench_without_live,a.live_without_bench,a.ledger_divergence)
     IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,0::bigint,0::bigint) THEN
    RAISE EXCEPTION '#1099 late invariant: post-audit is not zero';
  END IF;

  INSERT INTO evidence_velocity_ledger_reconciliation_decisions
    (decision_key,repair_phase,decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,before_state,after_state,provenance)
  SELECT receipt_key,'repair','restore_retired_enrollment',479,629,target_winner,138,
         jsonb_build_object('issue',1099,'pre_audit',jsonb_build_array(0,0,0,0,0,1,0),
                            'preserve_live_strategy_id',629,'fresh_evidence_epoch',true),
         x.before_state,
         jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s),'account',to_jsonb(sa),'winner',to_jsonb(w)),
         jsonb_build_object('issue',1099,'owner_only',true,'provenance','restore-retired-bench-enrollment')
    FROM _1099_before x
    JOIN forward_test_bench b ON b.id=479
    JOIN live_strategies s ON s.id=629
    JOIN sim_accounts sa ON sa.id=138
    JOIN winners w ON w.id=target_winner;
  GET DIAGNOSTICS n=ROW_COUNT;
  IF n<>1 THEN RAISE EXCEPTION '#1099 late invariant: receipt insert count was % not 1', n; END IF;
  PERFORM assert_evidence_velocity_audit();
  RAISE NOTICE '#1099 applied: FTB 479 restored as a fresh evidence epoch; LS 629 unchanged; audit (0,0,0,0,0,0,0)';
END $$;

COMMIT;
