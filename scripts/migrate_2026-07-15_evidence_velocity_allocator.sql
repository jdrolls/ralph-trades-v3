-- #1099 evidence-velocity persistence and deliberately narrow bench writers.
-- This migration is additive/idempotent. It installs no scheduler and grants no rights.
-- The identity and source-schema probes are intentionally before BEGIN: an operator sees
-- the exact database/port and the closed sets that admit the literals below before DDL.
SELECT current_database(), inet_server_port();
SELECT table_name, column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name IN ('winners','runs','instruments','sim_accounts','prop_farm_accounts',
    'instrument_roll_calendar','instrument_sl_floor','forward_test_config','forward_test_bench',
    'live_strategies','live_positions','live_orders','nt_executions','archetype_verdicts','archetype_catalog_snapshots',
    'archetype_catalog_targets')
ORDER BY table_name, ordinal_position;
SELECT conrelid::regclass::text AS table_name, conname, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conrelid IN ('forward_test_bench'::regclass, 'live_strategies'::regclass,
  'prop_farm_accounts'::regclass, 'archetype_verdicts'::regclass)
ORDER BY 1, conname;

BEGIN;

DO $$
DECLARE missing text;
BEGIN
  SELECT string_agg(req.table_name || '.' || req.column_name, ', ' ORDER BY req.table_name, req.column_name)
    INTO missing
  FROM (VALUES
    ('winners','id'),('winners','run_id'),('winners','instrument_id'),('winners','parameters'),('winners','edge_status'),
    ('winners','net_profit'),('winners','trials_at_discovery'),('winners','apex_potential_score'),('winners','best_session'),('winners','trades_per_tradeable_day'),
    ('runs','id'),('runs','backtest_end'),('instruments','id'),('instruments','active'),
    ('sim_accounts','id'),('sim_accounts','role'),('prop_farm_accounts','sim_account_id'),('prop_farm_accounts','status'),
    ('instrument_roll_calendar','instrument_id'),('instrument_roll_calendar','roll_date'),
    ('instrument_sl_floor','instrument_id'),('instrument_sl_floor','min_sl_ticks'),
    ('forward_test_config','firm'),('forward_test_config','enabled'),
    ('forward_test_bench','id'),('forward_test_bench','winner_id'),('forward_test_bench','firm'),
    ('forward_test_bench','sim_account_id'),('forward_test_bench','status'),('forward_test_bench','retire_reason'),
    ('forward_test_bench','backtest_expectancy_per_trade'),('forward_test_bench','backtest_pa_score_at_enrollment'),
    ('forward_test_bench','backtest_eval_score_at_enrollment'),('forward_test_bench','backtest_training_end_date'),
    ('forward_test_bench','expected_weekly_trades'),('forward_test_bench','firms'),('forward_test_bench','enrolled_at'),
    ('live_strategies','id'),('live_strategies','winner_id'),('live_strategies','sim_account_id'),
    ('live_strategies','role'),('live_strategies','is_enabled'),('live_strategies','session_start'),
    ('live_strategies','session_end'),('live_strategies','created_at'),('live_strategies','updated_at'),
    ('live_strategies','archetype_key'),('live_strategies','matched_trades'),('live_strategies','execution_verified_at'),('live_strategies','fail_reason'),
    ('live_strategies','execution_status'),('live_strategies','t0_count'),('live_strategies','last_signal_time'),
    ('live_positions','live_strategy_id'),('live_positions','closed_at'),
    ('live_orders','id'),('live_orders','live_strategy_id'),('live_orders','filled_quantity'),
    ('nt_executions','matched_order_id'),('nt_executions','matched_position_id'),('nt_executions','reconciled_at'),
    ('archetype_verdicts','archetype_key'),('archetype_verdicts','execution_fingerprint'),
    ('archetype_verdicts','key_schema_version'),('archetype_verdicts','fingerprint_schema_version'),
    ('archetype_verdicts','pooled_matched'),('archetype_verdicts','source_run_at'),
    ('archetype_verdicts','status'),('archetype_verdicts','lifecycle_status'),
    ('archetype_catalog_snapshots','id'),('archetype_catalog_snapshots','is_current'),('archetype_catalog_snapshots','created_at'),
    ('archetype_catalog_targets','snapshot_id'),('archetype_catalog_targets','target_id'),
    ('archetype_catalog_targets','archetype_key'),('archetype_catalog_targets','execution_fingerprint'),
    ('archetype_catalog_targets','candidate_supply'),('archetype_catalog_targets','edge_validated_supply'),
    ('archetype_catalog_targets','lifecycle_status'),('archetype_catalog_targets','blockers'),('archetype_catalog_targets','lane'),
    ('archetype_catalog_targets','key_schema_version'),('archetype_catalog_targets','fingerprint_schema_version')
  ) AS req(table_name,column_name)
  LEFT JOIN information_schema.columns c ON c.table_schema='public'
    AND c.table_name=req.table_name AND c.column_name=req.column_name
  WHERE c.column_name IS NULL;
  IF missing IS NOT NULL THEN RAISE EXCEPTION '#1099 refused: required source columns missing: %', missing; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass AND contype='c') THEN
    RAISE EXCEPTION '#1099 refused: forward_test_bench has no CHECK constraints to inspect';
  END IF;
END $$;

-- These are a strict superset of the existing retired-reason closed set.  The preceding
-- probe deliberately prints the old definition before these new writer literals exist.
ALTER TABLE forward_test_bench DROP CONSTRAINT IF EXISTS bench_retire_reason_chk;
ALTER TABLE forward_test_bench ADD CONSTRAINT bench_retire_reason_chk CHECK (
  retire_reason IS NULL OR retire_reason::text = ANY (ARRAY[
    'decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out',
    'cross_firm_collapse','edge_rejected_post_verify','allocator_release_certified',
    'allocator_replacement','allocator_rollback'
  ]::text[])
);

