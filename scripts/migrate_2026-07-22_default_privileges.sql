-- #1150: default least-privilege runtime access for future postgres-owned objects.
-- Invoke with an explicit psql variable, for example:
--   psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph -f "$0"
-- ALTER DEFAULT PRIVILEGES affects only objects created after this migration.
\set ON_ERROR_STOP on

\if :{?runtime_role}
\else
\echo 'ERROR: runtime_role is required (pass -v runtime_role=<role>)'
DO $missing_runtime_role$
BEGIN
  RAISE EXCEPTION 'runtime_role is required (pass -v runtime_role=<role>)';
END
$missing_runtime_role$;
\endif

-- Identity and preflight output deliberately precede DCL. Confirm the target
-- before continuing; this migration does not infer a role or database identity.
SELECT current_database(), inet_server_port();
SELECT :'runtime_role' AS configured_runtime_role;

SELECT EXISTS (
  SELECT 1 FROM pg_roles WHERE rolname = :'runtime_role'
) AS runtime_role_exists;

SELECT EXISTS (
  SELECT 1 FROM pg_namespace WHERE nspname = 'public'
) AS public_schema_exists;

-- Retain the explicitly supplied psql variable as session state so the
-- transaction-scoped validator and DCL do not depend on client-side control flow.
SELECT set_config('ralph.runtime_role', :'runtime_role', false);

BEGIN;

DO $default_privs$
DECLARE
  configured_runtime_role text := current_setting('ralph.runtime_role', true);
BEGIN
  IF configured_runtime_role IS NULL OR configured_runtime_role = '' THEN
    RAISE EXCEPTION 'runtime_role is required (pass -v runtime_role=<role>)';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_roles WHERE rolname = configured_runtime_role
  ) THEN
    RAISE EXCEPTION 'configured runtime_role does not exist; refusing to grant privileges';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_namespace WHERE nspname = 'public'
  ) THEN
    RAISE EXCEPTION 'public schema is missing; refusing to grant privileges';
  END IF;

  -- Tables deliberately receive SELECT only. Runtime writes must remain
  -- explicit in the privilege manifest and corresponding grant migration.
  EXECUTE format(
    'ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT SELECT ON TABLES TO %I',
    configured_runtime_role
  );
  EXECUTE format(
    'ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I',
    configured_runtime_role
  );
END
$default_privs$;

COMMIT;
