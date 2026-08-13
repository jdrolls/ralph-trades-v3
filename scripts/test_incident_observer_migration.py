#!/usr/bin/env python3
"""Real PostgreSQL 16 migration and incident-observer integration test (#1584).

DDL/probes run only through ``docker exec`` in an owned ephemeral container.
The observer process reaches that container only through an explicit non-5432
loopback publication, proving its real DB-API path without touching a host DB.

Run: python3 scripts/test_incident_observer_migration.py
Exit: 0 pass; 1 assertion/migration failure; 77 Docker unavailable.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_SKIP = 77
SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS.parent
MIGRATION = SCRIPTS / "migrate_2026-08-13_incident_observer.sql"
OBSERVER = SCRIPTS / "incident_observer.py"
PUBLISHED_PORT = "55432"  # Explicit, owned test loopback port; never host 5432.


def docker(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], input=input_text, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False,
    )


def psql(container: str, sql: str) -> subprocess.CompletedProcess[str]:
    """Execute SQL only through docker exec against the ephemeral container."""
    return docker(
        "exec", "-i", container, "psql", "-X", "-tA", "-F", "|",
        "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", "postgres",
        "-d", "postgres", input_text=sql,
    )


def assert_sql(container: str, sql: str, expected: str) -> None:
    result = psql(container, sql)
    if result.returncode:
        raise AssertionError(f"SQL failed: {result.stderr.strip()}")
    actual = result.stdout.strip()
    if actual != expected:
        raise AssertionError(f"SQL output {actual!r}, expected {expected!r}; sql={sql!r}")


def must_fail(container: str, sql: str, label: str) -> None:
    result = psql(container, sql)
    if result.returncode == 0:
        raise AssertionError(f"{label}: expected closed-set/unique rejection, got success")


def observer_python() -> str:
    candidates = (
        REPO_ROOT / "engine" / ".venv" / "bin" / "python",
        Path(os.environ.get("RALPH_TEST_PYTHON", "")),
        Path("/home/jdrolls/live/ralph-trades-v3/engine/.venv/bin/python3"),
    )
    for candidate in candidates:
        if str(candidate) and candidate.is_file():
            probe = subprocess.run(
                [str(candidate), "-c", "import psycopg2"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if probe.returncode == 0:
                return str(candidate)
    raise AssertionError(
        "observer integration requires a Python interpreter with psycopg2; "
        "set RALPH_TEST_PYTHON to the project engine venv"
    )


def observer_environment() -> dict[str, str]:
    return os.environ | {
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": PUBLISHED_PORT,
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": "",
        "POSTGRES_DB": "postgres",
    }


def run_observer() -> dict[str, int]:
    result = subprocess.run(
        [observer_python(), str(OBSERVER)], env=observer_environment(), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(f"observer failed rc={result.returncode}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"observer did not emit JSON: {result.stdout!r}") from exc


def envelope(event_id: str, alert_type: str = "active_instrument_cache_unhealthy") -> dict[str, object]:
    return {
        "schema_version": 1,
        "alert_event_id": event_id,
        "alert_type": alert_type,
        "subject_id": "MNQ",
        "severity": "CRITICAL",
        "source": "incident-observer-test",
        "host": "ralph-live",
        "detected_at": "2026-08-13T21:00:00Z",
        "remediation_class": "data_staleness",
        "affected_scope": {"kind": "instrument", "instrument": "MNQ"},
        "dedup_key": "active_instrument_cache_unhealthy:MNQ",
        "mode": "monitoring_only",
        "details": {"age_seconds": 91},
    }


def main() -> int:
    if shutil.which("docker") is None:
        print("[SKIP] Docker is unavailable; real PostgreSQL 16 test is not runnable.")
        return EXIT_SKIP
    info = docker("info")
    if info.returncode:
        print("[SKIP] Docker daemon is unavailable; real PostgreSQL 16 test is not runnable.")
        return EXIT_SKIP

    container = f"ralph-incident-observer-test-{uuid.uuid4().hex[:12]}"
    started = docker(
        "run", "--rm", "-d", "--name", container,
        "-p", f"127.0.0.1:{PUBLISHED_PORT}:5432",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:16-alpine",
    )
    if started.returncode:
        print(f"[FAIL] Could not start owned ephemeral postgres:16 container: {started.stderr.strip()}")
        return EXIT_FAIL
    try:
        target = None
        for _ in range(60):
            ready = docker("exec", container, "pg_isready", "-U", "postgres", "-d", "postgres")
            if ready.returncode == 0:
                candidate = psql(container, "SELECT current_database(), inet_server_port();")
                if candidate.returncode == 0:
                    target = candidate
                    break
            time.sleep(0.25)
        if target is None:
            raise AssertionError("ephemeral Postgres 16 did not become query-ready")

        # Mandatory pre-DDL/write DB-safety confirmation, deliberately echoed.
        print("[DB TARGET] " + target.stdout.strip())
        if target.stdout.strip() != "postgres|5432":
            raise AssertionError("refusing DDL: target is not the owned ephemeral postgres database")

        dependency = psql(container, "CREATE TABLE alert_fires (id bigint PRIMARY KEY, fired_at timestamptz NOT NULL, payload jsonb);")
        if dependency.returncode:
            raise AssertionError(f"alert_fires setup failed: {dependency.stderr.strip()}")
        for apply in (MIGRATION.read_text(), MIGRATION.read_text()):
            applied = psql(container, apply)
            if applied.returncode:
                raise AssertionError(f"idempotent migration apply failed: {applied.stderr.strip()}")

        assert_sql(
            container,
            "SELECT string_agg(table_name, ',' ORDER BY table_name) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name IN "
            "('incidents','alert_observations','incident_intake_checkpoints','incident_ownership_leases','remediation_attempts',"
            "'consequential_actions','incident_verification_evidence','incident_escalations','incident_intake_runs');",
            "alert_observations,consequential_actions,incident_escalations,incident_intake_checkpoints,incident_intake_runs,incident_ownership_leases,incident_verification_evidence,incidents,remediation_attempts",
        )
        constraints = psql(container, "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='incidents'::regclass AND contype='c' ORDER BY conname;")
        if constraints.returncode or "incidents_classification_check" not in constraints.stdout or "monitoring_only" not in constraints.stdout:
            raise AssertionError(f"closed-set constraint probe failed: {constraints.stdout} {constraints.stderr}")
        print("[CONSTRAINT PROBE] " + constraints.stdout.strip().replace("\n", " | "))

        incident_id = "00000000-0000-4000-8000-000000000001"
        valid_incident = (
            "INSERT INTO incidents (incident_id,fingerprint,alert_type,classification,lifecycle_state,activation_mode,"
            "hypothetical_route,sla_due_at,first_observed_at,last_observed_at) VALUES "
            f"('{incident_id}','v1:test','active_instrument_cache_unhealthy','actionable','open','monitoring_only','investigate_data',now()+interval '15 minutes',now(),now());"
        )
        if psql(container, valid_incident).returncode:
            raise AssertionError("valid incident insert failed")
        # The constraint probe above precedes this new invalid literal write.
        must_fail(container, valid_incident.replace("'actionable'", "'unapproved_literal'"), "classification literal")

        lease_sql = (
            "BEGIN; INSERT INTO incident_ownership_leases (lease_id,incident_id,owner_id,lease_state,expires_at,activation_mode) "
            f"VALUES ('{{lease}}','{incident_id}','owner','active',now()+interval '5 minutes','monitoring_only'); "
            "SELECT pg_sleep(1); COMMIT;"
        )
        first = subprocess.Popen(
            ["docker", "exec", "-i", container, "psql", "-X", "-tA", "-F", "|", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", "postgres", "-d", "postgres"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert first.stdin is not None
        first.stdin.write(lease_sql.format(lease="00000000-0000-4000-8000-000000000010"))
        first.stdin.close()
        time.sleep(0.15)
        second = psql(container, lease_sql.format(lease="00000000-0000-4000-8000-000000000011"))
        first.wait(timeout=5)
        first_stderr = first.stderr.read() if first.stderr is not None else ""
        if first.returncode != 0 or second.returncode == 0:
            raise AssertionError(f"exclusive active lease failed: first={first.returncode}:{first_stderr}; second={second.returncode}:{second.stderr}")
        assert_sql(container, "SELECT count(*) FROM incident_ownership_leases WHERE lease_state='active';", "1")

        action = (
            "INSERT INTO consequential_actions (action_id,incident_id,idempotency_key,action_kind,action_state,activation_mode) VALUES "
            f"('{{action}}','{incident_id}','route:event-1','route_record','recorded','monitoring_only');"
        )
        if psql(container, action.format(action="00000000-0000-4000-8000-000000000020")).returncode:
            raise AssertionError("first idempotent action insert failed")
        must_fail(container, action.format(action="00000000-0000-4000-8000-000000000021"), "consequential action idempotency")

        # Seed only through docker exec after the target and closed-set probes.
        valid = envelope("10000000-0000-4000-8000-000000000100")
        duplicate = dict(valid)
        invalid = dict(valid)
        invalid["mode"] = "execute"
        seed_sql = "\n".join(
            [
                "INSERT INTO alert_fires (id, fired_at, payload) VALUES (1, now(), NULL);",
                f"INSERT INTO alert_fires (id, fired_at, payload) VALUES (2, now(), '{json.dumps(invalid)}'::jsonb);",
                f"INSERT INTO alert_fires (id, fired_at, payload) VALUES (3, now(), '{json.dumps(valid)}'::jsonb);",
                f"INSERT INTO alert_fires (id, fired_at, payload) VALUES (4, now(), '{json.dumps(duplicate)}'::jsonb);",
            ]
        )
        seeded = psql(container, seed_sql)
        if seeded.returncode:
            raise AssertionError(f"observer seed failed: {seeded.stderr.strip()}")

        print(f"[OBSERVER PYTHON] {observer_python()} via 127.0.0.1:{PUBLISHED_PORT}")
        first_replay = run_observer()
        if first_replay != {"accepted_count": 2, "invalid_envelope_count": 1, "legacy_unprocessable_count": 1, "scanned_count": 4}:
            raise AssertionError(f"unexpected first replay report: {first_replay}")
        assert_sql(container, "SELECT count(*) FROM incidents WHERE fingerprint LIKE 'v1:active_instrument_cache_unhealthy:%';", "1")
        assert_sql(container, "SELECT count(*) FROM alert_observations;", "1")
        assert_sql(container, "SELECT count(*) FROM consequential_actions WHERE idempotency_key='route:10000000-0000-4000-8000-000000000100';", "1")
        assert_sql(container, "SELECT count(*) FROM incident_verification_evidence;", "1")
        assert_sql(container, f"SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='{ 'monitoring_only_alert_fires_v1' }';", "4")

        # A second default replay sees no rows; direct duplicate recovery cannot
        # create a second observation/action because alert_event_id is idempotent.
        if run_observer() != {"accepted_count": 0, "invalid_envelope_count": 0, "legacy_unprocessable_count": 0, "scanned_count": 0}:
            raise AssertionError("checkpoint replay did not converge after advancement")
        assert_sql(container, "SELECT count(*) FROM alert_observations;", "1")
        assert_sql(container, "SELECT count(*) FROM consequential_actions WHERE idempotency_key='route:10000000-0000-4000-8000-000000000100';", "1")

        # A failed transaction must leave the cursor at 4. All failure/concurrency
        # fixture DDL is deliberately confined to the owned ephemeral container.
        fail_trigger = psql(container, "CREATE FUNCTION observer_test_delay() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'forced observer failure'; END $$; CREATE TRIGGER observer_test_delay_before_insert BEFORE INSERT ON alert_observations FOR EACH ROW EXECUTE FUNCTION observer_test_delay();")
        if fail_trigger.returncode:
            raise AssertionError(f"failure trigger setup failed: {fail_trigger.stderr.strip()}")
        next_event = envelope("10000000-0000-4000-8000-000000000101", "archetype_verify_completed")
        next_seed = psql(container, f"INSERT INTO alert_fires (id, fired_at, payload) VALUES (5, now(), '{json.dumps(next_event)}'::jsonb);")
        if next_seed.returncode:
            raise AssertionError(f"concurrency seed failed: {next_seed.stderr.strip()}")
        failed_replay = subprocess.run([observer_python(), str(OBSERVER)], env=observer_environment(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if failed_replay.returncode == 0:
            raise AssertionError("forced ingestion failure unexpectedly committed")
        assert_sql(container, "SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='monitoring_only_alert_fires_v1';", "4")
        assert_sql(container, "SELECT count(*) FROM alert_observations;", "1")

        # Force enough overlap to prove the singleton checkpoint lock: only one
        # concurrent CLI process may scan the recovered durable row.
        delay = psql(container, "CREATE OR REPLACE FUNCTION observer_test_delay() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(0.25); RETURN NEW; END $$;")
        if delay.returncode:
            raise AssertionError(f"concurrency delay setup failed: {delay.stderr.strip()}")
        first_cli = subprocess.Popen([observer_python(), str(OBSERVER)], env=observer_environment(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.05)
        second_cli = subprocess.Popen([observer_python(), str(OBSERVER)], env=observer_environment(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        first_stdout, first_stderr = first_cli.communicate(timeout=10)
        second_stdout, second_stderr = second_cli.communicate(timeout=10)
        if first_cli.returncode or second_cli.returncode:
            raise AssertionError(f"concurrent observers failed: first={first_cli.returncode}:{first_stderr}; second={second_cli.returncode}:{second_stderr}")
        try:
            concurrent_reports = [json.loads(first_stdout), json.loads(second_stdout)]
        except json.JSONDecodeError as exc:
            raise AssertionError(f"concurrent observers did not emit JSON: {first_stdout!r}; {second_stdout!r}") from exc
        if sum(report["scanned_count"] for report in concurrent_reports) != 1 or sum(report["accepted_count"] for report in concurrent_reports) != 1:
            raise AssertionError(f"checkpoint lock allowed duplicate concurrent scanning: {concurrent_reports}")
        assert_sql(container, "SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='monitoring_only_alert_fires_v1';", "5")
        assert_sql(container, "SELECT count(*) FROM alert_observations;", "2")
        print("[PASS] PostgreSQL migration, checkpoint replay, concurrency, legacy/invalid advancement, and idempotent observer ingestion verified")
        return EXIT_PASS
    except AssertionError as exc:
        print(f"[FAIL] {exc}")
        return EXIT_FAIL
    finally:
        docker("rm", "-f", container)


if __name__ == "__main__":
    raise SystemExit(main())