CREATE TABLE IF NOT EXISTS evidence_velocity_plans (
  id bigserial PRIMARY KEY,
  plan_hash text NOT NULL UNIQUE,
  mode text NOT NULL CHECK (mode IN ('observe','bounded_write','campaign')),
  generated_at timestamptz NOT NULL DEFAULT now(), input_as_of timestamptz NOT NULL,
  body jsonb NOT NULL, applied_at timestamptz, rollback_manifest jsonb NOT NULL DEFAULT '[]'::jsonb
);
CREATE TABLE IF NOT EXISTS evidence_velocity_actions (
  id bigserial PRIMARY KEY, plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id),
  action_key text NOT NULL, disposition text NOT NULL CHECK (disposition IN
    ('keep','repair','replace_candidate','release_certified','blocked')),
  classification text NOT NULL CHECK (classification IN ('no_counterfactual_signal','signal_not_emitted',
    'expected_gate_block','order_not_sent','broker_not_filled','fill_not_reconciled','fidelity_failed',
    'healthy_accruing','certified','blocked_data','unknown_degraded')),
  live_strategy_id integer, winner_id uuid, fingerprint text, payload jsonb NOT NULL DEFAULT '{}'::jsonb,
  applied_at timestamptz, outcome jsonb, rolled_back_at timestamptz, UNIQUE(plan_id,action_key)
);
ALTER TABLE evidence_velocity_actions ADD COLUMN IF NOT EXISTS classification text;
ALTER TABLE evidence_velocity_actions ADD COLUMN IF NOT EXISTS rolled_back_at timestamptz;
UPDATE evidence_velocity_actions
   SET classification = NULLIF(payload->>'classification','')
 WHERE classification IS NULL;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM evidence_velocity_actions WHERE classification IS NULL) THEN
    RAISE EXCEPTION '#1099 refused: historical action lacks payload.classification';
  END IF;
END $$;
ALTER TABLE evidence_velocity_actions ALTER COLUMN classification SET NOT NULL;
ALTER TABLE evidence_velocity_actions DROP CONSTRAINT IF EXISTS evidence_velocity_actions_classification_check;
ALTER TABLE evidence_velocity_actions ADD CONSTRAINT evidence_velocity_actions_classification_check CHECK (classification IN
 ('no_counterfactual_signal','signal_not_emitted','expected_gate_block','order_not_sent','broker_not_filled','fill_not_reconciled','fidelity_failed','healthy_accruing','certified','blocked_data','unknown_degraded'));
CREATE INDEX IF NOT EXISTS idx_evidence_velocity_actions_unapplied ON evidence_velocity_actions(plan_id,disposition) WHERE applied_at IS NULL;

CREATE TABLE IF NOT EXISTS evidence_velocity_producer_freshness (
  plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id) ON DELETE CASCADE,
  producer text NOT NULL CHECK (producer IN ('catalog','archetype_verifier','seat_evidence')),
  observed_at timestamptz NOT NULL, is_fresh boolean NOT NULL, blockers jsonb NOT NULL DEFAULT '[]'::jsonb,
  PRIMARY KEY(plan_id,producer)
);
CREATE TABLE IF NOT EXISTS evidence_velocity_target_allocations (
  plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id) ON DELETE CASCADE,
  target_id text NOT NULL, archetype_key text NOT NULL, execution_fingerprint text NOT NULL,
  priority numeric NOT NULL, lane smallint NOT NULL CHECK (lane BETWEEN 1 AND 4),
  winner_id uuid, sim_account_id integer, blocker text,
  reason text NOT NULL, PRIMARY KEY(plan_id,target_id,lane),
  CHECK ((winner_id IS NULL) = (sim_account_id IS NULL)),
  CHECK (blocker IS NULL OR blocker IN ('candidate_supply','capacity','firm_legality','instrument_legality',
    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
    'inherited_same_fingerprint','certified_exact','blocked_data'))
);
CREATE TABLE IF NOT EXISTS evidence_velocity_target_blockers (
  plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id) ON DELETE CASCADE,
  target_id text NOT NULL,
  blocker text NOT NULL CHECK (blocker IN ('candidate_supply','capacity','firm_legality','instrument_legality',
    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
    'inherited_same_fingerprint','certified_exact','blocked_data')),
  PRIMARY KEY(plan_id,target_id,blocker)
);
CREATE TABLE IF NOT EXISTS evidence_velocity_repair_cycles (
  id bigserial PRIMARY KEY, execution_fingerprint text NOT NULL, defect_signature text NOT NULL,
  plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id), live_strategy_id integer NOT NULL,
  independently_verified_at timestamptz NOT NULL, durable_issue_reference text NOT NULL,
  outcome text NOT NULL CHECK (outcome IN ('verified_failed','verified_fixed','post_budget_rotation')),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(execution_fingerprint,defect_signature,durable_issue_reference)
);
CREATE INDEX IF NOT EXISTS idx_evidence_velocity_repair_budget
  ON evidence_velocity_repair_cycles(execution_fingerprint,defect_signature,created_at);
CREATE TABLE IF NOT EXISTS evidence_velocity_applied_actions (
  id bigserial PRIMARY KEY, action_id bigint NOT NULL UNIQUE REFERENCES evidence_velocity_actions(id),
  plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id), action_kind text NOT NULL CHECK (action_kind IN ('release_certified','replace_candidate')),
  trading_date date NOT NULL DEFAULT CURRENT_DATE, old_live_strategy_id integer NOT NULL,
  old_winner_id uuid NOT NULL, old_sim_account_id integer NOT NULL, new_winner_id uuid,
  new_sim_account_id integer, action_fingerprint text NOT NULL, seat_changed boolean NOT NULL DEFAULT true,
  applied_at timestamptz NOT NULL DEFAULT now(), rolled_back_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_evidence_velocity_daily_cap ON evidence_velocity_applied_actions(trading_date) WHERE seat_changed AND rolled_back_at IS NULL;
CREATE TABLE IF NOT EXISTS evidence_velocity_rollback_manifests (
  action_id bigint PRIMARY KEY REFERENCES evidence_velocity_actions(id), applied_action_id bigint NOT NULL UNIQUE REFERENCES evidence_velocity_applied_actions(id),
  before_state jsonb NOT NULL, after_state jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), rolled_back_at timestamptz
);

