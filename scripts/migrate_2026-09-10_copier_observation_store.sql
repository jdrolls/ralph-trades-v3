-- #1617: durable, append-only observer binding for copier repair.
-- Apply after migrate_2026-09-04_1700_production_operation_capabilities.sql.
-- This stores validated digests and replay identity; it never stores UI text/XML
-- and it does not make an observation authoritative by itself.
\set ON_ERROR_STOP on
SET search_path TO public;
BEGIN;

CREATE TABLE IF NOT EXISTS public.production_capability_copier_observations (
  observation_id text PRIMARY KEY CHECK (observation_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  durable_intent_id uuid NOT NULL,
  copier_id text NOT NULL CHECK (copier_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  desired_topology_digest text NOT NULL CHECK (desired_topology_digest ~ '^[0-9a-f]{64}$'),
  exclusion_attestation_digest text NOT NULL CHECK (exclusion_attestation_digest ~ '^[0-9a-f]{64}$'),
  repair_plan_digest text NOT NULL CHECK (repair_plan_digest ~ '^[0-9a-f]{64}$'),
  observed_topology_digest text NOT NULL CHECK (observed_topology_digest ~ '^[0-9a-f]{64}$'),
  observation_source text NOT NULL CHECK (observation_source ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  observer_key_id text NOT NULL CHECK (observer_key_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_id text NOT NULL CHECK (observer_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_host text NOT NULL CHECK (observer_host ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_session_id text NOT NULL CHECK (observer_session_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_replay_key text NOT NULL CHECK (observer_replay_key ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{15,255}$'),
  observer_claim_id text NOT NULL CHECK (observer_claim_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_signature text NOT NULL CHECK (observer_signature ~ '^[0-9a-f]{64}$'),
  xml_sha256 text CHECK (xml_sha256 IS NULL OR xml_sha256 ~ '^[0-9a-f]{64}$'),
  observed_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (observer_id, observer_replay_key),
  UNIQUE (durable_intent_id)
);

-- Keys are provisioned by the migration owner out of band. The capability
-- runtime can verify a receipt but cannot add, replace, or read key material.
CREATE TABLE IF NOT EXISTS public.production_capability_copier_observer_keys (
  key_id text PRIMARY KEY CHECK (key_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_id text NOT NULL CHECK (observer_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_host text NOT NULL CHECK (observer_host ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_session_id text NOT NULL CHECK (observer_session_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  secret bytea NOT NULL CHECK (octet_length(secret) >= 32),
  active boolean NOT NULL DEFAULT true
);
ALTER TABLE public.production_capability_copier_observer_keys
  ADD COLUMN IF NOT EXISTS observation_source text NOT NULL DEFAULT 'windows_uia';
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.production_capability_copier_observer_keys'::regclass
      AND conname = 'production_capability_observer_source_allowed'
  ) THEN
    ALTER TABLE public.production_capability_copier_observer_keys
      ADD CONSTRAINT production_capability_observer_source_allowed
      CHECK (observation_source = 'windows_uia');
  END IF;
END $$;

-- A claim is a separate immutable fact. Recording an observation never marks a
-- capability intent executable; claim insertion requires the exact claimed
-- capability intent and execution claim in the guarded function below.
CREATE TABLE IF NOT EXISTS public.production_capability_copier_observation_claims (
  observation_id text PRIMARY KEY REFERENCES public.production_capability_copier_observations(observation_id),
  durable_intent_id uuid NOT NULL,
  execution_claim_id uuid NOT NULL UNIQUE,
  copier_id text NOT NULL CHECK (copier_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  claimed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION public.production_capability_copier_append_only() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN RAISE EXCEPTION 'copier observation records are append-only'; END $$;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'production_capability_copier_observations_no_mutation'
                 AND tgrelid = 'public.production_capability_copier_observations'::regclass) THEN
    CREATE TRIGGER production_capability_copier_observations_no_mutation
      BEFORE UPDATE OR DELETE ON public.production_capability_copier_observations
      FOR EACH ROW EXECUTE FUNCTION public.production_capability_copier_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'production_capability_copier_claims_no_mutation'
                 AND tgrelid = 'public.production_capability_copier_observation_claims'::regclass) THEN
    CREATE TRIGGER production_capability_copier_claims_no_mutation
      BEFORE UPDATE OR DELETE ON public.production_capability_copier_observation_claims
      FOR EACH ROW EXECUTE FUNCTION public.production_capability_copier_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'production_capability_copier_observations_no_truncate'
                 AND tgrelid = 'public.production_capability_copier_observations'::regclass) THEN
    CREATE TRIGGER production_capability_copier_observations_no_truncate
      BEFORE TRUNCATE ON public.production_capability_copier_observations
      FOR EACH STATEMENT EXECUTE FUNCTION public.production_capability_copier_append_only();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'production_capability_copier_claims_no_truncate'
                 AND tgrelid = 'public.production_capability_copier_observation_claims'::regclass) THEN
    CREATE TRIGGER production_capability_copier_claims_no_truncate
      BEFORE TRUNCATE ON public.production_capability_copier_observation_claims
      FOR EACH STATEMENT EXECUTE FUNCTION public.production_capability_copier_append_only();
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_record_copier_observation(
  p_observation_id text, p_durable_intent_id uuid, p_copier_id text,
  p_desired_topology_digest text, p_exclusion_attestation_digest text,
  p_repair_plan_digest text, p_observed_topology_digest text,
  p_observation_source text, p_observer_key_id text, p_observer_id text, p_observer_host text,
  p_observer_session_id text, p_observer_replay_key text,
  p_observer_claim_id text, p_observer_signature text, p_xml_sha256 text, p_observed_at timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF NOT (session_user = current_user
          OR pg_has_role(session_user, 'ralph_production_capability', 'member'))
     OR p_observation_id IS NULL OR p_observation_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_durable_intent_id IS NULL
     OR p_copier_id IS NULL OR p_copier_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_desired_topology_digest IS NULL OR p_desired_topology_digest !~ '^[0-9a-f]{64}$'
     OR p_exclusion_attestation_digest IS NULL OR p_exclusion_attestation_digest !~ '^[0-9a-f]{64}$'
     OR p_repair_plan_digest IS NULL OR p_repair_plan_digest !~ '^[0-9a-f]{64}$'
     OR p_observed_topology_digest IS NULL OR p_observed_topology_digest !~ '^[0-9a-f]{64}$'
     OR p_observation_source IS NULL OR p_observation_source <> 'windows_uia'
     OR p_observation_source !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_observer_key_id IS NULL OR p_observer_key_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_id IS NULL OR p_observer_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_host IS NULL OR p_observer_host !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_session_id IS NULL OR p_observer_session_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_replay_key IS NULL OR p_observer_replay_key !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{15,255}$'
     OR p_observer_claim_id IS NULL OR p_observer_claim_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_signature IS NULL OR p_observer_signature !~ '^[0-9a-f]{64}$'
     OR (p_xml_sha256 IS NOT NULL AND p_xml_sha256 !~ '^[0-9a-f]{64}$')
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp()
     OR p_observed_at < clock_timestamp() - interval '10 seconds' THEN RETURN false; END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.production_capability_copier_observer_keys k
    WHERE k.key_id = p_observer_key_id AND k.active
      AND k.observer_id = p_observer_id AND k.observer_host = p_observer_host
      AND k.observer_session_id = p_observer_session_id
      AND k.observation_source = p_observation_source
      AND encode(public.production_capability_crypto_hmac(
        format('{"claim_id":%s,"copier_id":%s,"desired_topology_digest":%s,"durable_intent_id":%s,"exclusion_attestation_digest":%s,"host":%s,"key_id":%s,"observation_id":%s,"observation_source":%s,"observed_at":%s,"observer_id":%s,"repair_plan_digest":%s,"replay_key":%s,"session_id":%s,"topology_digest":%s,"version":"copier-observer-receipt-v1","xml_sha256":%s}',
          to_jsonb(p_observer_claim_id)::text, to_jsonb(p_copier_id)::text,
          to_jsonb(p_desired_topology_digest)::text, to_jsonb(p_durable_intent_id::text)::text,
          to_jsonb(p_exclusion_attestation_digest)::text, to_jsonb(p_observer_host)::text,
          to_jsonb(p_observer_key_id)::text, to_jsonb(p_observation_id)::text,
          to_jsonb(p_observation_source)::text,
          to_jsonb(to_char(p_observed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00'))::text,
          to_jsonb(p_observer_id)::text, to_jsonb(p_repair_plan_digest)::text,
          to_jsonb(p_observer_replay_key)::text, to_jsonb(p_observer_session_id)::text,
          to_jsonb(p_observed_topology_digest)::text,
          COALESCE(to_jsonb(p_xml_sha256)::text, 'null')
        )::bytea, k.secret), 'hex') = p_observer_signature
  ) THEN RETURN false; END IF;
  INSERT INTO public.production_capability_copier_observations(
    observation_id, durable_intent_id, copier_id, desired_topology_digest,
    exclusion_attestation_digest, repair_plan_digest, observed_topology_digest,
    observation_source, observer_key_id, observer_id, observer_host, observer_session_id,
    observer_replay_key, observer_claim_id, observer_signature, xml_sha256, observed_at
  ) VALUES (
    p_observation_id, p_durable_intent_id, p_copier_id, p_desired_topology_digest,
    p_exclusion_attestation_digest, p_repair_plan_digest, p_observed_topology_digest,
    p_observation_source, p_observer_key_id, p_observer_id, p_observer_host, p_observer_session_id,
    p_observer_replay_key, p_observer_claim_id, p_observer_signature, p_xml_sha256, p_observed_at
  ) ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_claim_copier_observation(
  p_observation_id text, p_durable_intent_id uuid, p_execution_claim_id uuid,
  p_copier_id text, p_owner_id text,
  p_desired_topology_digest text, p_exclusion_attestation_digest text,
  p_repair_plan_digest text, p_observed_topology_digest text,
  p_observation_source text, p_observer_key_id text, p_observer_id text, p_observer_host text,
  p_observer_session_id text, p_observer_replay_key text,
  p_observer_claim_id text, p_observer_signature text, p_xml_sha256 text, p_observed_at timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE observation public.production_capability_copier_observations%ROWTYPE;
DECLARE intent public.production_capability_intents%ROWTYPE;
BEGIN
  IF NOT (session_user = current_user
          OR pg_has_role(session_user, 'ralph_production_capability', 'member'))
     OR p_observation_id IS NULL OR p_durable_intent_id IS NULL
     OR p_execution_claim_id IS NULL OR p_copier_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_desired_topology_digest IS NULL OR p_desired_topology_digest !~ '^[0-9a-f]{64}$'
     OR p_exclusion_attestation_digest IS NULL OR p_exclusion_attestation_digest !~ '^[0-9a-f]{64}$'
     OR p_repair_plan_digest IS NULL OR p_repair_plan_digest !~ '^[0-9a-f]{64}$'
     OR p_observed_topology_digest IS NULL OR p_observed_topology_digest !~ '^[0-9a-f]{64}$'
     OR p_observation_source IS NULL OR p_observation_source <> 'windows_uia'
     OR p_observation_source !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_observer_key_id IS NULL OR p_observer_key_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_id IS NULL OR p_observer_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_host IS NULL OR p_observer_host !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_session_id IS NULL OR p_observer_session_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_replay_key IS NULL OR p_observer_replay_key !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{15,255}$'
     OR p_observer_claim_id IS NULL OR p_observer_claim_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_signature IS NULL OR p_observer_signature !~ '^[0-9a-f]{64}$'
     OR (p_xml_sha256 IS NOT NULL AND p_xml_sha256 !~ '^[0-9a-f]{64}$')
     OR p_observed_at IS NULL THEN RETURN false; END IF;
  SELECT * INTO intent FROM public.production_capability_intents
   WHERE intent_id = p_durable_intent_id FOR SHARE;
  IF NOT FOUND OR intent.execution_state IS DISTINCT FROM 'claimed'
     OR intent.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR intent.operation IS DISTINCT FROM 'copier_repair' OR intent.scope->>'copier_id' IS DISTINCT FROM p_copier_id
     OR intent.execution_claim_owner IS DISTINCT FROM p_owner_id THEN RETURN false; END IF;
  SELECT * INTO observation FROM public.production_capability_copier_observations
   WHERE observation_id = p_observation_id FOR SHARE;
  IF NOT FOUND OR observation.durable_intent_id IS DISTINCT FROM p_durable_intent_id
     OR observation.copier_id IS DISTINCT FROM p_copier_id
     OR observation.desired_topology_digest IS DISTINCT FROM p_desired_topology_digest
     OR observation.exclusion_attestation_digest IS DISTINCT FROM p_exclusion_attestation_digest
     OR observation.repair_plan_digest IS DISTINCT FROM p_repair_plan_digest
     OR observation.observed_topology_digest IS DISTINCT FROM p_observed_topology_digest
     OR observation.observation_source IS DISTINCT FROM p_observation_source
     OR observation.observer_key_id IS DISTINCT FROM p_observer_key_id
     OR observation.observer_id IS DISTINCT FROM p_observer_id
     OR observation.observer_host IS DISTINCT FROM p_observer_host
     OR observation.observer_session_id IS DISTINCT FROM p_observer_session_id
     OR observation.observer_replay_key IS DISTINCT FROM p_observer_replay_key
     OR observation.observer_claim_id IS DISTINCT FROM p_observer_claim_id
     OR observation.observer_signature IS DISTINCT FROM p_observer_signature
     OR observation.xml_sha256 IS DISTINCT FROM p_xml_sha256
     OR observation.observed_at IS DISTINCT FROM p_observed_at
     OR observation.observed_at < clock_timestamp() - interval '10 seconds'
     OR observation.observed_at > clock_timestamp() THEN RETURN false; END IF;
  INSERT INTO public.production_capability_copier_observation_claims(
    observation_id, durable_intent_id, execution_claim_id, copier_id, owner_id
  ) VALUES (p_observation_id, p_durable_intent_id, p_execution_claim_id, p_copier_id, p_owner_id)
  ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

-- The observation claim can block on row locks. Recheck the kill switch and
-- the exact durable execution claim immediately before a copier side effect.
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
  killed boolean;
  now_at timestamptz;
BEGIN
  IF NOT (session_user = current_user
          OR pg_has_role(session_user, 'ralph_production_capability', 'member'))
     OR p_durable_intent_id IS NULL OR p_execution_claim_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_observation_id IS NULL THEN RETURN false; END IF;
  -- Lock in the same order as the original execution fence. Every clock
  -- sample follows its lock acquisition, so waiting cannot consume a stale
  -- pre-lock timestamp.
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
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_durable_intent_id FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  IF i.grant_id IS DISTINCT FROM g.grant_id OR i.lease_id IS DISTINCT FROM l.lease_id
     OR i.incident_id IS DISTINCT FROM g.incident_id
     OR i.owner_id IS DISTINCT FROM p_owner_id
     OR i.scope_digest IS DISTINCT FROM g.scope_digest
     OR i.source_intent_id IS DISTINCT FROM g.source_intent_id
     OR i.scope->>'copier_id' IS NULL
     OR i.execution_state IS DISTINCT FROM 'claimed' OR i.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR i.execution_claim_owner IS DISTINCT FROM p_owner_id
     OR i.operation IS DISTINCT FROM 'copier_repair'
     OR EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id = i.intent_id)
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = i.intent_id)
     OR COALESCE(public.production_capability_risk_is_current(
          i.risk_attestation_id, g.incident_id, g.grant_id, l.lease_id,
          p_owner_id, g.scope_digest, i.source_intent_id, g.operation, g.scope), false) IS NOT TRUE
     THEN RETURN false; END IF;
  SELECT * INTO c FROM public.production_capability_copier_observation_claims
   WHERE observation_id = p_observation_id FOR SHARE;
  IF NOT FOUND OR c.durable_intent_id IS DISTINCT FROM i.intent_id
     OR c.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR c.owner_id IS DISTINCT FROM p_owner_id
     OR c.copier_id IS DISTINCT FROM i.scope->>'copier_id' THEN RETURN false; END IF;
  SELECT * INTO o FROM public.production_capability_copier_observations
   WHERE observation_id = p_observation_id FOR SHARE;
  now_at := clock_timestamp();
  IF NOT FOUND OR o.durable_intent_id IS DISTINCT FROM i.intent_id
     OR o.copier_id IS DISTINCT FROM i.scope->>'copier_id'
     OR o.observation_source IS DISTINCT FROM 'windows_uia'
     OR o.observed_at IS NULL OR o.observed_at > now_at OR o.observed_at < now_at - interval '10 seconds'
     OR COALESCE((NOT EXISTS (
       SELECT 1 FROM public.production_capability_copier_observer_keys k
        WHERE k.key_id = o.observer_key_id AND k.active
          AND k.observer_id = o.observer_id AND k.observer_host = o.observer_host
          AND k.observer_session_id = o.observer_session_id
          AND k.observation_source = o.observation_source
     )), true) THEN RETURN false; END IF;
  RETURN true;
END $$;

REVOKE ALL ON TABLE public.production_capability_copier_observations,
  public.production_capability_copier_observation_claims,
  public.production_capability_copier_observer_keys
  FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;
REVOKE ALL ON FUNCTION public.production_capability_copier_append_only(),
  public.production_capability_record_copier_observation(text,uuid,text,text,text,text,text,text,text,text,text,text,text,text,text,text,timestamptz),
  public.production_capability_claim_copier_observation(text,uuid,uuid,text,text,text,text,text,text,text,text,text,text,text,text,text,text,text,timestamptz)
  ,public.production_capability_revalidate_copier_execution(uuid,uuid,text,text)
  FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ralph_production_capability;
GRANT EXECUTE ON FUNCTION public.production_capability_record_copier_observation(text,uuid,text,text,text,text,text,text,text,text,text,text,text,text,text,text,timestamptz),
  public.production_capability_claim_copier_observation(text,uuid,uuid,text,text,text,text,text,text,text,text,text,text,text,text,text,text,text,timestamptz)
  ,public.production_capability_revalidate_copier_execution(uuid,uuid,text,text)
  TO ralph_production_capability;
COMMIT;
