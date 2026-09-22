-- Issue #1986 — restore the complete #1943 assignment-authorization runtime
-- ACL surface. The original feature migration made these grants conditional on
-- the role existing; this forward-only repair refuses an ambiguous target so
-- deployment and isolated-test invocations must state the runtime identity.
--
-- Invoke explicitly:
--   psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph -f "$0"
\set ON_ERROR_STOP on

\if :{?runtime_role}
\else
\echo 'ERROR: runtime_role is required (pass -v runtime_role=ralph)'
DO $missing_runtime_role$
BEGIN
  RAISE EXCEPTION 'runtime_role is required (pass -v runtime_role=ralph)';
END
$missing_runtime_role$;
\endif

-- Print the reviewed target before any DCL. The transaction validator below is
-- authoritative; this output makes an accidental database/role selection
-- visible in migration logs.
SELECT current_database(), inet_server_port();
SELECT :'runtime_role' AS configured_runtime_role;
SELECT EXISTS (
  SELECT 1 FROM pg_roles WHERE rolname = :'runtime_role'
) AS runtime_role_exists;

WITH required(object_name, expected_relkind) AS (
  VALUES
    ('live_strategy_execution_authorizations', 'r'::"char"),
    ('live_strategy_execution_authorization_events', 'r'::"char"),
    ('live_strategy_operator_events', 'r'::"char"),
    ('live_strategy_runtime_acknowledgements', 'r'::"char"),
    ('live_strategy_execution_authorizations_id_seq', 'S'::"char"),
    ('live_strategy_execution_authorization_events_id_seq', 'S'::"char"),
    ('live_strategy_operator_events_id_seq', 'S'::"char"),
    ('live_strategy_runtime_acknowledgements_id_seq', 'S'::"char")
)
SELECT required.object_name,
       required.expected_relkind AS expected_kind,
       COALESCE(actual.relkind::text, 'missing') AS actual_kind
FROM required
LEFT JOIN pg_namespace namespace ON namespace.nspname = 'public'
LEFT JOIN pg_class actual
  ON actual.relnamespace = namespace.oid
 AND actual.relname = required.object_name
ORDER BY required.object_name;

-- Keep the psql variable in session state. DCL and validation then share one
-- value without relying on client-side control flow inside the transaction.
SELECT set_config('ralph.runtime_role', :'runtime_role', false);

BEGIN;

DO $runtime_grants$
DECLARE
  configured_runtime_role text := current_setting('ralph.runtime_role', true);
  required_table text;
  required_sequence text;
BEGIN
  IF configured_runtime_role IS NULL OR configured_runtime_role = '' THEN
    RAISE EXCEPTION 'runtime_role is required (pass -v runtime_role=ralph)';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_roles WHERE rolname = configured_runtime_role
  ) THEN
    RAISE EXCEPTION 'configured runtime_role does not exist; refusing to grant privileges';
  END IF;

  IF EXISTS (
    WITH required(object_name, expected_relkind) AS (
      VALUES
        ('live_strategy_execution_authorizations', 'r'::"char"),
        ('live_strategy_execution_authorization_events', 'r'::"char"),
        ('live_strategy_operator_events', 'r'::"char"),
        ('live_strategy_runtime_acknowledgements', 'r'::"char"),
        ('live_strategy_execution_authorizations_id_seq', 'S'::"char"),
        ('live_strategy_execution_authorization_events_id_seq', 'S'::"char"),
        ('live_strategy_operator_events_id_seq', 'S'::"char"),
        ('live_strategy_runtime_acknowledgements_id_seq', 'S'::"char")
    )
    SELECT 1
    FROM required
    LEFT JOIN pg_namespace namespace ON namespace.nspname = 'public'
    LEFT JOIN pg_class actual
      ON actual.relnamespace = namespace.oid
     AND actual.relname = required.object_name
    WHERE actual.relkind IS DISTINCT FROM required.expected_relkind
  ) THEN
    RAISE EXCEPTION 'required #1943 table or sequence is missing or has the wrong kind; refusing to grant privileges';
  END IF;

  EXECUTE format('GRANT SELECT, INSERT, UPDATE ON TABLE public.%I TO %I',
                 'live_strategy_execution_authorizations', configured_runtime_role);
  EXECUTE format('GRANT SELECT, INSERT ON TABLE public.%I TO %I',
                 'live_strategy_execution_authorization_events', configured_runtime_role);
  EXECUTE format('GRANT SELECT, INSERT ON TABLE public.%I TO %I',
                 'live_strategy_operator_events', configured_runtime_role);
  EXECUTE format('GRANT SELECT, INSERT, UPDATE ON TABLE public.%I TO %I',
                 'live_strategy_runtime_acknowledgements', configured_runtime_role);

  FOREACH required_sequence IN ARRAY ARRAY[
    'live_strategy_execution_authorizations_id_seq',
    'live_strategy_execution_authorization_events_id_seq',
    'live_strategy_operator_events_id_seq',
    'live_strategy_runtime_acknowledgements_id_seq'
  ] LOOP
    EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE public.%I TO %I',
                   required_sequence, configured_runtime_role);
  END LOOP;

  -- These histories are append-only. REVOKE is idempotent and the effective
  -- privilege assertions below catch unsafe grants inherited from PUBLIC or a
  -- role membership rather than silently declaring the policy repaired.
  FOREACH required_table IN ARRAY ARRAY[
    'live_strategy_execution_authorization_events',
    'live_strategy_operator_events'
  ] LOOP
    EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM %I',
                   required_table, configured_runtime_role);
  END LOOP;
