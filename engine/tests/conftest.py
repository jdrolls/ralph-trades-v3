"""Import-time PostgreSQL safety guard for #1335 (incident: 2026-07-29).

This module deliberately imports no ``src`` code: several application modules create
SQLAlchemy engines at import time, so the guard and optional test database must exist
before pytest imports a test module.

It also keeps the Buzz alert sink inert, mirroring ``scripts/__tests__/conftest.py``
(issue #1549).
"""

from __future__ import annotations

import atexit
import functools
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest


_DEFAULT_HOST = "localhost"
_DEFAULT_PORT = "5432"
_DEFAULT_DB = "ralph"
_DOCKER_CONTAINER: str | None = None


def _db_target_allowed(dbname: str | None) -> bool:
    """Return whether a database target is permitted by the #1335 test guard."""
    if os.environ.get("RALPH_TEST_DB") == "1":
        return True
    return isinstance(dbname, str) and dbname.endswith("_test")


def _refuse_connection(dbname: str | None, host: object, port: object) -> None:
    """Fail before a driver can attempt a potentially production connection."""
    raise RuntimeError(
        "#1335 DATABASE CONNECTION REFUSED\n"
        f"Refused database={dbname!r} host={host!r} port={port!r}.\n"
        "Tests may only connect to database names ending in *_test. Point tests at "
        "a database named *_test (e.g. RALPH_TEST_PG=docker for the ephemeral "
        "fixture) or set RALPH_TEST_DB=1 if you have provably ephemeral infrastructure."
    )


def _enforce_target(dbname: str | None, host: object, port: object) -> None:
    # Unknown or unparsable targets are unsafe: fail closed rather than guessing.
    if not _db_target_allowed(dbname):
        _refuse_connection(dbname, host, port)


def _parse_psycopg_dsn(dsn: object, extensions: Any) -> dict[str, str]:
    """Parse a libpq DSN without allowing a malformed DSN to bypass the guard."""
    if not isinstance(dsn, str):
        return {}
    try:
        parsed = extensions.parse_dsn(dsn)
    except Exception:  # A malformed DSN must be refused by the caller.
        return {}
    return {str(key): str(value) for key, value in parsed.items()}


def _sqlalchemy_do_connect(
    dialect: Any, connection_record: Any, cargs: Any, cparams: dict[str, Any]
) -> None:
    """Block PostgreSQL SQLAlchemy Engine connects before the DBAPI sees them."""
    del connection_record
    # Scope to postgres dialects only: the class-level listener fires for EVERY
    # engine, and tests legitimately use sqlite (e.g. test_archetype_verify_dbpath).
    if not str(getattr(dialect, "name", "") or "").startswith("postgres"):
        return
    params = cparams if isinstance(cparams, dict) else {}
    dbname = params.get("dbname") or params.get("database")
    parsed: dict[str, str] = {}
    if dbname is None:
        arguments = cargs if isinstance(cargs, (list, tuple)) else (cargs,)
        for argument in arguments:
            parsed = _parse_psycopg_dsn(argument, _PSYCOPG_EXTENSIONS)
            if parsed:
                dbname = parsed.get("dbname", parsed.get("database"))
                break
    host = params.get("host", parsed.get("host", "<unknown>"))
    port = params.get("port", parsed.get("port", "<unknown>"))
    _enforce_target(dbname if isinstance(dbname, str) else None, host, port)


def _asyncpg_dsn_values(dsn: object) -> dict[str, str]:
    """Extract asyncpg URL fields; an unparseable/ambiguous URL remains unsafe."""
    if not isinstance(dsn, str):
        return {}
    try:
        parsed = urlparse(dsn)
    except ValueError:
        return {}
    if not parsed.scheme:
        return {}
    query = parse_qs(parsed.query)
    database = parsed.path.lstrip("/") or next(
        iter(query.get("database", query.get("dbname", []))), ""
    )
    values = {"database": database} if database else {}
    if parsed.hostname:
        values["host"] = parsed.hostname
    if parsed.port is not None:
        values["port"] = str(parsed.port)
    return values


