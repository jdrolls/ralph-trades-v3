-- #1616: durable, owner-issued, simulation-only attended-recovery grant registry.
--
-- Forward-only migration. Run as the PostgreSQL owner with psql -X -v ON_ERROR_STOP=1.
-- This registry authorizes only representations for SimRalph-Test; it contains
-- no execution endpoint and its initial kill switch is deliberately ON.
BEGIN;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS sim_recovery_kill_switch (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  is_active boolean NOT NULL DEFAULT true,
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO sim_recovery_kill_switch (singleton, is_active)
VALUES (true, true) ON CONFLICT (singleton) DO NOTHING;

CREATE TABLE IF NOT EXISTS sim_recovery_grants (
  grant_id uuid PRIMARY KEY,
  issuer_id text NOT NULL CHECK (issuer_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  issued_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL,
  account_id text NOT NULL DEFAULT 'SimRalph-Test' CHECK (account_id = 'SimRalph-Test'),
  incident_kind text NOT NULL CHECK (incident_kind IN ('ninjatrader_unhealthy', 'stale_tick_detected')),
  simulation_only boolean NOT NULL DEFAULT true CHECK (simulation_only),
  max_lease_seconds integer NOT NULL CHECK (max_lease_seconds BETWEEN 1 AND 300),
  scope_digest text GENERATED ALWAYS AS (encode(digest(account_id || '|' || incident_kind || '|' || simulation_only::text, 'sha256'), 'hex')) STORED,
  issuer_signature bytea NOT NULL CHECK (octet_length(issuer_signature) = 32),
  grant_state text NOT NULL DEFAULT 'active' CHECK (grant_state IN ('active', 'revoked')),
  revoked_at timestamptz,
  CHECK (expires_at > issued_at AND expires_at - issued_at <= interval '900 seconds'),
  CHECK ((grant_state = 'active' AND revoked_at IS NULL) OR (grant_state = 'revoked' AND revoked_at IS NOT NULL)),
  UNIQUE (grant_id, scope_digest)
);
CREATE INDEX IF NOT EXISTS idx_sim_recovery_grants_active_expiry
  ON sim_recovery_grants (expires_at) WHERE grant_state = 'active';

-- The owner provisions this table separately through an attended secret path.
-- No row is seeded: absent issuer configuration is an intentional default deny.
CREATE TABLE IF NOT EXISTS sim_recovery_issuer_config (
  issuer_id text PRIMARY KEY CHECK (issuer_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  issuer_secret bytea NOT NULL CHECK (octet_length(issuer_secret) >= 32),
  configured_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS sim_recovery_leases (
  lease_id uuid PRIMARY KEY,
  grant_id uuid NOT NULL,
  scope_digest text NOT NULL,
  holder_id text NOT NULL CHECK (holder_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  acquired_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL,
  lease_state text NOT NULL DEFAULT 'active' CHECK (lease_state IN ('active', 'released', 'expired')),
  released_at timestamptz,
  FOREIGN KEY (grant_id, scope_digest) REFERENCES sim_recovery_grants (grant_id, scope_digest),
  UNIQUE (lease_id, grant_id, scope_digest),
  CHECK (expires_at > acquired_at),
  CHECK ((lease_state = 'active' AND released_at IS NULL) OR (lease_state IN ('released', 'expired') AND released_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sim_recovery_one_active_lease
  ON sim_recovery_leases (grant_id) WHERE lease_state = 'active';
CREATE INDEX IF NOT EXISTS idx_sim_recovery_leases_active_expiry
  ON sim_recovery_leases (grant_id, expires_at) WHERE lease_state = 'active';

CREATE TABLE IF NOT EXISTS sim_recovery_intents (
  intent_id uuid PRIMARY KEY,
  grant_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  scope_digest text NOT NULL,
  step text NOT NULL CHECK (step IN ('visible_close', 'bounded_termination', 'normal_launch', 'readiness_verification', 'stabilization_proof', 'represented_resumption')),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512),
  idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[0-9a-f]{64}$'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  consumed_at timestamptz NOT NULL,
  FOREIGN KEY (lease_id, grant_id, scope_digest) REFERENCES sim_recovery_leases (lease_id, grant_id, scope_digest),
  UNIQUE (idempotency_key),
  UNIQUE (grant_id, step_idempotency_key),
  UNIQUE (intent_id, grant_id, lease_id, scope_digest, step_idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_sim_recovery_intents_grant_step ON sim_recovery_intents (grant_id, step_idempotency_key);

CREATE TABLE IF NOT EXISTS sim_recovery_receipts (
  receipt_id uuid PRIMARY KEY,
  intent_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  scope_digest text NOT NULL,
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512),
  observer_id text NOT NULL CHECK (observer_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  observed_at timestamptz NOT NULL,
  artifact_refs jsonb NOT NULL CHECK (jsonb_typeof(artifact_refs) = 'array' AND jsonb_array_length(artifact_refs) > 0),
  readiness_proof jsonb,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (intent_id, grant_id, lease_id, scope_digest, step_idempotency_key)
    REFERENCES sim_recovery_intents (intent_id, grant_id, lease_id, scope_digest, step_idempotency_key),
  UNIQUE (grant_id, step_idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_sim_recovery_receipts_grant_step ON sim_recovery_receipts (grant_id, step_idempotency_key);

CREATE TABLE IF NOT EXISTS sim_recovery_transitions (
  transition_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_kind text NOT NULL CHECK (entity_kind IN ('kill_switch', 'grant', 'lease', 'intent', 'receipt')),
  entity_id uuid,
  grant_id uuid REFERENCES sim_recovery_grants (grant_id),
  lease_id uuid REFERENCES sim_recovery_leases (lease_id),
  actor_id text NOT NULL CHECK (actor_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  transition_kind text NOT NULL CHECK (transition_kind IN ('insert', 'update')),
  before_state jsonb,
  after_state jsonb NOT NULL,
  occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS idx_sim_recovery_transitions_grant_time ON sim_recovery_transitions (grant_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_sim_recovery_transitions_lease_time ON sim_recovery_transitions (lease_id, occurred_at);

CREATE OR REPLACE FUNCTION sim_recovery_issue_grant(
  p_grant_id uuid, p_issuer_id text, p_issued_at timestamptz, p_expires_at timestamptz,
  p_incident_kind text, p_max_lease_seconds integer, p_signature bytea
) RETURNS TABLE (
  disposition text, denial_reason text, grant_id uuid, issuer_id text, issued_at timestamptz,
  expires_at timestamptz, incident_kind text, max_lease_seconds integer, scope_digest text, grant_state text
) LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $$
DECLARE configured_secret bytea;
DECLARE payload bytea;
BEGIN
  SELECT config.issuer_secret INTO configured_secret
    FROM sim_recovery_issuer_config AS config
    WHERE config.issuer_id = p_issuer_id;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, 'issuer_unconfigured'::text, NULL::uuid, NULL::text, NULL::timestamptz, NULL::timestamptz, NULL::text, NULL::integer, NULL::text, NULL::text;
    RETURN;
  END IF;
  payload := convert_to(concat_ws('|', p_grant_id::text, p_issuer_id,
    (extract(epoch FROM p_issued_at) * 1000000)::bigint::text,
    (extract(epoch FROM p_expires_at) * 1000000)::bigint::text,
    'SimRalph-Test', p_incident_kind, 'true', p_max_lease_seconds::text), 'UTF8');
  IF p_signature IS NULL OR hmac(payload, configured_secret, 'sha256') <> p_signature THEN
    RETURN QUERY SELECT 'denied'::text, 'forged_grant'::text, NULL::uuid, NULL::text, NULL::timestamptz, NULL::timestamptz, NULL::text, NULL::integer, NULL::text, NULL::text;
    RETURN;
  END IF;
  RETURN QUERY
    WITH inserted AS (
      INSERT INTO sim_recovery_grants (grant_id, issuer_id, issued_at, expires_at, incident_kind, max_lease_seconds, issuer_signature)
      VALUES (p_grant_id, p_issuer_id, p_issued_at, p_expires_at, p_incident_kind, p_max_lease_seconds, p_signature)
      ON CONFLICT (grant_id) DO NOTHING
      RETURNING sim_recovery_grants.*
    )
    SELECT 'issued'::text, NULL::text, inserted_grant.grant_id, inserted_grant.issuer_id,
      inserted_grant.issued_at, inserted_grant.expires_at, inserted_grant.incident_kind,
      inserted_grant.max_lease_seconds, inserted_grant.scope_digest, inserted_grant.grant_state
    FROM inserted AS inserted_grant
    UNION ALL
    SELECT 'duplicate'::text, NULL::text, NULL::uuid, NULL::text, NULL::timestamptz, NULL::timestamptz, NULL::text, NULL::integer, NULL::text, NULL::text
    WHERE NOT EXISTS (SELECT 1 FROM inserted);
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_step_key(p_grant_id uuid, p_step text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog, public AS $$
  SELECT p_grant_id::text || ':simralph-recovery-v2:' ||
    encode(digest(p_grant_id::text || ':' || p_step, 'sha256'), 'hex') || ':' || p_step
$$;

CREATE OR REPLACE FUNCTION sim_recovery_intent_key(p_intent_id uuid, p_grant_id uuid, p_step text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog, public AS $$
  SELECT encode(digest(p_intent_id::text || ':' || p_grant_id::text || ':' ||
    sim_recovery_step_key(p_grant_id, p_step), 'sha256'), 'hex')
$$;

-- This helper locks the authoritative grant and kill-switch rows.  It is not
-- granted to the writer role; all mutation entrypoints below invoke it under
-- the migration owner, so application SQL cannot skip a safety check.
CREATE OR REPLACE FUNCTION sim_recovery_authorize_active_grant(p_grant_id uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE grant_row sim_recovery_grants%ROWTYPE;
DECLARE kill_active boolean;
BEGIN
  SELECT * INTO grant_row FROM sim_recovery_grants WHERE grant_id = p_grant_id FOR UPDATE;
  IF NOT FOUND THEN RETURN 'unknown_grant'; END IF;
  SELECT is_active INTO kill_active FROM sim_recovery_kill_switch WHERE singleton = true FOR UPDATE;
  IF NOT FOUND OR kill_active THEN RETURN 'kill_switch_active'; END IF;
  IF grant_row.grant_state = 'revoked' THEN RETURN 'revoked_grant'; END IF;
  IF grant_row.expires_at <= clock_timestamp() THEN RETURN 'expired_grant'; END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_set_kill_switch(p_active boolean)
RETURNS TABLE (disposition text, denial_reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
  IF p_active IS NULL THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  UPDATE sim_recovery_kill_switch SET is_active = p_active, changed_at = clock_timestamp() WHERE singleton = true;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
  ELSE
    RETURN QUERY SELECT 'recorded'::text, NULL::text;
  END IF;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_revoke_grant(p_grant_id uuid)
RETURNS TABLE (disposition text, denial_reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
  IF p_grant_id IS NULL THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  UPDATE sim_recovery_grants SET grant_state = 'revoked', revoked_at = clock_timestamp()
    WHERE grant_id = p_grant_id AND grant_state = 'active';
  IF FOUND THEN
    RETURN QUERY SELECT 'recorded'::text, NULL::text;
  ELSIF EXISTS (SELECT 1 FROM sim_recovery_grants WHERE grant_id = p_grant_id) THEN
    RETURN QUERY SELECT 'duplicate'::text, NULL::text;
  ELSE
    RETURN QUERY SELECT 'denied'::text, 'unknown_grant'::text;
  END IF;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_acquire_lease(p_grant_id uuid, p_holder_id text, p_ttl_seconds integer)
RETURNS TABLE (
  disposition text, denial_reason text, lease_id uuid, grant_id uuid, scope_digest text,
  holder_id text, acquired_at timestamptz, expires_at timestamptz, lease_state text
) LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE denial text;
DECLARE active_lease sim_recovery_leases%ROWTYPE;
BEGIN
  IF p_grant_id IS NULL OR p_holder_id IS NULL OR p_holder_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_ttl_seconds IS NULL OR p_ttl_seconds NOT BETWEEN 1 AND 300 THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text, NULL::uuid, NULL::uuid, NULL::text, NULL::text, NULL::timestamptz, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;
  denial := sim_recovery_authorize_active_grant(p_grant_id);
  IF denial IS NOT NULL THEN
    RETURN QUERY SELECT 'denied'::text, denial, NULL::uuid, NULL::uuid, NULL::text, NULL::text, NULL::timestamptz, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;
  SELECT * INTO active_lease
    FROM sim_recovery_leases AS existing_lease
    WHERE existing_lease.grant_id = p_grant_id AND existing_lease.lease_state = 'active'
    FOR UPDATE;
  IF FOUND THEN
    IF active_lease.expires_at <= clock_timestamp() THEN
      UPDATE sim_recovery_leases AS expired_lease
        SET lease_state = 'expired', released_at = clock_timestamp()
        WHERE expired_lease.lease_id = active_lease.lease_id;
    ELSE
      RETURN QUERY SELECT 'busy'::text, NULL::text, NULL::uuid, NULL::uuid, NULL::text, NULL::text, NULL::timestamptz, NULL::timestamptz, NULL::text;
      RETURN;
    END IF;
  END IF;
  RETURN QUERY
    INSERT INTO sim_recovery_leases AS new_lease (lease_id, grant_id, scope_digest, holder_id, expires_at)
    SELECT gen_random_uuid(), active_grant.grant_id, active_grant.scope_digest, p_holder_id,
      LEAST(active_grant.expires_at, clock_timestamp() + p_ttl_seconds * interval '1 second')
    FROM sim_recovery_grants AS active_grant
    WHERE active_grant.grant_id = p_grant_id
    RETURNING 'acquired'::text, NULL::text, new_lease.lease_id, new_lease.grant_id,
      new_lease.scope_digest, new_lease.holder_id, new_lease.acquired_at,
      new_lease.expires_at, new_lease.lease_state;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_release_lease(p_lease_id uuid, p_holder_id text)
RETURNS TABLE (disposition text, denial_reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE lease_row sim_recovery_leases%ROWTYPE;
BEGIN
  IF p_lease_id IS NULL OR p_holder_id IS NULL OR p_holder_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  SELECT * INTO lease_row FROM sim_recovery_leases WHERE lease_id = p_lease_id FOR UPDATE;
  IF NOT FOUND THEN RETURN QUERY SELECT 'denied'::text, 'unknown_lease'::text;
  ELSIF lease_row.holder_id <> p_holder_id THEN RETURN QUERY SELECT 'denied'::text, 'lease_holder_mismatch'::text;
  ELSIF lease_row.lease_state <> 'active' THEN RETURN QUERY SELECT 'duplicate'::text, NULL::text;
  ELSE
    UPDATE sim_recovery_leases SET lease_state = 'released', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
    RETURN QUERY SELECT 'released'::text, NULL::text;
  END IF;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_consume_intent(
  p_intent_id uuid, p_grant_id uuid, p_lease_id uuid, p_holder_id text, p_step text
) RETURNS TABLE (disposition text, denial_reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE denial text;
DECLARE lease_row sim_recovery_leases%ROWTYPE;
DECLARE step_ordinal integer;
DECLARE required_step text;
DECLARE i integer;
BEGIN
  IF p_intent_id IS NULL OR p_grant_id IS NULL OR p_lease_id IS NULL
     OR p_holder_id IS NULL OR p_holder_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_step IS NULL OR p_step NOT IN ('visible_close', 'bounded_termination', 'normal_launch', 'readiness_verification', 'stabilization_proof', 'represented_resumption') THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  denial := sim_recovery_authorize_active_grant(p_grant_id);
  IF denial IS NOT NULL THEN RETURN QUERY SELECT 'denied'::text, denial; RETURN; END IF;
  SELECT * INTO lease_row FROM sim_recovery_leases WHERE lease_id = p_lease_id FOR UPDATE;
  IF NOT FOUND OR lease_row.grant_id <> p_grant_id THEN RETURN QUERY SELECT 'denied'::text, 'unknown_lease'::text; RETURN; END IF;
  IF lease_row.holder_id <> p_holder_id THEN RETURN QUERY SELECT 'denied'::text, 'lease_holder_mismatch'::text; RETURN; END IF;
  IF lease_row.lease_state <> 'active' THEN RETURN QUERY SELECT 'denied'::text, 'lease_not_active'::text; RETURN; END IF;
  IF lease_row.expires_at <= clock_timestamp() THEN
    UPDATE sim_recovery_leases SET lease_state = 'expired', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
    RETURN QUERY SELECT 'denied'::text, 'expired_lease'::text;
    RETURN;
  END IF;
  step_ordinal := array_position(ARRAY['visible_close','bounded_termination','normal_launch','readiness_verification','stabilization_proof','represented_resumption'], p_step);
  FOR i IN 1..step_ordinal - 1 LOOP
    required_step := (ARRAY['visible_close','bounded_termination','normal_launch','readiness_verification','stabilization_proof','represented_resumption'])[i];
    IF NOT EXISTS (SELECT 1 FROM sim_recovery_receipts WHERE grant_id = p_grant_id AND step_idempotency_key = sim_recovery_step_key(p_grant_id, required_step)) THEN
      RETURN QUERY SELECT 'denied'::text, 'prerequisite_incomplete'::text;
      RETURN;
    END IF;
  END LOOP;
  INSERT INTO sim_recovery_intents (intent_id, grant_id, lease_id, scope_digest, step, step_idempotency_key, idempotency_key, consumed_at)
    SELECT p_intent_id, p_grant_id, p_lease_id, scope_digest, p_step,
      sim_recovery_step_key(p_grant_id, p_step), sim_recovery_intent_key(p_intent_id, p_grant_id, p_step), clock_timestamp()
    FROM sim_recovery_leases WHERE lease_id = p_lease_id
    ON CONFLICT DO NOTHING;
  IF FOUND THEN RETURN QUERY SELECT 'represented'::text, NULL::text;
  ELSE RETURN QUERY SELECT 'denied'::text, 'duplicate_intent'::text;
  END IF;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_record_receipt(
  p_receipt_id uuid, p_grant_id uuid, p_lease_id uuid, p_observer_id text, p_step text,
  p_observed_at timestamptz, p_artifact_refs jsonb, p_readiness_proof jsonb
) RETURNS TABLE (disposition text, denial_reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE denial text;
DECLARE lease_row sim_recovery_leases%ROWTYPE;
DECLARE intent_row sim_recovery_intents%ROWTYPE;
DECLARE required_fields text[] := ARRAY['process_present','control_center_visible','addon_loaded','account_connected','fresh_feed','heartbeat_fresh','copier_ready'];
DECLARE field_name text;
BEGIN
  IF p_receipt_id IS NULL OR p_grant_id IS NULL OR p_lease_id IS NULL OR p_observer_id IS NULL OR p_observer_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_step IS NULL OR p_step NOT IN ('visible_close', 'bounded_termination', 'normal_launch', 'readiness_verification', 'stabilization_proof', 'represented_resumption')
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp() OR p_observed_at < clock_timestamp() - interval '300 seconds'
     OR p_artifact_refs IS NULL OR jsonb_typeof(p_artifact_refs) <> 'array'
     OR (
       CASE WHEN jsonb_typeof(p_artifact_refs) = 'array' THEN
         jsonb_array_length(p_artifact_refs) = 0 OR EXISTS (
           SELECT 1 FROM jsonb_array_elements(p_artifact_refs) AS ref
           WHERE jsonb_typeof(ref) <> 'string' OR length(ref #>> '{}') NOT BETWEEN 1 AND 512 OR ref #>> '{}' <> btrim(ref #>> '{}')
         )
       ELSE false
       END
     ) THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  IF (p_step IN ('visible_close', 'bounded_termination', 'normal_launch', 'represented_resumption') AND p_readiness_proof IS NOT NULL)
     OR (p_step IN ('readiness_verification', 'stabilization_proof') AND jsonb_typeof(p_readiness_proof) <> 'object') THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  FOREACH field_name IN ARRAY required_fields LOOP
    IF p_step IN ('readiness_verification', 'stabilization_proof') AND p_readiness_proof ->> field_name <> 'true' THEN
      RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
      RETURN;
    END IF;
  END LOOP;
  IF p_step = 'stabilization_proof' AND p_readiness_proof ->> 'stabilized' <> 'true' THEN
    RETURN QUERY SELECT 'denied'::text, 'invalid_boundary'::text;
    RETURN;
  END IF;
  denial := sim_recovery_authorize_active_grant(p_grant_id);
  IF denial IS NOT NULL THEN RETURN QUERY SELECT 'denied'::text, denial; RETURN; END IF;
  SELECT * INTO lease_row FROM sim_recovery_leases WHERE lease_id = p_lease_id FOR UPDATE;
  IF NOT FOUND OR lease_row.grant_id <> p_grant_id THEN RETURN QUERY SELECT 'denied'::text, 'unknown_lease'::text; RETURN; END IF;
  IF lease_row.holder_id <> p_observer_id THEN RETURN QUERY SELECT 'denied'::text, 'receipt_holder_mismatch'::text; RETURN; END IF;
  IF lease_row.lease_state <> 'active' THEN RETURN QUERY SELECT 'denied'::text, 'lease_not_active'::text; RETURN; END IF;
  IF lease_row.expires_at <= clock_timestamp() THEN
    UPDATE sim_recovery_leases SET lease_state = 'expired', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
    RETURN QUERY SELECT 'denied'::text, 'expired_lease'::text;
    RETURN;
  END IF;
  SELECT * INTO intent_row FROM sim_recovery_intents
    WHERE grant_id = p_grant_id AND lease_id = p_lease_id AND step_idempotency_key = sim_recovery_step_key(p_grant_id, p_step) AND consumed_at IS NOT NULL FOR UPDATE;
  IF NOT FOUND THEN RETURN QUERY SELECT 'denied'::text, 'intent_not_consumed'::text; RETURN; END IF;
  INSERT INTO sim_recovery_receipts (receipt_id, intent_id, grant_id, lease_id, scope_digest, step_idempotency_key, observer_id, observed_at, artifact_refs, readiness_proof)
    SELECT p_receipt_id, intent_row.intent_id, p_grant_id, p_lease_id, scope_digest, sim_recovery_step_key(p_grant_id, p_step),
      p_observer_id, p_observed_at, p_artifact_refs, p_readiness_proof
    FROM sim_recovery_leases WHERE lease_id = p_lease_id
    ON CONFLICT DO NOTHING;
  IF FOUND THEN RETURN QUERY SELECT 'recorded'::text, NULL::text;
  ELSE RETURN QUERY SELECT 'denied'::text, 'duplicate_receipt'::text;
  END IF;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_validate_lease() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $$
DECLARE grant_row sim_recovery_grants%ROWTYPE;
BEGIN
  SELECT * INTO grant_row FROM sim_recovery_grants WHERE grant_id = NEW.grant_id FOR SHARE;
  IF NOT FOUND OR grant_row.scope_digest <> NEW.scope_digest OR grant_row.grant_state <> 'active' THEN
    RAISE EXCEPTION 'lease must reference an active matching simulation grant';
  END IF;
  IF NEW.expires_at > grant_row.expires_at OR NEW.expires_at - NEW.acquired_at > (grant_row.max_lease_seconds * interval '1 second') THEN
    RAISE EXCEPTION 'lease exceeds its owner-issued grant bound';
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_validate_intent() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $$
DECLARE lease_row sim_recovery_leases%ROWTYPE;
BEGIN
  SELECT * INTO lease_row FROM sim_recovery_leases WHERE lease_id = NEW.lease_id FOR SHARE;
  IF NOT FOUND OR lease_row.grant_id <> NEW.grant_id OR lease_row.scope_digest <> NEW.scope_digest THEN
    RAISE EXCEPTION 'intent must bind its exact durable lease and scope';
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_validate_receipt() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $$
DECLARE lease_holder text;
BEGIN
  SELECT holder_id INTO lease_holder FROM sim_recovery_leases WHERE lease_id = NEW.lease_id FOR SHARE;
  IF NOT FOUND OR lease_holder <> NEW.observer_id THEN
    RAISE EXCEPTION 'receipt observer must exactly match acquired lease holder';
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_append_only() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $$
BEGIN
  RAISE EXCEPTION 'sim recovery records are append-only; use state transitions';
END $$;

CREATE OR REPLACE FUNCTION sim_recovery_audit_transition() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $$
-- The client-controlled ralph.sim_recovery_actor setting is only an
-- application label and can be forged by any database session.  Record the
-- authenticated PostgreSQL principal instead, so the append-only journal is
-- durable evidence of who actually invoked each SECURITY DEFINER entrypoint.
DECLARE actor text := session_user;
DECLARE kind text := CASE TG_TABLE_NAME WHEN 'sim_recovery_kill_switch' THEN 'kill_switch' WHEN 'sim_recovery_grants' THEN 'grant' WHEN 'sim_recovery_leases' THEN 'lease' WHEN 'sim_recovery_intents' THEN 'intent' WHEN 'sim_recovery_receipts' THEN 'receipt' END;
DECLARE new_state jsonb := to_jsonb(NEW);
DECLARE old_state jsonb := CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE NULL END;
BEGIN
  -- Trigger rows have different shapes.  Extract identifiers from the JSON row
  -- only for entity kinds that define them; never dereference a missing NEW field.
  INSERT INTO sim_recovery_transitions (entity_kind, entity_id, grant_id, lease_id, actor_id, transition_kind, before_state, after_state)
  VALUES (kind,
    CASE kind
      WHEN 'grant' THEN NULLIF(new_state ->> 'grant_id', '')::uuid
      WHEN 'lease' THEN NULLIF(new_state ->> 'lease_id', '')::uuid
      WHEN 'intent' THEN NULLIF(new_state ->> 'intent_id', '')::uuid
      WHEN 'receipt' THEN NULLIF(new_state ->> 'receipt_id', '')::uuid
      ELSE NULL
    END,
    CASE WHEN kind IN ('grant', 'lease', 'intent', 'receipt') AND new_state ? 'grant_id'
      THEN NULLIF(new_state ->> 'grant_id', '')::uuid ELSE NULL END,
    CASE WHEN kind IN ('lease', 'intent', 'receipt') AND new_state ? 'lease_id'
      THEN NULLIF(new_state ->> 'lease_id', '')::uuid ELSE NULL END,
    actor, lower(TG_OP), old_state, new_state);
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS sim_recovery_leases_validate ON sim_recovery_leases;
CREATE TRIGGER sim_recovery_leases_validate BEFORE INSERT OR UPDATE ON sim_recovery_leases FOR EACH ROW EXECUTE FUNCTION sim_recovery_validate_lease();
DROP TRIGGER IF EXISTS sim_recovery_intents_validate ON sim_recovery_intents;
CREATE TRIGGER sim_recovery_intents_validate BEFORE INSERT OR UPDATE ON sim_recovery_intents FOR EACH ROW EXECUTE FUNCTION sim_recovery_validate_intent();
DROP TRIGGER IF EXISTS sim_recovery_receipts_validate ON sim_recovery_receipts;
CREATE TRIGGER sim_recovery_receipts_validate BEFORE INSERT OR UPDATE ON sim_recovery_receipts FOR EACH ROW EXECUTE FUNCTION sim_recovery_validate_receipt();

DO $$ DECLARE relation_name text; BEGIN
  FOREACH relation_name IN ARRAY ARRAY['sim_recovery_kill_switch','sim_recovery_grants','sim_recovery_leases','sim_recovery_intents','sim_recovery_receipts'] LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS sim_recovery_%s_audit ON %I', relation_name, relation_name);
    EXECUTE format('CREATE TRIGGER sim_recovery_%s_audit AFTER INSERT OR UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION sim_recovery_audit_transition()', relation_name, relation_name);
    EXECUTE format('DROP TRIGGER IF EXISTS sim_recovery_%s_no_delete ON %I', relation_name, relation_name);
    EXECUTE format('CREATE TRIGGER sim_recovery_%s_no_delete BEFORE DELETE ON %I FOR EACH ROW EXECUTE FUNCTION sim_recovery_append_only()', relation_name, relation_name);
  END LOOP;
END $$;
DROP TRIGGER IF EXISTS sim_recovery_transitions_no_mutation ON sim_recovery_transitions;
CREATE TRIGGER sim_recovery_transitions_no_mutation BEFORE UPDATE OR DELETE ON sim_recovery_transitions FOR EACH ROW EXECUTE FUNCTION sim_recovery_append_only();

-- DCL: the dedicated writer is deliberately not a table owner and cannot write
-- any table directly.  All mutations are owner-owned SECURITY DEFINER routines;
-- this makes the trigger's insert into the transition journal the only writer
-- path available to the application role.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_sim_recovery') THEN
    CREATE ROLE ralph_sim_recovery NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
  END IF;
  IF current_user = 'ralph_sim_recovery'
     OR EXISTS (
       SELECT 1 FROM pg_class c
       WHERE c.relname IN ('sim_recovery_kill_switch','sim_recovery_grants','sim_recovery_issuer_config','sim_recovery_leases','sim_recovery_intents','sim_recovery_receipts','sim_recovery_transitions')
         AND pg_has_role('ralph_sim_recovery', c.relowner, 'MEMBER')
     ) THEN
    RAISE EXCEPTION 'ralph_sim_recovery must not own or inherit an owner of simulation recovery tables';
  END IF;
END $$;
REVOKE ALL ON TABLE sim_recovery_kill_switch, sim_recovery_grants, sim_recovery_issuer_config, sim_recovery_leases, sim_recovery_intents, sim_recovery_receipts, sim_recovery_transitions FROM PUBLIC, ralph_sim_recovery;
REVOKE ALL ON FUNCTION sim_recovery_step_key(uuid, text), sim_recovery_intent_key(uuid, uuid, text), sim_recovery_authorize_active_grant(uuid),
  sim_recovery_issue_grant(uuid, text, timestamptz, timestamptz, text, integer, bytea), sim_recovery_set_kill_switch(boolean),
  sim_recovery_revoke_grant(uuid), sim_recovery_acquire_lease(uuid, text, integer), sim_recovery_release_lease(uuid, text),
  sim_recovery_consume_intent(uuid, uuid, uuid, text, text), sim_recovery_record_receipt(uuid, uuid, uuid, text, text, timestamptz, jsonb, jsonb),
  sim_recovery_validate_lease(), sim_recovery_validate_intent(), sim_recovery_validate_receipt(), sim_recovery_append_only(), sim_recovery_audit_transition()
  FROM PUBLIC, ralph_sim_recovery;
GRANT USAGE ON SCHEMA public TO ralph_sim_recovery;
GRANT EXECUTE ON FUNCTION sim_recovery_issue_grant(uuid, text, timestamptz, timestamptz, text, integer, bytea),
  sim_recovery_set_kill_switch(boolean), sim_recovery_revoke_grant(uuid), sim_recovery_acquire_lease(uuid, text, integer),
  sim_recovery_release_lease(uuid, text), sim_recovery_consume_intent(uuid, uuid, uuid, text, text),
  sim_recovery_record_receipt(uuid, uuid, uuid, text, text, timestamptz, jsonb, jsonb)
  TO ralph_sim_recovery;

COMMIT;
