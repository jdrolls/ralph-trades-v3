-- #1216 owner-repair for the seven graduated-and-gone-live bench rows.
--
-- Each row is status='graduated' with NO role='bench' live seat, but its winner already
-- holds a healthy role='live', is_enabled, execution_verified seat on the same account —
-- so audit_evidence_velocity_allocator().bench_without_live flags it forever. The producer
-- (refresh_bench.ts predicateRetireGraduatedPromoted) stops NEW rows leaking; this migration
-- retires the seven that already leaked. Reason 'allocator_release_certified' (the #1112
-- precedent for a graduated->live-promoted bench row).
--
-- Intentionally NOT a runtime writer. Apply only as the database owner.
--
-- OWN-DELTA contract (the #1212/#1217 lesson): this migration asserts ONLY that its seven
-- rows move and that the audit's bench_without_live / ledger_divergence each drop by exactly
-- 7 while every other audit class is unchanged. It does NOT require the post-audit vector to
-- be all-zero, so pre-existing unrelated divergence is passed through untouched.
--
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
  before_audit record;
  after_audit record;
  decisions integer;
  expected_keys text[] := ARRAY[
    '1216:bench121:live254','1216:bench242:live384','1216:bench265:live408',
    '1216:bench279:live422','1216:bench317:live460','1216:bench330:live473',
    '1216:bench347:live490'];
BEGIN
  -- Use the ALLOCATOR's established coordination key (1163218053, per #1112) — NOT a #1216-local
  -- key — so this repair serializes against the evidence-velocity allocator and refresh_bench
  -- runtime writers. That prevents a concurrent offsetting forward_test_bench write from moving
  -- the audit counters between the before/after snapshots and masking a non-own delta.
  PERFORM pg_advisory_xact_lock(1163218053);
  -- SHARE conflicts with the ROW EXCLUSIVE lock taken by INSERT/UPDATE/DELETE, so a prop
  -- link or enabled occupant cannot appear between validation and the exact seven-row repair.
  -- forward_test_bench is locked in SHARE MODE too so the audit's full-table scans can't race a
  -- concurrent bench writer (the own-delta proof depends on nothing else mutating FTB meanwhile).
  LOCK TABLE prop_farm_accounts, live_strategies, forward_test_bench IN SHARE MODE;

  -- ---- Required source columns present ----
  SELECT string_agg(t||'.'||c, ', ' ORDER BY t,c) INTO missing
  FROM (VALUES
    ('forward_test_bench','id'),('forward_test_bench','winner_id'),('forward_test_bench','sim_account_id'),('forward_test_bench','status'),('forward_test_bench','retire_reason'),('forward_test_bench','retired_at'),('forward_test_bench','graduated_eval_at'),('forward_test_bench','graduated_pa_at'),
    ('live_strategies','id'),('live_strategies','winner_id'),('live_strategies','sim_account_id'),('live_strategies','role'),('live_strategies','is_enabled'),('live_strategies','execution_status'),
    ('sim_accounts','id'),('winners','id')
  ) req(t,c)
  LEFT JOIN information_schema.columns ic ON ic.table_schema='public' AND ic.table_name=req.t AND ic.column_name=req.c
  WHERE ic.column_name IS NULL;
  IF missing IS NOT NULL THEN RAISE EXCEPTION '#1216 refused: required source columns missing: %', missing; END IF;

  -- ---- Prerequisite surfaces installed ----
  IF to_regprocedure('audit_evidence_velocity_allocator()') IS NULL THEN
    RAISE EXCEPTION '#1216 refused: #1099 allocator audit function is not installed';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass
                 AND conname='bench_retire_reason_chk'
                 AND pg_get_constraintdef(oid) LIKE '%allocator_release_certified%') THEN
    RAISE EXCEPTION '#1216 refused: forward_test_bench retire-reason closed set lacks allocator_release_certified';
  END IF;
  IF to_regclass('public.evidence_velocity_ledger_reconciliation_decisions') IS NULL THEN
    RAISE EXCEPTION '#1216 refused: reconciliation decisions table (#1112) is not installed';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conrelid='evidence_velocity_ledger_reconciliation_decisions'::regclass
                 AND contype='c'
                 AND pg_get_constraintdef(oid) LIKE '%release_promoted_live%') THEN
    RAISE EXCEPTION '#1216 refused: reconciliation decision_type closed set lacks release_promoted_live';
  END IF;

  -- ---- Deterministic row-lock order across every exact mutable input ----
  PERFORM 1 FROM sim_accounts WHERE id IN (12,59,17,2,90,103,120) ORDER BY id FOR UPDATE;
  IF (SELECT count(*) FROM sim_accounts WHERE id IN (12,59,17,2,90,103,120)) <> 7 THEN RAISE EXCEPTION '#1216 refused: exact sim-account set is incomplete'; END IF;
  PERFORM 1 FROM winners WHERE id IN (
    '2a6d002f-95e9-4d8c-8dbb-e401d792c62a','ed432ff9-59ad-4e89-997c-0f9a663db8bc','14db1b43-dfe9-4623-97dd-6400c4f1079a',
    'ef954041-26be-4c7a-b987-3a1ab0457bc1','1344b4db-cac8-4e45-a8d8-fb90c82cd666','8ebf2c1e-8661-4278-9094-a55310a7e152',
    '92314a3c-6772-44ac-ac12-eac0df4c92c9') ORDER BY id FOR UPDATE;
  PERFORM 1 FROM forward_test_bench WHERE id IN (121,242,265,279,317,330,347) ORDER BY id FOR UPDATE;
  PERFORM 1 FROM live_strategies WHERE id IN (254,384,408,422,460,473,490) ORDER BY id FOR UPDATE;

  -- ---- Idempotent re-apply: exact seven #1216 receipts already present and matching ----
  SELECT count(*) INTO decisions FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1216:%';
  IF decisions > 0 THEN
    IF decisions <> 7
       OR (SELECT array_agg(decision_key ORDER BY decision_key) FROM evidence_velocity_ledger_reconciliation_decisions WHERE decision_key LIKE '1216:%')
          IS DISTINCT FROM expected_keys THEN
      RAISE EXCEPTION '#1216 refused: partial or mismatched prior #1216 reconciliation decision set';
    END IF;
    -- Validate the receipts' own shape (type/phase/key<->id binding) AND that the live current
    -- state still matches every stored after_state object, exactly as #1112 does.
    IF EXISTS (
      SELECT 1 FROM evidence_velocity_ledger_reconciliation_decisions d
      WHERE d.decision_key LIKE '1216:%'
        AND (d.repair_phase <> 'repair'
          OR d.decision_type <> 'release_promoted_live'
          OR d.decision_key <> '1216:bench'||d.bench_id||':live'||d.live_strategy_id)
    ) THEN
      RAISE EXCEPTION '#1216 refused: prior #1216 receipt shape/binding drift';
    END IF;
    IF EXISTS (
      SELECT 1 FROM evidence_velocity_ledger_reconciliation_decisions d
      LEFT JOIN forward_test_bench b ON b.id=d.bench_id
      LEFT JOIN live_strategies s ON s.id=d.live_strategy_id
      LEFT JOIN sim_accounts sa ON sa.id=d.sim_account_id
      LEFT JOIN winners w ON w.id=d.winner_id
      WHERE d.decision_key LIKE '1216:%'
        AND (b.id IS NULL OR s.id IS NULL OR sa.id IS NULL OR w.id IS NULL
          OR to_jsonb(b) IS DISTINCT FROM d.after_state->'bench'
          OR to_jsonb(s) IS DISTINCT FROM d.after_state->'live'
          OR to_jsonb(sa) IS DISTINCT FROM d.after_state->'account'
          OR to_jsonb(w) IS DISTINCT FROM d.after_state->'winner')
    ) THEN
      RAISE EXCEPTION '#1216 refused: exact prior #1216 reconciliation state has drifted';
    END IF;
    -- Independent of what the receipts claim: assert the seven benches are ACTUALLY retired with
    -- allocator_release_certified and their winner/account bindings match the receipts. A
    -- corrupted-but-namespace-correct receipt set must NOT let us return "idempotent" while the
    -- leak still stands.
    IF (SELECT count(*) FROM evidence_velocity_ledger_reconciliation_decisions d
        JOIN forward_test_bench b
          ON b.id=d.bench_id AND b.winner_id=d.winner_id AND b.sim_account_id=d.sim_account_id
        WHERE d.decision_key LIKE '1216:%'
          AND b.status='retired' AND b.retire_reason='allocator_release_certified' AND b.retired_at IS NOT NULL
       ) <> 7 THEN
      RAISE EXCEPTION '#1216 refused: prior #1216 receipts present but the seven benches are not all retired as allocator_release_certified';
    END IF;
    RAISE NOTICE '#1216 idempotent: exact seven decision receipts already applied';
    RETURN;
  END IF;

  -- ---- Baseline audit + own-delta precondition ----
  SELECT * INTO before_audit FROM audit_evidence_velocity_allocator();
  IF before_audit.bench_without_live < 7 OR before_audit.ledger_divergence < 7 THEN
    RAISE EXCEPTION '#1216 refused: baseline audit bench_without_live=% ledger_divergence=% is below the seven this repair removes',
      before_audit.bench_without_live, before_audit.ledger_divergence;
  END IF;

  -- ---- Exact per-row pre-state manifest: bench graduated/unretired + live seat healthy role=live ----
  IF NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=121 AND winner_id='2a6d002f-95e9-4d8c-8dbb-e401d792c62a' AND sim_account_id=12  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=242 AND winner_id='ed432ff9-59ad-4e89-997c-0f9a663db8bc' AND sim_account_id=59  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=265 AND winner_id='14db1b43-dfe9-4623-97dd-6400c4f1079a' AND sim_account_id=17  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=279 AND winner_id='ef954041-26be-4c7a-b987-3a1ab0457bc1' AND sim_account_id=2   AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=317 AND winner_id='1344b4db-cac8-4e45-a8d8-fb90c82cd666' AND sim_account_id=90  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=330 AND winner_id='8ebf2c1e-8661-4278-9094-a55310a7e152' AND sim_account_id=103 AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) OR
     NOT EXISTS (SELECT 1 FROM forward_test_bench WHERE id=347 AND winner_id='92314a3c-6772-44ac-ac12-eac0df4c92c9' AND sim_account_id=120 AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL) THEN
    RAISE EXCEPTION '#1216 refused: graduated bench manifest identity/state drift';
  END IF;
  IF (SELECT count(*) FROM (VALUES
        (254,'2a6d002f-95e9-4d8c-8dbb-e401d792c62a'::uuid,12),
        (384,'ed432ff9-59ad-4e89-997c-0f9a663db8bc'::uuid,59),
        (408,'14db1b43-dfe9-4623-97dd-6400c4f1079a'::uuid,17),
        (422,'ef954041-26be-4c7a-b987-3a1ab0457bc1'::uuid,2),
        (460,'1344b4db-cac8-4e45-a8d8-fb90c82cd666'::uuid,90),
        (473,'8ebf2c1e-8661-4278-9094-a55310a7e152'::uuid,103),
        (490,'92314a3c-6772-44ac-ac12-eac0df4c92c9'::uuid,120)
      ) m(id,winner_id,sim_account_id)
      JOIN live_strategies s USING(id,winner_id,sim_account_id)
      WHERE s.role='live' AND s.is_enabled AND s.execution_status='execution_verified') <> 7 THEN
    RAISE EXCEPTION '#1216 refused: promoted live-seat manifest identity/health drift';
  END IF;

  -- ---- Capture before-state (bench + live) for receipts and the unchanged-live invariant ----
  CREATE TEMP TABLE _1216_before(decision_key text primary key, bench_id int, live_id int, source jsonb, before_state jsonb, live_before jsonb) ON COMMIT DROP;
  INSERT INTO _1216_before
  SELECT '1216:bench'||b.id||':live'||s.id, b.id, s.id,
         jsonb_build_object('promotion_live_strategy_id',s.id,'preserve_enabled_live',true,'live_role','live'),
         jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s),'account',to_jsonb(sa),'winner',to_jsonb(w)),
         to_jsonb(s)
  FROM forward_test_bench b
    JOIN live_strategies s ON s.id = CASE b.id WHEN 121 THEN 254 WHEN 242 THEN 384 WHEN 265 THEN 408 WHEN 279 THEN 422 WHEN 317 THEN 460 WHEN 330 THEN 473 WHEN 347 THEN 490 END
    JOIN sim_accounts sa ON sa.id=b.sim_account_id JOIN winners w ON w.id=b.winner_id
  WHERE b.id IN (121,242,265,279,317,330,347);
  IF (SELECT count(*) FROM _1216_before) <> 7 THEN RAISE EXCEPTION '#1216 refused: before-state capture was not seven rows'; END IF;

  -- ---- Exact per-row retirements (no fuzzy predicate, no bulk update). ONLY forward_test_bench. ----
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=121 AND winner_id='2a6d002f-95e9-4d8c-8dbb-e401d792c62a' AND sim_account_id=12  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 121'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=242 AND winner_id='ed432ff9-59ad-4e89-997c-0f9a663db8bc' AND sim_account_id=59  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 242'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=265 AND winner_id='14db1b43-dfe9-4623-97dd-6400c4f1079a' AND sim_account_id=17  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 265'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=279 AND winner_id='ef954041-26be-4c7a-b987-3a1ab0457bc1' AND sim_account_id=2   AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 279'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=317 AND winner_id='1344b4db-cac8-4e45-a8d8-fb90c82cd666' AND sim_account_id=90  AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 317'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=330 AND winner_id='8ebf2c1e-8661-4278-9094-a55310a7e152' AND sim_account_id=103 AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 330'; END IF;
  UPDATE forward_test_bench SET status='retired', retire_reason='allocator_release_certified', retired_at=clock_timestamp() WHERE id=347 AND winner_id='92314a3c-6772-44ac-ac12-eac0df4c92c9' AND sim_account_id=120 AND status='graduated' AND graduated_eval_at IS NOT NULL AND graduated_pa_at IS NOT NULL AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>1 THEN RAISE EXCEPTION '#1216 lost graduated bench 347'; END IF;

  -- ---- Late invariant: the seven live seats were NOT touched by this migration ----
  IF EXISTS (SELECT 1 FROM live_strategies s JOIN _1216_before x ON x.live_id=s.id WHERE to_jsonb(s) IS DISTINCT FROM x.live_before) THEN
    RAISE EXCEPTION '#1216 late invariant: a promoted live seat changed';
  END IF;

  -- ---- Own-delta audit assertion: exactly -7 on the two affected classes, everything else unchanged ----
  SELECT * INTO after_audit FROM audit_evidence_velocity_allocator();
  IF after_audit.bench_without_live <> before_audit.bench_without_live - 7
     OR after_audit.ledger_divergence <> before_audit.ledger_divergence - 7
     OR after_audit.duplicate_bench_winners <> before_audit.duplicate_bench_winners
     OR after_audit.bench_multi_occupancy <> before_audit.bench_multi_occupancy
     OR after_audit.duplicate_live_winners <> before_audit.duplicate_live_winners
     OR after_audit.live_multi_occupancy <> before_audit.live_multi_occupancy
     OR after_audit.live_without_bench <> before_audit.live_without_bench THEN
    RAISE EXCEPTION '#1216 late invariant: own-delta violated — before(bwl=%,ld=%) after(bwl=%,ld=%); other classes must be unchanged',
      before_audit.bench_without_live, before_audit.ledger_divergence, after_audit.bench_without_live, after_audit.ledger_divergence;
  END IF;

  -- ---- Immutable receipts (trigger blocks UPDATE/DELETE; INSERT is allowed) ----
  INSERT INTO evidence_velocity_ledger_reconciliation_decisions(decision_key,repair_phase,decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,before_state,after_state,provenance)
  SELECT x.decision_key,'repair','release_promoted_live',x.bench_id,x.live_id,b.winner_id,b.sim_account_id,x.source,x.before_state,
    jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s),'account',to_jsonb(sa),'winner',to_jsonb(w)),
    jsonb_build_object('issue',1216,'manifest','closed-exact-seven','own_delta',true,'owner_only',true)
  FROM _1216_before x JOIN forward_test_bench b ON b.id=x.bench_id JOIN live_strategies s ON s.id=x.live_id JOIN sim_accounts sa ON sa.id=b.sim_account_id JOIN winners w ON w.id=b.winner_id;
  GET DIAGNOSTICS decisions=ROW_COUNT; IF decisions<>7 THEN RAISE EXCEPTION '#1216 late invariant: decision insert count was % not 7', decisions; END IF;

  RAISE NOTICE '#1216 applied: seven immutable reconciliation decisions; bench_without_live %->%, ledger_divergence %->%',
    before_audit.bench_without_live, after_audit.bench_without_live, before_audit.ledger_divergence, after_audit.ledger_divergence;
END $$;

COMMIT;
