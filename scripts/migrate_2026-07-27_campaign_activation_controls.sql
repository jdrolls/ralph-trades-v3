-- #1240 campaign activation-control registry: independently auditable, reversible stages.
-- Owner apply command (tables/functions are owned by postgres):
--   ssh ralph-live "sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -" \
--     < scripts/migrate_2026-07-27_campaign_activation_controls.sql
-- Read-only pre-flight identity probe (must identify the intended database before apply):
--   SELECT current_database(), inet_server_port();
-- Re-runnable: every DDL statement is IF NOT EXISTS, DROP IF EXISTS + ADD, or CREATE OR REPLACE.
BEGIN;

CREATE TABLE IF NOT EXISTS campaign_activation_modes (
  mode text PRIMARY KEY,
  stage smallint NOT NULL,
  enabled boolean NOT NULL DEFAULT false,
  updated_at timestamptz,
  updated_by text,
  rollback_procedure text
);
ALTER TABLE campaign_activation_modes
  DROP CONSTRAINT IF EXISTS campaign_activation_modes_mode_known_check;
ALTER TABLE campaign_activation_modes
  ADD CONSTRAINT campaign_activation_modes_mode_known_check CHECK (mode IN (
    'catalog_report_only','controller_observe_only','controller_bounded_write','controller_full_campaign',
    'remediation_judge_observe_only','auto_file','auto_patch_draft_pr','auto_merge_classifier_infra',
    'auto_merge_sim_canary_executor','full_automatic_rollout'
  ));
ALTER TABLE campaign_activation_modes
  DROP CONSTRAINT IF EXISTS campaign_activation_modes_stage_range_check;
ALTER TABLE campaign_activation_modes
  ADD CONSTRAINT campaign_activation_modes_stage_range_check CHECK (stage BETWEEN 1 AND 10);
ALTER TABLE campaign_activation_modes
  DROP CONSTRAINT IF EXISTS campaign_activation_modes_stage_key;
ALTER TABLE campaign_activation_modes
  ADD CONSTRAINT campaign_activation_modes_stage_key UNIQUE (stage);

CREATE TABLE IF NOT EXISTS campaign_activation_transitions (
  id bigserial PRIMARY KEY,
  mode text NOT NULL REFERENCES campaign_activation_modes(mode),
  previous_enabled boolean NOT NULL,
  new_enabled boolean NOT NULL,
  actor text NOT NULL,
  reason text NOT NULL,
  rollback_procedure text NOT NULL,
  evidence jsonb NOT NULL,
  transitioned_at timestamptz NOT NULL DEFAULT now(),
  rolled_back_from bigint REFERENCES campaign_activation_transitions(id)
);
ALTER TABLE campaign_activation_transitions
  DROP CONSTRAINT IF EXISTS campaign_activation_transitions_actor_nonblank_check;
ALTER TABLE campaign_activation_transitions
  ADD CONSTRAINT campaign_activation_transitions_actor_nonblank_check CHECK (btrim(actor) <> '');
ALTER TABLE campaign_activation_transitions
  DROP CONSTRAINT IF EXISTS campaign_activation_transitions_reason_nonblank_check;
ALTER TABLE campaign_activation_transitions
  ADD CONSTRAINT campaign_activation_transitions_reason_nonblank_check CHECK (btrim(reason) <> '');
ALTER TABLE campaign_activation_transitions
  DROP CONSTRAINT IF EXISTS campaign_activation_transitions_rollback_proc_nonblank_check;
ALTER TABLE campaign_activation_transitions
  ADD CONSTRAINT campaign_activation_transitions_rollback_proc_nonblank_check CHECK (btrim(rollback_procedure) <> '');
ALTER TABLE campaign_activation_transitions
  DROP CONSTRAINT IF EXISTS campaign_activation_transitions_evidence_object_check;
ALTER TABLE campaign_activation_transitions
  ADD CONSTRAINT campaign_activation_transitions_evidence_object_check CHECK (jsonb_typeof(evidence) = 'object');

CREATE OR REPLACE FUNCTION campaign_activation_transitions_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'campaign activation transitions are append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_campaign_activation_transitions_immutable ON campaign_activation_transitions;
CREATE TRIGGER trg_campaign_activation_transitions_immutable
  BEFORE UPDATE OR DELETE ON campaign_activation_transitions
  FOR EACH ROW EXECUTE FUNCTION campaign_activation_transitions_immutable();

CREATE OR REPLACE FUNCTION set_campaign_activation_mode(
  p_mode text,
  p_enabled boolean,
  p_actor text,
  p_reason text,
  p_rollback_procedure text,
  p_evidence jsonb,
  p_rolled_back_from bigint DEFAULT NULL
) RETURNS TABLE(transition_id bigint, mode text, previous_enabled boolean, new_enabled boolean, changed boolean)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
  v_stage smallint;
  v_previous_enabled boolean;
  v_transition_id bigint;
  v_blocker text;
