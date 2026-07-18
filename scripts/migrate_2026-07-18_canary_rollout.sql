-- #1097 slice 4: observe-first canary rollout controller receipts.
-- Additive/idempotent. The seed is deliberately mode='observe'; this migration
-- never changes an executor feature phase, a seat, a deploy, or a GitHub issue.
-- Apply as postgres after inspecting the identity and closed-set receipts.
SELECT current_database(), inet_server_port();
SELECT conrelid::regclass AS relation_name, conname, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid IN (
  COALESCE(to_regclass('public.canary_rollout_config'), 0::regclass),
  COALESCE(to_regclass('public.canary_rollout_events'), 0::regclass)
)
ORDER BY conrelid::regclass::text, conname;

BEGIN;

CREATE TABLE IF NOT EXISTS canary_rollout_config (
  id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  mode text NOT NULL DEFAULT 'observe' CHECK (mode IN ('observe', 'bounded')),
  max_actions_per_run integer NOT NULL DEFAULT 1
    CHECK (max_actions_per_run BETWEEN 0 AND 10),
  slo_thresholds jsonb NOT NULL DEFAULT '{
    "min_distinct_sessions": 2,
    "min_observation_hours": 24,
    "min_real_fills_per_seat": 1,
    "min_fill_coverage": 1.0,
    "max_fill_coverage": 1.0,
    "max_new_fidelity_defects": 0,
    "required_detector_layer": "DB/fidelity"
  }'::jsonb CHECK (jsonb_typeof(slo_thresholds) = 'object'),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_by text NOT NULL DEFAULT 'migration:#1097-slice-4'
);

CREATE OR REPLACE FUNCTION canary_rollout_config_stamp_updated_at()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  NEW.updated_at := clock_timestamp();
  RETURN NEW;
END
$fn$;

DROP TRIGGER IF EXISTS trg_canary_rollout_config_updated_at
  ON canary_rollout_config;
CREATE TRIGGER trg_canary_rollout_config_updated_at
  BEFORE INSERT OR UPDATE ON canary_rollout_config
  FOR EACH ROW EXECUTE FUNCTION canary_rollout_config_stamp_updated_at();