-- Immutable plan/action identity; writers may only fill outcome timestamps and manifests.
CREATE OR REPLACE FUNCTION evidence_velocity_immutable_plan() RETURNS trigger AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    RAISE EXCEPTION 'evidence velocity plans cannot be deleted';
  END IF;
  IF (to_jsonb(NEW) - ARRAY['applied_at','rollback_manifest']) IS DISTINCT FROM
     (to_jsonb(OLD) - ARRAY['applied_at','rollback_manifest']) THEN
    RAISE EXCEPTION 'evidence velocity plans are immutable';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION evidence_velocity_action_payload() RETURNS trigger AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    RAISE EXCEPTION 'evidence velocity actions cannot be deleted';
  END IF;
  IF NEW.classification IS NULL THEN NEW.classification := NULLIF(NEW.payload->>'classification',''); END IF;
  IF NEW.classification IS NULL THEN RAISE EXCEPTION 'evidence velocity action requires payload.classification'; END IF;
  IF TG_OP='UPDATE' AND (to_jsonb(NEW) - ARRAY['applied_at','outcome','rolled_back_at']) IS DISTINCT FROM
      (to_jsonb(OLD) - ARRAY['applied_at','outcome','rolled_back_at']) THEN
    RAISE EXCEPTION 'evidence velocity actions are immutable';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION evidence_velocity_snapshot_immutable() RETURNS trigger AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity % rows cannot be deleted', TG_TABLE_NAME; END IF;
  IF NEW IS DISTINCT FROM OLD THEN RAISE EXCEPTION 'evidence velocity % rows are immutable', TG_TABLE_NAME; END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION evidence_velocity_applied_action_immutable() RETURNS trigger AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity applied actions cannot be deleted'; END IF;
  IF (to_jsonb(NEW) - 'rolled_back_at') IS DISTINCT FROM (to_jsonb(OLD) - 'rolled_back_at') THEN
    RAISE EXCEPTION 'evidence velocity applied actions are immutable';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION evidence_velocity_rollback_manifest_immutable() RETURNS trigger AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity rollback manifests cannot be deleted'; END IF;
  IF (to_jsonb(NEW) - 'rolled_back_at') IS DISTINCT FROM (to_jsonb(OLD) - 'rolled_back_at') THEN
    RAISE EXCEPTION 'evidence velocity rollback manifests are immutable';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE FUNCTION evidence_velocity_persist_plan_body() RETURNS trigger AS $$
