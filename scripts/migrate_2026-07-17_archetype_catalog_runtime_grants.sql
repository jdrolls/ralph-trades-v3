-- #1108: least-privilege runtime access for archetype catalog publication.
-- Invoke with an explicit psql variable, for example:
--   psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph -f "$0"
-- This migration grants no source, trading, seat, or account-table access.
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

WITH required(object_name, expected_relkind) AS (
  VALUES
    ('archetype_certificate_events', 'r'::"char"),
    ('archetype_catalog_snapshots', 'r'::"char"),
    ('archetype_catalog_targets', 'r'::"char"),
    ('archetype_catalog_snapshots_id_seq', 'S'::"char")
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

-- Retain the explicitly supplied psql variable as session state so the
-- transaction-scoped validator and grants do not depend on client-side control
-- flow or unsupported psql exit-code arguments.
SELECT set_config('ralph.runtime_role', :'runtime_role', false);

BEGIN;

DO $runtime_grants$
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

  IF EXISTS (
    WITH required(object_name, expected_relkind) AS (
      VALUES
        ('archetype_certificate_events', 'r'::"char"),
        ('archetype_catalog_snapshots', 'r'::"char"),
        ('archetype_catalog_targets', 'r'::"char"),
        ('archetype_catalog_snapshots_id_seq', 'S'::"char")
    )
    SELECT 1
    FROM required
    LEFT JOIN pg_namespace namespace ON namespace.nspname = 'public'
    LEFT JOIN pg_class actual
      ON actual.relnamespace = namespace.oid
     AND actual.relname = required.object_name
    WHERE actual.relkind IS DISTINCT FROM required.expected_relkind
  ) THEN
    RAISE EXCEPTION 'required catalog table or sequence is missing or has the wrong kind; refusing to grant privileges';
  END IF;

  EXECUTE format(
    'GRANT SELECT ON TABLE %I.%I TO %I',
    'public', 'archetype_certificate_events', configured_runtime_role
  );
  EXECUTE format(
    'GRANT SELECT, INSERT, UPDATE ON TABLE %I.%I TO %I',
    'public', 'archetype_catalog_snapshots', configured_runtime_role
  );
  EXECUTE format(
    'GRANT SELECT, INSERT, UPDATE ON TABLE %I.%I TO %I',
    'public', 'archetype_catalog_targets', configured_runtime_role
  );
  EXECUTE format(
    'GRANT USAGE, SELECT ON SEQUENCE %I.%I TO %I',
    'public', 'archetype_catalog_snapshots_id_seq', configured_runtime_role
  );
END
$runtime_grants$;

COMMIT;
