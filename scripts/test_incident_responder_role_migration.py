#!/usr/bin/env python3
"""Owned PostgreSQL 16 verification for #1584 responder-role migration.

All DDL and fixture writes run only through ``docker exec`` in the container
created here.  The role's real coordinator path uses this container's explicit
non-5432 loopback publication.  Exit 77 means Docker is unavailable.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psycopg2

SCRIPTS = Path(__file__).resolve().parent
MIGRATION = SCRIPTS / "migrate_2026-08-14_incident_responder_role.sql"
def docker(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], input=input_text, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def wait_for_owned_tcp_postgres(port: int) -> None:
    """Bound readiness by the owned published TCP endpoint, not its socket."""
    last_error = "no connection attempt made"
    for _ in range(60):
        try:
            with psycopg2.connect(
                host="127.0.0.1",
                port=port,
                dbname="postgres",
                user="postgres",
                connect_timeout=1,
            ) as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_database(), inet_server_port();")
                    target = "|".join(str(value) for value in cursor.fetchone())
            if target != "postgres|5432":
                raise AssertionError(
                    f"owned TCP PostgreSQL target mismatch: expected postgres|5432, got {target}"
                )
            print("[DB TCP TARGET] " + target)
            return
        except psycopg2.Error as exc:
            last_error = str(exc).strip()
            time.sleep(0.25)
    raise AssertionError(f"owned PostgreSQL TCP endpoint did not become ready: {last_error}")


def psql(
    container: str,
    sql: str,
    *,
    user: str = "postgres",
    database: str = "ralph",
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    args = ["exec", "-i"]
    for name, value in (environment or {}).items():
        args.extend(["-e", f"{name}={value}"])
    args.extend([container, "psql", "-X", "-tA", "-F", "|", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", user, "-d", database])
    return docker(*args, input_text=sql)


def target(container: str, *, database: str = "ralph") -> None:
    result = psql(container, "SELECT current_database(), inet_server_port();", database=database)
    expected = f"{database}|5432"
    if result.returncode or result.stdout.strip() != expected:
        raise AssertionError(
            f"refusing fixture DDL/write outside owned {database} fixture: "
            f"{result.stderr} {result.stdout}"
        )
    print("[DB TARGET] " + result.stdout.strip())


def write(container: str, sql: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    """Echo the owned target immediately before every fixture DDL/write phase."""
    target(container)
    result = psql(container, sql, **kwargs)  # type: ignore[arg-type]
    if result.returncode:
        raise AssertionError(f"fixture SQL failed: {result.stderr.strip()}")
    return result


def must_fail(
    container: str,
    sql: str,
    *,
    user: str = "ralph_responder",
    expected_error: str | None = None,
) -> None:
    target(container)
    result = psql(container, sql, user=user)
    if result.returncode == 0:
        raise AssertionError(f"expected denial succeeded: {sql}")
    if expected_error is not None and expected_error not in result.stderr:
        raise AssertionError(
            f"denial did not use the expected mechanism {expected_error!r}: {result.stderr.strip()}"
        )


def assert_sql(container: str, sql: str, expected: str) -> None:
    result = psql(container, sql)
    if result.returncode or result.stdout.strip() != expected:
        raise AssertionError(f"query mismatch: got={result.stdout!r} stderr={result.stderr!r} expected={expected!r}")


def assert_final_lease_policies(container: str) -> None:
    """Require exactly the two code-owned monitoring lease owners in RLS."""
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


def coordinator_probe(container: str, incident_id: str, password: str, port: int) -> None:
    """Prove Ralph-to-DoraX takeover through the restricted production path."""
    target_name = str(SCRIPTS)

    def claim(owner: str, expected: str) -> str:
        program = f"""