BEGIN
  IF p_enabled IS NULL THEN
    RAISE EXCEPTION 'activation enabled value must be boolean';
  END IF;
  IF NULLIF(btrim(p_actor), '') IS NULL THEN
    RAISE EXCEPTION 'activation actor must be non-blank';
  END IF;
  IF NULLIF(btrim(p_reason), '') IS NULL THEN
    RAISE EXCEPTION 'activation reason must be non-blank';
  END IF;
  IF NULLIF(btrim(p_rollback_procedure), '') IS NULL THEN
    RAISE EXCEPTION 'activation rollback procedure must be non-blank';
  END IF;
  IF jsonb_typeof(p_evidence) IS DISTINCT FROM 'object' THEN
    RAISE EXCEPTION 'activation evidence must be a JSON object';
  END IF;

  -- A short registry-wide lock serializes cross-stage checks; the row lock
  -- additionally makes repeated flips of one mode deterministic.
  LOCK TABLE public.campaign_activation_modes IN SHARE ROW EXCLUSIVE MODE;
  SELECT m.stage, m.enabled INTO v_stage, v_previous_enabled
    FROM public.campaign_activation_modes AS m WHERE m.mode = p_mode FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'unknown activation mode %', p_mode;
  END IF;

  IF p_rolled_back_from IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.campaign_activation_transitions AS t
    WHERE t.id = p_rolled_back_from AND t.mode = p_mode
  ) THEN
    RAISE EXCEPTION 'rollback transition % does not belong to activation mode %', p_rolled_back_from, p_mode;
  END IF;

  IF p_enabled AND EXISTS (
    SELECT 1 FROM public.campaign_activation_modes AS lower_stage
    WHERE lower_stage.stage < v_stage AND NOT lower_stage.enabled
  ) THEN
    SELECT lower_stage.mode INTO v_blocker FROM public.campaign_activation_modes AS lower_stage
      WHERE lower_stage.stage < v_stage AND NOT lower_stage.enabled ORDER BY lower_stage.stage LIMIT 1;
    RAISE EXCEPTION 'cannot enable % while prerequisite stage % is disabled', p_mode, v_blocker;
  END IF;
  IF NOT p_enabled AND EXISTS (
    SELECT 1 FROM public.campaign_activation_modes AS higher_stage
    WHERE higher_stage.stage > v_stage AND higher_stage.enabled
  ) THEN
    SELECT higher_stage.mode INTO v_blocker FROM public.campaign_activation_modes AS higher_stage
      WHERE higher_stage.stage > v_stage AND higher_stage.enabled ORDER BY higher_stage.stage LIMIT 1;
    RAISE EXCEPTION 'cannot disable % while dependent stage % is enabled', p_mode, v_blocker;
  END IF;
  IF v_previous_enabled = p_enabled THEN
    RETURN QUERY SELECT NULL::bigint, p_mode, v_previous_enabled, p_enabled, false;
    RETURN;
  END IF;

  INSERT INTO public.campaign_activation_transitions(
    mode, previous_enabled, new_enabled, actor, reason, rollback_procedure, evidence, rolled_back_from
  ) VALUES (
    p_mode, v_previous_enabled, p_enabled, p_actor, p_reason, p_rollback_procedure, p_evidence, p_rolled_back_from
  ) RETURNING id INTO v_transition_id;
  UPDATE public.campaign_activation_modes
    SET enabled = p_enabled, updated_at = now(), updated_by = p_actor, rollback_procedure = p_rollback_procedure
    WHERE campaign_activation_modes.mode = p_mode;
  RETURN QUERY SELECT v_transition_id, p_mode, v_previous_enabled, p_enabled, true;
END;
$$;

INSERT INTO campaign_activation_modes(mode, stage, enabled) VALUES
  ('catalog_report_only', 1, true),
  ('controller_observe_only', 2, true),
  ('controller_bounded_write', 3, false),
  ('controller_full_campaign', 4, false),
  ('remediation_judge_observe_only', 5, false),
  ('auto_file', 6, false),
  ('auto_patch_draft_pr', 7, false),
  ('auto_merge_classifier_infra', 8, false),
  ('auto_merge_sim_canary_executor', 9, false),
  ('full_automatic_rollout', 10, false)
ON CONFLICT (mode) DO NOTHING;

REVOKE ALL ON TABLE campaign_activation_modes, campaign_activation_transitions FROM PUBLIC;
REVOKE ALL ON FUNCTION set_campaign_activation_mode(text, boolean, text, text, text, jsonb, bigint) FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    REVOKE ALL ON TABLE campaign_activation_modes, campaign_activation_transitions FROM ralph;
    REVOKE ALL ON FUNCTION set_campaign_activation_mode(text, boolean, text, text, text, jsonb, bigint) FROM ralph;
    GRANT SELECT ON TABLE campaign_activation_modes, campaign_activation_transitions TO ralph;
    GRANT EXECUTE ON FUNCTION set_campaign_activation_mode(text, boolean, text, text, text, jsonb, bigint) TO ralph;
  END IF;
END;
$$;

COMMIT;
