-- Reviewed durable registry for typed operational capability only.
-- Forward-only. The migration input must be piped to the explicitly trusted
-- postgres owner; it is not a shell-local -f path on the target host:
-- cat scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql | \
--   sudo -n -u postgres psql -X -v ON_ERROR_STOP=1 -v expected_database=ralph \
--   -v capability_owner_role=postgres -v runtime_role=ralph \
--   -U postgres -d ralph -f -
-- The owner must be postgres or a pre-provisioned role with CREATEROLE and all
-- required DDL/extension privileges; runtime role ralph remains unprivileged.
-- No issuer secret or capability grant is seeded. This creates no executor.
\set ON_ERROR_STOP on
-- Read-only identity probe: all role/database bindings are mandatory. Refuse
-- to run as the application/bootstrap role. The owner may be the explicitly
-- trusted postgres migration identity or a separately provisioned non-superuser
-- owner with only the DDL privileges this migration needs; runtime callers must
-- remain a distinct, unprivileged non-superuser role.
SELECT current_database() AS capability_migration_database,
       current_user AS capability_migration_user,
       session_user AS capability_migration_session_user,
       inet_server_addr() AS capability_migration_server,
       current_setting('port') AS capability_migration_port;
\if :{?expected_database}
SELECT current_database() = :'expected_database' AS capability_database_matches \gset capability_probe_
\if :capability_probe_capability_database_matches
\else
\echo 'wrong database for production capability migration'
DO $$ BEGIN RAISE EXCEPTION 'wrong database for production capability migration'; END $$;
\endif
\else
\echo 'expected_database is mandatory for production capability migration'
DO $$ BEGIN RAISE EXCEPTION 'expected_database is mandatory for production capability migration'; END $$;
\endif
\if :{?capability_owner_role}
\if :{?runtime_role}
SELECT current_user = :'capability_owner_role'
   AND session_user = current_user
   AND current_user <> :'runtime_role'
   AND EXISTS (
     SELECT 1 FROM pg_roles
      WHERE rolname = current_user
        AND (rolsuper OR rolcreaterole)
   )
   -- The production application identity is canonical. A caller cannot
   -- select a harmless alias and thereby skip ralph's closure checks.
   AND :'runtime_role' = 'ralph'
   AND EXISTS (
     SELECT 1 FROM pg_roles
      WHERE rolname = 'ralph' AND rolsuper = false
        AND rolcreatedb = false AND rolcreaterole = false
        AND rolreplication = false AND rolbypassrls = false
   )
   AND NOT EXISTS (
     SELECT 1 FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba
      WHERE d.datname = current_database() AND r.rolname IN (:'runtime_role', 'ralph')
   )
   -- Always walk the canonical ralph role, including every transitive
   -- membership. The runtime_role variable is constrained above and is
   -- never allowed to choose which role receives this security check.
   AND NOT EXISTS (
     WITH RECURSIVE runtime_role_closure(role_oid) AS (
       SELECT oid FROM pg_roles WHERE rolname = 'ralph'
       UNION
       SELECT membership.roleid
         FROM pg_auth_members membership
         JOIN runtime_role_closure reachable ON reachable.role_oid = membership.member
     )
     SELECT 1
       FROM runtime_role_closure reachable
       JOIN pg_roles reachable_role ON reachable_role.oid = reachable.role_oid
      WHERE reachable_role.rolname = :'capability_owner_role'
         OR reachable_role.rolsuper
         OR reachable_role.rolcreatedb
         OR reachable_role.rolcreaterole
         OR reachable_role.rolreplication
         OR reachable_role.rolbypassrls
         OR reachable_role.rolname IN (
              'pg_database_owner', 'pg_read_all_data', 'pg_write_all_data',
              'pg_read_all_settings', 'pg_read_all_stats', 'pg_monitor',
              'pg_read_server_files', 'pg_write_server_files',
              'pg_execute_server_program', 'pg_signal_backend',
              'pg_checkpoint', 'pg_use_reserved_connections',
              'pg_create_subscription', 'pg_maintain'
            )
   )
   AS capability_role_boundary_matches \gset capability_probe_
\if :capability_probe_capability_role_boundary_matches
\else
\echo 'migration requires an explicitly trusted owner distinct from an unprivileged runtime role'
DO $$ BEGIN RAISE EXCEPTION 'migration role boundary is invalid'; END $$;
\endif
\else
\echo 'runtime_role is mandatory for production capability migration'
DO $$ BEGIN RAISE EXCEPTION 'runtime_role is mandatory for production capability migration'; END $$;
\endif
\else
\echo 'capability_owner_role is mandatory for production capability migration'
DO $$ BEGIN RAISE EXCEPTION 'capability_owner_role is mandatory for production capability migration'; END $$;
\endif
BEGIN;
-- Fail closed on a drifted role boundary before creating any capability object.
-- Existing memberships or direct ACLs mean an account could SET ROLE or invoke
-- a capability through an inherited/direct privilege; remediation is explicit,
-- never silently normalized by this migration.
DO $$
DECLARE protected_oid oid; role_name text;
BEGIN
  FOREACH role_name IN ARRAY ARRAY['ralph_production_capability', 'ralph_production_executor'] LOOP
    SELECT oid INTO protected_oid FROM pg_roles WHERE rolname = role_name;
    IF protected_oid IS NOT NULL AND EXISTS (
      SELECT 1 FROM pg_auth_members
       WHERE roleid = protected_oid OR member = protected_oid
    ) THEN
      RAISE EXCEPTION 'protected capability role % has pre-existing role membership', role_name;
    END IF;
    IF protected_oid IS NOT NULL AND EXISTS (
      SELECT 1 FROM pg_roles
       WHERE oid = protected_oid
         AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolinherit
              OR rolreplication OR rolbypassrls OR rolcanlogin)
    ) THEN
      RAISE EXCEPTION 'protected capability role % has unsafe role attributes', role_name;
    END IF;
    IF protected_oid IS NOT NULL AND (
      EXISTS (SELECT 1 FROM pg_class c WHERE c.relowner = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_proc p WHERE p.proowner = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspowner = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a WHERE a.grantee = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a WHERE a.grantee = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) a WHERE a.grantee = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_attribute column_acl CROSS JOIN LATERAL aclexplode(column_acl.attacl) a WHERE a.grantee = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_default_acl d WHERE d.defaclrole = protected_oid)
      OR EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a WHERE a.grantee = protected_oid)
    ) THEN
      RAISE EXCEPTION 'protected capability role % has pre-existing direct object privileges', role_name;
    END IF;
  END LOOP;
END $$;
-- pgcrypto may already be installed in an administrator-selected schema. If
-- absent, install it in our private schema, then generate fixed-search-path
-- wrappers against the actual extension schema. Never assume the extension
-- functions live in any particular application schema.
CREATE SCHEMA IF NOT EXISTS production_capability_crypto;
DO $$
DECLARE crypto_schema text;
BEGIN
  SELECT n.nspname INTO crypto_schema
    FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
   WHERE e.extname = 'pgcrypto';
  IF crypto_schema IS NULL THEN
    EXECUTE 'CREATE EXTENSION pgcrypto WITH SCHEMA production_capability_crypto';
    SELECT n.nspname INTO crypto_schema
      FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
     WHERE e.extname = 'pgcrypto';
  END IF;
  IF crypto_schema IS NULL
     OR NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = crypto_schema AND p.proname = 'hmac')
     OR NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = crypto_schema AND p.proname = 'digest') THEN
    RAISE EXCEPTION 'pgcrypto hmac/digest functions are unavailable in the installed extension schema';
  END IF;
  EXECUTE format($fn$
    CREATE OR REPLACE FUNCTION public.production_capability_crypto_hmac(p_data bytea, p_key bytea)
    RETURNS bytea LANGUAGE sql IMMUTABLE STRICT
    SET search_path = pg_catalog, %I
    AS 'SELECT hmac(p_data, p_key, ''sha256'')'
  $fn$, crypto_schema);
  EXECUTE format($fn$
    CREATE OR REPLACE FUNCTION public.production_capability_crypto_digest(p_data bytea)
    RETURNS bytea LANGUAGE sql IMMUTABLE STRICT
    SET search_path = pg_catalog, %I
    AS 'SELECT digest(p_data, ''sha256'')'
  $fn$, crypto_schema);
END $$;
SET search_path TO pg_catalog;

-- Canonical scope is stored alongside its digest. The digest remains part of
-- the signed replay vector, while exact JSON equality binds post-action proof
-- to the authorized target rather than trusting a caller-supplied digest.
CREATE OR REPLACE FUNCTION public.production_capability_scope_string_is_safe(p_value text)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
  SELECT p_value IS NULL
     OR (length(p_value) BETWEEN 1 AND 256
         AND btrim(p_value) = p_value
         AND position('*' in p_value) = 0
         AND position(';' in p_value) = 0
         AND position('=' in p_value) = 0
         AND position(chr(10) in p_value) = 0
         AND position(chr(13) in p_value) = 0
         AND position(chr(92) in p_value) = 0
         AND position(chr(96) in p_value) = 0
         AND position('$' in p_value) = 0
         AND position('&' in p_value) = 0
         AND position('|' in p_value) = 0
         AND position('<' in p_value) = 0
         AND position('>' in p_value) = 0)
$$;

