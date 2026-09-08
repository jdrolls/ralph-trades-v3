-- #1100 append-only staged activation-drill receipts: reversal evidence, not a checklist.
-- Owner apply command (tables/functions are owned by postgres). The target must
-- be explicit; no production database name or port is hardcoded here:
--   psql -v campaign_expected_database='<expected-db>' \
--     -v campaign_expected_port='<expected-port-or-unix-socket>' \
--     -v campaign_expected_cluster_id='<pg_control_system system identifier>' \
--     -v campaign_expected_owner='<trusted-non-ralph-owner>' \
--     -v ON_ERROR_STOP=1 -f scripts/migrate_2026-08-05_campaign_activation_drills.sql
-- Re-runnable: every DDL statement is IF NOT EXISTS, DROP IF EXISTS + ADD, or CREATE OR REPLACE.
\if :{?campaign_expected_database}
\else
\echo 'campaign_expected_database is required' >&2
SELECT 1/0 AS campaign_expected_database_required;
\endif
\if :{?campaign_expected_port}
\else
\echo 'campaign_expected_port is required (use unix-socket for a local psql socket)' >&2
SELECT 1/0 AS campaign_expected_port_required;
\endif
\if :{?campaign_expected_cluster_id}
\else
\echo 'campaign_expected_cluster_id is required' >&2
SELECT 1/0 AS campaign_expected_cluster_id_required;
\endif
\if :{?campaign_expected_owner}
\else
\echo 'campaign_expected_owner is required' >&2
SELECT 1/0 AS campaign_expected_owner_required;
\endif
SELECT (current_database() = :'campaign_expected_database'
  AND coalesce(inet_server_port()::text,'unix-socket') = :'campaign_expected_port'
  AND (pg_catalog.pg_control_system()).system_identifier::text = :'campaign_expected_cluster_id')
  AS campaign_database_identity_matches \gset
\if :campaign_database_identity_matches
\else
\echo 'campaign migration database identity does not match the explicit expected database/port/cluster' >&2
SELECT 1/0 AS campaign_database_identity_mismatch;
\endif
SELECT (current_user = :'campaign_expected_owner'
  AND session_user = :'campaign_expected_owner'
  AND current_user <> 'ralph') AS campaign_owner_identity_matches \gset
\if :campaign_owner_identity_matches
\else
\echo 'campaign migration must execute as the explicit trusted non-ralph owner' >&2
SELECT 1/0 AS campaign_owner_identity_mismatch;
\endif
BEGIN;
SELECT set_config('campaign.expected_owner', :'campaign_expected_owner', true);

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
      AND paused_backend_pid=pg_backend_pid()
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

-- #1100 session-bound drill lifecycle. A runtime caller may prove only one
-- server-issued execution window; it cannot replay historic transitions, arrays,
-- timestamps, or a previously fresh reverse-check receipt into a new passed drill.
CREATE TABLE IF NOT EXISTS campaign_activation_drill_sessions (
  session_token text PRIMARY KEY,
  actor text NOT NULL,
  drilled_mode text NOT NULL REFERENCES campaign_activation_modes(mode),
  drilled_stage smallint NOT NULL,
  opened_at timestamptz NOT NULL DEFAULT now(),
  baseline_states jsonb NOT NULL,
  transition_floor_id bigint NOT NULL,
  origin_backend_pid integer NOT NULL,
  pause_token text NOT NULL,
  pause_backend_pid integer NOT NULL,
  finalized_at timestamptz
);
ALTER TABLE campaign_activation_drill_sessions ADD COLUMN IF NOT EXISTS origin_backend_pid integer;
ALTER TABLE campaign_activation_drill_sessions ADD COLUMN IF NOT EXISTS pause_token text;
ALTER TABLE campaign_activation_drill_sessions ADD COLUMN IF NOT EXISTS pause_backend_pid integer;
ALTER TABLE campaign_activation_drill_sessions
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_sessions_actor_nonblank_check;
ALTER TABLE campaign_activation_drill_sessions
  ADD CONSTRAINT campaign_activation_drill_sessions_actor_nonblank_check CHECK (btrim(actor) <> '');
