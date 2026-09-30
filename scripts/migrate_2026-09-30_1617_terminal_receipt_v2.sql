-- #1617: persist one authenticated, exact-scope terminal copier receipt in the
-- same transaction as its capability terminal receipt. This migration adds
-- no keys, grants, login members, or runtime activation.
--
-- Apply after 2026-09-29_1617_exact_copier_repair_scope and
-- 2026-09-30_1617_observation_key_execution_lock.
\set ON_ERROR_STOP on
\if :{?expected_database}
SELECT current_database() = :'expected_database' AS terminal_database_matches \gset terminal_probe_
\if :terminal_probe_terminal_database_matches
\else
\echo 'wrong database for copier terminal receipt migration'
DO $$ BEGIN RAISE EXCEPTION 'wrong database for copier terminal receipt migration'; END $$;
\endif
\else
\echo 'expected_database is mandatory for copier terminal receipt migration'
DO $$ BEGIN RAISE EXCEPTION 'expected_database is mandatory for copier terminal receipt migration'; END $$;
\endif

DO $$
BEGIN
  IF current_user <> (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database())
     OR session_user <> current_user THEN
    RAISE EXCEPTION 'copier terminal receipt migration requires the database owner session';
  END IF;
END $$;

BEGIN;

-- The current revalidation guard previously held the intent row FOR SHARE.
-- A terminal receipt updates that exact row while retaining the same ordered
-- guard set; acquire it FOR UPDATE up front to avoid a SHARE-to-UPDATE upgrade
-- deadlock when same-claim callers race. This migration changes only that lock
-- mode and preserves the installed function owner and ACL.
CREATE OR REPLACE FUNCTION public.production_capability_revalidate_copier_execution(
  p_durable_intent_id uuid, p_execution_claim_id uuid, p_owner_id text,
  p_observation_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  g public.production_capability_grants%ROWTYPE;
  l public.production_capability_leases%ROWTYPE;
  i public.production_capability_intents%ROWTYPE;
  o public.production_capability_copier_observations%ROWTYPE;
  c public.production_capability_copier_observation_claims%ROWTYPE;
  key_active boolean;
  key_observer_id text;
  key_observer_host text;
  key_observer_session_id text;
  key_observation_source text;
  killed boolean;
  now_at timestamptz;
BEGIN
  IF NOT (session_user = current_user
          OR pg_has_role(session_user, 'ralph_production_capability', 'member'))
     OR p_durable_intent_id IS NULL OR p_execution_claim_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_observation_id IS NULL THEN RETURN false; END IF;
  SELECT is_active INTO killed FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR killed IS DISTINCT FROM false THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_durable_intent_id;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = i.grant_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR g.grant_state IS DISTINCT FROM 'active'
     OR g.expires_at IS NULL OR g.expires_at <= now_at
     OR g.incident_id IS DISTINCT FROM i.incident_id OR g.owner_id IS DISTINCT FROM p_owner_id
     OR g.operation IS DISTINCT FROM 'copier_repair' OR g.scope_digest IS DISTINCT FROM i.scope_digest
     OR public.production_capability_scope_matches_operation(g.operation, g.scope) IS NOT TRUE
     OR g.source_intent_id IS DISTINCT FROM i.source_intent_id THEN RETURN false; END IF;
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = i.lease_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR l.grant_id IS DISTINCT FROM g.grant_id OR l.incident_id IS DISTINCT FROM g.incident_id
     OR l.owner_id IS DISTINCT FROM p_owner_id OR l.lease_state IS DISTINCT FROM 'active'
     OR l.expires_at IS NULL OR l.expires_at <= now_at THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_durable_intent_id FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  IF i.grant_id IS DISTINCT FROM g.grant_id OR i.lease_id IS DISTINCT FROM l.lease_id
     OR i.incident_id IS DISTINCT FROM g.incident_id OR i.owner_id IS DISTINCT FROM p_owner_id
     OR i.scope_digest IS DISTINCT FROM g.scope_digest OR i.source_intent_id IS DISTINCT FROM g.source_intent_id
     OR i.scope->>'copier_id' IS NULL
     OR i.execution_state IS DISTINCT FROM 'claimed' OR i.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR i.execution_claim_owner IS DISTINCT FROM p_owner_id OR i.operation IS DISTINCT FROM 'copier_repair'
     OR EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id = i.intent_id)
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = i.intent_id)
     OR COALESCE(public.production_capability_risk_is_current(
          i.risk_attestation_id, g.incident_id, g.grant_id, l.lease_id,
          p_owner_id, g.scope_digest, i.source_intent_id, g.operation, g.scope), false) IS NOT TRUE
     THEN RETURN false; END IF;
  SELECT * INTO c FROM public.production_capability_copier_observation_claims
   WHERE observation_id = p_observation_id FOR SHARE;
  IF NOT FOUND OR c.durable_intent_id IS DISTINCT FROM i.intent_id
     OR c.execution_claim_id IS DISTINCT FROM p_execution_claim_id OR c.owner_id IS DISTINCT FROM p_owner_id
     OR c.copier_id IS DISTINCT FROM i.scope->>'copier_id' THEN RETURN false; END IF;
  SELECT * INTO o FROM public.production_capability_copier_observations
   WHERE observation_id = p_observation_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR o.durable_intent_id IS DISTINCT FROM i.intent_id
     OR o.copier_id IS DISTINCT FROM i.scope->>'copier_id'
     OR o.observation_source IS DISTINCT FROM 'windows_uia'
     OR o.observed_at IS NULL OR o.observed_at > now_at OR o.observed_at < now_at - interval '10 seconds'
     THEN RETURN false; END IF;
  SELECT k.active, k.observer_id, k.observer_host, k.observer_session_id, k.observation_source
    INTO key_active, key_observer_id, key_observer_host, key_observer_session_id, key_observation_source
    FROM public.production_capability_copier_observer_keys k
   WHERE k.key_id = o.observer_key_id FOR SHARE;
  IF NOT FOUND OR key_active IS DISTINCT FROM true
     OR key_observer_id IS DISTINCT FROM o.observer_id OR key_observer_host IS DISTINCT FROM o.observer_host
     OR key_observer_session_id IS DISTINCT FROM o.observer_session_id
     OR key_observation_source IS DISTINCT FROM o.observation_source THEN RETURN false; END IF;
  now_at := clock_timestamp();
  IF g.expires_at IS NULL OR g.expires_at <= now_at OR l.expires_at IS NULL OR l.expires_at <= now_at
     OR o.observed_at IS NULL OR o.observed_at > now_at OR o.observed_at < now_at - interval '10 seconds'
     OR COALESCE(public.production_capability_risk_is_current(
          i.risk_attestation_id, g.incident_id, g.grant_id, l.lease_id,
          p_owner_id, g.scope_digest, i.source_intent_id, g.operation, g.scope), false) IS NOT TRUE
     THEN RETURN false; END IF;
  RETURN true;
