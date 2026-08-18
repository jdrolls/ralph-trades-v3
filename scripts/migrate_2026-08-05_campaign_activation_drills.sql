-- #1100 append-only staged activation-drill receipts: reversal evidence, not a checklist.
-- Owner apply command (tables/functions are owned by postgres):
--   ssh ralph-live "sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -" \
--     < scripts/migrate_2026-08-05_campaign_activation_drills.sql
-- Read-only pre-flight identity probe (must identify the intended database before apply):
--   SELECT current_database(), inet_server_port();
-- Re-runnable: every DDL statement is IF NOT EXISTS, DROP IF EXISTS + ADD, or CREATE OR REPLACE.
BEGIN;

CREATE TABLE IF NOT EXISTS campaign_activation_drill_runs (
  id bigserial PRIMARY KEY,
  started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  actor text NOT NULL,
  git_head text,
  drilled_mode text NOT NULL REFERENCES campaign_activation_modes(mode),
  drilled_stage smallint NOT NULL,
  outcome text NOT NULL,
  baseline_states jsonb NOT NULL,
  final_states jsonb,
  steps jsonb NOT NULL,
  enable_transition_id bigint REFERENCES campaign_activation_transitions(id),
  rollback_transition_id bigint REFERENCES campaign_activation_transitions(id),
  canary_evidence jsonb,
  failure_reason text
);
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_outcome_known_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_outcome_known_check CHECK (outcome IN ('passed','failed','failed_unreverted'));
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_stage_range_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_stage_range_check CHECK (drilled_stage BETWEEN 1 AND 10);
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_mode_stage_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_mode_stage_check CHECK (
    drilled_stage = CASE drilled_mode
      WHEN 'catalog_report_only' THEN 1
      WHEN 'controller_observe_only' THEN 2
      WHEN 'controller_bounded_write' THEN 3
      WHEN 'controller_full_campaign' THEN 4
      WHEN 'remediation_judge_observe_only' THEN 5
      WHEN 'auto_file' THEN 6
      WHEN 'auto_patch_draft_pr' THEN 7
      WHEN 'auto_merge_classifier_infra' THEN 8
      WHEN 'auto_merge_sim_canary_executor' THEN 9
      WHEN 'full_automatic_rollout' THEN 10
      ELSE 0
    END
  );
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_actor_nonblank_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_actor_nonblank_check CHECK (btrim(actor) <> '');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_baseline_states_array_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_baseline_states_array_check CHECK (jsonb_typeof(baseline_states) = 'array');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_steps_array_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_steps_array_check CHECK (jsonb_typeof(steps) = 'array');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_final_states_array_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_final_states_array_check CHECK (final_states IS NULL OR jsonb_typeof(final_states) = 'array');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_canary_evidence_object_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_canary_evidence_object_check CHECK (canary_evidence IS NULL OR jsonb_typeof(canary_evidence) = 'object');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_passed_evidenced_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_passed_evidenced_check CHECK (
    outcome <> 'passed' OR (finished_at IS NOT NULL AND final_states IS NOT NULL
      AND enable_transition_id IS NOT NULL AND rollback_transition_id IS NOT NULL AND failure_reason IS NULL)
  );
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_nonpassed_reason_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_nonpassed_reason_check CHECK (
    outcome = 'passed' OR btrim(COALESCE(failure_reason,'')) <> ''
  );

CREATE OR REPLACE FUNCTION campaign_activation_drill_runs_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'campaign activation drill runs are append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_campaign_activation_drill_runs_immutable ON campaign_activation_drill_runs;
CREATE TRIGGER trg_campaign_activation_drill_runs_immutable
  BEFORE UPDATE OR DELETE ON campaign_activation_drill_runs
  FOR EACH ROW EXECUTE FUNCTION campaign_activation_drill_runs_immutable();

CREATE INDEX IF NOT EXISTS campaign_activation_drill_runs_finished_idx
  ON campaign_activation_drill_runs (finished_at DESC, id DESC);