ALTER TABLE campaign_activation_drill_sessions
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_sessions_baseline_states_array_check;
ALTER TABLE campaign_activation_drill_sessions
  ADD CONSTRAINT campaign_activation_drill_sessions_baseline_states_array_check CHECK (jsonb_typeof(baseline_states) = 'array');

-- The drill asks; it never writes a canary. An independently credentialed
-- producer reads this short-lived request, runs its normal reverse checks, and
-- appends a receipt carrying this exact server-issued session token.
CREATE TABLE IF NOT EXISTS campaign_activation_drill_canary_requests (
  session_token text PRIMARY KEY REFERENCES campaign_activation_drill_sessions(session_token),
  enable_transition_id bigint NOT NULL REFERENCES campaign_activation_transitions(id),
  requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL,
  CHECK (expires_at > requested_at)
);
CREATE INDEX IF NOT EXISTS campaign_activation_drill_canary_requests_pending_idx
  ON campaign_activation_drill_canary_requests (expires_at, requested_at);

CREATE OR REPLACE FUNCTION begin_campaign_activation_drill(p_actor text,p_drilled_mode text)
RETURNS TABLE(session_token text,opened_at timestamptz) LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
  v_stage smallint;
  v_token text;
  v_baseline jsonb;
  v_floor bigint;
  v_pause public.campaign_activation_controller_state%ROWTYPE;
BEGIN
  IF NULLIF(btrim(p_actor),'') IS NULL THEN RAISE EXCEPTION 'drill actor must be non-blank'; END IF;
  SELECT stage INTO v_stage FROM public.campaign_activation_modes WHERE mode=p_drilled_mode;
  IF v_stage IS NULL THEN RAISE EXCEPTION 'unknown drill mode %', p_drilled_mode; END IF;
  SELECT * INTO v_pause FROM public.campaign_activation_controller_state WHERE singleton;
  IF NOT FOUND OR NOT v_pause.paused
     OR v_pause.pause_token IS DISTINCT FROM current_setting('campaign.activation_pause_token',true)
     OR v_pause.paused_backend_pid IS DISTINCT FROM pg_backend_pid() THEN
    RAISE EXCEPTION 'drill lifecycle requires the originating active controller pause backend';
  END IF;
  SELECT COALESCE(max(id),0) INTO v_floor FROM public.campaign_activation_transitions;
  SELECT jsonb_agg(jsonb_build_object('mode',mode,'enabled',enabled) ORDER BY stage)
    INTO v_baseline FROM public.campaign_activation_modes;
  v_token := md5(random()::text || clock_timestamp()::text || p_actor || p_drilled_mode);
  INSERT INTO public.campaign_activation_drill_sessions(
    session_token,actor,drilled_mode,drilled_stage,baseline_states,transition_floor_id,
    origin_backend_pid,pause_token,pause_backend_pid
  ) VALUES (
    v_token,p_actor,p_drilled_mode,v_stage,v_baseline,v_floor,
    pg_backend_pid(),v_pause.pause_token,v_pause.paused_backend_pid
  );
  RETURN QUERY SELECT v_token,now();
END $$;

