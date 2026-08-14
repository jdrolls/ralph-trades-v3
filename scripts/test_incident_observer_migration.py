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
PRIVILEGE_MANIFEST = SCRIPTS / "runtime_privilege_manifest.json"
PUBLISHED_PORT = "55432"  # Explicit, owned test loopback port; never host 5432.
APP_PATH_TARGET_ASSERTED = False


def docker(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], input=input_text, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False,
    )


def psql(container: str, sql: str, *, user: str = "postgres") -> subprocess.CompletedProcess[str]:
    """Execute SQL only through docker exec against the ephemeral container."""
    return docker(
        "exec", "-i", container, "psql", "-X", "-tA", "-F", "|",
        "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", user,
        "-d", "postgres", input_text=sql,
    )


def assert_sql(container: str, sql: str, expected: str) -> None:
    result = psql(container, sql)
    if result.returncode:
        raise AssertionError(f"SQL failed: {result.stderr.strip()}")
    actual = result.stdout.strip()
    if actual != expected:
        raise AssertionError(f"SQL output {actual!r}, expected {expected!r}; sql={sql!r}")


def must_fail(container: str, sql: str, label: str, *, user: str = "postgres") -> None:
    result = psql(container, sql, user=user)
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
        "POSTGRES_USER": "ralph",
        "POSTGRES_PASSWORD": "",
        "POSTGRES_DB": "postgres",
    }


def assert_app_path_target() -> None:
    """Prove the real runtime DB connector reaches only the owned fixture."""
    global APP_PATH_TARGET_ASSERTED
    environment = observer_environment()
    expected_environment = {
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": PUBLISHED_PORT,
        "POSTGRES_DB": "postgres",
    }
    if {key: environment.get(key) for key in expected_environment} != expected_environment:
        raise AssertionError("observer environment is not the owned loopback fixture")

    program = f"""
import json
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
from notify import db_connect
from incident_observer import _db_connect

def target(connector):
    with connector() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), inet_server_port()")
            database, server_port = cur.fetchone()
    return {{"database": database, "server_port": server_port}}

print(json.dumps({{
    "notify.db_connect": target(db_connect),
    "incident_observer._db_connect": target(_db_connect),
}}, sort_keys=True))
"""
    result = subprocess.run(
        [observer_python(), "-c", program], env=environment, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(
            f"app-path target probe failed rc={result.returncode}: {result.stderr.strip()}"
        )
    try:
        targets = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"app-path target probe did not emit JSON: {result.stdout!r}") from exc
    expected_target = {"database": "postgres", "server_port": 5432}
    expected_targets = {
        "notify.db_connect": expected_target,
        "incident_observer._db_connect": expected_target,
    }
    if targets != expected_targets:
        raise AssertionError(f"app-path target mismatch: {targets!r}")
    print(
        "[APP DB TARGET] host=127.0.0.1 configured_port=55432 database=postgres; "
        "notify.db_connect=database=postgres,server_port=5432; "
        "incident_observer._db_connect=database=postgres,server_port=5432"
    )
    APP_PATH_TARGET_ASSERTED = True


def require_app_path_target() -> None:
    if not APP_PATH_TARGET_ASSERTED:
        raise AssertionError("app-path DB target must be asserted before Python DB writes")


