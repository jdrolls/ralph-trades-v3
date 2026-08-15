-- #1584: owner-only, least-privilege database identity for the inert responder.
--
-- Run only from a PostgreSQL-owner shell after the incident-observer migration:
--   export RALPH_RESPONDER_POSTGRES_PASSWORD
--   psql -X -d ralph -v ON_ERROR_STOP=1 \
--     -f scripts/migrate_2026-08-14_incident_responder_role.sql
-- \getenv imports the password from psql's environment rather than a command
-- argument. This file never prints or stores the secret. Do not run it as the
-- ralph runtime role.
\set ON_ERROR_STOP on
\getenv RALPH_RESPONDER_POSTGRES_PASSWORD RALPH_RESPONDER_POSTGRES_PASSWORD

-- An unset \getenv variable expands to empty; compute only a boolean from it
-- before entering PL/pgSQL.  Do not use CASE ... 1 / 0: PostgreSQL may fold
-- that constant expression even on the successful branch.
SELECT CASE WHEN length(:'RALPH_RESPONDER_POSTGRES_PASSWORD') > 0
  THEN 'on' ELSE 'off' END AS responder_password_present \gset
SELECT set_config('ralph.responder_password_present', :'responder_password_present', false);

-- This runs before BEGIN, role creation, or any grant/revoke.  A PL/pgSQL
-- exception is a reliable ON_ERROR_STOP failure instead of a foldable SQL
-- assertion trick.
DO $$
BEGIN
  IF current_database() <> 'ralph' THEN
    RAISE EXCEPTION 'responder role migration requires database ralph, got %', current_database();
  END IF;
  IF current_user <> 'postgres' THEN
    RAISE EXCEPTION 'responder role migration must run as postgres, got %', current_user;
  END IF;
  IF current_setting('ralph.responder_password_present', true) <> 'on' THEN
    RAISE EXCEPTION 'RALPH_RESPONDER_POSTGRES_PASSWORD must be nonempty';
  END IF;
END
$$;

BEGIN;
SET LOCAL search_path = public, pg_catalog;
SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_responder')
  AS responder_role_exists \gset
\if :responder_role_exists
\else
CREATE ROLE ralph_responder LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOINHERIT NOREPLICATION NOBYPASSRLS;
\endif

DO $$
DECLARE
  required_columns text[];
  missing_columns text[];
  bad_constraints text[];
  unexpected_relations text[];
  relation_name text;
