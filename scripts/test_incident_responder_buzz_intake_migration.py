#!/usr/bin/env python3
"""Owned PostgreSQL 16 coverage for #1584 responder Buzz intake privileges.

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
        target(container)
        reapplied = psql(container, MIGRATION.read_text())
        if reapplied.returncode:
            raise AssertionError("Buzz intake migration was not idempotent: " + reapplied.stderr.strip())
        assert_sql(container, "SELECT has_column_privilege('ralph_responder','alert_fires','id','SELECT') AND has_column_privilege('ralph_responder','alert_fires','payload','SELECT') AND NOT has_table_privilege('ralph_responder','alert_fires','INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('ralph_responder','incidents','INSERT,UPDATE,DELETE,TRUNCATE') AND NOT has_table_privilege('ralph_responder','alert_observations','INSERT,UPDATE,DELETE,TRUNCATE');", "t")
        assert_sql(container, "SELECT NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.prosecdef AND has_function_privilege('ralph_responder',p.oid,'EXECUTE'));", "t")
        # Closed-set probe precedes all status-shaped fixture writes.
        constraints = psql(container, "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='incidents'::regclass AND contype='c';")
        if constraints.returncode or "monitoring_only" not in constraints.stdout:
            raise AssertionError("closed-set constraint probe failed")
        print("[CONSTRAINT PROBE] " + constraints.stdout.strip().replace("\n", " | "))
        incident_id = "00000000-0000-4000-8000-000000001584"
        write(container, f"INSERT INTO incidents (incident_id,fingerprint,alert_type,classification,lifecycle_state,activation_mode,hypothetical_route,sla_due_at,first_observed_at,last_observed_at) VALUES ('{incident_id}','fixture','stale_tick_detected','actionable','open','monitoring_only','investigate_data',now(),now(),now());")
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
