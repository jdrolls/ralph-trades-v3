-- #1617: signed, bounded native pre-action capture. It appends evidence and
-- derives the terminalizer attempt-context row from that verified payload;
-- it does not create executor permits, completion, drain, or copier authority.
-- Native keys are provisioned separately by the DB owner.
\set ON_ERROR_STOP on
\if :{?expected_database}
SELECT current_database() = :'expected_database' AS native_capture_database_matches \gset native_capture_probe_
\if :native_capture_probe_native_capture_database_matches
\else
\echo 'wrong database for native copier capture migration'
DO $$ BEGIN RAISE EXCEPTION 'wrong database for native copier capture migration'; END $$;
\endif
\else
\echo 'expected_database is mandatory for native copier capture migration'
DO $$ BEGIN RAISE EXCEPTION 'expected_database is mandatory for native copier capture migration'; END $$;
\endif
DO $$ BEGIN
  IF current_user <> (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database())
     OR session_user <> current_user THEN
    RAISE EXCEPTION 'native copier capture migration requires database owner session';
  END IF;
END $$;

BEGIN;

CREATE TABLE IF NOT EXISTS public.production_capability_copier_native_observer_keys_v1 (
  key_id text PRIMARY KEY CHECK (key_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  observer_id text NOT NULL CHECK (observer_id = 'ralph-native-copier-observer'),
  observer_host text NOT NULL CHECK (observer_host = 'nt-windows'),
  observer_session_id text NOT NULL CHECK (observer_session_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  expected_addon_sha256 text NOT NULL CHECK (expected_addon_sha256 ~ '^[0-9a-f]{64}$'),
  expected_addon_mvid text NOT NULL CHECK (expected_addon_mvid ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'),
  expected_source_sha256 text NOT NULL CHECK (expected_source_sha256 ~ '^[0-9a-f]{64}$'),
  expected_activation_receipt_digest text NOT NULL CHECK (expected_activation_receipt_digest ~ '^[0-9a-f]{64}$'),
  secret bytea NOT NULL CHECK (octet_length(secret) >= 32),
  active boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS public.production_capability_copier_native_captures_v1 (
  capture_id text PRIMARY KEY CHECK (capture_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  intent_id uuid NOT NULL,
  execution_claim_id uuid NOT NULL,
  pre_action_observation_id text NOT NULL,
  grant_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  lease_generation bigint NOT NULL CHECK (lease_generation BETWEEN 1 AND 999999999),
  nonce text NOT NULL CHECK (nonce ~ '^[0-9a-f]{32}$'),
  observer_key_id text NOT NULL REFERENCES public.production_capability_copier_native_observer_keys_v1(key_id),
  observer_id text NOT NULL,
  observer_host text NOT NULL,
  observer_session_id text NOT NULL,
  native_pid integer NOT NULL CHECK (native_pid > 0),
  native_process_start_ticks bigint NOT NULL CHECK (native_process_start_ticks > 0),
  native_root_hwnd bigint NOT NULL CHECK (native_root_hwnd > 0),
  native_session_id integer NOT NULL CHECK (native_session_id > 0),
  action_plan_digest text NOT NULL CHECK (action_plan_digest ~ '^[0-9a-f]{64}$'),
  desired_topology_digest text NOT NULL CHECK (desired_topology_digest ~ '^[0-9a-f]{64}$'),
  exclusion_attestation_digest text NOT NULL CHECK (exclusion_attestation_digest ~ '^[0-9a-f]{64}$'),
  source_roster_count integer NOT NULL CHECK (source_roster_count BETWEEN 1 AND 1024),
  source_roster_digest text NOT NULL CHECK (source_roster_digest ~ '^[0-9a-f]{64}$'),
  captured_at timestamptz NOT NULL,
  replay_id text NOT NULL CHECK (replay_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  assembly_sha256 text NOT NULL CHECK (assembly_sha256 = '21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47'),
  addon_sha256 text NOT NULL CHECK (addon_sha256 ~ '^[0-9a-f]{64}$'),
  addon_mvid text NOT NULL CHECK (addon_mvid ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'),
  source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
  activation_receipt_digest text NOT NULL CHECK (activation_receipt_digest ~ '^[0-9a-f]{64}$'),
  capture_payload jsonb NOT NULL CHECK (jsonb_typeof(capture_payload) = 'object'),
  signature text NOT NULL CHECK (signature ~ '^[0-9a-f]{64}$'),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (intent_id),
  UNIQUE (execution_claim_id),
  UNIQUE (observer_id, replay_id),
  UNIQUE (nonce)
);

ALTER TABLE public.production_capability_copier_attempt_context_v2
  ADD COLUMN IF NOT EXISTS observer_addon_sha256 text CHECK (observer_addon_sha256 ~ '^[0-9a-f]{64}$'),
  ADD COLUMN IF NOT EXISTS observer_addon_mvid text CHECK (observer_addon_mvid ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'),
  ADD COLUMN IF NOT EXISTS observer_source_sha256 text CHECK (observer_source_sha256 ~ '^[0-9a-f]{64}$'),
  ADD COLUMN IF NOT EXISTS activation_receipt_digest text CHECK (activation_receipt_digest ~ '^[0-9a-f]{64}$');

CREATE OR REPLACE FUNCTION public.production_capability_copier_native_capture_append_only()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN RAISE EXCEPTION 'native copier captures are append-only'; END $$;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='copier_native_capture_v1_no_mutation'
                 AND tgrelid='public.production_capability_copier_native_captures_v1'::regclass) THEN
    CREATE TRIGGER copier_native_capture_v1_no_mutation BEFORE UPDATE OR DELETE
      ON public.production_capability_copier_native_captures_v1 FOR EACH ROW
      EXECUTE FUNCTION public.production_capability_copier_native_capture_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='copier_native_capture_v1_no_truncate'
                 AND tgrelid='public.production_capability_copier_native_captures_v1'::regclass) THEN
    CREATE TRIGGER copier_native_capture_v1_no_truncate BEFORE TRUNCATE
      ON public.production_capability_copier_native_captures_v1 FOR EACH STATEMENT
      EXECUTE FUNCTION public.production_capability_copier_native_capture_append_only();
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_record_copier_native_capture_v1(
  p_capture jsonb, p_signature text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  expected_keys text[] := ARRAY[
    'protocol','phase','copier_id','durable_intent_id','execution_claim_id','pre_action_observation_id',
    'grant_id','lease_id','lease_generation','nonce','action_plan_digest','desired_topology_digest',
    'exclusion_attestation_digest','observer_key_id','observer_id','observer_host','observer_session_id',
    'native_pid','native_process_start_ticks','native_root_hwnd','native_session_id','captured_at',
    'replay_id','apex_assembly_sha256','status','inventory_stable','target_master_present',
    'reserved_master_count','target_tab_selected','filter_empty','instrument_exact','expected_source_count',
    'row_count','row_source_set_exact','follower_found','follower_ratio_one','follower_cross_off',
    'follower_copy_off','source_roster_digest','authoritative_topology','signature',
    'observer_addon_sha256','observer_addon_mvid','observer_source_sha256','activation_receipt_digest'
  ];
  i public.production_capability_intents%ROWTYPE;
  g public.production_capability_grants%ROWTYPE;
  l public.production_capability_leases%ROWTYPE;
  o public.production_capability_copier_observations%ROWTYPE;
  c public.production_capability_copier_observation_claims%ROWTYPE;
  k public.production_capability_copier_native_observer_keys_v1%ROWTYPE;
  killed boolean;
  captured timestamptz;
  canonical text;
  expected_signature text;
  claimed_at timestamptz;
  now_at timestamptz;
BEGIN
  IF NOT (session_user = current_user OR pg_has_role(session_user,'ralph_production_capability','member'))
     OR p_capture IS NULL OR jsonb_typeof(p_capture) IS DISTINCT FROM 'object'
     OR pg_column_size(p_capture) > 65536
     OR (SELECT count(*) FROM jsonb_object_keys(p_capture)) <> cardinality(expected_keys)
     OR p_capture - expected_keys <> '{}'::jsonb
     OR p_signature IS NULL OR p_signature !~ '^[0-9a-f]{64}$'
     OR p_capture->>'protocol' IS DISTINCT FROM 'ralph-copier-native-capture-v1'
     OR p_capture->>'phase' IS DISTINCT FROM 'pre_action'
     OR p_capture->>'copier_id' IS DISTINCT FROM 'test-only:1617:SimRalph-test:ES:SimRalph-147'
     OR p_capture->>'status' IS DISTINCT FROM 'reserved_master_candidate'
     OR p_capture->>'apex_assembly_sha256' IS DISTINCT FROM '21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47'
     OR p_capture->>'durable_intent_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_capture->>'execution_claim_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_capture->>'grant_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_capture->>'lease_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_capture->>'nonce' !~ '^[0-9a-f]{32}$'
     OR p_capture->>'action_plan_digest' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'desired_topology_digest' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'exclusion_attestation_digest' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'source_roster_digest' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'observer_addon_sha256' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'observer_addon_mvid' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_capture->>'observer_source_sha256' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'activation_receipt_digest' !~ '^[0-9a-f]{64}$'
     OR p_capture->>'observer_key_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_capture->>'observer_id' IS DISTINCT FROM 'ralph-native-copier-observer'
     OR p_capture->>'observer_host' IS DISTINCT FROM 'nt-windows'
     OR p_capture->>'observer_session_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_capture->>'pre_action_observation_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_capture->>'replay_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_capture->>'lease_generation' !~ '^[1-9][0-9]{0,8}$'
     OR p_capture->>'native_pid' !~ '^[1-9][0-9]{0,8}$'
     OR p_capture->>'native_process_start_ticks' !~ '^[1-9][0-9]{0,18}$'
     OR p_capture->>'native_root_hwnd' !~ '^[1-9][0-9]{0,18}$'
     OR p_capture->>'native_session_id' !~ '^[1-9][0-9]{0,8}$'
     OR p_capture->>'expected_source_count' !~ '^[1-9][0-9]{0,3}$'
     OR p_capture->>'row_count' !~ '^[1-9][0-9]{0,3}$'
     OR p_capture->>'reserved_master_count' IS DISTINCT FROM '1'
     OR jsonb_typeof(p_capture->'lease_generation') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'native_pid') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'native_process_start_ticks') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'native_root_hwnd') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'native_session_id') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'expected_source_count') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'row_count') IS DISTINCT FROM 'number'
     OR jsonb_typeof(p_capture->'reserved_master_count') IS DISTINCT FROM 'number'
     OR p_capture->>'expected_source_count' IS DISTINCT FROM p_capture->>'row_count'
     OR (p_capture->>'expected_source_count')::integer > 1024
     OR jsonb_typeof(p_capture->'inventory_stable') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'target_master_present') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'target_tab_selected') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'filter_empty') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'instrument_exact') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'row_source_set_exact') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'follower_found') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'follower_ratio_one') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'follower_cross_off') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'follower_copy_off') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_capture->'authoritative_topology') IS DISTINCT FROM 'boolean'
     OR p_capture->>'inventory_stable' IS DISTINCT FROM 'true'
     OR p_capture->>'target_master_present' IS DISTINCT FROM 'true'
     OR p_capture->>'target_tab_selected' IS DISTINCT FROM 'true'
     OR p_capture->>'filter_empty' IS DISTINCT FROM 'true'
     OR p_capture->>'instrument_exact' IS DISTINCT FROM 'true'
     OR p_capture->>'row_source_set_exact' IS DISTINCT FROM 'true'
     OR p_capture->>'follower_found' IS DISTINCT FROM 'true'
     OR p_capture->>'follower_ratio_one' IS DISTINCT FROM 'true'
     OR p_capture->>'follower_cross_off' IS DISTINCT FROM 'true'
     OR p_capture->>'follower_copy_off' IS DISTINCT FROM 'true'
     OR p_capture->>'authoritative_topology' IS DISTINCT FROM 'false'
     OR p_capture->>'captured_at' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00$'
     OR p_capture->>'signature' IS DISTINCT FROM p_signature THEN RETURN false; END IF;
  IF EXISTS (SELECT 1 FROM unnest(ARRAY[
       'protocol','phase','copier_id','durable_intent_id','execution_claim_id','pre_action_observation_id',
       'grant_id','lease_id','nonce','action_plan_digest','desired_topology_digest',
       'exclusion_attestation_digest','observer_key_id','observer_id','observer_host','observer_session_id',
       'captured_at','replay_id','apex_assembly_sha256','status','source_roster_digest','signature',
       'observer_addon_sha256','observer_addon_mvid','observer_source_sha256','activation_receipt_digest'
     ]) AS fields(field_name)
     WHERE jsonb_typeof(p_capture->fields.field_name) IS DISTINCT FROM 'string')
     THEN RETURN false; END IF;
  captured := (p_capture->>'captured_at')::timestamptz;
  IF captured IS NULL OR captured > clock_timestamp() OR captured < clock_timestamp()-interval '10 seconds' THEN RETURN false; END IF;

  SELECT is_active INTO killed FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  IF NOT FOUND OR killed IS DISTINCT FROM false THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id=(p_capture->>'durable_intent_id')::uuid;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id=i.grant_id FOR SHARE;
  IF NOT FOUND OR g.grant_state IS DISTINCT FROM 'active' OR g.expires_at <= clock_timestamp()
     OR g.operation IS DISTINCT FROM 'copier_repair' OR g.owner_id IS DISTINCT FROM i.owner_id
     OR g.scope_digest IS DISTINCT FROM i.scope_digest
     OR public.production_capability_scope_matches_operation(g.operation,g.scope) IS NOT TRUE
     OR g.scope->>'host' IS DISTINCT FROM 'nt-windows'
     OR g.scope->>'account_id' IS DISTINCT FROM 'SimRalph-147'
     OR g.scope->>'instrument' IS DISTINCT FROM 'ES 12-26'
     OR g.scope->>'copier_id' IS DISTINCT FROM 'test-only:1617:SimRalph-test:ES:SimRalph-147'
     OR g.scope->>'order_id' IS NOT NULL OR g.scope->>'feed' IS NOT NULL
     OR g.scope->>'quantity' IS NOT NULL OR g.scope->>'side' IS NOT NULL
     OR g.scope->>'provider' IS NOT NULL THEN RETURN false; END IF;
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id=i.lease_id FOR SHARE;
  IF NOT FOUND OR l.lease_state IS DISTINCT FROM 'active' OR l.expires_at <= clock_timestamp()
     OR l.grant_id IS DISTINCT FROM g.grant_id OR l.owner_id IS DISTINCT FROM i.owner_id THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id=i.intent_id FOR UPDATE;
  IF NOT FOUND OR i.execution_state IS DISTINCT FROM 'claimed'
     OR i.execution_claim_id IS DISTINCT FROM (p_capture->>'execution_claim_id')::uuid
     OR i.execution_claim_owner IS DISTINCT FROM i.owner_id OR i.operation IS DISTINCT FROM 'copier_repair'
     OR i.grant_id IS DISTINCT FROM g.grant_id OR i.lease_id IS DISTINCT FROM l.lease_id
     OR (p_capture->>'grant_id')::uuid IS DISTINCT FROM g.grant_id
     OR (p_capture->>'lease_id')::uuid IS DISTINCT FROM l.lease_id
     OR i.scope->>'copier_id' IS DISTINCT FROM p_capture->>'copier_id'
     OR i.scope IS DISTINCT FROM g.scope
     OR i.scope->>'host' IS DISTINCT FROM 'nt-windows'
     OR i.scope->>'account_id' IS DISTINCT FROM 'SimRalph-147'
     OR i.scope->>'instrument' IS DISTINCT FROM 'ES 12-26'
     OR i.scope->>'order_id' IS NOT NULL OR i.scope->>'feed' IS NOT NULL
     OR i.scope->>'quantity' IS NOT NULL OR i.scope->>'side' IS NOT NULL
     OR i.scope->>'provider' IS NOT NULL
     OR EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id=i.intent_id)
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id=i.intent_id)
     OR COALESCE(public.production_capability_risk_is_current(i.risk_attestation_id,g.incident_id,g.grant_id,
       l.lease_id,i.owner_id,g.scope_digest,i.source_intent_id,g.operation,g.scope),false) IS NOT TRUE
     THEN RETURN false; END IF;
  claimed_at := i.execution_claimed_at;
  IF claimed_at IS NULL OR captured < claimed_at
     OR captured > claimed_at + interval '30 seconds'
     OR clock_timestamp() >= claimed_at + interval '30 seconds'
     OR EXISTS (SELECT 1 FROM public.production_capability_copier_attempt_context_v2
                 WHERE intent_id=i.intent_id) THEN RETURN false; END IF;
  SELECT * INTO c FROM public.production_capability_copier_observation_claims
   WHERE observation_id=p_capture->>'pre_action_observation_id' FOR SHARE;
  IF NOT FOUND OR c.durable_intent_id IS DISTINCT FROM i.intent_id
     OR c.execution_claim_id IS DISTINCT FROM i.execution_claim_id OR c.owner_id IS DISTINCT FROM i.owner_id
     OR c.copier_id IS DISTINCT FROM i.scope->>'copier_id' THEN RETURN false; END IF;
  -- Reuse the pre-action guard so its observer-key row is checked and held
  -- FOR SHARE in this transaction. A concurrent key revocation cannot race
  -- successful capture ingestion.
  IF COALESCE(public.production_capability_revalidate_copier_execution(
       i.intent_id,i.execution_claim_id,i.owner_id,c.observation_id),false) IS NOT TRUE
     THEN RETURN false; END IF;
  SELECT * INTO o FROM public.production_capability_copier_observations
   WHERE observation_id=c.observation_id FOR SHARE;
  IF NOT FOUND OR o.durable_intent_id IS DISTINCT FROM i.intent_id
     OR o.desired_topology_digest IS DISTINCT FROM p_capture->>'desired_topology_digest'
     OR o.exclusion_attestation_digest IS DISTINCT FROM p_capture->>'exclusion_attestation_digest'
     OR o.repair_plan_digest IS DISTINCT FROM p_capture->>'action_plan_digest'
     OR o.observed_at > clock_timestamp() OR o.observed_at < clock_timestamp()-interval '10 seconds'
     THEN RETURN false; END IF;
  SELECT * INTO k FROM public.production_capability_copier_native_observer_keys_v1
   WHERE key_id=p_capture->>'observer_key_id' FOR SHARE;
  IF NOT FOUND OR k.active IS DISTINCT FROM true
     OR k.observer_id IS DISTINCT FROM p_capture->>'observer_id'
     OR k.observer_host IS DISTINCT FROM p_capture->>'observer_host'
     OR k.observer_session_id IS DISTINCT FROM p_capture->>'observer_session_id'
     OR k.expected_addon_sha256 IS DISTINCT FROM p_capture->>'observer_addon_sha256'
     OR k.expected_addon_mvid IS DISTINCT FROM p_capture->>'observer_addon_mvid'
     OR k.expected_source_sha256 IS DISTINCT FROM p_capture->>'observer_source_sha256'
     OR k.expected_activation_receipt_digest IS DISTINCT FROM p_capture->>'activation_receipt_digest' THEN RETURN false; END IF;
  canonical := public.production_capability_canonical_json_v2(p_capture - 'signature');
  expected_signature := encode(public.production_capability_crypto_hmac(convert_to(canonical,'UTF8'),k.secret),'hex');
  IF expected_signature IS DISTINCT FROM p_signature THEN RETURN false; END IF;
  -- Sample once after the final key lock. Lock waits cannot make an expired
  -- claim, pre-observation, grant, lease, or capture look current.
  now_at := clock_timestamp();
  IF g.expires_at IS NULL OR g.expires_at <= now_at
     OR l.expires_at IS NULL OR l.expires_at <= now_at
     OR captured > now_at OR captured < now_at-interval '10 seconds'
     OR claimed_at IS NULL OR captured < claimed_at
     OR captured > claimed_at + interval '30 seconds'
     OR now_at >= claimed_at + interval '30 seconds'
     OR o.observed_at IS NULL OR o.observed_at > now_at OR o.observed_at < now_at-interval '10 seconds'
     OR COALESCE(public.production_capability_risk_is_current(i.risk_attestation_id,g.incident_id,
       g.grant_id,l.lease_id,i.owner_id,g.scope_digest,i.source_intent_id,g.operation,g.scope),false) IS NOT TRUE
     THEN RETURN false; END IF;
  INSERT INTO public.production_capability_copier_native_captures_v1(
    capture_id,intent_id,execution_claim_id,pre_action_observation_id,grant_id,lease_id,lease_generation,
    nonce,observer_key_id,observer_id,observer_host,observer_session_id,native_pid,
    native_process_start_ticks,native_root_hwnd,native_session_id,action_plan_digest,
    desired_topology_digest,exclusion_attestation_digest,source_roster_count,source_roster_digest,
    captured_at,replay_id,assembly_sha256,addon_sha256,addon_mvid,source_sha256,
    activation_receipt_digest,capture_payload,signature
  ) VALUES (
    p_capture->>'replay_id',i.intent_id,i.execution_claim_id,c.observation_id,g.grant_id,l.lease_id,
    (p_capture->>'lease_generation')::bigint,p_capture->>'nonce',k.key_id,k.observer_id,k.observer_host,
    k.observer_session_id,(p_capture->>'native_pid')::integer,(p_capture->>'native_process_start_ticks')::bigint,
    (p_capture->>'native_root_hwnd')::bigint,(p_capture->>'native_session_id')::integer,
    p_capture->>'action_plan_digest',p_capture->>'desired_topology_digest',p_capture->>'exclusion_attestation_digest',
    (p_capture->>'expected_source_count')::integer,p_capture->>'source_roster_digest',captured,
    p_capture->>'replay_id',p_capture->>'apex_assembly_sha256',p_capture->>'observer_addon_sha256',
    p_capture->>'observer_addon_mvid',p_capture->>'observer_source_sha256',
    p_capture->>'activation_receipt_digest',p_capture,p_signature
  ) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  -- Attempt context is derived only from the authenticated native capture and
  -- the locked durable claim. No caller can supply the context row directly.
  INSERT INTO public.production_capability_copier_attempt_context_v2(
    intent_id,execution_claim_id,pre_action_observation_id,grant_id,lease_id,
    lease_generation,nonce,action_plan_digest,desired_topology_digest,
    exclusion_attestation_digest,native_pid,native_process_start_ticks,
    native_root_hwnd,native_session_id,source_roster_count,source_roster_digest,
    observer_addon_sha256,observer_addon_mvid,observer_source_sha256,activation_receipt_digest,
    prepared_at,recorded_at
  ) VALUES (
    i.intent_id,i.execution_claim_id,c.observation_id,g.grant_id,l.lease_id,
    (p_capture->>'lease_generation')::bigint,p_capture->>'nonce',
    p_capture->>'action_plan_digest',p_capture->>'desired_topology_digest',
    p_capture->>'exclusion_attestation_digest',(p_capture->>'native_pid')::integer,
    (p_capture->>'native_process_start_ticks')::bigint,(p_capture->>'native_root_hwnd')::bigint,
    (p_capture->>'native_session_id')::integer,(p_capture->>'expected_source_count')::integer,
    p_capture->>'source_roster_digest',p_capture->>'observer_addon_sha256',
    p_capture->>'observer_addon_mvid',p_capture->>'observer_source_sha256',
    p_capture->>'activation_receipt_digest',captured,clock_timestamp()
  );
  RETURN FOUND;
END $$;

REVOKE ALL ON TABLE public.production_capability_copier_native_observer_keys_v1,
  public.production_capability_copier_native_captures_v1
  FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;
REVOKE ALL ON FUNCTION public.production_capability_copier_native_capture_append_only(),
  public.production_capability_record_copier_native_capture_v1(jsonb,text)
  FROM PUBLIC, ralph, ralph_production_executor;
GRANT EXECUTE ON FUNCTION public.production_capability_record_copier_native_capture_v1(jsonb,text)
  TO ralph_production_capability;

COMMIT;