CREATE OR REPLACE FUNCTION public.production_capability_scope_is_canonical(p_scope jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
  SELECT COALESCE(jsonb_typeof(p_scope) = 'object'
     AND (SELECT count(*) FROM jsonb_object_keys(p_scope)) = 9
     AND p_scope ?& ARRAY['host','account_id','instrument','order_id','copier_id','quantity','feed','side','provider']
     AND (jsonb_typeof(p_scope->'quantity') = 'null'
          OR (jsonb_typeof(p_scope->'quantity') = 'number'
              AND p_scope->>'quantity' ~ '^[0-9]+$'
              AND (p_scope->>'quantity')::numeric <= 2147483647))
     AND jsonb_typeof(p_scope->'host') IN ('string','null')
     AND jsonb_typeof(p_scope->'account_id') IN ('string','null')
     AND jsonb_typeof(p_scope->'instrument') IN ('string','null')
     AND jsonb_typeof(p_scope->'order_id') IN ('string','null')
     AND jsonb_typeof(p_scope->'copier_id') IN ('string','null')
     AND jsonb_typeof(p_scope->'feed') IN ('string','null')
     AND jsonb_typeof(p_scope->'side') IN ('string','null')
     AND jsonb_typeof(p_scope->'provider') IN ('string','null')
     AND public.production_capability_scope_string_is_safe(p_scope->>'host')
     AND public.production_capability_scope_string_is_safe(p_scope->>'account_id')
     AND public.production_capability_scope_string_is_safe(p_scope->>'instrument')
     AND public.production_capability_scope_string_is_safe(p_scope->>'order_id')
     AND public.production_capability_scope_string_is_safe(p_scope->>'copier_id')
     AND public.production_capability_scope_string_is_safe(p_scope->>'feed')
     AND public.production_capability_scope_string_is_safe(p_scope->>'side')
     AND public.production_capability_scope_string_is_safe(p_scope->>'provider'), false)
$$;

CREATE OR REPLACE FUNCTION public.production_capability_scope_digest(p_scope jsonb)
RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
  SELECT encode(public.production_capability_crypto_digest(convert_to(concat(
    '{"account_id":', (p_scope->'account_id')::text,
    ',"copier_id":', (p_scope->'copier_id')::text,
    ',"feed":', (p_scope->'feed')::text,
    ',"host":', (p_scope->'host')::text,
    ',"instrument":', (p_scope->'instrument')::text,
    ',"order_id":', (p_scope->'order_id')::text,
    ',"provider":', (p_scope->'provider')::text,
    ',"quantity":', (p_scope->'quantity')::text,
    ',"side":', (p_scope->'side')::text,
    '}'), 'UTF8')), 'hex')
  WHERE public.production_capability_scope_is_canonical(p_scope)
$$;

CREATE OR REPLACE FUNCTION public.production_capability_scope_matches_operation(p_operation text, p_scope jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
  SELECT COALESCE(public.production_capability_scope_is_canonical(p_scope)
     AND (
       (p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
        AND p_scope->>'host' IS NULL AND p_scope->>'provider' IS NULL
        AND p_scope->>'account_id' IS NOT NULL AND p_scope->>'instrument' IS NOT NULL
        AND p_scope->>'feed' IS NULL AND p_scope->>'copier_id' IS NULL
        AND p_scope->>'quantity' ~ '^[1-9][0-9]*$'
        AND ((p_operation = 'broker_place_order' AND p_scope->>'side' IN ('buy','sell'))
             OR (p_operation <> 'broker_place_order' AND p_scope->>'side' IS NULL))
        AND (p_operation = 'broker_close_order') = (p_scope->>'order_id' IS NOT NULL))
       OR
       (p_operation IN ('provider_stop','provider_start','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate')
        AND p_scope->>'host' IS NOT NULL AND p_scope->>'account_id' IS NULL
        AND p_scope->>'instrument' IS NULL AND p_scope->>'order_id' IS NULL
        AND p_scope->>'copier_id' IS NULL AND p_scope->>'feed' IS NULL
        AND p_scope->>'quantity' IS NULL AND p_scope->>'side' IS NULL
        AND ((p_operation IN ('provider_stop','provider_start') AND p_scope->>'provider' = 'ninjatrader')
             OR (p_operation NOT IN ('provider_stop','provider_start') AND p_scope->>'provider' IS NULL)))
       OR
       (p_operation IN ('provider_reconnect','copier_contain','copier_resume')
        AND p_scope->>'host' IS NULL AND p_scope->>'instrument' IS NOT NULL
        AND p_scope->>'feed' IS NOT NULL AND p_scope->>'account_id' IS NULL
        AND p_scope->>'order_id' IS NULL AND p_scope->>'copier_id' IS NULL
        AND p_scope->>'quantity' IS NULL AND p_scope->>'side' IS NULL
        AND p_scope->>'provider' IS NULL)
       OR
       (p_operation = 'copier_repair'
        AND p_scope->>'host' IS NULL AND p_scope->>'copier_id' IS NOT NULL
        AND p_scope->>'account_id' IS NULL AND p_scope->>'instrument' IS NULL
        AND p_scope->>'order_id' IS NULL AND p_scope->>'feed' IS NULL
        AND p_scope->>'quantity' IS NULL AND p_scope->>'side' IS NULL
        AND p_scope->>'provider' IS NULL)
     ), false)
$$;

CREATE OR REPLACE FUNCTION public.production_capability_expected_postcondition(p_operation text)
RETURNS text LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
  SELECT CASE p_operation
    WHEN 'provider_stop' THEN 'provider_stopped'
    WHEN 'provider_start' THEN 'provider_started'
    WHEN 'provider_reconnect' THEN 'provider_reconnected'
    WHEN 'ninjatrader_close' THEN 'ninjatrader_closed'
    WHEN 'ninjatrader_launch' THEN 'ninjatrader_launched'
    WHEN 'ninjatrader_terminate' THEN 'ninjatrader_terminated'
    WHEN 'broker_place_order' THEN 'broker_order_placed'
    WHEN 'broker_close_order' THEN 'broker_order_closed'
    WHEN 'broker_flatten' THEN 'broker_position_flat'
    WHEN 'copier_contain' THEN 'copier_contained'
    WHEN 'copier_resume' THEN 'copier_resumed'
    WHEN 'copier_repair' THEN 'copier_repaired'
    ELSE NULL
  END
$$;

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
-- The broker source record is authoritative routing truth. Capability callers
-- may reference it by ID, but cannot replace its contract/account/action facts
-- with free-text precondition evidence.
CREATE TABLE public.production_capability_execution_sources (
  source_intent_id text PRIMARY KEY CHECK (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0),
  canonical_contract text NOT NULL CHECK (public.production_capability_scope_string_is_safe(canonical_contract)),
  source_account text NOT NULL CHECK (public.production_capability_scope_string_is_safe(source_account)),
  requested_action text NOT NULL CHECK (requested_action IN ('broker_place_order','broker_close_order','broker_flatten')),
  quantity integer NOT NULL CHECK (quantity > 0),
  order_id text NOT NULL CHECK (public.production_capability_scope_string_is_safe(order_id)),
  side text NOT NULL CHECK (side IN ('long','short')),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE public.production_capability_risk_attestations (
  risk_attestation_id text PRIMARY KEY CHECK (length(risk_attestation_id) BETWEEN 1 AND 256 AND risk_attestation_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  incident_id uuid NOT NULL,
  grant_id uuid NOT NULL,
  lease_id uuid NOT NULL,
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$'),
  source_intent_id text REFERENCES public.production_capability_execution_sources(source_intent_id),
  market_window_open boolean NOT NULL,
  firm_risk_approved boolean NOT NULL,
  copier_coverage_confirmed boolean NOT NULL,
  slippage_within_limit boolean NOT NULL,
  flatness_confirmed boolean NOT NULL,
  working_orders_clear boolean NOT NULL,
  position_quantity integer CHECK (position_quantity IS NULL OR position_quantity BETWEEN 0 AND 2147483647),
  position_side text CHECK (position_side IS NULL OR position_side IN ('long','short')),
  working_order_count integer NOT NULL CHECK (working_order_count BETWEEN 0 AND 2147483647),
  observed_at timestamptz NOT NULL,
  issuer_id text NOT NULL REFERENCES public.production_capability_issuer_config(issuer_id),
  signature bytea NOT NULL CHECK (octet_length(signature) = 32),
  UNIQUE (risk_attestation_id, incident_id, grant_id, lease_id, owner_id, scope_digest, source_intent_id)
);
CREATE INDEX production_capability_risk_attestations_lookup_idx
  ON public.production_capability_risk_attestations(incident_id, grant_id, lease_id, owner_id, observed_at DESC);

CREATE TABLE public.production_capability_authorizations (
  authority_decision_idempotency_key text PRIMARY KEY CHECK (length(authority_decision_idempotency_key) BETWEEN 1 AND 512 AND position('|' in authority_decision_idempotency_key) = 0),
  incident_id uuid NOT NULL,
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  operation text NOT NULL CHECK (operation IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$' AND scope_digest = public.production_capability_scope_digest(scope)),
  scope jsonb NOT NULL CHECK (public.production_capability_scope_is_canonical(scope)),
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  source_intent_id text REFERENCES public.production_capability_execution_sources(source_intent_id) CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  authorized_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (incident_id, proposal_idempotency_key, step_idempotency_key, operation, scope_digest)
);
CREATE TABLE public.production_capability_preconditions (
  precondition_version_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  completed_step_idempotency_keys text[] NOT NULL,
  evidence_id text NOT NULL UNIQUE CHECK (length(evidence_id) BETWEEN 1 AND 256 AND position('|' in evidence_id) = 0),
  verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  source_intent_id text REFERENCES public.production_capability_execution_sources(source_intent_id) CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  source_intended_quantity integer,
  source_account_id text,
  source_instrument text,
  source_order_id text,
  source_side text,
  CHECK (cardinality(completed_step_idempotency_keys) <= 32),
  CHECK ((source_intent_id IS NULL AND source_intended_quantity IS NULL AND source_account_id IS NULL AND source_instrument IS NULL AND source_order_id IS NULL AND source_side IS NULL)
      OR (source_intent_id IS NOT NULL AND source_intended_quantity > 0 AND source_account_id IS NOT NULL AND source_instrument IS NOT NULL AND source_order_id IS NOT NULL AND source_side IS NOT NULL AND source_side IN ('long','short')))
);
CREATE INDEX production_capability_preconditions_latest_idx
  ON public.production_capability_preconditions(proposal_idempotency_key, step_idempotency_key, owner_id, verified_at DESC, precondition_version_id DESC);
CREATE TABLE public.production_capability_grants (
  grant_id uuid PRIMARY KEY,
  incident_id uuid NOT NULL,
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  source_intent_id text REFERENCES public.production_capability_execution_sources(source_intent_id) CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  operation text NOT NULL CHECK (operation IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$' AND scope_digest = public.production_capability_scope_digest(scope)),
  scope jsonb NOT NULL CHECK (public.production_capability_scope_is_canonical(scope)),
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
  UNIQUE (grant_id, incident_id),
  UNIQUE (authority_decision_idempotency_key)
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
  proposal_idempotency_key text NOT NULL CHECK (length(proposal_idempotency_key) BETWEEN 1 AND 512 AND position('|' in proposal_idempotency_key) = 0),
  step_idempotency_key text NOT NULL CHECK (length(step_idempotency_key) BETWEEN 1 AND 512 AND position('|' in step_idempotency_key) = 0),
  source_intent_id text REFERENCES public.production_capability_execution_sources(source_intent_id) CHECK (source_intent_id IS NULL OR (length(source_intent_id) BETWEEN 1 AND 512 AND position('|' in source_intent_id) = 0)),
  risk_attestation_id text NOT NULL REFERENCES public.production_capability_risk_attestations(risk_attestation_id),
  replay_key text NOT NULL CHECK (length(replay_key) BETWEEN 16 AND 256),
  required_predecessor_keys text[] NOT NULL CHECK (cardinality(required_predecessor_keys) <= 32),
  precondition_version_id bigint NOT NULL REFERENCES public.production_capability_preconditions(precondition_version_id),
  operation text NOT NULL CHECK (operation IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$' AND scope_digest = public.production_capability_scope_digest(scope)),
  scope jsonb NOT NULL CHECK (public.production_capability_scope_is_canonical(scope)),
  FOREIGN KEY (grant_id, incident_id) REFERENCES public.production_capability_grants(grant_id, incident_id),
  FOREIGN KEY (lease_id, grant_id, incident_id) REFERENCES public.production_capability_leases(lease_id, grant_id, incident_id),
  consumed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  execution_state text NOT NULL DEFAULT 'pending' CHECK (execution_state IN ('pending','claimed','completed')),
  execution_claim_id uuid UNIQUE,
  execution_claimed_at timestamptz,
  execution_claim_owner text CHECK (execution_claim_owner IS NULL OR execution_claim_owner ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  CHECK ((execution_state = 'pending' AND execution_claim_id IS NULL AND execution_claimed_at IS NULL AND execution_claim_owner IS NULL)
      OR (execution_state IN ('claimed','completed') AND execution_claim_id IS NOT NULL AND execution_claimed_at IS NOT NULL AND execution_claim_owner IS NOT NULL)),
  UNIQUE(replay_key),
  UNIQUE(proposal_idempotency_key, step_idempotency_key),
  UNIQUE(grant_id, operation, scope_digest)
);
-- A consumed intent always creates this durable pending-receipt obligation in
-- the same transaction. It remains until a reconciler observes a receipt row;
-- this prevents adapter crashes or receipt-write outages from erasing the
-- recovery obligation.
CREATE TABLE public.production_capability_receipt_outbox (
  intent_id uuid PRIMARY KEY REFERENCES public.production_capability_intents(intent_id),
  replay_key text NOT NULL CHECK (length(replay_key) BETWEEN 16 AND 256),
  queued_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
-- Only one durable intent may ever consume one canonical proposal step. This
-- closes aliases such as provider_stop/ninjatrader_close and multiple grants.
CREATE TABLE public.production_capability_receipts (
  receipt_id text PRIMARY KEY CHECK (receipt_id ~ '^ralph:production-capability:v1:[0-9a-f]{64}$'),
  intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_intents(intent_id),
  -- A consumed intent has only two durable terminal states. A failure,
  -- denial, or unavailable response cannot be asserted after consumption;
  -- it must remain an UNKNOWN reconciliation case or an exactly proved success.
  result text NOT NULL CHECK (result IN ('success','unknown')),
  detail_code text CHECK (detail_code IS NULL OR (length(detail_code) BETWEEN 1 AND 128 AND detail_code ~ '^[a-z0-9_:-]+$')),
  observation jsonb,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK ((result = 'success' AND detail_code IS NULL AND observation IS NOT NULL)
      OR (result = 'unknown' AND observation IS NULL AND detail_code IS NOT NULL AND detail_code ~ '^reconciliation_[a-z0-9_:-]+$')),
  CHECK (observation IS NULL OR jsonb_typeof(observation) = 'object')
);
-- A failed/unknown close may authorize one narrowly bound terminate attempt.
-- The identity and fresh custody gates are persisted separately so this path
-- cannot relabel the close receipt as success or be replayed for another PID.
CREATE TABLE public.production_capability_lifecycle_fallbacks (
  fallback_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  close_intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_intents(intent_id),
  terminate_intent_id uuid NOT NULL UNIQUE REFERENCES public.production_capability_intents(intent_id),
  incident_id uuid NOT NULL,
  owner_id text NOT NULL CHECK (owner_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
  host text NOT NULL CHECK (host = 'nt-windows'),
  process_id bigint NOT NULL CHECK (process_id > 0),
  process_started_at timestamptz NOT NULL,
  gate_evidence_id text NOT NULL CHECK (gate_evidence_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'),
  observed_at timestamptz NOT NULL,
  maintenance_clear boolean NOT NULL,
  global_flat boolean NOT NULL,
  working_orders_clear boolean NOT NULL,
  custody_confirmed boolean NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE public.production_capability_audit (
  audit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_kind text NOT NULL CHECK (entity_kind IN ('kill_switch','issuer','authorization','precondition','grant','lease','intent','receipt','fallback')),
  entity_id uuid,
  actor_id text NOT NULL DEFAULT session_user,
  event text NOT NULL CHECK (length(event) BETWEEN 1 AND 128),
  state jsonb NOT NULL,
  occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION public.production_capability_append_only() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN RAISE EXCEPTION 'production capability records are append-only'; END $$;
CREATE OR REPLACE FUNCTION public.production_capability_intent_transition_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'production capability intents cannot be deleted';
  END IF;
  IF TG_OP <> 'UPDATE'
     OR (to_jsonb(NEW) - ARRAY['execution_state','execution_claim_id','execution_claimed_at','execution_claim_owner']) IS DISTINCT FROM
        (to_jsonb(OLD) - ARRAY['execution_state','execution_claim_id','execution_claimed_at','execution_claim_owner'])
     OR NOT (
       (OLD.execution_state = 'pending'
        AND NEW.execution_state = 'claimed'
        AND NEW.execution_claim_id IS NOT NULL
        AND NEW.execution_claimed_at IS NOT NULL
        AND NEW.execution_claim_owner IS NOT NULL
        AND NEW.execution_claimed_at >= OLD.consumed_at)
       OR
       (OLD.execution_state = 'claimed'
        AND NEW.execution_state = 'completed'
        AND NEW.execution_claim_id IS NOT DISTINCT FROM OLD.execution_claim_id
        AND NEW.execution_claimed_at IS NOT DISTINCT FROM OLD.execution_claimed_at
        AND NEW.execution_claim_owner IS NOT DISTINCT FROM OLD.execution_claim_owner)
     ) THEN
    RAISE EXCEPTION 'invalid production capability intent state transition';
  END IF;
  RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION public.production_capability_audit_event(
  p_kind text, p_entity_id uuid, p_event text, p_state jsonb
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  INSERT INTO public.production_capability_audit(entity_kind, entity_id, event, state)
  VALUES (p_kind, p_entity_id, p_event, p_state);
END $$;
CREATE TRIGGER production_capability_receipts_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_receipts FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_lifecycle_fallbacks_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_lifecycle_fallbacks FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_receipt_outbox_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_receipt_outbox FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_intents_no_transition BEFORE UPDATE OR DELETE ON public.production_capability_intents FOR EACH ROW EXECUTE FUNCTION public.production_capability_intent_transition_guard();
CREATE TRIGGER production_capability_audit_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_audit FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_issuer_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_issuer_config FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_execution_sources_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_execution_sources FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_risk_attestations_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_risk_attestations FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_authorizations_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_authorizations FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_preconditions_no_mutation BEFORE UPDATE OR DELETE ON public.production_capability_preconditions FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_grants_no_delete BEFORE DELETE ON public.production_capability_grants FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();
CREATE TRIGGER production_capability_leases_no_delete BEFORE DELETE ON public.production_capability_leases FOR EACH ROW EXECUTE FUNCTION public.production_capability_append_only();

-- RLS has no policies: canonical runtime role ralph has no direct table
-- privilege on these relations. The explicit revoke below removes any
-- inherited default ACL from these tables only; it does not alter ralph's
-- unrelated application-table privileges or default privilege policy. Do not
-- FORCE it: these SECURITY DEFINER routines run as the trusted table owner;
-- FORCE ROW LEVEL SECURITY would make the guarded routines unusable.
ALTER TABLE public.production_capability_kill_switch ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_issuer_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_execution_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_risk_attestations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_authorizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_preconditions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_leases ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_intents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_receipt_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_lifecycle_fallbacks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.production_capability_audit ENABLE ROW LEVEL SECURITY;

DROP FUNCTION IF EXISTS public.production_capability_register_execution_source(text,text,text,text,integer,text,text);
CREATE OR REPLACE FUNCTION public.production_capability_register_execution_source(
  p_source_intent_id text, p_canonical_contract text, p_source_account text,
  p_requested_action text, p_quantity bigint, p_order_id text, p_side text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  -- Source routing truth is written only by the trusted migration/authority
  -- owner; runtime callers can reference it but cannot author replacement facts.
  IF session_user <> current_user
     OR p_source_intent_id IS NULL OR length(p_source_intent_id) NOT BETWEEN 1 AND 512 OR position('|' in p_source_intent_id) > 0
     OR NOT public.production_capability_scope_string_is_safe(p_canonical_contract)
     OR NOT public.production_capability_scope_string_is_safe(p_source_account)
     OR p_requested_action NOT IN ('broker_place_order','broker_close_order','broker_flatten')
     OR p_quantity IS NULL OR p_quantity NOT BETWEEN 1 AND 2147483647
     OR NOT public.production_capability_scope_string_is_safe(p_order_id)
     OR p_side NOT IN ('long','short') THEN RETURN false; END IF;
  INSERT INTO public.production_capability_execution_sources(
    source_intent_id, canonical_contract, source_account, requested_action,
    quantity, order_id, side
  ) VALUES (
    p_source_intent_id, p_canonical_contract, p_source_account,
    p_requested_action, p_quantity::integer, p_order_id, p_side
  ) ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_source_matches_operation(
  p_source_intent_id text, p_operation text, p_scope jsonb
) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT EXISTS (
    SELECT 1
      FROM public.production_capability_execution_sources source
     WHERE source.source_intent_id = p_source_intent_id
       AND source.requested_action = p_operation
       AND source.canonical_contract = p_scope->>'instrument'
       AND source.source_account = p_scope->>'account_id'
       AND ((p_operation = 'broker_place_order' AND source.quantity >= (p_scope->>'quantity')::integer)
            OR (p_operation IN ('broker_close_order','broker_flatten') AND source.quantity = (p_scope->>'quantity')::integer))
       AND (
         (p_operation = 'broker_place_order'
          AND source.order_id IS NOT NULL
          AND ((p_scope->>'side' = 'buy' AND source.side = 'short')
               OR (p_scope->>'side' = 'sell' AND source.side = 'long')))
         OR (p_operation = 'broker_close_order'
             AND source.order_id = p_scope->>'order_id'
             AND p_scope->>'side' IS NULL)
         OR (p_operation = 'broker_flatten'
             AND p_scope->>'order_id' IS NULL
             AND p_scope->>'side' IS NULL)
       )
  )
$$;

CREATE OR REPLACE FUNCTION public.production_capability_register_risk_attestation(
  p_risk_attestation_id text, p_incident_id uuid, p_grant_id uuid,
  p_lease_id uuid, p_owner_id text, p_scope_digest text,
  p_source_intent_id text, p_market_window_open boolean,
  p_firm_risk_approved boolean, p_copier_coverage_confirmed boolean,
  p_slippage_within_limit boolean, p_flatness_confirmed boolean,
  p_working_orders_clear boolean, p_position_quantity integer,
  p_position_side text, p_working_order_count integer,
  p_observed_at timestamptz, p_issuer_id text, p_signature bytea
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE issuer_secret bytea; expected_signature bytea;
BEGIN
  IF session_user <> current_user
     OR p_risk_attestation_id IS NULL OR p_risk_attestation_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_incident_id IS NULL OR p_grant_id IS NULL OR p_lease_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR p_working_order_count IS NULL OR p_working_order_count NOT BETWEEN 0 AND 2147483647
     OR p_position_quantity IS NOT NULL AND p_position_quantity NOT BETWEEN 0 AND 2147483647
     OR p_position_side IS NOT NULL AND p_position_side NOT IN ('long','short')
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp()
     OR p_issuer_id IS NULL OR p_signature IS NULL OR octet_length(p_signature) <> 32 THEN RETURN false; END IF;
  SELECT config.issuer_secret INTO issuer_secret
    FROM public.production_capability_issuer_config config
   WHERE config.issuer_id = p_issuer_id FOR SHARE;
  IF NOT FOUND OR p_observed_at < clock_timestamp() - interval '60 seconds' THEN RETURN false; END IF;
  IF NOT EXISTS (
       SELECT 1 FROM public.production_capability_grants grant_row
        WHERE grant_row.grant_id = p_grant_id
          AND grant_row.incident_id = p_incident_id
          AND grant_row.owner_id = p_owner_id
          AND grant_row.scope_digest = p_scope_digest
          AND grant_row.source_intent_id IS NOT DISTINCT FROM p_source_intent_id
     )
     OR NOT EXISTS (
       SELECT 1 FROM public.production_capability_leases lease_row
        WHERE lease_row.lease_id = p_lease_id
          AND lease_row.grant_id = p_grant_id
          AND lease_row.incident_id = p_incident_id
          AND lease_row.owner_id = p_owner_id
     ) THEN RETURN false; END IF;
  expected_signature := public.production_capability_crypto_hmac(
    pg_catalog.convert_to(concat_ws('|',
      p_risk_attestation_id, p_incident_id::text, p_grant_id::text,
      p_lease_id::text, p_owner_id, p_scope_digest,
      coalesce(p_source_intent_id, ''), p_market_window_open::text,
      p_firm_risk_approved::text, p_copier_coverage_confirmed::text,
      p_slippage_within_limit::text, p_flatness_confirmed::text,
      p_working_orders_clear::text, coalesce(p_position_quantity::text, ''),
      coalesce(p_position_side, ''), p_working_order_count::text,
      floor(extract(epoch FROM p_observed_at) * 1000000)::bigint::text,
      p_issuer_id), 'UTF8'), issuer_secret);
  IF p_signature <> expected_signature THEN RETURN false; END IF;
  INSERT INTO public.production_capability_risk_attestations(
    risk_attestation_id, incident_id, grant_id, lease_id, owner_id,
    scope_digest, source_intent_id, market_window_open, firm_risk_approved,
    copier_coverage_confirmed, slippage_within_limit, flatness_confirmed,
    working_orders_clear, position_quantity, position_side,
    working_order_count, observed_at, issuer_id, signature
  ) VALUES (
    p_risk_attestation_id, p_incident_id, p_grant_id, p_lease_id, p_owner_id,
    p_scope_digest, p_source_intent_id, p_market_window_open, p_firm_risk_approved,
    p_copier_coverage_confirmed, p_slippage_within_limit, p_flatness_confirmed,
    p_working_orders_clear, p_position_quantity, p_position_side,
    p_working_order_count, p_observed_at, p_issuer_id, p_signature
  ) ON CONFLICT DO NOTHING;
  RETURN FOUND;
END $$;

DROP FUNCTION IF EXISTS public.production_capability_risk_is_current(text,uuid,uuid,uuid,text,text,text,text);
CREATE OR REPLACE FUNCTION public.production_capability_risk_is_current(
  p_risk_attestation_id text, p_incident_id uuid, p_grant_id uuid,
  p_lease_id uuid, p_owner_id text, p_scope_digest text,
  p_source_intent_id text, p_operation text, p_scope jsonb
) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT EXISTS (
    SELECT 1
      FROM public.production_capability_risk_attestations risk
      JOIN public.production_capability_leases lease
        ON lease.lease_id = risk.lease_id
       AND lease.grant_id = risk.grant_id
       AND lease.incident_id = risk.incident_id
       AND lease.owner_id = risk.owner_id
     WHERE risk.risk_attestation_id = p_risk_attestation_id
       AND risk.incident_id = p_incident_id
       AND risk.grant_id = p_grant_id
       AND risk.lease_id = p_lease_id
       AND risk.owner_id = p_owner_id
       AND risk.scope_digest = p_scope_digest
       AND public.production_capability_scope_is_canonical(p_scope)
       AND public.production_capability_scope_digest(p_scope) = p_scope_digest
       AND risk.source_intent_id IS NOT DISTINCT FROM p_source_intent_id
       AND risk.observed_at <= clock_timestamp()
       AND risk.observed_at >= clock_timestamp() - interval '60 seconds'
       -- Evidence must have been observed after this lease was acquired. A
       -- fresh wall-clock row from before the lease is not evidence for it.
       AND risk.observed_at >= lease.acquired_at
       AND lease.lease_state = 'active'
       AND lease.expires_at > clock_timestamp()
       AND risk.firm_risk_approved
       AND risk.copier_coverage_confirmed
       AND risk.slippage_within_limit
       AND (risk.market_window_open OR p_operation IN ('broker_close_order','broker_flatten'))
       AND (p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate') OR (risk.flatness_confirmed AND risk.working_orders_clear))
       AND (
         p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
         AND risk.position_quantity IS NOT NULL
         AND risk.position_side IS NOT NULL
         AND EXISTS (
           SELECT 1
             FROM public.production_capability_execution_sources source
            WHERE source.source_intent_id = p_source_intent_id
              AND public.production_capability_source_matches_operation(p_source_intent_id, p_operation, p_scope)
              AND source.requested_action = p_operation
              AND source.canonical_contract = p_scope->>'instrument'
              AND source.source_account = p_scope->>'account_id'
              AND source.quantity = risk.position_quantity
              AND source.side = risk.position_side
              AND (p_operation = 'broker_close_order' AND source.order_id = p_scope->>'order_id'
                   OR p_operation IN ('broker_place_order','broker_flatten') AND p_scope->>'order_id' IS NULL)
         )
         OR
         p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten')
         AND risk.position_quantity IS NULL
         AND risk.position_side IS NULL
         AND p_source_intent_id IS NULL
       )
       AND risk.working_orders_clear = (risk.working_order_count = 0)
  )
$$;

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

DROP FUNCTION IF EXISTS public.production_capability_record_preconditions(text,text,text,text[],text,timestamptz,text,integer,text,text,text,text);
CREATE OR REPLACE FUNCTION public.production_capability_record_preconditions(
  p_proposal_key text, p_step_key text, p_owner_id text,
  p_completed_step_keys text[], p_evidence_id text, p_verified_at timestamptz,
  p_source_intent_id text, p_source_intended_quantity bigint,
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
     OR p_verified_at IS NULL OR p_verified_at > clock_timestamp()
     OR NOT public.production_capability_scope_string_is_safe(p_source_account_id)
     OR NOT public.production_capability_scope_string_is_safe(p_source_instrument)
     OR NOT public.production_capability_scope_string_is_safe(p_source_order_id)
     OR NOT public.production_capability_scope_string_is_safe(p_source_side)
     OR (p_source_intent_id IS NULL AND (p_source_intended_quantity IS NOT NULL OR p_source_account_id IS NOT NULL OR p_source_instrument IS NOT NULL OR p_source_order_id IS NOT NULL OR p_source_side IS NOT NULL))
     OR (p_source_intent_id IS NOT NULL AND (p_source_intended_quantity IS NULL OR p_source_intended_quantity <= 0 OR p_source_intended_quantity > 2147483647 OR p_source_account_id IS NULL OR p_source_instrument IS NULL OR p_source_order_id IS NULL OR p_source_side IS NULL OR p_source_side NOT IN ('long','short'))) THEN RETURN false; END IF;
  IF p_source_intent_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM public.production_capability_execution_sources source
     WHERE source.source_intent_id = p_source_intent_id
       AND source.quantity = p_source_intended_quantity
       AND source.source_account = p_source_account_id
       AND source.canonical_contract = p_source_instrument
       AND source.order_id = p_source_order_id
       AND source.side = p_source_side
  ) THEN RETURN false; END IF;
  INSERT INTO public.production_capability_preconditions(
    proposal_idempotency_key, step_idempotency_key, owner_id,
    completed_step_idempotency_keys, evidence_id, verified_at,
    source_intent_id, source_intended_quantity, source_account_id,
    source_instrument, source_order_id, source_side
  ) VALUES (
    p_proposal_key, p_step_key, p_owner_id, p_completed_step_keys,
    p_evidence_id, p_verified_at, p_source_intent_id, p_source_intended_quantity::integer,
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
      AND verified_at <= clock_timestamp()
      AND verified_at >= clock_timestamp() - interval '60 seconds'
    ORDER BY verified_at DESC, precondition_version_id DESC
    LIMIT 1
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
  p_operation text, p_scope_digest text, p_owner_id text, p_source_intent_id text,
  p_scope jsonb
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE canonical_digest text;
BEGIN
  -- Recompute from the canonical JSON at this boundary; never persist a caller
  -- supplied digest merely because it has the right shape.
  canonical_digest := public.production_capability_scope_digest(p_scope);
  -- Only the database owner may persist the canonical authority decision that
  -- a capability issuer is allowed to turn into a grant.
  IF session_user <> current_user OR p_authority_key IS NULL
     OR length(p_authority_key) NOT BETWEEN 1 AND 512 OR position('|' in p_authority_key) > 0
     OR p_incident_id IS NULL
     OR p_proposal_key IS NULL OR length(p_proposal_key) NOT BETWEEN 1 AND 512 OR position('|' in p_proposal_key) > 0
     OR p_step_key IS NULL OR length(p_step_key) NOT BETWEEN 1 AND 512 OR position('|' in p_step_key) > 0
     OR p_operation IS NULL OR p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR canonical_digest IS NULL OR p_scope_digest IS DISTINCT FROM canonical_digest
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR NOT public.production_capability_scope_matches_operation(p_operation, p_scope)
     OR (p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND (p_source_intent_id IS NULL OR NOT public.production_capability_source_matches_operation(p_source_intent_id, p_operation, p_scope)))
     OR (p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NOT NULL) THEN RETURN false; END IF;
  INSERT INTO public.production_capability_authorizations(
    authority_decision_idempotency_key, incident_id, proposal_idempotency_key,
    step_idempotency_key, operation, scope_digest, scope, owner_id, source_intent_id
  ) VALUES (
    p_authority_key, p_incident_id, p_proposal_key, p_step_key, p_operation,
    canonical_digest, p_scope, p_owner_id, p_source_intent_id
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
DECLARE issuer_secret bytea; expected_signature bytea; canonical_scope jsonb; canonical_digest text; now_at timestamptz := clock_timestamp();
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
  SELECT authz.scope INTO canonical_scope
    FROM public.production_capability_authorizations AS authz
    WHERE authz.authority_decision_idempotency_key = p_authority_key
      AND authz.incident_id = p_incident_id
      AND authz.proposal_idempotency_key = p_proposal_key
      AND authz.step_idempotency_key = p_step_key
      AND authz.operation = p_operation
      AND authz.scope_digest = p_scope_digest
      AND authz.owner_id = p_owner_id
      AND authz.source_intent_id IS NOT DISTINCT FROM p_source_intent_id;
  canonical_digest := public.production_capability_scope_digest(canonical_scope);
  IF NOT FOUND
     OR canonical_digest IS NULL OR p_scope_digest IS DISTINCT FROM canonical_digest
     OR NOT public.production_capability_scope_matches_operation(p_operation, canonical_scope) THEN RETURN false; END IF;
  expected_signature := public.production_capability_crypto_hmac(pg_catalog.convert_to(concat_ws('|', p_grant_id::text, p_incident_id::text, p_proposal_key, p_step_key, p_operation, p_scope_digest, p_owner_id, floor(extract(epoch FROM p_issued_at) * 1000000)::bigint::text, floor(extract(epoch FROM p_expires_at) * 1000000)::bigint::text, p_issuer_id, coalesce(p_source_intent_id, ''), p_authority_key), 'UTF8'), issuer_secret);
  IF p_signature IS NULL OR octet_length(p_signature) <> 32 OR p_signature <> expected_signature THEN RETURN false; END IF;
  INSERT INTO public.production_capability_grants(grant_id,incident_id,proposal_idempotency_key,step_idempotency_key,source_intent_id,operation,scope_digest,scope,owner_id,issued_at,expires_at,issuer_id,authority_decision_idempotency_key,signature)
  VALUES (p_grant_id,p_incident_id,p_proposal_key,p_step_key,p_source_intent_id,p_operation,canonical_digest,canonical_scope,p_owner_id,p_issued_at,p_expires_at,p_issuer_id,p_authority_key,p_signature) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event('grant', p_grant_id, 'issued', jsonb_build_object('incident_id', p_incident_id, 'operation', p_operation, 'scope_digest', p_scope_digest, 'owner_id', p_owner_id, 'issuer_id', p_issuer_id, 'expires_at', p_expires_at));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_revoke_grant(p_grant_id uuid, p_actor_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE g public.production_capability_grants%ROWTYPE;
BEGIN
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = p_grant_id FOR UPDATE;
  IF session_user <> current_user OR NOT FOUND
     OR p_actor_id IS NULL OR (p_actor_id <> g.owner_id AND p_actor_id <> g.issuer_id)
     OR g.grant_state <> 'active' THEN RETURN false; END IF;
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
  IF session_user <> current_user OR NOT FOUND OR p_owner_id IS NULL OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' THEN RETURN false; END IF;
  UPDATE public.production_capability_leases SET lease_state = 'released', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
  PERFORM public.production_capability_audit_event('lease', p_lease_id, 'released', jsonb_build_object('grant_id', l.grant_id, 'owner_id', p_owner_id));
  RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_expire_lease(p_lease_id uuid, p_owner_id text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.production_capability_leases%ROWTYPE;
BEGIN
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = p_lease_id FOR UPDATE;
  IF session_user <> current_user OR NOT FOUND OR p_owner_id IS NULL OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' OR l.expires_at > clock_timestamp() THEN RETURN false; END IF;
  UPDATE public.production_capability_leases SET lease_state = 'expired', released_at = clock_timestamp() WHERE lease_id = p_lease_id;
  PERFORM public.production_capability_audit_event('lease', p_lease_id, 'expired', jsonb_build_object('grant_id', l.grant_id, 'owner_id', p_owner_id));
  RETURN true;
END $$;

DROP FUNCTION IF EXISTS public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text,text[]);
CREATE OR REPLACE FUNCTION public.production_capability_consume_intent(
  p_intent_id uuid, p_grant_id uuid, p_lease_id uuid, p_owner_id text, p_operation text,
  p_scope_digest text, p_replay_key text, p_source_intent_id text,
  p_risk_attestation_id text, p_required_predecessor_keys text[]
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  g public.production_capability_grants%ROWTYPE;
  l public.production_capability_leases%ROWTYPE;
  evidence public.production_capability_preconditions%ROWTYPE;
  canonical_digest text;
  killed boolean;
  now_at timestamptz;
BEGIN
  IF p_intent_id IS NULL OR p_grant_id IS NULL OR p_lease_id IS NULL OR p_owner_id IS NULL
     OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_operation IS NULL OR p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR p_replay_key IS NULL OR length(p_replay_key) NOT BETWEEN 16 AND 256
     OR p_required_predecessor_keys IS NULL OR cardinality(p_required_predecessor_keys) > 32
     OR EXISTS (SELECT 1 FROM unnest(p_required_predecessor_keys) AS key WHERE key IS NULL OR length(key) NOT BETWEEN 1 AND 512 OR position('|' in key) > 0)
     OR cardinality(p_required_predecessor_keys) <> (SELECT count(DISTINCT key) FROM unnest(p_required_predecessor_keys) AS key)
     OR (p_source_intent_id IS NOT NULL AND (length(p_source_intent_id) NOT BETWEEN 1 AND 512 OR position('|' in p_source_intent_id) > 0))
     OR p_risk_attestation_id IS NULL OR p_risk_attestation_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR (p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NULL)
     OR (p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NOT NULL) THEN RETURN false; END IF;
  -- This row lock serializes kill-switch changes against new consumption. A
  -- switch activated after an intent is durably consumed intentionally does not
  -- revoke that already-authorized one-shot intent; no later intent can consume
  -- while the switch remains active.
  SELECT is_active INTO killed FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR killed IS DISTINCT FROM false THEN RETURN false; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = p_grant_id FOR UPDATE;
  now_at := clock_timestamp();
  canonical_digest := public.production_capability_scope_digest(g.scope);
  IF NOT FOUND OR g.grant_state <> 'active' OR g.expires_at <= now_at OR g.owner_id <> p_owner_id OR g.operation <> p_operation OR g.scope_digest <> p_scope_digest
     OR canonical_digest IS NULL OR p_scope_digest IS DISTINCT FROM canonical_digest
     OR NOT public.production_capability_scope_matches_operation(p_operation, g.scope)
     OR g.source_intent_id IS DISTINCT FROM p_source_intent_id THEN RETURN false; END IF;
  -- The guarded SQL path repeats the durable predecessor check; Python is not
  -- the authority that decides whether a later canonical step is consumable.
  SELECT * INTO evidence FROM public.production_capability_preconditions
    WHERE proposal_idempotency_key = g.proposal_idempotency_key
      AND step_idempotency_key = g.step_idempotency_key
      AND owner_id = p_owner_id
      AND completed_step_idempotency_keys = p_required_predecessor_keys
      AND source_intent_id IS NOT DISTINCT FROM p_source_intent_id
      AND verified_at <= now_at
      AND verified_at >= now_at - interval '60 seconds'
    ORDER BY verified_at DESC, precondition_version_id DESC
    LIMIT 1
    FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  IF NOT public.production_capability_risk_is_current(
       p_risk_attestation_id, g.incident_id, g.grant_id, p_lease_id,
       p_owner_id, g.scope_digest, p_source_intent_id, p_operation, g.scope
     ) THEN RETURN false; END IF;
  -- Bind every source-position field to the authorized broker target before
  -- consuming. Placement reverses the source position side; close/flatten keep
  -- the source side but require the exact source account/instrument/order.
  IF p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
     AND NOT public.production_capability_source_matches_operation(p_source_intent_id, p_operation, g.scope) THEN RETURN false; END IF;
  IF p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND (
       evidence.source_account_id IS DISTINCT FROM g.scope->>'account_id'
       OR evidence.source_instrument IS DISTINCT FROM g.scope->>'instrument'
       OR evidence.source_side IS NULL
       OR evidence.source_side NOT IN ('long','short')
       OR evidence.source_order_id IS NULL
       OR evidence.source_intended_quantity IS NULL
       OR (p_operation = 'broker_close_order' AND evidence.source_order_id IS DISTINCT FROM g.scope->>'order_id')
       OR (p_operation IN ('broker_place_order','broker_flatten') AND g.scope->>'order_id' IS NOT NULL)
       OR (p_operation = 'broker_place_order' AND evidence.source_intended_quantity < (g.scope->>'quantity')::integer)
       OR (p_operation IN ('broker_close_order','broker_flatten') AND evidence.source_intended_quantity <> (g.scope->>'quantity')::integer)
       OR (p_operation = 'broker_place_order' AND (
            (g.scope->>'side' = 'buy' AND evidence.source_side <> 'short')
            OR (g.scope->>'side' = 'sell' AND evidence.source_side <> 'long')
          ))
     ) THEN RETURN false; END IF;
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = p_lease_id FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR l.grant_id <> g.grant_id OR l.incident_id <> g.incident_id OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' OR l.expires_at <= now_at THEN RETURN false; END IF;
  INSERT INTO public.production_capability_intents(
    intent_id, grant_id, lease_id, incident_id, owner_id,
    proposal_idempotency_key, step_idempotency_key, source_intent_id,
    risk_attestation_id, replay_key, required_predecessor_keys, precondition_version_id,
    operation, scope_digest, scope
  ) VALUES (
    p_intent_id, p_grant_id, p_lease_id, g.incident_id, p_owner_id,
    g.proposal_idempotency_key, g.step_idempotency_key, p_source_intent_id,
    p_risk_attestation_id, p_replay_key, p_required_predecessor_keys, evidence.precondition_version_id,
    p_operation, canonical_digest, g.scope
  ) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO public.production_capability_receipt_outbox(intent_id, replay_key)
  VALUES (p_intent_id, p_replay_key) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RAISE EXCEPTION 'pending receipt outbox insert failed'; END IF;
  PERFORM public.production_capability_audit_event(
    'intent', p_intent_id, 'consumed',
    jsonb_build_object('grant_id', p_grant_id, 'lease_id', p_lease_id,
      'owner_id', p_owner_id, 'operation', p_operation,
      'scope_digest', p_scope_digest, 'precondition_version_id', evidence.precondition_version_id)
  );
  RETURN true;
END $$;

DROP FUNCTION IF EXISTS public.production_capability_execution_fence(uuid,uuid,uuid,text,text,text,text,text,text[]);
CREATE OR REPLACE FUNCTION public.production_capability_execution_fence(
  p_intent_id uuid, p_grant_id uuid, p_lease_id uuid, p_owner_id text, p_operation text,
  p_scope_digest text, p_replay_key text, p_source_intent_id text,
  p_risk_attestation_id text, p_required_predecessor_keys text[]
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  g public.production_capability_grants%ROWTYPE;
  l public.production_capability_leases%ROWTYPE;
  i public.production_capability_intents%ROWTYPE;
  killed boolean;
  canonical_digest text;
  claim_id uuid;
  now_at timestamptz;
BEGIN
  IF p_intent_id IS NULL OR p_grant_id IS NULL OR p_lease_id IS NULL OR p_owner_id IS NULL
     OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_operation IS NULL OR p_operation NOT IN ('provider_stop','provider_start','provider_reconnect','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate','broker_place_order','broker_close_order','broker_flatten','copier_contain','copier_resume','copier_repair')
     OR p_scope_digest IS NULL OR p_scope_digest !~ '^[0-9a-f]{64}$'
     OR p_replay_key IS NULL OR length(p_replay_key) NOT BETWEEN 16 AND 256
     OR p_required_predecessor_keys IS NULL OR cardinality(p_required_predecessor_keys) > 32
     OR EXISTS (SELECT 1 FROM unnest(p_required_predecessor_keys) AS key WHERE key IS NULL OR length(key) NOT BETWEEN 1 AND 512 OR position('|' in key) > 0)
     OR cardinality(p_required_predecessor_keys) <> (SELECT count(DISTINCT key) FROM unnest(p_required_predecessor_keys) AS key)
     OR (p_source_intent_id IS NOT NULL AND (length(p_source_intent_id) NOT BETWEEN 1 AND 512 OR position('|' in p_source_intent_id) > 0))
     OR p_risk_attestation_id IS NULL OR p_risk_attestation_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR (p_operation IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NULL)
     OR (p_operation NOT IN ('broker_place_order','broker_close_order','broker_flatten') AND p_source_intent_id IS NOT NULL) THEN RETURN NULL; END IF;
  -- Lock the authoritative kill switch and grant/lease rows again after
  -- consumption. This fence is the last durable check before adapter entry.
  SELECT is_active INTO killed FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR killed IS DISTINCT FROM false THEN RETURN NULL; END IF;
  SELECT * INTO g FROM public.production_capability_grants WHERE grant_id = p_grant_id FOR UPDATE;
  now_at := clock_timestamp();
  canonical_digest := public.production_capability_scope_digest(g.scope);
  IF NOT FOUND OR g.grant_state <> 'active' OR g.expires_at <= now_at OR g.owner_id <> p_owner_id
     OR g.operation <> p_operation OR g.scope_digest <> p_scope_digest
     OR canonical_digest IS NULL OR p_scope_digest IS DISTINCT FROM canonical_digest
     OR NOT public.production_capability_scope_matches_operation(p_operation, g.scope)
     OR g.source_intent_id IS DISTINCT FROM p_source_intent_id THEN RETURN NULL; END IF;
  SELECT * INTO l FROM public.production_capability_leases WHERE lease_id = p_lease_id FOR UPDATE;
  now_at := clock_timestamp();
  IF NOT FOUND OR l.grant_id <> g.grant_id OR l.incident_id <> g.incident_id
     OR l.owner_id <> p_owner_id OR l.lease_state <> 'active' OR l.expires_at <= now_at THEN RETURN NULL; END IF;
  IF NOT public.production_capability_risk_is_current(
       p_risk_attestation_id, g.incident_id, g.grant_id, l.lease_id,
       p_owner_id, g.scope_digest, p_source_intent_id, p_operation, g.scope
     ) THEN RETURN NULL; END IF;
  IF p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
     AND NOT public.production_capability_source_matches_operation(p_source_intent_id, p_operation, g.scope) THEN RETURN NULL; END IF;
  -- Lock the intent and claim it in the same transaction. The state predicate
  -- makes concurrent fences one-shot: exactly one caller can transition pending
  -- to claimed, while every later caller observes claimed/completed and fails.
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_intent_id FOR UPDATE;
  IF NOT FOUND OR i.grant_id <> g.grant_id OR i.lease_id <> l.lease_id
     OR i.incident_id <> g.incident_id OR i.owner_id <> p_owner_id
     OR i.operation <> p_operation OR i.scope_digest <> canonical_digest
     OR i.replay_key <> p_replay_key OR i.source_intent_id IS DISTINCT FROM p_source_intent_id
     OR i.risk_attestation_id <> p_risk_attestation_id
     OR i.required_predecessor_keys <> p_required_predecessor_keys
     OR i.execution_state <> 'pending'
     OR (i.operation = 'ninjatrader_terminate' AND NOT EXISTS (
          SELECT 1 FROM public.production_capability_lifecycle_fallbacks f
          WHERE f.terminate_intent_id = i.intent_id
            AND f.incident_id = i.incident_id AND f.owner_id = i.owner_id
            AND f.host = i.scope->>'host'
            AND f.observed_at >= clock_timestamp() - interval '60 seconds'
            AND f.maintenance_clear AND f.global_flat
            AND f.working_orders_clear AND f.custody_confirmed
        ))
     OR EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id = p_intent_id)
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = p_intent_id) THEN RETURN NULL; END IF;
  claim_id := md5(concat_ws('|', p_intent_id::text, p_owner_id, clock_timestamp()::text, txid_current()::text))::uuid;
  UPDATE public.production_capability_intents
     SET execution_state = 'claimed', execution_claim_id = claim_id,
         execution_claimed_at = clock_timestamp(), execution_claim_owner = p_owner_id
   WHERE intent_id = p_intent_id AND execution_state = 'pending'
     AND execution_claim_id IS NULL;
  IF NOT FOUND THEN RETURN NULL; END IF;
  RETURN claim_id;
END $$;

DROP FUNCTION IF EXISTS public.production_capability_record_receipt(text,uuid,text,text,text,jsonb);
CREATE OR REPLACE FUNCTION public.production_capability_record_receipt(
  p_receipt_id text, p_intent_id uuid, p_execution_claim_id uuid,
  p_owner_id text, p_result text, p_detail_code text, p_observation jsonb
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  i public.production_capability_intents%ROWTYPE;
  expected_receipt_id text;
  observed_at timestamptz;
BEGIN
  SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_intent_id FOR UPDATE;
  IF NOT FOUND OR i.execution_state <> 'claimed' OR NOT EXISTS (
       SELECT 1 FROM public.production_capability_receipt_outbox
        WHERE intent_id = p_intent_id
     )
     OR p_receipt_id IS NULL OR p_receipt_id !~ '^ralph:production-capability:v1:[0-9a-f]{64}$'
     OR p_execution_claim_id IS NULL
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR i.execution_claim_id IS DISTINCT FROM p_execution_claim_id
     OR i.owner_id <> p_owner_id OR p_result IS NULL OR p_result NOT IN ('success','unknown')
     OR (p_detail_code IS NOT NULL AND (length(p_detail_code) NOT BETWEEN 1 AND 128 OR p_detail_code !~ '^[a-z0-9_:-]+$'))
     OR (p_result = 'success' AND (p_detail_code IS NOT NULL OR p_observation IS NULL))
     OR (p_result = 'unknown' AND (p_observation IS NOT NULL OR p_detail_code IS NULL OR p_detail_code !~ '^reconciliation_[a-z0-9_:-]+$')) THEN RETURN false; END IF;
  IF p_observation IS NOT NULL THEN
    IF jsonb_typeof(p_observation) IS DISTINCT FROM 'object'
       OR (SELECT count(*) FROM jsonb_object_keys(p_observation)) <> 6
       OR NOT p_observation ?& ARRAY['scope_digest','observed_scope','observation_id','observed_at','flat_after_action','postcondition']
       OR jsonb_typeof(p_observation->'observed_scope') IS DISTINCT FROM 'object'
       OR NOT public.production_capability_scope_is_canonical(p_observation->'observed_scope')
       OR p_observation->'observed_scope' IS DISTINCT FROM i.scope
       OR jsonb_typeof(p_observation->'flat_after_action') IS DISTINCT FROM 'boolean'
       OR p_observation->>'scope_digest' IS DISTINCT FROM i.scope_digest
       OR p_observation->>'observation_id' IS NULL
       OR p_observation->>'observation_id' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
       OR p_observation->>'postcondition' IS NULL
       OR p_observation->>'postcondition' !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
       OR p_observation->>'postcondition' IS DISTINCT FROM public.production_capability_expected_postcondition(i.operation)
       OR p_observation->>'observed_at' IS NULL THEN RETURN false; END IF;
    BEGIN observed_at := (p_observation->>'observed_at')::timestamptz; EXCEPTION WHEN OTHERS THEN RETURN false; END;
    IF observed_at IS NULL OR observed_at > clock_timestamp()
       OR observed_at < clock_timestamp() - interval '60 seconds'
       OR observed_at < i.execution_claimed_at THEN RETURN false; END IF;
    IF i.operation IN ('broker_close_order','broker_flatten')
       AND p_observation->>'flat_after_action' <> 'true' THEN RETURN false; END IF;
  END IF;
  -- Unknown receipts retain the established deterministic vector. Successful
  -- receipts append the validated observation ID so proof cannot be swapped
  -- under an already-derived receipt identity.
  expected_receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(pg_catalog.convert_to(concat_ws('|', 'ralph:production-capability:v1', i.incident_id::text, i.replay_key, p_result, coalesce(p_detail_code, ''), CASE WHEN p_result = 'success' THEN p_observation->>'observation_id' ELSE NULL END), 'UTF8')), 'hex');
  IF p_receipt_id <> expected_receipt_id THEN RETURN false; END IF;
  INSERT INTO public.production_capability_receipts(receipt_id,intent_id,result,detail_code,observation)
  VALUES (p_receipt_id,p_intent_id,p_result,p_detail_code,p_observation) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  UPDATE public.production_capability_intents
     SET execution_state = 'completed'
   WHERE intent_id = p_intent_id AND execution_state = 'claimed'
     AND execution_claim_id = p_execution_claim_id
     AND execution_claim_owner = p_owner_id;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event(
    'receipt', NULL, 'recorded',
    jsonb_build_object('receipt_id', p_receipt_id, 'intent_id', p_intent_id,
      'result', p_result, 'detail_code', p_detail_code,
      'observation_id', CASE WHEN p_observation IS NULL THEN NULL ELSE p_observation->>'observation_id' END)
  );
  RETURN true;
END $$;

-- A preflight/fence failure occurs after consume has created a pending intent.
-- Convert that pending row into a claim and UNKNOWN receipt atomically; calling
-- record_receipt directly at this point would fail its claimed-state guard.
CREATE OR REPLACE FUNCTION public.production_capability_abort_pending_intent(
  p_intent_id uuid, p_owner_id text, p_detail_code text
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  i public.production_capability_intents%ROWTYPE;
  claim_id uuid;
  expected_receipt_id text;
BEGIN
  SELECT * INTO i FROM public.production_capability_intents
   WHERE intent_id = p_intent_id FOR UPDATE;
  IF NOT FOUND OR i.execution_state <> 'pending'
     OR p_owner_id IS NULL OR i.owner_id <> p_owner_id
     OR p_detail_code IS NULL OR p_detail_code !~ '^reconciliation_[a-z0-9_:-]+$'
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = p_intent_id)
     THEN RETURN NULL; END IF;
  claim_id := md5(concat_ws('|', p_intent_id::text, p_owner_id, clock_timestamp()::text, txid_current()::text, 'abort'))::uuid;
  UPDATE public.production_capability_intents
     SET execution_state = 'claimed', execution_claim_id = claim_id,
         execution_claimed_at = clock_timestamp(), execution_claim_owner = p_owner_id
   WHERE intent_id = p_intent_id AND execution_state = 'pending';
  IF NOT FOUND THEN RETURN NULL; END IF;
  expected_receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(pg_catalog.convert_to(concat_ws('|', 'ralph:production-capability:v1', i.incident_id::text, i.replay_key, 'unknown', p_detail_code), 'UTF8')), 'hex');
  INSERT INTO public.production_capability_receipts(receipt_id,intent_id,result,detail_code,observation)
  VALUES (expected_receipt_id,p_intent_id,'unknown',p_detail_code,NULL) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RAISE EXCEPTION 'pending intent abort receipt insert failed'; END IF;
  UPDATE public.production_capability_intents
     SET execution_state = 'completed'
   WHERE intent_id = p_intent_id AND execution_state = 'claimed'
     AND execution_claim_id = claim_id AND execution_claim_owner = p_owner_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'pending intent abort completion failed'; END IF;
  PERFORM public.production_capability_audit_event(
    'receipt', NULL, 'aborted_pending_intent',
    jsonb_build_object('receipt_id', expected_receipt_id, 'intent_id', p_intent_id,
      'result', 'unknown', 'detail_code', p_detail_code)
  );
  RETURN claim_id;
END $$;

-- A claimed intent may outlive its executor process. Recovery closes that
-- one-shot claim as an explicit UNKNOWN receipt rather than permitting a retry
-- that could duplicate an external side effect.
CREATE OR REPLACE FUNCTION public.production_capability_recover_execution_claim(
  p_intent_id uuid, p_owner_id text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  i public.production_capability_intents%ROWTYPE;
  recovery_detail text := 'reconciliation_execution_claim_recovered';
  expected_receipt_id text;
BEGIN
  SELECT * INTO i FROM public.production_capability_intents
   WHERE intent_id = p_intent_id FOR UPDATE;
  -- A claim is not recoverable merely because its owner process is absent:
  -- the external adapter may still be inside its bounded call. Only a claim
  -- older than the liveness window can be converted to UNKNOWN, preventing a
  -- paused executor from resuming a fresh claim after recovery races it.
  IF NOT FOUND OR i.execution_state <> 'claimed'
     OR i.execution_claimed_at IS NULL
     OR i.execution_claimed_at > clock_timestamp() - interval '30 seconds'
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR i.execution_claim_owner <> p_owner_id
     OR NOT EXISTS (SELECT 1 FROM public.production_capability_receipt_outbox WHERE intent_id = p_intent_id)
     THEN RETURN false; END IF;
  IF EXISTS (SELECT 1 FROM public.production_capability_receipts WHERE intent_id = p_intent_id) THEN
    UPDATE public.production_capability_intents
       SET execution_state = 'completed'
     WHERE intent_id = p_intent_id AND execution_state = 'claimed';
    RETURN FOUND;
  END IF;
  expected_receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(pg_catalog.convert_to(concat_ws('|', 'ralph:production-capability:v1', i.incident_id::text, i.replay_key, 'unknown', recovery_detail), 'UTF8')), 'hex');
  INSERT INTO public.production_capability_receipts(receipt_id,intent_id,result,detail_code,observation)
  VALUES (expected_receipt_id,p_intent_id,'unknown',recovery_detail,NULL) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  UPDATE public.production_capability_intents
     SET execution_state = 'completed'
   WHERE intent_id = p_intent_id AND execution_state = 'claimed'
     AND execution_claim_owner = p_owner_id;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event(
    'receipt', NULL, 'recovered_execution_claim',
    jsonb_build_object('receipt_id', expected_receipt_id, 'intent_id', p_intent_id,
      'result', 'unknown', 'detail_code', recovery_detail)
  );
  RETURN true;
END $$;

-- Permit exactly one terminate intent after a close ended UNKNOWN. The
-- terminate grant remains separately issuer-authorized; this record only
-- proves the close outcome, exact host/process identity, fresh safety gates,
-- and observer custody before the terminate fence can run.
CREATE OR REPLACE FUNCTION public.production_capability_record_lifecycle_fallback(
  p_close_intent_id uuid, p_terminate_intent_id uuid, p_owner_id text,
  p_host text, p_process_id bigint, p_process_started_at timestamptz,
  p_gate_evidence_id text, p_observed_at timestamptz,
  p_maintenance_clear boolean, p_global_flat boolean,
  p_working_orders_clear boolean, p_custody_confirmed boolean
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE c public.production_capability_intents%ROWTYPE;
DECLARE t public.production_capability_intents%ROWTYPE;
BEGIN
  IF p_close_intent_id IS NULL OR p_terminate_intent_id IS NULL
     OR p_close_intent_id = p_terminate_intent_id
     OR p_owner_id IS NULL OR p_owner_id !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
     OR p_host <> 'nt-windows' OR p_process_id IS NULL OR p_process_id <= 0
     OR p_process_started_at IS NULL OR p_gate_evidence_id IS NULL
     OR p_gate_evidence_id !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'
     OR p_observed_at IS NULL OR p_observed_at > clock_timestamp()
     OR p_observed_at < clock_timestamp() - interval '60 seconds'
     OR p_process_started_at > clock_timestamp()
     OR p_process_started_at > p_observed_at
     OR NOT p_maintenance_clear OR NOT p_global_flat
     OR NOT p_working_orders_clear OR NOT p_custody_confirmed THEN RETURN false; END IF;
  SELECT * INTO c FROM public.production_capability_intents WHERE intent_id = p_close_intent_id FOR UPDATE;
  SELECT * INTO t FROM public.production_capability_intents WHERE intent_id = p_terminate_intent_id FOR UPDATE;
  IF c.intent_id IS NULL OR t.intent_id IS NULL OR c.operation <> 'ninjatrader_close' OR c.execution_state <> 'completed'
     OR t.operation <> 'ninjatrader_terminate' OR t.execution_state <> 'pending'
     OR c.incident_id <> t.incident_id OR c.owner_id <> p_owner_id OR t.owner_id <> p_owner_id
     OR c.scope->>'host' <> p_host OR t.scope->>'host' <> p_host
     OR NOT EXISTS (
       SELECT 1 FROM public.production_capability_receipts r
       WHERE r.intent_id = c.intent_id AND r.result = 'unknown'
         AND r.detail_code LIKE 'reconciliation_%'
     ) THEN RETURN false; END IF;
  INSERT INTO public.production_capability_lifecycle_fallbacks(
    close_intent_id, terminate_intent_id, incident_id, owner_id, host,
    process_id, process_started_at, gate_evidence_id, observed_at,
    maintenance_clear, global_flat, working_orders_clear, custody_confirmed
  ) VALUES (
    c.intent_id, t.intent_id, c.incident_id, p_owner_id, p_host,
    p_process_id, p_process_started_at, p_gate_evidence_id, p_observed_at,
    p_maintenance_clear, p_global_flat, p_working_orders_clear, p_custody_confirmed
  ) ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM public.production_capability_audit_event(
    'fallback', p_terminate_intent_id, 'lifecycle_terminate_authorized',
    jsonb_build_object('close_intent_id', p_close_intent_id, 'host', p_host,
      'process_id', p_process_id, 'process_started_at', p_process_started_at,
      'gate_evidence_id', p_gate_evidence_id)
  );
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
-- Existing protected roles with unsafe attributes are rejected by the preflight
-- above; this migration never silently demotes or rewrites role security.
-- Do not change CREATE on public: the existing API role legitimately runs
-- CREATE TABLE IF NOT EXISTS for push_subscriptions and other app-owned tables.
REVOKE ALL ON TABLE public.production_capability_kill_switch, public.production_capability_issuer_config, public.production_capability_execution_sources, public.production_capability_risk_attestations, public.production_capability_authorizations, public.production_capability_preconditions, public.production_capability_grants, public.production_capability_leases, public.production_capability_intents, public.production_capability_receipt_outbox, public.production_capability_receipts, public.production_capability_lifecycle_fallbacks, public.production_capability_audit FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;
REVOKE ALL ON FUNCTION public.production_capability_append_only(), public.production_capability_audit_event(text,uuid,text,jsonb), public.production_capability_scope_string_is_safe(text), public.production_capability_scope_is_canonical(jsonb), public.production_capability_scope_digest(jsonb), public.production_capability_scope_matches_operation(text,jsonb), public.production_capability_expected_postcondition(text), public.production_capability_crypto_hmac(bytea,bytea), public.production_capability_crypto_digest(bytea), public.production_capability_register_execution_source(text,text,text,text,bigint,text,text), public.production_capability_source_matches_operation(text,text,jsonb), public.production_capability_register_risk_attestation(text,uuid,uuid,uuid,text,text,text,boolean,boolean,boolean,boolean,boolean,boolean,integer,text,integer,timestamptz,text,bytea), public.production_capability_risk_is_current(text,uuid,uuid,uuid,text,text,text,text,jsonb), public.production_capability_register_issuer(text,bytea), public.production_capability_set_kill_switch(boolean), public.production_capability_record_preconditions(text,text,text,text[],text,timestamptz,text,bigint,text,text,text,text), public.production_capability_verify_preconditions(text,text,text,text), public.production_capability_register_authorization(text,uuid,text,text,text,text,text,text,jsonb), public.production_capability_issue_grant(uuid,uuid,text,text,text,text,text,timestamptz,timestamptz,text,bytea,text,text), public.production_capability_revoke_grant(uuid,text), public.production_capability_acquire_or_takeover_lease(uuid,uuid,text,timestamptz), public.production_capability_release_lease(uuid,text), public.production_capability_expire_lease(uuid,text), public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text,text,text[]), public.production_capability_execution_fence(uuid,uuid,uuid,text,text,text,text,text,text,text[]), public.production_capability_abort_pending_intent(uuid,text,text), public.production_capability_recover_execution_claim(uuid,text), public.production_capability_record_lifecycle_fallback(uuid,uuid,text,text,bigint,timestamptz,text,timestamptz,boolean,boolean,boolean,boolean), public.production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.production_capability_revoke_grant(uuid,text), public.production_capability_release_lease(uuid,text), public.production_capability_expire_lease(uuid,text) FROM ralph_production_capability;
GRANT USAGE ON SCHEMA public TO ralph_production_capability, ralph_production_executor;
GRANT EXECUTE ON FUNCTION public.production_capability_verify_preconditions(text,text,text,text), public.production_capability_issue_grant(uuid,uuid,text,text,text,text,text,timestamptz,timestamptz,text,bytea,text,text), public.production_capability_acquire_or_takeover_lease(uuid,uuid,text,timestamptz), public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text,text,text[]), public.production_capability_execution_fence(uuid,uuid,uuid,text,text,text,text,text,text,text[]), public.production_capability_abort_pending_intent(uuid,text,text), public.production_capability_recover_execution_claim(uuid,text), public.production_capability_record_lifecycle_fallback(uuid,uuid,text,text,bigint,timestamptz,text,timestamptz,boolean,boolean,boolean,boolean) TO ralph_production_capability;
GRANT EXECUTE ON FUNCTION public.production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb) TO ralph_production_executor;
COMMIT;