CREATE OR REPLACE FUNCTION request_campaign_activation_drill_canary(
  p_session_token text,p_enable_transition_id bigint,p_timeout_seconds integer DEFAULT 120
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE v_session public.campaign_activation_drill_sessions%ROWTYPE;
BEGIN
  IF p_timeout_seconds < 1 OR p_timeout_seconds > 300 THEN
    RAISE EXCEPTION 'drill canary wait must be between 1 and 300 seconds';
  END IF;
  SELECT * INTO v_session FROM public.campaign_activation_drill_sessions WHERE session_token=p_session_token FOR UPDATE;
  IF NOT FOUND OR v_session.finalized_at IS NOT NULL
     OR current_setting('campaign.activation_drill_session_token',true) IS DISTINCT FROM v_session.session_token
     OR pg_backend_pid() IS DISTINCT FROM v_session.origin_backend_pid
     OR NOT EXISTS (
       SELECT 1 FROM public.campaign_activation_controller_state
       WHERE singleton AND paused AND pause_token=v_session.pause_token
         AND paused_backend_pid=v_session.pause_backend_pid AND paused_backend_pid=pg_backend_pid()
     ) OR NOT EXISTS (
       SELECT 1 FROM public.campaign_activation_transitions
       WHERE id=p_enable_transition_id AND mode=v_session.drilled_mode AND actor=v_session.actor
         AND NOT previous_enabled AND new_enabled AND evidence->>'drill_session_token'=v_session.session_token
     ) THEN
    RAISE EXCEPTION 'drill canary request is not bound to its originating active pause session';
  END IF;
  INSERT INTO public.campaign_activation_drill_canary_requests(session_token,enable_transition_id,expires_at)
    VALUES (v_session.session_token,p_enable_transition_id,clock_timestamp()+make_interval(secs=>p_timeout_seconds));
EXCEPTION WHEN unique_violation THEN
  RAISE EXCEPTION 'drill canary request already exists for this session';
END $$;

DROP FUNCTION IF EXISTS record_campaign_activation_drill_run(timestamptz,text,text,text,integer,text,jsonb,jsonb,jsonb,bigint,bigint,jsonb,text);
CREATE OR REPLACE FUNCTION record_campaign_activation_drill_run(
  p_session_token text,
  p_steps jsonb,
  p_enable_transition_id bigint,
  p_rollback_transition_id bigint,
  p_canary_receipt_id bigint
) RETURNS SETOF public.campaign_activation_drill_runs
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
  v_session public.campaign_activation_drill_sessions%ROWTYPE;
  v_enable public.campaign_activation_transitions%ROWTYPE;
  v_rollback public.campaign_activation_transitions%ROWTYPE;
  v_canary public.evidence_velocity_campaign_reverse_check_results%ROWTYPE;
  v_final_states jsonb;
  v_canary_check jsonb;
  v_canary_matches integer;
BEGIN
  SELECT * INTO v_session FROM public.campaign_activation_drill_sessions
    WHERE session_token=p_session_token FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'drill session is absent'; END IF;
  IF v_session.finalized_at IS NOT NULL THEN RAISE EXCEPTION 'drill session is already finalized'; END IF;
  IF v_session.opened_at < now()-interval '30 minutes' THEN RAISE EXCEPTION 'drill session expired before receipt'; END IF;
  -- A leaked nonce is insufficient: the writer must still be the exact backend
  -- that opened the session and still own the original active pause. Recovery
  -- rotates the pause identity, so it cannot revive a stranded drill session.
  IF current_setting('campaign.activation_drill_session_token',true) IS DISTINCT FROM v_session.session_token
     OR pg_backend_pid() IS DISTINCT FROM v_session.origin_backend_pid
     OR NOT EXISTS (
       SELECT 1 FROM public.campaign_activation_controller_state
       WHERE singleton AND paused
         AND pause_token=v_session.pause_token
         AND paused_backend_pid=v_session.pause_backend_pid
         AND paused_backend_pid=pg_backend_pid()
     ) THEN
    RAISE EXCEPTION 'drill receipt writer is not bound to its originating active pause session';
  END IF;
  IF jsonb_typeof(p_steps) IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'drill steps must be a JSON array'; END IF;

  SELECT * INTO v_enable FROM public.campaign_activation_transitions
    WHERE id=p_enable_transition_id AND id>v_session.transition_floor_id
      AND mode=v_session.drilled_mode AND actor=v_session.actor
      AND NOT previous_enabled AND new_enabled AND transitioned_at>=v_session.opened_at
      AND evidence->>'drill_session_token'=v_session.session_token;
  IF NOT FOUND THEN RAISE EXCEPTION 'drill enable transition is outside its server-owned execution window'; END IF;
  SELECT * INTO v_rollback FROM public.campaign_activation_transitions
    WHERE id=p_rollback_transition_id AND id>v_session.transition_floor_id
      AND mode=v_session.drilled_mode AND actor=v_session.actor
      AND previous_enabled AND NOT new_enabled AND rolled_back_from=v_enable.id
      AND transitioned_at>=v_enable.transitioned_at
      AND evidence->>'drill_session_token'=v_session.session_token;
  IF NOT FOUND THEN RAISE EXCEPTION 'drill rollback transition is outside its server-owned execution window'; END IF;

  SELECT jsonb_agg(jsonb_build_object('mode',mode,'enabled',enabled) ORDER BY stage)
    INTO v_final_states FROM public.campaign_activation_modes;
  IF v_final_states IS DISTINCT FROM v_session.baseline_states THEN
    RAISE EXCEPTION 'drill did not restore its server-captured baseline';
  END IF;

  -- The independent canary must have run while the authority was actually
  -- enabled: receipts from before enable or after rollback prove neither state.
  SELECT * INTO v_canary FROM public.evidence_velocity_campaign_reverse_check_results
    WHERE id=p_canary_receipt_id AND status='healthy'
      AND run_at>=v_enable.transitioned_at
      AND run_at<=v_rollback.transitioned_at;
  IF NOT FOUND THEN RAISE EXCEPTION 'drill canary is absent, unhealthy, or outside the enable-to-rollback transition interval'; END IF;
  IF v_canary.payload->>'activation_drill_session_token' IS DISTINCT FROM v_session.session_token THEN
    RAISE EXCEPTION 'drill canary is not the independently acknowledged request for this session';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.campaign_activation_drill_canary_requests r
    WHERE r.session_token=v_session.session_token AND r.enable_transition_id=v_enable.id
      AND v_canary.run_at >= r.requested_at AND v_canary.run_at <= r.expires_at
  ) THEN RAISE EXCEPTION 'drill canary was not recorded within its durable request acceptance window'; END IF;
  SELECT count(*), (jsonb_agg(check_row)->0) INTO v_canary_matches,v_canary_check
    FROM jsonb_array_elements(v_canary.checks) check_row
    WHERE check_row->>'id'='canary_expected_commit_and_canary_first_verified';
  IF v_canary_matches<>1 OR v_canary_check->'ok' IS DISTINCT FROM 'true'::jsonb
     OR v_canary_check->'blocking' IS DISTINCT FROM 'true'::jsonb
     OR v_canary_check->'evidence'->>'result' IS DISTINCT FROM 'pass'
     OR NULLIF(btrim(v_canary_check->'evidence'->>'feature_name'),'') IS NULL
     OR COALESCE(v_canary_check->'evidence'->>'expected_commit','') !~ '^[0-9a-f]{7,64}$'
     OR NULLIF(btrim(v_canary_check->'evidence'->>'affected_path'),'') IS NULL
     OR jsonb_typeof(v_canary_check->'evidence'->'checks') IS DISTINCT FROM 'array'
     OR jsonb_array_length(v_canary_check->'evidence'->'checks')=0
     OR EXISTS (SELECT 1 FROM jsonb_array_elements(v_canary_check->'evidence'->'checks') subcheck WHERE subcheck->'ok' IS DISTINCT FROM 'true'::jsonb)
     OR jsonb_typeof(v_canary_check->'evidence'->'reasons') IS DISTINCT FROM 'array'
     OR jsonb_array_length(v_canary_check->'evidence'->'reasons')<>0 THEN
    RAISE EXCEPTION 'drill canary execution is not proven';
  END IF;

  IF (SELECT count(*) FROM jsonb_array_elements(p_steps)) <> 6
     OR (SELECT count(DISTINCT step->>'id') FROM jsonb_array_elements(p_steps) step) <> 6
     OR EXISTS (
       SELECT 1 FROM jsonb_array_elements(p_steps) step
       WHERE step->>'id' NOT IN (
         'observe_only_baseline','bounded_write_armed','bounded_write_authority_granted',
         'canary_blast_radius_verified','rolled_back_to_baseline','bounded_write_authority_revoked'
       ) OR step->>'ok' IS DISTINCT FROM 'true'
         OR jsonb_typeof(step->'evidence') IS DISTINCT FROM 'object' OR step->'evidence'='{}'::jsonb
     ) THEN RAISE EXCEPTION 'passed drill requires six unique successful evidence-bearing steps'; END IF;

  UPDATE public.campaign_activation_drill_sessions SET finalized_at=now() WHERE session_token=v_session.session_token;
  RETURN QUERY INSERT INTO public.campaign_activation_drill_runs(
    started_at,finished_at,actor,git_head,drilled_mode,drilled_stage,outcome,baseline_states,final_states,steps,
    enable_transition_id,rollback_transition_id,canary_evidence,failure_reason
  ) VALUES (
    v_session.opened_at,now(),v_session.actor,NULL,v_session.drilled_mode,v_session.drilled_stage,'passed',
    v_session.baseline_states,v_final_states,p_steps,v_enable.id,v_rollback.id,
    jsonb_build_object('id',v_canary.id,'run_at',v_canary.run_at,'status',v_canary.status,'checks',v_canary.checks),NULL
  ) RETURNING *;
