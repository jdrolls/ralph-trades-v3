--
-- PostgreSQL database dump
--

\restrict iy4hU27AhLR9Vg7qAgVuKoIww4c2kbf5H18btqfjfYrMf9hvtCNQPCQRmPR46Nn

-- Dumped from database version 16.14 (Ubuntu 16.14-1.pgdg26.04+1)
-- Dumped by pg_dump version 17.10 (Debian 17.10-0+deb13u1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: pgcrypto; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;


--
-- Name: EXTENSION pgcrypto; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION pgcrypto IS 'cryptographic functions';


--
-- Name: apply_canary_feature_transition(text, text, text, text, text, text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.apply_canary_feature_transition(p_feature_name text, p_target_commit text, p_from_phase text, p_to_phase text, p_bundle_hash text, p_slo_event_hash text, p_actor text) RETURNS TABLE(feature_name text, phase text, target_commit text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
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
$_$;


--
-- Name: apply_evidence_velocity_release(bigint, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.apply_evidence_velocity_release(p_plan_id bigint, p_action_key text) RETURNS TABLE(applied boolean, detail text)
    LANGUAGE plpgsql
    AS $$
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
END $$;


--
-- Name: apply_evidence_velocity_replacement(bigint, text, uuid, text, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.apply_evidence_velocity_replacement(p_plan_id bigint, p_action_key text, p_candidate_winner uuid, p_target_id text, p_sim_account_id integer) RETURNS TABLE(applied boolean, detail text)
    LANGUAGE plpgsql
    AS $$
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
END $$;


--
-- Name: assert_evidence_velocity_action_bound(bigint, text, text, text, integer, uuid, text, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_action_bound(p_plan_id bigint, p_action_key text, p_disposition text, p_classification text, p_live_strategy_id integer, p_winner_id uuid, p_fingerprint text, p_payload jsonb) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE plan_body jsonb; body_action jsonb; matches integer;
BEGIN
  SELECT body INTO plan_body FROM evidence_velocity_plans WHERE id=p_plan_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'evidence velocity action parent plan does not exist'; END IF;
  PERFORM assert_evidence_velocity_plan_body_valid(plan_body);
  SELECT count(*) INTO matches FROM jsonb_array_elements(plan_body->'actions') action(value)
   WHERE action.value->>'key'=p_action_key;
  IF matches <> 1 THEN
    RAISE EXCEPTION 'evidence velocity action key % must match exactly one immutable plan body action', p_action_key;
  END IF;
  SELECT action.value INTO body_action FROM jsonb_array_elements(plan_body->'actions') action(value)
   WHERE action.value->>'key'=p_action_key;
  PERFORM assert_evidence_velocity_action_object(p_payload);
  IF p_payload IS DISTINCT FROM body_action
     OR p_disposition IS DISTINCT FROM body_action->>'disposition'
     OR p_classification IS DISTINCT FROM body_action->>'classification'
     OR p_live_strategy_id IS DISTINCT FROM (body_action->>'live_strategy_id')::integer
     OR p_winner_id IS DISTINCT FROM (body_action->>'winner_id')::uuid
     OR p_fingerprint IS DISTINCT FROM (CASE WHEN jsonb_typeof(body_action->'fingerprint')='null' THEN NULL ELSE body_action->>'fingerprint' END) THEN
    RAISE EXCEPTION 'evidence velocity action must exactly bind relational columns and payload to its immutable plan body action';
  END IF;
END $$;


--
-- Name: assert_evidence_velocity_action_object(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_action_object(p_action jsonb) RETURNS void
    LANGUAGE plpgsql IMMUTABLE
    AS $$
BEGIN
  IF jsonb_typeof(p_action) IS DISTINCT FROM 'object'
     OR jsonb_typeof(p_action->'key') IS DISTINCT FROM 'string' OR NULLIF(p_action->>'key','') IS NULL
     OR jsonb_typeof(p_action->'disposition') IS DISTINCT FROM 'string'
     OR p_action->>'disposition' NOT IN ('keep','repair','replace_candidate','release_certified','blocked')
     OR jsonb_typeof(p_action->'classification') IS DISTINCT FROM 'string'
     OR p_action->>'classification' NOT IN ('no_counterfactual_signal','signal_not_emitted','expected_gate_block',
       'order_not_sent','broker_not_filled','fill_not_reconciled','fidelity_failed','healthy_accruing','certified','blocked_data','unknown_degraded')
     OR jsonb_typeof(p_action->'live_strategy_id') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_action->'winner_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_action->'reason') IS DISTINCT FROM 'string' OR NULLIF(p_action->>'reason','') IS NULL
     OR jsonb_typeof(p_action->'fingerprint') NOT IN ('null','string')
     OR (jsonb_typeof(p_action->'fingerprint')='string' AND NULLIF(p_action->>'fingerprint','') IS NULL)
     OR jsonb_typeof(p_action->'projected_days') NOT IN ('null','number') THEN
    RAISE EXCEPTION 'evidence velocity action must be a complete canonical action object';
  END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_object_keys(p_action) key
    WHERE key NOT IN ('key','disposition','classification','live_strategy_id','winner_id','fingerprint','reason','projected_days',
      'candidate_winner_id','target_id','sim_account_id','firm','defect_signature')
  ) OR (p_action ? 'defect_signature' AND (p_action->>'disposition' <> 'replace_candidate'
      OR jsonb_typeof(p_action->'defect_signature') IS DISTINCT FROM 'string' OR NULLIF(p_action->>'defect_signature','') IS NULL)) THEN
    RAISE EXCEPTION 'evidence velocity action contains an unknown or invalid optional field';
  END IF;
  BEGIN
    PERFORM (p_action->>'winner_id')::uuid;
    IF (p_action->>'live_strategy_id')::numeric <> trunc((p_action->>'live_strategy_id')::numeric) THEN
      RAISE EXCEPTION 'evidence velocity action live_strategy_id must be an integer';
    END IF;
    PERFORM (p_action->>'live_strategy_id')::integer;
  EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
    RAISE EXCEPTION 'evidence velocity action winner_id and live_strategy_id must be UUID and integer values';
  END;
  IF p_action->>'disposition'='release_certified' AND p_action->>'classification' <> 'certified' THEN
    RAISE EXCEPTION 'evidence velocity release_certified action must classify certified';
  END IF;
  IF p_action->>'disposition'='replace_candidate' THEN
    IF jsonb_typeof(p_action->'candidate_winner_id') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_action->'target_id') IS DISTINCT FROM 'string' OR NULLIF(p_action->>'target_id','') IS NULL
       OR jsonb_typeof(p_action->'sim_account_id') IS DISTINCT FROM 'number'
       OR jsonb_typeof(p_action->'firm') IS DISTINCT FROM 'string' OR NULLIF(p_action->>'firm','') IS NULL THEN
      RAISE EXCEPTION 'evidence velocity replacement action requires candidate_winner_id, target_id, sim_account_id, and firm';
    END IF;
    BEGIN
      PERFORM (p_action->>'candidate_winner_id')::uuid;
      IF (p_action->>'sim_account_id')::numeric <> trunc((p_action->>'sim_account_id')::numeric) THEN
        RAISE EXCEPTION 'evidence velocity replacement sim_account_id must be an integer';
      END IF;
      PERFORM (p_action->>'sim_account_id')::integer;
    EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
      RAISE EXCEPTION 'evidence velocity replacement candidate_winner_id and sim_account_id must be UUID and integer values';
    END;
  END IF;
END $$;


--
-- Name: assert_evidence_velocity_audit(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_audit() RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE r record;
BEGIN
  SELECT * INTO r FROM audit_evidence_velocity_allocator();
  IF r.duplicate_bench_winners+r.bench_multi_occupancy+r.duplicate_live_winners+r.live_multi_occupancy+r.bench_without_live+r.live_without_bench+r.ledger_divergence <> 0 THEN
    RAISE EXCEPTION '#1099 invariant failure: %', row_to_json(r);
  END IF;
END $$;


--
-- Name: assert_evidence_velocity_clean_baseline(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_clean_baseline() RETURNS void
    LANGUAGE plpgsql
    AS $$
BEGIN
  PERFORM assert_evidence_velocity_audit();
END $$;


--
-- Name: assert_evidence_velocity_persisted_evidence(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_persisted_evidence() RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
  plan_row record;
  action_row record;
  freshness_row record;
  target jsonb;
  lane_body jsonb;
  target_blocker_body jsonb;
  expected_count integer;
  expected_classification text;
  producer_name text;
  expected_is_fresh boolean;
BEGIN
  FOR plan_row IN SELECT id, plan_hash, body FROM evidence_velocity_plans ORDER BY id LOOP
    BEGIN
      PERFORM assert_evidence_velocity_plan_body_valid(plan_row.body);
    EXCEPTION WHEN others THEN
      RAISE EXCEPTION '#1099 refused: legacy evidence_velocity_plans id % (plan_hash %) has invalid body: %',
        plan_row.id, plan_row.plan_hash, SQLERRM;
    END;

    SELECT count(*) INTO expected_count
      FROM evidence_velocity_producer_freshness WHERE plan_id=plan_row.id;
    IF expected_count <> 3 THEN
      RAISE EXCEPTION '#1099 refused: legacy plan id % has % producer freshness rows; expected exactly catalog, archetype_verifier, seat_evidence',
        plan_row.id, expected_count;
    END IF;
    FOREACH producer_name IN ARRAY ARRAY['catalog','archetype_verifier','seat_evidence'] LOOP
      SELECT * INTO freshness_row FROM evidence_velocity_producer_freshness
       WHERE plan_id=plan_row.id AND producer=producer_name;
      IF NOT FOUND THEN
        RAISE EXCEPTION '#1099 refused: legacy plan id % is missing producer freshness row for %', plan_row.id, producer_name;
      END IF;
      expected_is_fresh := NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(plan_row.body->'freshness'->'blockers') blocker_name
         WHERE blocker_name=producer_name || '_stale'
      );
      IF freshness_row.is_fresh IS DISTINCT FROM expected_is_fresh THEN
        RAISE EXCEPTION '#1099 refused: legacy plan id % producer % is_fresh disagrees with plan freshness blockers',
          plan_row.id, producer_name;
      END IF;
      IF freshness_row.blockers IS DISTINCT FROM plan_row.body->'freshness'->'blockers' THEN
        RAISE EXCEPTION '#1099 refused: legacy plan id % producer % blockers disagree with plan freshness blockers',
          plan_row.id, producer_name;
      END IF;
    END LOOP;

    SELECT jsonb_array_length(plan_row.body->'target_allocations') * 4 INTO expected_count;
    IF (SELECT count(*) FROM evidence_velocity_target_allocations WHERE plan_id=plan_row.id) <> expected_count THEN
      RAISE EXCEPTION '#1099 refused: legacy plan id % has target allocation child count that does not match four lanes per target', plan_row.id;
    END IF;
    FOR target IN SELECT value FROM jsonb_array_elements(plan_row.body->'target_allocations') LOOP
      FOR lane_body IN SELECT value FROM jsonb_array_elements(target->'lanes') LOOP
        IF NOT EXISTS (
          SELECT 1 FROM evidence_velocity_target_allocations child
           WHERE child.plan_id=plan_row.id
             AND child.target_id=target->>'target_id'
             AND child.archetype_key=target->>'archetype_key'
             AND child.execution_fingerprint=target->>'fingerprint'
             AND child.priority IS NOT DISTINCT FROM (target->>'priority')::numeric
             AND child.lane=(lane_body->>'lane')::smallint
             AND child.winner_id IS NOT DISTINCT FROM NULLIF(lane_body->>'winner_id','')::uuid
             AND child.sim_account_id IS NOT DISTINCT FROM NULLIF(lane_body->>'sim_account_id','')::integer
             AND child.blocker IS NOT DISTINCT FROM NULLIF(lane_body->>'blocker','')
             AND child.reason IS NOT DISTINCT FROM lane_body->>'reason'
        ) THEN
          RAISE EXCEPTION '#1099 refused: legacy plan id % target allocation child disagrees with immutable plan body', plan_row.id;
        END IF;
      END LOOP;
    END LOOP;

    SELECT COALESCE(sum(jsonb_array_length(value->'blockers')),0)::integer INTO expected_count
      FROM jsonb_array_elements(plan_row.body->'target_allocations');
    IF (SELECT count(*) FROM evidence_velocity_target_blockers WHERE plan_id=plan_row.id) <> expected_count THEN
      RAISE EXCEPTION '#1099 refused: legacy plan id % target blocker child count disagrees with immutable plan body', plan_row.id;
    END IF;
    FOR target IN SELECT value FROM jsonb_array_elements(plan_row.body->'target_allocations') LOOP
      FOR target_blocker_body IN SELECT value FROM jsonb_array_elements(target->'blockers') LOOP
        IF NOT EXISTS (
          SELECT 1 FROM evidence_velocity_target_blockers child
           WHERE child.plan_id=plan_row.id
             AND child.target_id=target->>'target_id'
             AND child.blocker=target_blocker_body#>>'{}'
        ) THEN
          RAISE EXCEPTION '#1099 refused: legacy plan id % target blocker child disagrees with immutable plan body', plan_row.id;
        END IF;
      END LOOP;
    END LOOP;
    BEGIN
      PERFORM assert_evidence_velocity_plan_actions_bound(plan_row.id);
    EXCEPTION WHEN others THEN
      RAISE EXCEPTION '#1099 refused: legacy plan id % action evidence disagrees with immutable plan body: %',
        plan_row.id, SQLERRM;
    END;
  END LOOP;
END $$;


--
-- Name: assert_evidence_velocity_plan_actions_bound(bigint); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_plan_actions_bound(p_plan_id bigint) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
  plan_body jsonb;
  body_action jsonb;
  action_row record;
  expected_count integer;
  actual_count integer;
  memo text;
  memo_key text;
BEGIN
  -- #1291 txn-scoped memo: deferred constraint triggers queue one invocation per
  -- row; the complete final state exists at commit, so after one full validation
  -- of this plan in this transaction the remaining invocations are redundant.
  memo_key := '|' || p_plan_id::text || '|';
  memo := current_setting('ralph.ev_bound_validated_plans', true);
  IF memo IS NOT NULL AND position(memo_key in memo) > 0 THEN
    RETURN;
  END IF;

  SELECT body INTO plan_body FROM evidence_velocity_plans WHERE id = p_plan_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'evidence velocity action parent plan does not exist';
  END IF;
  PERFORM assert_evidence_velocity_plan_body_valid(plan_body);
  expected_count := jsonb_array_length(plan_body->'actions');
  SELECT count(*) INTO actual_count FROM evidence_velocity_actions WHERE plan_id = p_plan_id;
  IF actual_count <> expected_count THEN
    RAISE EXCEPTION 'evidence velocity plan id % has % relational actions; immutable body requires %',
      p_plan_id, actual_count, expected_count;
  END IF;
  FOR body_action IN SELECT value FROM jsonb_array_elements(plan_body->'actions') LOOP
    SELECT * INTO action_row FROM evidence_velocity_actions
     WHERE plan_id = p_plan_id AND action_key = body_action->>'key';
    IF NOT FOUND THEN
      RAISE EXCEPTION 'evidence velocity plan id % is missing relational action %',
        p_plan_id, body_action->>'key';
    END IF;
    PERFORM assert_evidence_velocity_action_bound(
      action_row.plan_id, action_row.action_key, action_row.disposition,
      action_row.classification, action_row.live_strategy_id, action_row.winner_id,
      action_row.fingerprint, action_row.payload);
  END LOOP;

  -- Mark AFTER the full validation succeeded; is_local=true scopes to this txn.
  PERFORM set_config('ralph.ev_bound_validated_plans',
    COALESCE(memo, '') || memo_key, true);
END $$;


--
-- Name: assert_evidence_velocity_plan_body_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.assert_evidence_velocity_plan_body_valid(p_body jsonb) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE a jsonb; l jsonb; lane_count integer; distinct_lane_count integer;
BEGIN
  -- NULL-safe comparisons make malformed JSONB fail closed. In particular, a
  -- pre-stringified Postgres.js parameter is JSONB type string, not object.
  IF jsonb_typeof(p_body) IS DISTINCT FROM 'object'
     OR p_body->>'schema_version' IS DISTINCT FROM 'evidence-velocity-plan/v2'
     OR jsonb_typeof(p_body->'freshness') IS DISTINCT FROM 'object'
     OR jsonb_typeof(p_body->'target_allocations') IS DISTINCT FROM 'array'
     OR jsonb_typeof(p_body->'actions') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'evidence velocity plan body must be an evidence-velocity-plan/v2 object with freshness, target_allocations, and actions arrays';
  END IF;
  -- Freshness is an apply gate, so its complete producer contract is checked
  -- before persisting any derived child rows. Do not let missing/null values
  -- collapse to an all-fresh blocker list.
  IF jsonb_typeof(p_body->'freshness'->'fresh') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_body->'freshness'->'blockers') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'evidence velocity plan freshness requires boolean fresh and blockers array';
  END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_body->'freshness'->'blockers') blocker(value)
    WHERE jsonb_typeof(blocker.value) IS DISTINCT FROM 'string'
       OR blocker.value #>> '{}' NOT IN ('catalog_stale','archetype_verifier_stale','seat_evidence_stale')
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan freshness blockers must name known stale producers';
  END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(p_body->'freshness'->'blockers') blocker(value)
    GROUP BY blocker.value HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan freshness blockers must be unique';
  END IF;
  IF (p_body->'freshness'->>'fresh')::boolean IS DISTINCT FROM
       (jsonb_array_length(p_body->'freshness'->'blockers') = 0) THEN
    RAISE EXCEPTION 'evidence velocity plan freshness fresh must match whether blockers are empty';
  END IF;
  -- Actions are part of the immutable plan, not advisory execution metadata.
  -- Validate the full canonical contract here so duplicate keys and malformed
  -- entries fail before this plan can create any derived child evidence.
  FOR a IN SELECT value FROM jsonb_array_elements(p_body->'actions') LOOP
    PERFORM assert_evidence_velocity_action_object(a);
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_body->'actions') action(value)
    GROUP BY action.value->>'key' HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan actions require unique keys';
  END IF;
  -- Validate every allocation before creating any trigger-expanded child row.
  -- A malformed target must never leave a partial evidence trail, even inside
  -- a caller transaction that later catches the error.
  FOR a IN SELECT value FROM jsonb_array_elements(p_body->'target_allocations') LOOP
    IF jsonb_typeof(a) IS DISTINCT FROM 'object'
       OR jsonb_typeof(a->'target_id') IS DISTINCT FROM 'string' OR NULLIF(a->>'target_id','') IS NULL
       OR jsonb_typeof(a->'archetype_key') IS DISTINCT FROM 'string' OR NULLIF(a->>'archetype_key','') IS NULL
       OR jsonb_typeof(a->'fingerprint') IS DISTINCT FROM 'string' OR NULLIF(a->>'fingerprint','') IS NULL
       OR jsonb_typeof(a->'priority') IS DISTINCT FROM 'number'
       OR jsonb_typeof(a->'blockers') IS DISTINCT FROM 'array'
       OR jsonb_typeof(a->'lanes') IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation requires object target_id, archetype_key, fingerprint, numeric priority, blockers array, and lanes array';
    END IF;
    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements(a->'blockers') blocker(value)
      WHERE jsonb_typeof(blocker.value) IS DISTINCT FROM 'string'
         OR NULLIF(blocker.value #>> '{}','') IS NULL
         OR blocker.value #>> '{}' NOT IN ('candidate_supply','capacity','research_cap','lane_over_capacity','firm_legality','instrument_legality',
           'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
           'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data')
    ) THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation blockers must be nonempty known strings';
    END IF;
    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements_text(a->'blockers') blocker(value)
      GROUP BY blocker.value HAVING count(*) > 1
    ) THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation blockers must be unique';
    END IF;
    SELECT count(*), count(DISTINCT lane.value->>'lane')
      INTO lane_count, distinct_lane_count
      FROM jsonb_array_elements(a->'lanes') lane(value);
    IF lane_count <> 4 OR distinct_lane_count <> 4 THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation lanes must contain exactly four distinct lanes';
    END IF;
    FOR l IN SELECT value FROM jsonb_array_elements(a->'lanes') LOOP
      IF jsonb_typeof(l) IS DISTINCT FROM 'object'
         OR jsonb_typeof(l->'lane') IS DISTINCT FROM 'number'
         OR l->>'lane' NOT IN ('1','2','3','4')
         OR jsonb_typeof(l->'reason') IS DISTINCT FROM 'string' OR NULLIF(l->>'reason','') IS NULL
         OR (jsonb_typeof(l->'blocker') IS DISTINCT FROM 'null'
             AND (jsonb_typeof(l->'blocker') IS DISTINCT FROM 'string'
                  OR NULLIF(l->>'blocker','') IS NULL
                  OR l->>'blocker' NOT IN ('candidate_supply','capacity','research_cap','lane_over_capacity','firm_legality','instrument_legality',
                    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
                    'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data'))) THEN
        RAISE EXCEPTION 'evidence velocity plan target allocation lane requires object lane 1..4, string reason, and null-or-string blocker';
      END IF;
      IF jsonb_typeof(l->'winner_id') = 'null' AND jsonb_typeof(l->'sim_account_id') = 'null' THEN
        NULL;
      ELSIF jsonb_typeof(l->'winner_id') = 'string'
         AND jsonb_typeof(l->'sim_account_id') IN ('string','number') THEN
        BEGIN
          PERFORM (l->>'winner_id')::uuid;
          IF (l->>'sim_account_id')::numeric <> trunc((l->>'sim_account_id')::numeric) THEN
            RAISE EXCEPTION 'evidence velocity plan target allocation lane sim_account_id must be an integer value';
          END IF;
          PERFORM (l->>'sim_account_id')::integer;
        EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
          RAISE EXCEPTION 'evidence velocity plan target allocation lane winner_id and sim_account_id must be castable uuid and integer values';
        END;
      ELSE
        RAISE EXCEPTION 'evidence velocity plan target allocation lane winner_id and sim_account_id must both be null or both be present';
      END IF;
    END LOOP;
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_body->'target_allocations') target(value)
    GROUP BY target.value->>'target_id' HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan target allocations require unique target_id values';
  END IF;
END $$;


--
-- Name: audit_evidence_velocity_allocator(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_evidence_velocity_allocator() RETURNS TABLE(duplicate_bench_winners bigint, bench_multi_occupancy bigint, duplicate_live_winners bigint, live_multi_occupancy bigint, bench_without_live bigint, live_without_bench bigint, ledger_divergence bigint)
    LANGUAGE plpgsql STABLE
    AS $$
BEGIN
  RETURN QUERY SELECT
    (SELECT count(*) FROM (SELECT winner_id FROM forward_test_bench WHERE status IN ('testing','graduated') GROUP BY winner_id HAVING count(*)>1) q),
    (SELECT count(*) FROM (SELECT sim_account_id FROM forward_test_bench WHERE status IN ('testing','graduated') GROUP BY sim_account_id HAVING count(*)>1) q),
    (SELECT count(*) FROM (SELECT winner_id FROM live_strategies WHERE role='bench' AND is_enabled GROUP BY winner_id HAVING count(*)>1) q),
    (SELECT count(*) FROM (SELECT sim_account_id FROM live_strategies WHERE role='bench' AND is_enabled GROUP BY sim_account_id HAVING count(*)>1) q),
    (SELECT count(*) FROM forward_test_bench b WHERE b.status IN ('testing','graduated') AND NOT EXISTS (SELECT 1 FROM live_strategies ls WHERE ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id AND ls.role='bench' AND ls.is_enabled)),
    (SELECT count(*) FROM live_strategies ls WHERE ls.role='bench' AND ls.is_enabled AND NOT EXISTS (SELECT 1 FROM forward_test_bench b WHERE b.winner_id=ls.winner_id AND b.sim_account_id=ls.sim_account_id AND b.status IN ('testing','graduated'))),
    (SELECT count(*) FROM forward_test_bench b FULL JOIN live_strategies ls ON ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id AND ls.role='bench' AND ls.is_enabled WHERE b.status IN ('testing','graduated') AND (ls.id IS NULL OR b.id IS NULL));
END $$;


--
-- Name: begin_grandfather_verification(integer[], integer, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.begin_grandfather_verification(p_target_ids integer[], p_max_rows integer DEFAULT 10, p_actor text DEFAULT NULL::text) RETURNS TABLE(id integer, started boolean, reason text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    n_targets INTEGER;
    n_open    INTEGER;
    open_ids  TEXT;
    hard_cap  CONSTANT INTEGER := 10;
    eff_cap   INTEGER;
    rec       RECORD;
BEGIN
    IF p_target_ids IS NULL OR cardinality(p_target_ids) = 0 THEN
        RAISE EXCEPTION 'begin_grandfather_verification: refused — target id list is required (no unscoped walk)';
    END IF;

    eff_cap := LEAST(COALESCE(p_max_rows, 10), hard_cap);
    IF eff_cap < 1 THEN
        RAISE EXCEPTION 'begin_grandfather_verification: refused — p_max_rows must be >= 1 (got %)', p_max_rows;
    END IF;

    PERFORM pg_advisory_xact_lock(1163218053);   -- same key as promote_live_strategy (serialize)

    -- gotcha #83: never disable a seat that has an OPEN position.
    SELECT COUNT(*), COALESCE(string_agg(DISTINCT ls.id::text, ',' ORDER BY ls.id::text), '')
      INTO n_open, open_ids
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND ls.execution_status = 'grandfathered'
       AND EXISTS (SELECT 1 FROM live_positions lp
                    WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL);
    IF n_open > 0 THEN
        RAISE EXCEPTION
            'begin_grandfather_verification: refused — % target seat(s) have an OPEN live_positions row (gotcha #83): %',
            n_open, open_ids;
    END IF;

    SELECT COUNT(*) INTO n_targets
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND ls.execution_status = 'grandfathered';
    IF n_targets > eff_cap THEN
        RAISE EXCEPTION 'begin_grandfather_verification: refused — % grandfathered rows in scope exceeds cap of %',
            n_targets, eff_cap;
    END IF;

    FOR rec IN
        SELECT ls.id AS ls_id, ls.execution_status
          FROM live_strategies ls
         WHERE ls.id = ANY(p_target_ids)
         ORDER BY ls.id
    LOOP
        IF rec.execution_status <> 'grandfathered' THEN
            id := rec.ls_id; started := FALSE;
            reason := format('skipped: execution_status=%s (only grandfathered seats are walked)', rec.execution_status);
            RETURN NEXT;
        ELSE
            -- Take offline + onto the verifying path (grandfathered→verifying is a legal
            -- transition; is_enabled=false so the cross-product invariant is not engaged).
            -- (Forge #2) RE-ASSERT the no-open-position guard INSIDE the UPDATE predicate: the
            -- batch-level check above is TOCTOU (a position can open between count and write, and
            -- the advisory lock does not serialize the position-open path). In READ COMMITTED the
            -- predicate re-reads at write time, so a newly-committed open position skips the row
            -- rather than stranding it disabled.
            UPDATE live_strategies
               SET is_enabled = FALSE, execution_status = 'verifying', updated_at = NOW()
             WHERE live_strategies.id = rec.ls_id
               AND live_strategies.execution_status = 'grandfathered'
               AND NOT EXISTS (SELECT 1 FROM live_positions lp
                                WHERE lp.live_strategy_id = live_strategies.id
                                  AND lp.closed_at IS NULL);
            IF FOUND THEN
                id := rec.ls_id; started := TRUE;
                reason := COALESCE('walked to verifying by ' || NULLIF(p_actor, ''), 'walked to verifying');
            ELSE
                id := rec.ls_id; started := FALSE;
                reason := 'skipped: state changed concurrently (no longer grandfathered, or a position opened, at write time)';
            END IF;
            RETURN NEXT;
        END IF;
    END LOOP;

    RETURN;
END;
$$;


--
-- Name: block_disable_live_strategy_with_open_position(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.block_disable_live_strategy_with_open_position() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    open_position_count INTEGER;
BEGIN
    -- Only fire on the transition is_enabled true → false. Re-enabling a
    -- disabled strategy, or any non-disable UPDATE, passes through.
    IF NEW.is_enabled = false AND OLD.is_enabled = true THEN
        SELECT COUNT(*) INTO open_position_count
        FROM live_positions
        WHERE live_strategy_id = NEW.id
          AND closed_at IS NULL;

        IF open_position_count > 0 THEN
            RAISE EXCEPTION 'gotcha_83_violation: cannot disable live_strategies.id=% — % open live_positions row(s) exist (closed_at IS NULL). Close positions first, then disable.',
                NEW.id, open_position_count
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;

    RETURN NEW;
END;
$$;


--
-- Name: block_real_account_on_bench_master(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.block_real_account_on_bench_master() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    sim_role VARCHAR(20);
BEGIN
    SELECT role INTO sim_role FROM sim_accounts WHERE id = NEW.sim_account_id;
    -- Fail-closed: bench masters never appear on prop_farm_accounts,
    -- regardless of status. (Previous version was a denylist — fail-open
    -- on any status outside the hardcoded enumeration. Cato 2026-05-15.)
    IF sim_role = 'bench' THEN
        RAISE EXCEPTION 'Cannot assign bench master (sim_account_id=%) to prop_farm_accounts (status=%); bench seats never reach real-account binding regardless of status',
            NEW.sim_account_id, NEW.status;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: block_role_change_when_linked_to_real_account(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.block_role_change_when_linked_to_real_account() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    real_account_count INTEGER;
BEGIN
    -- Only fire when role is actually changing
    IF NEW.role = OLD.role THEN
        RETURN NEW;
    END IF;

    -- Flipping TO 'bench' while a pa_active/funded prop_farm_accounts row
    -- references this sim_account_id is the laundering case.
    IF NEW.role = 'bench' THEN
        SELECT COUNT(*) INTO real_account_count
        FROM prop_farm_accounts
        WHERE sim_account_id = NEW.id
          AND status IN ('eval','eval_passed','pa_pending','pa_active','funded');

        IF real_account_count > 0 THEN
            RAISE EXCEPTION 'Cannot change sim_accounts.role to bench while % active prop_farm_accounts row(s) reference sim_account_id=% (status IN eval/pa_pending/pa_active/funded)',
                real_account_count, NEW.id;
        END IF;
    END IF;

    -- Flipping AWAY from 'bench' while a TESTING/GRADUATED bench row references
    -- this sim_account_id is the orphaning case — break the FK invariant.
    IF OLD.role = 'bench' THEN
        SELECT COUNT(*) INTO real_account_count
        FROM forward_test_bench
        WHERE sim_account_id = NEW.id
          AND status IN ('testing','graduated');

        IF real_account_count > 0 THEN
            RAISE EXCEPTION 'Cannot change sim_accounts.role away from bench while % active forward_test_bench row(s) reference sim_account_id=% (status IN testing/graduated)',
                real_account_count, NEW.id;
        END IF;
    END IF;

    RETURN NEW;
END;
$$;


--
-- Name: campaign_activation_transitions_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.campaign_activation_transitions_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'campaign activation transitions are append-only';
END;
$$;


--
-- Name: campaign_safe_capacity_measurements_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.campaign_safe_capacity_measurements_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'campaign safe-capacity measurements are append-only';
END
$$;


--
-- Name: canary_rollout_config_stamp_updated_at(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.canary_rollout_config_stamp_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  NEW.updated_at := clock_timestamp();
  RETURN NEW;
END
$$;


--
-- Name: canary_rollout_events_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.canary_rollout_events_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '#1097 canary rollout events are immutable';
END
$$;


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: evidence_velocity_baseline_audits; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_baseline_audits (
    id bigint NOT NULL,
    observed_at timestamp with time zone DEFAULT now() NOT NULL,
    audit_scope text DEFAULT 'install'::text NOT NULL,
    duplicate_bench_winners bigint NOT NULL,
    bench_multi_occupancy bigint NOT NULL,
    duplicate_live_winners bigint NOT NULL,
    live_multi_occupancy bigint NOT NULL,
    bench_without_live bigint NOT NULL,
    live_without_bench bigint NOT NULL,
    ledger_divergence bigint NOT NULL,
    is_clean boolean NOT NULL,
    CONSTRAINT evidence_velocity_baseline_audits_audit_scope_check CHECK ((audit_scope = 'install'::text)),
    CONSTRAINT evidence_velocity_baseline_audits_check CHECK ((is_clean = (((((((duplicate_bench_winners + bench_multi_occupancy) + duplicate_live_winners) + live_multi_occupancy) + bench_without_live) + live_without_bench) + ledger_divergence) = 0)))
);


--
-- Name: capture_evidence_velocity_install_baseline_audit(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.capture_evidence_velocity_install_baseline_audit() RETURNS public.evidence_velocity_baseline_audits
    LANGUAGE plpgsql
    AS $$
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
END $$;


--
-- Name: current_session_grid_version(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.current_session_grid_version() RETURNS integer
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$ SELECT 3 $$;


--
-- Name: demote_inherited_bench_strategy(integer, text, text, text, integer, numeric, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.demote_inherited_bench_strategy(p_id integer, p_target_status text, p_verdict text DEFAULT NULL::text, p_reason text DEFAULT NULL::text, p_t0 integer DEFAULT NULL::integer, p_pnl_gap numeric DEFAULT NULL::numeric, p_actor text DEFAULT NULL::text) RETURNS TABLE(id integer, demoted boolean, reason text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    v_winner      UUID;
    v_open        INTEGER;
    v_full_reason TEXT;
BEGIN
    -- Mandatory scoping — refuse a null seat or unsupported transition target.
    IF p_id IS NULL THEN
        RAISE EXCEPTION 'demote_inherited_bench_strategy: refused — p_id is required';
    END IF;
    IF p_target_status IS NULL OR p_target_status NOT IN ('verifying','quarantined') THEN
        RAISE EXCEPTION 'demote_inherited_bench_strategy: refused — p_target_status must be one of verifying|quarantined (got %)', p_target_status;
    END IF;

    v_full_reason := COALESCE(p_reason, 'inherited bench fidelity divergence')
                     || format('; pnl_gap=%s', COALESCE(p_pnl_gap::TEXT, 'NULL'))
                     || COALESCE(' by ' || NULLIF(p_actor, ''), '');

    -- SAME xact-scoped single-writer lock as executor position opens and the
    -- canonical promote/demote functions. This closes the #83 TOCTOU window.
    PERFORM pg_advisory_xact_lock(1163218053);

    SELECT winner_id INTO v_winner
      FROM live_strategies
     WHERE live_strategies.id = p_id;

    -- #83: never change verification state while this seat has an open position.
    SELECT COUNT(*) INTO v_open
      FROM live_positions lp
     WHERE lp.live_strategy_id = p_id
       AND lp.closed_at IS NULL;

    IF v_open > 0 THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count,
             t2_count, matched_trades, coverage, reason)
        VALUES
            (p_id, v_winner, COALESCE(p_verdict, p_target_status),
             'deferred_open_position', p_t0, NULL, NULL, NULL, NULL,
             format('deferred: %s open position(s) — verification-state change blocked (#83 orphan guard); %s',
                    v_open, v_full_reason));
        id := p_id;
        demoted := FALSE;
        reason := format('deferred: %s open position(s) — demote skipped to avoid orphaning', v_open);
        RETURN NEXT;
        RETURN;
    END IF;

    -- Atomic guarded write: every eligibility condition is re-asserted in this
    -- single UPDATE. execution_verified is the idempotence guard; role stays
    -- bench and is_enabled is intentionally untouched.
    UPDATE live_strategies
       SET execution_status = p_target_status,
           execution_evidence_reset_at = NOW(),
           l3_demoted_at = NOW(),
           l3_demote_reason = v_full_reason,
           updated_at = NOW()
     WHERE live_strategies.id = p_id
       AND live_strategies.role = 'bench'
       AND live_strategies.execution_status = 'execution_verified'
       AND NOT EXISTS (
             SELECT 1
               FROM live_positions lp
              WHERE lp.live_strategy_id = p_id
                AND lp.closed_at IS NULL
           );

    IF FOUND THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count,
             t2_count, matched_trades, coverage, reason)
        VALUES
            (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'demoted',
             p_t0, NULL, NULL, NULL, NULL,
             format('demoted inherited bench seat to %s: %s', p_target_status, v_full_reason));
        id := p_id;
        demoted := TRUE;
        reason := format('demoted to %s', p_target_status);
        RETURN NEXT;
    ELSE
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count,
             t2_count, matched_trades, coverage, reason)
        VALUES
            (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'skipped',
             p_t0, NULL, NULL, NULL, NULL,
             format('skipped: seat not role=bench execution_verified (or open position) at write time; %s',
                    v_full_reason));
        id := p_id;
        demoted := FALSE;
        reason := 'skipped: seat not role=bench execution_verified at write time';
        RETURN NEXT;
    END IF;
    RETURN;
END;
$$;


--
-- Name: demote_live_strategy(integer, text, text, text, integer, integer, integer, integer, numeric, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.demote_live_strategy(p_id integer, p_target_status text, p_verdict text DEFAULT NULL::text, p_reason text DEFAULT NULL::text, p_t0 integer DEFAULT NULL::integer, p_t1 integer DEFAULT NULL::integer, p_t2 integer DEFAULT NULL::integer, p_matched integer DEFAULT NULL::integer, p_coverage numeric DEFAULT NULL::numeric, p_actor text DEFAULT NULL::text) RETURNS TABLE(id integer, demoted boolean, reason text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    v_winner   UUID;
    v_open     INTEGER;
    v_full_reason TEXT;
BEGIN
    -- Mandatory scoping — refuse a null/garbage target (the unscoped-write class).
    IF p_id IS NULL THEN
        RAISE EXCEPTION 'demote_live_strategy: refused — p_id is required';
    END IF;
    IF p_target_status IS NULL OR p_target_status NOT IN ('quarantined','verifying','exec_failed') THEN
        RAISE EXCEPTION 'demote_live_strategy: refused — p_target_status must be one of quarantined|verifying|exec_failed (got %)', p_target_status;
    END IF;

    v_full_reason := COALESCE(p_reason, 'l3_monitor breach')
                     || COALESCE(' by ' || NULLIF(p_actor, ''), '');

    -- Single-writer advisory lock (xact-scoped). SAME key as the executor's
    -- live_positions INSERT + promote + grandfather walk → the open-position
    -- check below and the demote UPDATE are atomic against a concurrent open.
    PERFORM pg_advisory_xact_lock(1163218053);   -- 0x45554C85 (lockstep with all FT callers)

    SELECT winner_id INTO v_winner FROM live_strategies WHERE live_strategies.id = p_id;

    -- #83: refuse to demote a seat that currently holds an OPEN position.
    SELECT COUNT(*) INTO v_open
      FROM live_positions lp
     WHERE lp.live_strategy_id = p_id
       AND lp.closed_at IS NULL;

    IF v_open > 0 THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'deferred_open_position',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('deferred: %s open position(s) — not disabling (#83 orphan guard); %s', v_open, v_full_reason));
        id := p_id; demoted := FALSE;
        reason := format('deferred: %s open position(s) — demote skipped to avoid orphaning', v_open);
        RETURN NEXT;
        RETURN;
    END IF;

    -- Atomic guarded demote: re-assert role='live' at write time so a row that
    -- was already demoted / never-live between the monitor read and here is a
    -- 0-row UPDATE (reported skipped), never a forced write. Reset the evidence
    -- epoch so a re-verify ('verifying' target) accumulates FRESH live evidence.
    UPDATE live_strategies
       SET role = 'bench',
           is_enabled = FALSE,
           execution_status = p_target_status,
           execution_evidence_reset_at = NOW(),
           l3_demoted_at = NOW(),
           l3_demote_reason = v_full_reason,
           updated_at = NOW()
     WHERE live_strategies.id = p_id
       AND live_strategies.role = 'live'
       -- #83 defense-in-depth (Forge): re-assert "no open position" INSIDE the UPDATE
       -- predicate, matching the canonical sibling begin_grandfather_verification(). The
       -- pre-check above already DEFERS an open-position seat under the shared lock, so this
       -- is belt-and-suspenders — but it makes the UPDATE itself refuse to disable a seat
       -- that holds an open position, identical to the established #521/#83 guard pattern.
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
              WHERE lp.live_strategy_id = p_id
                AND lp.closed_at IS NULL
           );

    IF FOUND THEN
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'demoted',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('demoted to %s: %s', p_target_status, v_full_reason));
        id := p_id; demoted := TRUE;
        reason := format('demoted to %s', p_target_status);
        RETURN NEXT;
    ELSE
        -- Concurrently-already-demoted / non-live seat: durable audit row so the
        -- "one row per monitor decision" posture holds for this branch too (Forge LOW).
        INSERT INTO l3_fidelity_events
            (live_strategy_id, winner_id, verdict, action, t0_count, t1_count, t2_count, matched_trades, coverage, reason)
        VALUES (p_id, v_winner, COALESCE(p_verdict, p_target_status), 'skipped',
                p_t0, p_t1, p_t2, p_matched, p_coverage,
                format('skipped: seat not role=live (or open position) at write time; %s', v_full_reason));
        id := p_id; demoted := FALSE;
        reason := 'skipped: seat not role=live at write time (changed concurrently)';
        RETURN NEXT;
    END IF;
    RETURN;
END;
$$;


--
-- Name: evidence_velocity_action_payload(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_action_payload() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity actions cannot be deleted'; END IF;
  IF TG_OP='INSERT' THEN
    IF NEW.classification IS NULL THEN NEW.classification := NEW.payload->>'classification'; END IF;
    PERFORM assert_evidence_velocity_action_bound(NEW.plan_id,NEW.action_key,NEW.disposition,NEW.classification,
      NEW.live_strategy_id,NEW.winner_id,NEW.fingerprint,NEW.payload);
  ELSIF (to_jsonb(NEW) - ARRAY['applied_at','outcome','rolled_back_at']) IS DISTINCT FROM
      (to_jsonb(OLD) - ARRAY['applied_at','outcome','rolled_back_at']) THEN
    RAISE EXCEPTION 'evidence velocity actions are immutable';
  END IF;
  RETURN NEW;
END $$;


--
-- Name: evidence_velocity_action_payload_classification(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_action_payload_classification(p_payload jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    AS $$
DECLARE payload_classification text;
BEGIN
  IF jsonb_typeof(p_payload) IS DISTINCT FROM 'object' THEN
    RAISE EXCEPTION 'evidence velocity action payload must be a JSONB object';
  END IF;
  payload_classification := p_payload->>'classification';
  IF jsonb_typeof(p_payload->'classification') IS DISTINCT FROM 'string'
     OR NULLIF(payload_classification,'') IS NULL
     OR payload_classification NOT IN ('no_counterfactual_signal','signal_not_emitted',
       'expected_gate_block','order_not_sent','broker_not_filled','fill_not_reconciled','fidelity_failed',
       'healthy_accruing','certified','blocked_data','unknown_degraded') THEN
    RAISE EXCEPTION 'evidence velocity action payload.classification must be a nonempty known classification';
  END IF;
  RETURN payload_classification;
END $$;


--
-- Name: evidence_velocity_applied_action_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_applied_action_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity applied actions cannot be deleted'; END IF;
  IF (to_jsonb(NEW) - 'rolled_back_at') IS DISTINCT FROM (to_jsonb(OLD) - 'rolled_back_at') THEN
    RAISE EXCEPTION 'evidence velocity applied actions are immutable';
  END IF;
  RETURN NEW;
END $$;


--
-- Name: evidence_velocity_baseline_audit_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_baseline_audit_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP='DELETE' OR NEW IS DISTINCT FROM OLD THEN
    RAISE EXCEPTION 'evidence velocity baseline audits are immutable';
  END IF;
  RETURN NEW;
END $$;


--
-- Name: evidence_velocity_campaign_reverse_check_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_campaign_reverse_check_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'campaign reverse-check receipts are append-only';
END
$$;


--
-- Name: evidence_velocity_deferred_plan_actions_bound(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_deferred_plan_actions_bound() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_TABLE_NAME='evidence_velocity_plans' THEN
    PERFORM assert_evidence_velocity_plan_actions_bound(NEW.id);
  ELSE
    PERFORM assert_evidence_velocity_plan_actions_bound(NEW.plan_id);
  END IF;
  RETURN NEW;
END $$;


--
-- Name: evidence_velocity_immutable_plan(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_immutable_plan() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    RAISE EXCEPTION 'evidence velocity plans cannot be deleted';
  END IF;
  IF (to_jsonb(NEW) - ARRAY['applied_at','rollback_manifest']) IS DISTINCT FROM
     (to_jsonb(OLD) - ARRAY['applied_at','rollback_manifest']) THEN
    RAISE EXCEPTION 'evidence velocity plans are immutable';
  END IF;
  RETURN NEW;
END $$;


--
-- Name: evidence_velocity_lane_reconciliation_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_lane_reconciliation_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN RAISE EXCEPTION 'evidence velocity lane reconciliation decisions are immutable'; END $$;


--
-- Name: evidence_velocity_ledger_reconciliation_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_ledger_reconciliation_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
  BEGIN RAISE EXCEPTION 'evidence velocity ledger reconciliation decisions are immutable'; END $$;


--
-- Name: evidence_velocity_persist_plan_body(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_persist_plan_body() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE a jsonb; l jsonb; b jsonb; producer_name text;
BEGIN
  PERFORM assert_evidence_velocity_plan_body_valid(NEW.body);
  FOREACH producer_name IN ARRAY ARRAY['catalog','archetype_verifier','seat_evidence'] LOOP
    INSERT INTO evidence_velocity_producer_freshness(plan_id,producer,observed_at,is_fresh,blockers)
    VALUES (NEW.id,producer_name,NEW.input_as_of,
      NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.body->'freshness'->'blockers') x WHERE x = producer_name || '_stale'),
      NEW.body->'freshness'->'blockers');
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
END $$;


--
-- Name: evidence_velocity_rollback_manifest_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_rollback_manifest_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity rollback manifests cannot be deleted'; END IF;
  IF (to_jsonb(NEW) - 'rolled_back_at') IS DISTINCT FROM (to_jsonb(OLD) - 'rolled_back_at') THEN
    RAISE EXCEPTION 'evidence velocity rollback manifests are immutable';
  END IF;
  RETURN NEW;
END $$;


--
-- Name: evidence_velocity_snapshot_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evidence_velocity_snapshot_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP='DELETE' THEN RAISE EXCEPTION 'evidence velocity % rows cannot be deleted', TG_TABLE_NAME; END IF;
  IF NEW IS DISTINCT FROM OLD THEN RAISE EXCEPTION 'evidence velocity % rows are immutable', TG_TABLE_NAME; END IF;
  RETURN NEW;
END $$;


--
-- Name: execution_fidelity_evidence_bundle_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.execution_fidelity_evidence_bundle_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'execution fidelity evidence bundles are immutable';
END
$$;


--
-- Name: executor_canary_events_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.executor_canary_events_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION '#1097 executor canary events are immutable';
END
$$;


--
-- Name: executor_feature_flags_stable_delete_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.executor_feature_flags_stable_delete_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF OLD.phase = 'stable' THEN
    RAISE EXCEPTION
      '#1097 executor feature flag % is stable rollout history and cannot be deleted',
      OLD.feature_name;
  END IF;
  RETURN OLD;
END
$$;


--
-- Name: executor_feature_flags_stamp_updated_at(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.executor_feature_flags_stamp_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  NEW.updated_at := clock_timestamp();
  RETURN NEW;
END
$$;


--
-- Name: extract_timeframe(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.extract_timeframe(params jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    AS $$
BEGIN
  RETURN COALESCE(
    params->>'bar_size',
    params->>'timeframe',
    params->>'period_minutes',
    '1'
  )::TEXT;
END;
$$;


--
-- Name: fidelity_evaluator_calibration_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fidelity_evaluator_calibration_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'fidelity evaluator calibrations are immutable';
END
$$;


--
-- Name: fidelity_policy_decision_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fidelity_policy_decision_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'fidelity policy decisions are immutable';
END
$$;


--
-- Name: firm_instrument_block_reason(text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.firm_instrument_block_reason(p_firm text, p_instrument_id text) RETURNS text
    LANGUAGE plpgsql STABLE
    AS $_$
DECLARE
    v_symbol TEXT;
    v_prov   TEXT;
BEGIN
    IF p_firm IS NULL OR btrim(p_firm) = '' OR p_instrument_id IS NULL THEN
        RETURN NULL;
    END IF;

    v_symbol := upper(regexp_replace(btrim(p_instrument_id), '\.[A-Za-z]\.[0-9]+$', ''));

    SELECT fip.provenance INTO v_prov
      FROM firm_instrument_policy fip
     WHERE fip.firm = lower(btrim(p_firm))
       AND fip.symbol = v_symbol
       AND fip.state = 'disallowed'
     LIMIT 1;

    IF v_prov IS NULL THEN
        RETURN NULL;
    END IF;

    RETURN format('firm_instrument_disallowed: %s is not tradable on %s — %s',
                  v_symbol, lower(btrim(p_firm)), v_prov);
END;
$_$;


--
-- Name: FUNCTION firm_instrument_block_reason(p_firm text, p_instrument_id text); Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON FUNCTION public.firm_instrument_block_reason(p_firm text, p_instrument_id text) IS 'Per-firm instrument ban lookup (#1324). Returns a provenance-bearing reason when the (firm, instrument) pair is DISALLOWED, else NULL. Normalizes instrument_id like firm_instrument_matrix.base_symbol(). NULL firm => NULL (no ban).';


--
-- Name: grant_bench_execution_verdict(uuid, integer, numeric, numeric, numeric, text, text, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.grant_bench_execution_verdict(p_winner_id uuid, p_target_sim_account_id integer, p_contract_size numeric, p_daily_loss_limit numeric, p_max_drawdown numeric, p_actor text, p_reason text, p_max_verdict_age_days integer DEFAULT 30) RETURNS TABLE(live_strategy_id integer, granted boolean, detail text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    v_instrument_id       TEXT;
    v_parameters          JSONB;
    v_sl_ticks            NUMERIC;
    v_min_sl_ticks        NUMERIC;
    v_source              RECORD;
    v_target_id           INTEGER;
    v_window_detail       TEXT;
BEGIN
    -- Same lock as promotion: a grant cannot race a deploy or another grant.
    PERFORM pg_advisory_xact_lock(1163218053);

    IF NULLIF(trim(p_actor), '') IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: actor must be non-empty';
    END IF;
    IF NULLIF(trim(p_reason), '') IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: reason must be non-empty';
    END IF;
    IF p_contract_size IS DISTINCT FROM 1::NUMERIC THEN
        RAISE EXCEPTION 'verdict-grant refused: p_contract_size must be exactly 1; scaling is a post-clean-week manual step';
    END IF;
    IF p_daily_loss_limit IS NULL OR p_daily_loss_limit <= 0 THEN
        RAISE EXCEPTION 'verdict-grant refused: p_daily_loss_limit must be non-NULL and > 0';
    END IF;
    IF p_max_drawdown IS NULL OR p_max_drawdown <= 0 THEN
        RAISE EXCEPTION 'verdict-grant refused: p_max_drawdown must be non-NULL and > 0';
    END IF;

    SELECT w.instrument_id, w.parameters
      INTO v_instrument_id, v_parameters
      FROM winners w
     WHERE w.id = p_winner_id
       AND w.edge_status = 'edge_validated';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'verdict-grant refused: winner must exist with edge_status=edge_validated';
    END IF;

    IF jsonb_typeof(v_parameters -> 'sl_ticks') IS DISTINCT FROM 'number' THEN
        RAISE EXCEPTION 'verdict-grant refused: winner sl_ticks is missing or non-numeric (stop-loss floor is fail-closed)';
    END IF;
    v_sl_ticks := (v_parameters ->> 'sl_ticks')::NUMERIC;
    SELECT f.min_sl_ticks
      INTO v_min_sl_ticks
      FROM instrument_sl_floor f
     WHERE f.instrument_id = v_instrument_id;
    IF NOT FOUND OR v_min_sl_ticks IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: instrument stop-loss floor is missing (fail-closed)';
    END IF;
    IF v_sl_ticks < v_min_sl_ticks THEN
        RAISE EXCEPTION 'verdict-grant refused: winner sl_ticks is below its instrument stop-loss floor';
    END IF;

    -- The latest verified bench row is the only verdict that may supply provenance.
    SELECT ls.id, ls.sim_account_id, ls.execution_verified_at, ls.entry_timing_mode,
           ls.session_start, ls.session_end
      INTO v_source
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.winner_id = p_winner_id
       AND sa.role = 'bench'
       AND ls.execution_status = 'execution_verified'
     ORDER BY ls.execution_verified_at DESC
     LIMIT 1
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'verdict-grant refused: no bench-seat execution_verified verdict for winner';
    END IF;

    IF p_max_verdict_age_days IS NULL
       OR v_source.execution_verified_at < now() - make_interval(days => p_max_verdict_age_days) THEN
        RAISE EXCEPTION 'verdict-grant refused: stale verdict — re-verify on bench first';
    END IF;

    -- #1304: NULL/NULL is the executor's default window (RTH 09:30-16:00 ET via
    -- get_session_config), not an incomplete one, and is copied forward verbatim so the
    -- granted seat resolves its window exactly as the bench seat that earned the verdict
    -- did (#593 executor-mirror invariant). A HALF-OPEN window is corruption, not a
    -- default: neither the executor nor the verifier can resolve one bound, so refuse.
    IF (v_source.session_start IS NULL) <> (v_source.session_end IS NULL) THEN
        RAISE EXCEPTION 'verdict-grant refused: source verdict has a half-open session window (exactly one of session_start/session_end is NULL)';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM sim_accounts sa
         WHERE sa.id = p_target_sim_account_id AND sa.role = 'copy_master'
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: target sim account must be a copy_master firm seat';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM prop_farm_accounts pfa
         WHERE pfa.sim_account_id = p_target_sim_account_id
           AND pfa.status NOT IN ('blown', 'closed')
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: target firm seat is missing or blown/closed';
    END IF;
    IF EXISTS (
        SELECT 1 FROM live_strategies ls
         WHERE ls.sim_account_id = p_target_sim_account_id AND ls.is_enabled = TRUE
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: target firm seat already has an enabled strategy';
    END IF;
    IF EXISTS (
        SELECT 1 FROM live_strategies ls
         WHERE ls.winner_id = p_winner_id
           AND ls.sim_account_id = p_target_sim_account_id
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: a row already exists for this winner and target seat; existing-row state transitions are out of scope';
    END IF;

    INSERT INTO live_strategies (
        winner_id, sim_account_id, is_enabled, role, execution_status,
        execution_verified_at, inherited_status, max_positions, trading_days,
        entry_timing_mode, contract_size, daily_loss_limit, max_drawdown,
        verification_pin, session_start, session_end, created_at, updated_at
    ) VALUES (
        p_winner_id, p_target_sim_account_id, FALSE, 'live', 'execution_verified',
        v_source.execution_verified_at, 'granted_from_bench', 1, 'Mon,Tue,Wed,Thu,Fri',
        v_source.entry_timing_mode, p_contract_size, p_daily_loss_limit, p_max_drawdown,
        FALSE, v_source.session_start, v_source.session_end, now(), now()
    ) RETURNING id INTO v_target_id;

    -- LATERAL LEFT JOIN preserves one audit row even when no bench telemetry row exists.
    INSERT INTO verification_grant_events (
        target_live_strategy_id, source_live_strategy_id, winner_id,
        source_sim_account_id, target_sim_account_id, source_verified_at,
        source_bench_status, source_sim_trade_count, contract_size,
        daily_loss_limit, max_drawdown, session_start, session_end, actor, reason
    )
    SELECT v_target_id, v_source.id, p_winner_id,
           v_source.sim_account_id, p_target_sim_account_id, v_source.execution_verified_at,
           ftb.status, ftb.sim_trade_count, p_contract_size,
           p_daily_loss_limit, p_max_drawdown, v_source.session_start, v_source.session_end,
           trim(p_actor), trim(p_reason)
      FROM (SELECT 1) AS grant_row
      LEFT JOIN LATERAL (
          SELECT f.status, f.sim_trade_count
            FROM forward_test_bench f
           WHERE f.winner_id = p_winner_id
             AND f.sim_account_id = v_source.sim_account_id
           LIMIT 1
      ) AS ftb ON TRUE;

    -- #1304: an untreated NULL rendered as an empty string ("session -"). Name the default.
    v_window_detail := CASE
        WHEN v_source.session_start IS NULL
            THEN 'NULL/NULL (executor default RTH 09:30-16:00 ET)'
        ELSE format('%s-%s', v_source.session_start, v_source.session_end)
    END;

    live_strategy_id := v_target_id;
    granted := TRUE;
    detail := format('granted from bench row %s on seat %s, verified %s, session %s',
                     v_source.id, v_source.sim_account_id, v_source.execution_verified_at,
                     v_window_detail);
    RETURN NEXT;
END;
$$;


--
-- Name: inherit_archetype_bench_strategy(integer, text, timestamp without time zone, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.inherit_archetype_bench_strategy(p_id integer, p_archetype_key text, p_source_run_at timestamp without time zone, p_actor text DEFAULT NULL::text) RETURNS TABLE(id integer, promoted boolean, reason text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    v_open integer;
    v_winner uuid;
BEGIN
    IF p_id IS NULL OR NULLIF(p_archetype_key, '') IS NULL OR p_source_run_at IS NULL THEN
        RAISE EXCEPTION 'inherit_archetype_bench_strategy: id, archetype_key, and source_run_at are required';
    END IF;

    -- Shared single-writer lock used by position opens, promotion, and demotion.
    PERFORM pg_advisory_xact_lock(1163218053);

    -- Pin the current seat identity for the remainder of the transaction. The
    -- shadow authorization must belong to this exact winner, not merely a reused
    -- live_strategy id.
    SELECT ls.winner_id INTO v_winner
      FROM live_strategies ls
     WHERE ls.id = p_id
     FOR UPDATE;
    IF v_winner IS NULL THEN
        id := p_id; promoted := false; reason := 'skipped: seat not found';
        RETURN NEXT; RETURN;
    END IF;

    -- Re-prove the pooled verdict inside the database. Status alone is not trusted.
    IF NOT EXISTS (
        SELECT 1
          FROM archetype_verdicts av
         WHERE av.archetype_key = p_archetype_key
           AND av.source_run_at = p_source_run_at
           AND av.status = 'archetype_verified'
           AND av.pooled_matched >= 20
           AND av.pooled_regimes >= 2
           AND av.distinct_seats >= 3
           AND av.verified_seats >= 3
           AND av.pooled_t0 = 0
           AND av.every_contributor_t0_zero = true
    ) THEN
        id := p_id; promoted := false;
        reason := 'skipped: current pooled archetype verdict is absent or below the guarded floor';
        RETURN NEXT; RETURN;
    END IF;

    -- Bind the write to this producer run's exact per-seat decision. This prevents
    -- a caller typo from assigning a seat to a different instrument/archetype.
    IF NOT EXISTS (
        SELECT 1
          FROM archetype_shadow_verdicts sv
         WHERE sv.run_at = p_source_run_at
           AND sv.live_strategy_id = p_id
           AND sv.winner_id = v_winner
           AND sv.archetype_key = p_archetype_key
           AND sv.archetype_status = 'archetype_verified'
           AND sv.inherited_status = 'inherit_execution_verified'
           AND sv.seat_edge_status = 'edge_validated'
           AND COALESCE(sv.seat_t0, 0) = 0
           AND COALESCE(sv.seat_matched, 0) >= 5
    ) THEN
        id := p_id; promoted := false;
        reason := 'skipped: exact same-run per-seat inheritance decision is absent';
        RETURN NEXT; RETURN;
    END IF;

    SELECT count(*) INTO v_open
      FROM live_positions lp
     WHERE lp.live_strategy_id = p_id
       AND lp.closed_at IS NULL;
    IF v_open > 0 THEN
        id := p_id; promoted := false;
        reason := format('deferred: %s open position(s)', v_open);
        RETURN NEXT; RETURN;
    END IF;

    UPDATE live_strategies ls
       SET execution_status = 'execution_verified',
           execution_verified_at = now(),
           archetype_key = p_archetype_key,
           archetype_status = 'archetype_verified',
           inherited_status = 'inherited_from_archetype',
           fail_reason = NULL,
           updated_at = now()
      FROM winners w
     WHERE ls.id = p_id
       AND w.id = ls.winner_id
       AND ls.winner_id = v_winner
       AND w.edge_status = 'edge_validated'
       AND ls.role = 'bench'
       AND ls.is_enabled = true
       AND ls.execution_status = 'verifying'
       AND ls.archetype_key = p_archetype_key
       AND COALESCE(ls.t0_count, 0) = 0
       AND COALESCE(ls.matched_trades, 0) >= 5
       AND COALESCE(ls.regime_buckets_covered, 0) >= 1
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
              WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL
       );

    id := p_id;
    promoted := FOUND;
    reason := CASE WHEN FOUND
        THEN format('inherited execution fidelity from %s by %s', p_archetype_key, COALESCE(NULLIF(p_actor,''),'unknown'))
        ELSE 'skipped: seat failed guarded role/status/edge/evidence conditions at write time'
    END;
    RETURN NEXT;
END;
$$;


--
-- Name: live_strategies_audit_fn(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.live_strategies_audit_fn() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    changed_cols TEXT[];
    col_name TEXT;
BEGIN
    -- Compute changed columns for UPDATE (NULL for INSERT/DELETE).
    IF TG_OP = 'UPDATE' THEN
        changed_cols := ARRAY[]::TEXT[];
        FOR col_name IN
            SELECT column_name
              FROM information_schema.columns
             WHERE table_name = 'live_strategies' AND table_schema = 'public'
        LOOP
            -- Compare row JSON values; cheap and handles nulls correctly.
            IF (to_jsonb(NEW) -> col_name) IS DISTINCT FROM (to_jsonb(OLD) -> col_name) THEN
                changed_cols := changed_cols || col_name;
            END IF;
        END LOOP;

        -- Skip audit if literally nothing changed (defensive — should not happen
        -- since most callers explicitly set updated_at = NOW()).
        IF cardinality(changed_cols) = 0 THEN
            RETURN NEW;
        END IF;

        INSERT INTO live_strategies_audit (
            operation, txid, session_user_name, application_name, client_addr,
            row_id, winner_id, sim_account_id, changed_columns,
            before_state, after_state
        ) VALUES (
            'UPDATE',
            txid_current(),
            session_user,
            current_setting('application_name', true),
            inet_client_addr(),
            NEW.id,
            NEW.winner_id,
            NEW.sim_account_id,
            changed_cols,
            to_jsonb(OLD),
            to_jsonb(NEW)
        );
        RETURN NEW;

    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO live_strategies_audit (
            operation, txid, session_user_name, application_name, client_addr,
            row_id, winner_id, sim_account_id, after_state
        ) VALUES (
            'INSERT',
            txid_current(),
            session_user,
            current_setting('application_name', true),
            inet_client_addr(),
            NEW.id,
            NEW.winner_id,
            NEW.sim_account_id,
            to_jsonb(NEW)
        );
        RETURN NEW;

    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO live_strategies_audit (
            operation, txid, session_user_name, application_name, client_addr,
            row_id, winner_id, sim_account_id, before_state
        ) VALUES (
            'DELETE',
            txid_current(),
            session_user,
            current_setting('application_name', true),
            inet_client_addr(),
            OLD.id,
            OLD.winner_id,
            OLD.sim_account_id,
            to_jsonb(OLD)
        );
        RETURN OLD;
    END IF;

    RETURN NULL;
END;
$$;


--
-- Name: live_strategies_canary_isolation_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.live_strategies_canary_isolation_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.role = 'live' AND NEW.executor_revision = 'canary' THEN
    RAISE EXCEPTION
      '#1097 canary isolation: role=live live_strategies.id=% cannot use executor_revision=canary',
      COALESCE(NEW.id, 0);
  END IF;
  RETURN NEW;
END
$$;


--
-- Name: live_strategies_verification_guard_fn(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.live_strategies_verification_guard_fn() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    enforced     BOOLEAN;
    cutover_at   TIMESTAMP WITHOUT TIME ZONE;
    ttl_days     INTEGER;
    cfg_missing  BOOLEAN := FALSE;
    w_edge       VARCHAR;
    legal        BOOLEAN;
    gf_continuation BOOLEAN;
    gf_unexpired    BOOLEAN;
    v_identity_changed BOOLEAN := FALSE;   -- #641: a-priori verified-tier identity = winner + sim + SESSION window
BEGIN
    -- ── A-priori verified-tier identity (#641): winner + sim + SESSION window. ──
    -- The #520 identity pin and the #530 evidence epoch keyed identity on (winner_id,
    -- sim_account_id) only. But the verified tier is ALSO session-specific: a verdict is earned
    -- under a SPECIFIC session window (the #599 slippage/legality/tight-stop/gap deploy gates are
    -- all per-session), so a nightly re-score that flips best_session — i.e. changes the seat's
    -- session_start / session_end / trading_days — is a NEW promotion candidate, not a silent
    -- re-point of an existing verdict. Compute the a-priori identity-change ONCE (UPDATE only; OLD
    -- is NULL on INSERT) so the epoch (#530), the identity pin (#520), and the grandfather
    -- continuation all key on the SAME identity — the a-priori set, NOT a post-gate subset (the
    -- cross-vendor Forge HIGH class on #492/#520). session_start/session_end/trading_days already
    -- exist on live_strategies; this migration adds NO column. IS DISTINCT FROM is NULL-safe
    -- (session_start/session_end are nullable; trading_days is NOT NULL but use the same operator).
    IF TG_OP = 'UPDATE' THEN
        v_identity_changed := (NEW.winner_id      IS DISTINCT FROM OLD.winner_id
                            OR NEW.sim_account_id IS DISTINCT FROM OLD.sim_account_id
                            OR NEW.session_start  IS DISTINCT FROM OLD.session_start
                            OR NEW.session_end    IS DISTINCT FROM OLD.session_end
                            OR NEW.trading_days   IS DISTINCT FROM OLD.trading_days);
    END IF;

    -- ── Verdict-evidence epoch (#530, extended #641 to the session window): ──
    -- The scorer (execution_verify.py) RECOMPUTES each run from live_positions over a rolling
    -- window and OVERWRITES the stored counts, so zeroing the stored columns here would be
    -- cosmetic — the next run would re-accrue the verdict from fills earned under the OLD identity
    -- (winner, seat, OR session window). Instead, stamp a per-seat epoch on ANY identity change;
    -- the scorer floors its window at GREATEST(window_start, execution_evidence_reset_at), so only
    -- post-change fills can count. Placed BEFORE the `IF NOT enforced` gate ON PURPOSE: the scorer
    -- runs regardless of the flag, so the epoch must advance whether or not enforcement is on. This
    -- is data coordination, not enforcement (no RAISE), and fires ONLY on an identity change —
    -- which no application code performs on an existing row — so it is a no-op on the live fleet today.
    IF TG_OP = 'UPDATE' AND v_identity_changed THEN
        NEW.execution_evidence_reset_at := NOW();
    END IF;

    SELECT invariant_enforced, grandfather_cutover_at, grandfather_ttl_days
      INTO enforced, cutover_at, ttl_days
      FROM ft_pipeline_config WHERE id = TRUE;
    IF NOT FOUND THEN
        -- Money-gate FAIL-CLOSED: a missing config row is abnormal; err toward ENFORCING.
        -- (Forge #3) We must NOT treat the grandfather exemption as "never-expire" here — that
        -- would let DELETE-ing the config row REVIVE an already-expired exemption (fail-OPEN for
        -- expired grandfather continuations). cfg_missing forces grandfather exemptions to be
        -- treated as EXPIRED below; the verified+edge_validated path is unaffected.
        RAISE WARNING 'FT-pipeline: ft_pipeline_config row missing — failing CLOSED (enforcing invariant, grandfather exemptions treated EXPIRED)';
        enforced := TRUE;
        cfg_missing := TRUE;
        cutover_at := NULL;
        ttl_days := 0;
    END IF;

    IF NOT enforced THEN
        RETURN NEW;          -- staged: flag off → pass-through (the epoch set above still applies)
    END IF;

    -- ── Identity pin (#520, extended #641 to the session window): a verdict is strategy-AND-session-specific. ──
    -- gf_continuation (in the cross-product block below) already forbids an identity change while a
    -- row STAYS grandfathered. This closes the two remaining identity-swap paths the #492 Forge
    -- re-audit flagged (MED): (a) a grandfathered seat transitioning OUT (e.g.
    -- grandfathered→execution_verified) with a changed identity — the verified branch only re-checks
    -- the NEW winner is edge_validated, not that it is the SAME strategy+session the seat was
    -- grandfathered with; and (b) the follow-on write where an already-execution_verified seat
    -- changes its identity (winner, seat, OR session window) while STAYING execution_verified,
    -- inheriting a verdict earned by another strategy/session. In both cases the identity must not
    -- move while carrying a verified-tier verdict: an identity change must drop the row OUT of the
    -- verified tier (to verifying/pending/exec_failed/quarantined) so the new strategy/session is
    -- re-verified from scratch. #641 adds the session window to v_identity_changed, so a best_session
    -- re-point is gated identically to a winner swap. (Placed after the enforced gate, so flag-off
    -- = pass-through.)
    IF TG_OP = 'UPDATE' AND v_identity_changed THEN
        IF OLD.execution_status = 'grandfathered'
           AND NEW.execution_status IS DISTINCT FROM 'grandfathered' THEN
            RAISE EXCEPTION
                'FT-pipeline identity pin (#520) [session-aware #641]: a grandfathered seat may not change winner_id/sim_account_id/session window while leaving grandfathered (live_strategies.id=%): verification is strategy-AND-session-specific. Walk it onto verifying with the SAME winner+session (begin_grandfather_verification), or enroll a fresh seat for the new winner/session.',
                NEW.id;
        END IF;
        IF OLD.execution_status = 'execution_verified'
           AND NEW.execution_status = 'execution_verified' THEN
            RAISE EXCEPTION
                'FT-pipeline identity pin (#520) [session-aware #641]: an execution_verified seat may not change winner_id/sim_account_id/session window while staying execution_verified (live_strategies.id=%): a winner/seat/session change must first re-enter verifying so the new strategy/session is re-verified.',
                NEW.id;
        END IF;
    END IF;

    -- ── Transition legality (UPDATE only, and only when execution_status changes) ──
    IF TG_OP = 'UPDATE' AND NEW.execution_status IS DISTINCT FROM OLD.execution_status THEN
        legal := CASE OLD.execution_status
            WHEN 'pending'             THEN NEW.execution_status IN ('verifying', 'exec_failed', 'quarantined')
            WHEN 'verifying'           THEN NEW.execution_status IN ('execution_verified', 'exec_failed', 'quarantined', 'pending')
            WHEN 'execution_verified'  THEN NEW.execution_status IN ('verifying', 'exec_failed', 'quarantined')
            WHEN 'exec_failed'         THEN NEW.execution_status IN ('verifying', 'pending', 'quarantined')
            WHEN 'quarantined'         THEN NEW.execution_status IN ('verifying', 'pending', 'exec_failed')
            WHEN 'grandfathered'       THEN NEW.execution_status IN ('verifying', 'execution_verified', 'exec_failed', 'quarantined', 'pending')
            ELSE FALSE
        END;
        IF NOT legal THEN
            RAISE EXCEPTION
                'FT-pipeline transition guard: illegal execution_status transition % -> % on live_strategies.id=%',
                OLD.execution_status, NEW.execution_status, NEW.id;
        END IF;
    END IF;

    -- ── Cross-product invariant (INSERT + UPDATE) ──
    IF NEW.role = 'live' AND NEW.is_enabled = TRUE THEN
        IF NEW.execution_status = 'grandfathered' THEN
            -- CONTINUATION check: only an UPDATE of a seat that was ALREADY live+enabled
            -- (not a re-enable, not a fresh INSERT) may ride the grandfather exemption — AND
            -- (Forge #1, extended #641) its identity must be UNCHANGED across winner_id,
            -- sim_account_id AND the session window. Without pinning these, a grandfathered
            -- continuation could swap to an unvalidated winner (a live seat trading an unverified
            -- strategy) or re-point onto a NEW, un-slippage-gated session window; the verified branch
            -- re-checks edge_status but the grandfather branch does not, so the seat's full identity
            -- must not move on a continuation. NOT v_identity_changed ⟺ winner + sim + session all
            -- unchanged (a strict widening of the prior winner+sim-only continuation pin).
            gf_continuation := (TG_OP = 'UPDATE'
                                AND OLD.role = 'live'
                                AND OLD.is_enabled = TRUE
                                AND OLD.execution_status = 'grandfathered'
                                AND NOT v_identity_changed);
            -- TTL check: unexpired when cutover not yet stamped, or TTL disabled (<=0), or still
            -- within the cutover_at + ttl window — but NEVER when the config row is missing
            -- (cfg_missing, Forge #3) so a deleted config can't un-expire a lapsed exemption.
            gf_unexpired := (NOT cfg_missing
                             AND (cutover_at IS NULL
                                  OR ttl_days IS NULL
                                  OR ttl_days <= 0
                                  OR NOW() <= cutover_at + make_interval(days => ttl_days)));
            IF gf_continuation AND gf_unexpired THEN
                NULL;   -- honored: routine UPDATE of an unexpired pre-existing live seat
            ELSIF NOT gf_continuation THEN
                RAISE EXCEPTION
                    'FT-pipeline invariant: grandfathered exemption is honored only as a CONTINUATION of an already-live+enabled seat with UNCHANGED winner_id/sim_account_id/session window (live_strategies.id=%): a re-enable (is_enabled false->true), a fresh INSERT, a winner/seat swap, or a session re-point must reach execution_verified (edge_validated winner) first — run begin_grandfather_verification() to walk it onto the real path',
                    NEW.id;
            ELSE
                RAISE EXCEPTION
                    'FT-pipeline invariant: grandfather exemption EXPIRED for live_strategies.id=% (cutover_at=% + ttl=% days). It must reach execution_verified (edge_validated winner) now — run begin_grandfather_verification() to walk it onto the real path',
                    NEW.id, cutover_at, ttl_days;
            END IF;
        ELSIF NEW.execution_status = 'execution_verified' THEN
            SELECT edge_status INTO w_edge FROM winners WHERE id = NEW.winner_id;
            IF w_edge IS DISTINCT FROM 'edge_validated' THEN
                RAISE EXCEPTION
                    'FT-pipeline invariant: live+enabled live_strategies.id=% requires its winner edge_validated (winner_id=% has edge_status=%)',
                    NEW.id, NEW.winner_id, COALESCE(w_edge, '<no winner row>');
            END IF;
        ELSE
            RAISE EXCEPTION
                'FT-pipeline invariant: live+enabled live_strategies.id=% requires execution_status=execution_verified (with an edge_validated winner); grandfathered is honored only as an unexpired continuation of a pre-existing seat (got execution_status=%)',
                NEW.id, NEW.execution_status;
        END IF;
    END IF;

    RETURN NEW;
END;
$$;


--
-- Name: lock_canary_rollout_config(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.lock_canary_rollout_config() RETURNS TABLE(config_mode text, action_cap integer, thresholds jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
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
$$;


--
-- Name: mark_winner_assignment_ineligible(uuid, text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.mark_winner_assignment_ineligible(p_winner_id uuid, p_reason text, p_actor text DEFAULT NULL::text) RETURNS TABLE(winner_id uuid, newly_blocked boolean, reason text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    v_was_eligible BOOLEAN;
    v_full_reason  TEXT;
    v_seats        INTEGER;
BEGIN
    IF p_winner_id IS NULL THEN
        RAISE EXCEPTION 'mark_winner_assignment_ineligible: refused — p_winner_id is required';
    END IF;

    v_full_reason := COALESCE(NULLIF(btrim(p_reason), ''), 'hard degradation')
                     || COALESCE(' by ' || NULLIF(p_actor, ''), '');

    PERFORM pg_advisory_xact_lock(1163218053);   -- same key as demote_live_strategy()

    SELECT w.assignment_eligible INTO v_was_eligible
      FROM winners w WHERE w.id = p_winner_id FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'mark_winner_assignment_ineligible: winner % not found', p_winner_id;
    END IF;

    UPDATE winners
       SET assignment_eligible          = FALSE,
           assignment_ineligible_reason = v_full_reason,
           assignment_ineligible_at     = COALESCE(assignment_ineligible_at, now())
     WHERE id = p_winner_id;

    -- Count the seats we are deliberately LEAVING ALONE, so the audit row records
    -- what was preserved rather than only what was blocked.
    SELECT COUNT(*) INTO v_seats
      FROM live_strategies ls
     WHERE ls.winner_id = p_winner_id AND ls.is_enabled = TRUE;

    IF COALESCE(v_was_eligible, TRUE) THEN
        INSERT INTO l3_fidelity_events (live_strategy_id, winner_id, verdict, action, reason)
        VALUES (NULL, p_winner_id, 'hard_degradation', 'assignment_blocked',
                format('assignment blocked (%s enabled seat(s) KEPT — no auto-removal on a money seat, #1325); %s',
                       v_seats, v_full_reason));
        winner_id := p_winner_id; newly_blocked := TRUE;
        reason := format('assignment blocked; %s seat(s) left enabled', v_seats);
        RETURN NEXT;
    ELSE
        winner_id := p_winner_id; newly_blocked := FALSE;
        reason := 'already ineligible (no re-notify)';
        RETURN NEXT;
    END IF;
    RETURN;
END;
$$;


--
-- Name: FUNCTION mark_winner_assignment_ineligible(p_winner_id uuid, p_reason text, p_actor text); Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON FUNCTION public.mark_winner_assignment_ineligible(p_winner_id uuid, p_reason text, p_actor text) IS 'Bar a winner from NEW account assignment (#1325) WITHOUT touching any seat it already occupies. newly_blocked=FALSE => already ineligible, skip re-notifying.';


--
-- Name: promote_live_strategy(integer[], uuid, integer, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.promote_live_strategy(p_target_ids integer[], p_winner_id uuid DEFAULT NULL::uuid, p_max_rows integer DEFAULT 5, p_actor text DEFAULT NULL::text) RETURNS TABLE(id integer, promoted boolean, reason text)
    LANGUAGE plpgsql
    AS $$
DECLARE
    n_targets INTEGER;
    hard_cap  CONSTANT INTEGER := 10;   -- absolute ceiling (mirrors MASS_DISABLE_THRESHOLD)
    eff_cap   INTEGER;
    rec       RECORD;
    w_edge    VARCHAR;
    v_cap_reason TEXT;   -- #724: diversity/hard-exclude block reason (NULL => may promote)
BEGIN
    -- Mandatory scoping — refuse an unscoped call outright (the 43-row-incident class).
    IF p_target_ids IS NULL OR cardinality(p_target_ids) = 0 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — target id list is required (no unscoped promotion)';
    END IF;

    eff_cap := LEAST(COALESCE(p_max_rows, 5), hard_cap);
    IF eff_cap < 1 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — p_max_rows must be >= 1 (got %)', p_max_rows;
    END IF;

    -- Single-writer advisory lock (xact-scoped → auto-released on COMMIT/ROLLBACK).
    PERFORM pg_advisory_xact_lock(1163218053);   -- 1163218053 = 0x45554C85 (keep in lockstep with the test harness)

    -- Row-count cap: count the scoped target set BEFORE any write; refuse if oversized.
    SELECT COUNT(*) INTO n_targets
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id);
    IF n_targets > eff_cap THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — % rows in scope exceeds cap of % (target=%, winner=%)',
            n_targets, eff_cap, cardinality(p_target_ids), p_winner_id;
    END IF;

    -- Per-row, staggered: promote only verified+validated rows; skip (don't force) the rest.
    FOR rec IN
        SELECT ls.id AS ls_id, ls.winner_id, ls.execution_status
          FROM live_strategies ls
         WHERE ls.id = ANY(p_target_ids)
           AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id)
         ORDER BY ls.id
    LOOP
        SELECT edge_status INTO w_edge FROM winners WHERE winners.id = rec.winner_id;

        IF rec.execution_status <> 'execution_verified' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: execution_status=%s (need execution_verified)', rec.execution_status);
            RETURN NEXT;
        ELSIF w_edge IS DISTINCT FROM 'edge_validated' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: winner edge_status=%s (need edge_validated)', COALESCE(w_edge, '<none>'));
            RETURN NEXT;
        ELSE
            -- #724: diversity-cap + hard-exclude gate (after L1 edge + L2 verify, before the
            -- write). Evaluated under the advisory lock against the live cohort, so concurrent
            -- promotions cannot both squeeze past the same cap. A blocked row is skipped, not forced.
            v_cap_reason := promotion_cap_block_reason(rec.ls_id);
            IF v_cap_reason IS NOT NULL THEN
                id := rec.ls_id; promoted := FALSE;
                reason := 'skipped: ' || v_cap_reason;
                RETURN NEXT;
            ELSE
                -- Re-assert eligibility INSIDE the UPDATE predicate (atomic, TOCTOU-safe):
                -- a concurrent winner-demotion or re-verify between the cursor read and here
                -- must not let a now-ineligible row through. If the row no longer qualifies,
                -- the UPDATE matches 0 rows and we report it skipped rather than forcing it.
                UPDATE live_strategies
                   SET role = 'live', is_enabled = TRUE, executor_revision = 'stable', updated_at = NOW()
                 WHERE live_strategies.id = rec.ls_id
                   AND live_strategies.execution_status = 'execution_verified'
                   AND EXISTS (SELECT 1 FROM winners w
                                WHERE w.id = live_strategies.winner_id
                                  AND w.edge_status = 'edge_validated');
                IF FOUND THEN
                    id := rec.ls_id; promoted := TRUE;
                    reason := COALESCE('promoted by ' || NULLIF(p_actor, ''), 'promoted');
                ELSE
                    id := rec.ls_id; promoted := FALSE;
                    reason := 'skipped: eligibility changed concurrently (re-check failed at write time)';
                END IF;
                RETURN NEXT;
            END IF;
        END IF;
    END LOOP;

    RETURN;
END;
$$;


--
-- Name: promotion_cap_block_reason(integer, numeric, numeric); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.promotion_cap_block_reason(p_live_strategy_id integer, p_instrument_cap_fraction numeric DEFAULT 0.20, p_strategy_type_cap_fraction numeric DEFAULT 0.25) RETURNS text
    LANGUAGE plpgsql STABLE
    AS $$
DECLARE
    v_role          TEXT;
    v_strategy_type TEXT;
    v_instrument_id TEXT;
    v_symbol        TEXT;
    v_active        BOOLEAN;
    v_inst_key      TEXT;       -- underlying symbol (preferred) or raw instrument_id fallback
    n_total         INTEGER;    -- current live-enabled cohort size
    n_type          INTEGER;    -- current live-enabled seats of this strategy_type
    n_inst          INTEGER;    -- current live-enabled seats of this instrument
    cap_type        INTEGER;
    cap_inst        INTEGER;
    v_trades_per_day  DOUBLE PRECISION;  -- #761 C: winners.trades_per_tradeable_day (HFT classifier)
    v_hft_banned_firm TEXT;              -- #761 C: a mapped firm with hft_allowed=FALSE, else NULL
    v_firm_instrument_block TEXT;        -- #1324: per-firm instrument ban reason, else NULL
BEGIN
    -- Resolve the candidate. strategy_type_id + instrument_id are on winners; symbol+active on instruments.
    SELECT ls.role, w.strategy_type_id, w.instrument_id, i.symbol, i.active, w.trades_per_tradeable_day
      INTO v_role, v_strategy_type, v_instrument_id, v_symbol, v_active, v_trades_per_day
      FROM live_strategies ls
      JOIN winners w        ON w.id = ls.winner_id
      LEFT JOIN instruments i ON i.id = w.instrument_id
     WHERE ls.id = p_live_strategy_id;

    IF NOT FOUND THEN
        RETURN 'cap_check: live_strategy not found';
    END IF;

    -- Caps gate NEW promotions only. An already-live row is a re-enable, not a new
    -- concentration — never cap-block it (defensive; today's only caller filters role='bench').
    IF v_role = 'live' THEN
        RETURN NULL;
    END IF;

    -- HARD-EXCLUDE (GLOBAL) — payout-unsafe instrument. `IS FALSE` deliberately excludes
    -- NULL (instrument absent from the table => UNKNOWN, which does NOT hard-exclude —
    -- matches the Python matrix's conservative is_payout_safe_excluded).
    IF v_active IS FALSE THEN
        RETURN format('hard_excluded: instrument %s is payout-unsafe (instruments.active=false)',
                      COALESCE(v_symbol, v_instrument_id));
    END IF;

    -- HARD-EXCLUDE (PER-FIRM) — #1324. The ban instruments.active cannot express: the
    -- instrument is globally active and legal on other firms, but THIS firm will not
    -- trade it (Tradeify carries no US treasuries; ZN orders are rejected with a
    -- max-qty-0 rule). Resolve the firm through the candidate's sim_account exactly the
    -- way the HFT gate does. Defensive: block if ANY firm the sim_account maps to bans
    -- the instrument — don't deploy where it could land on a ban.
    SELECT firm_instrument_block_reason(pf.firm, COALESCE(v_symbol, v_instrument_id))
      INTO v_firm_instrument_block
      FROM live_strategies ls3
      JOIN prop_farm_accounts pf ON pf.sim_account_id = ls3.sim_account_id
     WHERE ls3.id = p_live_strategy_id
       AND firm_instrument_block_reason(pf.firm, COALESCE(v_symbol, v_instrument_id)) IS NOT NULL
     ORDER BY pf.firm
     LIMIT 1;
    IF v_firm_instrument_block IS NOT NULL THEN
        RETURN v_firm_instrument_block;
    END IF;

    -- HFT-CLASS DEPLOY POLICY (#761 Workstream C) — block an HFT-class candidate from
    -- promoting onto a firm whose rule set bans high-frequency / over-trading. DEFAULT
    -- ALLOW: a firm with no firm_hft_policy row (or hft_allowed=TRUE) permits HFT, so this
    -- gate is DORMANT until a firm is flagged hft_allowed=FALSE. A candidate whose sim_account
    -- maps to NO funded prop_farm_accounts row (firm unresolved) is allowed (NULL firm => no
    -- ban) — matching the default-allow posture. HFT-class := strategy_type in the HFT set OR
    -- trades_per_tradeable_day >= 2.0 (the HFT frequency floor). Defensive: block if ANY firm
    -- the candidate's sim_account maps to bans HFT (don't deploy where it could land on a ban).
    IF (v_strategy_type IN ('grid_scalp', 'micro_scalp')
        OR COALESCE(v_trades_per_day, 0) >= 2.0) THEN
        SELECT pf.firm INTO v_hft_banned_firm
          FROM live_strategies ls2
          JOIN prop_farm_accounts pf ON pf.sim_account_id = ls2.sim_account_id
          JOIN firm_hft_policy   fhp ON fhp.firm = pf.firm
         WHERE ls2.id = p_live_strategy_id
           AND fhp.hft_allowed IS FALSE
         ORDER BY pf.firm
         LIMIT 1;
        IF v_hft_banned_firm IS NOT NULL THEN
            RETURN format('hft_prohibited_on_firm: %s is HFT-class (banned on %s)',
                          COALESCE(v_strategy_type, '<null>'), v_hft_banned_firm);
        END IF;
    END IF;

    v_inst_key := COALESCE(v_symbol, v_instrument_id);

    -- Defensive: a candidate with no resolvable instrument (both symbol and instrument_id NULL)
    -- cannot be diversity-accounted and should never reach live — block rather than silently
    -- bypass the instrument cap (winners.instrument_id is nullable; not producible in practice
    -- for an edge_validated+execution_verified winner, but a money-path guard is cheap).
    IF v_inst_key IS NULL THEN
        RETURN 'cap_check: candidate has no resolvable instrument';
    END IF;

    -- Current live-enabled cohort composition.
    SELECT COUNT(*) INTO n_total
      FROM live_strategies ls
     WHERE ls.role = 'live' AND ls.is_enabled = TRUE;

    SELECT COUNT(*) INTO n_type
      FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
     WHERE ls.role = 'live' AND ls.is_enabled = TRUE
       AND w.strategy_type_id IS NOT DISTINCT FROM v_strategy_type;

    SELECT COUNT(*) INTO n_inst
      FROM live_strategies ls
      JOIN winners w        ON w.id = ls.winner_id
      LEFT JOIN instruments i ON i.id = w.instrument_id
     WHERE ls.role = 'live' AND ls.is_enabled = TRUE
       AND COALESCE(i.symbol, w.instrument_id) = v_inst_key;

    -- Cap counts vs the RESULTING cohort (N+1). max(1, ceil(frac*(N+1))) — a brand-new
    -- strategy_type/instrument (n=0) always passes the floor of 1, so diversification is
    -- always possible; only ADDING to an at/over-cap bucket is blocked.
    cap_type := GREATEST(1, CEIL(p_strategy_type_cap_fraction * (n_total + 1))::INTEGER);
    cap_inst := GREATEST(1, CEIL(p_instrument_cap_fraction    * (n_total + 1))::INTEGER);

    IF (n_type + 1) > cap_type THEN
        RETURN format('strategy_type_cap: %s would be %s/%s live (cap %s @ %s%%)',
                      COALESCE(v_strategy_type, '<null>'), n_type + 1, n_total + 1, cap_type,
                      round(p_strategy_type_cap_fraction * 100));
    END IF;

    IF (n_inst + 1) > cap_inst THEN
        RETURN format('instrument_cap: %s would be %s/%s live (cap %s @ %s%%)',
                      v_inst_key, n_inst + 1, n_total + 1, cap_inst,
                      round(p_instrument_cap_fraction * 100));
    END IF;

    RETURN NULL;  -- passes hard-exclude (global + per-firm) + HFT policy + all caps
END;
$$;


--
-- Name: record_evidence_velocity_repair_cycle(bigint, integer, text, text, text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.record_evidence_velocity_repair_cycle(p_plan_id bigint, p_live_strategy_id integer, p_fingerprint text, p_defect_signature text, p_outcome text, p_issue_reference text) RETURNS TABLE(recorded boolean, detail text)
    LANGUAGE plpgsql
    AS $$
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
END $$;


--
-- Name: restore_winner_assignment_eligibility(uuid, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.restore_winner_assignment_eligibility(p_winner_id uuid, p_actor text DEFAULT NULL::text) RETURNS TABLE(winner_id uuid, restored boolean)
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF p_winner_id IS NULL THEN
        RAISE EXCEPTION 'restore_winner_assignment_eligibility: refused — p_winner_id is required';
    END IF;
    PERFORM pg_advisory_xact_lock(1163218053);

    UPDATE winners
       SET assignment_eligible          = TRUE,
           assignment_ineligible_reason = NULL,
           assignment_ineligible_at     = NULL
     WHERE id = p_winner_id AND assignment_eligible = FALSE;

    IF FOUND THEN
        INSERT INTO l3_fidelity_events (live_strategy_id, winner_id, verdict, action, reason)
        VALUES (NULL, p_winner_id, 'operator_restore', 'observed',
                format('assignment eligibility RESTORED%s', COALESCE(' by ' || NULLIF(p_actor,''), '')));
        winner_id := p_winner_id; restored := TRUE;
    ELSE
        winner_id := p_winner_id; restored := FALSE;
    END IF;
    RETURN NEXT;
    RETURN;
END;
$$;


--
-- Name: revoke_inherited_execution_provenance(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.revoke_inherited_execution_provenance() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.execution_status = 'execution_verified'
       AND NEW.execution_status <> 'execution_verified'
       AND OLD.inherited_status = 'inherited_from_archetype' THEN
        NEW.inherited_status := 'inheritance_revoked';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: rollback_evidence_velocity_action(bigint, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.rollback_evidence_velocity_action(p_plan_id bigint, p_action_key text) RETURNS TABLE(rolled_back boolean, detail text)
    LANGUAGE plpgsql
    AS $$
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
END $$;


--
-- Name: run_exists(text, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.run_exists(p_parameter_hash text, p_regime_id integer) RETURNS boolean
    LANGUAGE plpgsql
    AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1 FROM runs 
        WHERE parameter_hash = p_parameter_hash 
        AND regime_id = p_regime_id
    );
END;
$$;


--
-- Name: seed_prop_farm_account_balance(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.seed_prop_farm_account_balance() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    -- #576: a freshly-created account's starting balance is account_size by
    -- definition. NULL current_balance on an enabled live seat makes the
    -- account UNMEASURABLE and the #550b risk gate soft-blocks every entry.
    IF NEW.current_balance IS NULL THEN
        NEW.current_balance := NEW.account_size;
        -- Stamp ONLY when WE seeded (Forge HIGH-2): for a brand-new account,
        -- balance = account_size IS fresh truth at creation, and the stamp
        -- keeps the #553 staleness alarm armed for the never-refreshed case.
        -- A caller-provided balance WITHOUT a timestamp (e.g. a mid-life
        -- account re-insert) is deliberately NOT stamped — it falls to the
        -- executor's fail-safe-stale path instead of reading as fresh.
        IF NEW.balance_updated_at IS NULL THEN
            NEW.balance_updated_at := NOW();
        END IF;
    END IF;

    IF NEW.high_water_mark IS NULL THEN
        -- Floor at account_size: even a mid-life import (balance < start)
        -- peaked at least at its starting balance.
        NEW.high_water_mark := GREATEST(NEW.current_balance, NEW.account_size);
    END IF;

    RETURN NEW;
END;
$$;


--
-- Name: set_campaign_activation_mode(text, boolean, text, text, text, jsonb, bigint); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.set_campaign_activation_mode(p_mode text, p_enabled boolean, p_actor text, p_reason text, p_rollback_procedure text, p_evidence jsonb, p_rolled_back_from bigint DEFAULT NULL::bigint) RETURNS TABLE(transition_id bigint, mode text, previous_enabled boolean, new_enabled boolean, changed boolean)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public'
    AS $$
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


--
-- Name: update_bandit_weight(text, text, integer, boolean); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.update_bandit_weight(p_strategy_type_id text, p_instrument_id text, p_regime_id integer, p_success boolean) RETURNS void
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO bandit_weights (strategy_type_id, instrument_id, regime_id, alpha, beta, total_trials, total_wins)
    VALUES (
        p_strategy_type_id,
        p_instrument_id,
        p_regime_id,
        CASE WHEN p_success THEN 2.0 ELSE 1.0 END,
        CASE WHEN p_success THEN 1.0 ELSE 2.0 END,
        1,
        CASE WHEN p_success THEN 1 ELSE 0 END
    )
    ON CONFLICT (strategy_type_id, instrument_id, regime_id) DO UPDATE SET
        alpha = bandit_weights.alpha + CASE WHEN p_success THEN 1.0 ELSE 0.0 END,
        beta = bandit_weights.beta + CASE WHEN p_success THEN 0.0 ELSE 1.0 END,
        total_trials = bandit_weights.total_trials + 1,
        total_wins = bandit_weights.total_wins + CASE WHEN p_success THEN 1 ELSE 0 END,
        last_updated = NOW();
END;
$$;


--
-- Name: alert_dedup; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.alert_dedup (
    alert_type text NOT NULL,
    subject_id text NOT NULL,
    first_fired timestamp with time zone NOT NULL,
    last_fired timestamp with time zone NOT NULL,
    ack_at timestamp with time zone
);


--
-- Name: TABLE alert_dedup; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.alert_dedup IS 'V4.1.38 / issue #224: Telegram alert dedup state. INSERT/UPDATE on every alert attempt; helper fires only on first insert or when window_minutes have elapsed since first_fired. acknowledge() deletes the row.';


--
-- Name: alert_fires; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.alert_fires (
    id bigint NOT NULL,
    alert_type text NOT NULL,
    subject_id text NOT NULL,
    severity text NOT NULL,
    fired_at timestamp with time zone DEFAULT now() NOT NULL,
    delivery_action text NOT NULL,
    delivered boolean NOT NULL,
    source text NOT NULL,
    message_hash text,
    payload jsonb,
    outcome text
);


--
-- Name: TABLE alert_fires; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.alert_fires IS 'V5.3 / issues #1310 + #1309: append-only notification fire ledger; never UPDATEd or DELETEd by application code. Expected severity values: CRITICAL, WARNING, INFO, DIGEST; expected delivery_action values: immediate, batch, drop. Values remain open for future literals.';


--
-- Name: COLUMN alert_fires.outcome; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.alert_fires.outcome IS 'V5.4 / issues #1802 + #1781: outcome classification distinguishing actionable failure from expected_suppressed, benign_close_lag, and lifecycle_* notifications. NULL means unclassified (legacy rows or unclassified producers) and MUST be treated as actionable by consumers. Values remain open for future literals.';


--
-- Name: alert_fires_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.alert_fires_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: alert_fires_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.alert_fires_id_seq OWNED BY public.alert_fires.id;


--
-- Name: runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    strategy_type_id text,
    instrument_id text,
    parameters jsonb NOT NULL,
    parameter_hash text NOT NULL,
    regime_id integer,
    backtest_start date NOT NULL,
    backtest_end date NOT NULL,
    run_timestamp timestamp without time zone DEFAULT now(),
    net_profit real,
    sharpe_ratio real,
    sortino_ratio real,
    max_drawdown real,
    max_drawdown_pct real,
    total_trades integer,
    win_rate real,
    avg_trade_value real,
    profit_factor real,
    passed_filter boolean DEFAULT false,
    failure_reason text,
    execution_time_ms integer,
    engine_version text DEFAULT '3.0.0'::text,
    raw_results jsonb,
    apex_phase1_pr90 real,
    apex_phase1_contracts real,
    apex_phase1_avg_days real,
    apex_phase2_pr90 real,
    apex_phase2_contracts real,
    apex_phase2_avg_days real,
    apex_phase3_pr365 real,
    apex_phase3_contracts real,
    apex_phase3_avg_days real,
    apex_best_phase integer,
    apex_best_pr real,
    apex_potential_score double precision,
    phase1_score double precision,
    phase2_score double precision,
    phase3_score double precision,
    optimization_score double precision,
    dsr_confidence double precision,
    phase_weights jsonb,
    apex_phase2_consistency_margin double precision,
    apex_phase3_consistency_margin double precision,
    apex_phase3_mini_cycles double precision,
    refinement_parent_id uuid,
    is_refinement boolean DEFAULT false,
    worker_id integer DEFAULT 0,
    tradeable_days_in_backtest integer,
    trades_per_tradeable_day double precision,
    apex_phase1_tradeable_days double precision,
    apex_phase2_tradeable_days double precision,
    apex_phase3_tradeable_days double precision,
    base_timeframe character varying(10) DEFAULT '1m'::character varying,
    required_timeframes text[] DEFAULT ARRAY['1m'::text],
    contract_size real DEFAULT 1.0,
    optimization_mode character varying(10),
    CONSTRAINT runs_base_timeframe_check CHECK (((base_timeframe)::text = ANY (ARRAY[('1m'::character varying)::text, ('2m'::character varying)::text, ('5m'::character varying)::text, ('10m'::character varying)::text, ('15m'::character varying)::text, ('30m'::character varying)::text, ('60m'::character varying)::text])))
);


CREATE TABLE public.run_trade_artifacts (
    run_id uuid NOT NULL,
    schema_version text NOT NULL,
    codec text NOT NULL,
    checksum_sha256 text NOT NULL,
    byte_size bigint NOT NULL,
    trade_count integer NOT NULL,
    payload bytea NOT NULL,
    source text NOT NULL,
    published_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT run_trade_artifacts_schema_version_check CHECK ((schema_version = 'run-trades/v1'::text)),
    CONSTRAINT run_trade_artifacts_codec_check CHECK ((codec = 'gzip-json'::text)),
    CONSTRAINT run_trade_artifacts_checksum_hex CHECK ((checksum_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT run_trade_artifacts_byte_size_check CHECK ((byte_size >= 0)),
    CONSTRAINT run_trade_artifacts_trade_count_check CHECK ((trade_count >= 0)),
    CONSTRAINT run_trade_artifacts_source_check CHECK ((source = ANY (ARRAY['save_run'::text, 'backfill-json'::text, 'backfill-parquet'::text, 'rebacktest'::text])))
);

ALTER TABLE ONLY public.run_trade_artifacts
    ADD CONSTRAINT run_trade_artifacts_pkey PRIMARY KEY (run_id);

ALTER TABLE ONLY public.run_trade_artifacts
    ADD CONSTRAINT run_trade_artifacts_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id);


--
-- Name: COLUMN runs.apex_potential_score; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.runs.apex_potential_score IS 'Combined potential 0-300. Sum of phase1_score + phase2_score + phase3_score. Higher = better overall.';


--
-- Name: COLUMN runs.phase1_score; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.runs.phase1_score IS 'Phase 1 (Sprint) score 0-100. Pass rate (80%) + speed bonus (20%). Higher = faster to pass.';


--
-- Name: COLUMN runs.phase2_score; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.runs.phase2_score IS 'Phase 2 (PA Builder) score 0-100. Pass rate (70%) + consistency (20%) + efficiency (10%).';


--
-- Name: COLUMN runs.phase3_score; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.runs.phase3_score IS 'Phase 3 (Income) score 0-100. Survival rate (60%) + mini-cycles (30%) + consistency (10%).';


--
-- Name: COLUMN runs.tradeable_days_in_backtest; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.runs.tradeable_days_in_backtest IS 'Number of days market was open during backtest period (excludes weekends, CME holidays)';


--
-- Name: COLUMN runs.trades_per_tradeable_day; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.runs.trades_per_tradeable_day IS 'Average trades per open market day. 1.0 = daily, 0.2 = weekly, 5.0 = multiple per day';


--
-- Name: apex_heatmap_phase1; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.apex_heatmap_phase1 AS
 SELECT strategy_type_id,
    instrument_id,
    count(*) AS total_runs,
    count(*) FILTER (WHERE (apex_phase1_pr90 >= (0.50)::double precision)) AS wins,
    round((((count(*) FILTER (WHERE (apex_phase1_pr90 >= (0.50)::double precision)))::numeric / (count(*))::numeric) * (100)::numeric), 1) AS win_rate,
    round((avg(apex_phase1_pr90))::numeric, 2) AS avg_pass_rate,
    round((max(apex_phase1_pr90))::numeric, 2) AS best_pass_rate
   FROM public.runs
  WHERE (apex_phase1_pr90 IS NOT NULL)
  GROUP BY strategy_type_id, instrument_id;


--
-- Name: apex_heatmap_phase2; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.apex_heatmap_phase2 AS
 SELECT strategy_type_id,
    instrument_id,
    count(*) AS total_runs,
    count(*) FILTER (WHERE (apex_phase2_pr90 >= (0.50)::double precision)) AS wins,
    round((((count(*) FILTER (WHERE (apex_phase2_pr90 >= (0.50)::double precision)))::numeric / (count(*))::numeric) * (100)::numeric), 1) AS win_rate,
    round((avg(apex_phase2_pr90))::numeric, 2) AS avg_pass_rate,
    round((max(apex_phase2_pr90))::numeric, 2) AS best_pass_rate
   FROM public.runs
  WHERE (apex_phase2_pr90 IS NOT NULL)
  GROUP BY strategy_type_id, instrument_id;


--
-- Name: apex_heatmap_phase3; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.apex_heatmap_phase3 AS
 SELECT strategy_type_id,
    instrument_id,
    count(*) AS total_runs,
    count(*) FILTER (WHERE (apex_phase3_pr365 >= (0.50)::double precision)) AS wins,
    round((((count(*) FILTER (WHERE (apex_phase3_pr365 >= (0.50)::double precision)))::numeric / (count(*))::numeric) * (100)::numeric), 1) AS win_rate,
    round((avg(apex_phase3_pr365))::numeric, 2) AS avg_pass_rate,
    round((max(apex_phase3_pr365))::numeric, 2) AS best_pass_rate
   FROM public.runs
  WHERE (apex_phase3_pr365 IS NOT NULL)
  GROUP BY strategy_type_id, instrument_id;


--
-- Name: winners; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winners (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    run_id uuid,
    strategy_type_id text,
    instrument_id text,
    parameters jsonb,
    net_profit real,
    sharpe_ratio real,
    deflated_sharpe real,
    trials_at_discovery integer,
    status text DEFAULT 'discovered'::text,
    ninja_script text,
    notified_telegram boolean DEFAULT false,
    notified_sheets boolean DEFAULT false,
    sheets_row_id text,
    created_at timestamp without time zone DEFAULT now(),
    validated_at timestamp without time zone,
    deployed_at timestamp without time zone,
    apex_phase integer,
    apex_pass_rate real,
    apex_contracts real,
    apex_avg_days real,
    name character varying(255),
    sensitivity_scores jsonb,
    refinement_status character varying(20) DEFAULT 'pending'::character varying,
    refined_run_id uuid,
    refined_improvement_pct double precision,
    robustness_score double precision,
    critical_params text[],
    phase1_score double precision,
    phase2_score double precision,
    phase3_score double precision,
    apex_potential_score double precision,
    trades_per_tradeable_day double precision,
    robustness_validated boolean DEFAULT false,
    robustness_queued_at timestamp without time zone,
    robustness_completed_at timestamp without time zone,
    profit_factor double precision,
    base_timeframe character varying(10) DEFAULT '1m'::character varying,
    required_timeframes text[] DEFAULT ARRAY['1m'::text],
    contract_size real DEFAULT 1.0,
    discovery_source character varying(50) DEFAULT 'live'::character varying,
    live_enabled boolean DEFAULT false,
    refinement_claimed_at timestamp without time zone,
    rule_version character varying DEFAULT 'legacy'::character varying,
    winner_mode character varying(10),
    fresh_score real,
    fresh_score_at timestamp without time zone,
    fresh_data_end timestamp without time zone,
    forward_score real,
    forward_score_at timestamp without time zone,
    recent_score real,
    recent_score_at timestamp without time zone,
    fresh_net_profit real,
    fresh_total_trades integer,
    fresh_win_rate real,
    fresh_profit_factor real,
    fresh_max_drawdown real,
    bar_range_realism_score double precision,
    discovery_realism_penalty text,
    edge_status character varying DEFAULT 'discovered'::character varying NOT NULL,
    sl_floor_status character varying(8),
    sl_floor_checked_at timestamp with time zone,
    metrics_entry_model text DEFAULT 'calendar_day'::text NOT NULL,
    edge_validated_at timestamp without time zone,
    edge_scored_at timestamp with time zone,
    edge_prior_fill_model text,
    edge_prior_gate_version text,
    edge_prior_oos_ci_low double precision,
    edge_prior_oos_expectancy double precision,
    edge_prior_oos_n integer,
    edge_prior_verdict text,
    edge_prior_verdict_at timestamp with time zone,
    edge_rescore_at timestamp with time zone,
    edge_rescore_batch text,
    edge_gate_version text,
    edge_fill_model text,
    edge_oos_start date,
    edge_oos_end date,
    edge_appeal_count integer DEFAULT 0 NOT NULL,
    edge_appeal_at timestamp without time zone,
    edge_appeal_ci_confidence double precision,
    edge_appeal_outcome character varying,
    edge_first_verdict character varying,
    edge_first_verdict_at timestamp without time zone,
    edge_first_oos_n integer,
    edge_first_oos_expectancy double precision,
    edge_first_oos_ci_low double precision,
    oos_trade_count integer,
    oos_expectancy double precision,
    oos_ci_low double precision,
    discovery_data_end timestamp without time zone,
    rth_realizable_net real,
    rth_fresh_score real,
    rth_forward_score real,
    rth_total_trades integer,
    rth_net_ratio real,
    rth_scored_at timestamp without time zone,
    best_session character varying,
    session_scored_at timestamp without time zone,
    sessions_tried integer,
    session_grid_version integer,
    session_defer_count integer,
    session_last_attempt_at timestamp without time zone,
    session_verdict_kind character varying,
    session_oos_pvalue double precision,
    session_selected_window character varying,
    assignment_eligible boolean DEFAULT true NOT NULL,
    assignment_ineligible_reason text,
    assignment_ineligible_at timestamp with time zone,
    CONSTRAINT winners_base_timeframe_check CHECK (((base_timeframe)::text = ANY (ARRAY[('1m'::character varying)::text, ('2m'::character varying)::text, ('5m'::character varying)::text, ('10m'::character varying)::text, ('15m'::character varying)::text, ('30m'::character varying)::text, ('60m'::character varying)::text]))),
    CONSTRAINT winners_best_session_chk CHECK (((best_session IS NULL) OR ((best_session)::text = ANY (ARRAY[('RTH'::character varying)::text, ('NY_EXT'::character varying)::text, ('LONDON'::character varying)::text, ('OVERLAP'::character varying)::text, ('ASIA'::character varying)::text, ('GLOBEX'::character varying)::text])))),
    CONSTRAINT winners_edge_appeal_count_chk CHECK (((edge_appeal_count >= 0) AND (edge_appeal_count <= 1))),
    CONSTRAINT winners_edge_appeal_outcome_chk CHECK (((edge_appeal_outcome IS NULL) OR ((edge_appeal_outcome)::text = ANY (ARRAY[('overturned'::character varying)::text, ('upheld'::character varying)::text])))),
    CONSTRAINT winners_edge_status_chk CHECK (((edge_status)::text = ANY (ARRAY[('discovered'::character varying)::text, ('edge_validated'::character varying)::text, ('edge_rejected'::character varying)::text, ('edge_rejected_final'::character varying)::text]))),
    CONSTRAINT winners_metrics_entry_model_check CHECK ((metrics_entry_model = ANY (ARRAY['calendar_day'::text, 'trading_day'::text]))),
    CONSTRAINT winners_session_verdict_kind_chk CHECK (((session_verdict_kind IS NULL) OR ((session_verdict_kind)::text = ANY (ARRAY[('discovered'::character varying)::text, ('baseline'::character varying)::text, ('sentinel'::character varying)::text, ('fdr_rejected'::character varying)::text]))))
);


--
-- Name: COLUMN winners.assignment_eligible; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.winners.assignment_eligible IS 'FALSE = do not assign this winner to any NEW account (#1325). Consulted by bench enrollment, bench->live promotion, auto-bump, and FindStrategy. Says NOTHING about seats the winner already occupies — a hard-degraded winner keeps trading where it already is until the operator decides otherwise. DEFAULT TRUE.';


--
-- Name: COLUMN winners.assignment_ineligible_reason; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.winners.assignment_ineligible_reason IS 'Why assignment_eligible went FALSE (degradation verdict text + actor). NULL while eligible.';


--
-- Name: apex_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.apex_leaderboard AS
 SELECT w.id,
    w.strategy_type_id,
    w.instrument_id,
    w.apex_phase,
    w.apex_pass_rate,
    w.apex_contracts,
    w.apex_avg_days,
    w.phase1_score,
    w.phase2_score,
    w.phase3_score,
    w.apex_potential_score,
    w.trades_per_tradeable_day,
    w.sharpe_ratio,
    w.deflated_sharpe,
    w.net_profit,
    w.created_at,
    r.parameters
   FROM (public.winners w
     JOIN public.runs r ON ((w.run_id = r.id)))
  WHERE ((w.apex_potential_score > (150)::double precision) AND (w.trades_per_tradeable_day >= (0.3)::double precision) AND (w.status <> ALL (ARRAY['disqualified'::text, 'invalid_contract_size'::text])))
  ORDER BY w.apex_potential_score DESC;


--
-- Name: archetype_catalog_snapshots; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.archetype_catalog_snapshots (
    id bigint NOT NULL,
    snapshot_hash text NOT NULL,
    catalog_schema_version text NOT NULL,
    key_schema_version text NOT NULL,
    fingerprint_schema_version text NOT NULL,
    baseline_version text NOT NULL,
    baseline_denominator integer NOT NULL,
    current_denominator integer NOT NULL,
    denominator_delta integer NOT NULL,
    reconciliation jsonb NOT NULL,
    source_versions jsonb NOT NULL,
    drift jsonb DEFAULT '[]'::jsonb NOT NULL,
    is_current boolean DEFAULT false NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL
);


--
-- Name: archetype_catalog_snapshots_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.archetype_catalog_snapshots_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: archetype_catalog_snapshots_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.archetype_catalog_snapshots_id_seq OWNED BY public.archetype_catalog_snapshots.id;


--
-- Name: archetype_catalog_targets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.archetype_catalog_targets (
    snapshot_id bigint NOT NULL,
    target_id text NOT NULL,
    archetype_key text NOT NULL,
    key_schema_version text NOT NULL,
    execution_fingerprint text NOT NULL,
    fingerprint_schema_version text NOT NULL,
    strategy_types jsonb DEFAULT '[]'::jsonb NOT NULL,
    instrument_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    lifecycle_status text NOT NULL,
    lane smallint NOT NULL,
    primary_blocker text,
    blockers jsonb DEFAULT '[]'::jsonb NOT NULL,
    candidate_supply integer DEFAULT 0 NOT NULL,
    edge_validated_supply integer DEFAULT 0 NOT NULL,
    contributing_seat_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    contributing_winner_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    target_identity jsonb,
    strategy_type_id text,
    instrument_id text,
    contract_scale text,
    bracket_band text,
    candidate_winner_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    edge_candidate_winner_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    identity_unavailable boolean DEFAULT false NOT NULL,
    CONSTRAINT archetype_catalog_targets_candidate_map_shape CHECK (((jsonb_typeof(candidate_winner_ids) = 'array'::text) AND (jsonb_typeof(edge_candidate_winner_ids) = 'array'::text))),
    CONSTRAINT archetype_catalog_targets_identity_shape CHECK ((identity_unavailable OR ((jsonb_typeof(target_identity) = 'object'::text) AND (target_identity ?& ARRAY['strategy_type_id'::text, 'instrument_id'::text, 'contract_scale'::text, 'bracket_band'::text]) AND ((target_identity - ARRAY['strategy_type_id'::text, 'instrument_id'::text, 'contract_scale'::text, 'bracket_band'::text]) = '{}'::jsonb) AND (strategy_type_id IS NOT NULL) AND (instrument_id IS NOT NULL) AND (contract_scale IS NOT NULL) AND (bracket_band IS NOT NULL) AND (strategy_type_id = (target_identity ->> 'strategy_type_id'::text)) AND (instrument_id = (target_identity ->> 'instrument_id'::text)) AND (contract_scale = (target_identity ->> 'contract_scale'::text)) AND (bracket_band = (target_identity ->> 'bracket_band'::text)))))
);


--
-- Name: archetype_certificate_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.archetype_certificate_events (
    id bigint NOT NULL,
    certificate_id bigint,
    source_snapshot_id bigint,
    archetype_key text NOT NULL,
    key_schema_version text NOT NULL,
    execution_fingerprint text NOT NULL,
    fingerprint_schema_version text NOT NULL,
    event_type text NOT NULL,
    resulting_lifecycle text NOT NULL,
    status text NOT NULL,
    reason text,
    source_verifier_run_id text,
    source_run_at timestamp without time zone,
    source_config_version text,
    source_threshold_version text,
    pooled_matched integer,
    pooled_t0 integer,
    pooled_regimes integer,
    distinct_seats integer,
    verified_seats integer,
    contributing_seat_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    contributing_winner_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    first_observed_at timestamp without time zone,
    last_observed_at timestamp without time zone,
    last_real_signal_at timestamp without time zone,
    supersedes_fingerprint text,
    reopens_event_id bigint,
    idempotency_key text NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL
);


--
-- Name: archetype_certificate_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.archetype_certificate_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: archetype_certificate_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.archetype_certificate_events_id_seq OWNED BY public.archetype_certificate_events.id;


--
-- Name: archetype_certificates; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.archetype_certificates (
    id bigint NOT NULL,
    archetype_key text NOT NULL,
    key_schema_version text NOT NULL,
    execution_fingerprint text NOT NULL,
    fingerprint_schema_version text NOT NULL,
    lifecycle_status text NOT NULL,
    status text NOT NULL,
    reason text,
    source_verifier_run_id text,
    source_run_at timestamp without time zone,
    source_config_version text,
    source_threshold_version text,
    contributing_seat_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    contributing_winner_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    first_observed_at timestamp without time zone DEFAULT now() NOT NULL,
    last_observed_at timestamp without time zone DEFAULT now() NOT NULL,
    last_real_signal_at timestamp without time zone,
    superseded_at timestamp without time zone,
    superseded_by_fingerprint text
);


--
-- Name: archetype_certificates_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.archetype_certificates_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: archetype_certificates_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.archetype_certificates_id_seq OWNED BY public.archetype_certificates.id;


--
-- Name: archetype_shadow_verdicts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.archetype_shadow_verdicts (
    id bigint NOT NULL,
    run_at timestamp without time zone DEFAULT now() NOT NULL,
    archetype_key text NOT NULL,
    live_strategy_id integer NOT NULL,
    winner_id uuid,
    instrument_root text,
    entry_mechanic text,
    bracket_band text,
    contract_scale text,
    pooled_matched integer,
    pooled_t0 integer,
    pooled_t1 integer,
    pooled_t2 integer,
    pooled_regimes integer,
    distinct_seats integer,
    pooled_t1_rate numeric,
    archetype_status text,
    seat_matched integer,
    seat_t0 integer,
    seat_t1 integer,
    seat_t1_rate numeric,
    seat_execution_status text,
    seat_edge_status text,
    inherited_status text,
    inherit_reason text,
    gold_gated boolean DEFAULT false,
    soak_outcome text,
    key_schema_version text,
    execution_fingerprint text,
    fingerprint_schema_version text
);


--
-- Name: archetype_shadow_verdicts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.archetype_shadow_verdicts_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: archetype_shadow_verdicts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.archetype_shadow_verdicts_id_seq OWNED BY public.archetype_shadow_verdicts.id;


--
-- Name: archetype_verdicts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.archetype_verdicts (
    archetype_key text NOT NULL,
    status text NOT NULL,
    pooled_matched integer NOT NULL,
    pooled_t0 integer NOT NULL,
    pooled_regimes integer NOT NULL,
    distinct_seats integer NOT NULL,
    verified_seats integer NOT NULL,
    every_contributor_t0_zero boolean NOT NULL,
    source_run_at timestamp without time zone NOT NULL,
    reason text,
    updated_at timestamp without time zone DEFAULT now() NOT NULL,
    key_schema_version text DEFAULT 'archetype-key/v1'::text NOT NULL,
    fingerprint_schema_version text DEFAULT 'execution-fingerprint/v1'::text NOT NULL,
    execution_fingerprint text NOT NULL,
    lifecycle_status text DEFAULT 'certifying'::text NOT NULL,
    source_verifier_run_id text,
    source_config_version text,
    source_threshold_version text,
    contributing_seat_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    contributing_winner_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    first_observed_at timestamp without time zone,
    last_observed_at timestamp without time zone,
    last_real_signal_at timestamp without time zone,
    CONSTRAINT archetype_verdicts_status_check CHECK ((status = ANY (ARRAY['archetype_verified'::text, 'archetype_unverified'::text])))
);


--
-- Name: bandit_live_feedback; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bandit_live_feedback (
    id integer NOT NULL,
    winner_id uuid NOT NULL,
    eval_date date NOT NULL,
    strategy_type_id text,
    instrument_id text,
    regime_id integer,
    mode character varying(10),
    beta_penalty double precision NOT NULL,
    arm_matched boolean DEFAULT false NOT NULL,
    reason text,
    applied_at timestamp without time zone DEFAULT now() NOT NULL
);


--
-- Name: bandit_live_feedback_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bandit_live_feedback_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bandit_live_feedback_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bandit_live_feedback_id_seq OWNED BY public.bandit_live_feedback.id;


--
-- Name: bandit_weights; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bandit_weights (
    id integer NOT NULL,
    strategy_type_id text,
    instrument_id text,
    regime_id integer,
    alpha real DEFAULT 1.0,
    beta real DEFAULT 1.0,
    total_trials integer DEFAULT 0,
    total_wins integer DEFAULT 0,
    last_updated timestamp without time zone DEFAULT now(),
    mode character varying(10) DEFAULT 'eval'::character varying
);


--
-- Name: bandit_weights_backup_20260130; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bandit_weights_backup_20260130 (
    id integer,
    strategy_type_id text,
    instrument_id text,
    regime_id integer,
    alpha real,
    beta real,
    total_trials integer,
    total_wins integer,
    last_updated timestamp without time zone
);


--
-- Name: bandit_weights_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bandit_weights_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bandit_weights_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bandit_weights_id_seq OWNED BY public.bandit_weights.id;


--
-- Name: bench_bypass_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bench_bypass_log (
    id integer NOT NULL,
    operator character varying(50) NOT NULL,
    reason text NOT NULL,
    winner_id uuid NOT NULL,
    firm character varying(50) NOT NULL,
    phase character varying(10) NOT NULL,
    target_account_name character varying(100),
    bypassed_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT bypass_phase_chk CHECK (((phase)::text = ANY (ARRAY[('eval'::character varying)::text, ('pa'::character varying)::text])))
);


--
-- Name: bench_bypass_log_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bench_bypass_log_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bench_bypass_log_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bench_bypass_log_id_seq OWNED BY public.bench_bypass_log.id;


--
-- Name: blowout_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.blowout_events (
    id integer NOT NULL,
    strategy_id integer NOT NULL,
    winner_id uuid NOT NULL,
    sim_account_id integer,
    firm character varying(50),
    reason text NOT NULL,
    cliff_pnl numeric,
    max_drawdown_threshold numeric,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: TABLE blowout_events; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.blowout_events IS 'Append-only durable cliff/blowout event log (issue #624). Producer: engine executor max_drawdown circuit breaker. Consumer: FindStrategy recent-blowout filter (dora-cc#211). Never UPDATE/DELETE.';


--
-- Name: COLUMN blowout_events.strategy_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.blowout_events.strategy_id IS 'live_strategies.id at cliff time (mutable; winner_id below is the immutable key).';


--
-- Name: COLUMN blowout_events.winner_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.blowout_events.winner_id IS 'The winner UUID that cliffed. Denormalized (NOT FK) so it survives the live_strategies.winner_id re-point overwrite and a winners-row change.';


--
-- Name: COLUMN blowout_events.firm; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.blowout_events.firm IS 'prop_farm_accounts.firm (real_firm) at cliff time; NULL for pure bench/sim seats. Denormalized so it survives an account purge.';


--
-- Name: COLUMN blowout_events.reason; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.blowout_events.reason IS 'Which breaker path tripped: max_drawdown_hit_disabling (in-memory effective_total) | max_drawdown_hit_disabling_real (real-account drawdown).';


--
-- Name: COLUMN blowout_events.cliff_pnl; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.blowout_events.cliff_pnl IS 'NEGATIVE drawdown value at breach: real-account drawdown (real path) or effective_total = total_pnl + historical_pnl (in-memory path).';


--
-- Name: COLUMN blowout_events.max_drawdown_threshold; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.blowout_events.max_drawdown_threshold IS 'POSITIVE max_drawdown limit that was breached (breach condition: cliff_pnl <= -max_drawdown_threshold); NULL when a real seat cliffed with a disarmed (NULL/0) max_drawdown.';


--
-- Name: blowout_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.blowout_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: blowout_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.blowout_events_id_seq OWNED BY public.blowout_events.id;


--
-- Name: campaign_activation_modes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.campaign_activation_modes (
    mode text NOT NULL,
    stage smallint NOT NULL,
    enabled boolean DEFAULT false NOT NULL,
    updated_at timestamp with time zone,
    updated_by text,
    rollback_procedure text,
    CONSTRAINT campaign_activation_modes_mode_known_check CHECK ((mode = ANY (ARRAY['catalog_report_only'::text, 'controller_observe_only'::text, 'controller_bounded_write'::text, 'controller_full_campaign'::text, 'remediation_judge_observe_only'::text, 'auto_file'::text, 'auto_patch_draft_pr'::text, 'auto_merge_classifier_infra'::text, 'auto_merge_sim_canary_executor'::text, 'full_automatic_rollout'::text]))),
    CONSTRAINT campaign_activation_modes_stage_range_check CHECK (((stage >= 1) AND (stage <= 10)))
);


--
-- Name: campaign_activation_transitions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.campaign_activation_transitions (
    id bigint NOT NULL,
    mode text NOT NULL,
    previous_enabled boolean NOT NULL,
    new_enabled boolean NOT NULL,
    actor text NOT NULL,
    reason text NOT NULL,
    rollback_procedure text NOT NULL,
    evidence jsonb NOT NULL,
    transitioned_at timestamp with time zone DEFAULT now() NOT NULL,
    rolled_back_from bigint,
    CONSTRAINT campaign_activation_transitions_actor_nonblank_check CHECK ((btrim(actor) <> ''::text)),
    CONSTRAINT campaign_activation_transitions_evidence_object_check CHECK ((jsonb_typeof(evidence) = 'object'::text)),
    CONSTRAINT campaign_activation_transitions_reason_nonblank_check CHECK ((btrim(reason) <> ''::text)),
    CONSTRAINT campaign_activation_transitions_rollback_proc_nonblank_check CHECK ((btrim(rollback_procedure) <> ''::text))
);


--
-- Name: campaign_activation_transitions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.campaign_activation_transitions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: campaign_activation_transitions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.campaign_activation_transitions_id_seq OWNED BY public.campaign_activation_transitions.id;


--
-- Name: campaign_safe_capacity_measurements; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.campaign_safe_capacity_measurements (
    id bigint NOT NULL,
    measured_at timestamp with time zone DEFAULT now() NOT NULL,
    window_start timestamp with time zone,
    window_end timestamp with time zone,
    enabled_bench_seats integer NOT NULL,
    peak_concurrent_fillers integer NOT NULL,
    fill_coverage_ratio numeric,
    verdict text NOT NULL,
    safe_capacity_ceiling integer,
    evidence jsonb NOT NULL,
    producer_version text DEFAULT 'capacity-measure/v1'::text NOT NULL,
    CONSTRAINT campaign_safe_capacity_measuremen_peak_concurrent_fillers_check CHECK ((peak_concurrent_fillers >= 0)),
    CONSTRAINT campaign_safe_capacity_measurements_check CHECK (((window_start IS NULL) OR (window_end IS NULL) OR (window_end >= window_start))),
    CONSTRAINT campaign_safe_capacity_measurements_check1 CHECK ((((verdict = 'proven'::text) AND (safe_capacity_ceiling IS NOT NULL)) OR ((verdict = 'unproven'::text) AND (safe_capacity_ceiling IS NULL)))),
    CONSTRAINT campaign_safe_capacity_measurements_check2 CHECK (((verdict = 'unproven'::text) OR (safe_capacity_ceiling = peak_concurrent_fillers))),
    CONSTRAINT campaign_safe_capacity_measurements_enabled_bench_seats_check CHECK ((enabled_bench_seats >= 0)),
    CONSTRAINT campaign_safe_capacity_measurements_evidence_check CHECK ((jsonb_typeof(evidence) = 'object'::text)),
    CONSTRAINT campaign_safe_capacity_measurements_fill_coverage_ratio_check CHECK (((fill_coverage_ratio IS NULL) OR (fill_coverage_ratio >= (0)::numeric))),
    CONSTRAINT campaign_safe_capacity_measurements_safe_capacity_ceiling_check CHECK (((safe_capacity_ceiling IS NULL) OR (safe_capacity_ceiling >= 0))),
    CONSTRAINT campaign_safe_capacity_measurements_verdict_check CHECK ((verdict = ANY (ARRAY['proven'::text, 'unproven'::text])))
);


--
-- Name: campaign_safe_capacity_measurements_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.campaign_safe_capacity_measurements_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: campaign_safe_capacity_measurements_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.campaign_safe_capacity_measurements_id_seq OWNED BY public.campaign_safe_capacity_measurements.id;


--
-- Name: canary_rollout_config; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canary_rollout_config (
    id smallint DEFAULT 1 NOT NULL,
    mode text DEFAULT 'observe'::text NOT NULL,
    max_actions_per_run integer DEFAULT 1 NOT NULL,
    slo_thresholds jsonb DEFAULT '{"max_fill_coverage": 1.0, "min_fill_coverage": 1.0, "min_distinct_sessions": 2, "min_observation_hours": 24, "min_real_fills_per_seat": 1, "required_detector_layer": "DB/fidelity", "max_new_fidelity_defects": 0}'::jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_by text DEFAULT 'migration:#1097-slice-4'::text NOT NULL,
    CONSTRAINT canary_rollout_config_id_check CHECK ((id = 1)),
    CONSTRAINT canary_rollout_config_max_actions_per_run_check CHECK (((max_actions_per_run >= 0) AND (max_actions_per_run <= 10))),
    CONSTRAINT canary_rollout_config_mode_check CHECK ((mode = ANY (ARRAY['observe'::text, 'bounded'::text]))),
    CONSTRAINT canary_rollout_config_slo_thresholds_check CHECK ((jsonb_typeof(slo_thresholds) = 'object'::text))
);


--
-- Name: canary_rollout_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canary_rollout_events (
    id bigint NOT NULL,
    event_hash text NOT NULL,
    feature_name text NOT NULL,
    action text NOT NULL,
    from_phase text,
    to_phase text,
    target_commit text NOT NULL,
    rollback_to_commit text NOT NULL,
    evidence jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT canary_rollout_events_action_check CHECK ((action = ANY (ARRAY['slo_pass'::text, 'slo_fail'::text, 'promote_stable'::text, 'rollback'::text, 'closure_blocked'::text, 'closure_ready'::text]))),
    CONSTRAINT canary_rollout_events_event_hash_check CHECK ((event_hash ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT canary_rollout_events_evidence_check CHECK ((jsonb_typeof(evidence) = 'object'::text)),
    CONSTRAINT canary_rollout_events_feature_name_check CHECK (((length(feature_name) >= 1) AND (length(feature_name) <= 128))),
    CONSTRAINT canary_rollout_events_from_phase_check CHECK (((from_phase IS NULL) OR (from_phase = ANY (ARRAY['disabled'::text, 'canary'::text, 'stable'::text])))),
    CONSTRAINT canary_rollout_events_rollback_to_commit_check CHECK ((rollback_to_commit ~ '^[0-9a-f]{7,64}$'::text)),
    CONSTRAINT canary_rollout_events_target_commit_check CHECK ((target_commit ~ '^[0-9a-f]{7,64}$'::text)),
    CONSTRAINT canary_rollout_events_to_phase_check CHECK (((to_phase IS NULL) OR (to_phase = ANY (ARRAY['disabled'::text, 'canary'::text, 'stable'::text]))))
);


--
-- Name: canary_rollout_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.canary_rollout_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: canary_rollout_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.canary_rollout_events_id_seq OWNED BY public.canary_rollout_events.id;


--
-- Name: forward_test_bench; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.forward_test_bench (
    id integer NOT NULL,
    winner_id uuid NOT NULL,
    firm character varying(50) NOT NULL,
    sim_account_id integer NOT NULL,
    status character varying(20) DEFAULT 'testing'::character varying NOT NULL,
    forward_score_pa numeric(6,3),
    forward_score_eval numeric(6,3),
    graduated_pa_at timestamp without time zone,
    graduated_eval_at timestamp without time zone,
    backtest_expectancy_per_trade numeric(12,4) NOT NULL,
    backtest_pa_score_at_enrollment numeric(12,2),
    backtest_eval_score_at_enrollment numeric(12,2),
    backtest_training_end_date date NOT NULL,
    expected_weekly_trades numeric(6,2),
    sim_trade_count integer DEFAULT 0 NOT NULL,
    sim_session_count integer DEFAULT 0 NOT NULL,
    sim_eligible_session_count integer DEFAULT 0 NOT NULL,
    last_fill_at timestamp without time zone,
    quarantine_events integer DEFAULT 0 NOT NULL,
    dll_breaches integer DEFAULT 0 NOT NULL,
    enrolled_at timestamp without time zone DEFAULT now() NOT NULL,
    retired_at timestamp without time zone,
    upstream_demoted_at timestamp without time zone,
    retire_reason character varying(50),
    firms text[] DEFAULT '{}'::text[] NOT NULL,
    verification_pin boolean DEFAULT false NOT NULL,
    enrollment_scope text DEFAULT 'diversified'::text NOT NULL,
    CONSTRAINT bench_retire_reason_chk CHECK (((retire_reason IS NULL) OR ((retire_reason)::text = ANY (ARRAY['decay'::text, 'timeout'::text, 'rule_violation'::text, 'quarantine'::text, 'upstream_demoted'::text, 'rotated_out'::text, 'cross_firm_collapse'::text, 'edge_rejected_post_verify'::text, 'allocator_release_certified'::text, 'allocator_replacement'::text, 'allocator_rollback'::text, 'over_capacity_reconcile'::text])))),
    CONSTRAINT bench_status_chk CHECK (((status)::text = ANY (ARRAY[('testing'::character varying)::text, ('graduated'::character varying)::text, ('retired'::character varying)::text, ('failed'::character varying)::text, ('re_evaluate'::character varying)::text]))),
    CONSTRAINT bench_terminal_has_reason CHECK ((((status)::text = ANY (ARRAY[('retired'::character varying)::text, ('failed'::character varying)::text])) = (retire_reason IS NOT NULL))),
    CONSTRAINT forward_test_bench_enrollment_scope_chk CHECK ((enrollment_scope = ANY (ARRAY['diversified'::text, 'coverage'::text])))
);


--
-- Name: live_strategies; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_strategies (
    id integer NOT NULL,
    winner_id uuid NOT NULL,
    sim_account_id integer NOT NULL,
    is_enabled boolean DEFAULT false,
    contract_size numeric DEFAULT 1.0,
    max_positions integer DEFAULT 1,
    session_start time without time zone,
    session_end time without time zone,
    trading_days character varying(20) DEFAULT 'Mon,Tue,Wed,Thu,Fri'::character varying,
    daily_loss_limit numeric,
    max_drawdown numeric,
    current_position integer DEFAULT 0,
    daily_pnl numeric DEFAULT 0,
    total_pnl numeric DEFAULT 0,
    last_signal_time timestamp without time zone,
    last_trade_date date,
    created_at timestamp without time zone DEFAULT now(),
    updated_at timestamp without time zone DEFAULT now(),
    orphan_quarantined_at timestamp without time zone,
    role character varying(20) DEFAULT 'live'::character varying NOT NULL,
    entry_timing_mode text DEFAULT 'signal_close'::text NOT NULL,
    historical_pnl numeric DEFAULT 0 NOT NULL,
    execution_status character varying DEFAULT 'pending'::character varying NOT NULL,
    execution_verified_at timestamp without time zone,
    t0_count integer DEFAULT 0 NOT NULL,
    t1_count integer DEFAULT 0 NOT NULL,
    t2_count integer DEFAULT 0 NOT NULL,
    matched_trades integer DEFAULT 0 NOT NULL,
    regime_buckets_covered integer DEFAULT 0 NOT NULL,
    pnl_gap numeric,
    fail_reason text,
    execution_evidence_reset_at timestamp without time zone,
    verification_pin boolean DEFAULT false NOT NULL,
    archetype_key text,
    archetype_status text,
    inherited_status text,
    l3_demoted_at timestamp without time zone,
    l3_demote_reason text,
    executor_revision text DEFAULT 'stable'::text NOT NULL,
    unmatched_bt integer,
    unmatched_live integer,
    CONSTRAINT live_strategies_canary_isolation_check CHECK ((NOT (((role)::text = 'live'::text) AND (executor_revision = 'canary'::text)))),
    CONSTRAINT live_strategies_entry_timing_mode_check CHECK ((entry_timing_mode = ANY (ARRAY['signal_close'::text, 'next_bar_open'::text]))),
    CONSTRAINT live_strategies_execution_status_chk CHECK (((execution_status)::text = ANY (ARRAY[('pending'::character varying)::text, ('verifying'::character varying)::text, ('execution_verified'::character varying)::text, ('exec_failed'::character varying)::text, ('quarantined'::character varying)::text, ('grandfathered'::character varying)::text]))),
    CONSTRAINT live_strategies_executor_revision_check CHECK ((executor_revision = ANY (ARRAY['stable'::text, 'canary'::text]))),
    CONSTRAINT live_strategies_fail_reason_chk CHECK ((((execution_status)::text <> 'exec_failed'::text) OR (fail_reason IS NOT NULL))),
    CONSTRAINT live_strategies_role_check CHECK (((role)::text = ANY (ARRAY[('live'::character varying)::text, ('bench'::character varying)::text, ('test'::character varying)::text]))),
    CONSTRAINT live_strategies_verified_at_chk CHECK ((((execution_status)::text <> 'execution_verified'::text) OR (execution_verified_at IS NOT NULL)))
);


--
-- Name: COLUMN live_strategies.historical_pnl; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.live_strategies.historical_pnl IS 'Issue #388: cumulative P&L carried across total_pnl resets (strategy switch / data refresh). Added to total_pnl for the max_drawdown breaker in src.live.risk.can_trade. Existing rows default to 0 (safe / no-op).';


--
-- Name: winner_firm_scores; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winner_firm_scores (
    id integer NOT NULL,
    winner_id uuid NOT NULL,
    firm character varying(50) NOT NULL,
    account_size integer NOT NULL,
    eval_pass_rate double precision,
    eval_avg_days double precision,
    eval_score double precision,
    pa_survival_rate double precision,
    pa_avg_cycles double precision,
    pa_avg_extracted double precision,
    pa_score double precision,
    contract_compatible boolean DEFAULT true,
    scored_at timestamp without time zone DEFAULT now(),
    data_end_timestamp timestamp without time zone,
    score_version smallint DEFAULT 1 NOT NULL,
    error_message text,
    scoring_duration_ms integer,
    news_safe boolean,
    news_pct_pnl double precision,
    news_n_trades_in_lockout integer,
    pa_consistency_violation_rate double precision,
    session_calendar_id text,
    session_calendar_version text,
    simulation_contract_version text,
    entry_window_version text,
    early_closes_version text,
    evaluation_expiry_version text,
    evaluation_expiry_days integer,
    payout_qualifying_rule_version text,
    payout_qualifying_days integer,
    payout_min_day_profit double precision
);


--
-- Name: COLUMN winner_firm_scores.pa_consistency_violation_rate; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.winner_firm_scores.pa_consistency_violation_rate IS 'Rate of payout-cycle attempts that violated the firm pa_consistency_threshold in the PA sim (issue #405). NULL = scored before version 6.';


--
-- Name: candidate_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.candidate_leaderboard AS
 WITH live_agg AS (
         SELECT ls.winner_id,
            (count(*))::integer AS live_seat_count,
            bool_or(((ls.execution_status)::text = 'execution_verified'::text)) AS any_execution_verified,
            bool_or(((ls.execution_status)::text = ANY ((ARRAY['exec_failed'::character varying, 'quarantined'::character varying])::text[]))) AS any_failed_or_quarantined
           FROM public.live_strategies ls
          GROUP BY ls.winner_id
        ), selected_ftb AS (
         SELECT DISTINCT ON (ftb.winner_id) ftb.winner_id,
            ftb.graduated_eval_at AS ft_graduated_eval_at,
            ftb.graduated_pa_at AS ft_graduated_pa_at,
            ftb.forward_score_eval AS ft_forward_score_eval,
            ftb.forward_score_pa AS ft_forward_score_pa,
            ftb.sim_trade_count AS ft_sim_trade_count,
            ftb.status AS ft_status
           FROM public.forward_test_bench ftb
          ORDER BY ftb.winner_id, (((ftb.status)::text IS DISTINCT FROM 'retired'::text) AND ((ftb.status)::text IS DISTINCT FROM 'failed'::text)) DESC, ftb.enrolled_at DESC
        ), base AS (
         SELECT w.id AS winner_id,
            wfs.firm,
            w.name AS winner_name,
            w.strategy_type_id,
            w.instrument_id,
            w.winner_mode,
            w.sl_floor_status,
            w.edge_status,
            r.profit_factor,
            r.max_drawdown,
            w.best_session,
            w.session_verdict_kind,
            w.session_grid_version,
            w.session_oos_pvalue,
            w.oos_trade_count,
            w.trades_per_tradeable_day,
            wfs.news_safe,
            wfs.news_pct_pnl,
            wfs.contract_compatible,
            wfs.eval_score,
            wfs.pa_score,
            wfs.account_size,
            wfs.eval_pass_rate,
            wfs.pa_survival_rate,
            wfs.eval_avg_days,
            wfs.pa_avg_cycles,
            wfs.scored_at,
            wfs.data_end_timestamp,
            ftb.ft_graduated_eval_at,
            ftb.ft_graduated_pa_at,
            ftb.ft_forward_score_eval,
            ftb.ft_forward_score_pa,
            ftb.ft_sim_trade_count,
            ftb.ft_status,
            COALESCE(la.live_seat_count, 0) AS live_seat_count,
            public.current_session_grid_version() AS current_grid_version,
            (w.session_grid_version IS DISTINCT FROM public.current_session_grid_version()) AS stale_session,
            (ftb.winner_id IS NOT NULL) AS has_forward_test_row,
            (la.winner_id IS NOT NULL) AS has_live_seat,
            COALESCE(la.any_execution_verified, false) AS any_execution_verified,
            COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
           FROM ((((public.winner_firm_scores wfs
             JOIN public.winners w ON ((w.id = wfs.winner_id)))
             JOIN public.runs r ON ((r.id = w.run_id)))
             LEFT JOIN live_agg la ON ((la.winner_id = w.id)))
             LEFT JOIN selected_ftb ftb ON ((ftb.winner_id = w.id)))
          WHERE ((w.status <> 'disqualified'::text) AND ((wfs.firm)::text <> 'apex'::text) AND ((w.sl_floor_status)::text = 'pass'::text) AND ((w.edge_status)::text IS DISTINCT FROM 'edge_rejected'::text) AND ((w.edge_status)::text IS DISTINCT FROM 'edge_rejected_final'::text))
        UNION ALL
         SELECT w.id AS winner_id,
            'apex'::character varying AS firm,
            w.name AS winner_name,
            w.strategy_type_id,
            w.instrument_id,
            w.winner_mode,
            w.sl_floor_status,
            w.edge_status,
            r.profit_factor,
            r.max_drawdown,
            w.best_session,
            w.session_verdict_kind,
            w.session_grid_version,
            w.session_oos_pvalue,
            w.oos_trade_count,
            w.trades_per_tradeable_day,
            true AS news_safe,
            NULL::double precision AS news_pct_pnl,
            true AS contract_compatible,
                CASE
                    WHEN ((w.winner_mode)::text = 'eval'::text) THEN COALESCE(r.optimization_score, w.apex_potential_score)
                    ELSE NULL::double precision
                END AS eval_score,
                CASE
                    WHEN ((w.winner_mode)::text = 'pa'::text) THEN COALESCE(r.optimization_score, w.apex_potential_score)
                    ELSE NULL::double precision
                END AS pa_score,
            50000 AS account_size,
            (w.apex_pass_rate)::double precision AS eval_pass_rate,
            NULL::double precision AS pa_survival_rate,
            (w.apex_avg_days)::double precision AS eval_avg_days,
            NULL::double precision AS pa_avg_cycles,
            w.fresh_score_at AS scored_at,
            w.fresh_data_end AS data_end_timestamp,
            ftb.ft_graduated_eval_at,
            ftb.ft_graduated_pa_at,
            ftb.ft_forward_score_eval,
            ftb.ft_forward_score_pa,
            ftb.ft_sim_trade_count,
            ftb.ft_status,
            COALESCE(la.live_seat_count, 0) AS live_seat_count,
            public.current_session_grid_version() AS current_grid_version,
            (w.session_grid_version IS DISTINCT FROM public.current_session_grid_version()) AS stale_session,
            (ftb.winner_id IS NOT NULL) AS has_forward_test_row,
            (la.winner_id IS NOT NULL) AS has_live_seat,
            COALESCE(la.any_execution_verified, false) AS any_execution_verified,
            COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
           FROM (((public.winners w
             JOIN public.runs r ON ((r.id = w.run_id)))
             LEFT JOIN live_agg la ON ((la.winner_id = w.id)))
             LEFT JOIN selected_ftb ftb ON ((ftb.winner_id = w.id)))
          WHERE ((w.status <> 'disqualified'::text) AND ((w.sl_floor_status)::text = 'pass'::text) AND ((w.edge_status)::text IS DISTINCT FROM 'edge_rejected'::text) AND ((w.edge_status)::text IS DISTINCT FROM 'edge_rejected_final'::text) AND ((w.winner_mode)::text = ANY ((ARRAY['eval'::character varying, 'pa'::character varying])::text[])) AND (COALESCE(r.optimization_score, w.apex_potential_score) IS NOT NULL) AND (COALESCE(r.optimization_score, w.apex_potential_score) > (0)::double precision))
        )
 SELECT winner_id,
    firm,
    winner_name,
    strategy_type_id,
    instrument_id,
    winner_mode,
    profit_factor,
    max_drawdown,
    best_session,
    session_verdict_kind,
    session_grid_version,
    session_oos_pvalue,
    oos_trade_count,
    trades_per_tradeable_day,
    news_safe,
    news_pct_pnl,
    contract_compatible,
    eval_score,
    pa_score,
    ft_graduated_eval_at,
    ft_graduated_pa_at,
    ft_forward_score_eval,
    ft_forward_score_pa,
    ft_sim_trade_count,
    ft_status,
    live_seat_count,
    current_grid_version,
    stale_session,
        CASE
            WHEN (session_verdict_kind IS NULL) THEN 'not_scored'::text
            WHEN (((session_verdict_kind)::text = 'discovered'::text) AND (stale_session IS FALSE)) THEN 'passed'::text
            WHEN (((session_verdict_kind)::text = 'discovered'::text) AND (stale_session IS TRUE)) THEN 'pending'::text
            ELSE 'failed'::text
        END AS gate_session,
        CASE
            WHEN (trades_per_tradeable_day IS NULL) THEN 'not_scored'::text
            WHEN (trades_per_tradeable_day >= (1.0)::double precision) THEN 'passed'::text
            ELSE 'failed'::text
        END AS gate_daily,
        CASE
            WHEN (has_forward_test_row IS FALSE) THEN 'not_scored'::text
            WHEN ((ft_graduated_eval_at IS NOT NULL) OR (ft_graduated_pa_at IS NOT NULL)) THEN 'passed'::text
            ELSE 'pending'::text
        END AS gate_forward_test,
        CASE
            WHEN (has_live_seat IS FALSE) THEN 'not_scored'::text
            WHEN (any_execution_verified IS TRUE) THEN 'passed'::text
            WHEN (any_failed_or_quarantined IS TRUE) THEN 'failed'::text
            ELSE 'pending'::text
        END AS gate_execution_verified,
        CASE
            WHEN (news_safe IS NULL) THEN 'not_scored'::text
            WHEN news_safe THEN 'passed'::text
            ELSE 'failed'::text
        END AS gate_news_safe,
        CASE
            WHEN (contract_compatible IS NULL) THEN 'not_scored'::text
            WHEN contract_compatible THEN 'passed'::text
            ELSE 'failed'::text
        END AS gate_contract_compatible,
    account_size,
    eval_pass_rate,
    pa_survival_rate,
    eval_avg_days,
    pa_avg_cycles,
    scored_at,
    data_end_timestamp,
    sl_floor_status,
    edge_status
   FROM base;


--
-- Name: VIEW candidate_leaderboard; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON VIEW public.candidate_leaderboard IS 'Issue #1460/#1486: deployable candidate surface; only winners with persisted sl_floor_status=pass and an edge_status other than edge_rejected/edge_rejected_final are included.';


--
-- Name: COLUMN candidate_leaderboard.scored_at; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.candidate_leaderboard.scored_at IS 'Score freshness timestamp. Non-Apex = winner_firm_scores.scored_at; Apex = winners.fresh_score_at.';


--
-- Name: COLUMN candidate_leaderboard.data_end_timestamp; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.candidate_leaderboard.data_end_timestamp IS 'Issue #941: freshness data_end source. Non-Apex = winner_firm_scores.data_end_timestamp; Apex = winners.fresh_data_end.';


--
-- Name: COLUMN candidate_leaderboard.edge_status; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.candidate_leaderboard.edge_status IS 'Issue #1486: winners.edge_status passthrough. The view default-EXCLUDES edge_rejected and edge_rejected_final, so surfaced values are discovered (not yet decided) or edge_validated — plus any future non-rejected literal, since the filter is a denylist.';


--
-- Name: category_summary; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.category_summary AS
 SELECT w.strategy_type_id,
    w.instrument_id,
    COALESCE(w.base_timeframe, (public.extract_timeframe(w.parameters))::character varying, '1m'::character varying) AS timeframe,
    count(*) AS variant_count,
    count(*) FILTER (WHERE ((w.refinement_status)::text = 'completed'::text)) AS refined_count,
    max(r.optimization_score) AS best_score,
    avg(r.optimization_score) AS avg_score,
    max(r.optimization_score) FILTER (WHERE ((w.winner_mode)::text = 'eval'::text)) AS phase1_score,
    (avg(r.apex_phase1_pr90) FILTER (WHERE ((w.winner_mode)::text = 'eval'::text)) * (100)::double precision) AS phase1_pass_rate,
    avg(r.apex_phase1_avg_days) FILTER (WHERE ((w.winner_mode)::text = 'eval'::text)) AS phase1_avg_days,
    max(r.optimization_score) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase2_score,
    (avg(r.apex_phase2_pr90) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) * (100)::double precision) AS phase2_pass_rate,
    avg(r.apex_phase2_avg_days) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase2_avg_days,
    max(r.optimization_score) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase3_score,
    (avg(r.apex_phase3_pr365) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) * (100)::double precision) AS phase3_pass_rate,
    avg(r.apex_phase3_avg_days) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase3_avg_days,
    (array_agg(w.id ORDER BY r.optimization_score DESC NULLS LAST) FILTER (WHERE ((w.winner_mode)::text = 'eval'::text)))[1] AS best_eval_winner_id,
    (array_agg(w.id ORDER BY r.optimization_score DESC NULLS LAST) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)))[1] AS best_pa_winner_id,
    (array_agg(w.id ORDER BY r.optimization_score DESC NULLS LAST))[1] AS best_winner_id,
    min(w.created_at) AS first_discovered,
    max(w.created_at) AS last_discovered
   FROM (public.winners w
     JOIN public.runs r ON ((r.id = w.run_id)))
  WHERE ((w.status <> ALL (ARRAY['disqualified'::text, 'archived'::text])) AND (r.optimization_score IS NOT NULL) AND (r.optimization_score > (0)::double precision) AND (w.winner_mode IS NOT NULL))
  GROUP BY w.strategy_type_id, w.instrument_id, COALESCE(w.base_timeframe, (public.extract_timeframe(w.parameters))::character varying, '1m'::character varying);


--
-- Name: category_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.category_leaderboard AS
 SELECT cs.strategy_type_id,
    cs.instrument_id,
    cs.timeframe,
    ((((cs.strategy_type_id || '|'::text) || cs.instrument_id) || '|'::text) || (cs.timeframe)::text) AS category_key,
    cs.variant_count,
    cs.refined_count,
    round((cs.best_score)::numeric, 2) AS best_score,
    round((cs.avg_score)::numeric, 2) AS avg_score,
    round((cs.phase1_score)::numeric, 2) AS phase1_score,
    round((cs.phase1_pass_rate)::numeric, 1) AS phase1_pass_rate,
    round((cs.phase1_avg_days)::numeric, 1) AS phase1_avg_days,
    round((cs.phase2_score)::numeric, 2) AS phase2_score,
    round((cs.phase2_pass_rate)::numeric, 1) AS phase2_pass_rate,
    round((cs.phase2_avg_days)::numeric, 1) AS phase2_avg_days,
    round((cs.phase3_score)::numeric, 2) AS phase3_score,
    round((cs.phase3_pass_rate)::numeric, 1) AS phase3_pass_rate,
    round((cs.phase3_avg_days)::numeric, 1) AS phase3_avg_days,
    cs.first_discovered,
    cs.last_discovered,
    COALESCE(cs.best_eval_winner_id, cs.best_winner_id) AS best_winner_id,
    cs.best_eval_winner_id,
    cs.best_pa_winner_id,
    w.name AS best_winner_name,
    w.parameters AS best_winner_params,
    w.apex_pass_rate,
    w.apex_phase,
    r.profit_factor,
    r.max_drawdown,
    COALESCE(w.refinement_status, 'pending'::character varying) AS refinement_status,
    pa_w.name AS best_pa_winner_name,
    pa_r.profit_factor AS pa_profit_factor,
    pa_r.max_drawdown AS pa_max_drawdown,
        CASE
            WHEN (cs.variant_count >= 50) THEN 'converged'::text
            WHEN (cs.variant_count >= 20) THEN 'confident'::text
            WHEN (cs.variant_count >= 5) THEN 'validated'::text
            ELSE 'emerging'::text
        END AS confidence_tier
   FROM ((((public.category_summary cs
     JOIN public.winners w ON ((w.id = COALESCE(cs.best_eval_winner_id, cs.best_winner_id))))
     JOIN public.runs r ON ((r.id = w.run_id)))
     LEFT JOIN public.winners pa_w ON ((pa_w.id = cs.best_pa_winner_id)))
     LEFT JOIN public.runs pa_r ON ((pa_r.id = pa_w.run_id)))
  WHERE (cs.best_score > (0)::double precision)
  ORDER BY cs.best_score DESC;


--
-- Name: category_summary_all; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.category_summary_all AS
 SELECT w.strategy_type_id,
    w.instrument_id,
    COALESCE(w.base_timeframe, (public.extract_timeframe(w.parameters))::character varying, '1m'::character varying) AS timeframe,
    count(*) AS variant_count,
    count(*) FILTER (WHERE ((w.refinement_status)::text = 'completed'::text)) AS refined_count,
    max(COALESCE(r.optimization_score, r.apex_potential_score)) AS best_score,
    avg(COALESCE(r.optimization_score, r.apex_potential_score)) AS avg_score,
    max(COALESCE(r.optimization_score, r.apex_potential_score)) FILTER (WHERE (((w.winner_mode)::text = 'eval'::text) OR (w.winner_mode IS NULL))) AS phase1_score,
    (avg(r.apex_phase1_pr90) FILTER (WHERE (((w.winner_mode)::text = 'eval'::text) OR (w.winner_mode IS NULL))) * (100)::double precision) AS phase1_pass_rate,
    avg(r.apex_phase1_avg_days) FILTER (WHERE (((w.winner_mode)::text = 'eval'::text) OR (w.winner_mode IS NULL))) AS phase1_avg_days,
    max(r.optimization_score) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase2_score,
    (avg(r.apex_phase2_pr90) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) * (100)::double precision) AS phase2_pass_rate,
    avg(r.apex_phase2_avg_days) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase2_avg_days,
    max(r.optimization_score) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase3_score,
    (avg(r.apex_phase3_pr365) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) * (100)::double precision) AS phase3_pass_rate,
    avg(r.apex_phase3_avg_days) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)) AS phase3_avg_days,
    (array_agg(w.id ORDER BY COALESCE(r.optimization_score, r.apex_potential_score) DESC NULLS LAST) FILTER (WHERE (((w.winner_mode)::text = 'eval'::text) OR (w.winner_mode IS NULL))))[1] AS best_eval_winner_id,
    (array_agg(w.id ORDER BY r.optimization_score DESC NULLS LAST) FILTER (WHERE ((w.winner_mode)::text = 'pa'::text)))[1] AS best_pa_winner_id,
    (array_agg(w.id ORDER BY COALESCE(r.optimization_score, r.apex_potential_score) DESC NULLS LAST))[1] AS best_winner_id,
    min(w.created_at) AS first_discovered,
    max(w.created_at) AS last_discovered
   FROM (public.winners w
     JOIN public.runs r ON ((r.id = w.run_id)))
  WHERE ((w.status <> 'disqualified'::text) AND ((r.optimization_score IS NOT NULL) OR (r.apex_potential_score IS NOT NULL)) AND (COALESCE(r.optimization_score, r.apex_potential_score) > (0)::double precision))
  GROUP BY w.strategy_type_id, w.instrument_id, COALESCE(w.base_timeframe, (public.extract_timeframe(w.parameters))::character varying, '1m'::character varying);


--
-- Name: category_leaderboard_all; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.category_leaderboard_all AS
 SELECT cs.strategy_type_id,
    cs.instrument_id,
    cs.timeframe,
    ((((cs.strategy_type_id || '|'::text) || cs.instrument_id) || '|'::text) || (cs.timeframe)::text) AS category_key,
    cs.variant_count,
    cs.refined_count,
    round((cs.best_score)::numeric, 2) AS best_score,
    round((cs.avg_score)::numeric, 2) AS avg_score,
    round((cs.phase1_score)::numeric, 2) AS phase1_score,
    round((cs.phase1_pass_rate)::numeric, 1) AS phase1_pass_rate,
    round((cs.phase1_avg_days)::numeric, 1) AS phase1_avg_days,
    round((cs.phase2_score)::numeric, 2) AS phase2_score,
    round((cs.phase2_pass_rate)::numeric, 1) AS phase2_pass_rate,
    round((cs.phase2_avg_days)::numeric, 1) AS phase2_avg_days,
    round((cs.phase3_score)::numeric, 2) AS phase3_score,
    round((cs.phase3_pass_rate)::numeric, 1) AS phase3_pass_rate,
    round((cs.phase3_avg_days)::numeric, 1) AS phase3_avg_days,
    cs.first_discovered,
    cs.last_discovered,
    COALESCE(cs.best_eval_winner_id, cs.best_winner_id) AS best_winner_id,
    cs.best_eval_winner_id,
    cs.best_pa_winner_id,
    w.name AS best_winner_name,
    w.parameters AS best_winner_params,
    w.apex_pass_rate,
    w.apex_phase,
    r.profit_factor,
    r.max_drawdown,
    COALESCE(w.refinement_status, 'pending'::character varying) AS refinement_status,
    pa_w.name AS best_pa_winner_name,
    pa_r.profit_factor AS pa_profit_factor,
    pa_r.max_drawdown AS pa_max_drawdown,
        CASE
            WHEN (cs.variant_count >= 50) THEN 'converged'::text
            WHEN (cs.variant_count >= 20) THEN 'confident'::text
            WHEN (cs.variant_count >= 5) THEN 'validated'::text
            ELSE 'emerging'::text
        END AS confidence_tier
   FROM ((((public.category_summary_all cs
     JOIN public.winners w ON ((w.id = COALESCE(cs.best_eval_winner_id, cs.best_winner_id))))
     JOIN public.runs r ON ((r.id = w.run_id)))
     LEFT JOIN public.winners pa_w ON ((pa_w.id = cs.best_pa_winner_id)))
     LEFT JOIN public.runs pa_r ON ((pa_r.id = pa_w.run_id)))
  WHERE (cs.best_score > (0)::double precision)
  ORDER BY cs.best_score DESC;


--
-- Name: daily_digest_deliveries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.daily_digest_deliveries (
    trading_date date NOT NULL,
    delivered_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    fingerprint text NOT NULL,
    part_count integer NOT NULL,
    CONSTRAINT daily_digest_deliveries_part_count_check CHECK ((part_count >= 1))
);


--
-- Name: daily_stats; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.daily_stats AS
 SELECT date(run_timestamp) AS date,
    count(*) AS runs,
    count(*) FILTER (WHERE (passed_filter = true)) AS winners,
    avg(execution_time_ms) AS avg_execution_ms
   FROM public.runs
  GROUP BY (date(run_timestamp))
  ORDER BY (date(run_timestamp)) DESC;


--
-- Name: eval_manual_overrides; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.eval_manual_overrides (
    id integer NOT NULL,
    account_id integer NOT NULL,
    peak_balance numeric NOT NULL,
    eval_pass_date date NOT NULL,
    firm_confirmation_url text,
    operator text DEFAULT 'cli'::text NOT NULL,
    notes text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: TABLE eval_manual_overrides; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.eval_manual_overrides IS 'Audit log for scripts/mark_eval_passed.py manual eval-pass claims (issue #341, parent #336).';


--
-- Name: COLUMN eval_manual_overrides.peak_balance; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.eval_manual_overrides.peak_balance IS 'Operator-asserted intraday peak balance (firm-side evidence).';


--
-- Name: COLUMN eval_manual_overrides.firm_confirmation_url; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.eval_manual_overrides.firm_confirmation_url IS 'URL to firm dashboard screenshot or other evidence of the peak.';


--
-- Name: COLUMN eval_manual_overrides.operator; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.eval_manual_overrides.operator IS 'Operator identity — defaults to "cli"; can be overridden via --operator flag.';


--
-- Name: eval_manual_overrides_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.eval_manual_overrides_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: eval_manual_overrides_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.eval_manual_overrides_id_seq OWNED BY public.eval_manual_overrides.id;


--
-- Name: evidence_velocity_actions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_actions (
    id bigint NOT NULL,
    plan_id bigint NOT NULL,
    action_key text NOT NULL,
    disposition text NOT NULL,
    classification text NOT NULL,
    live_strategy_id integer,
    winner_id uuid,
    fingerprint text,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    applied_at timestamp with time zone,
    outcome jsonb,
    rolled_back_at timestamp with time zone,
    CONSTRAINT evidence_velocity_actions_classification_check CHECK ((classification = ANY (ARRAY['no_counterfactual_signal'::text, 'signal_not_emitted'::text, 'expected_gate_block'::text, 'order_not_sent'::text, 'broker_not_filled'::text, 'fill_not_reconciled'::text, 'fidelity_failed'::text, 'healthy_accruing'::text, 'certified'::text, 'blocked_data'::text, 'unknown_degraded'::text]))),
    CONSTRAINT evidence_velocity_actions_disposition_check CHECK ((disposition = ANY (ARRAY['keep'::text, 'repair'::text, 'replace_candidate'::text, 'release_certified'::text, 'blocked'::text])))
);


--
-- Name: evidence_velocity_actions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evidence_velocity_actions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evidence_velocity_actions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evidence_velocity_actions_id_seq OWNED BY public.evidence_velocity_actions.id;


--
-- Name: evidence_velocity_applied_actions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_applied_actions (
    id bigint NOT NULL,
    action_id bigint NOT NULL,
    plan_id bigint NOT NULL,
    action_kind text NOT NULL,
    trading_date date DEFAULT CURRENT_DATE NOT NULL,
    old_live_strategy_id integer NOT NULL,
    old_winner_id uuid NOT NULL,
    old_sim_account_id integer NOT NULL,
    new_winner_id uuid,
    new_sim_account_id integer,
    action_fingerprint text NOT NULL,
    seat_changed boolean DEFAULT true NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL,
    rolled_back_at timestamp with time zone,
    CONSTRAINT evidence_velocity_applied_actions_action_kind_check CHECK ((action_kind = ANY (ARRAY['release_certified'::text, 'replace_candidate'::text])))
);


--
-- Name: evidence_velocity_applied_actions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evidence_velocity_applied_actions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evidence_velocity_applied_actions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evidence_velocity_applied_actions_id_seq OWNED BY public.evidence_velocity_applied_actions.id;


--
-- Name: evidence_velocity_baseline_audits_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evidence_velocity_baseline_audits_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evidence_velocity_baseline_audits_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evidence_velocity_baseline_audits_id_seq OWNED BY public.evidence_velocity_baseline_audits.id;


--
-- Name: evidence_velocity_campaign_reverse_check_results; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_campaign_reverse_check_results (
    id bigint NOT NULL,
    receipt_hash text NOT NULL,
    run_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    status text NOT NULL,
    plan_id bigint,
    checks jsonb NOT NULL,
    payload jsonb NOT NULL,
    producer_version text DEFAULT 'campaign-reverse-check/v1'::text NOT NULL,
    CONSTRAINT evidence_velocity_campaign_reverse_check_results_checks_check CHECK ((jsonb_typeof(checks) = 'array'::text)),
    CONSTRAINT evidence_velocity_campaign_reverse_check_results_payload_check CHECK ((jsonb_typeof(payload) = 'object'::text)),
    CONSTRAINT evidence_velocity_campaign_reverse_check_results_status_check CHECK ((status = ANY (ARRAY['healthy'::text, 'degraded'::text])))
);


--
-- Name: evidence_velocity_campaign_reverse_check_results_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evidence_velocity_campaign_reverse_check_results_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq OWNED BY public.evidence_velocity_campaign_reverse_check_results.id;


--
-- Name: evidence_velocity_plans; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_plans (
    id bigint NOT NULL,
    plan_hash text NOT NULL,
    mode text NOT NULL,
    generated_at timestamp with time zone DEFAULT now() NOT NULL,
    input_as_of timestamp with time zone NOT NULL,
    body jsonb NOT NULL,
    applied_at timestamp with time zone,
    rollback_manifest jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT evidence_velocity_plans_mode_check CHECK ((mode = ANY (ARRAY['observe'::text, 'bounded_write'::text, 'campaign'::text])))
);


--
-- Name: evidence_velocity_plans_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evidence_velocity_plans_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evidence_velocity_plans_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evidence_velocity_plans_id_seq OWNED BY public.evidence_velocity_plans.id;


--
-- Name: evidence_velocity_producer_freshness; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_producer_freshness (
    plan_id bigint NOT NULL,
    producer text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    is_fresh boolean NOT NULL,
    blockers jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT evidence_velocity_producer_freshness_producer_check CHECK ((producer = ANY (ARRAY['catalog'::text, 'archetype_verifier'::text, 'seat_evidence'::text])))
);


--
-- Name: evidence_velocity_repair_cycles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_repair_cycles (
    id bigint NOT NULL,
    execution_fingerprint text NOT NULL,
    defect_signature text NOT NULL,
    plan_id bigint NOT NULL,
    live_strategy_id integer NOT NULL,
    independently_verified_at timestamp with time zone NOT NULL,
    durable_issue_reference text NOT NULL,
    outcome text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evidence_velocity_repair_cycles_outcome_check CHECK ((outcome = ANY (ARRAY['verified_failed'::text, 'verified_fixed'::text, 'post_budget_rotation'::text])))
);


--
-- Name: evidence_velocity_repair_cycles_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evidence_velocity_repair_cycles_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evidence_velocity_repair_cycles_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evidence_velocity_repair_cycles_id_seq OWNED BY public.evidence_velocity_repair_cycles.id;


--
-- Name: evidence_velocity_rollback_manifests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_rollback_manifests (
    action_id bigint NOT NULL,
    applied_action_id bigint NOT NULL,
    before_state jsonb NOT NULL,
    after_state jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    rolled_back_at timestamp with time zone
);


--
-- Name: evidence_velocity_target_allocations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_target_allocations (
    plan_id bigint NOT NULL,
    target_id text NOT NULL,
    archetype_key text NOT NULL,
    execution_fingerprint text NOT NULL,
    priority numeric NOT NULL,
    lane smallint NOT NULL,
    winner_id uuid,
    sim_account_id integer,
    blocker text,
    reason text NOT NULL,
    CONSTRAINT evidence_velocity_target_allocations_blocker_known_check CHECK (((blocker IS NULL) OR (blocker = ANY (ARRAY['candidate_supply'::text, 'capacity'::text, 'research_cap'::text, 'lane_over_capacity'::text, 'firm_legality'::text, 'instrument_legality'::text, 'session_legality'::text, 'roll_legality'::text, 'stop_legality'::text, 'enrollment_legality'::text, 'zero_valid_candidate'::text, 'edge_legality'::text, 'inherited_same_fingerprint'::text, 'certified_exact'::text, 'blocked_data'::text])))),
    CONSTRAINT evidence_velocity_target_allocations_check CHECK (((winner_id IS NULL) = (sim_account_id IS NULL))),
    CONSTRAINT evidence_velocity_target_allocations_lane_check CHECK (((lane >= 1) AND (lane <= 4)))
);


--
-- Name: evidence_velocity_target_blockers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evidence_velocity_target_blockers (
    plan_id bigint NOT NULL,
    target_id text NOT NULL,
    blocker text NOT NULL,
    CONSTRAINT evidence_velocity_target_blockers_blocker_known_check CHECK ((blocker = ANY (ARRAY['candidate_supply'::text, 'capacity'::text, 'research_cap'::text, 'lane_over_capacity'::text, 'firm_legality'::text, 'instrument_legality'::text, 'session_legality'::text, 'roll_legality'::text, 'stop_legality'::text, 'enrollment_legality'::text, 'zero_valid_candidate'::text, 'edge_legality'::text, 'inherited_same_fingerprint'::text, 'certified_exact'::text, 'blocked_data'::text])))
);


--
-- Name: execution_fidelity_evidence_bundles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.execution_fidelity_evidence_bundles (
    id bigint NOT NULL,
    bundle_hash text NOT NULL,
    bundle_schema_version text NOT NULL,
    audit_date date NOT NULL,
    audit_run_ids jsonb NOT NULL,
    archetype_key text NOT NULL,
    execution_fingerprint text NOT NULL,
    fingerprint_schema_version text NOT NULL,
    category text NOT NULL,
    confidence text NOT NULL,
    evidence_gap_flags jsonb NOT NULL,
    live_strategy_id bigint NOT NULL,
    winner_id text NOT NULL,
    instrument_id text NOT NULL,
    session_semantics text NOT NULL,
    account_id text NOT NULL,
    source_versions jsonb NOT NULL,
    bundle jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT execution_fidelity_evidence_bu_fingerprint_schema_version_check CHECK ((fingerprint_schema_version = 'execution-fingerprint/v1'::text)),
    CONSTRAINT execution_fidelity_evidence_bundles_archetype_key_check CHECK ((length(archetype_key) > 0)),
    CONSTRAINT execution_fidelity_evidence_bundles_audit_run_ids_check CHECK (((jsonb_typeof(audit_run_ids) = 'object'::text) AND (audit_run_ids <> '{}'::jsonb))),
    CONSTRAINT execution_fidelity_evidence_bundles_bundle_check CHECK (((jsonb_typeof(bundle) = 'object'::text) AND (bundle ?& ARRAY['schema_version'::text, 'audit_date'::text, 'audit_run_ids'::text, 'archetype_key'::text, 'execution_fingerprint'::text, 'fingerprint_schema_version'::text, 'category'::text, 'confidence'::text, 'evidence_gap_flags'::text, 'identity'::text, 'counterfactual'::text, 'live_timeline'::text, 'referenced_rows'::text, 'source_versions'::text, 'history'::text, 'expected_vs_observed'::text]))),
    CONSTRAINT execution_fidelity_evidence_bundles_bundle_hash_check CHECK ((bundle_hash ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT execution_fidelity_evidence_bundles_bundle_schema_version_check CHECK ((bundle_schema_version = 'execution-fidelity-evidence/v1'::text)),
    CONSTRAINT execution_fidelity_evidence_bundles_category_check CHECK ((category = ANY (ARRAY['F_COPY_TRADE_PNL_DIVERGENCE'::text, 'F_BUG_PHANTOM_TRADES'::text, 'F_BUG_DIRECTION_MISMATCH'::text, 'F_BUG_EXTRA_TRADES'::text, 'F_BUG_PHANTOM_DB_FILL'::text, 'F_BUG_RACE_FILL_MISS'::text, 'F_BUG_ACCOUNT_COLLISION'::text, 'I_SUPPRESSION_DIVERGENCE'::text]))),
    CONSTRAINT execution_fidelity_evidence_bundles_confidence_check CHECK ((confidence = ANY (ARRAY['high'::text, 'medium'::text, 'low'::text]))),
    CONSTRAINT execution_fidelity_evidence_bundles_evidence_gap_flags_check CHECK ((jsonb_typeof(evidence_gap_flags) = 'array'::text)),
    CONSTRAINT execution_fidelity_evidence_bundles_execution_fingerprint_check CHECK ((execution_fingerprint ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT execution_fidelity_evidence_bundles_source_versions_check CHECK (((jsonb_typeof(source_versions) = 'object'::text) AND (source_versions ? 'executor_git_sha'::text) AND (source_versions ? 'module_blob_shas'::text)))
);


--
-- Name: execution_fidelity_evidence_bundles_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.execution_fidelity_evidence_bundles_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: execution_fidelity_evidence_bundles_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.execution_fidelity_evidence_bundles_id_seq OWNED BY public.execution_fidelity_evidence_bundles.id;


--
-- Name: executor_canary_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.executor_canary_events (
    id bigint NOT NULL,
    event_hash text,
    feature_name text,
    phase text,
    live_strategy_id bigint,
    executor_revision text,
    detail jsonb,
    created_at timestamp with time zone DEFAULT now()
);


--
-- Name: executor_canary_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.executor_canary_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: executor_canary_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.executor_canary_events_id_seq OWNED BY public.executor_canary_events.id;


--
-- Name: executor_feature_flags; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.executor_feature_flags (
    feature_name text NOT NULL,
    phase text DEFAULT 'disabled'::text NOT NULL,
    description text,
    target_commit text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_by text,
    CONSTRAINT executor_feature_flags_phase_check CHECK ((phase = ANY (ARRAY['disabled'::text, 'canary'::text, 'stable'::text])))
);


--
-- Name: family_param_ranges; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.family_param_ranges (
    id integer NOT NULL,
    family character varying(20) NOT NULL,
    strategy_type_id character varying(50),
    param_name character varying(50) NOT NULL,
    min_value double precision NOT NULL,
    max_value double precision NOT NULL,
    default_value double precision,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: family_param_ranges_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.family_param_ranges_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: family_param_ranges_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.family_param_ranges_id_seq OWNED BY public.family_param_ranges.id;


--
-- Name: family_stats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.family_stats (
    family character varying(20) NOT NULL,
    total_runs integer DEFAULT 0,
    total_winners integer DEFAULT 0,
    coverage_pct double precision DEFAULT 0.0,
    best_phase1_pr double precision DEFAULT 0.0,
    best_phase2_pr double precision DEFAULT 0.0,
    best_phase3_pr double precision DEFAULT 0.0,
    bandit_alpha double precision DEFAULT 1.0,
    bandit_beta double precision DEFAULT 1.0,
    last_updated timestamp without time zone DEFAULT now()
);


--
-- Name: fidelity_evaluator_calibrations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fidelity_evaluator_calibrations (
    id bigint NOT NULL,
    calibration_hash text NOT NULL,
    calibration_state text NOT NULL,
    labeled_count integer NOT NULL,
    false_positive_rate numeric,
    false_negative_rate numeric,
    slo jsonb NOT NULL,
    reason text NOT NULL,
    report jsonb NOT NULL,
    model_id text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT fidelity_evaluator_calibrations_calibration_hash_check CHECK ((calibration_hash ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT fidelity_evaluator_calibrations_calibration_state_check CHECK ((calibration_state = ANY (ARRAY['calibrated'::text, 'observe_only'::text]))),
    CONSTRAINT fidelity_evaluator_calibrations_false_negative_rate_check CHECK (((false_negative_rate >= (0)::numeric) AND (false_negative_rate <= (1)::numeric))),
    CONSTRAINT fidelity_evaluator_calibrations_false_positive_rate_check CHECK (((false_positive_rate >= (0)::numeric) AND (false_positive_rate <= (1)::numeric))),
    CONSTRAINT fidelity_evaluator_calibrations_labeled_count_check CHECK ((labeled_count >= 0)),
    CONSTRAINT fidelity_evaluator_calibrations_report_check CHECK ((jsonb_typeof(report) = 'object'::text)),
    CONSTRAINT fidelity_evaluator_calibrations_slo_check CHECK ((jsonb_typeof(slo) = 'object'::text))
);


--
-- Name: fidelity_evaluator_calibrations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.fidelity_evaluator_calibrations_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: fidelity_evaluator_calibrations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.fidelity_evaluator_calibrations_id_seq OWNED BY public.fidelity_evaluator_calibrations.id;


--
-- Name: fidelity_policy_decisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fidelity_policy_decisions (
    id bigint NOT NULL,
    decision_hash text NOT NULL,
    bundle_hash text NOT NULL,
    decision text NOT NULL,
    reasons jsonb NOT NULL,
    evaluator_verdict jsonb NOT NULL,
    calibration_state text NOT NULL,
    evidence jsonb NOT NULL,
    decided_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT fidelity_policy_decisions_bundle_hash_check CHECK ((bundle_hash ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT fidelity_policy_decisions_decision_check CHECK ((decision = ANY (ARRAY['approve'::text, 'block'::text]))),
    CONSTRAINT fidelity_policy_decisions_decision_hash_check CHECK ((decision_hash ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT fidelity_policy_decisions_evaluator_verdict_check CHECK ((jsonb_typeof(evaluator_verdict) = 'object'::text)),
    CONSTRAINT fidelity_policy_decisions_evidence_check CHECK ((jsonb_typeof(evidence) = 'object'::text)),
    CONSTRAINT fidelity_policy_decisions_reasons_check CHECK ((jsonb_typeof(reasons) = 'array'::text))
);


--
-- Name: fidelity_policy_decisions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.fidelity_policy_decisions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: fidelity_policy_decisions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.fidelity_policy_decisions_id_seq OWNED BY public.fidelity_policy_decisions.id;


--
-- Name: fill_detection_metrics; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fill_detection_metrics (
    id bigint NOT NULL,
    detected_at timestamp without time zone DEFAULT now() NOT NULL,
    live_order_id integer NOT NULL,
    strategy_id integer NOT NULL,
    instrument character varying NOT NULL,
    detect_method character varying NOT NULL,
    detect_lag_s double precision,
    db_poll_count integer,
    lag_from_placed_s double precision,
    fill_source character varying,
    CONSTRAINT fill_detection_metrics_detect_method_check CHECK (((detect_method)::text = ANY (ARRAY[('db'::character varying)::text, ('ct_rest'::character varying)::text])))
);


--
-- Name: TABLE fill_detection_metrics; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.fill_detection_metrics IS 'Issue #751: append-only per-fast-poll-detection record of #654 AC-3
     telemetry (detect_method, detect_lag_s, db_poll_count). One row per
     fast_poll_entry_fill_detected event. live_order_id joins live_orders.id /
     live_fills.live_order_id. Instrumentation only — written best-effort by the
     executor and never affecting order booking.';


--
-- Name: fill_detection_metrics_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.fill_detection_metrics_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: fill_detection_metrics_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.fill_detection_metrics_id_seq OWNED BY public.fill_detection_metrics.id;


--
-- Name: firm_hft_policy; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.firm_hft_policy (
    firm text NOT NULL,
    hft_allowed boolean DEFAULT true NOT NULL,
    note text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: TABLE firm_hft_policy; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.firm_hft_policy IS 'Per-firm HFT deploy policy (#761 C). hft_allowed=FALSE blocks HFT-class strategies from promoting onto that firm at promotion_cap_block_reason(). Default allow-all; a missing row also = allowed.';


--
-- Name: firm_instrument_policy; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.firm_instrument_policy (
    firm text NOT NULL,
    symbol text NOT NULL,
    state text DEFAULT 'disallowed'::text NOT NULL,
    provenance text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT firm_instrument_policy_state_chk CHECK ((state = 'disallowed'::text))
);


--
-- Name: TABLE firm_instrument_policy; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.firm_instrument_policy IS 'Per-firm instrument bans (#1324) — the DISALLOWED cells of the #698 matrix that instruments.active cannot express (globally active, legal elsewhere, banned on THIS firm). Seeded from firm_instrument_matrix.per_firm_disallowed_cells(); a drift test pins the two together. Enforced at firm_instrument_block_reason(), which promotion_cap_block_reason() and bench enrollment both call. Absence of a row = no known ban (UNKNOWN), which does NOT block.';


--
-- Name: COLUMN firm_instrument_policy.symbol; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.firm_instrument_policy.symbol IS 'Base symbol, uppercase, continuous-contract suffix stripped (ZN, not ZN.v.0) — matches firm_instrument_matrix.base_symbol().';


--
-- Name: firm_score_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.firm_score_runs (
    id integer NOT NULL,
    started_at timestamp without time zone DEFAULT now() NOT NULL,
    finished_at timestamp without time zone,
    scored integer DEFAULT 0,
    errors integer DEFAULT 0,
    skipped integer DEFAULT 0,
    time_budget_hit boolean DEFAULT false,
    unscored_remaining integer,
    data_end_timestamp timestamp without time zone,
    run_mode character varying(20) DEFAULT 'nightly'::character varying,
    notes text
);


--
-- Name: firm_score_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.firm_score_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: firm_score_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.firm_score_runs_id_seq OWNED BY public.firm_score_runs.id;


--
-- Name: forward_test_bench_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.forward_test_bench_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: forward_test_bench_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.forward_test_bench_id_seq OWNED BY public.forward_test_bench.id;


--
-- Name: forward_test_config; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.forward_test_config (
    firm character varying(50) NOT NULL,
    target_bench_size integer DEFAULT 5 NOT NULL,
    target_pa_slots integer DEFAULT 3 NOT NULL,
    target_eval_slots integer DEFAULT 2 NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    notes text,
    created_at timestamp without time zone DEFAULT now(),
    updated_at timestamp without time zone DEFAULT now(),
    CONSTRAINT bench_slot_split_check CHECK (((target_pa_slots + target_eval_slots) <= target_bench_size))
);


--
-- Name: frequency_distribution; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.frequency_distribution AS
 SELECT
        CASE
            WHEN (trades_per_tradeable_day >= (2.0)::double precision) THEN 'high_frequency'::text
            WHEN (trades_per_tradeable_day >= (1.0)::double precision) THEN 'daily'::text
            WHEN (trades_per_tradeable_day >= (0.5)::double precision) THEN 'every_other_day'::text
            WHEN (trades_per_tradeable_day >= (0.2)::double precision) THEN 'weekly'::text
            ELSE 'very_low_frequency'::text
        END AS frequency_category,
    count(*) AS run_count,
    avg(phase1_score) AS avg_phase1_score,
    avg(phase2_score) AS avg_phase2_score,
    avg(phase3_score) AS avg_phase3_score,
    avg(apex_potential_score) AS avg_apex_score
   FROM public.runs
  WHERE (trades_per_tradeable_day IS NOT NULL)
  GROUP BY
        CASE
            WHEN (trades_per_tradeable_day >= (2.0)::double precision) THEN 'high_frequency'::text
            WHEN (trades_per_tradeable_day >= (1.0)::double precision) THEN 'daily'::text
            WHEN (trades_per_tradeable_day >= (0.5)::double precision) THEN 'every_other_day'::text
            WHEN (trades_per_tradeable_day >= (0.2)::double precision) THEN 'weekly'::text
            ELSE 'very_low_frequency'::text
        END
  ORDER BY (avg(apex_potential_score)) DESC;


--
-- Name: ft_pipeline_config; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ft_pipeline_config (
    id boolean DEFAULT true NOT NULL,
    invariant_enforced boolean DEFAULT true NOT NULL,
    grandfather_cutover_at timestamp without time zone,
    notes text,
    updated_at timestamp without time zone DEFAULT now() NOT NULL,
    grandfather_ttl_days integer DEFAULT 60 NOT NULL,
    l3_monitor_autodemote_enabled boolean DEFAULT true NOT NULL,
    l3_fleet_match_rate_sla numeric DEFAULT 0.50 NOT NULL,
    l2_gate_tighten_multiplier numeric DEFAULT 1.0 NOT NULL,
    CONSTRAINT ft_pipeline_config_grandfather_ttl_days_chk CHECK (((grandfather_ttl_days >= 0) AND (grandfather_ttl_days <= 36500))),
    CONSTRAINT ft_pipeline_config_id_check CHECK (id)
);


--
-- Name: global_stats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.global_stats (
    key character varying NOT NULL,
    value_int integer,
    value_float double precision,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP
);


--
-- Name: health_check_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.health_check_runs (
    id integer NOT NULL,
    check_type text NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    status text NOT NULL,
    total_steps integer,
    passed_steps integer,
    failed_steps integer,
    failed_step_names text[],
    summary text,
    full_report jsonb,
    invoked_by text
);


--
-- Name: health_check_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.health_check_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: health_check_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.health_check_runs_id_seq OWNED BY public.health_check_runs.id;


--
-- Name: instrument_roll_calendar; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.instrument_roll_calendar (
    id bigint NOT NULL,
    instrument_id text NOT NULL,
    roll_date date NOT NULL,
    contract_month character varying(8),
    source text DEFAULT 'hardcoded_v1'::text NOT NULL,
    notes text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: instrument_roll_calendar_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.instrument_roll_calendar_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: instrument_roll_calendar_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.instrument_roll_calendar_id_seq OWNED BY public.instrument_roll_calendar.id;


--
-- Name: instruments; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.instruments (
    id text NOT NULL,
    symbol text NOT NULL,
    databento_symbol text,
    tick_size real NOT NULL,
    tick_value real NOT NULL,
    point_value real NOT NULL,
    fee real NOT NULL,
    slippage_ticks integer NOT NULL,
    slippage_pessimistic_ticks integer NOT NULL,
    default_regime text,
    description text,
    metadata jsonb DEFAULT '{}'::jsonb,
    active boolean DEFAULT true,
    created_at timestamp without time zone DEFAULT now(),
    updated_at timestamp without time zone DEFAULT now(),
    family character varying(20),
    family_order integer DEFAULT 0,
    tradovate_symbol character varying(20),
    next_roll_date date
);


--
-- Name: instrument_sl_floor; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.instrument_sl_floor AS
 SELECT id AS instrument_id,
    GREATEST(4, (ceil((2.0 * ((slippage_pessimistic_ticks + 1))::numeric)))::integer) AS min_sl_ticks
   FROM public.instruments i
  WHERE (slippage_pessimistic_ticks IS NOT NULL);


--
-- Name: VIEW instrument_sl_floor; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON VIEW public.instrument_sl_floor IS 'Issue #653: per-instrument minimum stop-loss floor (ticks) = GREATEST(4, ceil(2*(slippage_pessimistic_ticks+1))). Single source of truth for the RTH deploy gate (refresh_bench enroll/promote), the live-trading-check.sh Gate 14 canary, and discovery. A winner with sl_ticks below its instrument floor is un-deployable (stop-through-market reject risk). Absent row => floor unknown => fail-closed.';


--
-- Name: instruments_active_backup; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.instruments_active_backup (
    id text,
    symbol text,
    active boolean
);


--
-- Name: l3_fidelity_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.l3_fidelity_events (
    id bigint NOT NULL,
    ts timestamp without time zone DEFAULT now() NOT NULL,
    live_strategy_id integer,
    winner_id uuid,
    verdict character varying NOT NULL,
    action character varying NOT NULL,
    t0_count integer,
    t1_count integer,
    t2_count integer,
    matched_trades integer,
    coverage numeric,
    reason text,
    CONSTRAINT l3_fidelity_events_action_check CHECK (((action)::text = ANY (ARRAY[('observed'::character varying)::text, ('demoted'::character varying)::text, ('deferred_open_position'::character varying)::text, ('skipped'::character varying)::text, ('healthy'::character varying)::text, ('sla_breach'::character varying)::text, ('config_error'::character varying)::text, ('assignment_blocked'::character varying)::text])))
);


--
-- Name: l3_fidelity_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.l3_fidelity_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: l3_fidelity_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.l3_fidelity_events_id_seq OWNED BY public.l3_fidelity_events.id;


--
-- Name: live_bars; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_bars (
    instrument_id text NOT NULL,
    timeframe text NOT NULL,
    bar_start_utc timestamp with time zone NOT NULL,
    open double precision NOT NULL,
    high double precision NOT NULL,
    low double precision NOT NULL,
    close double precision NOT NULL,
    volume bigint NOT NULL,
    captured_at timestamp with time zone DEFAULT now() NOT NULL,
    executor_version text NOT NULL,
    CONSTRAINT live_bars_ohlc_ordered CHECK (((low <= open) AND (low <= close) AND (high >= open) AND (high >= close) AND (high >= low))),
    CONSTRAINT live_bars_timeframe_known CHECK ((timeframe = ANY (ARRAY['1m'::text, '5m'::text, '15m'::text, '30m'::text, '1h'::text, '4h'::text, '1d'::text]))),
    CONSTRAINT live_bars_volume_nonneg CHECK ((volume >= 0))
);


--
-- Name: TABLE live_bars; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.live_bars IS 'Raw OHLCV bars captured live from IBKR feed. Used for live-vs-backtest drift diff (issue #309). Idempotent UPSERT keyed on (instrument_id, timeframe, bar_start_utc).';


--
-- Name: COLUMN live_bars.bar_start_utc; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.live_bars.bar_start_utc IS 'UTC start of the bar interval. A 1m bar [T, T+60s) is keyed by T.';


--
-- Name: COLUMN live_bars.captured_at; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.live_bars.captured_at IS 'Wall-clock UTC at INSERT. captured_at - bar_start_utc is the write lag.';


--
-- Name: COLUMN live_bars.executor_version; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.live_bars.executor_version IS 'Free-form executor version tag at write time (e.g. "V5.2.4-live-bars"). Lets the diff script attribute drift to specific deploys.';


--
-- Name: live_fills; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_fills (
    id integer NOT NULL,
    live_order_id integer NOT NULL,
    tradovate_fill_id integer,
    quantity integer NOT NULL,
    price numeric NOT NULL,
    fee numeric DEFAULT 0,
    filled_at timestamp without time zone DEFAULT now(),
    receipt_key text
);


--
-- Name: live_fills_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.live_fills_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: live_fills_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.live_fills_id_seq OWNED BY public.live_fills.id;


--
-- Name: live_orders; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_orders (
    id integer NOT NULL,
    live_strategy_id integer NOT NULL,
    tradovate_order_id bigint,
    contract_symbol character varying(20) NOT NULL,
    action character varying(10) NOT NULL,
    order_type character varying(20) NOT NULL,
    quantity integer NOT NULL,
    price numeric,
    stop_price numeric,
    status character varying(20) DEFAULT 'Pending'::character varying NOT NULL,
    filled_quantity integer DEFAULT 0,
    avg_fill_price numeric,
    created_at timestamp without time zone DEFAULT now(),
    filled_at timestamp without time zone,
    cancelled_at timestamp without time zone,
    signal_reason text,
    error_message text,
    entry_timing_mode text,
    effective_account text
);


--
-- Name: COLUMN live_orders.entry_timing_mode; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.live_orders.entry_timing_mode IS 'v5.2.3 / issue #320: per-fill snapshot of strategy.entry_timing_mode at order creation time. NULL on legacy rows pre-deploy (backfilled to signal_close). Immutable after INSERT — the A/B report groups by this column instead of live_strategies.entry_timing_mode to defeat mid-window-flip re-attribution.';


--
-- Name: live_orders_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.live_orders_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: live_orders_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.live_orders_id_seq OWNED BY public.live_orders.id;


--
-- Name: live_positions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_positions (
    id integer NOT NULL,
    live_strategy_id integer NOT NULL,
    contract_symbol character varying(20) NOT NULL,
    quantity integer NOT NULL,
    avg_entry_price numeric NOT NULL,
    current_price numeric,
    unrealized_pnl numeric DEFAULT 0,
    stop_order_id text,
    take_profit_order_id text,
    opened_at timestamp without time zone DEFAULT now(),
    closed_at timestamp without time zone,
    realized_pnl numeric,
    entry_v0_mark double precision,
    entry_suspect boolean,
    effective_account text
);


--
-- Name: live_positions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.live_positions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: live_positions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.live_positions_id_seq OWNED BY public.live_positions.id;


--
-- Name: live_risk_block_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_risk_block_events (
    live_strategy_id integer NOT NULL,
    session_date date NOT NULL,
    reason text NOT NULL,
    block_count bigint DEFAULT 0 NOT NULL,
    first_blocked_at timestamp without time zone NOT NULL,
    last_blocked_at timestamp without time zone NOT NULL,
    CONSTRAINT live_risk_block_events_block_count_check CHECK ((block_count >= 0)),
    CONSTRAINT live_risk_block_events_reason_check CHECK ((length(reason) > 0)),
    CONSTRAINT live_risk_block_events_time_order_check CHECK ((last_blocked_at >= first_blocked_at))
);


--
-- Name: live_strategies_audit; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.live_strategies_audit (
    id bigint NOT NULL,
    operation text NOT NULL,
    txid bigint NOT NULL,
    session_user_name text NOT NULL,
    application_name text,
    client_addr inet,
    row_id integer NOT NULL,
    winner_id uuid,
    sim_account_id integer,
    changed_columns text[],
    before_state jsonb,
    after_state jsonb,
    changed_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT live_strategies_audit_operation_check CHECK ((operation = ANY (ARRAY['UPDATE'::text, 'INSERT'::text, 'DELETE'::text])))
);


--
-- Name: live_strategies_audit_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.live_strategies_audit_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: live_strategies_audit_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.live_strategies_audit_id_seq OWNED BY public.live_strategies_audit.id;


--
-- Name: live_strategies_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.live_strategies_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: live_strategies_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.live_strategies_id_seq OWNED BY public.live_strategies.id;


--
-- Name: nt_account_snapshots; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.nt_account_snapshots (
    id bigint NOT NULL,
    account_name character varying(100) NOT NULL,
    cash_value numeric(12,2) NOT NULL,
    net_liquidation numeric(12,2) NOT NULL,
    realized_pnl numeric(12,2),
    unrealized_pnl numeric(12,2),
    buying_power numeric(12,2),
    observed_at timestamp with time zone NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: nt_account_snapshots_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.nt_account_snapshots_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: nt_account_snapshots_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.nt_account_snapshots_id_seq OWNED BY public.nt_account_snapshots.id;


--
-- Name: nt_executions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.nt_executions (
    id integer NOT NULL,
    execution_id text NOT NULL,
    order_id text,
    account text NOT NULL,
    instrument text NOT NULL,
    side text NOT NULL,
    price numeric NOT NULL,
    quantity integer NOT NULL,
    nt_time timestamp with time zone NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    raw_json jsonb,
    matched_order_id integer,
    matched_position_id integer,
    reconciled_at timestamp with time zone,
    classification text,
    entry_timing_mode text,
    native_execution_id text
);


--
-- Name: COLUMN nt_executions.entry_timing_mode; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.nt_executions.entry_timing_mode IS 'v5.2.3 / issue #320: copied from live_orders.entry_timing_mode by the NT-webhook reconciler when an execution is matched to an order (classification=matched_order or partial_fill on a matched-order parent). NULL for unmatched executions (mirror fills, position-only matches, pre-deploy legacy rows). The A/B report fill-side cohort filters on entry_timing_mode IS NOT NULL to ignore the NULL bucket.';


--
-- Name: nt_executions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.nt_executions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: nt_executions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.nt_executions_id_seq OWNED BY public.nt_executions.id;


--
-- Name: nt_rejection_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.nt_rejection_events (
    id integer NOT NULL,
    strategy_id integer,
    sim_account text,
    follower_account text,
    instrument text,
    event_type text NOT NULL,
    sim_pos integer,
    follower_pos integer,
    reason text,
    action_taken text,
    detected_at timestamp without time zone DEFAULT now() NOT NULL
);


--
-- Name: nt_rejection_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.nt_rejection_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: nt_rejection_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.nt_rejection_events_id_seq OWNED BY public.nt_rejection_events.id;


--
-- Name: canonical_feed_health_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_feed_health_state (
    singleton boolean DEFAULT true NOT NULL,
    maintenance_mode boolean DEFAULT true NOT NULL,
    healthy_streak integer DEFAULT 0 NOT NULL,
    last_blocked_at timestamp with time zone,
    last_recovered_at timestamp with time zone,
    last_transition text,
    ralph_ibkr_reference_at timestamp with time zone,
    nt_heartbeat_at timestamp with time zone,
    nt_last_tick_at timestamp with time zone,
    fixed_delay_observed_at timestamp with time zone,
    certification_observed_at timestamp with time zone,
    reasons jsonb DEFAULT '[]'::jsonb NOT NULL,
    predicate_evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    evaluated_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT canonical_feed_health_state_pkey PRIMARY KEY (singleton),
    CONSTRAINT canonical_feed_health_state_singleton_check CHECK (singleton),
    CONSTRAINT canonical_feed_health_state_healthy_streak_check CHECK (healthy_streak >= 0),
    CONSTRAINT canonical_feed_health_state_transition_check CHECK ((last_transition IS NULL) OR (last_transition = ANY (ARRAY['blocked'::text, 'recovered'::text]))),
    CONSTRAINT canonical_feed_health_state_reasons_check CHECK (jsonb_typeof(reasons) = 'array'::text),
    CONSTRAINT canonical_feed_health_state_evidence_check CHECK (jsonb_typeof(predicate_evidence) = 'object'::text)
);

-- Name: canonical_contract_certifications; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_contract_certifications (
    id bigint NOT NULL,
    live_strategy_id integer NOT NULL,
    contract_symbol text NOT NULL,
    status text NOT NULL,
    certified_at timestamp with time zone NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT canonical_contract_certifications_pkey PRIMARY KEY (id),
    CONSTRAINT canonical_contract_certifications_contract_check CHECK (btrim(contract_symbol) <> ''::text),
    CONSTRAINT canonical_contract_certifications_status_check CHECK (status = ANY (ARRAY['pass'::text, 'fail'::text])),
    CONSTRAINT canonical_contract_certifications_evidence_check CHECK (jsonb_typeof(evidence) = 'object'::text)
);

CREATE SEQUENCE public.canonical_contract_certifications_id_seq START WITH 1 INCREMENT BY 1 NO MINVALUE NO MAXVALUE CACHE 1;
ALTER SEQUENCE public.canonical_contract_certifications_id_seq OWNED BY public.canonical_contract_certifications.id;
ALTER TABLE ONLY public.canonical_contract_certifications ALTER COLUMN id SET DEFAULT nextval('public.canonical_contract_certifications_id_seq'::regclass);
CREATE INDEX idx_canonical_contract_certifications_latest ON public.canonical_contract_certifications USING btree (live_strategy_id, contract_symbol, certified_at DESC, id DESC);

-- Name: nt_tick_heartbeats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.nt_tick_heartbeats (
    id bigint NOT NULL,
    instrument character varying(100) NOT NULL,
    last_tick_utc timestamp with time zone NOT NULL,
    tick_count bigint,
    source character varying(40),
    provider character varying(40),
    raw_json jsonb,
    received_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: nt_tick_heartbeats_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.nt_tick_heartbeats_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: nt_tick_heartbeats_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.nt_tick_heartbeats_id_seq OWNED BY public.nt_tick_heartbeats.id;


--
-- Name: optimizer_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.optimizer_state (
    id integer NOT NULL,
    strategy_type_id text,
    instrument_id text,
    regime_id integer,
    model_pickle bytea,
    observation_count integer DEFAULT 0,
    best_score real,
    best_params jsonb,
    exhausted boolean DEFAULT false,
    last_updated timestamp without time zone DEFAULT now(),
    mode character varying(10) DEFAULT 'eval'::character varying
);


--
-- Name: optimizer_state_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.optimizer_state_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: optimizer_state_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.optimizer_state_id_seq OWNED BY public.optimizer_state.id;


--
-- Name: overall_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.overall_leaderboard AS
 SELECT id,
    strategy_type_id,
    instrument_id,
    parameters,
    phase1_score,
    phase2_score,
    phase3_score,
    optimization_score,
    dsr_confidence,
    sharpe_ratio,
    net_profit,
    run_timestamp,
    rank() OVER (ORDER BY optimization_score DESC) AS overall_rank
   FROM public.runs r
  WHERE ((optimization_score IS NOT NULL) AND (optimization_score > (0)::double precision));


--
-- Name: payout_eligibility_snapshots; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.payout_eligibility_snapshots (
    id integer NOT NULL,
    account_id integer NOT NULL,
    snapshot_date date NOT NULL,
    verdict character varying(24) NOT NULL,
    withdrawable_amount numeric,
    payout_ordinal integer,
    total_profit numeric,
    max_day_profit numeric,
    max_day_date date,
    consistency_ratio numeric,
    consistency_threshold numeric,
    qualifying_days integer,
    qualifying_days_required integer,
    buffer_above_floor numeric,
    binding_constraint character varying(48),
    binding_constraint_detail text,
    next_eligible_date date,
    data_quality_flags text[],
    computed_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT payout_eligibility_snapshots_verdict_check CHECK (((verdict)::text = ANY ((ARRAY['eligible'::character varying, 'not_eligible'::character varying, 'cannot_determine'::character varying])::text[])))
);


--
-- Name: payout_eligibility_snapshots_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.payout_eligibility_snapshots_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: payout_eligibility_snapshots_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.payout_eligibility_snapshots_id_seq OWNED BY public.payout_eligibility_snapshots.id;


--
-- Name: phase1_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.phase1_leaderboard AS
 SELECT id,
    strategy_type_id,
    instrument_id,
    parameters,
    phase1_score,
    sharpe_ratio,
    net_profit,
    apex_phase1_pr90,
    apex_phase1_avg_days,
    run_timestamp,
    rank() OVER (PARTITION BY instrument_id ORDER BY phase1_score DESC) AS instrument_rank,
    rank() OVER (ORDER BY phase1_score DESC) AS global_rank
   FROM public.runs r
  WHERE ((phase1_score IS NOT NULL) AND (phase1_score > (0)::double precision));


--
-- Name: phase2_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.phase2_leaderboard AS
 SELECT id,
    strategy_type_id,
    instrument_id,
    parameters,
    phase2_score,
    sharpe_ratio,
    net_profit,
    apex_phase2_pr90,
    apex_phase2_avg_days,
    apex_phase2_consistency_margin,
    run_timestamp,
    rank() OVER (PARTITION BY instrument_id ORDER BY phase2_score DESC) AS instrument_rank,
    rank() OVER (ORDER BY phase2_score DESC) AS global_rank
   FROM public.runs r
  WHERE ((phase2_score IS NOT NULL) AND (phase2_score > (0)::double precision));


--
-- Name: phase3_leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.phase3_leaderboard AS
 SELECT id,
    strategy_type_id,
    instrument_id,
    parameters,
    phase3_score,
    sharpe_ratio,
    net_profit,
    apex_phase3_pr365,
    apex_phase3_avg_days,
    apex_phase3_mini_cycles,
    apex_phase3_consistency_margin,
    run_timestamp,
    rank() OVER (PARTITION BY instrument_id ORDER BY phase3_score DESC) AS instrument_rank,
    rank() OVER (ORDER BY phase3_score DESC) AS global_rank
   FROM public.runs r
  WHERE ((phase3_score IS NOT NULL) AND (phase3_score > (0)::double precision));


--
-- Name: prop_farm_accounts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.prop_farm_accounts (
    id integer NOT NULL,
    firm character varying NOT NULL,
    account_name character varying,
    account_size integer NOT NULL,
    drawdown_type character varying,
    winner_id uuid,
    sim_account_id integer,
    strategy_type character varying,
    instrument character varying,
    status character varying DEFAULT 'eval'::character varying NOT NULL,
    eval_cost numeric,
    activation_cost numeric,
    eval_start_date date,
    eval_pass_date date,
    pa_activation_date date,
    first_payout_date date,
    blown_date date,
    current_balance numeric,
    total_payouts numeric DEFAULT 0,
    notes text,
    created_at timestamp without time zone DEFAULT now(),
    updated_at timestamp without time zone DEFAULT now(),
    balance_updated_at timestamp without time zone,
    high_water_mark numeric,
    profit_target_amount numeric,
    apex_trail_type character varying,
    CONSTRAINT prop_farm_accounts_account_size_check CHECK ((account_size = ANY (ARRAY[25000, 50000, 100000]))),
    CONSTRAINT prop_farm_accounts_apex_trail_type_chk CHECK (((apex_trail_type IS NULL) OR ((apex_trail_type)::text = ANY (ARRAY[('eod'::character varying)::text, ('intraday'::character varying)::text])))),
    CONSTRAINT prop_farm_accounts_drawdown_type_check CHECK (((drawdown_type)::text = ANY (ARRAY[('trailing'::character varying)::text, ('eod'::character varying)::text]))),
    CONSTRAINT prop_farm_accounts_firm_check CHECK (((firm)::text = ANY (ARRAY[('apex'::character varying)::text, ('tradeify'::character varying)::text, ('mffu'::character varying)::text, ('bulenox'::character varying)::text, ('lucid'::character varying)::text, ('blusky'::character varying)::text, ('goat'::character varying)::text, ('tradeday'::character varying)::text, ('blueguardian'::character varying)::text]))),
    CONSTRAINT prop_farm_accounts_status_check CHECK (((status)::text = ANY (ARRAY[('eval'::character varying)::text, ('eval_passed'::character varying)::text, ('pa_pending'::character varying)::text, ('pa_active'::character varying)::text, ('funded'::character varying)::text, ('blown'::character varying)::text, ('payout_received'::character varying)::text, ('closed'::character varying)::text])))
);


--
-- Name: prop_farm_accounts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.prop_farm_accounts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: prop_farm_accounts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.prop_farm_accounts_id_seq OWNED BY public.prop_farm_accounts.id;


--
-- Name: prop_farm_decisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.prop_farm_decisions (
    id integer NOT NULL,
    decision_date date NOT NULL,
    accounts_purchased integer DEFAULT 0,
    total_spent numeric(10,2) DEFAULT 0,
    strategies_selected jsonb,
    rationale text,
    portfolio_status jsonb,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: prop_farm_decisions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.prop_farm_decisions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: prop_farm_decisions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.prop_farm_decisions_id_seq OWNED BY public.prop_farm_decisions.id;


--
-- Name: prop_farm_payouts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.prop_farm_payouts (
    id integer NOT NULL,
    account_id integer NOT NULL,
    amount numeric(12,2) NOT NULL,
    payout_date date NOT NULL,
    processing_days integer,
    notes text,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: prop_farm_payouts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.prop_farm_payouts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: prop_farm_payouts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.prop_farm_payouts_id_seq OWNED BY public.prop_farm_payouts.id;


--
-- Name: quarantine_1323_ls; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.quarantine_1323_ls (
    id integer,
    winner_id uuid,
    sim_account_id integer,
    is_enabled boolean,
    contract_size numeric,
    max_positions integer,
    session_start time without time zone,
    session_end time without time zone,
    trading_days character varying(20),
    daily_loss_limit numeric,
    max_drawdown numeric,
    current_position integer,
    daily_pnl numeric,
    total_pnl numeric,
    last_signal_time timestamp without time zone,
    last_trade_date date,
    created_at timestamp without time zone,
    updated_at timestamp without time zone,
    orphan_quarantined_at timestamp without time zone,
    role character varying(20),
    entry_timing_mode text,
    historical_pnl numeric,
    execution_status character varying,
    execution_verified_at timestamp without time zone,
    t0_count integer,
    t1_count integer,
    t2_count integer,
    matched_trades integer,
    regime_buckets_covered integer,
    pnl_gap numeric,
    fail_reason text,
    execution_evidence_reset_at timestamp without time zone,
    verification_pin boolean,
    archetype_key text,
    archetype_status text,
    inherited_status text,
    l3_demoted_at timestamp without time zone,
    l3_demote_reason text,
    executor_revision text,
    unmatched_bt integer,
    unmatched_live integer
);


--
-- Name: quarantine_1323_uv; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.quarantine_1323_uv (
    id uuid,
    strategy_type_id text,
    instrument_id text,
    sharpe_ratio real,
    apex_potential_score double precision,
    created_at timestamp without time zone,
    hours_waiting numeric
);


--
-- Name: quarantine_1323_w; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.quarantine_1323_w (
    id uuid,
    run_id uuid,
    strategy_type_id text,
    instrument_id text,
    parameters jsonb,
    net_profit real,
    sharpe_ratio real,
    deflated_sharpe real,
    trials_at_discovery integer,
    status text,
    ninja_script text,
    notified_telegram boolean,
    notified_sheets boolean,
    sheets_row_id text,
    created_at timestamp without time zone,
    validated_at timestamp without time zone,
    deployed_at timestamp without time zone,
    apex_phase integer,
    apex_pass_rate real,
    apex_contracts real,
    apex_avg_days real,
    name character varying(255),
    sensitivity_scores jsonb,
    refinement_status character varying(20),
    refined_run_id uuid,
    refined_improvement_pct double precision,
    robustness_score double precision,
    critical_params text[],
    phase1_score double precision,
    phase2_score double precision,
    phase3_score double precision,
    apex_potential_score double precision,
    trades_per_tradeable_day double precision,
    robustness_validated boolean,
    robustness_queued_at timestamp without time zone,
    robustness_completed_at timestamp without time zone,
    profit_factor double precision,
    base_timeframe character varying(10),
    required_timeframes text[],
    contract_size real,
    discovery_source character varying(50),
    live_enabled boolean,
    refinement_claimed_at timestamp without time zone,
    rule_version character varying,
    winner_mode character varying(10),
    fresh_score real,
    fresh_score_at timestamp without time zone,
    fresh_data_end timestamp without time zone,
    forward_score real,
    forward_score_at timestamp without time zone,
    recent_score real,
    recent_score_at timestamp without time zone,
    fresh_net_profit real,
    fresh_total_trades integer,
    fresh_win_rate real,
    fresh_profit_factor real,
    fresh_max_drawdown real,
    bar_range_realism_score double precision,
    discovery_realism_penalty text,
    edge_status character varying,
    edge_validated_at timestamp without time zone,
    oos_trade_count integer,
    oos_expectancy double precision,
    oos_ci_low double precision,
    discovery_data_end timestamp without time zone,
    rth_realizable_net real,
    rth_fresh_score real,
    rth_forward_score real,
    rth_total_trades integer,
    rth_net_ratio real,
    rth_scored_at timestamp without time zone,
    best_session character varying,
    session_scored_at timestamp without time zone,
    sessions_tried integer,
    session_grid_version integer,
    session_defer_count integer,
    session_last_attempt_at timestamp without time zone,
    session_verdict_kind character varying,
    session_oos_pvalue double precision,
    session_selected_window character varying,
    assignment_eligible boolean,
    assignment_ineligible_reason text,
    assignment_ineligible_at timestamp with time zone
);


--
-- Name: quarantine_1323_wft; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.quarantine_1323_wft (
    winner_id uuid,
    computed_at timestamp without time zone,
    data_start timestamp without time zone,
    data_end timestamp without time zone,
    window_days integer,
    trades jsonb
);


--
-- Name: quarantine_1323_wsh; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.quarantine_1323_wsh (
    id integer,
    winner_id uuid,
    computed_at timestamp without time zone,
    fresh_score real,
    forward_score real,
    recent_score real,
    net_profit real,
    total_trades integer,
    win_rate real,
    profit_factor real,
    max_drawdown real,
    avg_trade real,
    data_start timestamp without time zone,
    data_end timestamp without time zone,
    data_days integer,
    trigger_type character varying(20),
    notes text
);


--
-- Name: regime_history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.regime_history (
    id integer NOT NULL,
    date date NOT NULL,
    instrument_id text,
    regime_id integer,
    atr_20d real,
    atr_pct real,
    adx_14d real,
    price_vs_sma200 real,
    raw_features jsonb
);


--
-- Name: regime_history_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.regime_history_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: regime_history_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.regime_history_id_seq OWNED BY public.regime_history.id;


--
-- Name: regimes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.regimes (
    id integer NOT NULL,
    name text NOT NULL,
    description text,
    volatility_range text,
    trend_direction text,
    detection_rules jsonb,
    color text,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: regimes_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.regimes_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: regimes_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.regimes_id_seq OWNED BY public.regimes.id;


--
-- Name: research_papers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.research_papers (
    id integer NOT NULL,
    title text NOT NULL,
    authors text,
    source text,
    url text,
    abstract text,
    full_text text,
    summary text,
    extracted_strategies jsonb,
    relevance_score real,
    fetched_at timestamp without time zone DEFAULT now(),
    analyzed_at timestamp without time zone,
    reviewed boolean DEFAULT false
);


--
-- Name: research_papers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.research_papers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: research_papers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.research_papers_id_seq OWNED BY public.research_papers.id;


--
-- Name: space_exhaustion; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.space_exhaustion (
    id integer NOT NULL,
    strategy_type_id text,
    instrument_id text,
    regime_id integer,
    total_possible integer,
    total_tested integer DEFAULT 0,
    coverage_pct real DEFAULT 0,
    exhausted_at timestamp without time zone
);


--
-- Name: research_trigger; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.research_trigger AS
 SELECT count(*) FILTER (WHERE (exhausted_at IS NOT NULL)) AS exhausted_spaces,
    count(*) AS total_spaces,
    round(((100.0 * (count(*) FILTER (WHERE (exhausted_at IS NOT NULL)))::numeric) / (NULLIF(count(*), 0))::numeric), 1) AS exhaustion_pct
   FROM public.space_exhaustion;


--
-- Name: runs_stats_cache; Type: MATERIALIZED VIEW; Schema: public; Owner: -
--

CREATE MATERIALIZED VIEW public.runs_stats_cache AS
 SELECT 1 AS singleton,
    count(*) AS total_runs,
    count(*) FILTER (WHERE (passed_filter = true)) AS total_winners,
    count(*) FILTER (WHERE (run_timestamp > (now() - '24:00:00'::interval))) AS runs_today,
    COALESCE((max(phase1_score) FILTER (WHERE (phase1_score > (0)::double precision)) / (100.0)::double precision), (0)::double precision) AS apex_phase1_pass_rate,
    COALESCE((max(phase2_score) FILTER (WHERE (phase2_score > (0)::double precision)) / (100.0)::double precision), (0)::double precision) AS apex_phase2_pass_rate,
    COALESCE((max(phase3_score) FILTER (WHERE (phase3_score > (0)::double precision)) / (100.0)::double precision), (0)::double precision) AS apex_phase3_pass_rate,
    avg(optimization_score) FILTER (WHERE (optimization_score > (0)::double precision)) AS avg_score,
    max(optimization_score) AS max_score,
    percentile_cont((0.5)::double precision) WITHIN GROUP (ORDER BY optimization_score) FILTER (WHERE (optimization_score > (0)::double precision)) AS median_score,
    avg(optimization_score) FILTER (WHERE ((optimization_score > (0)::double precision) AND (run_timestamp > (now() - '30 days'::interval)))) AS avg_30d,
    now() AS refreshed_at
   FROM public.runs
  WHERE (run_timestamp >= '2026-04-26 15:11:00'::timestamp without time zone)
  WITH NO DATA;


--
-- Name: session_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.session_events (
    id integer NOT NULL,
    session_date date NOT NULL,
    live_strategy_id integer NOT NULL,
    sim_account_id integer NOT NULL,
    eligibility_window_start timestamp with time zone NOT NULL,
    eligibility_window_end timestamp with time zone NOT NULL,
    fired_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT session_events_window_ordered CHECK ((eligibility_window_end > eligibility_window_start))
);


--
-- Name: session_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.session_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: session_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.session_events_id_seq OWNED BY public.session_events.id;


--
-- Name: session_slippage_records; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.session_slippage_records (
    id integer NOT NULL,
    strategy_id integer NOT NULL,
    winner_id uuid,
    session_name text NOT NULL,
    session_start_et time without time zone NOT NULL,
    session_end_et time without time zone NOT NULL,
    n_pairs integer NOT NULL,
    n_unfilled integer DEFAULT 0 NOT NULL,
    n_instant_stop integer DEFAULT 0 NOT NULL,
    n_total integer NOT NULL,
    median_ticks numeric,
    p95_ticks numeric,
    survivorship_rate numeric,
    verdict text NOT NULL,
    passing boolean NOT NULL,
    confidence text NOT NULL,
    per_hour jsonb DEFAULT '[]'::jsonb NOT NULL,
    days_lookback integer NOT NULL,
    measured_at timestamp with time zone DEFAULT now() NOT NULL,
    notes text,
    CONSTRAINT session_slippage_records_confidence_chk CHECK ((confidence = ANY (ARRAY['medium'::text, 'high'::text]))),
    CONSTRAINT session_slippage_records_passing_chk CHECK ((passing = (verdict = 'PASS'::text))),
    CONSTRAINT session_slippage_records_verdict_chk CHECK ((verdict = ANY (ARRAY['PASS'::text, 'FAIL'::text])))
);


--
-- Name: session_slippage_records_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.session_slippage_records_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: session_slippage_records_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.session_slippage_records_id_seq OWNED BY public.session_slippage_records.id;


--
-- Name: sim_accounts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sim_accounts (
    id integer NOT NULL,
    name character varying(100) NOT NULL,
    tradovate_account_id character varying(30) NOT NULL,
    environment character varying(10) DEFAULT 'demo'::character varying,
    is_active boolean DEFAULT true,
    balance numeric DEFAULT 0,
    created_at timestamp without time zone DEFAULT now(),
    updated_at timestamp without time zone DEFAULT now(),
    broker_account_name character varying(100),
    role character varying(20) DEFAULT 'copy_master'::character varying NOT NULL,
    CONSTRAINT sim_accounts_role_check CHECK (((role)::text = ANY (ARRAY[('copy_master'::character varying)::text, ('bench'::character varying)::text, ('test'::character varying)::text, ('retired'::character varying)::text])))
);


--
-- Name: sim_accounts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sim_accounts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sim_accounts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sim_accounts_id_seq OWNED BY public.sim_accounts.id;


--
-- Name: space_exhaustion_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.space_exhaustion_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: space_exhaustion_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.space_exhaustion_id_seq OWNED BY public.space_exhaustion.id;


--
-- Name: strategy_ideas; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.strategy_ideas (
    id integer NOT NULL,
    name text NOT NULL,
    description text,
    source_paper_id integer,
    logic_pseudocode text,
    entry_rules text,
    exit_rules text,
    suitable_instruments text[],
    estimated_complexity text,
    parameter_suggestions jsonb,
    implemented boolean DEFAULT false,
    strategy_type_id text,
    implementation_notes text,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: strategy_ideas_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.strategy_ideas_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: strategy_ideas_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.strategy_ideas_id_seq OWNED BY public.strategy_ideas.id;


--
-- Name: strategy_types; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.strategy_types (
    id text NOT NULL,
    name text NOT NULL,
    description text,
    category text,
    parameter_schema jsonb NOT NULL,
    active boolean DEFAULT true,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: unvalidated_winners; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.unvalidated_winners AS
 SELECT id,
    strategy_type_id,
    instrument_id,
    sharpe_ratio,
    apex_potential_score,
    created_at,
    (EXTRACT(epoch FROM (now() - (created_at)::timestamp with time zone)) / (3600)::numeric) AS hours_waiting
   FROM public.winners
  WHERE (robustness_validated = false)
  ORDER BY apex_potential_score DESC;


--
-- Name: verification_grant_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.verification_grant_events (
    id bigint NOT NULL,
    target_live_strategy_id integer NOT NULL,
    source_live_strategy_id integer NOT NULL,
    winner_id uuid NOT NULL,
    source_sim_account_id integer NOT NULL,
    target_sim_account_id integer NOT NULL,
    source_verified_at timestamp with time zone NOT NULL,
    source_bench_status text,
    source_sim_trade_count integer,
    contract_size numeric NOT NULL,
    daily_loss_limit numeric NOT NULL,
    max_drawdown numeric NOT NULL,
    session_start time without time zone,
    session_end time without time zone,
    actor text NOT NULL,
    reason text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT verification_grant_events_actor_check CHECK ((length(TRIM(BOTH FROM actor)) > 0)),
    CONSTRAINT verification_grant_events_reason_check CHECK ((length(TRIM(BOTH FROM reason)) > 0))
);


--
-- Name: verification_grant_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.verification_grant_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: verification_grant_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.verification_grant_events_id_seq OWNED BY public.verification_grant_events.id;


--
-- Name: winner_firm_scores_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.winner_firm_scores_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: winner_firm_scores_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.winner_firm_scores_id_seq OWNED BY public.winner_firm_scores.id;


--
-- Name: winner_fresh_trades; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winner_fresh_trades (
    winner_id uuid NOT NULL,
    computed_at timestamp without time zone DEFAULT now() NOT NULL,
    data_start timestamp without time zone,
    data_end timestamp without time zone,
    window_days integer DEFAULT 30 NOT NULL,
    trades jsonb DEFAULT '[]'::jsonb NOT NULL
);


--
-- Name: winner_score_history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winner_score_history (
    id integer NOT NULL,
    winner_id uuid NOT NULL,
    computed_at timestamp without time zone DEFAULT now() NOT NULL,
    fresh_score real,
    forward_score real,
    recent_score real,
    net_profit real,
    total_trades integer,
    win_rate real,
    profit_factor real,
    max_drawdown real,
    avg_trade real,
    data_start timestamp without time zone,
    data_end timestamp without time zone,
    data_days integer,
    trigger_type character varying(20),
    notes text
);


--
-- Name: winner_latest_scores; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.winner_latest_scores AS
 SELECT DISTINCT ON (winner_id) winner_id,
    computed_at,
    fresh_score,
    forward_score,
    recent_score,
    net_profit,
    total_trades,
    win_rate,
    profit_factor,
    max_drawdown,
    data_end,
    trigger_type
   FROM public.winner_score_history
  ORDER BY winner_id, computed_at DESC;


--
-- Name: winner_performance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winner_performance (
    id integer NOT NULL,
    winner_id uuid NOT NULL,
    eval_date date NOT NULL,
    current_net_profit numeric,
    current_sharpe numeric,
    current_profit_factor numeric,
    current_max_drawdown numeric,
    current_win_rate numeric,
    current_total_trades integer,
    current_p1_pass_rate numeric,
    current_p2_pass_rate numeric,
    current_p3_pass_rate numeric,
    current_apex_score numeric,
    profit_delta numeric,
    sharpe_delta numeric,
    apex_score_delta numeric,
    degradation_flag boolean DEFAULT false,
    degradation_reason text,
    created_at timestamp without time zone DEFAULT now()
);


--
-- Name: winner_performance_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.winner_performance_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: winner_performance_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.winner_performance_id_seq OWNED BY public.winner_performance.id;


--
-- Name: winner_score_history_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.winner_score_history_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: winner_score_history_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.winner_score_history_id_seq OWNED BY public.winner_score_history.id;


--
-- Name: winners_backup_v4; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winners_backup_v4 (
    id uuid,
    run_id uuid,
    strategy_type_id text,
    instrument_id text,
    parameters jsonb,
    net_profit real,
    sharpe_ratio real,
    deflated_sharpe real,
    trials_at_discovery integer,
    status text,
    ninja_script text,
    notified_telegram boolean,
    notified_sheets boolean,
    sheets_row_id text,
    created_at timestamp without time zone,
    validated_at timestamp without time zone,
    deployed_at timestamp without time zone,
    apex_phase integer,
    apex_pass_rate real,
    apex_contracts real,
    apex_avg_days real,
    name character varying(255),
    sensitivity_scores jsonb,
    refinement_status character varying(20),
    refined_run_id uuid,
    refined_improvement_pct double precision,
    robustness_score double precision,
    critical_params text[],
    phase1_score double precision,
    phase2_score double precision,
    phase3_score double precision,
    apex_potential_score double precision,
    trades_per_tradeable_day double precision,
    robustness_validated boolean,
    robustness_queued_at timestamp without time zone,
    robustness_completed_at timestamp without time zone,
    profit_factor double precision,
    base_timeframe character varying(10),
    required_timeframes text[],
    contract_size real,
    discovery_source character varying(50),
    live_enabled boolean,
    refinement_claimed_at timestamp without time zone
);


--
-- Name: winners_pre_databento_20260426; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winners_pre_databento_20260426 (
    id uuid,
    run_id uuid,
    strategy_type_id text,
    instrument_id text,
    parameters jsonb,
    net_profit real,
    sharpe_ratio real,
    deflated_sharpe real,
    trials_at_discovery integer,
    status text,
    ninja_script text,
    notified_telegram boolean,
    notified_sheets boolean,
    sheets_row_id text,
    created_at timestamp without time zone,
    validated_at timestamp without time zone,
    deployed_at timestamp without time zone,
    apex_phase integer,
    apex_pass_rate real,
    apex_contracts real,
    apex_avg_days real,
    name character varying(255),
    sensitivity_scores jsonb,
    refinement_status character varying(20),
    refined_run_id uuid,
    refined_improvement_pct double precision,
    robustness_score double precision,
    critical_params text[],
    phase1_score double precision,
    phase2_score double precision,
    phase3_score double precision,
    apex_potential_score double precision,
    trades_per_tradeable_day double precision,
    robustness_validated boolean,
    robustness_queued_at timestamp without time zone,
    robustness_completed_at timestamp without time zone,
    profit_factor double precision,
    base_timeframe character varying(10),
    required_timeframes text[],
    contract_size real,
    discovery_source character varying(50),
    live_enabled boolean,
    refinement_claimed_at timestamp without time zone,
    rule_version character varying,
    winner_mode character varying(10),
    fresh_score real,
    fresh_score_at timestamp without time zone,
    fresh_data_end timestamp without time zone,
    forward_score real,
    forward_score_at timestamp without time zone,
    recent_score real,
    recent_score_at timestamp without time zone,
    fresh_net_profit real,
    fresh_total_trades integer,
    fresh_win_rate real,
    fresh_profit_factor real,
    fresh_max_drawdown real
);


--
-- Name: alert_fires id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_fires ALTER COLUMN id SET DEFAULT nextval('public.alert_fires_id_seq'::regclass);


--
-- Name: archetype_catalog_snapshots id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_catalog_snapshots ALTER COLUMN id SET DEFAULT nextval('public.archetype_catalog_snapshots_id_seq'::regclass);


--
-- Name: archetype_certificate_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificate_events ALTER COLUMN id SET DEFAULT nextval('public.archetype_certificate_events_id_seq'::regclass);


--
-- Name: archetype_certificates id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificates ALTER COLUMN id SET DEFAULT nextval('public.archetype_certificates_id_seq'::regclass);


--
-- Name: archetype_shadow_verdicts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_shadow_verdicts ALTER COLUMN id SET DEFAULT nextval('public.archetype_shadow_verdicts_id_seq'::regclass);


--
-- Name: bandit_live_feedback id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_live_feedback ALTER COLUMN id SET DEFAULT nextval('public.bandit_live_feedback_id_seq'::regclass);


--
-- Name: bandit_weights id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_weights ALTER COLUMN id SET DEFAULT nextval('public.bandit_weights_id_seq'::regclass);


--
-- Name: bench_bypass_log id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bench_bypass_log ALTER COLUMN id SET DEFAULT nextval('public.bench_bypass_log_id_seq'::regclass);


--
-- Name: blowout_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.blowout_events ALTER COLUMN id SET DEFAULT nextval('public.blowout_events_id_seq'::regclass);


--
-- Name: campaign_activation_transitions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_activation_transitions ALTER COLUMN id SET DEFAULT nextval('public.campaign_activation_transitions_id_seq'::regclass);


--
-- Name: campaign_safe_capacity_measurements id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_safe_capacity_measurements ALTER COLUMN id SET DEFAULT nextval('public.campaign_safe_capacity_measurements_id_seq'::regclass);


--
-- Name: canary_rollout_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canary_rollout_events ALTER COLUMN id SET DEFAULT nextval('public.canary_rollout_events_id_seq'::regclass);


--
-- Name: eval_manual_overrides id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_manual_overrides ALTER COLUMN id SET DEFAULT nextval('public.eval_manual_overrides_id_seq'::regclass);


--
-- Name: evidence_velocity_actions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_actions ALTER COLUMN id SET DEFAULT nextval('public.evidence_velocity_actions_id_seq'::regclass);


--
-- Name: evidence_velocity_applied_actions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_applied_actions ALTER COLUMN id SET DEFAULT nextval('public.evidence_velocity_applied_actions_id_seq'::regclass);


--
-- Name: evidence_velocity_baseline_audits id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_baseline_audits ALTER COLUMN id SET DEFAULT nextval('public.evidence_velocity_baseline_audits_id_seq'::regclass);


--
-- Name: evidence_velocity_campaign_reverse_check_results id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_campaign_reverse_check_results ALTER COLUMN id SET DEFAULT nextval('public.evidence_velocity_campaign_reverse_check_results_id_seq'::regclass);


--
-- Name: evidence_velocity_plans id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_plans ALTER COLUMN id SET DEFAULT nextval('public.evidence_velocity_plans_id_seq'::regclass);


--
-- Name: evidence_velocity_repair_cycles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_repair_cycles ALTER COLUMN id SET DEFAULT nextval('public.evidence_velocity_repair_cycles_id_seq'::regclass);


--
-- Name: execution_fidelity_evidence_bundles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_fidelity_evidence_bundles ALTER COLUMN id SET DEFAULT nextval('public.execution_fidelity_evidence_bundles_id_seq'::regclass);


--
-- Name: executor_canary_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.executor_canary_events ALTER COLUMN id SET DEFAULT nextval('public.executor_canary_events_id_seq'::regclass);


--
-- Name: family_param_ranges id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_param_ranges ALTER COLUMN id SET DEFAULT nextval('public.family_param_ranges_id_seq'::regclass);


--
-- Name: fidelity_evaluator_calibrations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fidelity_evaluator_calibrations ALTER COLUMN id SET DEFAULT nextval('public.fidelity_evaluator_calibrations_id_seq'::regclass);


--
-- Name: fidelity_policy_decisions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fidelity_policy_decisions ALTER COLUMN id SET DEFAULT nextval('public.fidelity_policy_decisions_id_seq'::regclass);


--
-- Name: fill_detection_metrics id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fill_detection_metrics ALTER COLUMN id SET DEFAULT nextval('public.fill_detection_metrics_id_seq'::regclass);


--
-- Name: firm_score_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_score_runs ALTER COLUMN id SET DEFAULT nextval('public.firm_score_runs_id_seq'::regclass);


--
-- Name: forward_test_bench id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.forward_test_bench ALTER COLUMN id SET DEFAULT nextval('public.forward_test_bench_id_seq'::regclass);


--
-- Name: health_check_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.health_check_runs ALTER COLUMN id SET DEFAULT nextval('public.health_check_runs_id_seq'::regclass);


--
-- Name: instrument_roll_calendar id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.instrument_roll_calendar ALTER COLUMN id SET DEFAULT nextval('public.instrument_roll_calendar_id_seq'::regclass);


--
-- Name: l3_fidelity_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.l3_fidelity_events ALTER COLUMN id SET DEFAULT nextval('public.l3_fidelity_events_id_seq'::regclass);


--
-- Name: live_fills id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_fills ALTER COLUMN id SET DEFAULT nextval('public.live_fills_id_seq'::regclass);


--
-- Name: live_orders id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_orders ALTER COLUMN id SET DEFAULT nextval('public.live_orders_id_seq'::regclass);


--
-- Name: live_positions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_positions ALTER COLUMN id SET DEFAULT nextval('public.live_positions_id_seq'::regclass);


--
-- Name: live_strategies id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies ALTER COLUMN id SET DEFAULT nextval('public.live_strategies_id_seq'::regclass);


--
-- Name: live_strategies_audit id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies_audit ALTER COLUMN id SET DEFAULT nextval('public.live_strategies_audit_id_seq'::regclass);


--
-- Name: nt_account_snapshots id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_account_snapshots ALTER COLUMN id SET DEFAULT nextval('public.nt_account_snapshots_id_seq'::regclass);


--
-- Name: nt_executions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_executions ALTER COLUMN id SET DEFAULT nextval('public.nt_executions_id_seq'::regclass);


--
-- Name: nt_rejection_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_rejection_events ALTER COLUMN id SET DEFAULT nextval('public.nt_rejection_events_id_seq'::regclass);


--
-- Name: nt_tick_heartbeats id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_tick_heartbeats ALTER COLUMN id SET DEFAULT nextval('public.nt_tick_heartbeats_id_seq'::regclass);


--
-- Name: optimizer_state id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.optimizer_state ALTER COLUMN id SET DEFAULT nextval('public.optimizer_state_id_seq'::regclass);


--
-- Name: payout_eligibility_snapshots id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.payout_eligibility_snapshots ALTER COLUMN id SET DEFAULT nextval('public.payout_eligibility_snapshots_id_seq'::regclass);


--
-- Name: prop_farm_accounts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_accounts ALTER COLUMN id SET DEFAULT nextval('public.prop_farm_accounts_id_seq'::regclass);


--
-- Name: prop_farm_decisions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_decisions ALTER COLUMN id SET DEFAULT nextval('public.prop_farm_decisions_id_seq'::regclass);


--
-- Name: prop_farm_payouts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_payouts ALTER COLUMN id SET DEFAULT nextval('public.prop_farm_payouts_id_seq'::regclass);


--
-- Name: regime_history id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regime_history ALTER COLUMN id SET DEFAULT nextval('public.regime_history_id_seq'::regclass);


--
-- Name: regimes id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regimes ALTER COLUMN id SET DEFAULT nextval('public.regimes_id_seq'::regclass);


--
-- Name: research_papers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_papers ALTER COLUMN id SET DEFAULT nextval('public.research_papers_id_seq'::regclass);


--
-- Name: session_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_events ALTER COLUMN id SET DEFAULT nextval('public.session_events_id_seq'::regclass);


--
-- Name: session_slippage_records id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_slippage_records ALTER COLUMN id SET DEFAULT nextval('public.session_slippage_records_id_seq'::regclass);


--
-- Name: sim_accounts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sim_accounts ALTER COLUMN id SET DEFAULT nextval('public.sim_accounts_id_seq'::regclass);


--
-- Name: space_exhaustion id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.space_exhaustion ALTER COLUMN id SET DEFAULT nextval('public.space_exhaustion_id_seq'::regclass);


--
-- Name: strategy_ideas id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.strategy_ideas ALTER COLUMN id SET DEFAULT nextval('public.strategy_ideas_id_seq'::regclass);


--
-- Name: verification_grant_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.verification_grant_events ALTER COLUMN id SET DEFAULT nextval('public.verification_grant_events_id_seq'::regclass);


--
-- Name: winner_firm_scores id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_firm_scores ALTER COLUMN id SET DEFAULT nextval('public.winner_firm_scores_id_seq'::regclass);


--
-- Name: winner_performance id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_performance ALTER COLUMN id SET DEFAULT nextval('public.winner_performance_id_seq'::regclass);


--
-- Name: winner_score_history id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_score_history ALTER COLUMN id SET DEFAULT nextval('public.winner_score_history_id_seq'::regclass);


--
-- Name: alert_dedup alert_dedup_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_dedup
    ADD CONSTRAINT alert_dedup_pkey PRIMARY KEY (alert_type, subject_id);


--
-- Name: alert_fires alert_fires_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alert_fires
    ADD CONSTRAINT alert_fires_pkey PRIMARY KEY (id);


--
-- Name: archetype_catalog_snapshots archetype_catalog_snapshots_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_catalog_snapshots
    ADD CONSTRAINT archetype_catalog_snapshots_pkey PRIMARY KEY (id);


--
-- Name: archetype_catalog_snapshots archetype_catalog_snapshots_snapshot_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_catalog_snapshots
    ADD CONSTRAINT archetype_catalog_snapshots_snapshot_hash_key UNIQUE (snapshot_hash);


--
-- Name: archetype_catalog_targets archetype_catalog_targets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_catalog_targets
    ADD CONSTRAINT archetype_catalog_targets_pkey PRIMARY KEY (snapshot_id, target_id);


--
-- Name: archetype_certificate_events archetype_certificate_events_idempotency_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificate_events
    ADD CONSTRAINT archetype_certificate_events_idempotency_key_key UNIQUE (idempotency_key);


--
-- Name: archetype_certificate_events archetype_certificate_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificate_events
    ADD CONSTRAINT archetype_certificate_events_pkey PRIMARY KEY (id);


--
-- Name: archetype_certificates archetype_certificates_archetype_key_key_schema_version_exe_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificates
    ADD CONSTRAINT archetype_certificates_archetype_key_key_schema_version_exe_key UNIQUE (archetype_key, key_schema_version, execution_fingerprint, fingerprint_schema_version);


--
-- Name: archetype_certificates archetype_certificates_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificates
    ADD CONSTRAINT archetype_certificates_pkey PRIMARY KEY (id);


--
-- Name: archetype_shadow_verdicts archetype_shadow_verdicts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_shadow_verdicts
    ADD CONSTRAINT archetype_shadow_verdicts_pkey PRIMARY KEY (id);


--
-- Name: archetype_verdicts archetype_verdicts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_verdicts
    ADD CONSTRAINT archetype_verdicts_pkey PRIMARY KEY (archetype_key);


--
-- Name: bandit_live_feedback bandit_live_feedback_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_live_feedback
    ADD CONSTRAINT bandit_live_feedback_pkey PRIMARY KEY (id);


--
-- Name: bandit_weights bandit_weights_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_weights
    ADD CONSTRAINT bandit_weights_pkey PRIMARY KEY (id);


--
-- Name: bench_bypass_log bench_bypass_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bench_bypass_log
    ADD CONSTRAINT bench_bypass_log_pkey PRIMARY KEY (id);


--
-- Name: blowout_events blowout_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.blowout_events
    ADD CONSTRAINT blowout_events_pkey PRIMARY KEY (id);


--
-- Name: campaign_activation_modes campaign_activation_modes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_activation_modes
    ADD CONSTRAINT campaign_activation_modes_pkey PRIMARY KEY (mode);


--
-- Name: campaign_activation_modes campaign_activation_modes_stage_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_activation_modes
    ADD CONSTRAINT campaign_activation_modes_stage_key UNIQUE (stage);


--
-- Name: campaign_activation_transitions campaign_activation_transitions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_activation_transitions
    ADD CONSTRAINT campaign_activation_transitions_pkey PRIMARY KEY (id);


--
-- Name: campaign_safe_capacity_measurements campaign_safe_capacity_measurements_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_safe_capacity_measurements
    ADD CONSTRAINT campaign_safe_capacity_measurements_pkey PRIMARY KEY (id);


--
-- Name: canary_rollout_config canary_rollout_config_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canary_rollout_config
    ADD CONSTRAINT canary_rollout_config_pkey PRIMARY KEY (id);


--
-- Name: canary_rollout_events canary_rollout_events_event_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canary_rollout_events
    ADD CONSTRAINT canary_rollout_events_event_hash_key UNIQUE (event_hash);


--
-- Name: canary_rollout_events canary_rollout_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canary_rollout_events
    ADD CONSTRAINT canary_rollout_events_pkey PRIMARY KEY (id);


--
-- Name: daily_digest_deliveries daily_digest_deliveries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.daily_digest_deliveries
    ADD CONSTRAINT daily_digest_deliveries_pkey PRIMARY KEY (trading_date);


--
-- Name: eval_manual_overrides eval_manual_overrides_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_manual_overrides
    ADD CONSTRAINT eval_manual_overrides_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_actions evidence_velocity_actions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_actions
    ADD CONSTRAINT evidence_velocity_actions_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_actions evidence_velocity_actions_plan_id_action_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_actions
    ADD CONSTRAINT evidence_velocity_actions_plan_id_action_key_key UNIQUE (plan_id, action_key);


--
-- Name: evidence_velocity_applied_actions evidence_velocity_applied_actions_action_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_applied_actions
    ADD CONSTRAINT evidence_velocity_applied_actions_action_id_key UNIQUE (action_id);


--
-- Name: evidence_velocity_applied_actions evidence_velocity_applied_actions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_applied_actions
    ADD CONSTRAINT evidence_velocity_applied_actions_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_baseline_audits evidence_velocity_baseline_audits_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_baseline_audits
    ADD CONSTRAINT evidence_velocity_baseline_audits_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_campaign_reverse_check_results evidence_velocity_campaign_reverse_check_resul_receipt_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_campaign_reverse_check_results
    ADD CONSTRAINT evidence_velocity_campaign_reverse_check_resul_receipt_hash_key UNIQUE (receipt_hash);


--
-- Name: evidence_velocity_campaign_reverse_check_results evidence_velocity_campaign_reverse_check_results_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_campaign_reverse_check_results
    ADD CONSTRAINT evidence_velocity_campaign_reverse_check_results_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_plans evidence_velocity_plans_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_plans
    ADD CONSTRAINT evidence_velocity_plans_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_plans evidence_velocity_plans_plan_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_plans
    ADD CONSTRAINT evidence_velocity_plans_plan_hash_key UNIQUE (plan_hash);


--
-- Name: evidence_velocity_producer_freshness evidence_velocity_producer_freshness_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_producer_freshness
    ADD CONSTRAINT evidence_velocity_producer_freshness_pkey PRIMARY KEY (plan_id, producer);


--
-- Name: evidence_velocity_repair_cycles evidence_velocity_repair_cycl_execution_fingerprint_defect__key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_repair_cycles
    ADD CONSTRAINT evidence_velocity_repair_cycl_execution_fingerprint_defect__key UNIQUE (execution_fingerprint, defect_signature, durable_issue_reference);


--
-- Name: evidence_velocity_repair_cycles evidence_velocity_repair_cycles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_repair_cycles
    ADD CONSTRAINT evidence_velocity_repair_cycles_pkey PRIMARY KEY (id);


--
-- Name: evidence_velocity_rollback_manifests evidence_velocity_rollback_manifests_applied_action_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_rollback_manifests
    ADD CONSTRAINT evidence_velocity_rollback_manifests_applied_action_id_key UNIQUE (applied_action_id);


--
-- Name: evidence_velocity_rollback_manifests evidence_velocity_rollback_manifests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_rollback_manifests
    ADD CONSTRAINT evidence_velocity_rollback_manifests_pkey PRIMARY KEY (action_id);


--
-- Name: evidence_velocity_target_allocations evidence_velocity_target_allocations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_target_allocations
    ADD CONSTRAINT evidence_velocity_target_allocations_pkey PRIMARY KEY (plan_id, target_id, lane);


--
-- Name: evidence_velocity_target_blockers evidence_velocity_target_blockers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_target_blockers
    ADD CONSTRAINT evidence_velocity_target_blockers_pkey PRIMARY KEY (plan_id, target_id, blocker);


--
-- Name: execution_fidelity_evidence_bundles execution_fidelity_evidence_bundles_bundle_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_fidelity_evidence_bundles
    ADD CONSTRAINT execution_fidelity_evidence_bundles_bundle_hash_key UNIQUE (bundle_hash);


--
-- Name: execution_fidelity_evidence_bundles execution_fidelity_evidence_bundles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_fidelity_evidence_bundles
    ADD CONSTRAINT execution_fidelity_evidence_bundles_pkey PRIMARY KEY (id);


--
-- Name: executor_canary_events executor_canary_events_event_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.executor_canary_events
    ADD CONSTRAINT executor_canary_events_event_hash_key UNIQUE (event_hash);


--
-- Name: executor_canary_events executor_canary_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.executor_canary_events
    ADD CONSTRAINT executor_canary_events_pkey PRIMARY KEY (id);


--
-- Name: executor_feature_flags executor_feature_flags_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.executor_feature_flags
    ADD CONSTRAINT executor_feature_flags_pkey PRIMARY KEY (feature_name);


--
-- Name: family_param_ranges family_param_ranges_family_strategy_type_id_param_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_param_ranges
    ADD CONSTRAINT family_param_ranges_family_strategy_type_id_param_name_key UNIQUE (family, strategy_type_id, param_name);


--
-- Name: family_param_ranges family_param_ranges_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_param_ranges
    ADD CONSTRAINT family_param_ranges_pkey PRIMARY KEY (id);


--
-- Name: family_stats family_stats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_stats
    ADD CONSTRAINT family_stats_pkey PRIMARY KEY (family);


--
-- Name: fidelity_evaluator_calibrations fidelity_evaluator_calibrations_calibration_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fidelity_evaluator_calibrations
    ADD CONSTRAINT fidelity_evaluator_calibrations_calibration_hash_key UNIQUE (calibration_hash);


--
-- Name: fidelity_evaluator_calibrations fidelity_evaluator_calibrations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fidelity_evaluator_calibrations
    ADD CONSTRAINT fidelity_evaluator_calibrations_pkey PRIMARY KEY (id);


--
-- Name: fidelity_policy_decisions fidelity_policy_decisions_decision_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fidelity_policy_decisions
    ADD CONSTRAINT fidelity_policy_decisions_decision_hash_key UNIQUE (decision_hash);


--
-- Name: fidelity_policy_decisions fidelity_policy_decisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fidelity_policy_decisions
    ADD CONSTRAINT fidelity_policy_decisions_pkey PRIMARY KEY (id);


--
-- Name: fill_detection_metrics fill_detection_metrics_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fill_detection_metrics
    ADD CONSTRAINT fill_detection_metrics_pkey PRIMARY KEY (id);


--
-- Name: firm_hft_policy firm_hft_policy_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_hft_policy
    ADD CONSTRAINT firm_hft_policy_pkey PRIMARY KEY (firm);


--
-- Name: firm_instrument_policy firm_instrument_policy_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_instrument_policy
    ADD CONSTRAINT firm_instrument_policy_pkey PRIMARY KEY (firm, symbol);


--
-- Name: firm_score_runs firm_score_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_score_runs
    ADD CONSTRAINT firm_score_runs_pkey PRIMARY KEY (id);


--
-- Name: forward_test_bench forward_test_bench_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.forward_test_bench
    ADD CONSTRAINT forward_test_bench_pkey PRIMARY KEY (id);


--
-- Name: forward_test_config forward_test_config_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.forward_test_config
    ADD CONSTRAINT forward_test_config_pkey PRIMARY KEY (firm);


--
-- Name: ft_pipeline_config ft_pipeline_config_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ft_pipeline_config
    ADD CONSTRAINT ft_pipeline_config_pkey PRIMARY KEY (id);


--
-- Name: global_stats global_stats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.global_stats
    ADD CONSTRAINT global_stats_pkey PRIMARY KEY (key);


--
-- Name: health_check_runs health_check_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.health_check_runs
    ADD CONSTRAINT health_check_runs_pkey PRIMARY KEY (id);


--
-- Name: instrument_roll_calendar instrument_roll_calendar_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.instrument_roll_calendar
    ADD CONSTRAINT instrument_roll_calendar_pkey PRIMARY KEY (id);


--
-- Name: instruments instruments_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.instruments
    ADD CONSTRAINT instruments_pkey PRIMARY KEY (id);


--
-- Name: l3_fidelity_events l3_fidelity_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.l3_fidelity_events
    ADD CONSTRAINT l3_fidelity_events_pkey PRIMARY KEY (id);


--
-- Name: live_bars live_bars_pk; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_bars
    ADD CONSTRAINT live_bars_pk PRIMARY KEY (instrument_id, timeframe, bar_start_utc);


--
-- Name: live_fills live_fills_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_fills
    ADD CONSTRAINT live_fills_pkey PRIMARY KEY (id);


--
-- Name: live_orders live_orders_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_orders
    ADD CONSTRAINT live_orders_pkey PRIMARY KEY (id);


--
-- Name: live_positions live_positions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_positions
    ADD CONSTRAINT live_positions_pkey PRIMARY KEY (id);


--
-- Name: live_risk_block_events live_risk_block_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_risk_block_events
    ADD CONSTRAINT live_risk_block_events_pkey PRIMARY KEY (live_strategy_id, session_date, reason);


--
-- Name: live_strategies_audit live_strategies_audit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies_audit
    ADD CONSTRAINT live_strategies_audit_pkey PRIMARY KEY (id);


--
-- Name: live_strategies live_strategies_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies
    ADD CONSTRAINT live_strategies_pkey PRIMARY KEY (id);


--
-- Name: live_strategies live_strategies_winner_id_sim_account_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies
    ADD CONSTRAINT live_strategies_winner_id_sim_account_id_key UNIQUE (winner_id, sim_account_id);


--
-- Name: nt_account_snapshots nt_account_snapshots_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_account_snapshots
    ADD CONSTRAINT nt_account_snapshots_pkey PRIMARY KEY (id);


--
-- Name: nt_executions nt_executions_execution_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_executions
    ADD CONSTRAINT nt_executions_execution_id_key UNIQUE (execution_id);


--
-- Name: nt_executions nt_executions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_executions
    ADD CONSTRAINT nt_executions_pkey PRIMARY KEY (id);


--
-- Name: nt_rejection_events nt_rejection_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_rejection_events
    ADD CONSTRAINT nt_rejection_events_pkey PRIMARY KEY (id);


--
-- Name: nt_tick_heartbeats nt_tick_heartbeats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_tick_heartbeats
    ADD CONSTRAINT nt_tick_heartbeats_pkey PRIMARY KEY (id);


--
-- Name: optimizer_state optimizer_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.optimizer_state
    ADD CONSTRAINT optimizer_state_pkey PRIMARY KEY (id);


--
-- Name: payout_eligibility_snapshots payout_eligibility_snapshots_account_id_snapshot_date_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.payout_eligibility_snapshots
    ADD CONSTRAINT payout_eligibility_snapshots_account_id_snapshot_date_key UNIQUE (account_id, snapshot_date);


--
-- Name: payout_eligibility_snapshots payout_eligibility_snapshots_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.payout_eligibility_snapshots
    ADD CONSTRAINT payout_eligibility_snapshots_pkey PRIMARY KEY (id);


--
-- Name: prop_farm_accounts prop_farm_accounts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_accounts
    ADD CONSTRAINT prop_farm_accounts_pkey PRIMARY KEY (id);


--
-- Name: prop_farm_decisions prop_farm_decisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_decisions
    ADD CONSTRAINT prop_farm_decisions_pkey PRIMARY KEY (id);


--
-- Name: prop_farm_payouts prop_farm_payouts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_payouts
    ADD CONSTRAINT prop_farm_payouts_pkey PRIMARY KEY (id);


--
-- Name: regime_history regime_history_date_instrument_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regime_history
    ADD CONSTRAINT regime_history_date_instrument_id_key UNIQUE (date, instrument_id);


--
-- Name: regime_history regime_history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regime_history
    ADD CONSTRAINT regime_history_pkey PRIMARY KEY (id);


--
-- Name: regimes regimes_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regimes
    ADD CONSTRAINT regimes_name_key UNIQUE (name);


--
-- Name: regimes regimes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regimes
    ADD CONSTRAINT regimes_pkey PRIMARY KEY (id);


--
-- Name: research_papers research_papers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_papers
    ADD CONSTRAINT research_papers_pkey PRIMARY KEY (id);


--
-- Name: runs runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_pkey PRIMARY KEY (id);


--
-- Name: session_events session_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_events
    ADD CONSTRAINT session_events_pkey PRIMARY KEY (id);


--
-- Name: session_events session_events_unique_per_day_strategy; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_events
    ADD CONSTRAINT session_events_unique_per_day_strategy UNIQUE (session_date, live_strategy_id);


--
-- Name: session_slippage_records session_slippage_records_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_slippage_records
    ADD CONSTRAINT session_slippage_records_pkey PRIMARY KEY (id);


--
-- Name: session_slippage_records session_slippage_records_seat_window_uniq; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_slippage_records
    ADD CONSTRAINT session_slippage_records_seat_window_uniq UNIQUE (strategy_id, session_start_et, session_end_et);


--
-- Name: sim_accounts sim_accounts_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sim_accounts
    ADD CONSTRAINT sim_accounts_name_key UNIQUE (name);


--
-- Name: sim_accounts sim_accounts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sim_accounts
    ADD CONSTRAINT sim_accounts_pkey PRIMARY KEY (id);


--
-- Name: space_exhaustion space_exhaustion_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.space_exhaustion
    ADD CONSTRAINT space_exhaustion_pkey PRIMARY KEY (id);


--
-- Name: space_exhaustion space_exhaustion_strategy_type_id_instrument_id_regime_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.space_exhaustion
    ADD CONSTRAINT space_exhaustion_strategy_type_id_instrument_id_regime_id_key UNIQUE (strategy_type_id, instrument_id, regime_id);


--
-- Name: strategy_ideas strategy_ideas_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.strategy_ideas
    ADD CONSTRAINT strategy_ideas_pkey PRIMARY KEY (id);


--
-- Name: strategy_types strategy_types_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.strategy_types
    ADD CONSTRAINT strategy_types_pkey PRIMARY KEY (id);


--
-- Name: bandit_live_feedback uq_bandit_live_feedback_verdict; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_live_feedback
    ADD CONSTRAINT uq_bandit_live_feedback_verdict UNIQUE (winner_id, eval_date);


--
-- Name: verification_grant_events verification_grant_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.verification_grant_events
    ADD CONSTRAINT verification_grant_events_pkey PRIMARY KEY (id);


--
-- Name: winner_firm_scores winner_firm_scores_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_firm_scores
    ADD CONSTRAINT winner_firm_scores_pkey PRIMARY KEY (id);


--
-- Name: winner_firm_scores winner_firm_scores_winner_id_firm_account_size_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_firm_scores
    ADD CONSTRAINT winner_firm_scores_winner_id_firm_account_size_key UNIQUE (winner_id, firm, account_size);


--
-- Name: winner_fresh_trades winner_fresh_trades_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_fresh_trades
    ADD CONSTRAINT winner_fresh_trades_pkey PRIMARY KEY (winner_id);


--
-- Name: winner_performance winner_performance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_performance
    ADD CONSTRAINT winner_performance_pkey PRIMARY KEY (id);


--
-- Name: winner_performance winner_performance_winner_id_eval_date_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_performance
    ADD CONSTRAINT winner_performance_winner_id_eval_date_key UNIQUE (winner_id, eval_date);


--
-- Name: winner_score_history winner_score_history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_score_history
    ADD CONSTRAINT winner_score_history_pkey PRIMARY KEY (id);


--
-- Name: winners winners_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winners
    ADD CONSTRAINT winners_pkey PRIMARY KEY (id);


--
-- Name: alert_fires_fired_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX alert_fires_fired_at ON public.alert_fires USING btree (fired_at DESC);


--
-- Name: alert_fires_severity_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX alert_fires_severity_time ON public.alert_fires USING btree (severity, fired_at DESC);


--
-- Name: alert_fires_type_subject_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX alert_fires_type_subject_time ON public.alert_fires USING btree (alert_type, subject_id, fired_at DESC);


--
-- Name: idx_alert_dedup_ack_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_alert_dedup_ack_at ON public.alert_dedup USING btree (ack_at) WHERE (ack_at IS NULL);


--
-- Name: idx_alert_dedup_first_fired; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_alert_dedup_first_fired ON public.alert_dedup USING btree (first_fired);


--
-- Name: idx_archetype_catalog_one_current; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_archetype_catalog_one_current ON public.archetype_catalog_snapshots USING btree (is_current) WHERE is_current;


--
-- Name: idx_archetype_catalog_targets_key; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_catalog_targets_key ON public.archetype_catalog_targets USING btree (archetype_key, execution_fingerprint);


--
-- Name: idx_archetype_certificate_events_current; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_certificate_events_current ON public.archetype_certificate_events USING btree (archetype_key, execution_fingerprint, created_at DESC, id DESC);


--
-- Name: idx_archetype_certificates_current; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_certificates_current ON public.archetype_certificates USING btree (archetype_key, superseded_at);


--
-- Name: idx_archetype_shadow_verdicts_archetype_key; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_shadow_verdicts_archetype_key ON public.archetype_shadow_verdicts USING btree (archetype_key);


--
-- Name: idx_archetype_shadow_verdicts_live_strategy_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_shadow_verdicts_live_strategy_id ON public.archetype_shadow_verdicts USING btree (live_strategy_id);


--
-- Name: idx_archetype_shadow_verdicts_run_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_shadow_verdicts_run_at ON public.archetype_shadow_verdicts USING btree (run_at);


--
-- Name: idx_archetype_verdicts_verified; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_archetype_verdicts_verified ON public.archetype_verdicts USING btree (updated_at DESC) WHERE (status = 'archetype_verified'::text);


--
-- Name: idx_bandit_live_feedback_applied_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bandit_live_feedback_applied_at ON public.bandit_live_feedback USING btree (applied_at);


--
-- Name: idx_bandit_weights_lookup; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bandit_weights_lookup ON public.bandit_weights USING btree (instrument_id, regime_id);


--
-- Name: idx_bandit_weights_unique; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_bandit_weights_unique ON public.bandit_weights USING btree (strategy_type_id, instrument_id, regime_id, mode);


--
-- Name: idx_bench_firm_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bench_firm_status ON public.forward_test_bench USING btree (firm, status);


--
-- Name: idx_bench_one_per_master; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_bench_one_per_master ON public.forward_test_bench USING btree (sim_account_id) WHERE ((status)::text = ANY (ARRAY[('testing'::character varying)::text, ('graduated'::character varying)::text]));


--
-- Name: idx_bench_status_enrolled; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bench_status_enrolled ON public.forward_test_bench USING btree (status, enrolled_at);


--
-- Name: idx_bench_unique_active; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_bench_unique_active ON public.forward_test_bench USING btree (winner_id, firm) WHERE ((status)::text = ANY (ARRAY[('testing'::character varying)::text, ('graduated'::character varying)::text]));


--
-- Name: idx_bench_winner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bench_winner ON public.forward_test_bench USING btree (winner_id);


--
-- Name: idx_blowout_events_firm_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_blowout_events_firm_time ON public.blowout_events USING btree (firm, occurred_at DESC);


--
-- Name: idx_blowout_events_winner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_blowout_events_winner ON public.blowout_events USING btree (winner_id);


--
-- Name: idx_bypass_log_firm_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bypass_log_firm_time ON public.bench_bypass_log USING btree (firm, bypassed_at DESC);


--
-- Name: idx_campaign_safe_capacity_latest_proven; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_campaign_safe_capacity_latest_proven ON public.campaign_safe_capacity_measurements USING btree (measured_at DESC, id DESC) WHERE (verdict = 'proven'::text);


--
-- Name: idx_canary_rollout_events_feature_latest; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_canary_rollout_events_feature_latest ON public.canary_rollout_events USING btree (feature_name, created_at DESC, id DESC);


--
-- Name: idx_eval_manual_overrides_account_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_eval_manual_overrides_account_id ON public.eval_manual_overrides USING btree (account_id);


--
-- Name: idx_eval_manual_overrides_created_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_eval_manual_overrides_created_at ON public.eval_manual_overrides USING btree (created_at DESC);


--
-- Name: idx_evidence_velocity_actions_unapplied; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_evidence_velocity_actions_unapplied ON public.evidence_velocity_actions USING btree (plan_id, disposition) WHERE (applied_at IS NULL);


--
-- Name: idx_evidence_velocity_campaign_reverse_check_latest; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_evidence_velocity_campaign_reverse_check_latest ON public.evidence_velocity_campaign_reverse_check_results USING btree (run_at DESC, id DESC);


--
-- Name: idx_evidence_velocity_daily_cap; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_evidence_velocity_daily_cap ON public.evidence_velocity_applied_actions USING btree (trading_date) WHERE (seat_changed AND (rolled_back_at IS NULL));


--
-- Name: idx_evidence_velocity_repair_budget; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_evidence_velocity_repair_budget ON public.evidence_velocity_repair_cycles USING btree (execution_fingerprint, defect_signature, created_at);


--
-- Name: idx_execution_fidelity_evidence_fingerprint; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_execution_fidelity_evidence_fingerprint ON public.execution_fidelity_evidence_bundles USING btree (execution_fingerprint, category, audit_date DESC, id DESC);


--
-- Name: idx_fidelity_evaluator_calibrations_latest; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fidelity_evaluator_calibrations_latest ON public.fidelity_evaluator_calibrations USING btree (created_at DESC, id DESC);


--
-- Name: idx_fidelity_policy_decisions_bundle; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fidelity_policy_decisions_bundle ON public.fidelity_policy_decisions USING btree (bundle_hash, decided_at DESC, id DESC);


--
-- Name: idx_fill_detection_metrics_detected_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fill_detection_metrics_detected_at ON public.fill_detection_metrics USING btree (detected_at DESC);


--
-- Name: idx_fill_detection_metrics_order; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fill_detection_metrics_order ON public.fill_detection_metrics USING btree (live_order_id);


--
-- Name: idx_fill_detection_metrics_strategy; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fill_detection_metrics_strategy ON public.fill_detection_metrics USING btree (strategy_id);


--
-- Name: idx_fsr_started; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fsr_started ON public.firm_score_runs USING btree (started_at DESC);


--
-- Name: idx_health_check_runs_type_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_health_check_runs_type_time ON public.health_check_runs USING btree (check_type, started_at DESC);


--
-- Name: idx_instruments_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_instruments_active ON public.instruments USING btree (active) WHERE (active = true);


--
-- Name: idx_instruments_family; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_instruments_family ON public.instruments USING btree (family);


--
-- Name: idx_instruments_next_roll_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_instruments_next_roll_date ON public.instruments USING btree (next_roll_date) WHERE (next_roll_date IS NOT NULL);


--
-- Name: idx_instruments_symbol; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_instruments_symbol ON public.instruments USING btree (symbol);


--
-- Name: idx_l3_fidelity_events_seat_ts; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_l3_fidelity_events_seat_ts ON public.l3_fidelity_events USING btree (live_strategy_id, ts DESC);


--
-- Name: idx_live_bars_captured_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_bars_captured_at ON public.live_bars USING btree (captured_at DESC);


--
-- Name: idx_live_fills_order; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_fills_order ON public.live_fills USING btree (live_order_id);


--
-- Name: uq_live_fills_receipt_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_live_fills_receipt_key ON public.live_fills USING btree (receipt_key) WHERE (receipt_key IS NOT NULL);


--
-- Name: idx_live_orders_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_orders_created ON public.live_orders USING btree (created_at);


--
-- Name: idx_live_orders_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_orders_status ON public.live_orders USING btree (status);


--
-- Name: idx_live_orders_strategy; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_orders_strategy ON public.live_orders USING btree (live_strategy_id);


--
-- Name: idx_live_positions_open; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_positions_open ON public.live_positions USING btree (closed_at) WHERE (closed_at IS NULL);


--
-- Name: idx_live_positions_strategy; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_positions_strategy ON public.live_positions USING btree (live_strategy_id);


--
-- Name: idx_live_risk_block_events_seat_last; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_risk_block_events_seat_last ON public.live_risk_block_events USING btree (live_strategy_id, last_blocked_at DESC);


--
-- Name: idx_live_strategies_audit_changed_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_strategies_audit_changed_at ON public.live_strategies_audit USING btree (changed_at DESC);


--
-- Name: idx_live_strategies_audit_row_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_strategies_audit_row_id ON public.live_strategies_audit USING btree (row_id, changed_at DESC);


--
-- Name: idx_live_strategies_audit_txid; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_strategies_audit_txid ON public.live_strategies_audit USING btree (txid);


--
-- Name: idx_live_strategies_enabled; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_strategies_enabled ON public.live_strategies USING btree (is_enabled) WHERE (is_enabled = true);


--
-- Name: idx_live_strategies_orphan_quarantined; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_strategies_orphan_quarantined ON public.live_strategies USING btree (orphan_quarantined_at) WHERE (orphan_quarantined_at IS NOT NULL);


--
-- Name: idx_live_strategies_role; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_live_strategies_role ON public.live_strategies USING btree (role);


--
-- Name: idx_nt_executions_account_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_executions_account_time ON public.nt_executions USING btree (account, nt_time DESC);


--
-- Name: idx_nt_executions_classification; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_executions_classification ON public.nt_executions USING btree (classification) WHERE (classification IS NOT NULL);


--
-- Name: idx_nt_executions_classification_received; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_executions_classification_received ON public.nt_executions USING btree (classification, received_at DESC) WHERE (classification IS NOT NULL);


--
-- Name: idx_nt_executions_received_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_executions_received_at ON public.nt_executions USING btree (received_at DESC);


--
-- Name: idx_nt_executions_unreconciled; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_executions_unreconciled ON public.nt_executions USING btree (received_at) WHERE (reconciled_at IS NULL);


--
-- Name: idx_nt_rejection_events_detected_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_rejection_events_detected_at ON public.nt_rejection_events USING btree (detected_at DESC);


--
-- Name: idx_nt_rejection_events_event_type; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_rejection_events_event_type ON public.nt_rejection_events USING btree (event_type, detected_at DESC);


--
-- Name: idx_nt_snap_account_observed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_snap_account_observed ON public.nt_account_snapshots USING btree (account_name, observed_at DESC);


--
-- Name: idx_nt_snap_received_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_snap_received_at ON public.nt_account_snapshots USING btree (received_at DESC);


--
-- Name: idx_nt_tick_heartbeats_instr_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_tick_heartbeats_instr_time ON public.nt_tick_heartbeats USING btree (instrument, last_tick_utc DESC);


--
-- Name: idx_nt_tick_heartbeats_received; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_nt_tick_heartbeats_received ON public.nt_tick_heartbeats USING btree (received_at DESC);


--
-- Name: idx_optimizer_state_unique; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_optimizer_state_unique ON public.optimizer_state USING btree (strategy_type_id, instrument_id, regime_id, mode);


--
-- Name: idx_payout_eligibility_snapshots_snapshot_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_payout_eligibility_snapshots_snapshot_date ON public.payout_eligibility_snapshots USING btree (snapshot_date DESC);


--
-- Name: idx_regime_history_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_regime_history_date ON public.regime_history USING btree (date DESC);


--
-- Name: idx_regime_history_instrument; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_regime_history_instrument ON public.regime_history USING btree (instrument_id);


--
-- Name: idx_research_papers_reviewed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_research_papers_reviewed ON public.research_papers USING btree (reviewed);


--
-- Name: idx_research_papers_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_research_papers_source ON public.research_papers USING btree (source);


--
-- Name: idx_runs_apex_best_pr; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_apex_best_pr ON public.runs USING btree (apex_best_pr DESC) WHERE (apex_best_pr IS NOT NULL);


--
-- Name: idx_runs_apex_phase1; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_apex_phase1 ON public.runs USING btree (apex_phase1_pr90 DESC) WHERE (apex_phase1_pr90 IS NOT NULL);


--
-- Name: idx_runs_apex_phase2; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_apex_phase2 ON public.runs USING btree (apex_phase2_pr90 DESC) WHERE (apex_phase2_pr90 IS NOT NULL);


--
-- Name: idx_runs_apex_phase3; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_apex_phase3 ON public.runs USING btree (apex_phase3_pr365 DESC) WHERE (apex_phase3_pr365 IS NOT NULL);


--
-- Name: idx_runs_apex_potential; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_apex_potential ON public.runs USING btree (apex_potential_score DESC NULLS LAST) WHERE (apex_potential_score IS NOT NULL);


--
-- Name: idx_runs_base_timeframe; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_base_timeframe ON public.runs USING btree (base_timeframe);


--
-- Name: idx_runs_category_tf; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_category_tf ON public.runs USING btree (strategy_type_id, instrument_id, base_timeframe);


--
-- Name: idx_runs_contract_size; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_contract_size ON public.runs USING btree (contract_size);


--
-- Name: idx_runs_instrument; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_instrument ON public.runs USING btree (instrument_id);


--
-- Name: idx_runs_optimization_mode; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_optimization_mode ON public.runs USING btree (optimization_mode);


--
-- Name: idx_runs_optimization_score; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_optimization_score ON public.runs USING btree (optimization_score DESC NULLS LAST);


--
-- Name: idx_runs_parameter_hash_regime; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_parameter_hash_regime ON public.runs USING btree (parameter_hash, regime_id);


--
-- Name: idx_runs_passed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_passed ON public.runs USING btree (passed_filter) WHERE (passed_filter = true);


--
-- Name: idx_runs_phase1_score; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_phase1_score ON public.runs USING btree (phase1_score DESC NULLS LAST);


--
-- Name: idx_runs_phase2_score; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_phase2_score ON public.runs USING btree (phase2_score DESC NULLS LAST);


--
-- Name: idx_runs_phase3_score; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_phase3_score ON public.runs USING btree (phase3_score DESC NULLS LAST);


--
-- Name: idx_runs_refinement_parent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_refinement_parent ON public.runs USING btree (refinement_parent_id) WHERE (refinement_parent_id IS NOT NULL);


--
-- Name: idx_runs_strategy; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_strategy ON public.runs USING btree (strategy_type_id);


--
-- Name: idx_runs_strategy_instrument; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_strategy_instrument ON public.runs USING btree (strategy_type_id, instrument_id);


--
-- Name: idx_runs_timestamp; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_timestamp ON public.runs USING btree (run_timestamp DESC);


--
-- Name: idx_runs_trades_per_tradeable_day; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_trades_per_tradeable_day ON public.runs USING btree (trades_per_tradeable_day DESC NULLS LAST);


--
-- Name: idx_session_events_sim_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_session_events_sim_date ON public.session_events USING btree (sim_account_id, session_date);


--
-- Name: idx_session_events_strategy; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_session_events_strategy ON public.session_events USING btree (live_strategy_id, session_date DESC);


--
-- Name: idx_sim_accounts_role; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sim_accounts_role ON public.sim_accounts USING btree (role);


--
-- Name: idx_ssr_passing_window; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ssr_passing_window ON public.session_slippage_records USING btree (strategy_id, session_start_et, session_end_et) WHERE (passing = true);


--
-- Name: idx_ssr_winner_session; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ssr_winner_session ON public.session_slippage_records USING btree (winner_id, session_name) WHERE (passing = true);


--
-- Name: idx_strategy_ideas_implemented; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_strategy_ideas_implemented ON public.strategy_ideas USING btree (implemented);


--
-- Name: idx_strategy_types_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_strategy_types_active ON public.strategy_types USING btree (active) WHERE (active = true);


--
-- Name: idx_strategy_types_category; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_strategy_types_category ON public.strategy_types USING btree (category);


--
-- Name: idx_wfs_error; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_error ON public.winner_firm_scores USING btree (error_message) WHERE (error_message IS NOT NULL);


--
-- Name: idx_wfs_firm; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_firm ON public.winner_firm_scores USING btree (firm);


--
-- Name: idx_wfs_firm_score; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_firm_score ON public.winner_firm_scores USING btree (firm, eval_score DESC);


--
-- Name: idx_wfs_news_safe; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_news_safe ON public.winner_firm_scores USING btree (news_safe) WHERE (news_safe IS NOT NULL);


--
-- Name: idx_wfs_stale; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_stale ON public.winner_firm_scores USING btree (data_end_timestamp) WHERE (error_message IS NULL);


--
-- Name: idx_wfs_version; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_version ON public.winner_firm_scores USING btree (firm, score_version);


--
-- Name: idx_wfs_winner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_wfs_winner ON public.winner_firm_scores USING btree (winner_id);


--
-- Name: idx_winner_performance_degradation; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winner_performance_degradation ON public.winner_performance USING btree (degradation_flag) WHERE (degradation_flag = true);


--
-- Name: idx_winner_performance_eval_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winner_performance_eval_date ON public.winner_performance USING btree (eval_date);


--
-- Name: idx_winner_performance_winner_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winner_performance_winner_id ON public.winner_performance USING btree (winner_id);


--
-- Name: idx_winner_score_history_computed_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winner_score_history_computed_at ON public.winner_score_history USING btree (computed_at DESC);


--
-- Name: idx_winner_score_history_winner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winner_score_history_winner ON public.winner_score_history USING btree (winner_id, computed_at DESC);


--
-- Name: idx_winners_apex_phase; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_apex_phase ON public.winners USING btree (apex_phase, apex_pass_rate DESC) WHERE (apex_phase IS NOT NULL);


--
-- Name: idx_winners_apex_potential; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_apex_potential ON public.winners USING btree (apex_potential_score DESC NULLS LAST) WHERE (apex_potential_score IS NOT NULL);


--
-- Name: idx_winners_assignment_ineligible; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_assignment_ineligible ON public.winners USING btree (id) WHERE (assignment_eligible = false);


--
-- Name: idx_winners_base_timeframe; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_base_timeframe ON public.winners USING btree (base_timeframe);


--
-- Name: idx_winners_category_group; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_category_group ON public.winners USING btree (strategy_type_id, instrument_id, ((parameters ->> 'bar_size'::text)));


--
-- Name: idx_winners_category_tf; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_category_tf ON public.winners USING btree (strategy_type_id, instrument_id, base_timeframe);


--
-- Name: idx_winners_contract_size; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_contract_size ON public.winners USING btree (contract_size);


--
-- Name: idx_winners_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_created ON public.winners USING btree (created_at DESC);


--
-- Name: idx_winners_dedup; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_dedup ON public.winners USING btree (strategy_type_id, instrument_id, net_profit, sharpe_ratio);


--
-- Name: idx_winners_discovery_realism_penalty; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_discovery_realism_penalty ON public.winners USING btree (discovery_realism_penalty) WHERE (discovery_realism_penalty IS NOT NULL);


--
-- Name: idx_winners_discovery_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_discovery_source ON public.winners USING btree (discovery_source);


--
-- Name: idx_winners_refinement_score; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_refinement_score ON public.winners USING btree (refinement_status, apex_potential_score DESC NULLS LAST);


--
-- Name: idx_winners_refinement_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_refinement_status ON public.winners USING btree (refinement_status);


--
-- Name: idx_winners_robustness; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_robustness ON public.winners USING btree (robustness_validated, created_at DESC);


--
-- Name: idx_winners_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_status ON public.winners USING btree (status);


--
-- Name: idx_winners_winner_mode; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_winners_winner_mode ON public.winners USING btree (winner_mode);


--
-- Name: runs_stats_cache_singleton_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX runs_stats_cache_singleton_idx ON public.runs_stats_cache USING btree (singleton);


--
-- Name: uniq_live_strategies_winner_seat; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uniq_live_strategies_winner_seat ON public.live_strategies USING btree (winner_id, sim_account_id);


--
-- Name: uniq_roll_calendar; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uniq_roll_calendar ON public.instrument_roll_calendar USING btree (instrument_id, roll_date);


--
-- Name: uq_ev_active_bench_account; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_ev_active_bench_account ON public.forward_test_bench USING btree (sim_account_id) WHERE ((status)::text = ANY ((ARRAY['testing'::character varying, 'graduated'::character varying])::text[]));


--
-- Name: uq_ev_active_bench_winner; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_ev_active_bench_winner ON public.forward_test_bench USING btree (winner_id) WHERE ((status)::text = ANY ((ARRAY['testing'::character varying, 'graduated'::character varying])::text[]));


--
-- Name: uq_ev_enabled_bench_account; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_ev_enabled_bench_account ON public.live_strategies USING btree (sim_account_id) WHERE (((role)::text = 'bench'::text) AND is_enabled);


--
-- Name: uq_ev_enabled_bench_winner; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_ev_enabled_bench_winner ON public.live_strategies USING btree (winner_id) WHERE (((role)::text = 'bench'::text) AND is_enabled);


--
-- Name: live_strategies live_strategies_block_disable_with_open_position; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER live_strategies_block_disable_with_open_position BEFORE UPDATE OF is_enabled ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.block_disable_live_strategy_with_open_position();


--
-- Name: prop_farm_accounts prop_farm_accounts_block_bench_master; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER prop_farm_accounts_block_bench_master BEFORE INSERT OR UPDATE OF status, sim_account_id ON public.prop_farm_accounts FOR EACH ROW EXECUTE FUNCTION public.block_real_account_on_bench_master();


--
-- Name: prop_farm_accounts prop_farm_accounts_seed_balance; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER prop_farm_accounts_seed_balance BEFORE INSERT ON public.prop_farm_accounts FOR EACH ROW EXECUTE FUNCTION public.seed_prop_farm_account_balance();


--
-- Name: sim_accounts sim_accounts_block_role_change; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER sim_accounts_block_role_change BEFORE UPDATE OF role ON public.sim_accounts FOR EACH ROW EXECUTE FUNCTION public.block_role_change_when_linked_to_real_account();


--
-- Name: campaign_activation_transitions trg_campaign_activation_transitions_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_campaign_activation_transitions_immutable BEFORE DELETE OR UPDATE ON public.campaign_activation_transitions FOR EACH ROW EXECUTE FUNCTION public.campaign_activation_transitions_immutable();


--
-- Name: campaign_safe_capacity_measurements trg_campaign_safe_capacity_measurements_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_campaign_safe_capacity_measurements_immutable BEFORE DELETE OR UPDATE ON public.campaign_safe_capacity_measurements FOR EACH ROW EXECUTE FUNCTION public.campaign_safe_capacity_measurements_immutable();


--
-- Name: canary_rollout_config trg_canary_rollout_config_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_canary_rollout_config_updated_at BEFORE INSERT OR UPDATE ON public.canary_rollout_config FOR EACH ROW EXECUTE FUNCTION public.canary_rollout_config_stamp_updated_at();


--
-- Name: canary_rollout_events trg_canary_rollout_events_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_canary_rollout_events_immutable BEFORE DELETE OR UPDATE OR TRUNCATE ON public.canary_rollout_events FOR EACH STATEMENT EXECUTE FUNCTION public.canary_rollout_events_immutable();


--
-- Name: evidence_velocity_actions trg_evidence_velocity_action_payload; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_action_payload BEFORE INSERT OR DELETE OR UPDATE ON public.evidence_velocity_actions FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_action_payload();


--
-- Name: evidence_velocity_applied_actions trg_evidence_velocity_applied_actions_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_applied_actions_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_applied_actions FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_applied_action_immutable();


--
-- Name: evidence_velocity_baseline_audits trg_evidence_velocity_baseline_audit_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_baseline_audit_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_baseline_audits FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_baseline_audit_immutable();


--
-- Name: evidence_velocity_campaign_reverse_check_results trg_evidence_velocity_campaign_reverse_check_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_campaign_reverse_check_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_campaign_reverse_check_results FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_campaign_reverse_check_immutable();


--
-- Name: evidence_velocity_producer_freshness trg_evidence_velocity_freshness_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_freshness_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_producer_freshness FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_snapshot_immutable();


--
-- Name: evidence_velocity_plans trg_evidence_velocity_immutable_plan; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_immutable_plan BEFORE DELETE OR UPDATE ON public.evidence_velocity_plans FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_immutable_plan();


--
-- Name: evidence_velocity_plans trg_evidence_velocity_persist_plan_body; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_persist_plan_body AFTER INSERT ON public.evidence_velocity_plans FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_persist_plan_body();


--
-- Name: evidence_velocity_actions trg_evidence_velocity_plan_actions_bound_action; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER trg_evidence_velocity_plan_actions_bound_action AFTER INSERT ON public.evidence_velocity_actions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_deferred_plan_actions_bound();


--
-- Name: evidence_velocity_plans trg_evidence_velocity_plan_actions_bound_plan; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER trg_evidence_velocity_plan_actions_bound_plan AFTER INSERT ON public.evidence_velocity_plans DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_deferred_plan_actions_bound();


--
-- Name: evidence_velocity_repair_cycles trg_evidence_velocity_repair_cycles_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_repair_cycles_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_repair_cycles FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_snapshot_immutable();


--
-- Name: evidence_velocity_rollback_manifests trg_evidence_velocity_rollback_manifests_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_rollback_manifests_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_rollback_manifests FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_rollback_manifest_immutable();


--
-- Name: evidence_velocity_target_allocations trg_evidence_velocity_target_allocations_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_target_allocations_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_target_allocations FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_snapshot_immutable();


--
-- Name: evidence_velocity_target_blockers trg_evidence_velocity_target_blockers_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_evidence_velocity_target_blockers_immutable BEFORE DELETE OR UPDATE ON public.evidence_velocity_target_blockers FOR EACH ROW EXECUTE FUNCTION public.evidence_velocity_snapshot_immutable();


--
-- Name: execution_fidelity_evidence_bundles trg_execution_fidelity_evidence_bundle_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_execution_fidelity_evidence_bundle_immutable BEFORE DELETE OR UPDATE ON public.execution_fidelity_evidence_bundles FOR EACH ROW EXECUTE FUNCTION public.execution_fidelity_evidence_bundle_immutable();


--
-- Name: executor_canary_events trg_executor_canary_events_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_executor_canary_events_immutable BEFORE DELETE OR UPDATE ON public.executor_canary_events FOR EACH ROW EXECUTE FUNCTION public.executor_canary_events_immutable();


--
-- Name: executor_feature_flags trg_executor_feature_flags_stable_delete_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_executor_feature_flags_stable_delete_guard BEFORE DELETE ON public.executor_feature_flags FOR EACH ROW EXECUTE FUNCTION public.executor_feature_flags_stable_delete_guard();


--
-- Name: executor_feature_flags trg_executor_feature_flags_updated_at; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_executor_feature_flags_updated_at BEFORE INSERT OR UPDATE ON public.executor_feature_flags FOR EACH ROW EXECUTE FUNCTION public.executor_feature_flags_stamp_updated_at();


--
-- Name: fidelity_evaluator_calibrations trg_fidelity_evaluator_calibration_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_fidelity_evaluator_calibration_immutable BEFORE DELETE OR UPDATE ON public.fidelity_evaluator_calibrations FOR EACH ROW EXECUTE FUNCTION public.fidelity_evaluator_calibration_immutable();


--
-- Name: fidelity_policy_decisions trg_fidelity_policy_decision_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_fidelity_policy_decision_immutable BEFORE DELETE OR UPDATE ON public.fidelity_policy_decisions FOR EACH ROW EXECUTE FUNCTION public.fidelity_policy_decision_immutable();


--
-- Name: live_strategies trg_live_strategies_audit_del; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_live_strategies_audit_del AFTER DELETE ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.live_strategies_audit_fn();


--
-- Name: live_strategies trg_live_strategies_audit_ins; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_live_strategies_audit_ins AFTER INSERT ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.live_strategies_audit_fn();


--
-- Name: live_strategies trg_live_strategies_audit_upd; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_live_strategies_audit_upd AFTER UPDATE ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.live_strategies_audit_fn();


--
-- Name: live_strategies trg_live_strategies_canary_isolation; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_live_strategies_canary_isolation BEFORE INSERT OR UPDATE ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.live_strategies_canary_isolation_guard();


--
-- Name: live_strategies trg_live_strategies_verification_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_live_strategies_verification_guard BEFORE INSERT OR UPDATE ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.live_strategies_verification_guard_fn();


--
-- Name: live_strategies trg_revoke_inherited_execution_provenance; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER trg_revoke_inherited_execution_provenance BEFORE UPDATE OF execution_status ON public.live_strategies FOR EACH ROW EXECUTE FUNCTION public.revoke_inherited_execution_provenance();


--
-- Name: archetype_catalog_targets archetype_catalog_targets_snapshot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_catalog_targets
    ADD CONSTRAINT archetype_catalog_targets_snapshot_id_fkey FOREIGN KEY (snapshot_id) REFERENCES public.archetype_catalog_snapshots(id) ON DELETE CASCADE;


--
-- Name: archetype_certificate_events archetype_certificate_events_certificate_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificate_events
    ADD CONSTRAINT archetype_certificate_events_certificate_id_fkey FOREIGN KEY (certificate_id) REFERENCES public.archetype_certificates(id);


--
-- Name: archetype_certificate_events archetype_certificate_events_reopens_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificate_events
    ADD CONSTRAINT archetype_certificate_events_reopens_event_id_fkey FOREIGN KEY (reopens_event_id) REFERENCES public.archetype_certificate_events(id);


--
-- Name: archetype_certificate_events archetype_certificate_events_source_snapshot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.archetype_certificate_events
    ADD CONSTRAINT archetype_certificate_events_source_snapshot_id_fkey FOREIGN KEY (source_snapshot_id) REFERENCES public.archetype_catalog_snapshots(id);


--
-- Name: bandit_weights bandit_weights_instrument_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_weights
    ADD CONSTRAINT bandit_weights_instrument_id_fkey FOREIGN KEY (instrument_id) REFERENCES public.instruments(id);


--
-- Name: bandit_weights bandit_weights_regime_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_weights
    ADD CONSTRAINT bandit_weights_regime_id_fkey FOREIGN KEY (regime_id) REFERENCES public.regimes(id);


--
-- Name: bandit_weights bandit_weights_strategy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bandit_weights
    ADD CONSTRAINT bandit_weights_strategy_type_id_fkey FOREIGN KEY (strategy_type_id) REFERENCES public.strategy_types(id);


--
-- Name: bench_bypass_log bench_bypass_log_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bench_bypass_log
    ADD CONSTRAINT bench_bypass_log_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id);


--
-- Name: campaign_activation_transitions campaign_activation_transitions_mode_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_activation_transitions
    ADD CONSTRAINT campaign_activation_transitions_mode_fkey FOREIGN KEY (mode) REFERENCES public.campaign_activation_modes(mode);


--
-- Name: campaign_activation_transitions campaign_activation_transitions_rolled_back_from_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.campaign_activation_transitions
    ADD CONSTRAINT campaign_activation_transitions_rolled_back_from_fkey FOREIGN KEY (rolled_back_from) REFERENCES public.campaign_activation_transitions(id);


--
-- Name: eval_manual_overrides eval_manual_overrides_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.eval_manual_overrides
    ADD CONSTRAINT eval_manual_overrides_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.prop_farm_accounts(id);


--
-- Name: evidence_velocity_actions evidence_velocity_actions_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_actions
    ADD CONSTRAINT evidence_velocity_actions_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id);


--
-- Name: evidence_velocity_applied_actions evidence_velocity_applied_actions_action_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_applied_actions
    ADD CONSTRAINT evidence_velocity_applied_actions_action_id_fkey FOREIGN KEY (action_id) REFERENCES public.evidence_velocity_actions(id);


--
-- Name: evidence_velocity_applied_actions evidence_velocity_applied_actions_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_applied_actions
    ADD CONSTRAINT evidence_velocity_applied_actions_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id);


--
-- Name: evidence_velocity_campaign_reverse_check_results evidence_velocity_campaign_reverse_check_results_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_campaign_reverse_check_results
    ADD CONSTRAINT evidence_velocity_campaign_reverse_check_results_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id);


--
-- Name: evidence_velocity_producer_freshness evidence_velocity_producer_freshness_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_producer_freshness
    ADD CONSTRAINT evidence_velocity_producer_freshness_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id) ON DELETE CASCADE;


--
-- Name: evidence_velocity_repair_cycles evidence_velocity_repair_cycles_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_repair_cycles
    ADD CONSTRAINT evidence_velocity_repair_cycles_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id);


--
-- Name: evidence_velocity_rollback_manifests evidence_velocity_rollback_manifests_action_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_rollback_manifests
    ADD CONSTRAINT evidence_velocity_rollback_manifests_action_id_fkey FOREIGN KEY (action_id) REFERENCES public.evidence_velocity_actions(id);


--
-- Name: evidence_velocity_rollback_manifests evidence_velocity_rollback_manifests_applied_action_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_rollback_manifests
    ADD CONSTRAINT evidence_velocity_rollback_manifests_applied_action_id_fkey FOREIGN KEY (applied_action_id) REFERENCES public.evidence_velocity_applied_actions(id);


--
-- Name: evidence_velocity_target_allocations evidence_velocity_target_allocations_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_target_allocations
    ADD CONSTRAINT evidence_velocity_target_allocations_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id) ON DELETE CASCADE;


--
-- Name: evidence_velocity_target_blockers evidence_velocity_target_blockers_plan_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evidence_velocity_target_blockers
    ADD CONSTRAINT evidence_velocity_target_blockers_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.evidence_velocity_plans(id) ON DELETE CASCADE;


--
-- Name: family_param_ranges family_param_ranges_strategy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_param_ranges
    ADD CONSTRAINT family_param_ranges_strategy_type_id_fkey FOREIGN KEY (strategy_type_id) REFERENCES public.strategy_types(id);


--
-- Name: forward_test_bench forward_test_bench_firm_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.forward_test_bench
    ADD CONSTRAINT forward_test_bench_firm_fkey FOREIGN KEY (firm) REFERENCES public.forward_test_config(firm) ON DELETE RESTRICT;


--
-- Name: forward_test_bench forward_test_bench_sim_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.forward_test_bench
    ADD CONSTRAINT forward_test_bench_sim_account_id_fkey FOREIGN KEY (sim_account_id) REFERENCES public.sim_accounts(id) ON DELETE RESTRICT;


--
-- Name: forward_test_bench forward_test_bench_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.forward_test_bench
    ADD CONSTRAINT forward_test_bench_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id) ON DELETE RESTRICT;


--
-- Name: instrument_roll_calendar instrument_roll_calendar_instrument_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.instrument_roll_calendar
    ADD CONSTRAINT instrument_roll_calendar_instrument_id_fkey FOREIGN KEY (instrument_id) REFERENCES public.instruments(id);


--
-- Name: live_fills live_fills_live_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_fills
    ADD CONSTRAINT live_fills_live_order_id_fkey FOREIGN KEY (live_order_id) REFERENCES public.live_orders(id);


--
-- Name: live_orders live_orders_live_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_orders
    ADD CONSTRAINT live_orders_live_strategy_id_fkey FOREIGN KEY (live_strategy_id) REFERENCES public.live_strategies(id);


--
-- Name: live_positions live_positions_live_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_positions
    ADD CONSTRAINT live_positions_live_strategy_id_fkey FOREIGN KEY (live_strategy_id) REFERENCES public.live_strategies(id);


--
-- Name: live_risk_block_events live_risk_block_events_live_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_risk_block_events
    ADD CONSTRAINT live_risk_block_events_live_strategy_id_fkey FOREIGN KEY (live_strategy_id) REFERENCES public.live_strategies(id) ON DELETE CASCADE;


--
-- Name: live_strategies live_strategies_sim_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies
    ADD CONSTRAINT live_strategies_sim_account_id_fkey FOREIGN KEY (sim_account_id) REFERENCES public.sim_accounts(id);


--
-- Name: live_strategies live_strategies_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.live_strategies
    ADD CONSTRAINT live_strategies_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id);


--
-- Name: nt_executions nt_executions_matched_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_executions
    ADD CONSTRAINT nt_executions_matched_order_id_fkey FOREIGN KEY (matched_order_id) REFERENCES public.live_orders(id) ON DELETE SET NULL;


--
-- Name: nt_executions nt_executions_matched_position_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.nt_executions
    ADD CONSTRAINT nt_executions_matched_position_id_fkey FOREIGN KEY (matched_position_id) REFERENCES public.live_positions(id) ON DELETE SET NULL;


--
-- Name: optimizer_state optimizer_state_instrument_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.optimizer_state
    ADD CONSTRAINT optimizer_state_instrument_id_fkey FOREIGN KEY (instrument_id) REFERENCES public.instruments(id);


--
-- Name: optimizer_state optimizer_state_regime_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.optimizer_state
    ADD CONSTRAINT optimizer_state_regime_id_fkey FOREIGN KEY (regime_id) REFERENCES public.regimes(id);


--
-- Name: optimizer_state optimizer_state_strategy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.optimizer_state
    ADD CONSTRAINT optimizer_state_strategy_type_id_fkey FOREIGN KEY (strategy_type_id) REFERENCES public.strategy_types(id);


--
-- Name: payout_eligibility_snapshots payout_eligibility_snapshots_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.payout_eligibility_snapshots
    ADD CONSTRAINT payout_eligibility_snapshots_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.prop_farm_accounts(id) ON DELETE CASCADE;


--
-- Name: prop_farm_payouts prop_farm_payouts_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prop_farm_payouts
    ADD CONSTRAINT prop_farm_payouts_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.prop_farm_accounts(id);


--
-- Name: regime_history regime_history_instrument_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regime_history
    ADD CONSTRAINT regime_history_instrument_id_fkey FOREIGN KEY (instrument_id) REFERENCES public.instruments(id);


--
-- Name: regime_history regime_history_regime_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.regime_history
    ADD CONSTRAINT regime_history_regime_id_fkey FOREIGN KEY (regime_id) REFERENCES public.regimes(id);


--
-- Name: runs runs_instrument_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_instrument_id_fkey FOREIGN KEY (instrument_id) REFERENCES public.instruments(id);


--
-- Name: runs runs_refinement_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_refinement_parent_id_fkey FOREIGN KEY (refinement_parent_id) REFERENCES public.runs(id);


--
-- Name: runs runs_regime_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_regime_id_fkey FOREIGN KEY (regime_id) REFERENCES public.regimes(id);


--
-- Name: runs runs_strategy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_strategy_type_id_fkey FOREIGN KEY (strategy_type_id) REFERENCES public.strategy_types(id);


--
-- Name: session_events session_events_live_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_events
    ADD CONSTRAINT session_events_live_strategy_id_fkey FOREIGN KEY (live_strategy_id) REFERENCES public.live_strategies(id) ON DELETE CASCADE;


--
-- Name: session_events session_events_sim_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_events
    ADD CONSTRAINT session_events_sim_account_id_fkey FOREIGN KEY (sim_account_id) REFERENCES public.sim_accounts(id) ON DELETE RESTRICT;


--
-- Name: session_slippage_records session_slippage_records_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_slippage_records
    ADD CONSTRAINT session_slippage_records_strategy_id_fkey FOREIGN KEY (strategy_id) REFERENCES public.live_strategies(id);


--
-- Name: space_exhaustion space_exhaustion_instrument_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.space_exhaustion
    ADD CONSTRAINT space_exhaustion_instrument_id_fkey FOREIGN KEY (instrument_id) REFERENCES public.instruments(id);


--
-- Name: space_exhaustion space_exhaustion_regime_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.space_exhaustion
    ADD CONSTRAINT space_exhaustion_regime_id_fkey FOREIGN KEY (regime_id) REFERENCES public.regimes(id);


--
-- Name: space_exhaustion space_exhaustion_strategy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.space_exhaustion
    ADD CONSTRAINT space_exhaustion_strategy_type_id_fkey FOREIGN KEY (strategy_type_id) REFERENCES public.strategy_types(id);


--
-- Name: strategy_ideas strategy_ideas_source_paper_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.strategy_ideas
    ADD CONSTRAINT strategy_ideas_source_paper_id_fkey FOREIGN KEY (source_paper_id) REFERENCES public.research_papers(id);


--
-- Name: strategy_ideas strategy_ideas_strategy_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.strategy_ideas
    ADD CONSTRAINT strategy_ideas_strategy_type_id_fkey FOREIGN KEY (strategy_type_id) REFERENCES public.strategy_types(id);


--
-- Name: winner_firm_scores winner_firm_scores_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_firm_scores
    ADD CONSTRAINT winner_firm_scores_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id);


--
-- Name: winner_fresh_trades winner_fresh_trades_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_fresh_trades
    ADD CONSTRAINT winner_fresh_trades_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id) ON DELETE CASCADE;


--
-- Name: winner_performance winner_performance_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_performance
    ADD CONSTRAINT winner_performance_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id);


--
-- Name: winner_score_history winner_score_history_winner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winner_score_history
    ADD CONSTRAINT winner_score_history_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.winners(id) ON DELETE CASCADE;


--
-- Name: winners winners_refined_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winners
    ADD CONSTRAINT winners_refined_run_id_fkey FOREIGN KEY (refined_run_id) REFERENCES public.runs(id);


--
-- Name: winners winners_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.winners
    ADD CONSTRAINT winners_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id);


--
-- Name: #1659/#1660 Phase 0 source-execution evidence contracts; Type: TABLE; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_nt_executions_native_execution_id
    ON public.nt_executions USING btree (native_execution_id)
    WHERE (native_execution_id IS NOT NULL);

CREATE TABLE public.execution_intents (
    id uuid NOT NULL,
    live_order_id integer NOT NULL,
    source_account text NOT NULL,
    canonical_contract text NOT NULL,
    requested_action text NOT NULL,
    requested_quantity integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT execution_intents_pkey PRIMARY KEY (id),
    CONSTRAINT execution_intents_live_order_unique UNIQUE (live_order_id),
    CONSTRAINT execution_intents_live_order_fkey FOREIGN KEY (live_order_id) REFERENCES public.live_orders(id) ON DELETE RESTRICT,
    CONSTRAINT execution_intents_source_account_present CHECK ((btrim(source_account) <> ''::text)),
    CONSTRAINT execution_intents_canonical_contract_present CHECK ((btrim(canonical_contract) <> ''::text)),
    CONSTRAINT execution_intents_requested_action_known CHECK ((requested_action = ANY (ARRAY['Buy'::text, 'Sell'::text]))),
    CONSTRAINT execution_intents_requested_quantity_positive CHECK ((requested_quantity > 0))
);

CREATE TABLE public.execution_transport_attempts (
    id uuid NOT NULL,
    execution_intent_id uuid NOT NULL,
    attempt_number integer NOT NULL,
    transport_name text NOT NULL,
    attempted_at timestamp with time zone NOT NULL,
    transport_state text NOT NULL,
    transport_accepted_at timestamp with time zone,
    completed_at timestamp with time zone,
    transport_response jsonb,
    CONSTRAINT execution_transport_attempts_pkey PRIMARY KEY (id),
    CONSTRAINT execution_transport_attempts_intent_fkey FOREIGN KEY (execution_intent_id) REFERENCES public.execution_intents(id) ON DELETE RESTRICT,
    CONSTRAINT execution_transport_attempts_intent_attempt_unique UNIQUE (execution_intent_id, attempt_number),
    CONSTRAINT execution_transport_attempts_number_positive CHECK ((attempt_number > 0)),
    CONSTRAINT execution_transport_attempts_transport_present CHECK ((btrim(transport_name) <> ''::text)),
    CONSTRAINT execution_transport_attempts_state_known CHECK ((transport_state = ANY (ARRAY['pending'::text, 'accepted'::text, 'rejected'::text, 'uncertain'::text]))),
    CONSTRAINT execution_transport_attempts_acceptance_timestamp CHECK (((transport_state <> 'accepted'::text) OR (transport_accepted_at IS NOT NULL))),
    CONSTRAINT execution_transport_attempts_acceptance_time_order CHECK (((transport_accepted_at IS NULL) OR (transport_accepted_at >= attempted_at))),
    CONSTRAINT execution_transport_attempts_completed_time_order CHECK (((completed_at IS NULL) OR (completed_at >= attempted_at))),
    CONSTRAINT execution_transport_attempts_completion_after_acceptance CHECK (((completed_at IS NULL) OR (transport_accepted_at IS NULL) OR (completed_at >= transport_accepted_at)))
);

CREATE INDEX idx_execution_transport_attempts_settlement
    ON public.execution_transport_attempts USING btree (attempted_at)
    WHERE (transport_state = ANY (ARRAY['pending'::text, 'uncertain'::text]));

-- #2134 durable pre-dispatch reservations + dispatcher lease (same DDL as
-- scripts/migrate_2026-10-09_2134_dispatch_reservations.sql).
CREATE TABLE public.execution_dispatchers (
    id uuid NOT NULL,
    host text NOT NULL,
    pid integer NOT NULL,
    started_at timestamp with time zone NOT NULL,
    registered_at timestamp with time zone DEFAULT now() NOT NULL,
    heartbeat_at timestamp with time zone DEFAULT now() NOT NULL,
    enforces_reservations boolean DEFAULT true NOT NULL,
    CONSTRAINT execution_dispatchers_pkey PRIMARY KEY (id),
    CONSTRAINT execution_dispatchers_host_present CHECK ((btrim(host) <> ''::text)),
    CONSTRAINT execution_dispatchers_start_order CHECK ((started_at <= registered_at))
);

CREATE INDEX execution_dispatchers_heartbeat_idx
    ON public.execution_dispatchers USING btree (heartbeat_at);

CREATE TABLE public.execution_dispatcher_heartbeats (
    dispatcher_id uuid NOT NULL,
    beat_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT execution_dispatcher_heartbeats_pkey PRIMARY KEY (dispatcher_id, beat_at)
);

CREATE INDEX execution_dispatcher_heartbeats_time_idx
    ON public.execution_dispatcher_heartbeats USING btree (beat_at);

CREATE TABLE public.execution_dispatch_reservations (
    id uuid NOT NULL,
    execution_intent_id uuid,
    live_strategy_id integer NOT NULL,
    source_account text NOT NULL,
    canonical_contract text NOT NULL,
    resolved_contract text,
    requested_action text NOT NULL,
    requested_quantity integer NOT NULL,
    dispatch_attempt integer NOT NULL,
    dispatcher_started_at timestamp with time zone NOT NULL,
    dispatcher_pid integer,
    dispatcher_id uuid NOT NULL,
    reserved_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT execution_dispatch_reservations_pkey PRIMARY KEY (id),
    CONSTRAINT execution_dispatch_reservations_account_present CHECK ((btrim(source_account) <> ''::text)),
    CONSTRAINT execution_dispatch_reservations_contract_present CHECK ((btrim(canonical_contract) <> ''::text)),
    CONSTRAINT execution_dispatch_reservations_action_known CHECK ((requested_action = ANY (ARRAY['Buy'::text, 'Sell'::text]))),
    CONSTRAINT execution_dispatch_reservations_quantity_positive CHECK ((requested_quantity > 0)),
    CONSTRAINT execution_dispatch_reservations_attempt_positive CHECK ((dispatch_attempt > 0)),
    CONSTRAINT execution_dispatch_reservations_epoch_order CHECK ((dispatcher_started_at <= reserved_at))
);

CREATE INDEX execution_dispatch_reservations_account_time_idx
    ON public.execution_dispatch_reservations USING btree (lower(btrim(source_account)), reserved_at);

CREATE INDEX execution_dispatch_reservations_intent_idx
    ON public.execution_dispatch_reservations USING btree (execution_intent_id)
    WHERE (execution_intent_id IS NOT NULL);

CREATE INDEX execution_dispatch_reservations_strategy_time_idx
    ON public.execution_dispatch_reservations USING btree (live_strategy_id, reserved_at);

-- #1936 additive receipt schema (same DDL as migration v5.2.12).

-- #1936: immutable, append-only evidence for every edge score attempt.  No
-- historical rows are manufactured; legacy winners simply have no receipt.
DO $$ BEGIN
    CREATE TYPE edge_verdict_reason AS ENUM (
        'defer_discovery_boundary_missing', 'defer_backtest_error', 'defer_compute_error', 'defer_split_error', 'defer_ci_error', 'defer_regime_error',
        'defer_bad_trade_mark', 'defer_oos_metrics_missing', 'defer_oos_metric_nonfinite',
        'defer_insufficient_oos_trades', 'defer_insample_expectancy_missing',
        'defer_regime_anomalous', 'defer_appeal_not_ripe', 'reject_ci_includes_zero',
        'reject_nonpositive_insample_expectancy', 'reject_expectancy_below_floor',
        'pass_edge_generalizes', 'unknown'
    );
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE edge_verdict_attempt_kind AS ENUM ('validation', 'appeal', 'rescore');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE OR REPLACE FUNCTION edge_failed_conditions_distinct(values_array text[])
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT cardinality(values_array) = count(DISTINCT value)
    FROM unnest(values_array) AS value
$$;

CREATE TABLE IF NOT EXISTS edge_verdict_receipts (
    id BIGSERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    attempt_kind edge_verdict_attempt_kind NOT NULL,
    verdict_status TEXT NOT NULL CHECK (verdict_status IN ('discovered', 'edge_validated', 'edge_rejected', 'edge_rejected_final')),
    decisive_reason edge_verdict_reason NOT NULL,
    failed_conditions TEXT[] NOT NULL DEFAULT '{}',
    human_reason TEXT,
    gate_version TEXT NOT NULL,
    fill_model TEXT NOT NULL,
    scoring_fingerprint CHAR(64) NOT NULL CHECK (scoring_fingerprint ~ '^[0-9a-f]{64}$'),
    gate_config JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(gate_config) = 'object'),
    data_context JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(data_context) = 'object'),
    insample_expectancy DOUBLE PRECISION,
    oos_expectancy DOUBLE PRECISION,
    oos_ci_low DOUBLE PRECISION,
    oos_trade_count INTEGER,
    is_error_defer BOOLEAN NOT NULL DEFAULT false,
    prior_verdict TEXT,
    rescore_batch TEXT,
    appeal_consumed BOOLEAN NOT NULL DEFAULT false,
    CONSTRAINT edge_verdict_receipts_failed_conditions_closed_set CHECK (
      failed_conditions <@ ARRAY[
        'oos_expectancy_missing', 'oos_ci_low_missing', 'oos_trade_count_missing',
        'oos_metric_nonfinite', 'oos_expectancy_nonpositive', 'insufficient_oos_trades', 'ci_includes_zero',
        'insample_expectancy_missing', 'insample_expectancy_nonpositive',
        'expectancy_below_floor', 'regime_anomalous', 'appeal_not_ripe'
      ]::text[]
    ),
    CONSTRAINT edge_verdict_receipts_conditions_distinct CHECK (edge_failed_conditions_distinct(failed_conditions)),
    CONSTRAINT edge_verdict_receipts_trade_count_nonnegative CHECK (oos_trade_count IS NULL OR oos_trade_count >= 0)
);

CREATE INDEX IF NOT EXISTS idx_edge_verdict_receipts_winner_attempt
    ON edge_verdict_receipts (winner_id, attempted_at DESC);

CREATE OR REPLACE FUNCTION prevent_edge_verdict_receipt_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'edge_verdict_receipts is append-only';
END $$;

DROP TRIGGER IF EXISTS edge_verdict_receipts_immutable ON edge_verdict_receipts;
CREATE TRIGGER edge_verdict_receipts_immutable
    BEFORE UPDATE OR DELETE ON edge_verdict_receipts
    FOR EACH ROW EXECUTE FUNCTION prevent_edge_verdict_receipt_mutation();

-- Production runtime cannot CREATE in public. Apply as the migration owner;
-- runtime needs only append/read rights, including after restrictive defaults.
REVOKE ALL ON edge_verdict_receipts FROM ralph;
GRANT SELECT, INSERT ON edge_verdict_receipts TO ralph;
GRANT USAGE, SELECT ON SEQUENCE edge_verdict_receipts_id_seq TO ralph;
REVOKE UPDATE, DELETE, TRUNCATE ON edge_verdict_receipts FROM ralph;

DROP TRIGGER IF EXISTS edge_verdict_receipts_no_truncate ON edge_verdict_receipts;
CREATE TRIGGER edge_verdict_receipts_no_truncate
    BEFORE TRUNCATE ON edge_verdict_receipts
    FOR EACH STATEMENT EXECUTE FUNCTION prevent_edge_verdict_receipt_mutation();

COMMENT ON TABLE edge_verdict_receipts IS
    'Issue #1936: one structured receipt per edge score attempt; absent legacy receipts mean unknown, never inferred.';


--
-- PostgreSQL database dump complete
--

\unrestrict iy4hU27AhLR9Vg7qAgVuKoIww4c2kbf5H18btqfjfYrMf9hvtCNQPCQRmPR46Nn