def assert_alert_fires_manifest_contract() -> None:
    """Keep the runtime checker aligned with notify's append/read SQL paths."""
    try:
        manifest = json.loads(PRIVILEGE_MANIFEST.read_text())
        entries = manifest["required_table_privileges"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise AssertionError(f"invalid runtime privilege manifest: {exc}") from exc
    if not isinstance(entries, list):
        raise AssertionError("runtime privilege manifest required_table_privileges must be a list")
    alert_fires = [
        entry for entry in entries
        if isinstance(entry, dict) and entry.get("table") == "alert_fires"
    ]
    if alert_fires != [{"table": "alert_fires", "privileges": ["SELECT", "INSERT"]}]:
        raise AssertionError(
            "runtime privilege manifest must declare alert_fires SELECT and INSERT "
            f"for notify writer plus observer reader, got {alert_fires!r}"
        )


def run_notify_writer() -> bool:
    """Exercise notify.write_alert_fire via its real runtime DB environment."""
    require_app_path_target()
    program = f"""
import json
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
from notify import write_alert_fire
written = write_alert_fire(
    alert_type="incident_observer_privilege_probe",
    subject_id="MNQ",
    severity="CRITICAL",
    delivery_action="immediate",
    delivered=False,
    source="incident-observer-privilege-probe",
    message_hash="0" * 64,
    payload={{"probe": "notify.write_alert_fire"}},
)
print(json.dumps({{"written": written}}))
"""
    result = subprocess.run(
        [observer_python(), "-c", program], env=observer_environment(), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(f"notify writer failed rc={result.returncode}: {result.stderr.strip()}")
    try:
        output = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"notify writer did not emit JSON: {result.stdout!r}") from exc
    if output != {"written": True}:
        raise AssertionError(f"notify writer reported failure: {output!r}; stderr={result.stderr.strip()}")
    return True


def run_observer() -> dict[str, int]:
    require_app_path_target()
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


def matching_intake_run_count(container: str, report: dict[str, int]) -> int:
    """Count persisted run records whose audit counters equal a CLI report."""
    fields = (
        "scanned_count",
        "accepted_count",
        "legacy_unprocessable_count",
        "invalid_envelope_count",
    )
    if set(report) != set(fields) or any(not isinstance(report[field], int) for field in fields):
        raise AssertionError(f"observer emitted an invalid intake report shape: {report!r}")
    sql = (
        "SELECT count(*) FROM incident_intake_runs WHERE "
        + " AND ".join(f"{field} = {report[field]}" for field in fields)
        + ";"
    )
    result = psql(container, sql)
    if result.returncode:
        raise AssertionError(f"intake-run audit query failed: {result.stderr.strip()}")
    try:
        return int(result.stdout.strip())
    except ValueError as exc:
        raise AssertionError(f"intake-run audit query returned {result.stdout!r}") from exc


def run_observer_and_assert_persisted_report(
    container: str, expected: dict[str, int]
) -> dict[str, int]:
    """Run normal checkpoint intake and prove its exact audit counters persisted."""
    matching_before = matching_intake_run_count(container, expected)
    report = run_observer()
    if report != expected:
        raise AssertionError(f"unexpected observer report: {report}; expected {expected}")
    matching_after = matching_intake_run_count(container, report)
    # The report tuple is queried directly from Postgres rather than inferred
    # from stdout alone; this run must add exactly one matching audit record.
    if matching_after != matching_before + 1:
        raise AssertionError(
            "incident_intake_runs did not persist this run's exact counters: "
            f"before={matching_before}, after={matching_after}, report={report}"
        )
    return report


def run_immediate_intake(fire_id: int) -> dict[str, int]:
    """Call the production immediate-intake seam on one persisted fire row."""
    require_app_path_target()
    program = f"""
import json
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
from incident_observer import MonitoringOnlyRunner, PostgresIncidentStore, _forbidden_adapters, _db_connect
store = PostgresIncidentStore(_db_connect)
fires = list(store.iter_alert_fires(after_id={fire_id - 1}, limit=1))
if len(fires) != 1 or fires[0].fire_id != {fire_id}:
    raise RuntimeError('persisted alert_fires row {fire_id} was not found')
report = MonitoringOnlyRunner(_forbidden_adapters(store)).intake_immediately(fires[0])
print(json.dumps(report.__dict__, sort_keys=True))
"""
    result = subprocess.run(
        [observer_python(), "-c", program], env=observer_environment(), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(f"immediate intake failed rc={result.returncode}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"immediate intake did not emit JSON: {result.stdout!r}") from exc


def run_lease_api(action: str, incident_id: str, owner_id: str, *, ttl_seconds: int = 30, lease_id: str | None = None) -> dict[str, object]:
    """Exercise the coordinator through the owned app DB target only."""
    require_app_path_target()
    lease_argument = repr(lease_id) if lease_id is not None else "None"
    program = f"""
import json
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
from incident_lease import IncidentLeaseCoordinator
from incident_observer import _db_connect
coordinator = IncidentLeaseCoordinator(_db_connect)
if {action!r} == "claim":
    result = coordinator.claim({incident_id!r}, {owner_id!r}, {ttl_seconds!r})
else:
    result = coordinator.release({incident_id!r}, {lease_argument}, {owner_id!r})
print(json.dumps({{
    "disposition": result.disposition.value,
    "lease_id": str(result.lease.lease_id) if result.lease else None,
}}, sort_keys=True))
"""
    result = subprocess.run(
        [observer_python(), "-c", program], env=observer_environment(), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(f"lease API {action} failed rc={result.returncode}: {result.stderr.strip()}")
    try:
        output = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"lease API did not emit JSON: {result.stdout!r}") from exc
    if set(output) != {"disposition", "lease_id"}:
        raise AssertionError(f"lease API emitted invalid result: {output!r}")
    return output


def envelope(
    event_id: str,
    alert_type: str = "stale_tick_detected",
    *,
    detected_at: str = "2026-08-13T21:00:00Z",
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "alert_event_id": event_id,
        "alert_type": alert_type,
        "subject_id": "MNQ",
        "severity": "CRITICAL",
        "source": "incident-observer-test",
        "host": "ralph-live",
        "detected_at": detected_at,
        "remediation_class": "stale_tick_recovery",
        "affected_scope": {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"},
        "dedup_key": f"{alert_type}:MNQ",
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

        assert_alert_fires_manifest_contract()

        role = psql(container, "CREATE ROLE ralph LOGIN;")
        if role.returncode:
            raise AssertionError(f"ralph role setup failed: {role.stderr.strip()}")
        # Match the production V5.3 ledger, including the serial sequence the
        # notify writer advances, rather than using a three-column read proxy.
        dependency = psql(
            container,
            "CREATE TABLE public.alert_fires ("
            "id bigserial PRIMARY KEY, "
            "alert_type text NOT NULL, "
            "subject_id text NOT NULL, "
            "severity text NOT NULL, "
            "fired_at timestamptz NOT NULL DEFAULT now(), "
            "delivery_action text NOT NULL, "
            "delivered boolean NOT NULL, "
            "source text NOT NULL, "
            "message_hash text, "
            "payload jsonb"
            ");",
        )
        if dependency.returncode:
            raise AssertionError(f"alert_fires setup failed: {dependency.stderr.strip()}")

        migration_sql = MIGRATION.read_text()

        # A role-named schema must not capture unqualified lifecycle DDL. This
        # reproduces the default postgres search-path hazard before every apply.
        hostile_schema = psql(container, "CREATE SCHEMA postgres AUTHORIZATION postgres;")
        if hostile_schema.returncode:
            raise AssertionError(f"hostile search_path schema setup failed: {hostile_schema.stderr.strip()}")
        assert_sql(container, "SHOW search_path;", '"$user", public')

        # A same-named but detached sequence must not satisfy the owner-only
        # migration. The real id default remains attached to a different
        # sequence, matching the drift that a name/type-only check misses.
        detached_setup = psql(
            container,
            "ALTER SEQUENCE public.alert_fires_id_seq RENAME TO alert_fires_actual_id_seq; "
            "CREATE SEQUENCE public.alert_fires_id_seq; "
            "ALTER TABLE public.alert_fires OWNER TO ralph; "
            "ALTER SEQUENCE public.alert_fires_actual_id_seq OWNER TO ralph; "
            "ALTER SEQUENCE public.alert_fires_id_seq OWNER TO ralph;",
        )
        if detached_setup.returncode:
            raise AssertionError(
                "detached-sequence fixture setup failed: "
                f"{detached_setup.stderr.strip()}"
            )
        assert_sql(
            container,
            "SELECT pg_get_serial_sequence('public.alert_fires', 'id');",
            "public.alert_fires_actual_id_seq",
        )
        assert_sql(
            container,
            "SELECT string_agg(c.relname || ':' || pg_get_userbyid(c.relowner), ',' ORDER BY c.relname) "
            "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname IN "
            "('alert_fires','alert_fires_actual_id_seq','alert_fires_id_seq');",
            "alert_fires:ralph,alert_fires_actual_id_seq:ralph,alert_fires_id_seq:ralph",
        )
        detached_apply = psql(container, migration_sql, user="postgres")
        if detached_apply.returncode == 0:
            raise AssertionError("detached alert_fires_id_seq unexpectedly applied the migration")
        assert_sql(
            container,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_name IN ('incidents','alert_observations','incident_intake_checkpoints',"
            "'incident_ownership_leases','remediation_attempts','consequential_actions',"
            "'incident_verification_evidence','incident_escalations','incident_intake_runs');",
            "0",
        )
        assert_sql(
            container,
            "SELECT pg_get_serial_sequence('public.alert_fires', 'id') || '|' || owners "
            "FROM (SELECT string_agg(c.relname || ':' || pg_get_userbyid(c.relowner), ',' ORDER BY c.relname) AS owners "
            "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname IN "
            "('alert_fires','alert_fires_actual_id_seq','alert_fires_id_seq')) AS ownership;",
            "public.alert_fires_actual_id_seq|alert_fires:ralph,alert_fires_actual_id_seq:ralph,alert_fires_id_seq:ralph",
        )

        # Rebuild the positive production-shaped fixture after proving the
        # failed transaction did not create lifecycle tables or mutate either
        # protected relation. The owned ephemeral fixture is the only target.
        reset_detached = psql(
            container,
            "DROP TABLE public.alert_fires; "
            "DROP SEQUENCE public.alert_fires_id_seq; "
            "CREATE TABLE public.alert_fires ("
            "id bigserial PRIMARY KEY, "
            "alert_type text NOT NULL, "
            "subject_id text NOT NULL, "
            "severity text NOT NULL, "
            "fired_at timestamptz NOT NULL DEFAULT now(), "
            "delivery_action text NOT NULL, "
            "delivered boolean NOT NULL, "
            "source text NOT NULL, "
            "message_hash text, "
            "payload jsonb"
            "); "
            "ALTER TABLE public.alert_fires OWNER TO ralph; "
            "ALTER SEQUENCE public.alert_fires_id_seq OWNER TO ralph;",
        )
        if reset_detached.returncode:
            raise AssertionError(
                "positive alert_fires fixture rebuild failed: "
                f"{reset_detached.stderr.strip()}"
            )
        assert_sql(
            container,
            "SELECT string_agg(c.relname || ':' || pg_get_userbyid(c.relowner), ',' ORDER BY c.relname) "
            "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname IN ('alert_fires','alert_fires_id_seq');",
            "alert_fires:ralph,alert_fires_id_seq:ralph",
        )

        # A correct default with the lifecycle ownership dependency removed must
        # independently fail the OWNED BY guard, not only the allocator-name guard.
        detach_ownership = psql(
            container,
            "ALTER SEQUENCE public.alert_fires_id_seq OWNED BY NONE;",
        )
        if detach_ownership.returncode:
            raise AssertionError(
                "OWNED BY negative fixture setup failed: "
                f"{detach_ownership.stderr.strip()}"
            )
        assert_sql(
            container,
            "SELECT pg_get_expr(ad.adbin, ad.adrelid) FROM pg_attrdef AS ad "
            "JOIN pg_attribute AS a ON a.attrelid = ad.adrelid AND a.attnum = ad.adnum "
            "WHERE ad.adrelid = 'public.alert_fires'::regclass AND a.attname = 'id';",
            "nextval('alert_fires_id_seq'::regclass)",
        )
        detached_ownership_apply = psql(container, migration_sql, user="postgres")
        if detached_ownership_apply.returncode == 0:
            raise AssertionError("alert_fires_id_seq without OWNED BY unexpectedly applied the migration")
        assert_sql(
            container,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_name IN ('incidents','alert_observations','incident_intake_checkpoints',"
            "'incident_ownership_leases','remediation_attempts','consequential_actions',"
            "'incident_verification_evidence','incident_escalations','incident_intake_runs');",
            "0",
        )
        assert_sql(
            container,
            "SELECT pg_get_userbyid(c.relowner) FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname = 'alert_fires_id_seq';",
            "ralph",
        )
        restore_ownership = psql(
            container,
            "ALTER SEQUENCE public.alert_fires_id_seq OWNED BY public.alert_fires.id;",
        )
        if restore_ownership.returncode:
            raise AssertionError(
                "OWNED BY positive fixture restore failed: "
                f"{restore_ownership.stderr.strip()}"
            )

        # The runtime role must be rejected before DDL; this probes the actual
        # migration invocation instead of merely relying on its comments.
        ralph_apply = psql(container, migration_sql, user="ralph")
        if ralph_apply.returncode == 0:
            raise AssertionError("runtime ralph unexpectedly applied the owner-only migration")
        assert_sql(
            container,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_name IN ('incidents','alert_observations','incident_intake_checkpoints',"
            "'incident_ownership_leases','remediation_attempts','consequential_actions',"
            "'incident_verification_evidence','incident_escalations','incident_intake_runs');",
            "0",
        )

        # Only the administrative owner may apply the migration. Reapplying as
        # postgres also proves the owner/non-membership checks are idempotent.
        for apply in (migration_sql, migration_sql):
            applied = psql(container, apply, user="postgres")
            if applied.returncode:
                raise AssertionError(f"postgres idempotent migration apply failed: {applied.stderr.strip()}")

        assert_sql(
            container,
            "SELECT string_agg(c.relname || ':' || pg_get_userbyid(c.relowner), ',' ORDER BY c.relname) "
            "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname IN ('alert_fires','alert_fires_id_seq');",
            "alert_fires:postgres,alert_fires_id_seq:postgres",
        )
        assert_sql(
            container,
            "SELECT has_table_privilege('ralph', 'alert_fires', 'SELECT,INSERT') AND "
            "has_table_privilege('ralph', 'incidents', 'SELECT,INSERT,UPDATE') AND "
            "has_table_privilege('ralph', 'alert_observations', 'SELECT,INSERT') AND "
            "has_table_privilege('ralph', 'incident_intake_checkpoints', 'SELECT,INSERT,UPDATE') AND "
            "has_table_privilege('ralph', 'remediation_attempts', 'SELECT,INSERT') AND "
            "has_table_privilege('ralph', 'consequential_actions', 'SELECT,INSERT') AND "
            "has_table_privilege('ralph', 'incident_verification_evidence', 'SELECT,INSERT') AND "
            "has_table_privilege('ralph', 'incident_intake_runs', 'INSERT');",
            "t",
        )
        assert_sql(
            container,
            "SELECT NOT has_table_privilege('ralph', 'alert_fires', 'UPDATE') AND "
            "NOT has_table_privilege('ralph', 'alert_fires', 'DELETE') AND "
            "NOT has_table_privilege('ralph', 'alert_fires', 'TRUNCATE') AND "
            "NOT has_table_privilege('ralph', 'alert_fires', 'REFERENCES') AND "
            "NOT has_table_privilege('ralph', 'alert_fires', 'TRIGGER') AND "
            "(SELECT relowner <> 'ralph'::regrole FROM pg_class WHERE oid = 'alert_fires'::regclass) AND "
            "has_sequence_privilege('ralph', 'alert_fires_id_seq', 'USAGE') AND "
            "NOT has_sequence_privilege('ralph', 'alert_fires_id_seq', 'SELECT') AND "
            "NOT has_sequence_privilege('ralph', 'alert_fires_id_seq', 'UPDATE') AND "
            "NOT has_sequence_privilege('public', 'alert_fires_id_seq', 'USAGE') AND "
            "NOT has_sequence_privilege('public', 'alert_fires_id_seq', 'SELECT') AND "
            "NOT has_sequence_privilege('public', 'alert_fires_id_seq', 'UPDATE');",
            "t",
        )
        assert_sql(
            container,
            "SELECT bool_and(NOT has_table_privilege('public', 'public.' || table_name, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')) "
            "FROM unnest(ARRAY['alert_fires','incidents','alert_observations','incident_intake_checkpoints',"
            "'incident_ownership_leases','remediation_attempts','consequential_actions','incident_verification_evidence',"
            "'incident_escalations','incident_intake_runs']) AS table_name;",
            "t",
        )
        must_fail(container, "DELETE FROM incidents;", "ralph DELETE privilege", user="ralph")
        must_fail(container, "TRUNCATE incidents;", "ralph TRUNCATE privilege", user="ralph")
        # The production migration intentionally leaves leases inert. Grant the
        # owned fixture's runtime role only for this coordinator app-path test.
        lease_grant = psql(container, "GRANT SELECT, INSERT, UPDATE ON incident_ownership_leases TO ralph;")
        if lease_grant.returncode:
            raise AssertionError(f"lease fixture privilege grant failed: {lease_grant.stderr.strip()}")

        # Assert the production DB-API path before any Python writer or observer
        # can mutate the fixture; keep the docker-exec target echo above too.
        assert_app_path_target()

        # Prove the production writer's INSERT/default-nextval path works as
        # ralph, then reset only the owned fixture before deterministic replay.
        print(f"[NOTIFY PYTHON] {observer_python()} via 127.0.0.1:{PUBLISHED_PORT}")
        run_notify_writer()
        assert_sql(
            container,
            "SELECT count(*) FROM alert_fires WHERE "
            "id = 1 AND alert_type = 'incident_observer_privilege_probe' AND "
            "subject_id = 'MNQ' AND severity = 'CRITICAL' AND fired_at IS NOT NULL AND "
            "delivery_action = 'immediate' AND delivered = false AND "
            "source = 'incident-observer-privilege-probe' AND "
            "message_hash = repeat('0', 64) AND "
            "payload = '{\"probe\": \"notify.write_alert_fire\"}'::jsonb;",
            "1",
        )
        reset_probe = psql(
            container,
            "DELETE FROM alert_fires WHERE source = 'incident-observer-privilege-probe'; "
            "ALTER SEQUENCE alert_fires_id_seq RESTART WITH 1;",
        )
        if reset_probe.returncode:
            raise AssertionError(f"notify writer probe cleanup failed: {reset_probe.stderr.strip()}")
        assert_sql(container, "SELECT count(*) FROM alert_fires;", "0")

        assert_sql(
            container,
            "SELECT string_agg(table_name, ',' ORDER BY table_name) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name IN "
            "('incidents','alert_observations','incident_intake_checkpoints','incident_ownership_leases','remediation_attempts',"
            "'consequential_actions','incident_verification_evidence','incident_escalations','incident_intake_runs');",
            "alert_observations,consequential_actions,incident_escalations,incident_intake_checkpoints,incident_intake_runs,incident_ownership_leases,incident_verification_evidence,incidents,remediation_attempts",
        )
        assert_sql(
            container,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'postgres' "
            "AND table_name IN ('incidents','alert_observations','incident_intake_checkpoints',"
            "'incident_ownership_leases','remediation_attempts','consequential_actions',"
            "'incident_verification_evidence','incident_escalations','incident_intake_runs');",
            "0",
        )
        assert_sql(
            container,
            "SELECT string_agg(c.relname || ':' || pg_get_userbyid(c.relowner), ',' ORDER BY c.relname) "
            "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname IN "
            "('incidents','alert_observations','incident_intake_checkpoints','incident_ownership_leases',"
            "'remediation_attempts','consequential_actions','incident_verification_evidence',"
            "'incident_escalations','incident_intake_runs');",
            "alert_observations:postgres,consequential_actions:postgres,incident_escalations:postgres,incident_intake_checkpoints:postgres,incident_intake_runs:postgres,incident_ownership_leases:postgres,incident_verification_evidence:postgres,incidents:postgres,remediation_attempts:postgres",
        )
        assert_sql(
            container,
            "SELECT NOT pg_has_role('ralph', 'postgres', 'MEMBER') "
            "AND NOT pg_has_role('ralph', 'postgres', 'USAGE');",
            "t",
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
        # Rows 3 and 4 deliberately have distinct v1 event IDs but one type +
        # dedup key, so the projection must coalesce their incident while keeping
        # both durable observations and records.
        valid = envelope("10000000-0000-4000-8000-000000000100")
        same_incident_second = envelope(
            "10000000-0000-4000-8000-000000000104",
            detected_at="2026-08-13T22:00:00Z",
        )
        invalid = dict(valid)
        invalid["mode"] = "execute"
        valid_json = json.dumps(valid)
        seed_sql = "\n".join(
            [
                "INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (1,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test',NULL);",
                f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (2,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(invalid)}'::jsonb);",
                f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (3,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{valid_json}'::jsonb);",
                f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (4,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(same_incident_second)}'::jsonb);",
            ]
        )
        seeded = psql(container, seed_sql)
        if seeded.returncode:
            raise AssertionError(f"observer seed failed: {seeded.stderr.strip()}")

        # This is the production immediate-intake seam, called against a row
        # already persisted in alert_fires. It must create exactly one complete
        # monitoring-only projection and leave checkpoint ownership to replay.
        print(f"[OBSERVER PYTHON] {observer_python()} via 127.0.0.1:{PUBLISHED_PORT}")
        if run_immediate_intake(3) != {"accepted_count": 1, "invalid_envelope_count": 0, "legacy_unprocessable_count": 0, "scanned_count": 1}:
            raise AssertionError("production immediate intake did not accept its persisted row")
        active_fingerprint = "v1:stale_tick_detected:stale_tick_detected:MNQ"
        assert_sql(container, f"SELECT count(*) FROM incidents WHERE fingerprint='{active_fingerprint}';", "1")
        assert_sql(
            container,
            f"SELECT (SELECT count(*) FROM alert_observations o JOIN incidents i ON i.incident_id=o.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM remediation_attempts r JOIN incidents i ON i.incident_id=r.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM consequential_actions a JOIN incidents i ON i.incident_id=a.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM incident_verification_evidence e JOIN incidents i ON i.incident_id=e.incident_id WHERE i.fingerprint='{active_fingerprint}');",
            "1|1|1|1",
        )
        assert_sql(container, "SELECT count(*) FROM incident_intake_checkpoints;", "0")
        assert_sql(
            container,
            "SELECT attempt_state || '|' || (details->>'source_remediation_class') || '|' || "
            "(details->>'disposition') || '|' || (details #>> '{proposal,verification_requirements,0,name}') "
            "FROM remediation_attempts LIMIT 1;",
            "proposed|stale_tick_recovery|proposed|exact_contract_heartbeat",
        )
        assert_sql(
            container,
            "SELECT details #> '{proposal,affected_scope}' = "
            "'{\"kind\":\"contract\",\"contract\":\"MNQ 09-26\",\"feed\":\"primary\"}'::jsonb "
            "FROM remediation_attempts LIMIT 1;",
            "t",
        )
        assert_sql(
            container,
            f"SELECT count(*) FROM consequential_actions a JOIN incidents i ON i.incident_id=a.incident_id "
            f"WHERE i.fingerprint='{active_fingerprint}' AND a.action_kind='route_record' "
            "AND a.action_state='recorded' AND a.activation_mode='monitoring_only' "
            "AND a.details->>'executed'='false';",
            "1",
        )

        # Checkpoint recovery deliberately replays the immediate row. Its event
        # identity is idempotent, then the distinct same-fingerprint event is
        # persisted as the second observation and its related records.
        first_replay = run_observer()
        if first_replay != {"accepted_count": 2, "invalid_envelope_count": 1, "legacy_unprocessable_count": 1, "scanned_count": 4}:
            raise AssertionError(f"unexpected first replay report: {first_replay}")
        assert_sql(container, f"SELECT count(*) FROM incidents WHERE fingerprint='{active_fingerprint}';", "1")
        assert_sql(
            container,
            f"SELECT observation_count || '|' || to_char(last_observed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') || '|' || to_char(sla_due_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') FROM incidents WHERE fingerprint='{active_fingerprint}';",
            "2|2026-08-13T22:00:00Z|2026-08-13T21:01:00Z",
        )
        assert_sql(
            container,
            f"SELECT alert_event_id FROM alert_observations o JOIN incidents i ON i.incident_id=o.incident_id WHERE i.fingerprint='{active_fingerprint}' ORDER BY observed_at DESC LIMIT 1;",
            "10000000-0000-4000-8000-000000000104",
        )
        assert_sql(
            container,
            f"SELECT (SELECT count(*) FROM alert_observations o JOIN incidents i ON i.incident_id=o.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM remediation_attempts r JOIN incidents i ON i.incident_id=r.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM consequential_actions a JOIN incidents i ON i.incident_id=a.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM incident_verification_evidence e JOIN incidents i ON i.incident_id=e.incident_id WHERE i.fingerprint='{active_fingerprint}');",
            "2|2|2|2",
        )
        assert_sql(container, "SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='monitoring_only_alert_fires_v1';", "4")
        assert_sql(
            container,
            f"SELECT count(*) FROM remediation_attempts r JOIN incidents i ON i.incident_id=r.incident_id "
            f"WHERE i.fingerprint='{active_fingerprint}' AND r.attempt_state='proposed' "
            "AND r.details->>'source_remediation_class'='stale_tick_recovery';",
            "2",
        )
        assert_sql(
            container,
            f"SELECT count(DISTINCT (details #>> '{{proposal,idempotency_key}}')) || '|' || "
            f"count(DISTINCT (details #> '{{proposal,steps}}')) FROM remediation_attempts r "
            f"JOIN incidents i ON i.incident_id=r.incident_id WHERE i.fingerprint='{active_fingerprint}';",
            "1|1",
        )

        if run_observer() != {"accepted_count": 0, "invalid_envelope_count": 0, "legacy_unprocessable_count": 0, "scanned_count": 0}:
            raise AssertionError("checkpoint replay did not converge after advancement")
        assert_sql(container, f"SELECT count(*) FROM alert_observations o JOIN incidents i ON i.incident_id=o.incident_id WHERE i.fingerprint='{active_fingerprint}';", "2")

        # Every child lifecycle table is closed to execute activation. These are
        # independent real-Postgres constraint probes, not just migration text
        # checks; consequential actions are additionally closed to route records.
        must_fail(
            container,
            f"INSERT INTO alert_observations (observation_id,incident_id,alert_fire_id,alert_event_id,observed_at,envelope,ingestion_mode,activation_mode) VALUES ('00000000-0000-4000-8000-000000000030','{incident_id}',1,'10000000-0000-4000-8000-000000000130',now(),'{{}}'::jsonb,'monitoring_only','execute');",
            "alert_observations execute activation",
        )
        must_fail(
            container,
            "INSERT INTO remediation_attempts (attempt_id,incident_id,observation_id,route,attempt_state,activation_mode) SELECT '00000000-0000-4000-8000-000000000031',incident_id,observation_id,'observe_only','proposed','execute' FROM alert_observations LIMIT 1;",
            "remediation_attempts execute activation",
        )
        must_fail(
            container,
            f"INSERT INTO consequential_actions (action_id,incident_id,idempotency_key,action_kind,action_state,activation_mode) VALUES ('00000000-0000-4000-8000-000000000032','{incident_id}','route:execute-mode','route_record','recorded','execute');",
            "consequential_actions execute activation",
        )
        must_fail(
            container,
            f"INSERT INTO incident_verification_evidence (evidence_id,incident_id,alert_event_id,evidence_kind,verification_state,activation_mode,evidence) VALUES ('00000000-0000-4000-8000-000000000033','{incident_id}','10000000-0000-4000-8000-000000000131','envelope_validation','verified','execute','{{}}'::jsonb);",
            "incident_verification_evidence execute activation",
        )
        must_fail(
            container,
            f"INSERT INTO incident_escalations (escalation_id,incident_id,escalation_level,escalation_state,activation_mode) VALUES ('00000000-0000-4000-8000-000000000034','{incident_id}','operator','proposed','execute');",
            "incident_escalations execute activation",
        )
        must_fail(
            container,
            f"INSERT INTO consequential_actions (action_id,incident_id,idempotency_key,action_kind,action_state,activation_mode) VALUES ('00000000-0000-4000-8000-000000000035','{incident_id}','route:invalid-kind','external_execute','recorded','monitoring_only');",
            "consequential action kind",
        )

        # A failed transaction must leave the cursor at 4. All failure/concurrency
        # fixture DDL is deliberately confined to the owned ephemeral container.
        fail_trigger = psql(container, "CREATE FUNCTION observer_test_delay() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'forced observer failure'; END $$; CREATE TRIGGER observer_test_delay_before_insert BEFORE INSERT ON alert_observations FOR EACH ROW EXECUTE FUNCTION observer_test_delay();")
        if fail_trigger.returncode:
            raise AssertionError(f"failure trigger setup failed: {fail_trigger.stderr.strip()}")
        next_event = envelope("10000000-0000-4000-8000-000000000101", "archetype_verify_completed")
        next_seed = psql(container, f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (5,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(next_event)}'::jsonb);")
        if next_seed.returncode:
            raise AssertionError(f"concurrency seed failed: {next_seed.stderr.strip()}")
        failed_replay = subprocess.run([observer_python(), str(OBSERVER)], env=observer_environment(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if failed_replay.returncode == 0:
            raise AssertionError("forced ingestion failure unexpectedly committed")
        assert_sql(container, "SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='monitoring_only_alert_fires_v1';", "4")
        assert_sql(container, "SELECT count(*) FROM alert_observations;", "2")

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
        assert_sql(container, "SELECT count(*) FROM alert_observations;", "3")

        # Persisted classification/route/SLA values are asserted through the
        # real DB path. The unknown producer also must not claim a genuine
        # heartbeat fingerprint merely by reusing its dedup key.
        # A valid failed-close scope carried by an informational daily digest
        # must persist as suppressed: producers do not own remediation authority.
        daily = envelope("10000000-0000-4000-8000-000000000102", "daily_digest")
        daily["dedup_key"] = "daily_digest:2026-08-13"
        daily["remediation_class"] = "failed_order_close_recovery"
        daily["affected_scope"] = {
            "kind": "order",
            "account_id": "SIM101",
            "order_id": "order-102",
            "durable_intent_id": "intent-102",
        }
        shared_dedup_key = "ralph_live_heartbeat_alert:ralph-live"
        unknown_collision = envelope("10000000-0000-4000-8000-000000000103", "future_monitor")
        unknown_collision["dedup_key"] = shared_dedup_key
        unknown_collision["remediation_class"] = "restart_everything_now"
        unknown_collision["affected_scope"] = {"kind": "unknown"}
        heartbeat_collision = envelope("10000000-0000-4000-8000-000000000105", "ralph_live_heartbeat_alert")
        heartbeat_collision["dedup_key"] = shared_dedup_key
        heartbeat_collision["details"] = {"nested": {"token": "do-not-persist"}}
        collision_seed = psql(
            container,
            "\n".join(
                [
                    f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (6,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(daily)}'::jsonb);",
                    f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (7,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(unknown_collision)}'::jsonb);",
                    f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (8,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(heartbeat_collision)}'::jsonb);",
                ]
            ),
        )
        if collision_seed.returncode:
            raise AssertionError(f"classification seed failed: {collision_seed.stderr.strip()}")
        if run_observer() != {"accepted_count": 3, "invalid_envelope_count": 0, "legacy_unprocessable_count": 0, "scanned_count": 3}:
            raise AssertionError("classification/cross-type dedup replay failed")
        assert_sql(
            container,
            "SELECT string_agg(alert_type || ':' || classification || ':' || hypothetical_route || ':' || "
            "((EXTRACT(EPOCH FROM sla_due_at - first_observed_at) / 60)::integer), ',' ORDER BY alert_type) FROM incidents "
            "WHERE fingerprint IN ('v1:stale_tick_detected:stale_tick_detected:MNQ', "
            "'v1:daily_digest:daily_digest:2026-08-13', "
            "'v1:future_monitor:ralph_live_heartbeat_alert:ralph-live');",
            "daily_digest:informational:observe_only:240,future_monitor:unknown:review_operator:240,stale_tick_detected:actionable:investigate_data:1",
        )
        assert_sql(
            container,
            "SELECT string_agg(alert_type || ':' || classification, ',' ORDER BY alert_type) FROM incidents "
            "WHERE fingerprint IN ('v1:future_monitor:ralph_live_heartbeat_alert:ralph-live', "
            "'v1:ralph_live_heartbeat_alert:ralph_live_heartbeat_alert:ralph-live');",
            "future_monitor:unknown,ralph_live_heartbeat_alert:actionable",
        )
        assert_sql(
            container,
            "SELECT envelope #>> '{details,nested,token}' FROM alert_observations "
            "WHERE alert_event_id='10000000-0000-4000-8000-000000000105';",
            "[redacted]",
        )
        assert_sql(
            container,
            "SELECT attempt_state || '|' || (details->>'source_remediation_class') || '|' || "
            "(details->>'suppression_reason') FROM remediation_attempts r JOIN alert_observations o "
            "ON o.observation_id=r.observation_id WHERE o.alert_event_id='10000000-0000-4000-8000-000000000103';",
            "suppressed|restart_everything_now|unsupported_remediation_class",
        )
        assert_sql(
            container,
            "SELECT attempt_state || '|' || (details->>'source_remediation_class') || '|' || "
            "(details->>'suppression_reason') FROM remediation_attempts r JOIN alert_observations o "
            "ON o.observation_id=r.observation_id WHERE o.alert_event_id='10000000-0000-4000-8000-000000000102';",
            "suppressed|failed_order_close_recovery|alert_type_remediation_mismatch",
        )

        # A producer can redeliver a v1 event in a different durable fire row.
        # Its newer occurrence must not update the existing incident before the
        # event-identity guard rejects it, nor create any child lifecycle rows.
        duplicate_delivery = envelope(
            "10000000-0000-4000-8000-000000000104",
            detected_at="2026-08-13T23:00:00Z",
        )
        duplicate_seed = psql(
            container,
            "INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES "
            f"(9,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(duplicate_delivery)}'::jsonb);",
        )
        if duplicate_seed.returncode:
            raise AssertionError(f"duplicate-delivery seed failed: {duplicate_seed.stderr.strip()}")
        duplicate_report = run_observer_and_assert_persisted_report(
            container,
            {"accepted_count": 1, "invalid_envelope_count": 0, "legacy_unprocessable_count": 0, "scanned_count": 1},
        )
        if duplicate_report["accepted_count"] != 1:
            raise AssertionError("duplicate delivery was not scanned as a valid envelope")
        assert_sql(container, "SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='monitoring_only_alert_fires_v1';", "9")
        assert_sql(
            container,
            f"SELECT observation_count || '|' || to_char(last_observed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') || '|' || to_char(sla_due_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') FROM incidents WHERE fingerprint='{active_fingerprint}';",
            "2|2026-08-13T22:00:00Z|2026-08-13T21:01:00Z",
        )
        assert_sql(
            container,
            f"SELECT (SELECT count(*) FROM alert_observations o JOIN incidents i ON i.incident_id=o.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM remediation_attempts r JOIN incidents i ON i.incident_id=r.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM consequential_actions a JOIN incidents i ON i.incident_id=a.incident_id WHERE i.fingerprint='{active_fingerprint}') || '|' || "
            f"(SELECT count(*) FROM incident_verification_evidence e JOIN incidents i ON i.incident_id=e.incident_id WHERE i.fingerprint='{active_fingerprint}');",
            "2|2|2|2",
        )

        # An invalid timestamp is an envelope error, not legacy prose. The
        # normal checkpoint path must count and pass it, then persist a later
        # valid row from the same batch without replay-stalling.
        malformed_timestamp = envelope(
            "10000000-0000-4000-8000-000000000106",
            detected_at="not-a-timestamp",
        )
        valid_after_poison = envelope(
            "10000000-0000-4000-8000-000000000107",
            "account_snapshot_liveness",
            detected_at="2026-08-13T23:05:00Z",
        )
        poison_seed = psql(
            container,
            "\n".join(
                [
                    f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (10,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(malformed_timestamp)}'::jsonb);",
                    f"INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES (11,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-observer-test','{json.dumps(valid_after_poison)}'::jsonb);",
                ]
            ),
        )
        if poison_seed.returncode:
            raise AssertionError(f"checkpoint-poison seed failed: {poison_seed.stderr.strip()}")
        run_observer_and_assert_persisted_report(
            container,
            {"accepted_count": 1, "invalid_envelope_count": 1, "legacy_unprocessable_count": 0, "scanned_count": 2},
        )
        assert_sql(container, "SELECT last_alert_fire_id FROM incident_intake_checkpoints WHERE checkpoint_name='monitoring_only_alert_fires_v1';", "11")
        assert_sql(
            container,
            "SELECT count(*) FROM alert_observations WHERE alert_event_id='10000000-0000-4000-8000-000000000107';",
            "1",
        )
        # The earlier lease was an owned-fixture constraint probe, not observer
        # output. Remove it before proving the observer created no lease or escalation.
        cleanup_lease = psql(container, "DELETE FROM incident_ownership_leases;")
        if cleanup_lease.returncode:
            raise AssertionError(f"owned lease probe cleanup failed: {cleanup_lease.stderr.strip()}")
        assert_sql(container, "SELECT count(*) FROM incident_ownership_leases;", "0")
        assert_sql(container, "SELECT count(*) FROM incident_escalations;", "0")
        assert_sql(
            container,
            "SELECT conname FROM pg_constraint WHERE conrelid='remediation_attempts'::regclass "
            "AND conname='remediation_attempts_state_check';",
            "remediation_attempts_state_check",
        )

        # Use the actual coordinator API against the already-proven owned app
        # target. Distinct process claimers exercise the row-lock serialization.
        lease_incident = psql(
            container,
            f"SELECT incident_id FROM incidents WHERE fingerprint='{active_fingerprint}';",
        )
        if lease_incident.returncode:
            raise AssertionError(f"lease incident lookup failed: {lease_incident.stderr.strip()}")
        lease_incident_id = lease_incident.stdout.strip()
        if not lease_incident_id:
            raise AssertionError("lease incident was not persisted by the observer")
        claim_programs = []
        for owner in ("responder-a", "responder-b"):
            program = f"""
import json
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
from incident_lease import IncidentLeaseCoordinator
from incident_observer import _db_connect
result = IncidentLeaseCoordinator(_db_connect).claim({lease_incident_id!r}, {owner!r}, 30)
print(json.dumps({{"disposition": result.disposition.value, "lease_id": str(result.lease.lease_id) if result.lease else None}}))
"""
            claim_programs.append(subprocess.Popen(
                [observer_python(), "-c", program], env=observer_environment(), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        concurrent_claims = []
        for process in claim_programs:
            stdout, stderr = process.communicate(timeout=10)
            if process.returncode:
                raise AssertionError(f"concurrent lease claimer failed: {stderr.strip()}")
            concurrent_claims.append(json.loads(stdout))
        dispositions = sorted(str(result["disposition"]) for result in concurrent_claims)
        if dispositions != ["acquired", "busy"]:
            raise AssertionError(f"lease claimers did not serialize: {concurrent_claims!r}")
        acquired = next(result for result in concurrent_claims if result["disposition"] == "acquired")
        owner = "responder-a" if concurrent_claims[0] is acquired else "responder-b"
        lease_id = str(acquired["lease_id"])
        renewal_horizon = psql(
            container,
            "UPDATE incident_ownership_leases SET expires_at=now()+interval '5 minutes' "
            f"WHERE lease_id='{lease_id}'; "
            f"SELECT expires_at::text FROM incident_ownership_leases WHERE lease_id='{lease_id}';",
        )
        if renewal_horizon.returncode:
            raise AssertionError(f"lease renewal horizon fixture setup failed: {renewal_horizon.stderr.strip()}")
        requested_horizon = renewal_horizon.stdout.strip().splitlines()[-1]
        for _ in range(3):
            renewed = run_lease_api("claim", lease_incident_id, owner, ttl_seconds=30)
            if renewed != {"disposition": "renewed", "lease_id": lease_id}:
                raise AssertionError(f"same-owner renewal was not idempotent: {renewed!r}")
            current_horizon = psql(
                container,
                f"SELECT expires_at::text FROM incident_ownership_leases WHERE lease_id='{lease_id}';",
            )
            if current_horizon.returncode or current_horizon.stdout.strip() != requested_horizon:
                raise AssertionError(
                    "same-owner renewal accumulated TTL beyond its requested horizon: "
                    f"expected={requested_horizon!r}; actual={current_horizon.stdout.strip()!r}; "
                    f"stderr={current_horizon.stderr.strip()!r}"
                )
        wrong_owner = run_lease_api("release", lease_incident_id, "other-owner", lease_id=lease_id)
        if wrong_owner["disposition"] != "not_owner":
            raise AssertionError(f"wrong owner released or hid an active lease: {wrong_owner!r}")
        wrong_id = run_lease_api(
            "release", lease_incident_id, owner,
            lease_id="00000000-0000-4000-8000-000000000099",
        )
        if wrong_id["disposition"] != "not_found":
            raise AssertionError(f"wrong lease id released a lease: {wrong_id!r}")
        expire = psql(
            container,
            f"UPDATE incident_ownership_leases SET acquired_at=now()-interval '2 minutes', expires_at=now()-interval '1 second' WHERE lease_id='{lease_id}';",
        )
        if expire.returncode:
            raise AssertionError(f"lease expiry fixture setup failed: {expire.stderr.strip()}")
        takeover = run_lease_api("claim", lease_incident_id, "responder-c", ttl_seconds=30)
        if takeover["disposition"] != "acquired" or takeover["lease_id"] == lease_id:
            raise AssertionError(f"expired lease takeover was not a new claim: {takeover!r}")
        assert_sql(
            container,
            f"SELECT lease_state || '|' || (released_at IS NOT NULL) FROM incident_ownership_leases WHERE lease_id='{lease_id}';",
            "expired|true",
        )
        new_lease_id = str(takeover["lease_id"])
        released = run_lease_api("release", lease_incident_id, "responder-c", lease_id=new_lease_id)
        repeated_release = run_lease_api("release", lease_incident_id, "responder-c", lease_id=new_lease_id)
        if released["disposition"] != "released" or repeated_release["disposition"] != "already_released":
            raise AssertionError(f"matching lease release was not idempotent: {released!r}; {repeated_release!r}")

        # The persisted incident already has valid proposed attempts. A later
        # suppressed monitoring-only observation must supersede them for lease
        # eligibility rather than letting a historical proposal authorize work.
        newer_suppressed = psql(
            container,
            "INSERT INTO alert_fires (id,alert_type,subject_id,severity,fired_at,delivery_action,delivered,source,payload) VALUES "
            "(12,'test','MNQ','CRITICAL',now(),'immediate',false,'incident-lease-regression',NULL); "
            "INSERT INTO alert_observations "
            "(observation_id,incident_id,alert_fire_id,alert_event_id,observed_at,envelope,ingestion_mode,activation_mode) VALUES "
            "('00000000-0000-4000-8000-000000000040',"
            f"'{lease_incident_id}',12,'00000000-0000-4000-8000-000000000041',now(),'{{}}'::jsonb,'monitoring_only','monitoring_only'); "
            "INSERT INTO remediation_attempts "
            "(attempt_id,incident_id,observation_id,route,attempt_state,activation_mode,proposed_at,details) VALUES "
            "('00000000-0000-4000-8000-000000000042',"
            f"'{lease_incident_id}','00000000-0000-4000-8000-000000000040','investigate_data','suppressed','monitoring_only',now()+interval '1 hour','{{\"suppression_reason\":\"regression_newer_attempt\"}}'::jsonb);",
        )
        if newer_suppressed.returncode:
            raise AssertionError(f"newer suppressed remediation fixture failed: {newer_suppressed.stderr.strip()}")
        assert_sql(
            container,
            f"SELECT attempt_state FROM remediation_attempts WHERE incident_id='{lease_incident_id}' "
            "AND activation_mode='monitoring_only' ORDER BY proposed_at DESC, attempt_id DESC LIMIT 1;",
            "suppressed",
        )
        superseded = run_lease_api("claim", lease_incident_id, "responder-d", ttl_seconds=30)
        if superseded["disposition"] != "ineligible":
            raise AssertionError(
                "older proposed remediation attempt authorized a lease after a newer suppressed attempt: "
                f"{superseded!r}"
            )

        ineligible = run_lease_api("claim", incident_id, "responder-d", ttl_seconds=30)
        if ineligible["disposition"] != "ineligible":
            raise AssertionError(f"incident without proposed remediation received a lease: {ineligible!r}")
        assert_sql(container, f"SELECT count(*) FROM incident_ownership_leases WHERE incident_id='{incident_id}';", "0")
        print("[PASS] PostgreSQL migration, monitoring-only remediation persistence, lease coordination, replay idempotency, and least-privilege constraints verified")
        return EXIT_PASS
    except AssertionError as exc:
        print(f"[FAIL] {exc}")
        return EXIT_FAIL
    finally:
        docker("rm", "-f", container)


if __name__ == "__main__":
    raise SystemExit(main())
