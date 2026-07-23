-- Follow-up to #1108: the archetype catalog runtime grants under-scoped
-- archetype_certificate_events to SELECT, but the publication path in
-- scripts/archetype_verify.py INSERTs into it (lines ~800 and ~915). The whole
-- verdict publication runs in one transaction, so the missing INSERT rolled the
-- entire run back nightly from 2026-07-15 onward:
--
--   ALARM: archetype verdict publication failed; rolled back:
--   (psycopg2.errors.InsufficientPrivilege) permission denied for table
--   archetype_certificate_events
--
-- The id column defaults to nextval('archetype_certificate_events_id_seq'), so
-- the sequence grant is required for the INSERT to succeed — granting the table
-- alone is not sufficient.
--
-- Least privilege is preserved: SELECT + INSERT only. archetype_verify never
-- UPDATEs or DELETEs this table (it is an append-only event log guarded by a
-- unique idempotency_key), so no mutation privilege is granted here.
--
-- Invoke with an explicit psql variable, matching the #1108 migration:
--   psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph -f "$0"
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

WITH required(object_name, expected_relkind) AS (
  VALUES
    ('archetype_certificate_events', 'r'::"char"),
    ('archetype_certificate_events_id_seq', 'S'::"char")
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

  IF EXISTS (
    WITH required(object_name, expected_relkind) AS (
      VALUES
        ('archetype_certificate_events', 'r'::"char"),
        ('archetype_certificate_events_id_seq', 'S'::"char")
    )
    SELECT 1
    FROM required
    LEFT JOIN pg_namespace namespace ON namespace.nspname = 'public'
    LEFT JOIN pg_class actual
      ON actual.relnamespace = namespace.oid
     AND actual.relname = required.object_name
    WHERE actual.relkind IS DISTINCT FROM required.expected_relkind
  ) THEN
    RAISE EXCEPTION 'required certificate-event table or sequence is missing or has the wrong kind; refusing to grant privileges';
  END IF;

  EXECUTE format(
    'GRANT SELECT, INSERT ON TABLE %I.%I TO %I',
    'public', 'archetype_certificate_events', configured_runtime_role
  );
  EXECUTE format(
    'GRANT USAGE, SELECT ON SEQUENCE %I.%I TO %I',
    'public', 'archetype_certificate_events_id_seq', configured_runtime_role
  );

  -- The 2026-07-20 incident fix applied UPDATE as well while restoring service.
  -- This table is an append-only event log; revoke the over-grant so the
  -- committed DDL is the single source of truth for runtime privilege.
  EXECUTE format(
    'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE %I.%I FROM %I',
    'public', 'archetype_certificate_events', configured_runtime_role
  );
END
$runtime_grants$;

-- Structural proof: the runtime role must end this migration able to append a
-- certificate event and unable to rewrite history.
DO $verify$
DECLARE
  configured_runtime_role text := current_setting('ralph.runtime_role', true);
BEGIN
  IF NOT has_table_privilege(configured_runtime_role, 'public.archetype_certificate_events', 'INSERT') THEN
    RAISE EXCEPTION 'post-migration check failed: runtime role cannot INSERT archetype_certificate_events';
  END IF;
  IF NOT has_sequence_privilege(configured_runtime_role, 'public.archetype_certificate_events_id_seq', 'USAGE') THEN
    RAISE EXCEPTION 'post-migration check failed: runtime role lacks USAGE on archetype_certificate_events_id_seq';
  END IF;
  IF has_table_privilege(configured_runtime_role, 'public.archetype_certificate_events', 'UPDATE') THEN
    RAISE EXCEPTION 'post-migration check failed: runtime role retains UPDATE on an append-only event log';
  END IF;
END
$verify$;

COMMIT;