BEGIN
  IF current_database() <> 'ralph' THEN
    RAISE EXCEPTION 'responder role migration requires database ralph, got %', current_database();
  END IF;
  IF current_user <> 'postgres' THEN
    RAISE EXCEPTION 'responder role migration must run as postgres, got %', current_user;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'public') THEN
    RAISE EXCEPTION 'responder role migration requires public schema';
  END IF;

  FOREACH relation_name IN ARRAY ARRAY['incidents', 'remediation_attempts', 'incident_ownership_leases'] LOOP
    IF NOT EXISTS (
      SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'public' AND c.relname = relation_name AND c.relkind = 'r'
        AND c.relowner = 'postgres'::regrole
    ) THEN
      RAISE EXCEPTION 'responder role migration requires postgres-owned public.%', relation_name;
    END IF;
  END LOOP;

  required_columns := ARRAY[
    'incidents.incident_id', 'incidents.alert_type', 'incidents.classification',
    'incidents.lifecycle_state', 'incidents.activation_mode', 'incidents.sla_due_at',
    'remediation_attempts.attempt_id', 'remediation_attempts.incident_id',
    'remediation_attempts.attempt_state', 'remediation_attempts.activation_mode',
    'remediation_attempts.proposed_at', 'remediation_attempts.details',
    'incident_ownership_leases.lease_id', 'incident_ownership_leases.incident_id',
    'incident_ownership_leases.owner_id', 'incident_ownership_leases.lease_state',
    'incident_ownership_leases.acquired_at', 'incident_ownership_leases.expires_at',
    'incident_ownership_leases.released_at', 'incident_ownership_leases.activation_mode'
  ];
  SELECT array_agg(item ORDER BY item) INTO missing_columns
  FROM unnest(required_columns) AS item
  WHERE NOT EXISTS (
    SELECT 1 FROM pg_attribute a
    WHERE a.attrelid = ('public.' || split_part(item, '.', 1))::regclass
      AND a.attname = split_part(item, '.', 2) AND a.attnum > 0 AND NOT a.attisdropped
  );
  IF missing_columns IS NOT NULL THEN
    RAISE EXCEPTION 'responder role migration schema drift: missing columns %', array_to_string(missing_columns, ', ');
  END IF;

  SELECT array_agg(expected.name ORDER BY expected.name) INTO bad_constraints
  FROM (VALUES
    ('incidents'::text, 'incidents_classification_check'::text, 'actionable'::text),
    ('incidents'::text, 'incidents_lifecycle_state_check'::text, 'open'::text),
    ('incidents'::text, 'incidents_activation_mode_check'::text, 'monitoring_only'::text),
    ('remediation_attempts'::text, 'remediation_attempts_state_check'::text, 'proposed'::text),
    ('remediation_attempts'::text, 'remediation_attempts_mode_check'::text, 'monitoring_only'::text),
    ('incident_ownership_leases'::text, 'incident_ownership_leases_state_check'::text, 'active'::text),
    ('incident_ownership_leases'::text, 'incident_ownership_leases_mode_check'::text, 'monitoring_only'::text),
    ('incident_ownership_leases'::text, 'incident_ownership_leases_time_check'::text, 'expires_at'::text)
  ) AS expected(table_name, name, required_text)
  WHERE NOT EXISTS (
    SELECT 1 FROM pg_constraint con
    WHERE con.conrelid = ('public.' || expected.table_name)::regclass
      AND con.conname = expected.name AND con.contype = 'c'
      AND pg_get_constraintdef(con.oid) LIKE '%' || expected.required_text || '%'
  );
  IF bad_constraints IS NOT NULL THEN
    RAISE EXCEPTION 'responder role migration constraint drift: %', array_to_string(bad_constraints, ', ');
  END IF;

  -- A role cannot acquire authority through membership, inheritance, role
  -- attributes, broad relation access, schemas, functions, or sequences.
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_responder') THEN
    IF EXISTS (
      SELECT 1 FROM pg_roles WHERE rolname = 'ralph_responder'
        AND (NOT rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolinherit
             OR rolreplication OR rolbypassrls)
    ) OR EXISTS (
      SELECT 1 FROM pg_auth_members m
      WHERE m.member = 'ralph_responder'::regrole OR m.roleid = 'ralph_responder'::regrole
    ) THEN
      RAISE EXCEPTION 'existing ralph_responder has unexpected attributes or role membership';
    END IF;
  END IF;

  IF pg_has_role('ralph_responder', 'postgres', 'MEMBER')
     OR pg_has_role('ralph_responder', 'postgres', 'USAGE') THEN
    RAISE EXCEPTION 'ralph_responder must not be able to use postgres';
  END IF;

  -- Target-table rights must already be either absent or exactly re-applicable.
  -- Inspect direct table ACLs instead of has_table_privilege: PostgreSQL may
  -- report a permitted column grant as a table privilege, which would make a
  -- correct second apply fail. Any table-wide responder or PUBLIC grant is
  -- broader than this column-scoped contract and is still rejected.
  IF EXISTS (
       SELECT 1
       FROM pg_class c
       CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) acl
       WHERE c.oid IN ('public.incidents'::regclass, 'public.remediation_attempts'::regclass,
                       'public.incident_ownership_leases'::regclass)
         AND acl.grantee IN ('ralph_responder'::regrole, 0)
     )
     OR EXISTS (
       SELECT 1
       FROM information_schema.column_privileges granted
       WHERE granted.grantee = 'ralph_responder'
         AND granted.table_schema = 'public'
         AND granted.table_name IN ('incidents', 'remediation_attempts', 'incident_ownership_leases')
         AND NOT EXISTS (
           SELECT 1
           FROM (VALUES
             ('incidents'::text, 'incident_id'::text, 'SELECT'::text),
             ('incidents', 'incident_id', 'UPDATE'),
             ('incidents', 'alert_type', 'SELECT'),
             ('incidents', 'classification', 'SELECT'),
             ('incidents', 'lifecycle_state', 'SELECT'),
             ('incidents', 'activation_mode', 'SELECT'),
             ('incidents', 'sla_due_at', 'SELECT'),
             ('remediation_attempts', 'attempt_id', 'SELECT'),
             ('remediation_attempts', 'incident_id', 'SELECT'),
             ('remediation_attempts', 'attempt_state', 'SELECT'),
             ('remediation_attempts', 'activation_mode', 'SELECT'),
             ('remediation_attempts', 'proposed_at', 'SELECT'),
             ('remediation_attempts', 'details', 'SELECT'),
             ('incident_ownership_leases', 'lease_id', 'SELECT'),
             ('incident_ownership_leases', 'lease_id', 'INSERT'),
             ('incident_ownership_leases', 'incident_id', 'SELECT'),
             ('incident_ownership_leases', 'incident_id', 'INSERT'),
             ('incident_ownership_leases', 'owner_id', 'SELECT'),
             ('incident_ownership_leases', 'owner_id', 'INSERT'),
             ('incident_ownership_leases', 'lease_state', 'SELECT'),
             ('incident_ownership_leases', 'lease_state', 'UPDATE'),
             ('incident_ownership_leases', 'expires_at', 'SELECT'),
             ('incident_ownership_leases', 'expires_at', 'INSERT'),
             ('incident_ownership_leases', 'expires_at', 'UPDATE'),
             ('incident_ownership_leases', 'released_at', 'UPDATE'),
             ('incident_ownership_leases', 'activation_mode', 'INSERT')
           ) AS allowed(table_name, column_name, privilege_type)
           WHERE allowed.table_name = granted.table_name
             AND allowed.column_name = granted.column_name
             AND allowed.privilege_type = granted.privilege_type
         )
     ) OR EXISTS (
       -- A PUBLIC column grant is an effective responder capability too.  It
       -- cannot be normalized safely without changing other application users,
       -- so fail closed rather than silently accepting it.
       SELECT 1
       FROM information_schema.column_privileges granted
       WHERE granted.grantee = 'PUBLIC' AND granted.table_schema = 'public'
  ) THEN
    RAISE EXCEPTION 'existing ralph_responder or PUBLIC column privileges exceed the responder contract';
  END IF;
  -- A matching policy name alone is not safe: a pre-existing policy could
  -- permit incident mutation or an arbitrary lease owner. Accept only the
  -- exact policies this migration creates, so a repeat apply remains safe.
  IF EXISTS (
    SELECT 1
    FROM pg_policy p
    WHERE 'ralph_responder'::regrole = ANY (p.polroles)
      AND NOT EXISTS (
        SELECT 1
        FROM (VALUES
          ('public.incidents'::regclass, 'ralph_responder_incidents_select'::name, 'r'::"char", 'true'::text, ''::text),
          ('public.incidents'::regclass, 'ralph_responder_incidents_lock_only'::name, 'w'::"char", 'true'::text, 'false'::text),
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_select'::name, 'r'::"char", 'true'::text, ''::text),
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_insert'::name, 'a'::"char", ''::text, '((owner_id = ANY (ARRAY[''ralph-responder''::text, ''dorax''::text])) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_update'::name, 'w'::"char", 'true'::text, '((owner_id = ANY (ARRAY[''ralph-responder''::text, ''dorax''::text])) AND (activation_mode = ''monitoring_only''::text))'::text),
          -- The deployed #1584 shape is the sole approved predecessor.  It is
          -- accepted only here so this migration can upgrade it in place.
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_insert'::name, 'a'::"char", ''::text, '((owner_id = ''ralph-responder''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_update'::name, 'w'::"char", 'true'::text, '((owner_id = ''ralph-responder''::text) AND (activation_mode = ''monitoring_only''::text))'::text)
        ) AS expected(relid, policy_name, policy_command, using_expression, check_expression)
        WHERE (p.polrelid, p.polname, p.polcmd, p.polpermissive, p.polroles)
            = (expected.relid, expected.policy_name, expected.policy_command, true, ARRAY['ralph_responder'::regrole]::oid[])
          AND COALESCE(pg_get_expr(p.polqual, p.polrelid), '') = expected.using_expression
          AND COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '') = expected.check_expression
      )
  ) THEN
    RAISE EXCEPTION 'existing ralph_responder has an unexpected row-security policy';
  END IF;

  -- Check direct ACL entries rather than PUBLIC's normal pg_catalog/function
  -- defaults: those defaults are not responder-specific capabilities and
  -- revoking them would change unrelated database users. Any responder-specific
  -- ACL outside the three declared relations is configuration drift.
  SELECT array_agg(n.nspname || '.' || c.relname ORDER BY n.nspname, c.relname)
    INTO unexpected_relations
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault(
    CASE WHEN c.relkind = 'S' THEN 'S'::"char" ELSE 'r'::"char" END, c.relowner))) acl
  WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S')
    AND (n.nspname <> 'public' OR c.relname NOT IN
      ('incidents', 'remediation_attempts', 'incident_ownership_leases'))
    AND acl.grantee = 'ralph_responder'::regrole;
  IF unexpected_relations IS NOT NULL THEN
    RAISE EXCEPTION 'ralph_responder has unexpected direct relation privileges: %', array_to_string(unexpected_relations, ', ');
  END IF;
  -- PUBLIC table/sequence ACLs are effective responder access too; unlike
  -- pg_catalog's built-in function defaults, these expose application data.
  IF EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
      AND c.relname NOT IN ('incidents', 'remediation_attempts', 'incident_ownership_leases')
      AND CASE WHEN c.relkind = 'S'
        THEN has_sequence_privilege('ralph_responder', c.oid, 'USAGE')
          OR has_sequence_privilege('ralph_responder', c.oid, 'SELECT')
          OR has_sequence_privilege('ralph_responder', c.oid, 'UPDATE')
        ELSE has_table_privilege('ralph_responder', c.oid, 'SELECT')
          OR has_table_privilege('ralph_responder', c.oid, 'INSERT')
          OR has_table_privilege('ralph_responder', c.oid, 'UPDATE')
          OR has_table_privilege('ralph_responder', c.oid, 'DELETE')
          OR has_table_privilege('ralph_responder', c.oid, 'TRUNCATE')
          OR has_table_privilege('ralph_responder', c.oid, 'REFERENCES')
          OR has_table_privilege('ralph_responder', c.oid, 'TRIGGER')
      END
  ) THEN
    RAISE EXCEPTION 'ralph_responder inherits unexpected public application-relation privileges';
  END IF;
  IF has_schema_privilege('ralph_responder', 'public', 'CREATE') THEN
    RAISE EXCEPTION 'ralph_responder must not have CREATE on public schema';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_namespace n
    CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) acl
    WHERE acl.grantee = 'ralph_responder'::regrole
      AND NOT (n.nspname = 'public' AND acl.privilege_type = 'USAGE')
  ) OR EXISTS (
    SELECT 1 FROM pg_database d
    CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) acl
    WHERE d.datname = current_database() AND acl.grantee = 'ralph_responder'::regrole
      AND acl.privilege_type <> 'CONNECT'
  ) OR EXISTS (
    SELECT 1 FROM pg_proc p
    CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) acl
    WHERE acl.grantee = 'ralph_responder'::regrole
  ) OR EXISTS (
    -- PostgreSQL grants PUBLIC EXECUTE on ordinary SECURITY INVOKER routines
    -- by default. That baseline is not responder-specific authority: calls
    -- still run with the responder's table and sequence privileges. SECURITY
    -- DEFINER execution, however, can exercise an owner's authority, so any
    -- effective responder execution of one is unsafe (whether via PUBLIC or
    -- another ACL path) and must fail before this migration broadens access.
    SELECT 1
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public'
      AND p.prosecdef
      AND has_function_privilege('ralph_responder', p.oid, 'EXECUTE')
  ) OR EXISTS (
    SELECT 1 FROM pg_default_acl d
    CROSS JOIN LATERAL aclexplode(d.defaclacl) acl
    WHERE acl.grantee IN ('ralph_responder'::regrole, 0)
  ) THEN
    RAISE EXCEPTION 'ralph_responder has unexpected direct, default, schema, database, or function privileges';
  END IF;