-- A persisted pause is the activation barrier. A controller run must hold a
-- short-lived lease and every seat mutation is bound to it by the ledger trigger.
-- This makes a pause wait/fail instead of racing an unattended write.
CREATE TABLE IF NOT EXISTS campaign_activation_controller_state (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), paused boolean NOT NULL DEFAULT false,
  pause_token text, paused_by text, paused_reason text, paused_at timestamptz, paused_backend_pid integer
);
ALTER TABLE campaign_activation_controller_state ADD COLUMN IF NOT EXISTS paused_backend_pid integer;
INSERT INTO campaign_activation_controller_state(singleton) VALUES (true) ON CONFLICT (singleton) DO NOTHING;
CREATE TABLE IF NOT EXISTS campaign_activation_controller_runs (
  lease_token text PRIMARY KEY, run_id text NOT NULL UNIQUE, mode text NOT NULL CHECK (mode IN ('bounded_write','campaign')),
  plan_id bigint REFERENCES evidence_velocity_plans(id), acquired_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL, released_at timestamptz, CHECK (expires_at > acquired_at)
);
CREATE INDEX IF NOT EXISTS campaign_activation_controller_runs_active_idx
  ON campaign_activation_controller_runs (expires_at) WHERE released_at IS NULL;

CREATE OR REPLACE FUNCTION pause_campaign_activation_controller(p_actor text,p_reason text)
RETURNS TABLE(pause_token text) LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE token text;
BEGIN
  IF NULLIF(btrim(p_actor),'') IS NULL OR NULLIF(btrim(p_reason),'') IS NULL THEN RAISE EXCEPTION 'pause actor and reason must be non-blank'; END IF;
  PERFORM pg_advisory_xact_lock(1163218054);
  IF (SELECT paused FROM public.campaign_activation_controller_state WHERE singleton) IS DISTINCT FROM false THEN
    RAISE EXCEPTION 'campaign controller is already paused for activation';
  END IF;
  IF EXISTS (SELECT 1 FROM public.campaign_activation_controller_runs WHERE released_at IS NULL AND expires_at > now()) THEN
    RAISE EXCEPTION 'cannot pause campaign controller while an activation-bound run is active';
  END IF;
  token := md5(random()::text || clock_timestamp()::text || p_actor);
  UPDATE public.campaign_activation_controller_state
    SET paused=true,pause_token=token,paused_by=p_actor,paused_reason=p_reason,paused_at=now(),paused_backend_pid=pg_backend_pid()
    WHERE singleton;
  RETURN QUERY SELECT token;
END $$;

CREATE OR REPLACE FUNCTION recover_abandoned_campaign_activation_pause(p_actor text,p_reason text)
RETURNS TABLE(pause_token text) LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
  state public.campaign_activation_controller_state%ROWTYPE;
  token text;
BEGIN
  IF NULLIF(btrim(p_actor),'') IS NULL OR NULLIF(btrim(p_reason),'') IS NULL THEN
    RAISE EXCEPTION 'recovery actor and reason must be non-blank';
  END IF;
  PERFORM pg_advisory_xact_lock(1163218054);
  SELECT * INTO state FROM public.campaign_activation_controller_state WHERE singleton FOR UPDATE;
  IF NOT state.paused THEN
    RAISE EXCEPTION 'campaign controller has no abandoned pause to recover';
  END IF;
  IF state.paused_at IS NULL OR state.paused_at > now()-interval '5 minutes' THEN
    RAISE EXCEPTION 'campaign controller pause is not stale enough to recover';
  END IF;
  IF EXISTS (
    SELECT 1 FROM public.campaign_activation_controller_runs
    WHERE released_at IS NULL AND expires_at > now()
  ) THEN
    RAISE EXCEPTION 'cannot recover campaign controller pause while an activation-bound run is active';
  END IF;
  IF state.paused_backend_pid IS NOT NULL AND EXISTS (
    SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid=state.paused_backend_pid
  ) THEN
    RAISE EXCEPTION 'campaign controller pause owner backend is still alive';
  END IF;
  token := md5(random()::text || clock_timestamp()::text || p_actor || 'recovery');
  UPDATE public.campaign_activation_controller_state
    SET pause_token=token,paused_by=p_actor,paused_reason=p_reason,paused_at=now(),paused_backend_pid=pg_backend_pid()
    WHERE singleton AND paused;
  RETURN QUERY SELECT token;