INSERT INTO canary_rollout_config (id, mode, max_actions_per_run, updated_by)
VALUES (1, 'observe', 1, 'migration:#1097-slice-4')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS canary_rollout_events (
  id bigserial PRIMARY KEY,
  event_hash text NOT NULL UNIQUE
    CHECK (event_hash ~ '^sha256:[0-9a-f]{64}$'),
  feature_name text NOT NULL CHECK (length(feature_name) BETWEEN 1 AND 128),
  action text NOT NULL CHECK (action IN (
    'slo_pass', 'slo_fail', 'promote_stable', 'rollback',
    'closure_blocked', 'closure_ready'
  )),
  from_phase text CHECK (
    from_phase IS NULL OR from_phase IN ('disabled', 'canary', 'stable')
  ),
  to_phase text CHECK (
    to_phase IS NULL OR to_phase IN ('disabled', 'canary', 'stable')
  ),
  target_commit text NOT NULL
    CHECK (target_commit ~ '^[0-9a-f]{7,64}$'),
  rollback_to_commit text NOT NULL
    CHECK (rollback_to_commit ~ '^[0-9a-f]{7,64}$'),
  evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_canary_rollout_events_feature_latest
  ON canary_rollout_events(feature_name, created_at DESC, id DESC);

CREATE OR REPLACE FUNCTION canary_rollout_events_immutable()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION '#1097 canary rollout events are immutable';
END
$fn$;

DROP TRIGGER IF EXISTS trg_canary_rollout_events_immutable
  ON canary_rollout_events;
CREATE TRIGGER trg_canary_rollout_events_immutable
  BEFORE UPDATE OR DELETE OR TRUNCATE ON canary_rollout_events
  FOR EACH STATEMENT EXECUTE FUNCTION canary_rollout_events_immutable();

-- SELECT ... FOR UPDATE requires table UPDATE privilege in PostgreSQL. Keep
-- that privilege away from the runtime while still allowing one transaction
-- to pin observe|bounded mode through an external closure actuation.
CREATE OR REPLACE FUNCTION lock_canary_rollout_config()
RETURNS TABLE(config_mode text, action_cap integer, thresholds jsonb)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
BEGIN
  RETURN QUERY
  SELECT c.mode, c.max_actions_per_run, c.slo_thresholds
  FROM public.canary_rollout_config c
  WHERE c.id = 1
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION '#1097 rollout config singleton is missing';
  END IF;
END
$fn$;

-- The runtime role deliberately has no UPDATE grant on executor_feature_flags.
-- This security-definer is the only mutation capability: one exact canary row,
-- after independently rechecking every upstream gate from immutable DB state.
CREATE OR REPLACE FUNCTION apply_canary_feature_transition(
  p_feature_name text,
  p_target_commit text,
  p_from_phase text,
  p_to_phase text,
  p_bundle_hash text,
  p_slo_event_hash text,
  p_actor text
)
RETURNS TABLE(feature_name text, phase text, target_commit text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
DECLARE
  v_mode text;
  v_max_actions integer;
  v_policy text;
  v_policy_calibration_state text;
  v_policy_reasons jsonb;
  v_slo_action text;
  v_slo_evidence jsonb;
  v_expected_slo_action text;
  v_expected_slo_result text;
BEGIN
  IF p_from_phase IS DISTINCT FROM 'canary'
     OR p_to_phase NOT IN ('stable', 'disabled') THEN
    RAISE EXCEPTION '#1097 transition refused: only canary->stable|disabled is allowed';
  END IF;
  IF p_target_commit !~ '^[0-9a-f]{7,64}$'
     OR p_bundle_hash !~ '^sha256:[0-9a-f]{64}$'
     OR p_slo_event_hash !~ '^sha256:[0-9a-f]{64}$'
     OR NULLIF(p_actor, '') IS NULL THEN
    RAISE EXCEPTION '#1097 transition refused: malformed pinned input';
  END IF;

  SELECT c.mode, c.max_actions_per_run
    INTO v_mode, v_max_actions
    FROM public.canary_rollout_config c
   WHERE c.id = 1
   FOR UPDATE;
  IF v_mode IS DISTINCT FROM 'bounded' OR COALESCE(v_max_actions, 0) < 1 THEN
    RAISE EXCEPTION '#1097 transition refused: rollout mode/cap is not bounded+available';
  END IF;

  SELECT d.decision, d.calibration_state, d.reasons
    INTO v_policy, v_policy_calibration_state, v_policy_reasons
    FROM public.fidelity_policy_decisions d
   WHERE d.bundle_hash = p_bundle_hash
   ORDER BY d.decided_at DESC, d.id DESC
   LIMIT 1;
  IF v_policy IS DISTINCT FROM 'approve'
     OR v_policy_calibration_state IS DISTINCT FROM 'calibrated'
     OR v_policy_reasons IS DISTINCT FROM '[]'::jsonb THEN
    RAISE EXCEPTION '#1097 transition refused: latest slice-2 policy is not approve';
  END IF;

  v_expected_slo_action := CASE WHEN p_to_phase = 'stable' THEN 'slo_pass' ELSE 'slo_fail' END;
  v_expected_slo_result := CASE WHEN p_to_phase = 'stable' THEN 'pass' ELSE 'fail' END;
  SELECT e.action, e.evidence
    INTO v_slo_action, v_slo_evidence
    FROM public.canary_rollout_events e
   WHERE e.event_hash = p_slo_event_hash
     AND e.feature_name = p_feature_name
     AND e.target_commit = p_target_commit;
  IF v_slo_action IS DISTINCT FROM v_expected_slo_action
     OR v_slo_evidence->>'originating_bundle_hash' IS DISTINCT FROM p_bundle_hash
     OR v_slo_evidence->'slo_verdict'->>'result' IS DISTINCT FROM v_expected_slo_result THEN
    RAISE EXCEPTION '#1097 transition refused: pinned SLO receipt does not prove requested transition';
  END IF;
  IF NOT EXISTS (
    SELECT 1
    FROM public.fidelity_policy_decisions d
    WHERE d.decision_hash = v_slo_evidence->>'policy_decision_hash'
      AND d.bundle_hash = p_bundle_hash
      AND d.decision = 'approve'
      AND d.calibration_state = 'calibrated'
      AND d.reasons = '[]'::jsonb
  ) THEN
    RAISE EXCEPTION '#1097 transition refused: SLO receipt lacks its exact approve policy receipt';
  END IF;
  IF p_to_phase = 'stable' AND (
       v_slo_evidence->'planned_reasons' IS DISTINCT FROM '[]'::jsonb
       OR v_slo_evidence->'slo_verdict'->'reasons' IS DISTINCT FROM '[]'::jsonb
       OR COALESCE((v_slo_evidence->'slo_verdict'->'window'->>'elapsed_hours')::numeric, 0) < 24
       OR COALESCE((v_slo_evidence->'slo_verdict'->'metrics'->>'green_session_count')::integer, 0) < 2
       OR COALESCE((v_slo_evidence->'slo_verdict'->'metrics'->>'new_fidelity_defect_count')::integer, 0) <> 0
       OR jsonb_typeof(v_slo_evidence->'slo_verdict'->'canary_seats') IS DISTINCT FROM 'array'
       OR jsonb_array_length(v_slo_evidence->'slo_verdict'->'canary_seats') = 0
       OR EXISTS (
         SELECT 1
         FROM jsonb_array_elements(v_slo_evidence->'slo_verdict'->'canary_seats') seat
         WHERE seat->>'role' NOT IN ('bench', 'test')
            OR seat->>'executor_revision' IS DISTINCT FROM 'canary'
       )
       OR EXISTS (
         SELECT 1
         FROM jsonb_array_elements_text(
           COALESCE(
             v_slo_evidence->'slo_verdict'->'metrics'->'event_reported_fidelity_categories',
             '[]'::jsonb
           )
         ) category
         WHERE category LIKE 'F\_%' ESCAPE '\'
       )
     ) THEN
    RAISE EXCEPTION '#1097 transition refused: pass receipt is not a sufficient clean two-session canary window';
  END IF;

  RETURN QUERY
  UPDATE public.executor_feature_flags AS eff
     SET phase = p_to_phase,
         updated_by = p_actor
   WHERE eff.feature_name = p_feature_name
     AND eff.phase = p_from_phase
     AND eff.target_commit = p_target_commit
  RETURNING eff.feature_name, eff.phase, eff.target_commit;
  IF NOT FOUND THEN
    RAISE EXCEPTION '#1097 transition refused: exact canary feature row changed concurrently or is absent';
  END IF;
END
$fn$;

REVOKE ALL ON TABLE canary_rollout_config FROM PUBLIC;
REVOKE ALL ON TABLE canary_rollout_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE canary_rollout_events_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION canary_rollout_config_stamp_updated_at() FROM PUBLIC;
REVOKE ALL ON FUNCTION canary_rollout_events_immutable() FROM PUBLIC;
REVOKE ALL ON FUNCTION lock_canary_rollout_config() FROM PUBLIC;
REVOKE ALL ON FUNCTION apply_canary_feature_transition(text,text,text,text,text,text,text) FROM PUBLIC;

-- The runtime may read the default-off configuration and append immutable
-- observations. It cannot arm bounded mode or rewrite/delete/truncate history.
DO $grant$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    EXECUTE 'GRANT SELECT ON TABLE public.canary_rollout_config TO ralph';
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.canary_rollout_events TO ralph';
    EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.canary_rollout_events_id_seq TO ralph';
    EXECUTE 'GRANT EXECUTE ON FUNCTION public.lock_canary_rollout_config() TO ralph';
    EXECUTE 'GRANT EXECUTE ON FUNCTION public.apply_canary_feature_transition(text,text,text,text,text,text,text) TO ralph';
  END IF;
END
$grant$;

DO $verify$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM canary_rollout_config
    WHERE id = 1 AND mode IN ('observe', 'bounded')
  ) THEN
    RAISE EXCEPTION '#1097 rollout config singleton row missing or invalid';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.canary_rollout_config'::regclass
      AND pg_get_constraintdef(oid) LIKE '%observe%bounded%'
  ) THEN
    RAISE EXCEPTION '#1097 rollout mode closed-set CHECK missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.canary_rollout_events'::regclass
      AND pg_get_constraintdef(oid) LIKE '%promote_stable%closure_ready%'
  ) THEN
    RAISE EXCEPTION '#1097 rollout action closed-set CHECK missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger
    WHERE tgrelid = 'public.canary_rollout_events'::regclass
      AND tgname = 'trg_canary_rollout_events_immutable'
      AND NOT tgisinternal
  ) THEN
    RAISE EXCEPTION '#1097 rollout event immutability trigger missing';
  END IF;
  IF to_regprocedure('public.apply_canary_feature_transition(text,text,text,text,text,text,text)') IS NULL THEN
    RAISE EXCEPTION '#1097 guarded feature transition function missing';
  END IF;
  IF to_regprocedure('public.lock_canary_rollout_config()') IS NULL THEN
    RAISE EXCEPTION '#1097 guarded rollout config lock function missing';
  END IF;
END
$verify$;

COMMIT;
