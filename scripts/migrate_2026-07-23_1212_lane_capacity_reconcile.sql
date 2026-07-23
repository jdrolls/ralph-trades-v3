-- #1212 owner-applied, row-scoped lane-capacity reconciliation.
-- Selection policy: never retire a seat with an open position (gotcha #83); retire
-- exec_failed before verifying (#1197 triage, 0/15 graduated), then lowest
-- matched_trades and highest live_strategies.id on ties. This frozen manifest is exact.
-- Apply as the database owner only: psql -X -v ON_ERROR_STOP=1 -f - < scripts/migrate_2026-07-23_1212_lane_capacity_reconcile.sql
-- The probes are intentionally outside BEGIN: confirm the owner-selected database/port.
SELECT current_database(), inet_server_port();
SELECT conrelid::regclass::text AS table_name, conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid IN ('forward_test_bench'::regclass, 'live_strategies'::regclass)
ORDER BY 1, 2;

BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';

-- New literal guard: this is the complete currently-supported closed set plus #1212.
-- The recreate only proceeds from EXACTLY the expected eleven-literal pre-state; the
-- twelve-literal post-state (idempotent re-apply) is left untouched; anything else is
-- a drifted closed set that must be re-reviewed, never silently narrowed by a
-- hard-coded allowlist.
DO $$
DECLARE
  live_literals text[];
  expected_pre text[] := ARRAY[
    'allocator_release_certified','allocator_replacement','allocator_rollback',
    'cross_firm_collapse','decay','edge_rejected_post_verify','quarantine',
    'rotated_out','rule_violation','timeout','upstream_demoted']::text[];
  expected_post text[] := ARRAY[
    'allocator_release_certified','allocator_replacement','allocator_rollback',
    'cross_firm_collapse','decay','edge_rejected_post_verify','over_capacity_reconcile',
    'quarantine','rotated_out','rule_violation','timeout','upstream_demoted']::text[];
BEGIN
  SELECT array_agg(DISTINCT m[1] ORDER BY m[1]) INTO live_literals
  FROM pg_constraint c, regexp_matches(pg_get_constraintdef(c.oid), '''([a-z_]+)''::text', 'g') m
  WHERE c.conrelid='forward_test_bench'::regclass AND c.conname='bench_retire_reason_chk';
  IF live_literals = expected_post THEN
    RAISE NOTICE '#1212: retire-reason closed set already extended — leaving constraint untouched';
  ELSIF live_literals = expected_pre THEN
    EXECUTE 'ALTER TABLE forward_test_bench DROP CONSTRAINT bench_retire_reason_chk';
    EXECUTE $ddl$ALTER TABLE forward_test_bench ADD CONSTRAINT bench_retire_reason_chk CHECK (
      retire_reason IS NULL OR retire_reason::text = ANY (ARRAY[
        'decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out',
        'cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified',
        'allocator_replacement','allocator_rollback','over_capacity_reconcile'
      ]::text[]))$ddl$;
  ELSE
    RAISE EXCEPTION '#1212 refused: bench_retire_reason_chk closed set drifted from expected literals (found %)', live_literals;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass
      AND conname='bench_retire_reason_chk'
      AND pg_get_constraintdef(oid) LIKE '%over_capacity_reconcile%'
  ) THEN RAISE EXCEPTION '#1212 refused: retire-reason closed-set extension did not verify'; END IF;
END $$;

CREATE TABLE IF NOT EXISTS evidence_velocity_lane_reconciliation_decisions (
  decision_key text PRIMARY KEY,
  repair_phase text NOT NULL CHECK (repair_phase IN ('repair')),
  decision_type text NOT NULL CHECK (decision_type IN ('retire_over_capacity')),
  bench_id integer NOT NULL, live_strategy_id integer NOT NULL, winner_id uuid NOT NULL, sim_account_id integer NOT NULL,
  source_evidence jsonb NOT NULL CHECK (jsonb_typeof(source_evidence)='object'),
  before_state jsonb NOT NULL CHECK (jsonb_typeof(before_state)='object'),
  after_state jsonb NOT NULL CHECK (jsonb_typeof(after_state)='object'),
  provenance jsonb NOT NULL CHECK (jsonb_typeof(provenance)='object'),
  repair_txid bigint NOT NULL DEFAULT txid_current(), repair_actor name NOT NULL DEFAULT current_user,
  repaired_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE OR REPLACE FUNCTION evidence_velocity_lane_reconciliation_immutable()
RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN RAISE EXCEPTION 'evidence velocity lane reconciliation decisions are immutable'; END $f$;
DROP TRIGGER IF EXISTS trg_evidence_velocity_lane_reconciliation_immutable ON evidence_velocity_lane_reconciliation_decisions;
CREATE TRIGGER trg_evidence_velocity_lane_reconciliation_immutable
  BEFORE UPDATE OR DELETE ON evidence_velocity_lane_reconciliation_decisions
  FOR EACH ROW EXECUTE FUNCTION evidence_velocity_lane_reconciliation_immutable();
REVOKE ALL ON TABLE evidence_velocity_lane_reconciliation_decisions FROM PUBLIC;
REVOKE ALL ON FUNCTION evidence_velocity_lane_reconciliation_immutable() FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_lane_reconciliation_decisions FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_lane_reconciliation_immutable() FROM ralph';
  END IF;
END $$;

DO $$
DECLARE
  missing text;
  n integer;
  audit record;
  pre_bench_without_live bigint;
  pre_ledger_divergence bigint;
  expected_keys text[] := ARRAY[
    '1212:bench250:live392','1212:bench254:live389','1212:bench256:live382',
    '1212:bench267:live410','1212:bench334:live477','1212:bench399:live542'];
  expected_targets text[] := ARRAY[
    'sha256:0cfd49e2be9066e771b7b8759b88fc7957f49a203935372085054acaedb588ed',
    'sha256:4acbf11b673a3e0501c9be80257f3079afd4691636c9b7b82a4fff2dd31cef52',
    'sha256:69075e1ffc85c021f448d5a0a6d30bafafbddec99dec71eacce0f2b93adb9684',
    'sha256:e693c3852fae00ddfb8443f97438eef61b2408554b15661e749bea83bcd092d7'];
  over_targets text[];
  actual_targets text[];
  rows_changed integer;
BEGIN
  PERFORM pg_advisory_xact_lock(1212072326);
  -- live_positions is deliberately table-locked (unlike #1112, whose seats were already
  -- disabled): Postgres cannot row-lock against INSERTs, and only the SHARE lock closes
  -- the race where a fill opens a position on a manifest seat between the open-position
  -- check and the disable (gotcha #83). Executor impact is bounded: lock_timeout=3s means
  -- THIS migration aborts if the lock is contended, and once held the block spans only
  -- this millisecond-scale DO block, well under the executor's write-retry tolerance.
  LOCK TABLE live_strategies, forward_test_bench, live_positions IN SHARE MODE;

  SELECT string_agg(t||'.'||c, ', ' ORDER BY t,c) INTO missing
  FROM (VALUES
    ('winners','id'),('winners','strategy_type_id'),('winners','instrument_id'),
    ('live_strategies','id'),('live_strategies','winner_id'),('live_strategies','sim_account_id'),
    ('live_strategies','role'),('live_strategies','is_enabled'),('live_strategies','verification_pin'),
    ('live_strategies','execution_status'),('live_strategies','archetype_key'),('live_strategies','matched_trades'),('live_strategies','updated_at'),
    ('forward_test_bench','id'),('forward_test_bench','winner_id'),('forward_test_bench','sim_account_id'),
    ('forward_test_bench','status'),('forward_test_bench','retire_reason'),('forward_test_bench','retired_at'),
    ('live_positions','live_strategy_id'),('live_positions','closed_at'),
    ('archetype_catalog_snapshots','id'),('archetype_catalog_snapshots','is_current'),
    ('archetype_catalog_targets','snapshot_id'),('archetype_catalog_targets','target_id'),
    ('archetype_catalog_targets','archetype_key'),('archetype_catalog_targets','key_schema_version'),
    ('archetype_catalog_targets','execution_fingerprint'),('archetype_catalog_targets','fingerprint_schema_version'),
    ('archetype_catalog_targets','strategy_type_id'),('archetype_catalog_targets','instrument_id'),
    ('archetype_verdicts','archetype_key'),('archetype_verdicts','key_schema_version'),
    ('archetype_verdicts','execution_fingerprint'),('archetype_verdicts','fingerprint_schema_version')
  ) req(t,c) LEFT JOIN information_schema.columns ic
    ON ic.table_schema='public' AND ic.table_name=req.t AND ic.column_name=req.c
  WHERE ic.column_name IS NULL;
  IF missing IS NOT NULL THEN RAISE EXCEPTION '#1212 refused: required source columns missing: %', missing; END IF;
  IF to_regprocedure('assert_evidence_velocity_audit()') IS NULL
     OR to_regprocedure('audit_evidence_velocity_allocator()') IS NULL THEN
    RAISE EXCEPTION '#1212 refused: allocator audit functions are not installed';
  END IF;

  IF (SELECT count(*) FROM archetype_catalog_snapshots WHERE is_current=true) <> 1 THEN
    RAISE EXCEPTION '#1212 refused: expected exactly one current archetype catalog snapshot';
  END IF;
  SELECT array_agg(target_id ORDER BY target_id) INTO actual_targets
  FROM archetype_catalog_targets WHERE snapshot_id=(SELECT id FROM archetype_catalog_snapshots WHERE is_current=true)
    AND target_id=ANY(expected_targets);
  IF actual_targets IS DISTINCT FROM expected_targets THEN
    RAISE EXCEPTION '#1212 refused: frozen target set is absent from current snapshot';
  END IF;

  -- Receipt rows make a reapply a proof of the prior after-state, never a second write.
  SELECT count(*) INTO n FROM evidence_velocity_lane_reconciliation_decisions;
  IF n > 0 THEN
    IF n <> 6 OR (SELECT array_agg(decision_key ORDER BY decision_key)
                    FROM evidence_velocity_lane_reconciliation_decisions) IS DISTINCT FROM expected_keys
       OR EXISTS (SELECT 1 FROM evidence_velocity_lane_reconciliation_decisions WHERE repair_phase<>'repair' OR decision_type<>'retire_over_capacity') THEN
      RAISE EXCEPTION '#1212 refused: partial or mismatched prior reconciliation decision set';
    END IF;
    IF EXISTS (
      SELECT 1 FROM evidence_velocity_lane_reconciliation_decisions d
      LEFT JOIN forward_test_bench b ON b.id=d.bench_id AND b.winner_id=d.winner_id AND b.sim_account_id=d.sim_account_id
      LEFT JOIN live_strategies s ON s.id=d.live_strategy_id AND s.winner_id=d.winner_id AND s.sim_account_id=d.sim_account_id
      WHERE b.id IS NULL OR s.id IS NULL
         OR to_jsonb(b) IS DISTINCT FROM d.after_state->'bench'
         OR (to_jsonb(s)-'updated_at') IS DISTINCT FROM ((d.after_state->'live')-'updated_at')
    ) THEN RAISE EXCEPTION '#1212 refused: exact prior reconciliation state has drifted'; END IF;
    SELECT * INTO audit FROM audit_evidence_velocity_allocator();
    IF ROW(audit.duplicate_bench_winners,audit.bench_multi_occupancy,audit.duplicate_live_winners,audit.live_multi_occupancy,audit.live_without_bench)
       IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint) THEN
      RAISE EXCEPTION '#1212 refused: ledger audit shows duplicate/multi-occupancy or live-without-bench corruption on idempotent re-apply';
    END IF;
    RAISE NOTICE '#1212 idempotent: exact six lane reconciliation receipts already applied';
    RETURN;
  END IF;

  -- This is deliberately the allocator's exact lane join, not a fuzzy archetype count.
  WITH current_targets AS (
    SELECT t.* FROM archetype_catalog_targets t JOIN archetype_catalog_snapshots s ON s.id=t.snapshot_id WHERE s.is_current
  ), lanes AS (
    SELECT t.target_id,count(cls.id)::integer AS lanes FROM current_targets t
    LEFT JOIN live_strategies cls ON cls.role='bench' AND cls.is_enabled=true AND cls.archetype_key=t.archetype_key
    LEFT JOIN winners cw ON cw.id=cls.winner_id AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id
    LEFT JOIN archetype_verdicts cav ON cav.archetype_key=t.archetype_key AND cav.key_schema_version=t.key_schema_version
      AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version
    WHERE (cls.id IS NULL OR (cw.id IS NOT NULL AND cav.archetype_key IS NOT NULL)) GROUP BY t.target_id
  ) SELECT array_agg(target_id ORDER BY target_id) INTO over_targets FROM lanes WHERE lanes>4;
  IF over_targets IS DISTINCT FROM expected_targets THEN RAISE EXCEPTION '#1212 refused: over-capacity target set mismatch'; END IF;

  IF EXISTS (
    WITH expected(target_id,before_lanes) AS (VALUES
      ('sha256:4acbf11b673a3e0501c9be80257f3079afd4691636c9b7b82a4fff2dd31cef52',7),
      ('sha256:69075e1ffc85c021f448d5a0a6d30bafafbddec99dec71eacce0f2b93adb9684',5),
      ('sha256:0cfd49e2be9066e771b7b8759b88fc7957f49a203935372085054acaedb588ed',5),
      ('sha256:e693c3852fae00ddfb8443f97438eef61b2408554b15661e749bea83bcd092d7',5)
    ), current_targets AS (SELECT t.* FROM archetype_catalog_targets t JOIN archetype_catalog_snapshots s ON s.id=t.snapshot_id WHERE s.is_current),
    lanes AS (SELECT t.target_id,count(cls.id)::integer AS lanes FROM current_targets t LEFT JOIN live_strategies cls ON cls.role='bench' AND cls.is_enabled AND cls.archetype_key=t.archetype_key
      LEFT JOIN winners cw ON cw.id=cls.winner_id AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id
      LEFT JOIN archetype_verdicts cav ON cav.archetype_key=t.archetype_key AND cav.key_schema_version=t.key_schema_version AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version
      WHERE cls.id IS NULL OR (cw.id IS NOT NULL AND cav.archetype_key IS NOT NULL) GROUP BY t.target_id)
    SELECT 1 FROM expected e LEFT JOIN lanes l USING(target_id) WHERE l.lanes IS DISTINCT FROM e.before_lanes
  ) THEN RAISE EXCEPTION '#1212 refused: expected before-count mismatch'; END IF;

  -- execution_status is pinned to each seat's probed value: the selection policy
  -- (exec_failed before verifying, lowest matched) is only valid for the states it
  -- was computed against. ANY status transition since the probe — graduation,
  -- exec_failed->verifying recovery (#1173), verifying->exec_failed — re-opens the
  -- selection and must refuse for operator re-review.
  IF EXISTS (SELECT 1 FROM (VALUES
      (382,256,'0ae8b0a3-431f-4015-9275-47b2a41f7ad2'::uuid,48,'exec_failed'),(410,267,'0dbacd8a-c6e1-4377-b8a1-057294b232a3'::uuid,38,'exec_failed'),
      (542,399,'39c66bb9-70ef-4cbe-b14d-d55b8d8ad310'::uuid,172,'verifying'),(389,254,'bdb6d021-09e1-4a84-a6cf-3dbaec9f4228'::uuid,6,'exec_failed'),
      (477,334,'686818ee-4ea6-49f2-85d6-e999de118f3f'::uuid,107,'verifying'),(392,250,'56fffcd7-1239-4466-a03e-aa9aa996189c'::uuid,20,'exec_failed')
    ) m(live_id,bench_id,winner_id,sim_account_id,pinned_status)
    LEFT JOIN live_strategies s ON s.id=m.live_id AND s.winner_id=m.winner_id AND s.sim_account_id=m.sim_account_id
    WHERE s.id IS NULL OR s.role<>'bench' OR NOT s.is_enabled OR s.verification_pin OR s.execution_status IS DISTINCT FROM m.pinned_status) THEN
    RAISE EXCEPTION '#1212 refused: manifest live identity/state drift';
  END IF;
  IF EXISTS (SELECT 1 FROM (VALUES
      (382,256,'0ae8b0a3-431f-4015-9275-47b2a41f7ad2'::uuid,48),(410,267,'0dbacd8a-c6e1-4377-b8a1-057294b232a3'::uuid,38),
      (542,399,'39c66bb9-70ef-4cbe-b14d-d55b8d8ad310'::uuid,172),(389,254,'bdb6d021-09e1-4a84-a6cf-3dbaec9f4228'::uuid,6),
      (477,334,'686818ee-4ea6-49f2-85d6-e999de118f3f'::uuid,107),(392,250,'56fffcd7-1239-4466-a03e-aa9aa996189c'::uuid,20)
    ) m(live_id,bench_id,winner_id,sim_account_id)
    LEFT JOIN forward_test_bench b ON b.id=m.bench_id AND b.winner_id=m.winner_id AND b.sim_account_id=m.sim_account_id
    WHERE b.id IS NULL OR b.status<>'testing' OR b.retire_reason IS NOT NULL OR b.retired_at IS NOT NULL) THEN
    RAISE EXCEPTION '#1212 refused: manifest bench identity/state drift';
  END IF;
  IF EXISTS (SELECT 1 FROM live_positions p WHERE p.closed_at IS NULL AND p.live_strategy_id IN (382,410,542,389,477,392)) THEN
    RAISE EXCEPTION '#1212 refused: manifest seat has an open position';
  END IF;
  -- Ledger-audit gate: this migration owns only its own delta. The duplicate/
  -- multi-occupancy/live-without-bench invariants must be clean, but the
  -- pre-existing bench_without_live divergence (#1216 — graduated bench rows whose
  -- live seat was released without retiring the bench row) passes through UNCHANGED:
  -- paired retire+disable writes cannot move it, and requiring zero here would
  -- deadlock this P1 on an unrelated producer bug.
  SELECT * INTO audit FROM audit_evidence_velocity_allocator();
  IF ROW(audit.duplicate_bench_winners,audit.bench_multi_occupancy,audit.duplicate_live_winners,audit.live_multi_occupancy,audit.live_without_bench)
     IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint) THEN
    RAISE EXCEPTION '#1212 refused: pre-write ledger audit shows duplicate/multi-occupancy or live-without-bench corruption (%,%,%,%,%)',
      audit.duplicate_bench_winners,audit.bench_multi_occupancy,audit.duplicate_live_winners,audit.live_multi_occupancy,audit.live_without_bench;
  END IF;
  pre_bench_without_live := audit.bench_without_live;
  pre_ledger_divergence := audit.ledger_divergence;

  CREATE TEMP TABLE _1212_before(decision_key text PRIMARY KEY,bench_id integer,live_id integer,winner_id uuid,sim_account_id integer,before_state jsonb) ON COMMIT DROP;
  INSERT INTO _1212_before
  SELECT '1212:bench'||b.id||':live'||s.id,b.id,s.id,b.winner_id,b.sim_account_id,
    jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s))
  FROM (VALUES (382,256),(410,267),(542,399),(389,254),(477,334),(392,250)) m(live_id,bench_id)
  JOIN forward_test_bench b ON b.id=m.bench_id JOIN live_strategies s ON s.id=m.live_id
  WHERE b.winner_id=s.winner_id AND b.sim_account_id=s.sim_account_id;
  IF (SELECT count(*) FROM _1212_before)<>6 THEN RAISE EXCEPTION '#1212 refused: before-state capture was not six rows'; END IF;

  UPDATE forward_test_bench SET status='retired',retire_reason='over_capacity_reconcile',retired_at=clock_timestamp() WHERE id=256 AND winner_id='0ae8b0a3-431f-4015-9275-47b2a41f7ad2' AND sim_account_id=48 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost bench 256'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=382 AND winner_id='0ae8b0a3-431f-4015-9275-47b2a41f7ad2' AND sim_account_id=48 AND role='bench' AND NOT verification_pin AND is_enabled; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost live 382'; END IF;
  UPDATE forward_test_bench SET status='retired',retire_reason='over_capacity_reconcile',retired_at=clock_timestamp() WHERE id=267 AND winner_id='0dbacd8a-c6e1-4377-b8a1-057294b232a3' AND sim_account_id=38 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost bench 267'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=410 AND winner_id='0dbacd8a-c6e1-4377-b8a1-057294b232a3' AND sim_account_id=38 AND role='bench' AND NOT verification_pin AND is_enabled; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost live 410'; END IF;
  UPDATE forward_test_bench SET status='retired',retire_reason='over_capacity_reconcile',retired_at=clock_timestamp() WHERE id=399 AND winner_id='39c66bb9-70ef-4cbe-b14d-d55b8d8ad310' AND sim_account_id=172 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost bench 399'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=542 AND winner_id='39c66bb9-70ef-4cbe-b14d-d55b8d8ad310' AND sim_account_id=172 AND role='bench' AND NOT verification_pin AND is_enabled; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost live 542'; END IF;
  UPDATE forward_test_bench SET status='retired',retire_reason='over_capacity_reconcile',retired_at=clock_timestamp() WHERE id=254 AND winner_id='bdb6d021-09e1-4a84-a6cf-3dbaec9f4228' AND sim_account_id=6 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost bench 254'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=389 AND winner_id='bdb6d021-09e1-4a84-a6cf-3dbaec9f4228' AND sim_account_id=6 AND role='bench' AND NOT verification_pin AND is_enabled; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost live 389'; END IF;
  UPDATE forward_test_bench SET status='retired',retire_reason='over_capacity_reconcile',retired_at=clock_timestamp() WHERE id=334 AND winner_id='686818ee-4ea6-49f2-85d6-e999de118f3f' AND sim_account_id=107 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost bench 334'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=477 AND winner_id='686818ee-4ea6-49f2-85d6-e999de118f3f' AND sim_account_id=107 AND role='bench' AND NOT verification_pin AND is_enabled; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost live 477'; END IF;
  UPDATE forward_test_bench SET status='retired',retire_reason='over_capacity_reconcile',retired_at=clock_timestamp() WHERE id=250 AND winner_id='56fffcd7-1239-4466-a03e-aa9aa996189c' AND sim_account_id=20 AND status='testing' AND retire_reason IS NULL AND retired_at IS NULL; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost bench 250'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=392 AND winner_id='56fffcd7-1239-4466-a03e-aa9aa996189c' AND sim_account_id=20 AND role='bench' AND NOT verification_pin AND is_enabled; GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>1 THEN RAISE EXCEPTION '#1212 lost live 392'; END IF;

  WITH expected(target_id,after_lanes) AS (VALUES
    ('sha256:4acbf11b673a3e0501c9be80257f3079afd4691636c9b7b82a4fff2dd31cef52',4),
    ('sha256:69075e1ffc85c021f448d5a0a6d30bafafbddec99dec71eacce0f2b93adb9684',4),
    ('sha256:0cfd49e2be9066e771b7b8759b88fc7957f49a203935372085054acaedb588ed',4),
    ('sha256:e693c3852fae00ddfb8443f97438eef61b2408554b15661e749bea83bcd092d7',4)
  ), current_targets AS (SELECT t.* FROM archetype_catalog_targets t JOIN archetype_catalog_snapshots cs ON cs.id=t.snapshot_id WHERE cs.is_current),
  lanes AS (SELECT t.target_id,count(cls.id)::integer AS lanes FROM current_targets t LEFT JOIN live_strategies cls ON cls.role='bench' AND cls.is_enabled AND cls.archetype_key=t.archetype_key LEFT JOIN winners cw ON cw.id=cls.winner_id AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id LEFT JOIN archetype_verdicts cav ON cav.archetype_key=t.archetype_key AND cav.key_schema_version=t.key_schema_version AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version WHERE cls.id IS NULL OR (cw.id IS NOT NULL AND cav.archetype_key IS NOT NULL) GROUP BY t.target_id)
  SELECT array_agg(e.target_id ORDER BY e.target_id) INTO actual_targets FROM expected e JOIN lanes l USING(target_id) WHERE l.lanes=e.after_lanes;
  IF actual_targets IS DISTINCT FROM expected_targets THEN RAISE EXCEPTION '#1212 late invariant: target lane counts are not exactly four'; END IF;
  IF EXISTS (WITH current_targets AS (SELECT t.* FROM archetype_catalog_targets t JOIN archetype_catalog_snapshots cs ON cs.id=t.snapshot_id WHERE cs.is_current) SELECT 1 FROM current_targets t JOIN live_strategies cls ON cls.role='bench' AND cls.is_enabled AND cls.archetype_key=t.archetype_key JOIN winners cw ON cw.id=cls.winner_id AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id JOIN archetype_verdicts cav ON cav.archetype_key=t.archetype_key AND cav.key_schema_version=t.key_schema_version AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version GROUP BY t.target_id HAVING count(cls.id)>4) THEN RAISE EXCEPTION '#1212 late invariant: current snapshot still has over-capacity target'; END IF;

  INSERT INTO evidence_velocity_lane_reconciliation_decisions(decision_key,repair_phase,decision_type,bench_id,live_strategy_id,winner_id,sim_account_id,source_evidence,before_state,after_state,provenance)
  SELECT x.decision_key,'repair','retire_over_capacity',x.bench_id,x.live_id,x.winner_id,x.sim_account_id,
    jsonb_build_object('issue',1212,'selection_policy','exec_failed_then_lowest_matched_trades_highest_live_id','open_position_checked',true),x.before_state,
    jsonb_build_object('bench',to_jsonb(b),'live',to_jsonb(s)),jsonb_build_object('manifest','closed-exact-six','owner_only',true)
  FROM _1212_before x JOIN forward_test_bench b ON b.id=x.bench_id JOIN live_strategies s ON s.id=x.live_id;
  GET DIAGNOSTICS rows_changed=ROW_COUNT; IF rows_changed<>6 THEN RAISE EXCEPTION '#1212 late invariant: receipt insert count was % not 6',rows_changed; END IF;
  SELECT * INTO audit FROM audit_evidence_velocity_allocator();
  IF ROW(audit.duplicate_bench_winners,audit.bench_multi_occupancy,audit.duplicate_live_winners,audit.live_multi_occupancy,audit.live_without_bench)
     IS DISTINCT FROM ROW(0::bigint,0::bigint,0::bigint,0::bigint,0::bigint)
     OR audit.bench_without_live <> pre_bench_without_live
     OR audit.ledger_divergence <> pre_ledger_divergence THEN
    RAISE EXCEPTION '#1212 late invariant: ledger audit changed across reconciliation (bench_without_live %->%, ledger_divergence %->%)',
      pre_bench_without_live,audit.bench_without_live,pre_ledger_divergence,audit.ledger_divergence;
  END IF;
  RAISE NOTICE '#1212 applied: six immutable lane-capacity reconciliation decisions; four targets at four lanes';
END $$;
COMMIT;
