-- Reviewed durable registry for typed operational capability only.
-- Forward-only. Run as the PostgreSQL owner with psql -X -v ON_ERROR_STOP=1.
-- No issuer secret or capability grant is seeded. This creates no executor.
\set ON_ERROR_STOP on
BEGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
-- Install pgcrypto with the database's normal extension target. On PostgreSQL
-- 13+, gen_random_uuid is already in pg_catalog; putting pgcrypto on a
-- pg_catalog-first search_path makes its compatibility wrapper collide.
SET search_path TO pg_catalog;

CREATE TABLE public.production_capability_kill_switch (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  is_active boolean NOT NULL DEFAULT true,
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_capability_issuer_config (
  issuer_id text PRIMARY KEY CHECK (issuer_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  issuer_secret bytea NOT NULL CHECK (octet_length(issuer_secret) >= 32),
  configured_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_capability_authorizations (
  authority_decision_idempotency_key text PRIMARY KEY CHECK (length(authority_decision_idempotency_key) BETWEEN 1 AND 512 AND position('|' in authority_decision_idempotency_key) = 0),
  incident_id uuid NOT NULL,
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  operation text NOT NULL CHECK (operation IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$'),
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  source_intent_id text CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  authorized_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (incident_id, proposal_idempotency_key, step_idempotency_key, operation, scope_digest)
);
CREATE TABLE public.production_capability_preconditions (
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  completed_step_idempotency_keys text[] NOT NULL,
  evidence_id text NOT NULL CHECK (length(evidence_id) BETWEEN 1 AND 256 AND position('|' in evidence_id) = 0),
  verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  source_intent_id text CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  source_intended_quantity integer,
  source_account_id text,
  source_instrument text,
  source_order_id text,
  source_side text,
  PRIMARY KEY (proposal_idempotency_key, step_idempotency_key, owner_id),
  CHECK (cardinality(completed_step_idempotency_keys) <= 32),
  CHECK ((source_intent_id IS NULL AND source_intended_quantity IS NULL AND source_account_id IS NULL AND source_instrument IS NULL AND source_order_id IS NULL AND source_side IS NULL)
      OR (source_intent_id IS NOT NULL AND source_intended_quantity > 0 AND source_account_id IS NOT NULL AND source_instrument IS NOT NULL AND source_order_id IS NOT NULL AND source_side IN ('long','short')))
);
CREATE TABLE public.production_capability_grants (
  grant_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL,
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  source_intent_id text CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  operation text NOT NULL CHECK (operation IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$'),
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  issued_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL,
  issuer_id text NOT NULL REFERENCES public.production_capability_issuer_config(issuer_id),
  authority_decision_idempotency_key text NOT NULL REFERENCES public.production_capability_authorizations(authority_decision_idempotency_key),
  signature bytea NOT NULL CHECK (octet_length(signature) = 32),
  grant_state text NOT NULL DEFAULT 'active' CHECK (grant_state IN ('active','revoked')),
  revoked_at timestamptz,
  CHECK (expires_at > issued_at AND expires_at - issued_at <= interval '900 seconds'),
  CHECK ((grant_state = 'active' AND revoked_at IS NULL) OR (grant_state = 'revoked' AND revoked_at IS NOT NULL)),
  UNIQUE (grant_id, incident_id)
);
CREATE TABLE public.production_capability_leases (
  lease_id uuid PRIMARY KEY,
  grant_id uuid NOT NULL,
  incident_id uuid NOT NULL,
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  acquired_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL,
  lease_state text NOT NULL DEFAULT 'active' CHECK (lease_state IN ('active','released','expired')),
  released_at timestamptz,
  FOREIGN KEY (grant_id, incident_id) REFERENCES public.production_capability_grants(grant_id, incident_id),
  CHECK (expires_at > acquired_at AND expires_at - acquired_at <= interval '300 seconds'),
  CHECK ((lease_state = 'active' AND released_at IS NULL) OR (lease_state IN ('released','expired') AND released_at IS NOT NULL)),
  UNIQUE (lease_id, grant_id, incident_id)
);
CREATE UNIQUE INDEX uq_production_capability_active_lease
  ON public.production_capability_leases(grant_id) WHERE lease_state = 'active';
CREATE TABLE public.production_capability_intents (
  intent_id uuid PRIMARY KEY,
  grant_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  incident_id uuid NOT NULL,
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  source_intent_id text CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  replay_key text NOT NULL CHECK (length(replay_key) BETWEEN 16 AND 256),
  operation text NOT NULL CHECK (operation IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$'),
  FOREIGN KEY (grant_id, incident_id) REFERENCES public.production_capability_grants(grant_id, incident_id),
  FOREIGN KEY (lease_id, grant_id, incident_id) REFERENCES public.production_capability_leases(lease_id, grant_id, incident_id),
  consumed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE(replay_key), UNIQUE(grant_id, operation, scope_digest)
);
-- A source intent may need a fresh, reconciled attempt after an unknown
-- provider result. Replay protection is per durable attempt, not forever per
-- source/operation pair; grant_id and replay_key remain unique below.
CREATE TABLE public.production_capability_receipts (
  receipt_id text PRIMARY KEY CHECK (receipt_id ~ '^ralph:production-capability:v1:[0-9a-f]{64}$'),
  intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_intents(intent_id),
  result text NOT NULL CHECK (result IN ('success','failure','unknown','capability_unavailable','denied')),
  detail_code text CHECK (detail_code IS NULL OR (length(detail_code) BETWEEN 1 AND 128 AND detail_code ~ '^[a-z0-9_:-]+$')),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_capability_audit (
  audit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_kind text NOT NULL CHECK (entity_kind IN ('kill_switch','issuer','authorization','precondition','grant','lease','intent','receipt')),
  entity_id uuid,
  actor_id text NOT NULL DEFAULT session_user,
  event text NOT NULL CHECK (length(event) BETWEEN 1 AND 128),
  state jsonb NOT NULL,
  occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION public.production_capability_append_only() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN RAISE EXCEPTION 'production capability records are append-only'; END $$;
CREATE OR REPLACE FUNCTION public.production_capability_audit_event(
  p_kind text, p_entity_id uuid, p_event text, p_state jsonb
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  INSERT INTO public.production_capability_audit(entity_kind, entity_id, event, state)
  VALUES (p_kind, p_entity_id, p_event, p_state);
END $$;
CREATE TRIGGER production_capability_receipts_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_receipts FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_intents_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_intents FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_audit_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_audit FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_issuer_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_issuer_config FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_authorizations_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_authorizations FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_preconditions_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_preconditions FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_grants_no_delete BEFORE DELETE ON public.production_capability_grants FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_leases_no_delete BEFORE DELETE ON public.production_capability_leases FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();

-- RLS has no policies: the application role has no direct table privilege. Do
-- not FORCE it: these SECURITY DEFINER routines run as the trusted table owner;
-- FORCE ROW LEVEL SECURITY would make the guarded routines unusable.
ALTER TABLE public.production_capability_kill_switch ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_issuer_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_authorizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_preconditions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_leases ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_intents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_audit ENABLE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION public.production_capability_register_issuer(p_issuer_id text, p_issuer_secret bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  -- Only the database owner may register an issuer; issuer configuration is immutable.
  IF session_user <> current_user OR p_issuer_id IS NULL OR p_issuer_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_issuer_secret IS NULL OR octet_length(p_issuer_secret) < 32 THEN RETURN false; END IF;
  INSERT INTO public.production_capability_issuer_config(issuer_id, issuer_secret) VALUES (p_issuer_id, p_issuer_secret) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('issuer', NULL, 'registered', jsonb_build_object('issuer_id', p_issuer_id));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_set_kill_switch(p_is_active boolean)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF session_user <> current_user OR p_is_active IS NULL THEN RETURN false; END IF;
  UPDATE public.production_capability_kill_switch SET is_active = p_is_active, changed_at = clock_timestamp() WHERE singleton;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('kill_switch', NULL, CASE WHEN p_is_active THEN 'activated' ELSE 'deactivated' END, jsonb_build_object('is_active', p_is_active));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_record_preconditions(
  p_proposal_key text, p_step_key text, p_owner_id text,
  p_completed_step_keys text[], p_evidence_id text, p_verified_at timestamptz,
  p_source_intent_id text, p_source_intended_quantity integer,
  p_source_account_id text, p_source_instrument text, p_source_order_id text, p_source_side text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF session_user <> current_user
     OR p_proposal_key IS NULL OR length(p_proposal_key) NOT BETWEEN 1 AND 512 OR position('|' in p_proposal_key) > 0
     OR p_step_key IS NULL OR length(p_step_key) NOT BETWEEN 1 AND 512 OR position('|' in p_step_key) > 0
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_completed_step_keys IS NULL OR cardinality(p_completed_step_keys) > 32
     OR EXISTS (SELECT 1 FROM unnest(p_completed_step_keys) AS key WHERE key IS NULL OR length(key) = 0 OR length(key) > 512 OR position('|' in key) > 0)
     OR p_evidence_id IS NULL OR length(p_evidence_id) NOT BETWEEN 1 AND 256 OR position('|' in p_evidence_id) > 0
     OR p_verified_at IS NULL
     OR (p_source_intent_id IS NULL AND (p_source_intended_quantity IS NOT NULL OR p_source_account_id IS NOT NULL OR p_source_instrument IS NOT NULL OR p_source_order_id IS NOT NULL OR p_source_side IS NOT NULL))
     OR (p_source_intent_id IS NOT NULL AND (p_source_intended_quantity IS NULL OR p_source_intended_quantity <= 0 OR p_source_account_id IS NULL OR p_source_instrument IS NULL OR p_source_order_id IS NULL OR p_source_side NOT IN ('long','short'))) THEN RETURN false; END IF;
  INSERT INTO public.production_capability_preconditions(
    proposal_idempotency_key, step_idempotency_key, owner_id,
    completed_step_idempotency_keys, evidence_id, verified_at,
    source_intent_id, source_intended_quantity, source_account_id,
    source_instrument, source_order_id, source_side
  ) VALUES (
    p_proposal_key, p_step_key, p_owner_id, p_completed_step_keys,
    p_evidence_id, p_verified_at, p_source_intent_id, p_source_intended_quantity,
    p_source_account_id, p_source_instrument, p_source_order_id, p_source_side
  ) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('precondition', NULL, 'recorded', jsonb_build_object('proposal_idempotency_key', p_proposal_key, 'step_idempotency_key', p_step_key, 'owner_id', p_owner_id, 'evidence_id', p_evidence_id));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_verify_preconditions(
  p_proposal_key text, p_step_key text, p_owner_id text, p_source_intent_id text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE evidence public.production_capability_preconditions%ROWTYPE;
BEGIN
  IF p_proposal_key IS NULL OR p_step_key IS NULL OR p_owner_id IS NULL
     OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN RETURN NULL; END IF;
  SELECT * INTO evidence FROM public.production_capability_preconditions
    WHERE proposal_idempotency_key = p_proposal_key
      AND step_idempotency_key = p_step_key
      AND owner_id = p_owner_id
      AND source_intent_id IS NOT DISTINCT FROM p_source_intent_id
    FOR SHARE;
  IF NOT FOUND THEN RETURN NULL; END IF;
  RETURN jsonb_build_object(
    'proposal_idempotency_key', evidence.proposal_idempotency_key,
    'step_idempotency_key', evidence.step_idempotency_key,
    'completed_step_idempotency_keys', evidence.completed_step_idempotency_keys,
    'evidence_id', evidence.evidence_id,
    'verified_at', evidence.verified_at,
    'source_intent', CASE
      WHEN evidence.source_intent_id IS NULL THEN NULL::jsonb
      ELSE jsonb_build_object(
        'durable_intent_id', evidence.source_intent_id,
        'intended_quantity', evidence.source_intended_quantity,
        'account_id', evidence.source_account_id,
        'instrument', evidence.source_instrument,
        'order_id', evidence.source_order_id,
        'side', evidence.source_side
      )
    END
  );
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_register_authorization(
  p_authority_key text, p_incident_id uuid, p_proposal_key text, p_step_key text,
  p_operation text, p_scope_digest text, p_owner_id text, p_source_intent_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  -- Only the database owner may persist the canonical authority decision that
  -- a capability issuer is allowed to turn into a grant.
  IF session_user <> current_user OR p_authority_key IS NULL
     OR length(p_authority_key) NOT BETWEEN 1 AND 512 OR position('|' in p_authority_key) > 0
     OR p_incident_id IS NULL
     OR p_proposal_key IS NULL OR length(p_proposal_key) NOT BETWEEN 1 AND 512 OR position('|' in p_proposal_key) > 0
     OR p_step_key IS NULL OR length(p_step_key) NOT BETWEEN 1 AND 512 OR position('|' in p_step_key) > 0
     OR p_operation IS NULL OR p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR (p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NULL)
     OR (p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NOT NULL) THEN RETURN false; END IF;
  INSERT INTO public.production_capability_authorizations(
    authority_decision_idempotency_key, incident_id, proposal_idempotency_key,
    step_idempotency_key, operation, scope_digest, owner_id, source_intent_id
  ) VALUES (
    p_authority_key, p_incident_id, p_proposal_key, p_step_key, p_operation,
    p_scope_digest, p_owner_id, p_source_intent_id
  ) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event(
    'authorization', NULL, 'registered',
    jsonb_build_object('authority_decision_idempotency_key', p_authority_key,
      'incident_id', p_incident_id, 'operation', p_operation,
      'scope_digest', p_scope_digest, 'owner_id', p_owner_id)
  );
  RETURN true;
END $$;

-- Issuer and owner IDs are application identities, not PostgreSQL role names.
-- Grant issuance is authenticated by the configured HMAC secret and the dedicated
-- capability role; lease/receipt routines re-check the signed grant ownership.
CREATE OR REPLACE FUNCTION public.production_capability_issue_grant(
  p_grant_id uuid, p_incident_id uuid, p_proposal_key text, p_step_key text, p_operation text,
  p_scope_digest text, p_owner_id text, p_issued_at timestamptz, p_expires_at timestamptz,
  p_issuer_id text, p_signature bytea, p_source_intent_id text, p_authority_key text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE issuer_secret bytea; expected_signature bytea; now_at timestamptz := clock_timestamp();
BEGIN
  IF p_grant_id IS NULL OR p_incident_id IS NULL OR p_issuer_id IS NULL OR p_owner_id IS NULL
     OR p_issued_at IS NULL OR p_expires_at IS NULL
     OR p_issuer_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_proposal_key IS NULL OR length(p_proposal_key) NOT BETWEEN 1 AND 512 OR position('|' in p_proposal_key) > 0
     OR p_step_key IS NULL OR length(p_step_key) NOT BETWEEN 1 AND 512 OR position('|' in p_step_key) > 0
     OR (p_source_intent_id IS NOT NULL AND (length(p_source_intent_id) NOT BETWEEN 1 AND 512 OR position('|' in p_source_intent_id) > 0))
     OR p_operation IS NULL OR p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR p_authority_key IS NULL OR length(p_authority_key) NOT BETWEEN 1 AND 512 OR position('|' in p_authority_key) > 0
     OR (p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NULL)
     OR (p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NOT NULL) THEN RETURN false; END IF;
  SELECT config.issuer_secret INTO issuer_secret FROM public.production_capability_issuer_config AS config WHERE config.issuer_id = p_issuer_id FOR SHARE;
  IF NOT FOUND OR p_issued_at > now_at OR p_expires_at <= p_issued_at
     OR p_expires_at - p_issued_at > interval '900 seconds'
     OR p_expires_at > now_at + interval '900 seconds' THEN RETURN false; END IF;
  PERFORM 1 FROM public.production_capability_authorizations AS authz
    WHERE authz.authority_decision_idempotency_key = p_authority_key
      AND authz.incident_id = p_incident_id
      AND authz.proposal_idempotency_key = p_proposal_key
      AND authz.step_idempotency_key = p_step_key
      AND authz.operation = p_operation
      AND authz.scope_digest = p_scope_digest
      AND authz.owner_id = p_owner_id
      AND authz.source_intent_id IS NOT DISTINCT FROM p_source_intent_id;
  IF NOT FOUND THEN RETURN false; END IF;
  expected_signature := public.hmac(pg_catalog.convert_to(concat_ws('|', p_grant_id::text, p_incident_id::text, p_proposal_key, p_step_key, p_operation, p_scope_digest, p_owner_id, floor(extract(epoch FROM p_issued_at) * 1000000)::bigint::text, floor(extract(epoch FROM p_expires_at) * 1000000)::bigint::text, p_issuer_id, coalesce(p_source_intent_id, ''), p_authority_key), 'UTF8'), issuer_secret, 'sha256');
  IF p_signature IS NULL OR octet_length(p_signature) <> 32 OR p_signature <> expected_signature THEN RETURN false; END IF;
  INSERT INTO public.production_capability_grants(grant_id,incident_id,proposal_idempotency_key,step_idempotency_key,source_intent_id,operation,scope_digest,owner_id,issued_at,expires_at,issuer_id,authority_decision_idempotency_key,signature)
  VALUES (p_grant_id,p_incident_id,p_proposal_key,p_step_key,p_source_intent_id,p_operation,p_scope_digest,p_owner_id,p_issued_at,p_expires_at,p_issuer_id,p_authority_key,p_signature) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('grant', p_grant_id, 'issued', jsonb_build_object('incident_id', p_incident_id, 'operation', p_operation, 'scope_digest', p_scope_digest, 'owner_id', p_owner_id, 'issuer_id', p_issuer_id, 'expires_at', p_expires_at));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_revoke_grant(p_grant_id uuid, p_actor_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE g public.production_capability_grants%ROWTYPE;
BEGIN
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = p_grant_id FOR UPDATE;
  IF NOT FOUND OR p_actor_id IS NULL OR (p_actor_id <> g.owner_id AND p_actor_id <> g.issuer_id) OR g.grant_state <> 'active' THEN RETURN false; END IF;
  UPDATE public.production_capability_grants SET grant_state = 'revoked', revoked_at = clock_timestamp() WHERE grant_id = p_grant_id;
  PERFORM public.production_capability_audit_event('grant', p_grant_id, 'revoked', jsonb_build_object('owner_id', g.owner_id, 'issuer_id', g.issuer_id));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_acquire_or_takeover_lease(p_lease_id uuid, p_grant_id uuid, p_owner_id text, p_expires_at timestamptz)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE g public.production_capability_grants%ROWTYPE; old_lease public.production_capability_leases%ROWTYPE; now_at timestamptz := clock_timestamp();
BEGIN
  IF p_lease_id IS NULL OR p_grant_id IS NULL OR p_owner_id IS NULL
     OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_expires_at IS NULL OR p_expires_at <= now_at OR p_expires_at - now_at > interval '300 seconds' THEN RETURN false; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = p_grant_id FOR UPDATE;
  IF NOT FOUND OR g.owner_id <> p_owner_id OR g.grant_state <> 'active' OR g.expires_at <= now_at
     OR p_expires_at > g.expires_at THEN RETURN false; END IF;
  SELECT * INTO old_lease FROM public.production_capability_leases WHERE grant_id = p_grant_id AND lease_state = 'active' FOR UPDATE;
  IF FOUND AND old_lease.expires_at > now_at THEN RETURN false; END IF;
  IF FOUND THEN
    UPDATE public.production_capability_leases SET lease_state = 'expired', released_at = now_at WHERE lease_id = old_lease.lease_id;
    PERFORM public.production_capability_audit_event('lease', old_lease.lease_id, 'expired', jsonb_build_object('grant_id', p_grant_id, 'owner_id', old_lease.owner_id));
  END IF;
  INSERT INTO public.production_capability_leases(lease_id,grant_id,incident_id,owner_id,expires_at) VALUES (p_lease_id,p_grant_id,g.incident_id,p_owner_id,p_expires_at) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('lease', p_lease_id, 'acquired', jsonb_build_object('grant_id', p_grant_id, 'owner_id', p_owner_id, 'expires_at', p_expires_at));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_release_lease(p_lease_id uuid, p_owner_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.production_capability_leases%ROWTYPE;
BEGIN
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = p_lease_id FOR UPDATE;
  IF NOT FOUND OR p_owner_id IS NULL OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' THEN RETURN false; END IF;
  UPDATE public.production_capability_leases SET lease_state = 'released', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
  PERFORM public.production_capability_audit_event('lease', p_lease_id, 'released', jsonb_build_object('grant_id', l.grant_id, 'owner_id', p_owner_id));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_expire_lease(p_lease_id uuid, p_owner_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.production_capability_leases%ROWTYPE;
BEGIN
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = p_lease_id FOR UPDATE;
  IF NOT FOUND OR p_owner_id IS NULL OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' OR l.expires_at > clock_timestamp() THEN RETURN false; END IF;
  UPDATE public.production_capability_leases SET lease_state = 'expired', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
  PERFORM public.production_capability_audit_event('lease', p_lease_id, 'expired', jsonb_build_object('grant_id', l.grant_id, 'owner_id', p_owner_id));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_consume_intent(
  p_intent_id uuid, p_grant_id uuid, p_lease_id uuid, p_owner_id text, p_operation text, p_scope_digest text, p_replay_key text, p_source_intent_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE g public.production_capability_grants%ROWTYPE; l public.production_capability_leases%ROWTYPE; killed boolean; now_at timestamptz;
BEGIN
  IF p_intent_id IS NULL OR p_grant_id IS NULL OR p_lease_id IS NULL OR p_owner_id IS NULL
     OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_operation IS NULL OR p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR p_replay_key IS NULL OR length(p_replay_key) NOT BETWEEN 16 AND 256
     OR (p_source_intent_id IS NOT NULL AND (length(p_source_intent_id) NOT BETWEEN 1 AND 512 OR position('|' in p_source_intent_id) > 0))
     OR (p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NULL)
     OR (p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NOT NULL) THEN RETURN false; END IF;
  SELECT is_active INTO killed FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR killed IS DISTINCT FROM false THEN RETURN false; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = p_grant_id FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR g.grant_state <> 'active' OR g.expires_at <= now_at OR g.owner_id <> p_owner_id OR g.operation <> p_operation OR g.scope_digest <> p_scope_digest
     OR g.source_intent_id IS DISTINCT FROM p_source_intent_id THEN RETURN false; END IF;
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = p_lease_id FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR l.grant_id <> g.grant_id OR l.incident_id <> g.incident_id OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' OR l.expires_at <= now_at THEN RETURN false; END IF;
  INSERT INTO public.production_capability_intents(intent_id,grant_id,lease_id,incident_id,owner_id,source_intent_id,replay_key,operation,scope_digest)
  VALUES (p_intent_id,p_grant_id,p_lease_id,g.incident_id,p_owner_id,p_source_intent_id,p_replay_key,p_operation,p_scope_digest) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('intent', p_intent_id, 'consumed', jsonb_build_object('grant_id', p_grant_id, 'lease_id', p_lease_id, 'owner_id', p_owner_id, 'operation', p_operation, 'scope_digest', p_scope_digest));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_record_receipt(p_receipt_id text, p_intent_id uuid, p_owner_id text, p_result text, p_detail_code text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE i public.production_capability_intents%ROWTYPE; expected_receipt_id text;
BEGIN
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_intent_id FOR SHARE;
  IF NOT FOUND OR p_receipt_id IS NULL OR p_receipt_id !~ '^ralph:production-capability:v1:[0-9a-f]{64}$'
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR i.owner_id <> p_owner_id OR p_result IS NULL OR p_result NOT IN ('success','failure','unknown','capability_unavailable','denied')
     OR (p_detail_code IS NOT NULL AND (length(p_detail_code) NOT BETWEEN 1 AND 128 OR p_detail_code !~ '^[a-z0-9_:-]+$')) THEN RETURN false; END IF;
  expected_receipt_id := 'ralph:production-capability:v1:' || encode(public.digest(pg_catalog.convert_to(concat_ws('|', 'ralph:production-capability:v1', i.incident_id::text, i.replay_key, p_result, coalesce(p_detail_code, '')), 'UTF8'), 'sha256'), 'hex');
  IF p_receipt_id <> expected_receipt_id THEN RETURN false; END IF;
  INSERT INTO public.production_capability_receipts(receipt_id,intent_id,result,detail_code) VALUES (p_receipt_id,p_intent_id,p_result,p_detail_code) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('receipt', NULL, 'recorded', jsonb_build_object('receipt_id', p_receipt_id, 'intent_id', p_intent_id, 'result', p_result, 'detail_code', p_detail_code));
  RETURN true;
END $$;

INSERT INTO public.production_capability_kill_switch(singleton,is_active) VALUES (true,true) ON CONFLICT DO NOTHING;
SELECT public.production_capability_audit_event('kill_switch', NULL, 'initialized', jsonb_build_object('is_active', true));

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_production_capability') THEN
    CREATE ROLE ralph_production_capability NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_production_executor') THEN
    CREATE ROLE ralph_production_executor NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
END $$;
ALTER ROLE ralph_production_capability NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE ralph_production_executor NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON TABLE public.production_capability_kill_switch, public.production_capability_issuer_config, public.production_capability_authorizations, public.production_capability_grants, public.production_capability_leases, public.production_capability_intents, public.production_capability_receipts, public.production_capability_audit FROM PUBLIC, ralph_production_capability;
REVOKE ALL ON FUNCTION public.production_capability_append_only(), public.production_capability_audit_event(text,uuid,text,jsonb), public.production_capability_register_issuer(text,bytea), public.production_capability_set_kill_switch(boolean), public.production_capability_record_preconditions(text,text,text,text[],text,timestamptz,text,integer,text,text,text,text), public.production_capability_verify_preconditions(text,text,text,text), public.production_capability_register_authorization(text,uuid,text,text,text,text,text,text), public.production_capability_issue_grant(uuid,uuid,text,text,text,text,text,timestamptz,timestamptz,text,bytea,text,text), public.production_capability_revoke_grant(uuid,text), public.production_capability_acquire_or_takeover_lease(uuid,uuid,text,timestamptz), public.production_capability_release_lease(uuid,text), public.production_capability_expire_lease(uuid,text), public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text), public.production_capability_record_receipt(text,uuid,text,text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.production_capability_record_receipt(text,uuid,text,text,text) FROM ralph_production_capability;
GRANT USAGE ON SCHEMA public TO ralph_production_capability, ralph_production_executor;
GRANT EXECUTE ON FUNCTION public.production_capability_verify_preconditions(text,text,text,text), public.production_capability_issue_grant(uuid,uuid,text,text,text,text,text,timestamptz,timestamptz,text,bytea,text,text), public.production_capability_revoke_grant(uuid,text), public.production_capability_acquire_or_takeover_lease(uuid,uuid,text,timestamptz), public.production_capability_release_lease(uuid,text), public.production_capability_expire_lease(uuid,text), public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text) TO ralph_production_capability;
GRANT EXECUTE ON FUNCTION public.production_capability_record_receipt(text,uuid,text,text,text) TO ralph_production_executor;
COMMIT;