END $$;

-- Render only JSON values accepted by the closed v2 schema. This recursive
-- canonicalizer emits compact UTF-8-compatible JSON with lexicographically
-- sorted object keys, matching canonical_post_action_payload in Python.
CREATE OR REPLACE FUNCTION public.production_capability_canonical_json_v2(p_value jsonb)
RETURNS text LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog AS $$
DECLARE result text;
BEGIN
  CASE jsonb_typeof(p_value)
    WHEN 'object' THEN
      SELECT '{' || COALESCE(string_agg(to_jsonb(entry.key)::text || ':' ||
        public.production_capability_canonical_json_v2(entry.value), ',' ORDER BY entry.key COLLATE "C"), '') || '}'
        INTO result FROM jsonb_each(p_value) AS entry;
      RETURN result;
    WHEN 'array' THEN
      SELECT '[' || COALESCE(string_agg(public.production_capability_canonical_json_v2(entry.value), ','
        ORDER BY entry.ordinality), '') || ']'
        INTO result FROM jsonb_array_elements(p_value) WITH ORDINALITY AS entry(value, ordinality);
      RETURN result;
    WHEN 'string' THEN RETURN p_value::text;
    WHEN 'number' THEN RETURN p_value::text;
    WHEN 'boolean' THEN RETURN p_value::text;
    WHEN 'null' THEN RETURN 'null';
    ELSE RAISE EXCEPTION 'unsupported canonical JSON value';
  END CASE;
END $$;

CREATE TABLE IF NOT EXISTS public.production_capability_copier_terminal_receipts (
  intent_id uuid PRIMARY KEY,
  execution_claim_id uuid NOT NULL UNIQUE,
  observer_id text NOT NULL,
  replay_id text NOT NULL,
  receipt_kind text NOT NULL CHECK (receipt_kind IN ('complete','unknown')),
  receipt_payload jsonb NOT NULL CHECK (jsonb_typeof(receipt_payload) = 'object'),
  observer_signature text NOT NULL CHECK (observer_signature ~ '^[0-9a-f]{64}$'),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (observer_id, replay_id)
);