def _install_connection_guards() -> None:
    """Install guards at conftest import, before any test modules can import src."""
    # These are the only non-stdlib imports needed by the mandatory guards.
    import psycopg2
    from psycopg2 import extensions
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    global _PSYCOPG_EXTENSIONS
    _PSYCOPG_EXTENSIONS = extensions
    event.listen(Engine, "do_connect", _sqlalchemy_do_connect)

    original_psycopg2_connect = getattr(
        psycopg2.connect, "__ralph_1335_original__", psycopg2.connect
    )

    @functools.wraps(original_psycopg2_connect)
    def guarded_psycopg2_connect(*args: Any, **kwargs: Any) -> Any:
        parsed = _parse_psycopg_dsn(args[0], extensions) if args else {}
        dbname = kwargs.get("dbname") or kwargs.get("database")
        if dbname is None:
            dbname = parsed.get("dbname", parsed.get("database"))
        host = kwargs.get("host", parsed.get("host", "<unknown>"))
        port = kwargs.get("port", parsed.get("port", "<unknown>"))
        _enforce_target(dbname if isinstance(dbname, str) else None, host, port)
        return original_psycopg2_connect(*args, **kwargs)

    guarded_psycopg2_connect.__ralph_1335_original__ = original_psycopg2_connect
    psycopg2.connect = guarded_psycopg2_connect

    try:
        import asyncpg
    except ImportError:
        return

    original_asyncpg_connect = getattr(
        asyncpg.connect, "__ralph_1335_original__", asyncpg.connect
    )

    @functools.wraps(original_asyncpg_connect)
    async def guarded_asyncpg_connect(*args: Any, **kwargs: Any) -> Any:
        parsed = _asyncpg_dsn_values(args[0] if args else kwargs.get("dsn"))
        dbname = kwargs.get("database")
        if dbname is None:
            dbname = parsed.get("database")
        host = kwargs.get("host", parsed.get("host", "<unknown>"))
        port = kwargs.get("port", parsed.get("port", "<unknown>"))
        _enforce_target(dbname if isinstance(dbname, str) else None, host, port)
        return await original_asyncpg_connect(*args, **kwargs)

    guarded_asyncpg_connect.__ralph_1335_original__ = original_asyncpg_connect
    asyncpg.connect = guarded_asyncpg_connect
    # Depth: asyncpg.create_pool/Pool binds asyncpg.connection.connect directly,
    # bypassing the package-level name — patch the module-level ref too.
    asyncpg.connection.connect = guarded_asyncpg_connect