END $$;

CREATE OR REPLACE FUNCTION record_campaign_activation_drill_failure(
  p_session_token text,p_steps jsonb,p_enable_transition_id bigint,p_rollback_transition_id bigint,p_failure_reason text
) RETURNS SETOF public.campaign_activation_drill_runs
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE v_session public.campaign_activation_drill_sessions%ROWTYPE; v_final_states jsonb;
BEGIN
  IF NULLIF(btrim(p_failure_reason),'') IS NULL OR jsonb_typeof(p_steps) IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'failed drill receipt requires a non-blank reason and JSON step array';
  END IF;
  SELECT * INTO v_session FROM public.campaign_activation_drill_sessions WHERE session_token=p_session_token FOR UPDATE;
  IF NOT FOUND OR v_session.finalized_at IS NOT NULL
     OR current_setting('campaign.activation_drill_session_token',true) IS DISTINCT FROM v_session.session_token
     OR pg_backend_pid() IS DISTINCT FROM v_session.origin_backend_pid
     OR NOT EXISTS (SELECT 1 FROM public.campaign_activation_controller_state WHERE singleton AND paused
       AND pause_token=v_session.pause_token AND paused_backend_pid=v_session.pause_backend_pid AND paused_backend_pid=pg_backend_pid()) THEN
    RAISE EXCEPTION 'failed drill receipt writer is not bound to its originating active pause session';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM public.campaign_activation_transitions WHERE id=p_enable_transition_id
      AND mode=v_session.drilled_mode AND actor=v_session.actor AND NOT previous_enabled AND new_enabled
      AND evidence->>'drill_session_token'=v_session.session_token)
     OR NOT EXISTS (SELECT 1 FROM public.campaign_activation_transitions WHERE id=p_rollback_transition_id
      AND previous_enabled AND NOT new_enabled AND rolled_back_from=p_enable_transition_id
      AND evidence->>'drill_session_token'=v_session.session_token) THEN
    RAISE EXCEPTION 'failed drill receipt transitions are not bound to this session';
  END IF;
  SELECT jsonb_agg(jsonb_build_object('mode',mode,'enabled',enabled) ORDER BY stage) INTO v_final_states FROM public.campaign_activation_modes;
  IF v_final_states IS DISTINCT FROM v_session.baseline_states THEN RAISE EXCEPTION 'failed drill receipt cannot claim a restored baseline'; END IF;
  UPDATE public.campaign_activation_drill_sessions SET finalized_at=now() WHERE session_token=v_session.session_token;
  RETURN QUERY INSERT INTO public.campaign_activation_drill_runs(
    started_at,finished_at,actor,git_head,drilled_mode,drilled_stage,outcome,baseline_states,final_states,steps,
    enable_transition_id,rollback_transition_id,canary_evidence,failure_reason
  ) VALUES (v_session.opened_at,now(),v_session.actor,NULL,v_session.drilled_mode,v_session.drilled_stage,'failed',
    v_session.baseline_states,v_final_states,p_steps,p_enable_transition_id,p_rollback_transition_id,NULL,p_failure_reason)
  RETURNING *;
