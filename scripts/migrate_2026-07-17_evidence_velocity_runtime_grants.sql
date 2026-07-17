-- #1099: least-privilege runtime access for observe-only evidence-velocity plans.
--
-- Run this through an administrative/owner connection, never through the
-- scheduled runtime DATABASE_URL. runtime_role names the role to receive the
-- grants, for example:
--   psql "$ADMIN_DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph -f "$0"
--
-- This migration grants no source, trading, bench, live, account, DDL, or
-- procedure EXECUTE access. Apply, repair, replacement, rollback, and audit
-- workflows remain owner/admin operations outside the observe runtime.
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

-- Identity and preflight output deliberately precede DCL. The supplied role is
-- data, never interpolated into SQL identifiers without format(..., %I).
SELECT current_database(), inet_server_port(), current_user,
       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS current_user_is_superuser,
       :'runtime_role' AS configured_runtime_role;

SELECT EXISTS (
  SELECT 1 FROM pg_roles WHERE rolname = :'runtime_role'
) AS runtime_role_exists;

WITH required(object_name, expected_relkind) AS (
  VALUES
    ('evidence_velocity_plans', 'r'::"char"),
    ('evidence_velocity_actions', 'r'::"char"),
    ('evidence_velocity_producer_freshness', 'r'::"char"),
    ('evidence_velocity_target_allocations', 'r'::"char"),
    ('evidence_velocity_target_blockers', 'r'::"char"),
    ('evidence_velocity_repair_cycles', 'r'::"char"),
    ('evidence_velocity_baseline_audits', 'r'::"char"),
    ('evidence_velocity_applied_actions', 'r'::"char"),
    ('evidence_velocity_rollback_manifests', 'r'::"char"),
    ('evidence_velocity_plans_id_seq', 'S'::"char"),
    ('evidence_velocity_actions_id_seq', 'S'::"char"),
    ('evidence_velocity_repair_cycles_id_seq', 'S'::"char")
)
SELECT required.object_name,
       required.expected_relkind AS expected_kind,
       COALESCE(actual.relkind::text, 'missing') AS actual_kind,
       COALESCE(owner_role.rolname, 'missing') AS object_owner
FROM required
LEFT JOIN pg_namespace namespace ON namespace.nspname = 'public'
LEFT JOIN pg_class actual
  ON actual.relnamespace = namespace.oid
 AND actual.relname = required.object_name
LEFT JOIN pg_roles owner_role ON owner_role.oid = actual.relowner
ORDER BY required.object_name;

WITH required(regprocedure_name) AS (
  VALUES
    ('public.apply_evidence_velocity_release(bigint,text)'),
    ('public.apply_evidence_velocity_replacement(bigint,text,uuid,text,integer)'),
    ('public.record_evidence_velocity_repair_cycle(bigint,integer,text,text,text,text)'),
    ('public.rollback_evidence_velocity_action(bigint,text)'),
    ('public.audit_evidence_velocity_allocator()'),
    ('public.assert_evidence_velocity_audit()'),
    ('public.assert_evidence_velocity_persisted_evidence()')
)
SELECT required.regprocedure_name,
       COALESCE(resolved.oid::text, 'missing') AS actual_function,
       COALESCE(owner_role.rolname, 'missing') AS function_owner
FROM required
LEFT JOIN LATERAL (
  SELECT to_regprocedure(required.regprocedure_name) AS oid
) resolved ON true
LEFT JOIN pg_proc procedure ON procedure.oid = resolved.oid
LEFT JOIN pg_roles owner_role ON owner_role.oid = procedure.proowner
ORDER BY required.regprocedure_name;

-- Retain the explicitly supplied psql variable as session state so the
-- transaction-scoped validator and grants do not depend on client-side flow.
SELECT set_config('ralph.runtime_role', :'runtime_role', false);

BEGIN;

DO $runtime_grants$
DECLARE
  configured_runtime_role text := current_setting('ralph.runtime_role', true);
  configured_runtime_oid oid;
  current_user_oid oid;
  executor_is_superuser boolean;
  relation_name text;
  procedure_oid regprocedure;