DECLARE a jsonb; l jsonb; b jsonb; producer_name text;
BEGIN
  IF NEW.body->>'schema_version' <> 'evidence-velocity-plan/v2' OR jsonb_typeof(NEW.body->'freshness') <> 'object'
     OR jsonb_typeof(NEW.body->'target_allocations') <> 'array' THEN
    RAISE EXCEPTION 'evidence velocity plan body must be evidence-velocity-plan/v2 with freshness and target_allocations';
  END IF;
  FOREACH producer_name IN ARRAY ARRAY['catalog','archetype_verifier','seat_evidence'] LOOP
    INSERT INTO evidence_velocity_producer_freshness(plan_id,producer,observed_at,is_fresh,blockers)
    VALUES (NEW.id,producer_name,NEW.input_as_of,
      NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(NEW.body->'freshness'->'blockers','[]'::jsonb)) x WHERE x LIKE producer_name || '_stale'),
      COALESCE(NEW.body->'freshness'->'blockers','[]'::jsonb));
  END LOOP;
  FOR a IN SELECT value FROM jsonb_array_elements(NEW.body->'target_allocations') LOOP
    FOR l IN SELECT value FROM jsonb_array_elements(a->'lanes') LOOP
      INSERT INTO evidence_velocity_target_allocations(plan_id,target_id,archetype_key,execution_fingerprint,priority,lane,winner_id,sim_account_id,blocker,reason)
      VALUES (NEW.id,a->>'target_id',a->>'archetype_key',a->>'fingerprint',(a->>'priority')::numeric,(l->>'lane')::smallint,
        NULLIF(l->>'winner_id','')::uuid,NULLIF(l->>'sim_account_id','')::integer,NULLIF(l->>'blocker',''),COALESCE(l->>'reason',''));
    END LOOP;
    FOR b IN SELECT value FROM jsonb_array_elements(COALESCE(a->'blockers','[]'::jsonb)) LOOP
      INSERT INTO evidence_velocity_target_blockers(plan_id,target_id,blocker) VALUES (NEW.id,a->>'target_id',b#>>'{}') ON CONFLICT DO NOTHING;
    END LOOP;
  END LOOP;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_evidence_velocity_immutable_plan ON evidence_velocity_plans;
CREATE TRIGGER trg_evidence_velocity_immutable_plan BEFORE UPDATE OR DELETE ON evidence_velocity_plans FOR EACH ROW EXECUTE FUNCTION evidence_velocity_immutable_plan();
DROP TRIGGER IF EXISTS trg_evidence_velocity_action_payload ON evidence_velocity_actions;
CREATE TRIGGER trg_evidence_velocity_action_payload BEFORE INSERT OR UPDATE OR DELETE ON evidence_velocity_actions FOR EACH ROW EXECUTE FUNCTION evidence_velocity_action_payload();
DROP TRIGGER IF EXISTS trg_evidence_velocity_persist_plan_body ON evidence_velocity_plans;
CREATE TRIGGER trg_evidence_velocity_persist_plan_body AFTER INSERT ON evidence_velocity_plans FOR EACH ROW EXECUTE FUNCTION evidence_velocity_persist_plan_body();
DROP TRIGGER IF EXISTS trg_evidence_velocity_target_allocations_immutable ON evidence_velocity_target_allocations;
CREATE TRIGGER trg_evidence_velocity_target_allocations_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_target_allocations FOR EACH ROW EXECUTE FUNCTION evidence_velocity_snapshot_immutable();
DROP TRIGGER IF EXISTS trg_evidence_velocity_freshness_immutable ON evidence_velocity_producer_freshness;
CREATE TRIGGER trg_evidence_velocity_freshness_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_producer_freshness FOR EACH ROW EXECUTE FUNCTION evidence_velocity_snapshot_immutable();
DROP TRIGGER IF EXISTS trg_evidence_velocity_target_blockers_immutable ON evidence_velocity_target_blockers;
CREATE TRIGGER trg_evidence_velocity_target_blockers_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_target_blockers FOR EACH ROW EXECUTE FUNCTION evidence_velocity_snapshot_immutable();
DROP TRIGGER IF EXISTS trg_evidence_velocity_repair_cycles_immutable ON evidence_velocity_repair_cycles;
CREATE TRIGGER trg_evidence_velocity_repair_cycles_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_repair_cycles FOR EACH ROW EXECUTE FUNCTION evidence_velocity_snapshot_immutable();
DROP TRIGGER IF EXISTS trg_evidence_velocity_applied_actions_immutable ON evidence_velocity_applied_actions;
CREATE TRIGGER trg_evidence_velocity_applied_actions_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_applied_actions FOR EACH ROW EXECUTE FUNCTION evidence_velocity_applied_action_immutable();
DROP TRIGGER IF EXISTS trg_evidence_velocity_rollback_manifests_immutable ON evidence_velocity_rollback_manifests;
CREATE TRIGGER trg_evidence_velocity_rollback_manifests_immutable BEFORE UPDATE OR DELETE ON evidence_velocity_rollback_manifests FOR EACH ROW EXECUTE FUNCTION evidence_velocity_rollback_manifest_immutable();

-- Defend both ledgers independently. The cross-ledger inverse is checked by the audit below.
CREATE UNIQUE INDEX IF NOT EXISTS uq_ev_active_bench_winner ON forward_test_bench(winner_id) WHERE status IN ('testing','graduated');
CREATE UNIQUE INDEX IF NOT EXISTS uq_ev_active_bench_account ON forward_test_bench(sim_account_id) WHERE status IN ('testing','graduated');
CREATE UNIQUE INDEX IF NOT EXISTS uq_ev_enabled_bench_winner ON live_strategies(winner_id) WHERE role='bench' AND is_enabled;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ev_enabled_bench_account ON live_strategies(sim_account_id) WHERE role='bench' AND is_enabled;

CREATE OR REPLACE FUNCTION audit_evidence_velocity_allocator()
RETURNS TABLE(duplicate_bench_winners bigint, bench_multi_occupancy bigint, duplicate_live_winners bigint,
  live_multi_occupancy bigint, bench_without_live bigint, live_without_bench bigint, ledger_divergence bigint) AS $$
BEGIN
  RETURN QUERY SELECT
    (SELECT count(*) FROM (SELECT winner_id FROM forward_test_bench WHERE status IN ('testing','graduated') GROUP BY winner_id HAVING count(*)>1) q),
    (SELECT count(*) FROM (SELECT sim_account_id FROM forward_test_bench WHERE status IN ('testing','graduated') GROUP BY sim_account_id HAVING count(*)>1) q),
    (SELECT count(*) FROM (SELECT winner_id FROM live_strategies WHERE role='bench' AND is_enabled GROUP BY winner_id HAVING count(*)>1) q),
    (SELECT count(*) FROM (SELECT sim_account_id FROM live_strategies WHERE role='bench' AND is_enabled GROUP BY sim_account_id HAVING count(*)>1) q),
    (SELECT count(*) FROM forward_test_bench b WHERE b.status IN ('testing','graduated') AND NOT EXISTS (SELECT 1 FROM live_strategies ls WHERE ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id AND ls.role='bench' AND ls.is_enabled)),
    (SELECT count(*) FROM live_strategies ls WHERE ls.role='bench' AND ls.is_enabled AND NOT EXISTS (SELECT 1 FROM forward_test_bench b WHERE b.winner_id=ls.winner_id AND b.sim_account_id=ls.sim_account_id AND b.status IN ('testing','graduated'))),
    (SELECT count(*) FROM forward_test_bench b FULL JOIN live_strategies ls ON ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id AND ls.role='bench' AND ls.is_enabled WHERE b.status IN ('testing','graduated') AND (ls.id IS NULL OR b.id IS NULL));
END $$ LANGUAGE plpgsql STABLE;
CREATE OR REPLACE FUNCTION assert_evidence_velocity_audit() RETURNS void AS $$
DECLARE r record;
BEGIN
  SELECT * INTO r FROM audit_evidence_velocity_allocator();
  IF r.duplicate_bench_winners+r.bench_multi_occupancy+r.duplicate_live_winners+r.live_multi_occupancy+r.bench_without_live+r.live_without_bench+r.ledger_divergence <> 0 THEN
    RAISE EXCEPTION '#1099 invariant failure: %', row_to_json(r);
  END IF;
END $$ LANGUAGE plpgsql;

-- Installation observes pre-existing ledger state but never repairs it.  The immutable
-- snapshot keeps that baseline visible until the underlying rows are reconciled separately.
CREATE TABLE IF NOT EXISTS evidence_velocity_baseline_audits (
  id bigserial PRIMARY KEY,
  observed_at timestamptz NOT NULL DEFAULT now(),
  audit_scope text NOT NULL DEFAULT 'install' CHECK (audit_scope IN ('install')),
  duplicate_bench_winners bigint NOT NULL,
  bench_multi_occupancy bigint NOT NULL,
  duplicate_live_winners bigint NOT NULL,
  live_multi_occupancy bigint NOT NULL,
  bench_without_live bigint NOT NULL,
  live_without_bench bigint NOT NULL,
  ledger_divergence bigint NOT NULL,
  is_clean boolean NOT NULL,
  CHECK (is_clean = (duplicate_bench_winners + bench_multi_occupancy + duplicate_live_winners +
    live_multi_occupancy + bench_without_live + live_without_bench + ledger_divergence = 0))
);
CREATE OR REPLACE FUNCTION evidence_velocity_baseline_audit_immutable() RETURNS trigger AS $$
BEGIN
  IF TG_OP='DELETE' OR NEW IS DISTINCT FROM OLD THEN
    RAISE EXCEPTION 'evidence velocity baseline audits are immutable';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_evidence_velocity_baseline_audit_immutable ON evidence_velocity_baseline_audits;
CREATE TRIGGER trg_evidence_velocity_baseline_audit_immutable
  BEFORE UPDATE OR DELETE ON evidence_velocity_baseline_audits
  FOR EACH ROW EXECUTE FUNCTION evidence_velocity_baseline_audit_immutable();
CREATE OR REPLACE FUNCTION capture_evidence_velocity_install_baseline_audit()
RETURNS evidence_velocity_baseline_audits AS $$
DECLARE snapshot evidence_velocity_baseline_audits%ROWTYPE;
BEGIN
  INSERT INTO evidence_velocity_baseline_audits(
    duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,
    bench_without_live,live_without_bench,ledger_divergence,is_clean
  )
  SELECT duplicate_bench_winners,bench_multi_occupancy,duplicate_live_winners,live_multi_occupancy,
    bench_without_live,live_without_bench,ledger_divergence,
    duplicate_bench_winners + bench_multi_occupancy + duplicate_live_winners + live_multi_occupancy +
      bench_without_live + live_without_bench + ledger_divergence = 0
  FROM audit_evidence_velocity_allocator()
  RETURNING * INTO snapshot;
  RAISE NOTICE '#1099 evidence velocity install baseline audit: %', row_to_json(snapshot);
  RETURN snapshot;
END $$ LANGUAGE plpgsql;

-- Every seat writer must start from a clean inverse-audit baseline.  This deliberately
-- delegates to the unchanged audit assertion so every nonzero counter remains fatal.
CREATE OR REPLACE FUNCTION assert_evidence_velocity_clean_baseline() RETURNS void AS $$
BEGIN
  PERFORM assert_evidence_velocity_audit();
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION record_evidence_velocity_repair_cycle(p_plan_id bigint,p_live_strategy_id integer,p_fingerprint text,p_defect_signature text,p_outcome text,p_issue_reference text)
RETURNS TABLE(recorded boolean,detail text) AS $$
DECLARE n integer;
BEGIN
  IF NULLIF(p_fingerprint,'') IS NULL OR NULLIF(p_defect_signature,'') IS NULL OR NULLIF(p_issue_reference,'') IS NULL
     OR p_outcome NOT IN ('verified_failed','verified_fixed','post_budget_rotation') THEN RAISE EXCEPTION 'repair cycle requires fingerprint, signature, durable issue reference, and closed outcome'; END IF;
  PERFORM pg_advisory_xact_lock(1163218053);
  SELECT count(*) INTO n FROM evidence_velocity_repair_cycles WHERE execution_fingerprint=p_fingerprint AND defect_signature=p_defect_signature AND outcome<>'post_budget_rotation';
  IF n >= 3 AND p_outcome <> 'post_budget_rotation' THEN recorded:=false; detail:='refused: repair budget exhausted; record explicit post_budget_rotation first'; RETURN NEXT; RETURN; END IF;
  IF p_outcome='post_budget_rotation' AND NOT EXISTS (
    SELECT 1 FROM evidence_velocity_actions
     WHERE plan_id=p_plan_id AND disposition='replace_candidate' AND fingerprint=p_fingerprint
       AND payload->>'defect_signature'=p_defect_signature
  ) THEN
    RAISE EXCEPTION 'post-budget rotation requires an explicit persisted replacement action for the fingerprint/signature';
  END IF;
  INSERT INTO evidence_velocity_repair_cycles(execution_fingerprint,defect_signature,plan_id,live_strategy_id,independently_verified_at,durable_issue_reference,outcome)
  VALUES(p_fingerprint,p_defect_signature,p_plan_id,p_live_strategy_id,now(),p_issue_reference,p_outcome) ON CONFLICT DO NOTHING;
  recorded:=FOUND; detail:=CASE WHEN FOUND THEN 'recorded' ELSE 'idempotent: already recorded' END; RETURN NEXT;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION apply_evidence_velocity_release(p_plan_id bigint,p_action_key text)
RETURNS TABLE(applied boolean,detail text) AS $$
DECLARE a evidence_velocity_actions%ROWTYPE; s live_strategies%ROWTYPE; b forward_test_bench%ROWTYPE; fp text; ledger_id bigint; before_state jsonb; after_state jsonb;
BEGIN
  PERFORM pg_advisory_xact_lock(1163218053);
  PERFORM assert_evidence_velocity_clean_baseline();
  SELECT * INTO a FROM evidence_velocity_actions WHERE plan_id=p_plan_id AND action_key=p_action_key FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'apply_evidence_velocity_release: unknown action'; END IF;
  IF a.disposition<>'release_certified' OR a.classification<>'certified' THEN RAISE EXCEPTION 'apply_evidence_velocity_release: action is not certified release'; END IF;
  IF a.applied_at IS NOT NULL THEN applied:=false;detail:='idempotent: already applied';RETURN NEXT;RETURN; END IF;
  IF NOT EXISTS(SELECT 1 FROM evidence_velocity_plans WHERE id=p_plan_id AND mode IN ('bounded_write','campaign'))
     OR EXISTS(SELECT 1 FROM evidence_velocity_producer_freshness WHERE plan_id=p_plan_id AND NOT is_fresh) THEN
    applied:=false;detail:='stale: persisted plan is not write-fresh';RETURN NEXT;RETURN;
  END IF;
  IF (SELECT count(*) FROM evidence_velocity_applied_actions WHERE trading_date=CURRENT_DATE AND seat_changed AND rolled_back_at IS NULL)>=10 THEN applied:=false;detail:='refused: daily seat-change cap';RETURN NEXT;RETURN; END IF;
  SELECT * INTO s FROM live_strategies WHERE id=a.live_strategy_id AND winner_id=a.winner_id AND role='bench' AND is_enabled FOR UPDATE;
  IF NOT FOUND THEN applied:=false;detail:='stale: exact enabled bench seat missing';RETURN NEXT;RETURN; END IF;
  IF EXISTS(SELECT 1 FROM live_positions WHERE live_strategy_id=s.id AND closed_at IS NULL) THEN applied:=false;detail:='deferred: open position';RETURN NEXT;RETURN; END IF;
  SELECT av.execution_fingerprint INTO fp FROM archetype_verdicts av WHERE av.archetype_key=s.archetype_key AND av.execution_fingerprint=a.fingerprint AND av.status='archetype_verified' AND av.lifecycle_status='certified' FOR UPDATE;
  IF NOT FOUND OR NOT EXISTS(SELECT 1 FROM archetype_catalog_snapshots cs JOIN archetype_catalog_targets t ON t.snapshot_id=cs.id WHERE cs.is_current AND t.archetype_key=s.archetype_key AND t.execution_fingerprint=a.fingerprint) THEN applied:=false;detail:='stale: current catalog/certificate/fingerprint precondition failed';RETURN NEXT;RETURN; END IF;
  SELECT * INTO b FROM forward_test_bench WHERE winner_id=s.winner_id AND sim_account_id=s.sim_account_id AND status IN ('testing','graduated') FOR UPDATE;
  IF NOT FOUND THEN applied:=false;detail:='stale: exact active bench row missing';RETURN NEXT;RETURN; END IF;
  before_state:=jsonb_build_object('old_live',to_jsonb(s),'old_bench',to_jsonb(b));
  UPDATE forward_test_bench SET status='retired',retire_reason='allocator_release_certified' WHERE id=b.id AND winner_id=s.winner_id AND sim_account_id=s.sim_account_id AND status=b.status;
  IF NOT FOUND THEN RAISE EXCEPTION 'release lost exact bench row'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=s.id AND winner_id=s.winner_id AND sim_account_id=s.sim_account_id AND role='bench' AND is_enabled AND NOT EXISTS(SELECT 1 FROM live_positions WHERE live_strategy_id=s.id AND closed_at IS NULL);
  IF NOT FOUND THEN RAISE EXCEPTION 'release lost exact flat bench seat'; END IF;
  SELECT jsonb_build_object('old_live',to_jsonb(ls),'old_bench',to_jsonb(fb)) INTO after_state FROM live_strategies ls CROSS JOIN forward_test_bench fb WHERE ls.id=s.id AND fb.id=b.id;
  UPDATE evidence_velocity_actions SET applied_at=now(),outcome=jsonb_build_object('result','released') WHERE id=a.id AND applied_at IS NULL;
  INSERT INTO evidence_velocity_applied_actions(action_id,plan_id,action_kind,old_live_strategy_id,old_winner_id,old_sim_account_id,action_fingerprint) VALUES(a.id,p_plan_id,'release_certified',s.id,s.winner_id,s.sim_account_id,a.fingerprint) RETURNING id INTO ledger_id;
  INSERT INTO evidence_velocity_rollback_manifests(action_id,applied_action_id,before_state,after_state) VALUES(a.id,ledger_id,before_state,after_state);
  UPDATE evidence_velocity_plans SET applied_at=COALESCE(applied_at,now()),rollback_manifest=rollback_manifest||jsonb_build_array(jsonb_build_object('action_id',a.id,'before',before_state,'after',after_state)) WHERE id=p_plan_id;
  PERFORM assert_evidence_velocity_audit(); applied:=true;detail:='released';RETURN NEXT;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION apply_evidence_velocity_replacement(p_plan_id bigint,p_action_key text,p_candidate_winner uuid,p_target_id text,p_sim_account_id integer)
RETURNS TABLE(applied boolean,detail text) AS $$
DECLARE a evidence_velocity_actions%ROWTYPE; s live_strategies%ROWTYPE; b forward_test_bench%ROWTYPE; old_fp text; new_fp text; new_bench_id integer; new_live_id integer; ledger_id bigint; before_state jsonb; after_state jsonb; firm_name text; new_session text;
BEGIN
  PERFORM pg_advisory_xact_lock(1163218053);
  PERFORM assert_evidence_velocity_clean_baseline();
  SELECT * INTO a FROM evidence_velocity_actions WHERE plan_id=p_plan_id AND action_key=p_action_key FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'apply_evidence_velocity_replacement: unknown action'; END IF;
  IF a.disposition<>'replace_candidate' THEN RAISE EXCEPTION 'apply_evidence_velocity_replacement: action is not replacement'; END IF;
  IF a.applied_at IS NOT NULL THEN applied:=false;detail:='idempotent: already applied';RETURN NEXT;RETURN; END IF;
  IF NOT EXISTS(SELECT 1 FROM evidence_velocity_plans WHERE id=p_plan_id AND mode IN ('bounded_write','campaign'))
     OR EXISTS(SELECT 1 FROM evidence_velocity_producer_freshness WHERE plan_id=p_plan_id AND NOT is_fresh) THEN
    applied:=false;detail:='stale: persisted plan is not write-fresh';RETURN NEXT;RETURN;
  END IF;
  IF a.payload->>'candidate_winner_id' IS DISTINCT FROM p_candidate_winner::text OR a.payload->>'target_id' IS DISTINCT FROM p_target_id OR (a.payload->>'sim_account_id')::integer IS DISTINCT FROM p_sim_account_id THEN applied:=false;detail:='stale: arguments differ from immutable action';RETURN NEXT;RETURN; END IF;
  IF (SELECT count(*) FROM evidence_velocity_applied_actions WHERE trading_date=CURRENT_DATE AND seat_changed AND rolled_back_at IS NULL)>=10 THEN applied:=false;detail:='refused: daily seat-change cap';RETURN NEXT;RETURN; END IF;
  SELECT * INTO s FROM live_strategies WHERE id=a.live_strategy_id AND winner_id=a.winner_id AND role='bench' AND is_enabled FOR UPDATE;
  IF NOT FOUND THEN applied:=false;detail:='stale: exact old bench seat missing';RETURN NEXT;RETURN; END IF;
  IF s.sim_account_id=p_sim_account_id THEN applied:=false;detail:='refused: replacement account must be distinct';RETURN NEXT;RETURN; END IF;
  IF EXISTS(SELECT 1 FROM live_positions WHERE live_strategy_id=s.id AND closed_at IS NULL) THEN applied:=false;detail:='deferred: old seat has open position';RETURN NEXT;RETURN; END IF;
  SELECT av.execution_fingerprint INTO old_fp FROM archetype_verdicts av WHERE av.archetype_key=s.archetype_key AND av.execution_fingerprint=a.fingerprint FOR UPDATE;
  IF NOT FOUND THEN applied:=false;detail:='stale: old fingerprint changed';RETURN NEXT;RETURN; END IF;
  SELECT * INTO b FROM forward_test_bench WHERE winner_id=s.winner_id AND sim_account_id=s.sim_account_id AND status IN ('testing','graduated') FOR UPDATE;
  IF NOT FOUND THEN applied:=false;detail:='stale: old bench ledger missing';RETURN NEXT;RETURN; END IF;
  IF NOT EXISTS(SELECT 1 FROM evidence_velocity_target_allocations ta WHERE ta.plan_id=p_plan_id AND ta.target_id=p_target_id AND ta.winner_id=p_candidate_winner AND ta.sim_account_id=p_sim_account_id AND ta.blocker IS NULL) THEN applied:=false;detail:='stale: chosen target allocation missing';RETURN NEXT;RETURN; END IF;
  firm_name:=NULLIF(a.payload->>'firm','');
  IF firm_name IS NULL OR NOT EXISTS(SELECT 1 FROM forward_test_config WHERE firm=firm_name AND enabled) THEN applied:=false;detail:='refused: firm is not currently allowed';RETURN NEXT;RETURN; END IF;
  -- Fresh, authoritative replacement legality. No planner field authorizes this write.
  SELECT w.best_session INTO new_session FROM winners w JOIN runs r ON r.id=w.run_id JOIN instruments i ON i.id=w.instrument_id JOIN sim_accounts sa ON sa.id=p_sim_account_id LEFT JOIN instrument_sl_floor sf ON sf.instrument_id=w.instrument_id WHERE w.id=p_candidate_winner AND w.edge_status='edge_validated' AND i.active AND sa.role='bench' AND r.backtest_end IS NOT NULL AND w.net_profit>0 AND w.trials_at_discovery>0 AND w.apex_potential_score IS NOT NULL AND w.best_session IN ('GLOBEX','RTH','ASIA','LONDON') AND jsonb_typeof(w.parameters->'sl_ticks')='number' AND sf.min_sl_ticks IS NOT NULL AND (w.parameters->>'sl_ticks')::numeric>=sf.min_sl_ticks FOR UPDATE OF w;
  IF NOT FOUND THEN applied:=false;detail:='refused: candidate edge/instrument/session/stop/account legality failed';RETURN NEXT;RETURN; END IF;
  IF EXISTS(SELECT 1 FROM winners w JOIN instrument_roll_calendar rc ON rc.instrument_id=w.instrument_id WHERE w.id=p_candidate_winner AND rc.roll_date BETWEEN CURRENT_DATE AND CURRENT_DATE+14) THEN applied:=false;detail:='refused: contract roll inside 14 days';RETURN NEXT;RETURN; END IF;
  IF EXISTS(SELECT 1 FROM prop_farm_accounts WHERE sim_account_id=p_sim_account_id AND status IN ('pa_active','funded')) THEN applied:=false;detail:='refused: candidate account is real-account linked';RETURN NEXT;RETURN; END IF;
  IF EXISTS(SELECT 1 FROM forward_test_bench WHERE winner_id=p_candidate_winner AND status IN ('testing','graduated')) OR EXISTS(SELECT 1 FROM live_strategies WHERE winner_id=p_candidate_winner AND role='bench' AND is_enabled) THEN applied:=false;detail:='refused: duplicate winner';RETURN NEXT;RETURN; END IF;
  IF EXISTS(SELECT 1 FROM forward_test_bench WHERE sim_account_id=p_sim_account_id AND status IN ('testing','graduated')) OR EXISTS(SELECT 1 FROM live_strategies WHERE sim_account_id=p_sim_account_id AND is_enabled) OR EXISTS(SELECT 1 FROM live_positions lp JOIN live_strategies ls ON ls.id=lp.live_strategy_id WHERE ls.sim_account_id=p_sim_account_id AND lp.closed_at IS NULL) THEN applied:=false;detail:='refused: candidate account is occupied';RETURN NEXT;RETURN; END IF;
  before_state:=jsonb_build_object('old_live',to_jsonb(s),'old_bench',to_jsonb(b));
  UPDATE forward_test_bench SET status='retired',retire_reason='allocator_replacement' WHERE id=b.id AND winner_id=s.winner_id AND sim_account_id=s.sim_account_id AND status=b.status;
  IF NOT FOUND THEN RAISE EXCEPTION 'replacement lost old bench row'; END IF;
  UPDATE live_strategies SET is_enabled=false,updated_at=now() WHERE id=s.id AND winner_id=s.winner_id AND sim_account_id=s.sim_account_id AND role='bench' AND is_enabled AND NOT EXISTS(SELECT 1 FROM live_positions WHERE live_strategy_id=s.id AND closed_at IS NULL);
  IF NOT FOUND THEN RAISE EXCEPTION 'replacement lost flat old seat'; END IF;
  INSERT INTO forward_test_bench(winner_id,firm,sim_account_id,status,backtest_expectancy_per_trade,backtest_pa_score_at_enrollment,backtest_eval_score_at_enrollment,backtest_training_end_date,expected_weekly_trades,firms,enrolled_at)
  SELECT w.id,firm_name,p_sim_account_id,'testing',w.net_profit::numeric/NULLIF(w.trials_at_discovery,0),w.apex_potential_score,w.apex_potential_score,r.backtest_end,COALESCE(w.trades_per_tradeable_day,0)*7,ARRAY[firm_name],now() FROM winners w JOIN runs r ON r.id=w.run_id WHERE w.id=p_candidate_winner RETURNING id INTO new_bench_id;
  INSERT INTO live_strategies(winner_id,sim_account_id,is_enabled,role,session_start,session_end,created_at,updated_at)
  VALUES(p_candidate_winner,p_sim_account_id,true,'bench',CASE WHEN new_session='RTH' THEN '09:30'::time WHEN new_session='ASIA' THEN '18:00'::time WHEN new_session='LONDON' THEN '02:00'::time ELSE NULL END,CASE WHEN new_session='RTH' THEN '16:00'::time WHEN new_session='ASIA' THEN '02:00'::time WHEN new_session='LONDON' THEN '08:30'::time ELSE NULL END,now(),now()) RETURNING id INTO new_live_id;
  SELECT av.execution_fingerprint INTO new_fp FROM winners w LEFT JOIN archetype_verdicts av ON av.archetype_key=(SELECT archetype_key FROM evidence_velocity_target_allocations WHERE plan_id=p_plan_id AND target_id=p_target_id LIMIT 1) WHERE w.id=p_candidate_winner LIMIT 1;
  after_state:=jsonb_build_object('old_live',(SELECT to_jsonb(x) FROM live_strategies x WHERE x.id=s.id),'old_bench',(SELECT to_jsonb(x) FROM forward_test_bench x WHERE x.id=b.id),'new_live',(SELECT to_jsonb(x) FROM live_strategies x WHERE x.id=new_live_id),'new_bench',(SELECT to_jsonb(x) FROM forward_test_bench x WHERE x.id=new_bench_id));
  UPDATE evidence_velocity_actions SET applied_at=now(),outcome=jsonb_build_object('result','replaced','new_live_strategy_id',new_live_id,'new_bench_id',new_bench_id) WHERE id=a.id AND applied_at IS NULL;
  INSERT INTO evidence_velocity_applied_actions(action_id,plan_id,action_kind,old_live_strategy_id,old_winner_id,old_sim_account_id,new_winner_id,new_sim_account_id,action_fingerprint) VALUES(a.id,p_plan_id,'replace_candidate',s.id,s.winner_id,s.sim_account_id,p_candidate_winner,p_sim_account_id,a.fingerprint) RETURNING id INTO ledger_id;
  INSERT INTO evidence_velocity_rollback_manifests(action_id,applied_action_id,before_state,after_state) VALUES(a.id,ledger_id,before_state,after_state);
  UPDATE evidence_velocity_plans SET applied_at=COALESCE(applied_at,now()),rollback_manifest=rollback_manifest||jsonb_build_array(jsonb_build_object('action_id',a.id,'before',before_state,'after',after_state)) WHERE id=p_plan_id;
  PERFORM assert_evidence_velocity_audit(); applied:=true;detail:='replaced';RETURN NEXT;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION rollback_evidence_velocity_action(p_plan_id bigint,p_action_key text)
RETURNS TABLE(rolled_back boolean,detail text) AS $$
DECLARE a evidence_velocity_actions%ROWTYPE; l evidence_velocity_applied_actions%ROWTYPE; m evidence_velocity_rollback_manifests%ROWTYPE; old_live jsonb; old_bench jsonb; new_live jsonb; new_bench jsonb;
BEGIN
  PERFORM pg_advisory_xact_lock(1163218053);
  PERFORM assert_evidence_velocity_clean_baseline();
  SELECT * INTO a FROM evidence_velocity_actions WHERE plan_id=p_plan_id AND action_key=p_action_key FOR UPDATE;
  IF NOT FOUND OR a.applied_at IS NULL THEN rolled_back:=false;detail:='stale: action was never applied';RETURN NEXT;RETURN; END IF;
  IF a.rolled_back_at IS NOT NULL THEN rolled_back:=false;detail:='idempotent: already rolled back';RETURN NEXT;RETURN; END IF;
  SELECT * INTO l FROM evidence_velocity_applied_actions WHERE action_id=a.id FOR UPDATE; SELECT * INTO m FROM evidence_velocity_rollback_manifests WHERE action_id=a.id FOR UPDATE;
  IF NOT FOUND OR EXISTS(SELECT 1 FROM evidence_velocity_applied_actions z WHERE z.id>l.id AND z.rolled_back_at IS NULL AND (z.old_sim_account_id IN (l.old_sim_account_id,COALESCE(l.new_sim_account_id,-1)) OR z.new_sim_account_id IN (l.old_sim_account_id,COALESCE(l.new_sim_account_id,-1)))) THEN rolled_back:=false;detail:='stale: later conflicting mutation';RETURN NEXT;RETURN; END IF;
  old_live:=m.before_state->'old_live'; old_bench:=m.before_state->'old_bench'; new_live:=m.after_state->'new_live'; new_bench:=m.after_state->'new_bench';
  IF new_live IS NOT NULL AND NOT EXISTS(SELECT 1 FROM live_strategies WHERE id=(new_live->>'id')::integer AND to_jsonb(live_strategies)=new_live) THEN rolled_back:=false;detail:='stale: replacement live row changed';RETURN NEXT;RETURN; END IF;
  IF new_bench IS NOT NULL AND NOT EXISTS(SELECT 1 FROM forward_test_bench WHERE id=(new_bench->>'id')::integer AND to_jsonb(forward_test_bench)=new_bench) THEN rolled_back:=false;detail:='stale: replacement bench row changed';RETURN NEXT;RETURN; END IF;
  IF NOT EXISTS(SELECT 1 FROM live_strategies WHERE id=(old_live->>'id')::integer AND to_jsonb(live_strategies)=m.after_state->'old_live')
     OR NOT EXISTS(SELECT 1 FROM forward_test_bench WHERE id=(old_bench->>'id')::integer AND to_jsonb(forward_test_bench)=m.after_state->'old_bench') THEN
    rolled_back:=false;detail:='stale: original ledger row changed';RETURN NEXT;RETURN;
  END IF;
  IF EXISTS(SELECT 1 FROM live_positions WHERE live_strategy_id=(old_live->>'id')::integer AND closed_at IS NULL) THEN rolled_back:=false;detail:='deferred: old seat has open position';RETURN NEXT;RETURN; END IF;
  IF new_bench IS NOT NULL THEN DELETE FROM forward_test_bench WHERE id=(new_bench->>'id')::integer AND winner_id=(new_bench->>'winner_id')::uuid AND sim_account_id=(new_bench->>'sim_account_id')::integer AND status='testing'; DELETE FROM live_strategies WHERE id=(new_live->>'id')::integer AND winner_id=(new_live->>'winner_id')::uuid AND sim_account_id=(new_live->>'sim_account_id')::integer AND role='bench' AND is_enabled; END IF;
  UPDATE forward_test_bench SET status=old_bench->>'status',retire_reason=old_bench->>'retire_reason' WHERE id=(old_bench->>'id')::integer AND winner_id=(old_bench->>'winner_id')::uuid AND sim_account_id=(old_bench->>'sim_account_id')::integer AND status='retired';
  UPDATE live_strategies SET is_enabled=(old_live->>'is_enabled')::boolean,updated_at=now() WHERE id=(old_live->>'id')::integer AND winner_id=(old_live->>'winner_id')::uuid AND sim_account_id=(old_live->>'sim_account_id')::integer AND role='bench' AND NOT is_enabled AND NOT EXISTS(SELECT 1 FROM live_positions WHERE live_strategy_id=(old_live->>'id')::integer AND closed_at IS NULL);
  UPDATE evidence_velocity_actions SET rolled_back_at=now(),outcome=outcome||jsonb_build_object('rollback','applied') WHERE id=a.id; UPDATE evidence_velocity_applied_actions SET rolled_back_at=now() WHERE id=l.id; UPDATE evidence_velocity_rollback_manifests SET rolled_back_at=now() WHERE action_id=a.id;
  PERFORM assert_evidence_velocity_audit(); rolled_back:=true;detail:='rolled back';RETURN NEXT;
END $$ LANGUAGE plpgsql;

DO $$ BEGIN
  PERFORM capture_evidence_velocity_install_baseline_audit();
  IF NOT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid='forward_test_bench'::regclass AND conname='bench_retire_reason_chk' AND pg_get_constraintdef(oid) LIKE '%allocator_replacement%') THEN RAISE EXCEPTION '#1099 retire-reason closed-set verification failed'; END IF;
END $$;
COMMIT;