END $$;

REVOKE ALL ON TABLE campaign_activation_drill_runs,campaign_activation_drill_sessions,campaign_activation_drill_canary_requests,campaign_activation_controller_state,campaign_activation_controller_runs FROM PUBLIC;
-- Canary receipts are independent evidence. The regular application role must not be
-- able to manufacture a fresh healthy receipt that its own drill can immediately cite.
REVOKE ALL PRIVILEGES ON TABLE evidence_velocity_campaign_reverse_check_results FROM PUBLIC;
REVOKE ALL ON SEQUENCE campaign_activation_drill_runs_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION pause_campaign_activation_controller(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION recover_abandoned_campaign_activation_pause(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION resume_campaign_activation_controller(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION acquire_campaign_activation_controller_run(text,text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION bind_campaign_activation_controller_run(text,bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION release_campaign_activation_controller_run(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION begin_campaign_activation_drill(text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_campaign_activation_drill_canary(text,bigint,integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION record_campaign_activation_drill_run(text,jsonb,bigint,bigint,bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION record_campaign_activation_drill_failure(text,jsonb,bigint,bigint,text) FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    REVOKE ALL ON TABLE campaign_activation_drill_runs,campaign_activation_drill_sessions,campaign_activation_drill_canary_requests,campaign_activation_controller_state,campaign_activation_controller_runs FROM ralph;
    REVOKE ALL PRIVILEGES ON TABLE evidence_velocity_campaign_reverse_check_results FROM ralph;
    GRANT SELECT ON TABLE evidence_velocity_campaign_reverse_check_results TO ralph;
    REVOKE ALL ON SEQUENCE campaign_activation_drill_runs_id_seq FROM ralph;
    REVOKE ALL ON FUNCTION pause_campaign_activation_controller(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION recover_abandoned_campaign_activation_pause(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION resume_campaign_activation_controller(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION acquire_campaign_activation_controller_run(text,text,text) FROM ralph;
    REVOKE ALL ON FUNCTION bind_campaign_activation_controller_run(text,bigint) FROM ralph;
    REVOKE ALL ON FUNCTION release_campaign_activation_controller_run(text) FROM ralph;
    REVOKE ALL ON FUNCTION begin_campaign_activation_drill(text,text) FROM ralph;
    REVOKE ALL ON FUNCTION request_campaign_activation_drill_canary(text,bigint,integer) FROM ralph;
    REVOKE ALL ON FUNCTION record_campaign_activation_drill_run(text,jsonb,bigint,bigint,bigint) FROM ralph;
    REVOKE ALL ON FUNCTION record_campaign_activation_drill_failure(text,jsonb,bigint,bigint,text) FROM ralph;
    GRANT SELECT ON TABLE campaign_activation_drill_runs,campaign_activation_drill_canary_requests TO ralph;
    GRANT EXECUTE ON FUNCTION pause_campaign_activation_controller(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION recover_abandoned_campaign_activation_pause(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION resume_campaign_activation_controller(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION acquire_campaign_activation_controller_run(text,text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION bind_campaign_activation_controller_run(text,bigint) TO ralph;
    GRANT EXECUTE ON FUNCTION release_campaign_activation_controller_run(text) TO ralph;
    GRANT EXECUTE ON FUNCTION begin_campaign_activation_drill(text,text) TO ralph;
    GRANT EXECUTE ON FUNCTION request_campaign_activation_drill_canary(text,bigint,integer) TO ralph;
    GRANT EXECUTE ON FUNCTION record_campaign_activation_drill_run(text,jsonb,bigint,bigint,bigint) TO ralph;
    GRANT EXECUTE ON FUNCTION record_campaign_activation_drill_failure(text,jsonb,bigint,bigint,text) TO ralph;
  END IF;
END;
$$;

-- The drill migration repeats the reverse-receipt postcondition because it is
-- itself a privileged grant surface. Direct REVOKEs cannot remove parent-role
-- capabilities, and explicit table ids do not make INSERT harmless.
DO $receipt_runtime_postcondition$
DECLARE v_ralph oid;
BEGIN
  SELECT oid INTO v_ralph FROM pg_catalog.pg_roles WHERE rolname='ralph';
  IF v_ralph IS NULL THEN RAISE EXCEPTION 'runtime role ralph is absent for reverse-receipt postcondition'; END IF;
  IF EXISTS (
    SELECT 1 FROM unnest(ARRAY['INSERT','UPDATE','DELETE','TRUNCATE']) AS p(privilege_type)
    WHERE has_table_privilege(v_ralph, 'public.evidence_velocity_campaign_reverse_check_results'::regclass, p.privilege_type)
  ) OR EXISTS (
    SELECT 1 FROM unnest(ARRAY['USAGE','SELECT','UPDATE']) AS p(privilege_type)
    WHERE has_sequence_privilege(v_ralph, 'public.evidence_velocity_campaign_reverse_check_results_id_seq'::regclass, p.privilege_type)
  ) THEN
    RAISE EXCEPTION 'runtime role ralph retains effective reverse-receipt mutation capability after drill migration grants';
  END IF;
END
$receipt_runtime_postcondition$;

-- Tables own triggers in PostgreSQL; trigger-function ownership and exact target
-- binding provide deterministic proof for triggers, while every security-definer
-- function must be owned by the explicit migration owner.
DO $ownership$
DECLARE v_owner oid;
BEGIN
  SELECT oid INTO v_owner FROM pg_catalog.pg_roles WHERE rolname=current_setting('campaign.expected_owner', true);
  IF v_owner IS NULL THEN RAISE EXCEPTION 'expected migration owner is unavailable for drill ownership proof'; END IF;
  IF EXISTS (
    SELECT 1 FROM pg_catalog.pg_class
    WHERE oid IN (
      'public.evidence_velocity_campaign_reverse_check_results'::regclass,
      'public.campaign_activation_modes'::regclass,
      'public.campaign_activation_transitions'::regclass,
      'public.campaign_activation_drill_runs'::regclass,
      'public.campaign_activation_drill_sessions'::regclass,
      'public.campaign_activation_drill_canary_requests'::regclass,
      'public.campaign_activation_controller_state'::regclass,
      'public.campaign_activation_controller_runs'::regclass,
      'public.evidence_velocity_applied_actions'::regclass
    ) AND relowner IS DISTINCT FROM v_owner
  ) THEN RAISE EXCEPTION 'campaign activation critical table ownership proof failed'; END IF;
  IF EXISTS (
    SELECT 1 FROM (VALUES
      ('trg_campaign_activation_drill_runs_immutable','public.campaign_activation_drill_runs'::regclass,'public.campaign_activation_drill_runs_immutable()'::regprocedure),
      ('trg_campaign_activation_transition_pause_guard','public.campaign_activation_transitions'::regclass,'public.campaign_activation_transition_pause_guard()'::regprocedure),
      ('trg_campaign_activation_applied_action_lease_guard','public.evidence_velocity_applied_actions'::regclass,'public.campaign_activation_applied_action_lease_guard()'::regprocedure)
    ) AS expected(tgname,tgrelid,tgfoid)
    LEFT JOIN pg_catalog.pg_trigger AS t ON t.tgname=expected.tgname AND t.tgrelid=expected.tgrelid
    LEFT JOIN pg_catalog.pg_proc AS p ON p.oid=expected.tgfoid
    WHERE t.oid IS NULL OR t.tgfoid IS DISTINCT FROM expected.tgfoid OR p.proowner IS DISTINCT FROM v_owner
  ) THEN RAISE EXCEPTION 'campaign activation trigger ownership proof failed'; END IF;
  -- Immutable append-only receipts do not need elevated execution; their table
  -- trigger binds them to the migration owner while they remain SECURITY INVOKER.
  IF NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_proc
    WHERE oid='public.campaign_activation_drill_runs_immutable()'::regprocedure
      AND proowner=v_owner AND NOT prosecdef
  ) THEN RAISE EXCEPTION 'campaign activation drill immutability trigger function ownership proof failed'; END IF;
  IF EXISTS (
    SELECT 1 FROM (VALUES
      ('pause_campaign_activation_controller(text,text)'::regprocedure),
      ('recover_abandoned_campaign_activation_pause(text,text)'::regprocedure),
      ('resume_campaign_activation_controller(text,text)'::regprocedure),
      ('acquire_campaign_activation_controller_run(text,text,text)'::regprocedure),
      ('bind_campaign_activation_controller_run(text,bigint)'::regprocedure),
      ('release_campaign_activation_controller_run(text)'::regprocedure),
      ('begin_campaign_activation_drill(text,text)'::regprocedure),
      ('request_campaign_activation_drill_canary(text,bigint,integer)'::regprocedure),
      ('record_campaign_activation_drill_run(text,jsonb,bigint,bigint,bigint)'::regprocedure),
      ('record_campaign_activation_drill_failure(text,jsonb,bigint,bigint,text)'::regprocedure),
      ('campaign_activation_transition_pause_guard()'::regprocedure),
      ('campaign_activation_applied_action_lease_guard()'::regprocedure)
    ) AS expected(procedure_oid)
    JOIN pg_catalog.pg_proc AS p ON p.oid=expected.procedure_oid
    WHERE p.proowner IS DISTINCT FROM v_owner OR NOT p.prosecdef
  ) THEN RAISE EXCEPTION 'campaign activation SECURITY DEFINER ownership proof failed'; END IF;
END
$ownership$;

COMMIT;