BEGIN
  IF configured_runtime_role IS NULL OR configured_runtime_role = '' THEN
    RAISE EXCEPTION 'runtime_role is required (pass -v runtime_role=<role>)';
  END IF;

  SELECT oid
    INTO configured_runtime_oid
    FROM pg_roles
   WHERE rolname = configured_runtime_role;
  IF configured_runtime_oid IS NULL THEN
    RAISE EXCEPTION 'configured runtime_role does not exist; refusing to grant privileges';
  END IF;

  SELECT oid, rolsuper INTO current_user_oid, executor_is_superuser
    FROM pg_roles WHERE rolname = current_user;
  IF current_user = configured_runtime_role THEN
    RAISE EXCEPTION 'current_user must not equal runtime_role; use an administrative/owner connection';
  END IF;
  IF (SELECT rolsuper FROM pg_roles WHERE oid = configured_runtime_oid) THEN
    RAISE EXCEPTION 'runtime_role must not be a superuser; refusing to grant privileges';
  END IF;
  IF pg_has_role(configured_runtime_role, current_user, 'MEMBER')
     OR pg_has_role(configured_runtime_role, current_user, 'USAGE') THEN
    RAISE EXCEPTION 'runtime_role must not inherit the current administrative role; refusing to grant privileges';
  END IF;

  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'public') THEN
    RAISE EXCEPTION 'public schema is missing; refusing to grant privileges';
  END IF;

  IF EXISTS (
    WITH required(object_name, expected_relkind) AS (
      VALUES
        ('evidence_velocity_plans', 'r'::"char"),
        ('evidence_velocity_actions', 'r'::"char"),
        ('evidence_velocity_producer_freshness', 'r'::"char"),
        ('evidence_velocity_target_allocations', 'r'::"char"),
        ('evidence_velocity_target_blockers', 'r'::"char"),
        ('evidence_velocity_repair_cycles', 'r'::"char"),
        ('evidence_velocity_baseline_audits', 'r'::"char"),
        ('evidence_velocity_applied_actions', 'r'::"char"),
        ('evidence_velocity_rollback_manifests', 'r'::"char"),
        ('evidence_velocity_plans_id_seq', 'S'::"char"),
        ('evidence_velocity_actions_id_seq', 'S'::"char"),
        ('evidence_velocity_repair_cycles_id_seq', 'S'::"char")
    )
    SELECT 1
    FROM required
    LEFT JOIN pg_namespace namespace ON namespace.nspname = 'public'
    LEFT JOIN pg_class actual
      ON actual.relnamespace = namespace.oid
     AND actual.relname = required.object_name
    WHERE actual.relkind IS DISTINCT FROM required.expected_relkind
  ) THEN
    RAISE EXCEPTION 'required evidence-velocity table or sequence is missing or has the wrong kind; refusing to grant privileges';
  END IF;

  IF EXISTS (
    WITH required(regprocedure_name) AS (
      VALUES
        ('public.apply_evidence_velocity_release(bigint,text)'),
        ('public.apply_evidence_velocity_replacement(bigint,text,uuid,text,integer)'),
        ('public.record_evidence_velocity_repair_cycle(bigint,integer,text,text,text,text)'),
        ('public.rollback_evidence_velocity_action(bigint,text)'),
        ('public.audit_evidence_velocity_allocator()'),
        ('public.assert_evidence_velocity_audit()'),
        ('public.assert_evidence_velocity_persisted_evidence()')
    )
    SELECT 1 FROM required WHERE to_regprocedure(regprocedure_name) IS NULL
  ) THEN
    RAISE EXCEPTION 'required evidence-velocity allocator function is missing; refusing to grant privileges';
  END IF;

  -- An owner has implicit, irrevocable privileges. Do not pretend an ACL reset
  -- can make this role observe-only if it owns a managed artifact.
  IF EXISTS (
    WITH managed_relation(object_name) AS (
      VALUES
        ('evidence_velocity_plans'),
        ('evidence_velocity_actions'),
        ('evidence_velocity_producer_freshness'),
        ('evidence_velocity_target_allocations'),
        ('evidence_velocity_target_blockers'),
        ('evidence_velocity_repair_cycles'),
        ('evidence_velocity_baseline_audits'),
        ('evidence_velocity_applied_actions'),
        ('evidence_velocity_rollback_manifests'),
        ('evidence_velocity_plans_id_seq'),
        ('evidence_velocity_actions_id_seq'),
        ('evidence_velocity_repair_cycles_id_seq')
    )
    SELECT 1
      FROM managed_relation
      JOIN pg_namespace namespace ON namespace.nspname = 'public'
      JOIN pg_class relation
        ON relation.relnamespace = namespace.oid
       AND relation.relname = managed_relation.object_name
     WHERE relation.relowner = configured_runtime_oid
    UNION ALL
    SELECT 1
      FROM pg_proc procedure
     WHERE procedure.oid IN (
       'public.apply_evidence_velocity_release(bigint,text)'::regprocedure,
       'public.apply_evidence_velocity_replacement(bigint,text,uuid,text,integer)'::regprocedure,
       'public.record_evidence_velocity_repair_cycle(bigint,integer,text,text,text,text)'::regprocedure,
       'public.rollback_evidence_velocity_action(bigint,text)'::regprocedure,
       'public.audit_evidence_velocity_allocator()'::regprocedure,
       'public.assert_evidence_velocity_audit()'::regprocedure,
       'public.assert_evidence_velocity_persisted_evidence()'::regprocedure
     )
       AND procedure.proowner = configured_runtime_oid
  ) THEN
    RAISE EXCEPTION 'runtime_role owns a managed evidence-velocity artifact; owner implicit privileges cannot be made observe-only';
  END IF;

  -- Changing a function ACL must be done by its owner. Superuser is the only
  -- explicit exception, detected above rather than assumed from connection use.
  IF NOT executor_is_superuser AND EXISTS (
    SELECT 1
    FROM pg_proc procedure
    WHERE procedure.oid IN (
      'public.apply_evidence_velocity_release(bigint,text)'::regprocedure,
      'public.apply_evidence_velocity_replacement(bigint,text,uuid,text,integer)'::regprocedure,
      'public.record_evidence_velocity_repair_cycle(bigint,integer,text,text,text,text)'::regprocedure,
      'public.rollback_evidence_velocity_action(bigint,text)'::regprocedure,
      'public.audit_evidence_velocity_allocator()'::regprocedure,
      'public.assert_evidence_velocity_audit()'::regprocedure,
      'public.assert_evidence_velocity_persisted_evidence()'::regprocedure
    )
      AND procedure.proowner <> current_user_oid
  ) THEN
    RAISE EXCEPTION 'current_user does not own every function whose ACL is changed; refusing to grant privileges';
  END IF;

  FOREACH procedure_oid IN ARRAY ARRAY[
    'public.apply_evidence_velocity_release(bigint,text)'::regprocedure,
    'public.apply_evidence_velocity_replacement(bigint,text,uuid,text,integer)'::regprocedure,
    'public.record_evidence_velocity_repair_cycle(bigint,integer,text,text,text,text)'::regprocedure,
    'public.rollback_evidence_velocity_action(bigint,text)'::regprocedure,
    'public.audit_evidence_velocity_allocator()'::regprocedure,
    'public.assert_evidence_velocity_audit()'::regprocedure,
    'public.assert_evidence_velocity_persisted_evidence()'::regprocedure
  ] LOOP
    -- These functions remain SECURITY INVOKER. The observe role never gets an
    -- executable path over the bench/live write, repair, rollback, or audit boundary.
    EXECUTE format('ALTER FUNCTION %s SECURITY INVOKER', procedure_oid);
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', procedure_oid);
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM %I', procedure_oid, configured_runtime_role);
  END LOOP;

  -- Reset only this role's access on allocator artifacts, then add the narrow
  -- observe set. This prevents a previous broad grant from surviving reapply.
  FOREACH relation_name IN ARRAY ARRAY[
    'evidence_velocity_plans',
    'evidence_velocity_actions',
    'evidence_velocity_producer_freshness',
    'evidence_velocity_target_allocations',
    'evidence_velocity_target_blockers',
    'evidence_velocity_repair_cycles',
    'evidence_velocity_baseline_audits',
    'evidence_velocity_applied_actions',
    'evidence_velocity_rollback_manifests'
  ] LOOP
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE %I.%I FROM %I', 'public', relation_name, configured_runtime_role);
  END LOOP;
  FOREACH relation_name IN ARRAY ARRAY[
    'evidence_velocity_plans_id_seq',
    'evidence_velocity_actions_id_seq',
    'evidence_velocity_repair_cycles_id_seq'
  ] LOOP
    EXECUTE format('REVOKE ALL PRIVILEGES ON SEQUENCE %I.%I FROM %I', 'public', relation_name, configured_runtime_role);
  END LOOP;

  FOREACH relation_name IN ARRAY ARRAY[
    'evidence_velocity_plans',
    'evidence_velocity_actions',
    'evidence_velocity_producer_freshness',
    'evidence_velocity_target_allocations',
    'evidence_velocity_target_blockers'
  ] LOOP
    EXECUTE format('GRANT SELECT, INSERT ON TABLE %I.%I TO %I', 'public', relation_name, configured_runtime_role);
  END LOOP;
  FOREACH relation_name IN ARRAY ARRAY[
    'evidence_velocity_baseline_audits',
    'evidence_velocity_applied_actions',
    'evidence_velocity_rollback_manifests'
  ] LOOP
    EXECUTE format('GRANT SELECT ON TABLE %I.%I TO %I', 'public', relation_name, configured_runtime_role);
  END LOOP;
  FOREACH relation_name IN ARRAY ARRAY[
    'evidence_velocity_plans_id_seq',
    'evidence_velocity_actions_id_seq'
  ] LOOP
    EXECUTE format('GRANT USAGE ON SEQUENCE %I.%I TO %I', 'public', relation_name, configured_runtime_role);
  END LOOP;
  -- Object grants are unusable without schema lookup. This adds USAGE only;
  -- it deliberately does not alter any pre-existing CREATE privilege.
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', 'public', configured_runtime_role);

  -- REVOKE only changes direct ACL entries. Validate the role's effective
  -- privileges so inherited grants cannot silently reopen the observe boundary.
  IF NOT has_schema_privilege(configured_runtime_role, 'public', 'USAGE') THEN
    RAISE EXCEPTION 'runtime_role lacks effective USAGE on schema public after grant; refusing to continue';
  END IF;

  IF EXISTS (
    WITH expected(object_name, privilege, allowed) AS (
      VALUES
        ('evidence_velocity_plans', 'SELECT', true),
        ('evidence_velocity_plans', 'INSERT', true),
        ('evidence_velocity_actions', 'SELECT', true),
        ('evidence_velocity_actions', 'INSERT', true),
        ('evidence_velocity_producer_freshness', 'SELECT', true),
        ('evidence_velocity_producer_freshness', 'INSERT', true),
        ('evidence_velocity_target_allocations', 'SELECT', true),
        ('evidence_velocity_target_allocations', 'INSERT', true),
        ('evidence_velocity_target_blockers', 'SELECT', true),
        ('evidence_velocity_target_blockers', 'INSERT', true),
        ('evidence_velocity_baseline_audits', 'SELECT', true),
        ('evidence_velocity_applied_actions', 'SELECT', true),
        ('evidence_velocity_rollback_manifests', 'SELECT', true)
    ),
    managed_table(object_name) AS (
      VALUES
        ('evidence_velocity_plans'),
        ('evidence_velocity_actions'),
        ('evidence_velocity_producer_freshness'),
        ('evidence_velocity_target_allocations'),
        ('evidence_velocity_target_blockers'),
        ('evidence_velocity_repair_cycles'),
        ('evidence_velocity_baseline_audits'),
        ('evidence_velocity_applied_actions'),
        ('evidence_velocity_rollback_manifests')
    ),
    table_privilege(privilege) AS (
      VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE'), ('REFERENCES'), ('TRIGGER')
    )
    SELECT 1
      FROM managed_table
      CROSS JOIN table_privilege
      LEFT JOIN expected
        ON expected.object_name = managed_table.object_name
       AND expected.privilege = table_privilege.privilege
     WHERE has_table_privilege(
       configured_runtime_role,
       format('%I.%I', 'public', managed_table.object_name),
       table_privilege.privilege
     ) IS DISTINCT FROM COALESCE(expected.allowed, false)
  ) THEN
    RAISE EXCEPTION 'effective runtime table privileges do not match the observe allowlist; refusing to continue';
  END IF;

  IF EXISTS (
    WITH expected(object_name, privilege, allowed) AS (
      VALUES
        ('evidence_velocity_plans_id_seq', 'USAGE', true),
        ('evidence_velocity_actions_id_seq', 'USAGE', true)
    ),
    managed_sequence(object_name) AS (
      VALUES
        ('evidence_velocity_plans_id_seq'),
        ('evidence_velocity_actions_id_seq'),
        ('evidence_velocity_repair_cycles_id_seq')
    ),
    sequence_privilege(privilege) AS (
      VALUES ('USAGE'), ('SELECT'), ('UPDATE')
    )
    SELECT 1
      FROM managed_sequence
      CROSS JOIN sequence_privilege
      LEFT JOIN expected
        ON expected.object_name = managed_sequence.object_name
       AND expected.privilege = sequence_privilege.privilege
     WHERE has_sequence_privilege(
       configured_runtime_role,
       format('%I.%I', 'public', managed_sequence.object_name),
       sequence_privilege.privilege
     ) IS DISTINCT FROM COALESCE(expected.allowed, false)
  ) THEN
    RAISE EXCEPTION 'effective runtime sequence privileges do not match the observe allowlist; refusing to continue';
  END IF;

  IF EXISTS (
    SELECT 1
      FROM unnest(ARRAY[
        'public.apply_evidence_velocity_release(bigint,text)'::regprocedure,
        'public.apply_evidence_velocity_replacement(bigint,text,uuid,text,integer)'::regprocedure,
        'public.record_evidence_velocity_repair_cycle(bigint,integer,text,text,text,text)'::regprocedure,
        'public.rollback_evidence_velocity_action(bigint,text)'::regprocedure,
        'public.audit_evidence_velocity_allocator()'::regprocedure,
        'public.assert_evidence_velocity_audit()'::regprocedure,
        'public.assert_evidence_velocity_persisted_evidence()'::regprocedure
      ]) AS managed_function(procedure_oid)
     WHERE has_function_privilege(configured_runtime_role, managed_function.procedure_oid, 'EXECUTE')
  ) THEN
    RAISE EXCEPTION 'runtime_role retains effective EXECUTE on a managed allocator function; refusing to continue';
  END IF;
END
$runtime_grants$;

COMMIT;