-- These owner-only append-only rows are the independent pre-dispatch context
-- and authenticated executor result that bind terminal payloads to the actual
-- permit. No capability/runtime INSERT API is granted in this preparation.
CREATE TABLE IF NOT EXISTS public.production_capability_copier_attempt_context_v2 (
  intent_id uuid PRIMARY KEY,
  execution_claim_id uuid NOT NULL UNIQUE,
  pre_action_observation_id text NOT NULL,
  grant_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  lease_generation bigint NOT NULL CHECK (lease_generation BETWEEN 1 AND 999999999),
  nonce text NOT NULL CHECK (nonce ~ '^[0-9a-f]{32}$'),
  action_plan_digest text NOT NULL CHECK (action_plan_digest ~ '^[0-9a-f]{64}$'),
  desired_topology_digest text NOT NULL CHECK (desired_topology_digest ~ '^[0-9a-f]{64}$'),
  exclusion_attestation_digest text NOT NULL CHECK (exclusion_attestation_digest ~ '^[0-9a-f]{64}$'),
  native_pid integer NOT NULL CHECK (native_pid > 0),
  native_process_start_ticks bigint NOT NULL CHECK (native_process_start_ticks > 0),
  native_root_hwnd bigint NOT NULL CHECK (native_root_hwnd > 0),
  native_session_id integer NOT NULL CHECK (native_session_id > 0),
  source_roster_count integer NOT NULL CHECK (source_roster_count BETWEEN 1 AND 1024),
  source_roster_digest text NOT NULL CHECK (source_roster_digest ~ '^[0-9a-f]{64}$'),
  prepared_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS public.production_capability_copier_executor_completions_v2 (
  intent_id uuid PRIMARY KEY,
  execution_claim_id uuid NOT NULL UNIQUE,
  action_receipt_sha256 text NOT NULL CHECK (action_receipt_sha256 ~ '^[0-9a-f]{64}$'),
  action_completed_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS public.production_capability_copier_dispatch_drains_v2 (
  intent_id uuid PRIMARY KEY,
  execution_claim_id uuid NOT NULL UNIQUE,
  latest_dispatch_permit_at timestamptz NOT NULL,
  confirmed_drained_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
DO $$
DECLARE t text;
DECLARE trigger_base text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'production_capability_copier_attempt_context_v2',
    'production_capability_copier_executor_completions_v2',
    'production_capability_copier_dispatch_drains_v2'
  ] LOOP
    trigger_base := CASE t
      WHEN 'production_capability_copier_attempt_context_v2' THEN 'cap1617_attempt'
      WHEN 'production_capability_copier_executor_completions_v2' THEN 'cap1617_executor'
      ELSE 'cap1617_drain' END;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname=trigger_base || '_mut'
                   AND tgrelid=('public.' || t)::regclass) THEN
      EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.production_capability_copier_append_only()',trigger_base || '_mut',t);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname=trigger_base || '_trunc'
                   AND tgrelid=('public.' || t)::regclass) THEN
      EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON public.%I FOR EACH STATEMENT EXECUTE FUNCTION public.production_capability_copier_append_only()',trigger_base || '_trunc',t);
    END IF;
  END LOOP;
