-- #1617: durable, append-only observer binding for copier repair.
-- Apply after migrate_2026-09-04_1700_production_operation_capabilities.sql.
-- This stores validated digests and replay identity; it never stores UI text/XML
-- and it does not make an observation authoritative by itself.
\set ON_ERROR_STOP on
SET search_path TO public;
BEGIN;

CREATE TABLE public.production_capability_copier_observations (
  observation_id text PRIMARY KEY CHECK (observation_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  durable_intent_id uuid NOT NULL,
  copier_id text NOT NULL CHECK (copier_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  desired_topology_digest text NOT NULL CHECK (desired_topology_digest ~ '^[0-9a-f]{64}$'),
  exclusion_attestation_digest text NOT NULL CHECK (exclusion_attestation_digest ~ '^[0-9a-f]{64}$'),
  repair_plan_digest text NOT NULL CHECK (repair_plan_digest ~ '^[0-9a-f]{64}$'),
  observed_topology_digest text NOT NULL CHECK (observed_topology_digest ~ '^[0-9a-f]{64}$'),
  observation_source text NOT NULL CHECK (observation_source ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  observer_id text NOT NULL CHECK (observer_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_host text NOT NULL CHECK (observer_host ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_session_id text NOT NULL CHECK (observer_session_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_replay_key text NOT NULL CHECK (observer_replay_key ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{15,255}$'),
  observer_claim_id text NOT NULL CHECK (observer_claim_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observer_signature text NOT NULL CHECK (observer_signature ~ '^[0-9a-f]{64}$'),
  observed_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (observer_id, observer_replay_key),
  UNIQUE (durable_intent_id)
);

-- A claim is a separate immutable fact. Recording an observation never marks a
-- capability intent executable; claim insertion requires the exact claimed
-- capability intent and execution claim in the guarded function below.
CREATE TABLE public.production_capability_copier_observation_claims (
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
CREATE TRIGGER production_capability_copier_observations_no_mutation
  BEFORE UPDATE OR DELETE ON public.production_capability_copier_observations
  FOR EACH ROW EXECUTE FUNCTION public.production_capability_copier_append_only();
CREATE TRIGGER production_capability_copier_claims_no_mutation
  BEFORE UPDATE OR DELETE ON public.production_capability_copier_observation_claims
  FOR EACH ROW EXECUTE FUNCTION public.production_capability_copier_append_only();

CREATE OR REPLACE FUNCTION public.production_capability_record_copier_observation(
  p_observation_id text, p_durable_intent_id uuid, p_copier_id text,
  p_desired_topology_digest text, p_exclusion_attestation_digest text,
  p_repair_plan_digest text, p_observed_topology_digest text,
  p_observation_source text, p_observer_id text, p_observer_host text,
  p_observer_session_id text, p_observer_replay_key text,
  p_observer_claim_id text, p_observer_signature text, p_observed_at timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF (session_user <> current_user AND session_user <> 'ralph_production_capability')
     OR p_observation_id IS NULL OR p_observation_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_durable_intent_id IS NULL
     OR p_copier_id IS NULL OR p_copier_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_desired_topology_digest IS NULL OR p_desired_topology_digest !~ '^[0-9a-f]{64}$'
     OR p_exclusion_attestation_digest IS NULL OR p_exclusion_attestation_digest !~ '^[0-9a-f]{64}$'
     OR p_repair_plan_digest IS NULL OR p_repair_plan_digest !~ '^[0-9a-f]{64}$'
     OR p_observed_topology_digest IS NULL OR p_observed_topology_digest !~ '^[0-9a-f]{64}$'
     OR p_observation_source IS NULL OR p_observation_source !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
     OR p_observer_id IS NULL OR p_observer_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_host IS NULL OR p_observer_host !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_session_id IS NULL OR p_observer_session_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_replay_key IS NULL OR p_observer_replay_key !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{15,255}$'
     OR p_observer_claim_id IS NULL OR p_observer_claim_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observer_signature IS NULL OR p_observer_signature !~ '^[0-9a-f]{64}$'
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp()
     OR p_observed_at < clock_timestamp() - interval '10 seconds' THEN RETURN false; END IF;
  INSERT INTO public.production_capability_copier_observations(
    observation_id, durable_intent_id, copier_id, desired_topology_digest,
    exclusion_attestation_digest, repair_plan_digest, observed_topology_digest,
    observation_source, observer_id, observer_host, observer_session_id,
    observer_replay_key, observer_claim_id, observer_signature, observed_at
  ) VALUES (
    p_observation_id, p_durable_intent_id, p_copier_id, p_desired_topology_digest,
    p_exclusion_attestation_digest, p_repair_plan_digest, p_observed_topology_digest,
    p_observation_source, p_observer_id, p_observer_host, p_observer_session_id,
    p_observer_replay_key, p_observer_claim_id, p_observer_signature, p_observed_at
  ) ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_claim_copier_observation(
  p_observation_id text, p_durable_intent_id uuid, p_execution_claim_id uuid,
  p_copier_id text, p_owner_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE observation public.production_capability_copier_observations%ROWTYPE;
DECLARE intent public.production_capability_intents%ROWTYPE;
BEGIN
  IF (session_user <> current_user AND session_user <> 'ralph_production_capability')
     OR p_observation_id IS NULL OR p_durable_intent_id IS NULL
     OR p_execution_claim_id IS NULL OR p_copier_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$' THEN RETURN false; END IF;
  SELECT * INTO intent FROM public.production_capability_intents
   WHERE intent_id = p_durable_intent_id FOR SHARE;
  IF NOT FOUND OR intent.execution_state <> 'claimed'
     OR intent.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR intent.operation <> 'copier_repair' OR intent.scope->>'copier_id' IS DISTINCT FROM p_copier_id
     OR intent.execution_claim_owner IS DISTINCT FROM p_owner_id THEN RETURN false; END IF;
  SELECT * INTO observation FROM public.production_capability_copier_observations
   WHERE observation_id = p_observation_id FOR SHARE;
  IF NOT FOUND OR observation.durable_intent_id IS DISTINCT FROM p_durable_intent_id
     OR observation.copier_id IS DISTINCT FROM p_copier_id
     OR observation.observed_at < clock_timestamp() - interval '10 seconds'
     OR observation.observed_at > clock_timestamp() THEN RETURN false; END IF;
  INSERT INTO public.production_capability_copier_observation_claims(
    observation_id, durable_intent_id, execution_claim_id, copier_id, owner_id
  ) VALUES (p_observation_id, p_durable_intent_id, p_execution_claim_id, p_copier_id, p_owner_id)
  ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

REVOKE ALL ON TABLE public.production_capability_copier_observations,
  public.production_capability_copier_observation_claims
  FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;
REVOKE ALL ON FUNCTION public.production_capability_copier_append_only(),
  public.production_capability_record_copier_observation(text,uuid,text,text,text,text,text,text,text,text,text,text,text,text,timestamptz),
  public.production_capability_claim_copier_observation(text,uuid,uuid,text,text)
  FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ralph_production_capability;
GRANT EXECUTE ON FUNCTION public.production_capability_record_copier_observation(text,uuid,text,text,text,text,text,text,text,text,text,text,text,text,timestamptz),
  public.production_capability_claim_copier_observation(text,uuid,uuid,text,text)
  TO ralph_production_capability;
COMMIT;