END
$$;

-- Password assignment is deliberately psql-variable based; psql quotes it as
-- a literal and this migration never prints it.
ALTER ROLE ralph_responder PASSWORD :'RALPH_RESPONDER_POSTGRES_PASSWORD';

REVOKE ALL PRIVILEGES ON DATABASE ralph FROM ralph_responder;
REVOKE ALL PRIVILEGES ON SCHEMA public FROM ralph_responder;
REVOKE ALL PRIVILEGES ON TABLE public.incidents, public.remediation_attempts,
  public.incident_ownership_leases FROM ralph_responder;

GRANT CONNECT ON DATABASE ralph TO ralph_responder;
GRANT USAGE ON SCHEMA public TO ralph_responder;
GRANT SELECT (incident_id, alert_type, classification, lifecycle_state, activation_mode, sla_due_at),
  UPDATE (incident_id) ON TABLE public.incidents TO ralph_responder;
GRANT SELECT (attempt_id, incident_id, attempt_state, activation_mode, proposed_at, details)
  ON TABLE public.remediation_attempts TO ralph_responder;
GRANT SELECT (lease_id, incident_id, owner_id, lease_state, expires_at),
  INSERT (lease_id, incident_id, owner_id, expires_at, activation_mode),
  UPDATE (lease_state, expires_at, released_at)
  ON TABLE public.incident_ownership_leases TO ralph_responder;

