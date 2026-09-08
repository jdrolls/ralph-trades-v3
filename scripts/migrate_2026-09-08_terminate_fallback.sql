-- Forward migration for the attended NinjaTrader close->terminate recovery.
-- Requires migrate_2026-09-04_1700_production_operation_capabilities.sql.
BEGIN;

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_production_observer') THEN
    CREATE ROLE ralph_production_observer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
END $$;

-- This one-time forward migration must not adopt unknown objects or privileges.
DO $$
DECLARE object_name text;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles
    WHERE rolname='ralph_production_observer' AND NOT rolsuper AND NOT rolinherit
      AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls)
  THEN RAISE EXCEPTION 'unsafe preexisting production observer role'; END IF;
  FOREACH object_name IN ARRAY ARRAY[
    'production_capability_observer_keys', 'production_capability_lifecycle_close_attempts',
    'production_capability_lifecycle_observer_proofs', 'production_capability_lifecycle_fallbacks'
  ] LOOP
    IF to_regclass('public.' || object_name) IS NOT NULL THEN
      RAISE EXCEPTION 'refusing preexisting lifecycle object public.%', object_name;
    END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace='public'::regnamespace
    AND proname = ANY(ARRAY['production_capability_publish_close_attempt',
      'production_capability_publish_observer_proof',
      'production_capability_record_lifecycle_fallback', 'production_capability_terminate_fence']))
  THEN RAISE EXCEPTION 'refusing preexisting lifecycle function'; END IF;
END $$;