END $$;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='production_capability_copier_terminal_receipts_no_mutation'
                 AND tgrelid='public.production_capability_copier_terminal_receipts'::regclass) THEN
    CREATE TRIGGER production_capability_copier_terminal_receipts_no_mutation
      BEFORE UPDATE OR DELETE ON public.production_capability_copier_terminal_receipts
      FOR EACH ROW EXECUTE FUNCTION public.production_capability_copier_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='production_capability_copier_terminal_receipts_no_truncate'
                 AND tgrelid='public.production_capability_copier_terminal_receipts'::regclass) THEN
    CREATE TRIGGER production_capability_copier_terminal_receipts_no_truncate
      BEFORE TRUNCATE ON public.production_capability_copier_terminal_receipts
      FOR EACH STATEMENT EXECUTE FUNCTION public.production_capability_copier_append_only();
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_record_copier_terminal_receipt_v2(
  p_receipt jsonb, p_signature text, p_expected_action_receipt_sha256 text,
  p_expected_action_completed_at timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  expected_keys text[];
  kind text;
  v_intent_id uuid;
  v_claim_id uuid;
  grant_row public.production_capability_grants%ROWTYPE;
  lease_row public.production_capability_leases%ROWTYPE;
  intent_row public.production_capability_intents%ROWTYPE;
  observation_claim public.production_capability_copier_observation_claims%ROWTYPE;
  observation_row public.production_capability_copier_observations%ROWTYPE;
  key_row public.production_capability_copier_observer_keys%ROWTYPE;
  attempt_context public.production_capability_copier_attempt_context_v2%ROWTYPE;
  executor_completion public.production_capability_copier_executor_completions_v2%ROWTYPE;
  dispatch_drain public.production_capability_copier_dispatch_drains_v2%ROWTYPE;
  kill_active boolean;
  now_at timestamptz;
  action_at timestamptz;
  capture_started_at timestamptz;
  capture_completed_at timestamptz;
  attempt_at timestamptz;
  observed_at timestamptz;
  other_count integer;
  source_count integer;
  members jsonb;
  expected_source_digest text;
  expected_topology_digest text;
  canonical_payload text;
  receipt_id text;
  detail_code text;
  success_observation jsonb;
  signature_matches boolean;
BEGIN
  IF NOT (session_user = current_user
          OR pg_has_role(session_user, 'ralph_production_capability', 'member'))
     OR p_receipt IS NULL OR jsonb_typeof(p_receipt) IS DISTINCT FROM 'object'
     OR p_signature IS NULL OR p_signature !~ '^[0-9a-f]{64}$'
     OR pg_column_size(p_receipt) > 1048576 THEN RETURN false; END IF;
  kind := p_receipt->>'kind';
  IF kind IS NULL OR p_receipt->>'protocol_version' IS DISTINCT FROM 'copier-observer-post-action-v2'
     OR p_receipt->>'phase' IS DISTINCT FROM 'post_action'
     OR p_receipt->>'copier_id' IS DISTINCT FROM 'test-only:1617:SimRalph-test:ES:SimRalph-147'
     OR kind NOT IN ('complete','unknown') THEN RETURN false; END IF;
  IF kind = 'complete' THEN
    expected_keys := ARRAY[
      'action_completed_at','action_plan_digest','action_receipt_sha256','attempt_claimed_at',
      'capture_completed_at','capture_started_at','captured_after_completion','complete','copier_id',
      'desired_topology_digest','durable_intent_id','exclusion_attestation_digest','execution_claim_id',
      'grant_id','kind','lease_generation','lease_id','native_pid','native_process_start_ticks',
      'native_root_hwnd','native_session_id','nonce','observer_host','observer_id','observer_key_id',
      'observer_session_id','other_followers','phase','post_topology_digest','pre_action_observation_id',
      'protocol_version','replay_id','source_roster_count','source_roster_digest','target'
    ];
  ELSE
    expected_keys := ARRAY[
      'action_plan_digest','action_receipt_sha256','attempt_claimed_at','complete','copier_id',
      'desired_topology_digest','durable_intent_id','exclusion_attestation_digest','execution_claim_id',
      'grant_id','kind','lease_generation','lease_id','native_pid','native_process_start_ticks',
      'native_root_hwnd','native_session_id','nonce','observer_host','observer_id','observer_key_id',
      'observer_session_id','observed_at','phase','pre_action_observation_id','protocol_version',
      'reason','replay_id'
    ];
  END IF;
  IF (SELECT count(*) FROM jsonb_object_keys(p_receipt)) <> cardinality(expected_keys)
     OR p_receipt - expected_keys <> '{}'::jsonb THEN RETURN false; END IF;
  IF p_receipt->>'durable_intent_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_receipt->>'execution_claim_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_receipt->>'grant_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_receipt->>'lease_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
     OR p_receipt->>'nonce' !~ '^[0-9a-f]{32}$'
     OR p_receipt->>'action_plan_digest' !~ '^[0-9a-f]{64}$'
     OR p_receipt->>'desired_topology_digest' !~ '^[0-9a-f]{64}$'
     OR p_receipt->>'exclusion_attestation_digest' !~ '^[0-9a-f]{64}$'
     OR p_receipt->>'observer_key_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_receipt->>'observer_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_receipt->>'observer_host' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_receipt->>'observer_session_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_receipt->>'pre_action_observation_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_receipt->>'replay_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR jsonb_typeof(p_receipt->'lease_generation') IS DISTINCT FROM 'number'
     OR p_receipt->>'lease_generation' !~ '^[1-9][0-9]{0,8}$'
     OR jsonb_typeof(p_receipt->'native_pid') IS DISTINCT FROM 'number'
     OR p_receipt->>'native_pid' !~ '^[1-9][0-9]{0,8}$'
     OR jsonb_typeof(p_receipt->'native_process_start_ticks') IS DISTINCT FROM 'number'
     OR p_receipt->>'native_process_start_ticks' !~ '^[1-9][0-9]{0,18}$'
     OR jsonb_typeof(p_receipt->'native_root_hwnd') IS DISTINCT FROM 'number'
     OR p_receipt->>'native_root_hwnd' !~ '^[1-9][0-9]{0,18}$'
     OR jsonb_typeof(p_receipt->'native_session_id') IS DISTINCT FROM 'number'
     OR p_receipt->>'native_session_id' !~ '^[1-9][0-9]{0,8}$'
     OR jsonb_typeof(p_receipt->'action_plan_digest') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'desired_topology_digest') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'exclusion_attestation_digest') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'durable_intent_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'execution_claim_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'grant_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'lease_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'nonce') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'observer_key_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'observer_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'observer_host') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'observer_session_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'pre_action_observation_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'replay_id') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'attempt_claimed_at') IS DISTINCT FROM 'string'
     OR jsonb_typeof(p_receipt->'action_receipt_sha256') NOT IN ('string','null')
     OR (kind = 'complete' AND (jsonb_typeof(p_receipt->'action_completed_at') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'capture_started_at') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'capture_completed_at') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'complete') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(p_receipt->'captured_after_completion') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(p_receipt->'target') IS DISTINCT FROM 'object'))
     OR (kind = 'unknown' AND (jsonb_typeof(p_receipt->'observed_at') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'reason') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'complete') IS DISTINCT FROM 'boolean')) THEN RETURN false; END IF;
  BEGIN
    v_intent_id := (p_receipt->>'durable_intent_id')::uuid;
    v_claim_id := (p_receipt->>'execution_claim_id')::uuid;
    attempt_at := (p_receipt->>'attempt_claimed_at')::timestamptz;
    IF kind = 'complete' THEN
      action_at := (p_receipt->>'action_completed_at')::timestamptz;
      capture_started_at := (p_receipt->>'capture_started_at')::timestamptz;
      capture_completed_at := (p_receipt->>'capture_completed_at')::timestamptz;
    ELSE
      observed_at := (p_receipt->>'observed_at')::timestamptz;
    END IF;
  EXCEPTION WHEN OTHERS THEN RETURN false;
  END;
  IF attempt_at IS NULL OR to_char(attempt_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
       IS DISTINCT FROM p_receipt->>'attempt_claimed_at' THEN RETURN false; END IF;
  IF kind = 'complete' AND (
       to_char(action_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"') IS DISTINCT FROM p_receipt->>'action_completed_at'
       OR to_char(capture_started_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"') IS DISTINCT FROM p_receipt->>'capture_started_at'
       OR to_char(capture_completed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"') IS DISTINCT FROM p_receipt->>'capture_completed_at'
     ) THEN RETURN false; END IF;
  IF kind = 'unknown' AND to_char(observed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
       IS DISTINCT FROM p_receipt->>'observed_at' THEN RETURN false; END IF;

  -- Stable row-lock order: kill switch, grant, lease, exact intent, observation
  -- claim, observation, observer key. SUCCESS requires current authority; the
  -- drain-bound UNKNOWN branch may terminalize a stale claim but cannot
  -- authorize or assert a copier state.
  SELECT is_active INTO kill_active FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  SELECT * INTO intent_row FROM public.production_capability_intents WHERE intent_id = v_intent_id;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO grant_row FROM public.production_capability_grants WHERE grant_id = intent_row.grant_id FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO lease_row FROM public.production_capability_leases WHERE lease_id = intent_row.lease_id FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO intent_row FROM public.production_capability_intents WHERE intent_id = v_intent_id FOR UPDATE;
  IF NOT FOUND OR intent_row.execution_state IS DISTINCT FROM 'claimed'
     OR intent_row.execution_claim_id IS DISTINCT FROM v_claim_id
     OR intent_row.execution_claim_owner IS NULL
     OR intent_row.execution_claimed_at IS DISTINCT FROM attempt_at
     OR intent_row.owner_id IS DISTINCT FROM intent_row.execution_claim_owner
     OR intent_row.operation IS DISTINCT FROM 'copier_repair'
     OR intent_row.scope->>'copier_id' IS DISTINCT FROM p_receipt->>'copier_id'
     OR grant_row.grant_id IS DISTINCT FROM (p_receipt->>'grant_id')::uuid
     OR lease_row.lease_id IS DISTINCT FROM (p_receipt->>'lease_id')::uuid
     OR intent_row.grant_id IS DISTINCT FROM grant_row.grant_id
     OR intent_row.lease_id IS DISTINCT FROM lease_row.lease_id
     OR intent_row.scope_digest IS DISTINCT FROM grant_row.scope_digest
     OR grant_row.operation IS DISTINCT FROM 'copier_repair'
     OR lease_row.grant_id IS DISTINCT FROM grant_row.grant_id
     OR lease_row.incident_id IS DISTINCT FROM grant_row.incident_id
     OR lease_row.owner_id IS DISTINCT FROM intent_row.owner_id
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = v_intent_id)
     OR EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id = v_intent_id)
     THEN RETURN false; END IF;
  IF kind = 'complete' AND (
       kill_active IS DISTINCT FROM false
       OR grant_row.grant_state IS DISTINCT FROM 'active' OR grant_row.expires_at <= clock_timestamp()
       OR lease_row.lease_state IS DISTINCT FROM 'active' OR lease_row.expires_at <= clock_timestamp()
       OR grant_row.owner_id IS DISTINCT FROM intent_row.owner_id
       OR grant_row.scope_digest IS DISTINCT FROM intent_row.scope_digest
       OR public.production_capability_scope_matches_operation(grant_row.operation, grant_row.scope) IS NOT TRUE
       OR COALESCE(public.production_capability_risk_is_current(
            intent_row.risk_attestation_id, grant_row.incident_id, grant_row.grant_id, lease_row.lease_id,
            intent_row.owner_id, grant_row.scope_digest, intent_row.source_intent_id,
            grant_row.operation, grant_row.scope),false) IS NOT TRUE
     ) THEN RETURN false; END IF;
  IF NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox
                  WHERE intent_id = intent_row.intent_id) THEN RETURN false; END IF;
  SELECT * INTO observation_claim FROM public.production_capability_copier_observation_claims
   WHERE observation_id = p_receipt->>'pre_action_observation_id' FOR SHARE;
  IF NOT FOUND OR observation_claim.durable_intent_id IS DISTINCT FROM intent_row.intent_id
     OR observation_claim.execution_claim_id IS DISTINCT FROM v_claim_id
     OR observation_claim.owner_id IS DISTINCT FROM intent_row.owner_id
     OR observation_claim.copier_id IS DISTINCT FROM intent_row.scope->>'copier_id' THEN RETURN false; END IF;
  SELECT * INTO observation_row FROM public.production_capability_copier_observations
   WHERE observation_id = p_receipt->>'pre_action_observation_id' FOR SHARE;
  IF NOT FOUND OR observation_row.durable_intent_id IS DISTINCT FROM intent_row.intent_id
     OR observation_row.copier_id IS DISTINCT FROM intent_row.scope->>'copier_id'
     OR observation_row.observed_at > attempt_at
     OR observation_row.observed_at < attempt_at - interval '10 seconds'
     OR observation_row.desired_topology_digest IS DISTINCT FROM p_receipt->>'desired_topology_digest'
     OR observation_row.exclusion_attestation_digest IS DISTINCT FROM p_receipt->>'exclusion_attestation_digest'
     OR observation_row.repair_plan_digest IS DISTINCT FROM p_receipt->>'action_plan_digest' THEN RETURN false; END IF;
  SELECT * INTO key_row FROM public.production_capability_copier_observer_keys
   WHERE key_id = observation_row.observer_key_id FOR SHARE;
  IF NOT FOUND OR key_row.active IS DISTINCT FROM true
     OR key_row.observer_id IS DISTINCT FROM p_receipt->>'observer_id'
     OR key_row.observer_host IS DISTINCT FROM p_receipt->>'observer_host'
     OR key_row.observer_session_id IS DISTINCT FROM p_receipt->>'observer_session_id'
     OR observation_row.observer_key_id IS DISTINCT FROM p_receipt->>'observer_key_id'
     OR observation_row.observer_id IS DISTINCT FROM p_receipt->>'observer_id'
     OR observation_row.observer_host IS DISTINCT FROM p_receipt->>'observer_host'
     OR observation_row.observer_session_id IS DISTINCT FROM p_receipt->>'observer_session_id'
     THEN RETURN false; END IF;
  now_at := clock_timestamp();
  SELECT * INTO attempt_context FROM public.production_capability_copier_attempt_context_v2
   WHERE intent_id = v_intent_id FOR SHARE;
  IF NOT FOUND OR attempt_context.execution_claim_id IS DISTINCT FROM v_claim_id
     OR attempt_context.pre_action_observation_id IS DISTINCT FROM p_receipt->>'pre_action_observation_id'
     OR attempt_context.grant_id IS DISTINCT FROM grant_row.grant_id
     OR attempt_context.lease_id IS DISTINCT FROM lease_row.lease_id
     OR attempt_context.lease_generation IS DISTINCT FROM (p_receipt->>'lease_generation')::bigint
     OR attempt_context.nonce IS DISTINCT FROM p_receipt->>'nonce'
     OR attempt_context.action_plan_digest IS DISTINCT FROM p_receipt->>'action_plan_digest'
     OR attempt_context.desired_topology_digest IS DISTINCT FROM p_receipt->>'desired_topology_digest'
     OR attempt_context.exclusion_attestation_digest IS DISTINCT FROM p_receipt->>'exclusion_attestation_digest'
     OR attempt_context.native_pid IS DISTINCT FROM (p_receipt->>'native_pid')::integer
     OR attempt_context.native_process_start_ticks IS DISTINCT FROM (p_receipt->>'native_process_start_ticks')::bigint
     OR attempt_context.native_root_hwnd IS DISTINCT FROM (p_receipt->>'native_root_hwnd')::bigint
     OR attempt_context.native_session_id IS DISTINCT FROM (p_receipt->>'native_session_id')::integer
     OR attempt_context.prepared_at < attempt_at OR attempt_context.prepared_at > now_at
     OR attempt_context.recorded_at < attempt_at OR attempt_context.recorded_at > now_at
     THEN RETURN false; END IF;
  IF kind = 'complete' THEN
    SELECT * INTO executor_completion FROM public.production_capability_copier_executor_completions_v2
     WHERE intent_id = v_intent_id FOR SHARE;
    IF NOT FOUND OR executor_completion.execution_claim_id IS DISTINCT FROM v_claim_id
       OR executor_completion.action_receipt_sha256 IS DISTINCT FROM p_expected_action_receipt_sha256
       OR executor_completion.action_completed_at IS DISTINCT FROM p_expected_action_completed_at
       OR executor_completion.recorded_at < executor_completion.action_completed_at
       OR executor_completion.recorded_at > now_at
       OR attempt_context.prepared_at > action_at
       OR attempt_context.recorded_at > action_at
       OR attempt_context.source_roster_count IS DISTINCT FROM (p_receipt->>'source_roster_count')::integer
       OR attempt_context.source_roster_digest IS DISTINCT FROM p_receipt->>'source_roster_digest'
       THEN RETURN false; END IF;
  ELSE
    SELECT * INTO dispatch_drain FROM public.production_capability_copier_dispatch_drains_v2
     WHERE intent_id = v_intent_id FOR SHARE;
    IF NOT FOUND OR dispatch_drain.execution_claim_id IS DISTINCT FROM v_claim_id
       OR attempt_context.prepared_at > dispatch_drain.latest_dispatch_permit_at
       OR attempt_context.recorded_at > dispatch_drain.latest_dispatch_permit_at
       OR dispatch_drain.latest_dispatch_permit_at < attempt_at
       OR dispatch_drain.latest_dispatch_permit_at > attempt_at + interval '30 seconds'
       OR dispatch_drain.confirmed_drained_at < greatest(
            attempt_at + interval '30 seconds', dispatch_drain.latest_dispatch_permit_at)
       OR dispatch_drain.confirmed_drained_at > now_at
       THEN RETURN false; END IF;
  END IF;
  now_at := clock_timestamp();
  IF kind = 'complete' AND (
       kill_active IS DISTINCT FROM false
       OR grant_row.grant_state IS DISTINCT FROM 'active' OR grant_row.expires_at IS NULL OR grant_row.expires_at <= now_at
       OR lease_row.lease_state IS DISTINCT FROM 'active' OR lease_row.expires_at IS NULL OR lease_row.expires_at <= now_at
       OR COALESCE(public.production_capability_risk_is_current(
            intent_row.risk_attestation_id, grant_row.incident_id, grant_row.grant_id, lease_row.lease_id,
            intent_row.owner_id, grant_row.scope_digest, intent_row.source_intent_id,
            grant_row.operation, grant_row.scope),false) IS NOT TRUE
     ) THEN RETURN false; END IF;
  IF kind = 'complete' THEN
    IF p_receipt->>'complete' IS DISTINCT FROM 'true'
       OR p_receipt->>'captured_after_completion' IS DISTINCT FROM 'true'
       OR p_expected_action_receipt_sha256 IS NULL
       OR p_expected_action_receipt_sha256 !~ '^[0-9a-f]{64}$'
       OR p_expected_action_completed_at IS NULL
       OR p_receipt->>'action_receipt_sha256' IS DISTINCT FROM p_expected_action_receipt_sha256
       OR action_at IS DISTINCT FROM p_expected_action_completed_at
       OR action_at < attempt_at OR capture_started_at < action_at
       OR capture_completed_at < capture_started_at
       OR capture_completed_at > now_at
       OR capture_completed_at > attempt_at + interval '30 seconds'
       OR now_at >= attempt_at + interval '30 seconds'
       OR capture_completed_at < now_at - interval '60 seconds'
       OR jsonb_typeof(p_receipt->'target') IS DISTINCT FROM 'object'
       OR (SELECT count(*) FROM jsonb_object_keys(p_receipt->'target')) <> 6
       OR (p_receipt->'target') - ARRAY['master','instrument','follower','ratio','cross_state','state'] <> '{}'::jsonb
       OR jsonb_typeof(p_receipt->'target'->'master') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'target'->'instrument') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'target'->'follower') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'target'->'ratio') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'target'->'cross_state') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_receipt->'target'->'state') IS DISTINCT FROM 'string'
       OR p_receipt->'target'->>'master' IS DISTINCT FROM 'SimRalph-Test'
       OR p_receipt->'target'->>'instrument' IS DISTINCT FROM 'ES 12-26'
       OR p_receipt->'target'->>'follower' IS DISTINCT FROM 'SimRalph-147'
       OR p_receipt->'target'->>'ratio' IS DISTINCT FROM '1'
       OR p_receipt->'target'->>'cross_state' IS DISTINCT FROM 'OFF'
       OR p_receipt->'target'->>'state' IS DISTINCT FROM 'ON'
       OR jsonb_typeof(p_receipt->'other_followers') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_receipt->'other_followers') > 1023
       OR jsonb_typeof(p_receipt->'source_roster_count') IS DISTINCT FROM 'number'
       OR p_receipt->>'source_roster_count' !~ '^[1-9][0-9]{0,3}$'
       OR jsonb_typeof(p_receipt->'source_roster_digest') IS DISTINCT FROM 'string'
       OR p_receipt->>'source_roster_digest' !~ '^[0-9a-f]{64}$'
       OR jsonb_typeof(p_receipt->'post_topology_digest') IS DISTINCT FROM 'string'
       OR p_receipt->>'post_topology_digest' !~ '^[0-9a-f]{64}$'
       THEN RETURN false; END IF;
    SELECT count(*)::integer INTO other_count FROM jsonb_array_elements(p_receipt->'other_followers') AS rows(row_value);
    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements(p_receipt->'other_followers') AS rows(row_value)
       WHERE jsonb_typeof(row_value) IS DISTINCT FROM 'object'
          OR (SELECT count(*) FROM jsonb_object_keys(row_value)) <> 2
          OR (row_value) - ARRAY['identity_hmac','state'] <> '{}'::jsonb
          OR jsonb_typeof(row_value->'identity_hmac') IS DISTINCT FROM 'string'
          OR jsonb_typeof(row_value->'state') IS DISTINCT FROM 'string'
          OR row_value->>'identity_hmac' !~ '^[0-9a-f]{64}$'
          OR row_value->>'state' IS DISTINCT FROM 'OFF'
    ) OR EXISTS (
      SELECT 1 FROM (
        SELECT row_value->>'identity_hmac' AS identity_hmac,
               lag(row_value->>'identity_hmac') OVER (ORDER BY ordinality) AS previous
          FROM jsonb_array_elements(p_receipt->'other_followers') WITH ORDINALITY AS rows(row_value,ordinality)
      ) ordered WHERE identity_hmac <= previous
    ) THEN RETURN false; END IF;
    source_count := other_count + 1;
    IF (p_receipt->>'source_roster_count')::integer <> source_count THEN RETURN false; END IF;
    SELECT jsonb_agg(roster.member ORDER BY roster.kind COLLATE "C", roster.identity COLLATE "C") INTO members FROM (
      SELECT 'other'::text AS kind, value->>'identity_hmac' AS identity,
             jsonb_build_object('kind','other','identity',value->>'identity_hmac') AS member
        FROM jsonb_array_elements(p_receipt->'other_followers') AS rows(value)
      UNION ALL SELECT 'target','SimRalph-147',jsonb_build_object('kind','target','identity','SimRalph-147')
    ) roster;
    expected_source_digest := encode(public.production_capability_crypto_digest(convert_to(
      public.production_capability_canonical_json_v2(jsonb_build_object(
        'version','copier-observer-post-action-v2','members',members)), 'UTF8')), 'hex');
    expected_topology_digest := encode(public.production_capability_crypto_digest(convert_to(
      public.production_capability_canonical_json_v2(jsonb_build_object(
        'version','copier-observer-post-action-v2','master','SimRalph-Test','instrument','ES 12-26',
        'target',jsonb_build_object('follower','SimRalph-147','ratio','1','cross_state','OFF','state','ON'),
        'other_followers',p_receipt->'other_followers')), 'UTF8')), 'hex');
    IF expected_source_digest IS DISTINCT FROM p_receipt->>'source_roster_digest'
       OR expected_topology_digest IS DISTINCT FROM p_receipt->>'post_topology_digest'
       OR kind <> 'complete' THEN RETURN false; END IF;
  ELSE
    IF p_receipt->>'complete' IS DISTINCT FROM 'false'
       OR p_receipt->>'reason' NOT IN ('dispatch_outcome_unknown','post_action_capture_unavailable','post_action_state_mismatch')
       OR observed_at IS NULL OR observed_at > now_at
       OR observed_at < attempt_at + interval '30 seconds'
       OR observed_at < now_at - interval '60 seconds'
       OR observed_at < dispatch_drain.confirmed_drained_at
       OR dispatch_drain.recorded_at < dispatch_drain.confirmed_drained_at
       OR dispatch_drain.recorded_at > now_at
       OR p_expected_action_completed_at IS NOT NULL
       OR p_expected_action_receipt_sha256 IS DISTINCT FROM p_receipt->>'action_receipt_sha256'
       OR (p_receipt->>'action_receipt_sha256' IS NULL AND p_receipt->>'reason' <> 'dispatch_outcome_unknown')
       OR (p_receipt->>'action_receipt_sha256' IS NOT NULL AND p_receipt->>'action_receipt_sha256' !~ '^[0-9a-f]{64}$')
       THEN RETURN false; END IF;
  END IF;
  canonical_payload := public.production_capability_canonical_json_v2(p_receipt);
  IF octet_length(canonical_payload) > 1048576 THEN RETURN false; END IF;
  SELECT encode(public.production_capability_crypto_hmac(convert_to(canonical_payload,'UTF8'),key_row.secret),'hex')
    = p_signature INTO signature_matches;
  IF signature_matches IS DISTINCT FROM true THEN RETURN false; END IF;

  receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(
    convert_to(concat_ws('|','ralph:production-capability:v1',intent_row.incident_id::text,
      intent_row.replay_key,CASE WHEN kind='complete' THEN 'success' ELSE 'unknown' END,
      CASE WHEN kind='complete' THEN '' ELSE 'reconciliation_copier_post_action_' || (p_receipt->>'reason') END,
      CASE WHEN kind='complete' THEN p_receipt->>'replay_id' ELSE NULL END),'UTF8')), 'hex');
  INSERT INTO public.production_capability_copier_terminal_receipts(
    intent_id,execution_claim_id,observer_id,replay_id,receipt_kind,receipt_payload,observer_signature
  ) VALUES (
    v_intent_id,v_claim_id,p_receipt->>'observer_id',p_receipt->>'replay_id',kind,p_receipt,p_signature
  ) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RAISE EXCEPTION 'copier terminal receipt append refused'; END IF;
  IF kind = 'complete' THEN
    success_observation := jsonb_build_object(
      'scope_digest',intent_row.scope_digest,'observed_scope',intent_row.scope,
      'observation_id',p_receipt->>'replay_id','observed_at',p_receipt->>'capture_completed_at',
      'flat_after_action',false,'postcondition','copier_repaired'
    );
    IF public.production_capability_record_receipt(
      receipt_id,v_intent_id,v_claim_id,intent_row.owner_id,'success',NULL,success_observation
    ) IS NOT TRUE THEN RAISE EXCEPTION 'copier successful receipt terminalization refused'; END IF;
  ELSE
    detail_code := 'reconciliation_copier_post_action_' || (p_receipt->>'reason');
    IF public.production_capability_record_receipt(
      receipt_id,v_intent_id,v_claim_id,intent_row.owner_id,'unknown',detail_code,NULL
    ) IS NOT TRUE THEN RAISE EXCEPTION 'copier unknown receipt terminalization refused'; END IF;
  END IF;
  RETURN true;
END $$;

REVOKE ALL ON TABLE public.production_capability_copier_terminal_receipts,
  public.production_capability_copier_attempt_context_v2,
  public.production_capability_copier_executor_completions_v2,
  public.production_capability_copier_dispatch_drains_v2
  FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;
REVOKE ALL ON FUNCTION public.production_capability_canonical_json_v2(jsonb),
  public.production_capability_record_copier_terminal_receipt_v2(jsonb,text,text,timestamptz)
  FROM PUBLIC, ralph, ralph_production_executor;
GRANT EXECUTE ON FUNCTION public.production_capability_record_copier_terminal_receipt_v2(jsonb,text,text,timestamptz)
  TO ralph_production_capability;

COMMIT;
