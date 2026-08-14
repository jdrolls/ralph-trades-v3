-- #1584: additive, owner-only responder authority for trusted Buzz immediate intake.
-- Apply only as postgres after migrate_2026-08-13_incident_observer.sql and
-- migrate_2026-08-14_incident_responder_role.sql.  This grants no SECURITY
-- DEFINER function, no table-wide write, no alert_fires write, and no lease
-- authority beyond the prior responder-role migration.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = public, pg_catalog;

DO $$
DECLARE
  relation_name text;
  required_relations text[] := ARRAY['alert_fires','incidents','alert_observations','remediation_attempts','consequential_actions','incident_verification_evidence','incident_intake_runs'];
BEGIN
  IF current_database() <> 'ralph' OR current_user <> 'postgres' THEN
    RAISE EXCEPTION 'responder Buzz migration requires postgres on ralph';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph_responder') THEN
    RAISE EXCEPTION 'responder Buzz migration requires ralph_responder role migration first';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_auth_members WHERE member = 'ralph_responder'::regrole OR roleid = 'ralph_responder'::regrole) THEN
    RAISE EXCEPTION 'ralph_responder must not have role membership';
  END IF;
  FOREACH relation_name IN ARRAY required_relations LOOP
    IF NOT EXISTS (
      SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'public' AND c.relname = relation_name AND c.relkind = 'r'
        AND c.relowner = 'postgres'::regrole
    ) THEN
      RAISE EXCEPTION 'responder Buzz migration requires postgres-owned public.%', relation_name;
    END IF;
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public' AND p.prosecdef
      AND has_function_privilege('ralph_responder', p.oid, 'EXECUTE')
  ) THEN
    RAISE EXCEPTION 'ralph_responder must not execute SECURITY DEFINER functions';
  END IF;
END
$$;