END
$runtime_grants$;

DO $verify_runtime_grants$
DECLARE
  configured_runtime_role text := current_setting('ralph.runtime_role', true);
  required_table text;
  required_sequence text;
BEGIN
  FOREACH required_table IN ARRAY ARRAY[
    'live_strategy_execution_authorizations',
    'live_strategy_execution_authorization_events',
    'live_strategy_operator_events',
    'live_strategy_runtime_acknowledgements'
  ] LOOP
    IF NOT has_table_privilege(configured_runtime_role, format('public.%I', required_table), 'SELECT')
       OR NOT has_table_privilege(configured_runtime_role, format('public.%I', required_table), 'INSERT') THEN
      RAISE EXCEPTION 'post-migration check failed: runtime role lacks required SELECT/INSERT on %', required_table;
    END IF;
  END LOOP;

  FOREACH required_table IN ARRAY ARRAY[
    'live_strategy_execution_authorizations',
    'live_strategy_runtime_acknowledgements'
  ] LOOP
    IF NOT has_table_privilege(configured_runtime_role, format('public.%I', required_table), 'UPDATE') THEN
      RAISE EXCEPTION 'post-migration check failed: runtime role lacks required UPDATE on %', required_table;
    END IF;
  END LOOP;

  FOREACH required_sequence IN ARRAY ARRAY[
    'live_strategy_execution_authorizations_id_seq',
    'live_strategy_execution_authorization_events_id_seq',
    'live_strategy_operator_events_id_seq',
    'live_strategy_runtime_acknowledgements_id_seq'
  ] LOOP
    IF NOT has_sequence_privilege(configured_runtime_role, format('public.%I', required_sequence), 'USAGE')
       OR NOT has_sequence_privilege(configured_runtime_role, format('public.%I', required_sequence), 'SELECT') THEN
      RAISE EXCEPTION 'post-migration check failed: runtime role lacks required USAGE/SELECT on %', required_sequence;
    END IF;
  END LOOP;

  FOREACH required_table IN ARRAY ARRAY[
    'live_strategy_execution_authorization_events',
    'live_strategy_operator_events'
  ] LOOP
    IF has_table_privilege(configured_runtime_role, format('public.%I', required_table), 'UPDATE')
       OR has_table_privilege(configured_runtime_role, format('public.%I', required_table), 'DELETE')
       OR has_table_privilege(configured_runtime_role, format('public.%I', required_table), 'TRUNCATE') THEN
      RAISE EXCEPTION 'post-migration check failed: runtime role retains append-only mutation privilege on %', required_table;
    END IF;
  END LOOP;
END
$verify_runtime_grants$;

COMMIT;