import sys
sys.path.insert(0, {target_name!r})
import psycopg2
from incident_lease import IncidentLeaseCoordinator
connect = lambda: psycopg2.connect(host='127.0.0.1', port={port!r}, dbname='ralph', user='ralph_responder', password={password!r})
result = IncidentLeaseCoordinator(connect).acquire({incident_id!r}, {owner!r}, 30)
assert result.disposition.value == {expected!r} and result.lease
print(result.lease.lease_id)
"""
        # This production-path DML phase is preceded by the owned target probe.
        target(container)
        result = subprocess.run([sys.executable, "-c", program], env=os.environ | {"PGPASSWORD": password}, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            raise AssertionError(f"{owner} lease claim failed: {result.stderr.strip()} {result.stdout!r}")
        return result.stdout.strip()

    ralph_lease_id = claim("ralph-responder", "acquired")
    # Set the lease to PostgreSQL's exact wall-clock boundary.  ``write`` logs
    # and verifies the owned target immediately before this fixture mutation.
    write(container, f"UPDATE incident_ownership_leases SET expires_at=clock_timestamp() WHERE lease_id='{ralph_lease_id}';")
    dorax_lease_id = claim("dorax", "acquired")
    if dorax_lease_id == ralph_lease_id:
        raise AssertionError("DoraX takeover reused Ralph's expired lease")
    assert_sql(container, f"SELECT count(*) FROM incident_ownership_leases WHERE incident_id='{incident_id}' AND lease_state='active';", "1")
    assert_sql(container, f"SELECT owner_id || '|' || lease_state FROM incident_ownership_leases WHERE lease_id='{ralph_lease_id}';", "ralph-responder|expired")


def main() -> int:
    if shutil.which("docker") is None or docker("info").returncode:
        print("[SKIP] Docker daemon unavailable; PostgreSQL 16 integration test is not runnable.")
        return 77
    container = f"ralph-responder-role-{uuid.uuid4().hex[:12]}"
    password = uuid.uuid4().hex
    # Let Docker allocate the loopback port; never compete for a shared fixed
    # port. Reject a pathological default-port allocation before any fixture write.
    started = docker("run", "--rm", "-d", "--name", container, "-p", "127.0.0.1::5432", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:16-alpine")
    if started.returncode:
        print(f"[FAIL] unable to start owned postgres: {started.stderr.strip()}")
        return 1
    try:
        published = docker("port", container, "5432/tcp")
        if published.returncode:
            raise AssertionError(f"unable to inspect owned PostgreSQL port: {published.stderr.strip()}")
        endpoint = published.stdout.strip()
        host, separator, port_text = endpoint.rpartition(":")
        if not separator or host not in {"127.0.0.1", "[::1]"} or not port_text.isdigit():
            raise AssertionError(f"unexpected owned PostgreSQL loopback publication: {endpoint!r}")
        port = int(port_text)
        if port == 5432:
            raise AssertionError("Docker allocated default port 5432; refusing fixture writes")
        print(f"[DB PORT] owned loopback {endpoint}")
        wait_for_owned_tcp_postgres(port)
        # Creating ralph happens in postgres because the target database does not yet exist.
        safety = docker("exec", "-i", container, "psql", "-X", "-tA", "-F", "|", "-h", "127.0.0.1", "-U", "postgres", "-d", "postgres", input_text="SELECT current_database(), inet_server_port();")
        if safety.returncode or safety.stdout.strip() != "postgres|5432":
            raise AssertionError("refusing CREATE DATABASE outside owned ephemeral postgres")
        print("[DB TARGET] " + safety.stdout.strip())
        created = docker("exec", "-i", container, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres", input_text="CREATE DATABASE ralph;")
        if created.returncode:
            raise AssertionError(f"CREATE DATABASE failed: {created.stderr.strip()}")

        write(container, "CREATE ROLE ralph LOGIN; CREATE FUNCTION responder_fixture_invoker() RETURNS integer LANGUAGE sql SECURITY INVOKER AS 'SELECT 1'; CREATE FUNCTION responder_fixture_definer() RETURNS integer LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'; REVOKE ALL ON FUNCTION responder_fixture_definer() FROM PUBLIC; CREATE TABLE incidents (incident_id uuid PRIMARY KEY, alert_type text NOT NULL, classification text NOT NULL CONSTRAINT incidents_classification_check CHECK (classification IN ('actionable','informational','self_healed','unknown')), lifecycle_state text NOT NULL CONSTRAINT incidents_lifecycle_state_check CHECK (lifecycle_state IN ('open','observing','resolved','closed')), activation_mode text NOT NULL CONSTRAINT incidents_activation_mode_check CHECK (activation_mode = 'monitoring_only'), sla_due_at timestamptz NOT NULL); CREATE TABLE remediation_attempts (attempt_id uuid PRIMARY KEY, incident_id uuid NOT NULL REFERENCES incidents(incident_id), attempt_state text NOT NULL CONSTRAINT remediation_attempts_state_check CHECK (attempt_state IN ('proposed','suppressed','verified')), activation_mode text NOT NULL CONSTRAINT remediation_attempts_mode_check CHECK (activation_mode = 'monitoring_only'), proposed_at timestamptz NOT NULL DEFAULT now(), details jsonb NOT NULL); CREATE TABLE incident_ownership_leases (lease_id uuid PRIMARY KEY, incident_id uuid NOT NULL REFERENCES incidents(incident_id), owner_id text NOT NULL, lease_state text NOT NULL DEFAULT 'active' CONSTRAINT incident_ownership_leases_state_check CHECK (lease_state IN ('active','released','expired')), acquired_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, released_at timestamptz, activation_mode text NOT NULL CONSTRAINT incident_ownership_leases_mode_check CHECK (activation_mode = 'monitoring_only'), CONSTRAINT incident_ownership_leases_time_check CHECK (expires_at > acquired_at)); CREATE TABLE alert_fires (id integer); CREATE TABLE live_strategies (id integer); CREATE TABLE unrelated_secret (id integer); GRANT CONNECT ON DATABASE ralph TO ralph; GRANT USAGE ON SCHEMA public TO ralph; GRANT SELECT, INSERT, UPDATE ON incidents TO ralph; GRANT SELECT, INSERT ON remediation_attempts TO ralph; GRANT SELECT ON incident_ownership_leases TO ralph;")
        migration = MIGRATION.read_text()
        # The preflight failures must occur before role creation or grants.
        target(container)
        missing_password = psql(container, migration)
        if missing_password.returncode == 0:
            raise AssertionError("migration accepted a missing responder password")
        assert_sql(container, "SELECT count(*) FROM pg_roles WHERE rolname='ralph_responder';", "0")
        target(container, database="postgres")
        wrong_database = psql(
            container,
            migration,
            database="postgres",
            environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password},
        )
        if wrong_database.returncode == 0:
            raise AssertionError("migration accepted a non-ralph database")
        # The random fixture password is injected as a container environment
        # variable, exercising the migration's \getenv contract without logging it.
        target(container)
        wrong_user = psql(
            container,
            migration,
            user="ralph",
            environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password},
        )
        if wrong_user.returncode == 0:
            raise AssertionError("migration accepted a non-owner current user")
        assert_sql(container, "SELECT count(*) FROM pg_roles WHERE rolname='ralph_responder';", "0")
        target(container)
        first = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if first.returncode:
            raise AssertionError(f"migration apply failed: {first.stderr.strip()}")
        assert_final_lease_policies(container)
        # Reproduce only the deployed exact predecessor, then require the
        # migration to reconcile it rather than accepting it indefinitely.
        write(container, "ALTER POLICY ralph_responder_leases_insert ON incident_ownership_leases WITH CHECK (owner_id = 'ralph-responder' AND activation_mode = 'monitoring_only'); ALTER POLICY ralph_responder_leases_update ON incident_ownership_leases WITH CHECK (owner_id = 'ralph-responder' AND activation_mode = 'monitoring_only');")
        target(container)
        upgraded = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if upgraded.returncode:
            raise AssertionError(f"legacy lease policy upgrade failed: {upgraded.stderr.strip()}")
        assert_final_lease_policies(container)
        target(container)
        second = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if second.returncode:
            raise AssertionError(f"idempotent migration apply failed: {second.stderr.strip()}")
        assert_final_lease_policies(container)

        # The normal PostgreSQL PUBLIC EXECUTE default remains usable for an
        # invoker routine, while a PUBLIC-revoked definer routine cannot be
        # executed by the responder.
        assert_sql(container, "SELECT p.proacl IS NULL AND NOT p.prosecdef AND has_function_privilege('ralph_responder', p.oid, 'EXECUTE') FROM pg_proc p WHERE p.oid = 'public.responder_fixture_invoker()'::regprocedure;", "t")
        assert_sql(container, "SELECT p.prosecdef AND NOT has_function_privilege('ralph_responder', p.oid, 'EXECUTE') FROM pg_proc p WHERE p.oid = 'public.responder_fixture_definer()'::regprocedure;", "t")
        target(container)
        invoker = psql(container, "SELECT public.responder_fixture_invoker();", user="ralph_responder")
        if invoker.returncode or invoker.stdout.strip() != "1":
            raise AssertionError(f"default-PUBLIC invoker routine was not executable: {invoker.stderr.strip()}")
        must_fail(container, "SELECT public.responder_fixture_definer();", expected_error="permission denied for function")

        assert_sql(container, "SELECT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolinherit AND NOT rolreplication AND NOT rolbypassrls FROM pg_roles WHERE rolname='ralph_responder';", "t")
        assert_sql(container, "SELECT has_database_privilege('ralph_responder','ralph','CONNECT') AND has_schema_privilege('ralph_responder','public','USAGE') AND NOT has_schema_privilege('ralph_responder','public','CREATE') AND has_column_privilege('ralph_responder','incidents','incident_id','SELECT,UPDATE') AND has_column_privilege('ralph_responder','incidents','alert_type','SELECT') AND has_column_privilege('ralph_responder','remediation_attempts','details','SELECT') AND has_column_privilege('ralph_responder','incident_ownership_leases','expires_at','SELECT,INSERT,UPDATE') AND has_column_privilege('ralph_responder','incident_ownership_leases','released_at','UPDATE') AND NOT has_column_privilege('ralph_responder','incident_ownership_leases','owner_id','UPDATE') AND NOT has_table_privilege('ralph_responder','incidents','SELECT,UPDATE') AND NOT has_table_privilege('ralph_responder','remediation_attempts','SELECT');", "t")
        assert_sql(container, "SELECT NOT has_table_privilege('ralph_responder','alert_fires','SELECT') AND NOT has_table_privilege('ralph_responder','live_strategies','SELECT') AND NOT has_table_privilege('ralph_responder','unrelated_secret','SELECT') AND NOT has_table_privilege('ralph_responder','incident_ownership_leases','DELETE,TRUNCATE');", "t")

        # Probe closed sets before seed writes that use their literals.
        constraints = psql(container, "SELECT conrelid::regclass, conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid IN ('incidents'::regclass, 'remediation_attempts'::regclass, 'incident_ownership_leases'::regclass) AND contype='c' ORDER BY conrelid::regclass::text, conname;")
        if (
            constraints.returncode
            or any(
                literal not in constraints.stdout
                for literal in ("actionable", "open", "proposed", "active", "monitoring_only")
            )
            or "execute" in constraints.stdout
        ):
            raise AssertionError("fixture closed-set constraint probe failed")
        print("[CONSTRAINT PROBE] " + constraints.stdout.strip().replace("\n", " | "))
        incident_id = "00000000-0000-4000-8000-000000001584"
        write(container, f"INSERT INTO incidents VALUES ('{incident_id}','stale_tick_detected','actionable','open','monitoring_only',now()+interval '1 hour'); INSERT INTO remediation_attempts VALUES ('10000000-0000-4000-8000-000000001584','{incident_id}','proposed','monitoring_only',now(),'{{\"contract_version\":\"remediation-contract-v1\",\"disposition\":\"proposed\",\"source_remediation_class\":\"stale_tick_recovery\",\"proposal\":{{\"remediation_class\":\"stale_tick_recovery\",\"idempotency_key\":\"fixture\"}}}}'::jsonb);")

        # The pre-existing ralph path remains usable after responder RLS policies.
        target(container)
        ralph_update = psql(container, f"UPDATE incidents SET sla_due_at = sla_due_at WHERE incident_id='{incident_id}';", user="ralph")
        if ralph_update.returncode:
            raise AssertionError(f"existing ralph incident policy was weakened: {ralph_update.stderr.strip()}")

        # The lock needs UPDATE, but RLS makes a semantic incident mutation fail.
        target(container)
        lock = psql(container, f"BEGIN; SELECT incident_id FROM incidents WHERE incident_id='{incident_id}' FOR UPDATE; ROLLBACK;", user="ralph_responder")
        if lock.returncode or incident_id not in lock.stdout.splitlines():
            raise AssertionError(f"row-lock compatibility failed: {lock.stderr.strip()}")
        must_fail(
            container,
            f"UPDATE incidents SET incident_id=incident_id WHERE incident_id='{incident_id}';",
            expected_error="new row violates row-level security policy",
        )
        must_fail(container, f"UPDATE incidents SET lifecycle_state='closed' WHERE incident_id='{incident_id}';")
        must_fail(container, "DELETE FROM incidents;")
        must_fail(container, "TRUNCATE incidents;")
        must_fail(container, "SELECT * FROM alert_fires;")
        must_fail(container, "UPDATE incident_ownership_leases SET owner_id='spoofed-owner';")
        must_fail(container, "DELETE FROM incident_ownership_leases;")
        must_fail(container, "TRUNCATE incident_ownership_leases;")
        must_fail(container, f"INSERT INTO incident_ownership_leases (lease_id,incident_id,owner_id,expires_at,activation_mode) VALUES ('20000000-0000-4000-8000-000000001584','{incident_id}','spoofed-owner',now()+interval '1 minute','monitoring_only');")
        must_fail(container, f"INSERT INTO incident_ownership_leases (lease_id,incident_id,owner_id,expires_at,activation_mode) VALUES ('30000000-0000-4000-8000-000000001584','{incident_id}','ralph-responder',now()+interval '1 minute','execute');")
        coordinator_probe(container, incident_id, password, port)

        # Only the documented one-owner predecessor may be reconciled.  Any
        # other same-name lease predicate must abort a repeat apply unchanged.
        write(container, "ALTER POLICY ralph_responder_leases_insert ON incident_ownership_leases WITH CHECK (owner_id = 'arbitrary-owner' AND activation_mode = 'monitoring_only');")
        target(container)
        lease_policy_drift = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if lease_policy_drift.returncode == 0:
            raise AssertionError("migration accepted arbitrary same-name lease policy drift")
        write(container, "ALTER POLICY ralph_responder_leases_insert ON incident_ownership_leases WITH CHECK (owner_id IN ('ralph-responder', 'dorax') AND activation_mode = 'monitoring_only');")
        assert_final_lease_policies(container)
        # A same-name policy bound to another role must also fail, rather than
        # being retargeted or overwritten during reconciliation.
        write(container, "ALTER POLICY ralph_responder_leases_insert ON incident_ownership_leases TO ralph;")
        target(container)
        foreign_role_policy = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if foreign_role_policy.returncode == 0:
            raise AssertionError("migration accepted a same-name lease policy for another role")
        write(container, "ALTER POLICY ralph_responder_leases_insert ON incident_ownership_leases TO ralph_responder;")
        assert_final_lease_policies(container)

        # A policy with an expected name but a permissive UPDATE check is a
        # real responder capability and must not be accepted on re-apply.
        write(container, "ALTER POLICY ralph_responder_incidents_lock_only ON incidents WITH CHECK (true);")
        target(container)
        policy_drift = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if policy_drift.returncode == 0:
            raise AssertionError("migration accepted permissive responder policy drift")
        # Restore the exact policy, then prove an effective SECURITY DEFINER
        # grant is rejected before restoring it for the independent relation
        # drift probe below.
        write(container, "ALTER POLICY ralph_responder_incidents_lock_only ON incidents WITH CHECK (false);")
        write(container, "GRANT EXECUTE ON FUNCTION public.responder_fixture_definer() TO ralph_responder;")
        target(container)
        definer_drift = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if definer_drift.returncode == 0:
            raise AssertionError("migration accepted effective SECURITY DEFINER responder drift")
        write(container, "REVOKE EXECUTE ON FUNCTION public.responder_fixture_definer() FROM ralph_responder;")
        # Prove genuinely broader table drift also fails rather than being
        # silently repaired.
        write(container, "GRANT SELECT ON alert_fires TO ralph_responder;")
        target(container)
        drift = psql(container, migration, environment={"RALPH_RESPONDER_POSTGRES_PASSWORD": password})
        if drift.returncode == 0:
            raise AssertionError("migration accepted broad pre-existing responder drift")
        print("[PASS] responder role attributes, exact privileges, Ralph-to-DoraX exact-expiry takeover, single active lease, RLS ownership, idempotency, and drift rejection verified")
        return 0
    except AssertionError as exc:
        print(f"[FAIL] {exc}")
        return 1
    finally:
        docker("rm", "-f", container)


if __name__ == "__main__":
    raise SystemExit(main())