-- Policy names are not an idempotency contract.  A pre-existing policy with a
-- matching name can have broader predicates or a different target role, and
-- CREATE POLICY would otherwise silently preserve it.  Accept only the exact
-- responder policies from the role migration plus the exact Buzz policies this
-- migration owns; reject any other responder policy as authority drift.
DO $$
BEGIN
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
          -- Permit only the deployed #1584 predecessor so this dependent
          -- migration can reconcile it; all other policy drift still fails.
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_insert'::name, 'a'::"char", ''::text, '((owner_id = ''ralph-responder''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_update'::name, 'w'::"char", 'true'::text, '((owner_id = ''ralph-responder''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.incidents'::regclass, 'ralph_responder_incidents_buzz_insert'::name, 'a'::"char", ''::text, '(activation_mode = ''monitoring_only''::text)'::text),
          ('public.incidents'::regclass, 'ralph_responder_incidents_buzz_update'::name, 'w'::"char", '(activation_mode = ''monitoring_only''::text)'::text, '(activation_mode = ''monitoring_only''::text)'::text),
          ('public.alert_observations'::regclass, 'ralph_responder_alert_observations_buzz'::name, '*'::"char", '(activation_mode = ''monitoring_only''::text)'::text, '((ingestion_mode = ''monitoring_only''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.remediation_attempts'::regclass, 'ralph_responder_remediation_attempts_buzz'::name, 'a'::"char", ''::text, '(activation_mode = ''monitoring_only''::text)'::text),
          ('public.remediation_attempts'::regclass, 'ralph_responder_remediation_attempts_buzz_select'::name, 'r'::"char", '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
          ('public.consequential_actions'::regclass, 'ralph_responder_consequential_actions_buzz'::name, 'a'::"char", ''::text, '((action_kind = ''route_record''::text) AND (action_state = ''recorded''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.consequential_actions'::regclass, 'ralph_responder_consequential_actions_buzz_select'::name, 'r'::"char", '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
          ('public.incident_verification_evidence'::regclass, 'ralph_responder_verification_buzz'::name, 'a'::"char", ''::text, '((evidence_kind = ''envelope_validation''::text) AND (verification_state = ''verified''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.incident_verification_evidence'::regclass, 'ralph_responder_verification_buzz_select'::name, 'r'::"char", '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
          ('public.incident_intake_runs'::regclass, 'ralph_responder_intake_runs_buzz'::name, 'a'::"char", ''::text, '(activation_mode = ''monitoring_only''::text)'::text)
        ) AS expected(relid, policy_name, policy_command, using_expression, check_expression)
        WHERE (p.polrelid, p.polname, p.polcmd, p.polpermissive, p.polroles)
            = (expected.relid, expected.policy_name, expected.policy_command, true, ARRAY['ralph_responder'::regrole]::oid[])
          AND COALESCE(pg_get_expr(p.polqual, p.polrelid), '') = expected.using_expression
          AND COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '') = expected.check_expression
      )
  ) THEN
    RAISE EXCEPTION 'existing ralph_responder row-security policy exceeds the exact responder contract';
  END IF;

  -- A same-name policy for another role blocks CREATE POLICY just as surely as
  -- one for ralph_responder.  It must therefore equal the responder policy,
  -- rather than merely sharing the name.
  IF EXISTS (
    SELECT 1
    FROM pg_policy p
    WHERE (p.polrelid, p.polname) IN (
      ('public.incidents'::regclass, 'ralph_responder_incidents_buzz_insert'::name),
      ('public.incidents'::regclass, 'ralph_responder_incidents_buzz_update'::name),
      ('public.alert_observations'::regclass, 'ralph_responder_alert_observations_buzz'::name),
      ('public.remediation_attempts'::regclass, 'ralph_responder_remediation_attempts_buzz'::name),
      ('public.remediation_attempts'::regclass, 'ralph_responder_remediation_attempts_buzz_select'::name),
      ('public.consequential_actions'::regclass, 'ralph_responder_consequential_actions_buzz'::name),
      ('public.consequential_actions'::regclass, 'ralph_responder_consequential_actions_buzz_select'::name),
      ('public.incident_verification_evidence'::regclass, 'ralph_responder_verification_buzz'::name),
      ('public.incident_verification_evidence'::regclass, 'ralph_responder_verification_buzz_select'::name),
      ('public.incident_intake_runs'::regclass, 'ralph_responder_intake_runs_buzz'::name)
    )
      AND NOT EXISTS (
        SELECT 1
        FROM (VALUES
          ('public.incidents'::regclass, 'ralph_responder_incidents_buzz_insert'::name, 'a'::"char", ''::text, '(activation_mode = ''monitoring_only''::text)'::text),
          ('public.incidents'::regclass, 'ralph_responder_incidents_buzz_update'::name, 'w'::"char", '(activation_mode = ''monitoring_only''::text)'::text, '(activation_mode = ''monitoring_only''::text)'::text),
          ('public.alert_observations'::regclass, 'ralph_responder_alert_observations_buzz'::name, '*'::"char", '(activation_mode = ''monitoring_only''::text)'::text, '((ingestion_mode = ''monitoring_only''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.remediation_attempts'::regclass, 'ralph_responder_remediation_attempts_buzz'::name, 'a'::"char", ''::text, '(activation_mode = ''monitoring_only''::text)'::text),
          ('public.remediation_attempts'::regclass, 'ralph_responder_remediation_attempts_buzz_select'::name, 'r'::"char", '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
          ('public.consequential_actions'::regclass, 'ralph_responder_consequential_actions_buzz'::name, 'a'::"char", ''::text, '((action_kind = ''route_record''::text) AND (action_state = ''recorded''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.consequential_actions'::regclass, 'ralph_responder_consequential_actions_buzz_select'::name, 'r'::"char", '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
          ('public.incident_verification_evidence'::regclass, 'ralph_responder_verification_buzz'::name, 'a'::"char", ''::text, '((evidence_kind = ''envelope_validation''::text) AND (verification_state = ''verified''::text) AND (activation_mode = ''monitoring_only''::text))'::text),
          ('public.incident_verification_evidence'::regclass, 'ralph_responder_verification_buzz_select'::name, 'r'::"char", '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
          ('public.incident_intake_runs'::regclass, 'ralph_responder_intake_runs_buzz'::name, 'a'::"char", ''::text, '(activation_mode = ''monitoring_only''::text)'::text)
        ) AS expected(relid, policy_name, policy_command, using_expression, check_expression)
        WHERE (p.polrelid, p.polname, p.polcmd, p.polpermissive, p.polroles)
            = (expected.relid, expected.policy_name, expected.policy_command, true, ARRAY['ralph_responder'::regrole]::oid[])
          AND COALESCE(pg_get_expr(p.polqual, p.polrelid), '') = expected.using_expression
          AND COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '') = expected.check_expression
      )
  ) THEN
    RAISE EXCEPTION 'existing same-name responder Buzz policy does not match the exact contract';
  END IF;
END
$$;

-- Reconcile the sole approved legacy lease policies even when this dependent
-- migration is the one reapplied in production.  We alter only responder-owned
-- policies already admitted by the allowlist above; conflicting same-name
-- policies for another role are left intact and fail closed below.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incident_ownership_leases'::regclass AND polname = 'ralph_responder_leases_insert' AND polroles = ARRAY['ralph_responder'::regrole]::oid[]) THEN
    ALTER POLICY ralph_responder_leases_insert ON public.incident_ownership_leases
      WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');
  END IF;
  IF EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = 'public.incident_ownership_leases'::regclass AND polname = 'ralph_responder_leases_update' AND polroles = ARRAY['ralph_responder'::regrole]::oid[]) THEN
    ALTER POLICY ralph_responder_leases_update ON public.incident_ownership_leases
      USING (true) WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');
  END IF;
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

-- Preserve the normal observer role's existing access after enabling RLS on
-- tables that previously relied on ownership/ACLs alone.  The responder gets
-- independent policies with monitoring-only checks below.
ALTER TABLE public.alert_observations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.remediation_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.consequential_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.incident_verification_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.incident_intake_runs ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.alert_observations'::regclass AND polname='ralph_alert_observations_existing_access') THEN
    CREATE POLICY ralph_alert_observations_existing_access ON public.alert_observations FOR ALL TO ralph USING (true) WITH CHECK (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.remediation_attempts'::regclass AND polname='ralph_remediation_attempts_existing_access') THEN
    CREATE POLICY ralph_remediation_attempts_existing_access ON public.remediation_attempts FOR ALL TO ralph USING (true) WITH CHECK (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.consequential_actions'::regclass AND polname='ralph_consequential_actions_existing_access') THEN
    CREATE POLICY ralph_consequential_actions_existing_access ON public.consequential_actions FOR ALL TO ralph USING (true) WITH CHECK (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incident_verification_evidence'::regclass AND polname='ralph_incident_verification_existing_access') THEN
    CREATE POLICY ralph_incident_verification_existing_access ON public.incident_verification_evidence FOR ALL TO ralph USING (true) WITH CHECK (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incident_intake_runs'::regclass AND polname='ralph_incident_intake_runs_existing_access') THEN
    CREATE POLICY ralph_incident_intake_runs_existing_access ON public.incident_intake_runs FOR ALL TO ralph USING (true) WITH CHECK (true);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incidents'::regclass AND polname='ralph_responder_incidents_buzz_insert') THEN
    CREATE POLICY ralph_responder_incidents_buzz_insert ON public.incidents FOR INSERT TO ralph_responder WITH CHECK (activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incidents'::regclass AND polname='ralph_responder_incidents_buzz_update') THEN
    CREATE POLICY ralph_responder_incidents_buzz_update ON public.incidents FOR UPDATE TO ralph_responder USING (activation_mode = 'monitoring_only') WITH CHECK (activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.alert_observations'::regclass AND polname='ralph_responder_alert_observations_buzz') THEN
    CREATE POLICY ralph_responder_alert_observations_buzz ON public.alert_observations FOR ALL TO ralph_responder USING (activation_mode = 'monitoring_only') WITH CHECK (ingestion_mode = 'monitoring_only' AND activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.remediation_attempts'::regclass AND polname='ralph_responder_remediation_attempts_buzz') THEN
    CREATE POLICY ralph_responder_remediation_attempts_buzz ON public.remediation_attempts FOR INSERT TO ralph_responder WITH CHECK (activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.remediation_attempts'::regclass AND polname='ralph_responder_remediation_attempts_buzz_select') THEN
    CREATE POLICY ralph_responder_remediation_attempts_buzz_select ON public.remediation_attempts FOR SELECT TO ralph_responder USING (activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.consequential_actions'::regclass AND polname='ralph_responder_consequential_actions_buzz') THEN
    CREATE POLICY ralph_responder_consequential_actions_buzz ON public.consequential_actions FOR INSERT TO ralph_responder WITH CHECK (action_kind = 'route_record' AND action_state = 'recorded' AND activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.consequential_actions'::regclass AND polname='ralph_responder_consequential_actions_buzz_select') THEN
    CREATE POLICY ralph_responder_consequential_actions_buzz_select ON public.consequential_actions FOR SELECT TO ralph_responder USING (activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incident_verification_evidence'::regclass AND polname='ralph_responder_verification_buzz') THEN
    CREATE POLICY ralph_responder_verification_buzz ON public.incident_verification_evidence FOR INSERT TO ralph_responder WITH CHECK (evidence_kind = 'envelope_validation' AND verification_state = 'verified' AND activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incident_verification_evidence'::regclass AND polname='ralph_responder_verification_buzz_select') THEN
    CREATE POLICY ralph_responder_verification_buzz_select ON public.incident_verification_evidence FOR SELECT TO ralph_responder USING (activation_mode = 'monitoring_only');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='public.incident_intake_runs'::regclass AND polname='ralph_responder_intake_runs_buzz') THEN
    CREATE POLICY ralph_responder_intake_runs_buzz ON public.incident_intake_runs FOR INSERT TO ralph_responder WITH CHECK (activation_mode = 'monitoring_only');
  END IF;
END
$$;

REVOKE ALL PRIVILEGES ON TABLE public.alert_fires, public.incidents, public.alert_observations,
  public.remediation_attempts, public.consequential_actions, public.incident_verification_evidence,
  public.incident_intake_runs FROM ralph_responder;
GRANT SELECT (id, fired_at, payload) ON public.alert_fires TO ralph_responder;
GRANT SELECT (incident_id, fingerprint, alert_type, classification, lifecycle_state, activation_mode,
  hypothetical_route, sla_due_at, first_observed_at, last_observed_at, observation_count, updated_at),
  INSERT (incident_id, fingerprint, alert_type, classification, lifecycle_state, activation_mode,
  hypothetical_route, sla_due_at, first_observed_at, last_observed_at, observation_count),
  UPDATE (incident_id, last_observed_at, sla_due_at, updated_at, observation_count) ON public.incidents TO ralph_responder;
GRANT SELECT (observation_id, incident_id, alert_fire_id, alert_event_id, activation_mode),
  INSERT (observation_id, incident_id, alert_fire_id, alert_event_id, observed_at, envelope, ingestion_mode, activation_mode)
  ON public.alert_observations TO ralph_responder;
GRANT SELECT (attempt_id, incident_id, observation_id, attempt_state, activation_mode, proposed_at, details),
  INSERT (attempt_id, incident_id, observation_id, route, attempt_state, activation_mode, details)
  ON public.remediation_attempts TO ralph_responder;
-- INSERT ... ON CONFLICT requires SELECT only on the conflict target.
GRANT SELECT (incident_id, idempotency_key),
  INSERT (action_id, incident_id, idempotency_key, action_kind, action_state, activation_mode, details)
  ON public.consequential_actions TO ralph_responder;
GRANT SELECT (incident_id, alert_event_id, evidence_kind),
  INSERT (evidence_id, incident_id, alert_event_id, evidence_kind, verification_state, activation_mode, evidence)
  ON public.incident_verification_evidence TO ralph_responder;
GRANT INSERT (intake_run_id, started_at, completed_at, scanned_count, accepted_count,
  legacy_unprocessable_count, invalid_envelope_count, activation_mode) ON public.incident_intake_runs TO ralph_responder;

DO $$
BEGIN
  IF has_table_privilege('ralph_responder', 'public.alert_fires', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('ralph_responder', 'public.incidents', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('ralph_responder', 'public.alert_observations', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('ralph_responder', 'public.remediation_attempts', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('ralph_responder', 'public.consequential_actions', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('ralph_responder', 'public.incident_verification_evidence', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_table_privilege('ralph_responder', 'public.incident_intake_runs', 'INSERT,UPDATE,DELETE,TRUNCATE')
     OR has_column_privilege('ralph_responder', 'public.alert_fires', 'payload', 'UPDATE')
     OR has_column_privilege('ralph_responder', 'public.incidents', 'activation_mode', 'UPDATE')
     OR has_column_privilege('ralph_responder', 'public.incident_ownership_leases', 'owner_id', 'UPDATE') THEN
    RAISE EXCEPTION 'responder Buzz grants exceed column-scoped monitoring-only contract';
  END IF;
END
$$;
COMMIT;