CREATE TABLE public.production_capability_observer_keys (observer_id text PRIMARY KEY, observer_secret bytea NOT NULL CHECK (octet_length(observer_secret) >= 32), configured_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE public.production_capability_lifecycle_close_attempts (
  close_intent_id uuid PRIMARY KEY REFERENCES public.production_capability_intents(intent_id),
  incident_id uuid NOT NULL,
  owner_id text NOT NULL,
  host text NOT NULL CHECK (host = 'nt-windows'),
  process_id bigint NOT NULL CHECK (process_id > 0),
  process_started_at timestamptz NOT NULL,
  observer_evidence_id text NOT NULL CHECK (observer_evidence_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observed_at timestamptz NOT NULL,
  issuer_id text NOT NULL,
  signature bytea NOT NULL CHECK (octet_length(signature) = 32),
  published_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_capability_lifecycle_observer_proofs (
  proof_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  close_intent_id uuid NOT NULL REFERENCES public.production_capability_lifecycle_close_attempts(close_intent_id),
  terminate_intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_intents(intent_id),
  incident_id uuid NOT NULL,
  owner_id text NOT NULL,
  host text NOT NULL CHECK (host = 'nt-windows'),
  process_id bigint NOT NULL CHECK (process_id > 0),
  process_started_at timestamptz NOT NULL,
  observer_evidence_id text NOT NULL CHECK (observer_evidence_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observed_at timestamptz NOT NULL,
  maintenance_clear boolean NOT NULL,
  global_flat boolean NOT NULL,
  working_orders_clear boolean NOT NULL,
  custody_confirmed boolean NOT NULL,
  issuer_id text NOT NULL,
  signature bytea NOT NULL CHECK (octet_length(signature) = 32),
  published_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_capability_lifecycle_fallbacks (
  terminate_intent_id uuid PRIMARY KEY REFERENCES public.production_capability_intents(intent_id),
  close_intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_intents(intent_id),
  proof_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_lifecycle_observer_proofs(proof_id),
  incident_id uuid NOT NULL,
  owner_id text NOT NULL,
  host text NOT NULL CHECK (host = 'nt-windows'),
  process_id bigint NOT NULL CHECK (process_id > 0),
  process_started_at timestamptz NOT NULL,
  observer_evidence_id text NOT NULL,
  observed_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER production_capability_observer_keys_immutable BEFORE UPDATE OR DELETE ON public.production_capability_observer_keys
  FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_lifecycle_close_attempts_immutable BEFORE UPDATE OR DELETE ON public.production_capability_lifecycle_close_attempts
  FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_lifecycle_observer_proofs_immutable BEFORE UPDATE OR DELETE ON public.production_capability_lifecycle_observer_proofs
  FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_lifecycle_fallbacks_immutable BEFORE UPDATE OR DELETE ON public.production_capability_lifecycle_fallbacks
  FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();

ALTER TABLE public.production_capability_lifecycle_close_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_lifecycle_observer_proofs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_lifecycle_fallbacks ENABLE ROW LEVEL SECURITY;

CREATE FUNCTION public.production_capability_publish_close_attempt(
  p_close_intent_id uuid, p_host text, p_process_id bigint,
  p_process_started_at timestamptz, p_observer_evidence_id text,
  p_observed_at timestamptz, p_issuer_id text, p_signature bytea
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE i public.production_capability_intents%ROWTYPE;
DECLARE secret bytea; expected bytea;
BEGIN
  IF session_user <> 'ralph_production_observer' OR p_close_intent_id IS NULL
     OR p_host <> 'nt-windows' OR p_process_id IS NULL OR p_process_id <= 0
     OR p_process_started_at IS NULL OR p_observer_evidence_id IS NULL
     OR p_observer_evidence_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp()
     OR p_observed_at < clock_timestamp() - interval '10 seconds'
     OR p_process_started_at > p_observed_at OR octet_length(p_signature) <> 32 THEN RETURN false; END IF;
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_close_intent_id FOR SHARE;
  SELECT observer_secret INTO secret FROM public.production_capability_observer_keys WHERE observer_id = p_issuer_id;
  expected := public.production_capability_crypto_hmac(convert_to(concat_ws('|','ralph:nt-close-attempt:v1',p_close_intent_id::text,i.incident_id::text,i.owner_id,p_host,p_process_id::text,floor(extract(epoch FROM p_process_started_at)*1000000)::bigint::text,p_observer_evidence_id,floor(extract(epoch FROM p_observed_at)*1000000)::bigint::text),'UTF8'),secret);
  IF i.intent_id IS NULL OR i.operation <> 'ninjatrader_close' OR i.execution_state <> 'claimed'
     OR i.scope->>'host' <> p_host OR secret IS NULL OR expected IS DISTINCT FROM p_signature THEN RETURN false; END IF;
  INSERT INTO public.production_capability_lifecycle_close_attempts
    (close_intent_id,incident_id,owner_id,host,process_id,process_started_at,observer_evidence_id,observed_at,issuer_id,signature)
  VALUES (i.intent_id,i.incident_id,i.owner_id,p_host,p_process_id,p_process_started_at,p_observer_evidence_id,p_observed_at,p_issuer_id,p_signature)
  ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

CREATE FUNCTION public.production_capability_publish_observer_proof(
  p_close_intent_id uuid, p_terminate_intent_id uuid, p_host text,
  p_process_id bigint, p_process_started_at timestamptz, p_observer_evidence_id text,
  p_observed_at timestamptz, p_maintenance_clear boolean, p_global_flat boolean,
  p_working_orders_clear boolean, p_custody_confirmed boolean,
  p_issuer_id text, p_signature bytea
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE c public.production_capability_lifecycle_close_attempts%ROWTYPE;
DECLARE t public.production_capability_intents%ROWTYPE;
DECLARE secret bytea; expected bytea;
BEGIN
  IF session_user <> 'ralph_production_observer' OR p_host <> 'nt-windows'
     OR p_process_id IS NULL OR p_process_id <= 0 OR p_process_started_at IS NULL
     OR p_observer_evidence_id IS NULL OR p_observed_at IS NULL
     OR p_observed_at > clock_timestamp() OR p_observed_at < clock_timestamp() - interval '10 seconds'
     OR octet_length(p_signature) <> 32
     OR NOT (p_maintenance_clear AND p_global_flat AND p_working_orders_clear AND p_custody_confirmed) THEN RETURN false; END IF;
  SELECT * INTO c FROM public.production_capability_lifecycle_close_attempts WHERE close_intent_id=p_close_intent_id FOR SHARE;
  SELECT * INTO t FROM public.production_capability_intents WHERE intent_id=p_terminate_intent_id FOR SHARE;
  SELECT observer_secret INTO secret FROM public.production_capability_observer_keys WHERE observer_id=p_issuer_id;
  expected := public.production_capability_crypto_hmac(convert_to(concat_ws('|','ralph:nt-observer-proof:v1',p_close_intent_id::text,p_terminate_intent_id::text,c.incident_id::text,c.owner_id,p_host,p_process_id::text,floor(extract(epoch FROM p_process_started_at)*1000000)::bigint::text,p_observer_evidence_id,floor(extract(epoch FROM p_observed_at)*1000000)::bigint::text,p_maintenance_clear::text,p_global_flat::text,p_working_orders_clear::text,p_custody_confirmed::text),'UTF8'),secret);
  IF c.close_intent_id IS NULL OR t.intent_id IS NULL OR t.operation <> 'ninjatrader_terminate'
     OR t.execution_state <> 'pending' OR c.incident_id <> t.incident_id OR c.owner_id <> t.owner_id
     OR c.host <> p_host OR c.process_id <> p_process_id OR c.process_started_at <> p_process_started_at
     OR secret IS NULL OR expected IS DISTINCT FROM p_signature THEN RETURN false; END IF;
  INSERT INTO public.production_capability_lifecycle_observer_proofs
    (close_intent_id,terminate_intent_id,incident_id,owner_id,host,process_id,process_started_at,observer_evidence_id,observed_at,maintenance_clear,global_flat,working_orders_clear,custody_confirmed,issuer_id,signature)
  VALUES (c.close_intent_id,t.intent_id,c.incident_id,t.owner_id,p_host,p_process_id,p_process_started_at,p_observer_evidence_id,p_observed_at,p_maintenance_clear,p_global_flat,p_working_orders_clear,p_custody_confirmed,p_issuer_id,p_signature)
  ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

CREATE FUNCTION public.production_capability_record_lifecycle_fallback(
  p_close_intent_id uuid, p_terminate_intent_id uuid
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE c public.production_capability_intents%ROWTYPE; t public.production_capability_intents%ROWTYPE;
DECLARE a public.production_capability_lifecycle_close_attempts%ROWTYPE; p public.production_capability_lifecycle_observer_proofs%ROWTYPE;
BEGIN
  SELECT * INTO c FROM public.production_capability_intents WHERE intent_id=p_close_intent_id FOR SHARE;
  SELECT * INTO t FROM public.production_capability_intents WHERE intent_id=p_terminate_intent_id FOR UPDATE;
  SELECT * INTO a FROM public.production_capability_lifecycle_close_attempts WHERE close_intent_id=p_close_intent_id FOR SHARE;
  SELECT * INTO p FROM public.production_capability_lifecycle_observer_proofs WHERE terminate_intent_id=p_terminate_intent_id FOR SHARE;
  IF c.intent_id IS NULL OR t.intent_id IS NULL OR a.close_intent_id IS NULL OR p.proof_id IS NULL
     OR c.operation <> 'ninjatrader_close' OR c.execution_state <> 'completed'
     OR t.operation <> 'ninjatrader_terminate' OR t.execution_state <> 'pending'
     OR c.incident_id <> t.incident_id OR c.owner_id <> t.owner_id
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipts r WHERE r.intent_id=c.intent_id AND r.result='unknown')
     OR p.observed_at < clock_timestamp() - interval '10 seconds'
     OR p.close_intent_id <> a.close_intent_id OR p.process_id <> a.process_id
     OR p.process_started_at <> a.process_started_at THEN RETURN false; END IF;
  INSERT INTO public.production_capability_lifecycle_fallbacks
    (terminate_intent_id,close_intent_id,proof_id,incident_id,owner_id,host,process_id,process_started_at,observer_evidence_id,observed_at)
  VALUES (t.intent_id,c.intent_id,p.proof_id,t.incident_id,t.owner_id,p.host,p.process_id,p.process_started_at,p.observer_evidence_id,p.observed_at)
  ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

-- The wrapper is the only runtime fence entry point after this migration.
CREATE FUNCTION public.production_capability_terminate_fence(
  p_intent_id uuid, p_grant_id uuid, p_lease_id uuid, p_owner_id text, p_operation text,
  p_scope_digest text, p_replay_key text, p_source_intent_id text,
  p_risk_attestation_id text, p_required_predecessor_keys text[]
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF p_operation = 'ninjatrader_terminate' AND NOT EXISTS (
    SELECT 1 FROM public.production_capability_lifecycle_fallbacks
    WHERE terminate_intent_id=p_intent_id AND owner_id=p_owner_id
      AND observed_at >= clock_timestamp() - interval '10 seconds'
  ) THEN RETURN NULL; END IF;
  RETURN public.production_capability_execution_fence(p_intent_id,p_grant_id,p_lease_id,p_owner_id,p_operation,p_scope_digest,p_replay_key,p_source_intent_id,p_risk_attestation_id,p_required_predecessor_keys);
END $$;

REVOKE ALL ON TABLE public.production_capability_observer_keys, public.production_capability_lifecycle_close_attempts, public.production_capability_lifecycle_observer_proofs, public.production_capability_lifecycle_fallbacks FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;
REVOKE ALL ON FUNCTION public.production_capability_execution_fence(uuid,uuid,uuid,text,text,text,text,text,text,text[]) FROM ralph_production_capability;
REVOKE ALL ON FUNCTION public.production_capability_publish_close_attempt(uuid,text,bigint,timestamptz,text,timestamptz,text,bytea), public.production_capability_publish_observer_proof(uuid,uuid,text,bigint,timestamptz,text,timestamptz,boolean,boolean,boolean,boolean,text,bytea), public.production_capability_record_lifecycle_fallback(uuid,uuid), public.production_capability_terminate_fence(uuid,uuid,uuid,text,text,text,text,text,text,text[]) FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ralph_production_observer;
GRANT EXECUTE ON FUNCTION public.production_capability_publish_close_attempt(uuid,text,bigint,timestamptz,text,timestamptz,text,bytea), public.production_capability_publish_observer_proof(uuid,uuid,text,bigint,timestamptz,text,timestamptz,boolean,boolean,boolean,boolean,text,bytea) TO ralph_production_observer;
GRANT EXECUTE ON FUNCTION public.production_capability_record_lifecycle_fallback(uuid,uuid), public.production_capability_terminate_fence(uuid,uuid,uuid,text,text,text,text,text,text,text[]) TO ralph_production_capability;
COMMIT;