END $$;

CREATE OR REPLACE FUNCTION resume_campaign_activation_controller(p_pause_token text,p_actor text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
BEGIN
  IF NULLIF(btrim(p_actor),'') IS NULL THEN RAISE EXCEPTION 'resume actor must be non-blank'; END IF;
  PERFORM pg_advisory_xact_lock(1163218054);
  UPDATE public.campaign_activation_controller_state
    SET paused=false,pause_token=NULL,paused_by=NULL,paused_reason=NULL,paused_at=NULL,paused_backend_pid=NULL
    WHERE singleton AND paused AND pause_token=p_pause_token;
  IF NOT FOUND THEN RAISE EXCEPTION 'campaign controller pause token is not active'; END IF;
END $$;
CREATE OR REPLACE FUNCTION acquire_campaign_activation_controller_run(p_mode text,p_run_id text,p_lease_token text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
BEGIN
  IF p_mode NOT IN ('bounded_write','campaign') OR NULLIF(btrim(p_run_id),'') IS NULL OR NULLIF(btrim(p_lease_token),'') IS NULL THEN
    RAISE EXCEPTION 'controller run requires known write mode, run id, and lease token';
  END IF;
  PERFORM pg_advisory_xact_lock(1163218054);
  IF (SELECT paused FROM public.campaign_activation_controller_state WHERE singleton) IS DISTINCT FROM false THEN RAISE EXCEPTION 'campaign controller is paused for activation'; END IF;
  DELETE FROM public.campaign_activation_controller_runs WHERE released_at IS NULL AND expires_at <= now();
  INSERT INTO public.campaign_activation_controller_runs(lease_token,run_id,mode,expires_at) VALUES(p_lease_token,p_run_id,p_mode,now()+interval '10 minutes');
END $$;
CREATE OR REPLACE FUNCTION bind_campaign_activation_controller_run(p_lease_token text,p_plan_id bigint)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
BEGIN
  UPDATE public.campaign_activation_controller_runs SET plan_id=p_plan_id
   WHERE lease_token=p_lease_token AND released_at IS NULL AND expires_at > now() AND plan_id IS NULL;
  IF NOT FOUND THEN RAISE EXCEPTION 'controller activation lease is absent, expired, or already bound'; END IF;
END $$;
CREATE OR REPLACE FUNCTION release_campaign_activation_controller_run(p_lease_token text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
BEGIN
  UPDATE public.campaign_activation_controller_runs SET released_at=now() WHERE lease_token=p_lease_token AND released_at IS NULL;
  IF NOT FOUND THEN RAISE EXCEPTION 'controller activation lease is absent or already released'; END IF;
END $$;
CREATE OR REPLACE FUNCTION campaign_activation_transition_pause_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
BEGIN
  IF NEW.new_enabled AND NEW.mode IN ('controller_bounded_write','controller_full_campaign') AND NOT EXISTS (
    SELECT 1 FROM public.campaign_activation_controller_state WHERE singleton AND paused
      AND pause_token=current_setting('campaign.activation_pause_token',true)
  ) THEN RAISE EXCEPTION 'controller-write authority enable requires an active controller pause'; END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_campaign_activation_transition_pause_guard ON campaign_activation_transitions;
CREATE TRIGGER trg_campaign_activation_transition_pause_guard BEFORE INSERT ON campaign_activation_transitions
  FOR EACH ROW EXECUTE FUNCTION campaign_activation_transition_pause_guard();
CREATE OR REPLACE FUNCTION campaign_activation_applied_action_lease_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE lease text := current_setting('campaign.controller_lease_token',true);
BEGIN
  PERFORM pg_advisory_xact_lock(1163218054);
  IF lease IS NULL OR NOT EXISTS (
    SELECT 1 FROM public.campaign_activation_controller_runs r JOIN public.evidence_velocity_plans p ON p.id=r.plan_id
      JOIN public.campaign_activation_controller_state s ON s.singleton
    JOIN public.campaign_activation_modes a ON a.mode = CASE p.mode
      WHEN 'bounded_write' THEN 'controller_bounded_write'
      WHEN 'campaign' THEN 'controller_full_campaign'
      ELSE NULL END
    WHERE r.lease_token=lease AND r.released_at IS NULL AND r.expires_at>now() AND s.paused=false
      AND r.plan_id=NEW.plan_id AND r.mode=p.mode AND p.mode IN ('bounded_write','campaign') AND a.enabled=true
  ) THEN RAISE EXCEPTION 'controller applied action lacks active activation authority and a bound run lease'; END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_campaign_activation_applied_action_lease_guard ON evidence_velocity_applied_actions;
CREATE TRIGGER trg_campaign_activation_applied_action_lease_guard BEFORE INSERT ON evidence_velocity_applied_actions
  FOR EACH ROW EXECUTE FUNCTION campaign_activation_applied_action_lease_guard();

-- The application role cannot forge drill rows directly. This owner-only writer
-- validates the evidence ledger against authoritative transitions and reverse-check
-- rows before one append-only receipt can advertise a passed capability drill.
CREATE OR REPLACE FUNCTION record_campaign_activation_drill_run(
  p_started_at timestamptz,
  p_actor text,
  p_git_head text,
  p_drilled_mode text,
  p_drilled_stage integer,
  p_outcome text,
  p_baseline_states jsonb,
  p_final_states jsonb,
  p_steps jsonb,
  p_enable_transition_id bigint,
  p_rollback_transition_id bigint,
  p_canary_evidence jsonb,
  p_failure_reason text
) RETURNS SETOF public.campaign_activation_drill_runs
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
  v_expected_stage integer;
  v_enable public.campaign_activation_transitions%ROWTYPE;
  v_rollback public.campaign_activation_transitions%ROWTYPE;
  v_canary public.evidence_velocity_campaign_reverse_check_results%ROWTYPE;
  v_canary_check jsonb;
  v_canary_matches integer;
BEGIN
  IF p_started_at IS NULL OR NULLIF(btrim(p_actor),'') IS NULL THEN
    RAISE EXCEPTION 'drill start and actor are required';
  END IF;
  SELECT stage INTO v_expected_stage FROM public.campaign_activation_modes WHERE mode=p_drilled_mode;
  IF v_expected_stage IS NULL OR p_drilled_stage IS DISTINCT FROM v_expected_stage THEN
    RAISE EXCEPTION 'drill mode/stage mismatch for %', p_drilled_mode;
  END IF;
  IF p_outcome NOT IN ('passed','failed','failed_unreverted') THEN
    RAISE EXCEPTION 'unknown drill outcome %', p_outcome;
  END IF;
  IF jsonb_typeof(p_baseline_states) IS DISTINCT FROM 'array'
     OR jsonb_typeof(p_steps) IS DISTINCT FROM 'array'
     OR (p_final_states IS NOT NULL AND jsonb_typeof(p_final_states) IS DISTINCT FROM 'array') THEN
    RAISE EXCEPTION 'drill state and step ledgers must be JSON arrays';
  END IF;

  IF p_outcome='passed' THEN
    IF p_failure_reason IS NOT NULL OR p_final_states IS NULL THEN
      RAISE EXCEPTION 'passed drill must be reverted and have no failure reason';
    END IF;
    IF (SELECT count(*) FROM jsonb_array_elements(p_steps)) <> 6
       OR (SELECT count(DISTINCT step->>'id') FROM jsonb_array_elements(p_steps) step) <> 6
       OR EXISTS (
         SELECT 1 FROM jsonb_array_elements(p_steps) step
         WHERE step->>'id' NOT IN (
           'observe_only_baseline','bounded_write_armed','bounded_write_authority_granted',
           'canary_blast_radius_verified','rolled_back_to_baseline','bounded_write_authority_revoked'
         )
         OR step->>'ok' IS DISTINCT FROM 'true'
         OR jsonb_typeof(step->'evidence') IS DISTINCT FROM 'object'
         OR step->'evidence' = '{}'::jsonb
       ) THEN
      RAISE EXCEPTION 'passed drill requires six unique successful evidence-bearing steps';
    END IF;

    IF (SELECT count(*) FROM jsonb_array_elements(p_baseline_states)) <> 10
       OR (SELECT count(DISTINCT state->>'mode') FROM jsonb_array_elements(p_baseline_states) state) <> 10
       OR EXISTS (
         SELECT 1 FROM jsonb_array_elements(p_baseline_states) state
         LEFT JOIN public.campaign_activation_modes mode ON mode.mode=state->>'mode'
         WHERE mode.mode IS NULL OR jsonb_typeof(state->'enabled') IS DISTINCT FROM 'boolean'
       )
       OR (SELECT count(*) FROM jsonb_array_elements(p_final_states)) <> 10
       OR (SELECT count(DISTINCT state->>'mode') FROM jsonb_array_elements(p_final_states) state) <> 10
       OR EXISTS (
         SELECT 1 FROM jsonb_array_elements(p_final_states) state
         LEFT JOIN public.campaign_activation_modes mode ON mode.mode=state->>'mode'
         WHERE mode.mode IS NULL OR jsonb_typeof(state->'enabled') IS DISTINCT FROM 'boolean'
       ) THEN
      RAISE EXCEPTION 'passed drill requires complete canonical baseline and final states';
    END IF;
    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements(p_baseline_states) baseline
      JOIN jsonb_array_elements(p_final_states) final_state ON final_state->>'mode'=baseline->>'mode'
      WHERE (baseline->>'enabled')::boolean IS DISTINCT FROM (final_state->>'enabled')::boolean
    ) OR COALESCE((SELECT (state->>'enabled')::boolean FROM jsonb_array_elements(p_baseline_states) state WHERE state->>'mode'=p_drilled_mode),true)
       OR COALESCE((SELECT (state->>'enabled')::boolean FROM jsonb_array_elements(p_final_states) state WHERE state->>'mode'=p_drilled_mode),true) THEN
      RAISE EXCEPTION 'passed drill did not restore its canonical baseline';
    END IF;

    SELECT * INTO v_enable FROM public.campaign_activation_transitions WHERE id=p_enable_transition_id;
    IF NOT FOUND OR v_enable.mode<>p_drilled_mode OR v_enable.previous_enabled OR NOT v_enable.new_enabled
       OR v_enable.actor<>p_actor OR v_enable.transitioned_at<p_started_at THEN
      RAISE EXCEPTION 'drill enable transition is absent, mismatched, or predates the drill';
    END IF;
    SELECT * INTO v_rollback FROM public.campaign_activation_transitions WHERE id=p_rollback_transition_id;
    IF NOT FOUND OR v_rollback.mode<>p_drilled_mode OR NOT v_rollback.previous_enabled OR v_rollback.new_enabled
       OR v_rollback.actor<>p_actor OR v_rollback.rolled_back_from IS DISTINCT FROM p_enable_transition_id
       OR v_rollback.transitioned_at<v_enable.transitioned_at THEN
      RAISE EXCEPTION 'drill rollback transition is absent, mismatched, or not linked to its enable';
    END IF;

    IF jsonb_typeof(p_canary_evidence) IS DISTINCT FROM 'object' THEN
      RAISE EXCEPTION 'passed drill requires canary evidence';
    END IF;
    SELECT * INTO v_canary FROM public.evidence_velocity_campaign_reverse_check_results
      WHERE id=(p_canary_evidence->>'id')::bigint;
    IF NOT FOUND OR v_canary.status<>'healthy' OR v_canary.run_at<now()-interval '26 hours'
       OR v_canary.run_at>now()+interval '5 minutes' OR v_canary.checks IS DISTINCT FROM p_canary_evidence->'checks' THEN
      RAISE EXCEPTION 'drill canary evidence is absent, stale, future-dated, unhealthy, or not authoritative';
    END IF;
    SELECT count(*), (jsonb_agg(check_row)->0) INTO v_canary_matches,v_canary_check
      FROM jsonb_array_elements(v_canary.checks) check_row
      WHERE check_row->>'id'='canary_expected_commit_and_canary_first_verified';
    IF v_canary_matches<>1 OR v_canary_check->>'ok' IS DISTINCT FROM 'true'
       OR v_canary_check->'evidence'->>'result'<>'pass'
       OR NULLIF(btrim(v_canary_check->'evidence'->>'feature_name'),'') IS NULL
       OR COALESCE(v_canary_check->'evidence'->>'expected_commit','') !~ '^[0-9a-f]{7,64}$'
       OR NULLIF(btrim(v_canary_check->'evidence'->>'affected_path'),'') IS NULL
       OR jsonb_typeof(v_canary_check->'evidence'->'checks') IS DISTINCT FROM 'array'
       OR jsonb_array_length(v_canary_check->'evidence'->'checks')=0
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(v_canary_check->'evidence'->'checks') subcheck WHERE subcheck->>'ok' IS DISTINCT FROM 'true')
       OR jsonb_typeof(v_canary_check->'evidence'->'reasons') IS DISTINCT FROM 'array'
       OR jsonb_array_length(v_canary_check->'evidence'->'reasons')<>0 THEN
      RAISE EXCEPTION 'drill canary execution is not proven';
    END IF;
  END IF;

  RETURN QUERY INSERT INTO public.campaign_activation_drill_runs(
    started_at,finished_at,actor,git_head,drilled_mode,drilled_stage,outcome,baseline_states,final_states,steps,
    enable_transition_id,rollback_transition_id,canary_evidence,failure_reason
  ) VALUES (
    p_started_at,now(),p_actor,p_git_head,p_drilled_mode,p_drilled_stage,p_outcome,p_baseline_states,p_final_states,p_steps,
    p_enable_transition_id,p_rollback_transition_id,p_canary_evidence,p_failure_reason
  ) RETURNING *;
END $$;

REVOKE ALL ON TABLE campaign_activation_drill_runs,campaign_activation_controller_state,campaign_activation_controller_runs FROM PUBLIC;
REVOKE ALL ON SEQUENCE campaign_activation_drill_runs_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION pause_campaign_activation_controller(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION recover_abandoned_campaign_activation_pause(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION resume_campaign_activation_controller(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION acquire_campaign_activation_controller_run(text,text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION bind_campaign_activation_controller_run(text,bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION release_campaign_activation_controller_run(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION record_campaign_activation_drill_run(timestamptz,text,text,text,integer,text,jsonb,jsonb,jsonb,bigint,bigint,jsonb,text) FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    REVOKE ALL ON TABLE campaign_activation_drill_runs,campaign_activation_controller_state,campaign_activation_controller_runs FROM ralph;
    REVOKE ALL ON SEQUENCE campaign_activation_drill_runs_id_seq FROM ralph;
    REVOKE ALL ON FUNCTION pause_campaign_activation_controller(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION recover_abandoned_campaign_activation_pause(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION resume_campaign_activation_controller(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION acquire_campaign_activation_controller_run(text,text,text) FROM ralph;
    REVOKE ALL ON FUNCTION bind_campaign_activation_controller_run(text,bigint) FROM ralph;
    REVOKE ALL ON FUNCTION release_campaign_activation_controller_run(text) FROM ralph;
    REVOKE ALL ON FUNCTION record_campaign_activation_drill_run(timestamptz,text,text,text,integer,text,jsonb,jsonb,jsonb,bigint,bigint,jsonb,text) FROM ralph;
    GRANT SELECT ON TABLE campaign_activation_drill_runs TO ralph;
    GRANT EXECUTE ON FUNCTION pause_campaign_activation_controller(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION recover_abandoned_campaign_activation_pause(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION resume_campaign_activation_controller(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION acquire_campaign_activation_controller_run(text,text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION bind_campaign_activation_controller_run(text,bigint) TO ralph;
    GRANT EXECUTE ON FUNCTION release_campaign_activation_controller_run(text) TO ralph;
    GRANT EXECUTE ON FUNCTION record_campaign_activation_drill_run(timestamptz,text,text,text,integer,text,jsonb,jsonb,jsonb,bigint,bigint,jsonb,text) TO ralph;
  END IF;
END;
$$;

COMMIT;