-- PostgreSQL requires UPDATE for SELECT ... FOR UPDATE.  RLS supplies the
-- missing distinction: lock-compatible reads are permitted, but every actual
-- incidents UPDATE fails its WITH CHECK predicate.  Existing ralph access is
-- explicitly preserved by its policy rather than being implicitly weakened.
ALTER TABLE public.incidents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.incident_ownership_leases ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incidents'::regclass AND polname = 'ralph_incidents_existing_access') THEN
    CREATE POLICY ralph_incidents_existing_access ON public.incidents FOR ALL TO ralph USING (true) WITH CHECK (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incidents'::regclass AND polname = 'ralph_responder_incidents_select') THEN
    CREATE POLICY ralph_responder_incidents_select ON public.incidents FOR SELECT TO ralph_responder USING (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incidents'::regclass AND polname = 'ralph_responder_incidents_lock_only') THEN
    CREATE POLICY ralph_responder_incidents_lock_only ON public.incidents FOR UPDATE TO ralph_responder USING (true) WITH CHECK (false);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incident_ownership_leases'::regclass AND polname = 'ralph_leases_existing_select') THEN
    CREATE POLICY ralph_leases_existing_select ON public.incident_ownership_leases FOR SELECT TO ralph USING (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incident_ownership_leases'::regclass AND polname = 'ralph_responder_leases_select') THEN
    CREATE POLICY ralph_responder_leases_select ON public.incident_ownership_leases FOR SELECT TO ralph_responder USING (true);
  END IF;
  -- Upgrade only the known exact #1584 predecessor.  The preceding policy
  -- allowlist rejects any other responder-owned shape; a same-name policy for
  -- another role remains untouched and causes CREATE POLICY to fail closed.
  IF EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incident_ownership_leases'::regclass AND polname = 'ralph_responder_leases_insert' AND polroles = ARRAY['ralph_responder'::regrole]::oid[]) THEN
    ALTER POLICY ralph_responder_leases_insert ON public.incident_ownership_leases
      WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');
  ELSE
    CREATE POLICY ralph_responder_leases_insert ON public.incident_ownership_leases FOR INSERT TO ralph_responder WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');
  END IF;
  IF EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incident_ownership_leases'::regclass AND polname = 'ralph_responder_leases_update' AND polroles = ARRAY['ralph_responder'::regrole]::oid[]) THEN
    ALTER POLICY ralph_responder_leases_update ON public.incident_ownership_leases
      USING (true) WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');
  ELSE
    CREATE POLICY ralph_responder_leases_update ON public.incident_ownership_leases FOR UPDATE TO ralph_responder USING (true) WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');
  END IF;
END
$$;

-- Re-assert the final shape after the only permitted legacy transition.  A
-- repeat apply therefore cannot leave the one-owner predecessor installed.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM (VALUES
      ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_insert'::name, 'a'::"char", ''::text, '((owner_id = ANY (ARRAY[''ralph-responder''::text, ''dorax''::text])) AND (activation_mode = ''monitoring_only''::text))'::text),
      ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_update'::name, 'w'::"char", 'true'::text, '((owner_id = ANY (ARRAY[''ralph-responder''::text, ''dorax''::text])) AND (activation_mode = ''monitoring_only''::text))'::text)
    ) AS expected(relid, policy_name, policy_command, using_expression, check_expression)
    WHERE NOT EXISTS (
      SELECT 1 FROM pg_policy p
      WHERE (p.polrelid, p.polname, p.polcmd, p.polpermissive, p.polroles)
          = (expected.relid, expected.policy_name, expected.policy_command, true, ARRAY['ralph_responder'::regrole]::oid[])
        AND COALESCE(pg_get_expr(p.polqual, p.polrelid), '') = expected.using_expression
        AND COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '') = expected.check_expression
    )
  ) THEN
    RAISE EXCEPTION 'ralph_responder lease policies do not match the final two-owner monitoring-only contract';
  END IF;
END
$$;

DO $$
BEGIN
  IF NOT has_database_privilege('ralph_responder', 'ralph', 'CONNECT')
     OR NOT has_schema_privilege('ralph_responder', 'public', 'USAGE')
     OR has_schema_privilege('ralph_responder', 'public', 'CREATE')
     OR NOT has_column_privilege('ralph_responder', 'public.incidents', 'incident_id', 'SELECT,UPDATE')
     OR NOT has_column_privilege('ralph_responder', 'public.incidents', 'alert_type', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.incidents', 'classification', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.incidents', 'lifecycle_state', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.incidents', 'activation_mode', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.incidents', 'sla_due_at', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.remediation_attempts', 'attempt_id', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.remediation_attempts', 'incident_id', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.remediation_attempts', 'attempt_state', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.remediation_attempts', 'activation_mode', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.remediation_attempts', 'proposed_at', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.remediation_attempts', 'details', 'SELECT')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'lease_id', 'SELECT,INSERT')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'incident_id', 'SELECT,INSERT')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'owner_id', 'SELECT,INSERT')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'lease_state', 'SELECT,UPDATE')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'expires_at', 'SELECT,INSERT,UPDATE')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'released_at', 'UPDATE')
     OR NOT has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'activation_mode', 'INSERT')
     OR has_table_privilege('ralph_responder', 'public.incidents', 'SELECT')
     OR has_table_privilege('ralph_responder', 'public.incidents', 'UPDATE')
     OR has_table_privilege('ralph_responder', 'public.incidents', 'INSERT,DELETE,TRUNCATE,REFERENCES,TRIGGER')
     OR has_table_privilege('ralph_responder', 'public.remediation_attempts', 'SELECT')
     OR has_table_privilege('ralph_responder', 'public.remediation_attempts', 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
     OR has_table_privilege('ralph_responder', 'public.incident_ownership_leases', 'DELETE,TRUNCATE,REFERENCES,TRIGGER')
     OR has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'owner_id', 'UPDATE')
     OR has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'activation_mode', 'UPDATE') THEN
    RAISE EXCEPTION 'ralph_responder grants do not match the least-privilege contract';
  END IF;
END
$$;

COMMIT;