def _run_docker(
    arguments: list[str], *, stdin: Any = None, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    """Run Docker without a shell; every invocation captures diagnostics for errors."""
    return subprocess.run(
        ["docker", *arguments],
        capture_output=True,
        text=True,
        stdin=stdin,
        timeout=timeout,
    )


def _docker_error(action: str, result: subprocess.CompletedProcess[str]) -> RuntimeError:
    details = (result.stderr or result.stdout).strip()
    return RuntimeError(f"#1335 ephemeral docker PostgreSQL {action} failed: {details}")


def _cleanup_docker_container() -> None:
    if _DOCKER_CONTAINER is None:
        return
    try:
        _run_docker(["rm", "-f", _DOCKER_CONTAINER], timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        pass


def _load_sql(container: str, sql_path: Path) -> None:
    with sql_path.open("r", encoding="utf-8") as sql_file:
        result = _run_docker(
            [
                "exec",
                "-i",
                container,
                "psql",
                "-U",
                "ralph",
                "-d",
                "ralph_test",
                "-v",
                "ON_ERROR_STOP=0",
                "-q",
                "-f",
                "-",
            ],
            stdin=sql_file,
            timeout=90.0,
        )
    if result.returncode != 0:
        raise _docker_error(f"SQL load from {sql_path}", result)


def _provision_docker_postgres() -> None:
    """Create, populate, and export the opt-in random-port PostgreSQL test fixture."""
    global _DOCKER_CONTAINER
    if shutil.which("docker") is None:
        raise RuntimeError("#1335 RALPH_TEST_PG=docker requires the docker CLI; no fallback exists.")

    # uuid suffix: pid-based names collide across rapid successive runs (pid reuse
    # + a --rm removal still in flight from the prior interpreter's atexit).
    container = f"ralph-test-pg-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    _DOCKER_CONTAINER = container
    atexit.register(_cleanup_docker_container)
    result = _run_docker(
        [
            "run",
            "-d",
            "--rm",
            "-e",
            "POSTGRES_USER=ralph",
            "-e",
            "POSTGRES_PASSWORD=ralph",
            "-e",
            "POSTGRES_DB=ralph_test",
            "-p",
            "127.0.0.1:0:5432",
            "--name",
            container,
            "postgres:17-alpine",
        ],
        timeout=110.0,
    )
    if result.returncode != 0:
        raise _docker_error("container startup", result)

    result = _run_docker(["port", container, "5432/tcp"])
    if result.returncode != 0:
        raise _docker_error("port discovery", result)
    mapping = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    try:
        host, port = mapping.rsplit(":", 1)
        if host != "127.0.0.1" or not port.isdigit() or port == "5432":
            raise ValueError(mapping)
    except ValueError as error:
        raise RuntimeError(f"#1335 unsafe docker port mapping: {mapping!r}") from error

    deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        result = _run_docker(
            ["exec", container, "pg_isready", "-U", "ralph", "-d", "ralph_test"],
            timeout=10.0,
        )
        if result.returncode == 0:
            break
        time.sleep(1.0)
    else:
        raise RuntimeError("#1335 ephemeral docker PostgreSQL did not become ready within 90 seconds.")

    # postgres:alpine may restart once during initialization; ensure SQL is usable too.
    for _ in range(10):
        result = _run_docker(
            ["exec", container, "psql", "-U", "ralph", "-d", "ralph_test", "-c", "SELECT 1"],
            timeout=10.0,
        )
        if result.returncode == 0:
            break
        time.sleep(1.0)
    else:
        raise _docker_error("post-readiness SQL check", result)

    fixtures = Path(__file__).parent / "fixtures"
    schema_path = fixtures / "schema.sql"
    if not schema_path.is_file():
        raise RuntimeError(f"#1335 required schema fixture is missing: {schema_path}")
    _load_sql(container, schema_path)
    result = _run_docker(
        [
            "exec",
            container,
            "psql",
            "-U",
            "ralph",
            "-d",
            "ralph_test",
            "-tAc",
            "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'",
        ]
    )
    if result.returncode != 0:
        raise _docker_error("schema table-count check", result)
    try:
        table_count = int(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError(f"#1335 invalid schema table-count response: {result.stdout!r}") from error
    if table_count <= 50:
        raise RuntimeError(
            f"#1335 schema load produced only {table_count} public tables; refusing unsafe fixture."
        )

    seed_path = fixtures / "seed.sql"
    if seed_path.is_file():
        _load_sql(container, seed_path)

    os.environ.update(
        {
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": port,
            "POSTGRES_DB": "ralph_test",
            "POSTGRES_USER": "ralph",
            "POSTGRES_PASSWORD": "ralph",
        }
    )


# Initialized at import time because application engine construction is also import-time.
_PSYCOPG_EXTENSIONS: Any
_install_connection_guards()
if os.environ.get("RALPH_TEST_PG") == "docker":
    _provision_docker_postgres()


@pytest.fixture(autouse=True)
def _keep_buzz_alert_sink_inert(monkeypatch):
    """Keep the Buzz alert sink from publishing to #ralph-alerts (issue #1549).

    ``notify()`` invokes ``scripts/buzz_alert.sh`` as a real subprocess, so a test
    that reaches the chokepoint publishes a real message to the live channel on
    any box with a provisioned config — which is how this suite put 38 fixture-date
    alerts (dated 2026-05-19 / 2026-07-08) into the human-read channel from
    ralph-discovery in one 96h window. ``scripts/__tests__/conftest.py`` carries the
    same fixture; the sink itself also refuses to publish under
    ``PYTEST_CURRENT_TEST``, which is the guard that closes the class for any test
    directory that forgets this one.

    /dev/null is a character device, so the sink's ``[ -f "$ENV_FILE" ]`` guard
    fails and it returns before reading stdin.
    """
    monkeypatch.setenv("RALPH_BUZZ_ALERT_ENV", "/dev/null")


def pytest_report_header() -> str:
    """Show the protected target without exposing credentials."""
    host = os.environ.get("POSTGRES_HOST", _DEFAULT_HOST)
    port = os.environ.get("POSTGRES_PORT", _DEFAULT_PORT)
    dbname = os.environ.get("POSTGRES_DB", _DEFAULT_DB)
    if os.environ.get("RALPH_TEST_PG") == "docker":
        return (
            "ralph #1335 DB guard: ACTIVE (allowlist: *_test) — target postgres "
            f"db={dbname!r} host={host} port={port} [ephemeral docker]"
        )
    if _db_target_allowed(dbname):
        return (
            "ralph #1335 DB guard: ACTIVE (allowlist: *_test) — target postgres "
            f"db={dbname!r} host={host} port={port} [external test db]"
        )
    return (
        "ralph #1335 DB guard: ACTIVE (allowlist: *_test) — target UNPROVISIONED "
        f"(defaults {host}:{port}/{dbname} — connections will be REFUSED)"
    )
