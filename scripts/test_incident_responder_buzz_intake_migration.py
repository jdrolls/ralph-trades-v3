#!/usr/bin/env python3
"""Owned PostgreSQL 16 coverage for #1584/#1614 responder Buzz intake privileges.

All fixture DDL runs through docker exec.  The target helper prints
``current_database|inet_server_port`` immediately before every write phase.
Exit 77 is an explicit Docker-unavailable skip.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
OBSERVER_MIGRATION = SCRIPTS / "migrate_2026-08-13_incident_observer.sql"
ROLE_MIGRATION = SCRIPTS / "migrate_2026-08-14_incident_responder_role.sql"
MIGRATION = SCRIPTS / "migrate_2026-08-14_incident_responder_buzz_intake.sql"
# Unique to this throwaway container. It is passed as an environment value to
# Docker, never echoed or supplied as a command-line argument.
FIXTURE_PASSWORD = uuid.uuid4().hex


def docker(*args: str, input_text: str | None = None, environment: dict[str, str] | None = None):
    return subprocess.run(
        ["docker", *args], input=input_text, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False, env=environment,
    )


def psql(container: str, sql: str, *, database: str = "ralph", user: str = "postgres", environment: dict[str, str] | None = None):
    # Every TCP psql invocation authenticates with the unique fixture password;
    # it is never printed or placed in a command argument.
    variables = {"PGPASSWORD": FIXTURE_PASSWORD}
    variables.update(environment or {})
    args = ["exec", "-i"]
    for key in variables:
        args.extend(["-e", key])
    args += [container, "psql", "-X", "-tA", "-F", "|", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", user, "-d", database]
    return docker(*args, input_text=sql, environment={"PATH": os.defpath, **variables})


def target(container: str, database: str = "ralph") -> None:
    result = psql(container, "SELECT current_database(), inet_server_port();", database=database)
    expected = f"{database}|5432"
    if result.returncode or result.stdout.strip() != expected:
        raise AssertionError(f"refusing write outside owned fixture: {result.stdout} {result.stderr}")
    print("[DB TARGET] " + expected)


def write(container: str, sql: str, *, database: str = "ralph", **kwargs: object) -> None:
    target(container, database)
    result = psql(container, sql, database=database, **kwargs)  # type: ignore[arg-type]
    if result.returncode:
        raise AssertionError(result.stderr.strip())


def assert_sql(container: str, sql: str, expected: str) -> None:
    result = psql(container, sql)
    if result.returncode or result.stdout.strip() != expected:
        raise AssertionError(f"query mismatch {result.stdout!r} {result.stderr!r}; expected {expected!r}")


def assert_exact_column_privileges(
    container: str, privilege: str, expected: tuple[tuple[str, str], ...]
) -> None:
    """Prove responder column access is exactly the stated allowlist."""
    relations = sorted({relation for relation, _column in expected})
    relation_values = ", ".join(f"('{relation}')" for relation in relations)
    expected_values = ", ".join(
        f"('{relation}', '{column}')" for relation, column in expected
    )
    assert_sql(
        container,
        f"""
        WITH expected(relation_name, column_name) AS (VALUES {expected_values}),
        actual(relation_name, column_name) AS (
          SELECT c.relname, a.attname
          FROM pg_attribute AS a
          JOIN pg_class AS c ON c.oid = a.attrelid
          JOIN pg_namespace AS n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public'
            AND c.relname IN (VALUES {relation_values})
            AND a.attnum > 0
            AND NOT a.attisdropped
            AND has_column_privilege('ralph_responder', c.oid, a.attnum, '{privilege}')
        )
        SELECT NOT EXISTS (
          (SELECT * FROM expected EXCEPT SELECT * FROM actual)
          UNION ALL
          (SELECT * FROM actual EXCEPT SELECT * FROM expected)
        );
        """,
        "t",
    )


def assert_no_table_privileges(container: str, relations: tuple[str, ...]) -> None:
    """Column grants must never become table-wide responder authority."""
    relation_values = ", ".join(f"('{relation}')" for relation in relations)
    assert_sql(
        container,
        f"""
        SELECT NOT EXISTS (
          SELECT 1
          FROM (VALUES {relation_values}) AS expected(relation_name)
          WHERE has_table_privilege('ralph_responder', 'public.' || relation_name, 'SELECT')
             OR has_table_privilege('ralph_responder', 'public.' || relation_name, 'INSERT')
             OR has_table_privilege('ralph_responder', 'public.' || relation_name, 'UPDATE')
             OR has_table_privilege('ralph_responder', 'public.' || relation_name, 'DELETE')
             OR has_table_privilege('ralph_responder', 'public.' || relation_name, 'TRUNCATE')
        );
        """,
        "t",
    )


def assert_exact_responder_select_policies(container: str) -> None:
    """Prove each ON CONFLICT target has only monitoring-only RLS visibility."""
    assert_sql(
        container,
        """
        WITH expected(relid, policy_name, policy_command, permissive, policy_roles,
                      using_expression, check_expression) AS (
          VALUES
            ('public.remediation_attempts'::regclass,
             'ralph_responder_remediation_attempts_buzz_select'::name,
             'r'::"char", true, ARRAY['ralph_responder'::regrole]::oid[],
             '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
            ('public.consequential_actions'::regclass,
             'ralph_responder_consequential_actions_buzz_select'::name,
             'r'::"char", true, ARRAY['ralph_responder'::regrole]::oid[],
             '(activation_mode = ''monitoring_only''::text)'::text, ''::text),
            ('public.incident_verification_evidence'::regclass,
             'ralph_responder_verification_buzz_select'::name,
             'r'::"char", true, ARRAY['ralph_responder'::regrole]::oid[],
             '(activation_mode = ''monitoring_only''::text)'::text, ''::text)
        ), actual(relid, policy_name, policy_command, permissive, policy_roles,
                  using_expression, check_expression) AS (
          SELECT p.polrelid, p.polname, p.polcmd, p.polpermissive, p.polroles,
                 COALESCE(pg_get_expr(p.polqual, p.polrelid), ''),
                 COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '')
          FROM pg_policy AS p
          JOIN expected AS e
            ON (p.polrelid, p.polname) = (e.relid, e.policy_name)
        )
        SELECT NOT EXISTS (
          (SELECT * FROM expected EXCEPT SELECT * FROM actual)
          UNION ALL
          (SELECT * FROM actual EXCEPT SELECT * FROM expected)
        );
        """,
        "t",
    )


def assert_final_lease_policies(container: str) -> None:
    """Require the final RLS shape, not merely a named policy."""
    assert_sql(
        container,
        """
        WITH expected(relid, policy_name, policy_command, using_expression, check_expression) AS (
          VALUES
            ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_insert'::name, 'a'::"char", ''::text, '((owner_id = ANY (ARRAY[''ralph-responder''::text, ''dorax''::text])) AND (activation_mode = ''monitoring_only''::text))'::text),
            ('public.incident_ownership_leases'::regclass, 'ralph_responder_leases_update'::name, 'w'::"char", 'true'::text, '((owner_id = ANY (ARRAY[''ralph-responder''::text, ''dorax''::text])) AND (activation_mode = ''monitoring_only''::text))'::text)
        ), actual(relid, policy_name, policy_command, using_expression, check_expression) AS (
          SELECT p.polrelid, p.polname, p.polcmd,
                 COALESCE(pg_get_expr(p.polqual, p.polrelid), ''),
                 COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '')
          FROM pg_policy p
          JOIN expected e ON (p.polrelid, p.polname) = (e.relid, e.policy_name)
          WHERE p.polpermissive AND p.polroles = ARRAY['ralph_responder'::regrole]::oid[]
        )
        SELECT NOT EXISTS (
          (SELECT * FROM expected EXCEPT SELECT * FROM actual)
          UNION ALL
          (SELECT * FROM actual EXCEPT SELECT * FROM expected)
        );
        """,
        "t",
    )


def responder_write(container: str, sql: str) -> None:
    """Execute a production-path DML statement as the restricted login role."""
    target(container)
    result = psql(container, sql, user="ralph_responder")
    if result.returncode:
        raise AssertionError("responder write failed: " + result.stderr.strip())


def denied(container: str, sql: str) -> None:
    target(container)
    result = psql(container, sql, user="ralph_responder")
    if result.returncode == 0:
        raise AssertionError(f"responder unexpectedly permitted: {sql}")


def main() -> int:
    if shutil.which("docker") is None or docker("info").returncode:
        print("[SKIP] Docker daemon unavailable; PostgreSQL 16 integration test is not runnable.")
        return 77
    container = f"ralph-responder-buzz-{uuid.uuid4().hex[:12]}"
    started = docker(
        "run", "--rm", "-d", "--name", container,
        "-e", "POSTGRES_PASSWORD",
        "postgres:16-alpine", "-c", "fsync=off", "-c", "synchronous_commit=off",
        environment={"PATH": os.defpath, "POSTGRES_PASSWORD": FIXTURE_PASSWORD},
    )
    if started.returncode:
        print("[FAIL] unable to start owned PostgreSQL: " + started.stderr.strip())
        return 1
    try:
        for _ in range(60):
            if docker("exec", container, "pg_isready", "-U", "postgres").returncode == 0:
                break
            time.sleep(.25)
        else:
            raise AssertionError("owned PostgreSQL did not become ready")
        target(container, "postgres")
        write(container, "CREATE DATABASE ralph;", database="postgres")
        # This production-shaped source ledger is the only prerequisite for the
        # observer migration.  It is created only after the target echo above.
        write(container, "CREATE ROLE ralph LOGIN; CREATE TABLE alert_fires (id bigserial PRIMARY KEY, alert_type text NOT NULL, subject_id text NOT NULL, severity text NOT NULL, fired_at timestamptz NOT NULL DEFAULT now(), delivery_action text NOT NULL, delivered boolean NOT NULL, source text NOT NULL, message_hash text, payload jsonb);", database="ralph")
        target(container)
        if psql(container, OBSERVER_MIGRATION.read_text()).returncode:
            raise AssertionError("observer prerequisite migration failed")
        target(container)
        role = psql(container, ROLE_MIGRATION.read_text(), environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": FIXTURE_PASSWORD})
        if role.returncode:
            raise AssertionError("responder role prerequisite migration failed: " + role.stderr.strip())
        target(container)
        applied = psql(container, MIGRATION.read_text())
        if applied.returncode:
            raise AssertionError("Buzz intake migration failed: " + applied.stderr.strip())
        assert_final_lease_policies(container)
        # This migration independently reconciles the sole accepted #1584
        # predecessor when it is reapplied after the role migration.
        write(container, "ALTER POLICY ralph_responder_leases_insert ON incident_ownership_leases WITH CHECK (owner_id = 'ralph-responder' AND activation_mode = 'monitoring_only'); ALTER POLICY ralph_responder_leases_update ON incident_ownership_leases WITH CHECK (owner_id = 'ralph-responder' AND activation_mode = 'monitoring_only');")
        target(container)
        upgraded = psql(container, MIGRATION.read_text())
        if upgraded.returncode:
            raise AssertionError("Buzz intake migration did not upgrade legacy lease policies: " + upgraded.stderr.strip())
        assert_final_lease_policies(container)
        target(container)
        reapplied = psql(container, MIGRATION.read_text())
        if reapplied.returncode:
            raise AssertionError("Buzz intake migration was not idempotent: " + reapplied.stderr.strip())
        assert_final_lease_policies(container)
        assert_exact_responder_select_policies(container)
        assert_sql(container, "SELECT has_column_privilege('ralph_responder','alert_fires','id','SELECT') AND has_column_privilege('ralph_responder','alert_fires','payload','SELECT') AND NOT has_table_privilege('ralph_responder','alert_fires','INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('ralph_responder','incidents','INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('ralph_responder','alert_observations','INSERT,UPDATE,DELETE,TRUNCATE');", "t")
        assert_exact_column_privileges(
            container,
            "SELECT",
            (
                ("remediation_attempts", "attempt_id"),
                ("remediation_attempts", "incident_id"),
                ("remediation_attempts", "observation_id"),
                ("remediation_attempts", "attempt_state"),
                ("remediation_attempts", "activation_mode"),
                ("remediation_attempts", "proposed_at"),
                ("remediation_attempts", "details"),
                ("consequential_actions", "incident_id"),
                ("consequential_actions", "idempotency_key"),
                ("incident_verification_evidence", "incident_id"),
                ("incident_verification_evidence", "alert_event_id"),
                ("incident_verification_evidence", "evidence_kind"),
            ),
        )
        assert_exact_column_privileges(
            container,
            "INSERT",
            (
                ("remediation_attempts", "attempt_id"),
                ("remediation_attempts", "incident_id"),
                ("remediation_attempts", "observation_id"),
                ("remediation_attempts", "route"),
                ("remediation_attempts", "attempt_state"),
                ("remediation_attempts", "activation_mode"),
                ("remediation_attempts", "details"),
                ("consequential_actions", "action_id"),
                ("consequential_actions", "incident_id"),
                ("consequential_actions", "idempotency_key"),
                ("consequential_actions", "action_kind"),
                ("consequential_actions", "action_state"),
                ("consequential_actions", "activation_mode"),
                ("consequential_actions", "details"),
                ("incident_verification_evidence", "evidence_id"),
                ("incident_verification_evidence", "incident_id"),
                ("incident_verification_evidence", "alert_event_id"),
                ("incident_verification_evidence", "evidence_kind"),
                ("incident_verification_evidence", "verification_state"),
                ("incident_verification_evidence", "activation_mode"),
                ("incident_verification_evidence", "evidence"),
            ),
        )
        assert_no_table_privileges(
            container,
            ("remediation_attempts", "consequential_actions", "incident_verification_evidence"),
        )
        assert_sql(container, "SELECT NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.prosecdef AND has_function_privilege('ralph_responder',p.oid,'EXECUTE'));", "t")
        # Closed-set probes precede every fixture write using status-shaped values.
        for relation, required_literals in (
            ("alert_fires", ()),
            ("incidents", ("actionable", "open", "monitoring_only", "investigate_data", "closed")),
            ("alert_observations", ("monitoring_only",)),
            ("remediation_attempts", ("investigate_data", "proposed", "monitoring_only")),
            ("consequential_actions", ("route_record", "recorded", "monitoring_only")),
            ("incident_verification_evidence", ("envelope_validation", "verified", "monitoring_only")),
        ):
            constraints = psql(container, f"SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='{relation}'::regclass AND contype='c';")
            if constraints.returncode or any(literal not in constraints.stdout for literal in required_literals):
                raise AssertionError(f"closed-set constraint probe failed for {relation}")
            print("[CONSTRAINT PROBE] " + constraints.stdout.strip().replace("\n", " | "))
        incident_id = "00000000-0000-4000-8000-000000001584"
        observation_id = "00000000-0000-4000-8000-000000001614"
        write(container, f"INSERT INTO incidents (incident_id,fingerprint,alert_type,classification,lifecycle_state,activation_mode,hypothetical_route,sla_due_at,first_observed_at,last_observed_at) VALUES ('{incident_id}','fixture','stale_tick_detected','actionable','open','monitoring_only','investigate_data',now(),now(),now());")
        write(container, "INSERT INTO alert_fires (id,alert_type,subject_id,severity,delivery_action,delivered,source) VALUES (1614,'fixture','fixture','info','fixture',false,'fixture');")
        write(container, f"INSERT INTO alert_observations (observation_id,incident_id,alert_fire_id,alert_event_id,observed_at,envelope,ingestion_mode,activation_mode) VALUES ('{observation_id}','{incident_id}',1614,'00000000-0000-4000-8000-000000001615',now(),'{{}}'::jsonb,'monitoring_only','monitoring_only');")
        responder_write(container, f"INSERT INTO remediation_attempts (attempt_id, incident_id, observation_id, route, attempt_state, activation_mode, details) VALUES ('00000000-0000-4000-8000-000000001616', '{incident_id}', '{observation_id}', 'investigate_data', 'proposed', 'monitoring_only', '{{}}'::jsonb) ON CONFLICT (incident_id, observation_id) DO NOTHING;")
        responder_write(container, f"INSERT INTO remediation_attempts (attempt_id, incident_id, observation_id, route, attempt_state, activation_mode, details) VALUES ('00000000-0000-4000-8000-000000001617', '{incident_id}', '{observation_id}', 'investigate_data', 'proposed', 'monitoring_only', '{{}}'::jsonb) ON CONFLICT (incident_id, observation_id) DO NOTHING;")
        assert_sql(container, f"SELECT count(*) FROM remediation_attempts WHERE incident_id='{incident_id}' AND observation_id='{observation_id}' AND activation_mode='monitoring_only';", "1")
        assert_sql(container, "SELECT count(*) FROM remediation_attempts;", "1")
        event_id = "00000000-0000-4000-8000-000000001615"
        action_key = f"route:{event_id}"
        responder_write(container, f"INSERT INTO consequential_actions (action_id, incident_id, idempotency_key, action_kind, action_state, activation_mode, details) VALUES ('00000000-0000-4000-8000-000000001618', '{incident_id}', '{action_key}', 'route_record', 'recorded', 'monitoring_only', '{{\"route\":\"investigate_data\",\"executed\":false}}'::jsonb) ON CONFLICT (incident_id, idempotency_key) DO NOTHING;")
        responder_write(container, f"INSERT INTO consequential_actions (action_id, incident_id, idempotency_key, action_kind, action_state, activation_mode, details) VALUES ('00000000-0000-4000-8000-000000001619', '{incident_id}', '{action_key}', 'route_record', 'recorded', 'monitoring_only', '{{\"route\":\"investigate_data\",\"executed\":false}}'::jsonb) ON CONFLICT (incident_id, idempotency_key) DO NOTHING;")
        assert_sql(container, f"SELECT count(*) FROM consequential_actions WHERE incident_id='{incident_id}' AND idempotency_key='{action_key}' AND action_kind='route_record' AND action_state='recorded' AND activation_mode='monitoring_only';", "1")
        assert_sql(container, "SELECT count(*) FROM consequential_actions;", "1")
        responder_write(container, f"INSERT INTO incident_verification_evidence (evidence_id, incident_id, alert_event_id, evidence_kind, verification_state, activation_mode, evidence) VALUES ('00000000-0000-4000-8000-000000001620', '{incident_id}', '{event_id}', 'envelope_validation', 'verified', 'monitoring_only', '{{\"alert_fire_id\":1614,\"validated_schema_version\":1}}'::jsonb) ON CONFLICT (incident_id, alert_event_id, evidence_kind) DO NOTHING;")
        responder_write(container, f"INSERT INTO incident_verification_evidence (evidence_id, incident_id, alert_event_id, evidence_kind, verification_state, activation_mode, evidence) VALUES ('00000000-0000-4000-8000-000000001621', '{incident_id}', '{event_id}', 'envelope_validation', 'verified', 'monitoring_only', '{{\"alert_fire_id\":1614,\"validated_schema_version\":1}}'::jsonb) ON CONFLICT (incident_id, alert_event_id, evidence_kind) DO NOTHING;")
        assert_sql(container, f"SELECT count(*) FROM incident_verification_evidence WHERE incident_id='{incident_id}' AND alert_event_id='{event_id}' AND evidence_kind='envelope_validation' AND verification_state='verified' AND activation_mode='monitoring_only';", "1")
        assert_sql(container, "SELECT count(*) FROM incident_verification_evidence;", "1")
        denied(container, "INSERT INTO alert_fires (alert_type,subject_id,severity,delivery_action,delivered,source) VALUES ('x','x','x','x',false,'x');")
        denied(container, "DELETE FROM incidents;")
        denied(container, "TRUNCATE alert_fires;")
        denied(container, f"UPDATE incidents SET lifecycle_state='closed' WHERE incident_id='{incident_id}';")
        denied(container, "SELECT * FROM incident_escalations;")
        # A matching policy name is insufficient: a prior broader policy must
        # block a repeat apply instead of being silently accepted.
        write(container, "ALTER POLICY ralph_responder_incidents_buzz_insert ON incidents WITH CHECK (true);")
        target(container)
        broadened = psql(container, MIGRATION.read_text())
        if broadened.returncode == 0:
            raise AssertionError("Buzz intake migration accepted a broadened same-name responder policy")
        print("[PASS] owned migration grants only column-scoped monitoring intake authority, denies destructive/unrelated access, and rejects broadened policy drift")
        return 0
    except AssertionError as exc:
        print("[FAIL] " + str(exc))
        return 1
    finally:
        docker("rm", "-f", container)


if __name__ == "__main__":
    raise SystemExit(main())
