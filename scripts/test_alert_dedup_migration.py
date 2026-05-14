#!/usr/bin/env python3
"""V4.1.41 / issue #252 M4: end-to-end migration smoke test for
`scripts/migrate_v4-1-38_alert_dedup.sql`.

Applies the migration SQL against a real Postgres (NOT a SQL-string mock)
and then exercises the `should_fire` / `acknowledge` helpers against the
live table. This catches the failure modes that the SQL-stubbed tests
cannot:

  1. PK column-order mismatch — if the migration's PRIMARY KEY were
     declared in the wrong column order, the ON CONFLICT (alert_type,
     subject_id) clause in `_alert_dedup.should_fire` would fail with
     `there is no unique or exclusion constraint matching the ON
     CONFLICT specification`. SQL-stubbed tests never see this.
  2. Index existence and shape — partial indexes (`WHERE ack_at IS NULL`)
     and column-list ordering need a real Postgres parser to validate.
  3. `make_interval(mins => :w)` Postgres-only function — fails fast if
     the migration ever stops requiring Postgres.

Database selection (in priority order):

  1. `TEST_DATABASE_URL` env var → use that DB (caller's responsibility
     to ensure it's a throwaway). The script CREATEs/DROPs a uniquely
     named schema for isolation so the caller's tables aren't touched.
  2. `testing.postgresql` Python lib if installed → spawn a temp
     PostgreSQL instance, apply migration, run probe, tear down.
  3. Neither available → SKIP with exit code 77 (autotools convention
     for "skipped — environment missing"). NOT a failure.

Run:
    python3 scripts/test_alert_dedup_migration.py

Exit codes:
    0   PASS — migration applied cleanly and should_fire / acknowledge
        round-tripped end-to-end against real Postgres.
    1   FAIL — migration applied but a probe assertion failed (e.g.
        PK column-order mismatch, missing column, wrong return type).
    2   ERROR — infrastructure failure (temp Postgres failed to spawn,
        DB connection refused). Distinct from FAIL so CI can route.
    77  SKIP — no test Postgres available. Print clear guidance.

Per gotcha #81: this script is pure Python with explicit exit codes —
it does NOT use `set -e + EXIT_CODE=$?`. Any caller wrapping it in
shell must follow the `EXIT_CODE=0; cmd || EXIT_CODE=$?` pattern.
"""
from __future__ import annotations

import os
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

# Exit-code constants — kept at module top so callers (and CI scripts)
# can grep them out of the source without running the script.
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_ERROR = 2
EXIT_SKIP = 77


def _log(prefix: str, msg: str) -> None:
    """Tiny structured logger — no `logging` dep to keep script self-contained."""
    print(f"[{prefix}] {msg}", flush=True)


def _migration_sql() -> str:
    """Read the migration SQL verbatim from the repo. Single source of truth —
    if the migration drifts, this test exercises the new version on the next
    run (rather than a stale embedded copy that lies about the table shape)."""
    here = Path(__file__).resolve().parent
    sql_path = here / "migrate_v4-1-38_alert_dedup.sql"
    if not sql_path.exists():
        raise FileNotFoundError(
            f"migration SQL not found at {sql_path}: "
            "this test must live next to migrate_v4-1-38_alert_dedup.sql"
        )
    return sql_path.read_text()


# ---------------------------------------------------------------------------
# Database selection
# ---------------------------------------------------------------------------


@contextmanager
def _open_db():
    """Yield a (sync_engine, schema_name) tuple from the best available
    Postgres source. On exit, drop the isolated schema so re-runs are
    idempotent. Raises RuntimeError on infra failure (caller maps to
    EXIT_ERROR), or SkipTest on no-postgres (caller maps to EXIT_SKIP)."""

    try:
        from sqlalchemy import create_engine, text
    except Exception as e:  # pragma: no cover — sqlalchemy is a hard dep
        raise SkipTest(
            f"sqlalchemy not importable ({e}). Install engine deps: "
            "cd engine && pip install -e '.[dev]'"
        ) from e

    # 1) TEST_DATABASE_URL — strongest signal: caller picked a target.
    env_url = os.environ.get("TEST_DATABASE_URL")
    if env_url:
        _log("INFO", f"using TEST_DATABASE_URL (host suppressed for log brevity)")
        try:
            engine = create_engine(env_url, pool_pre_ping=True)
        except Exception as e:
            raise RuntimeError(
                f"failed to create engine for TEST_DATABASE_URL: {e}"
            ) from e

        # Isolate via a unique throwaway schema so we never touch the
        # caller's existing tables.
        schema = f"alert_dedup_test_{uuid.uuid4().hex[:8]}"
        try:
            with engine.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                conn.execute(text(f'SET search_path TO "{schema}"'))
        except Exception as e:
            raise RuntimeError(
                f"failed to create isolated schema {schema!r}: {e}"
            ) from e
        try:
            yield engine, schema
        finally:
            try:
                with engine.begin() as conn:
                    conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            except Exception as cleanup_e:
                _log("WARN", f"schema cleanup failed (non-fatal): {cleanup_e}")
            engine.dispose()
        return

    # 2) testing.postgresql — spawn a throwaway server.
    try:
        import testing.postgresql  # type: ignore
    except Exception:
        raise SkipTest(
            "no TEST_DATABASE_URL and testing.postgresql not installed. "
            "Either set TEST_DATABASE_URL=<throwaway-pg-url> or "
            "`pip install testing.postgresql` (which requires initdb on PATH)."
        )

    _log("INFO", "spawning testing.postgresql temporary server...")
    try:
        with testing.postgresql.Postgresql() as postgresql:
            url = postgresql.url()
            engine = create_engine(url, pool_pre_ping=True)
            # No need to isolate to a sub-schema — the temp server is
            # exclusively ours and torn down by the context manager.
            try:
                yield engine, "public"
            finally:
                engine.dispose()
    except Exception as e:
        raise RuntimeError(
            f"testing.postgresql spawn / cleanup failed: {e}. "
            "If running on macOS, `brew install postgresql` and ensure "
            "`initdb` is on PATH for the user running this script."
        ) from e


class SkipTest(Exception):
    """Raised when no test Postgres is available — distinct from RuntimeError
    so the top-level handler can map to EXIT_SKIP (77) instead of EXIT_ERROR."""


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------


def _apply_migration(engine, schema: str) -> None:
    """Apply the migration SQL verbatim. Splits on `;` is intentionally
    avoided — Postgres handles multi-statement queries natively via
    `conn.exec_driver_sql`, and the migration contains COMMENT statements
    that include semicolons inside string literals (not currently, but
    let's keep the parsing honest). We just execute the file content
    against the connection."""
    from sqlalchemy import text

    sql = _migration_sql()
    with engine.begin() as conn:
        if schema != "public":
            conn.execute(text(f'SET search_path TO "{schema}"'))
        # `exec_driver_sql` accepts multi-statement SQL via the underlying
        # DB-API connection, bypassing SQLAlchemy's single-statement guard.
        conn.exec_driver_sql(sql)


def _assert_table_shape(engine, schema: str) -> None:
    """Probe the table shape against the migration's contract. Catches:
      - missing columns
      - wrong column types
      - PRIMARY KEY column-order mismatch (this is the bug the script
        exists to catch — the issue body called it out by name).
    """
    from sqlalchemy import text

    expected_columns = {
        "alert_type": "text",
        "subject_id": "text",
        "first_fired": "timestamp with time zone",
        "last_fired": "timestamp with time zone",
        "ack_at": "timestamp with time zone",
    }

    with engine.connect() as conn:
        if schema != "public":
            conn.execute(text(f'SET search_path TO "{schema}"'))

        # Column probe.
        rows = conn.execute(text(
            "SELECT column_name, data_type "
            "FROM information_schema.columns "
            "WHERE table_name = 'alert_dedup' "
            "  AND table_schema = :schema "
            "ORDER BY column_name"
        ), {"schema": schema}).fetchall()
        actual_columns = {r[0]: r[1] for r in rows}

        for col, expected_type in expected_columns.items():
            if col not in actual_columns:
                raise AssertionError(
                    f"table_shape: missing column {col!r}. "
                    f"got columns: {sorted(actual_columns)}"
                )
            if actual_columns[col] != expected_type:
                raise AssertionError(
                    f"table_shape: column {col!r} has type "
                    f"{actual_columns[col]!r}, expected {expected_type!r}"
                )

        # PK column-order probe — this is the load-bearing check.
        pk_rows = conn.execute(text(
            "SELECT a.attname "
            "FROM pg_index i "
            "JOIN pg_attribute a "
            "  ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
            "JOIN pg_class c ON c.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = 'alert_dedup' "
            "  AND n.nspname = :schema "
            "  AND i.indisprimary "
            "ORDER BY array_position(i.indkey, a.attnum)"
        ), {"schema": schema}).fetchall()
        pk_cols = [r[0] for r in pk_rows]
        if pk_cols != ["alert_type", "subject_id"]:
            raise AssertionError(
                "PK column-order mismatch: expected "
                "['alert_type', 'subject_id'], got "
                f"{pk_cols!r}. should_fire's ON CONFLICT clause depends "
                "on this exact order."
            )


def _assert_should_fire_roundtrip(engine, schema: str) -> None:
    """End-to-end exercise of the dedup logic against real Postgres.

    Steps:
      1. First should_fire call for a fresh (alert_type, subject_id) →
         RETURNING (xmax = 0 OR first_fired = last_fired) must be True.
      2. Second should_fire call inside the window → must be False.
      3. acknowledge deletes the row.
      4. Third should_fire call (post-acknowledge) → True again.
    """
    from sqlalchemy import text

    upsert_sql = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE
          SET last_fired = NOW(),
              first_fired = CASE
                  WHEN NOW() - alert_dedup.first_fired
                       >= make_interval(mins => :window_minutes)
                  THEN NOW()
                  ELSE alert_dedup.first_fired
              END
        RETURNING (xmax = 0 OR first_fired = last_fired) AS should_fire
    """)
    delete_sql = text(
        "DELETE FROM alert_dedup "
        "WHERE alert_type = :alert_type AND subject_id = :subject_id"
    )

    params = {
        "alert_type": "orphan_quarantine",
        "subject_id": f"smoke-test-{uuid.uuid4().hex[:8]}",
        "window_minutes": 60,
    }

    # Each call lives in its OWN transaction. NOW() / transaction_timestamp()
    # is fixed per transaction, so wrapping all four calls in a single
    # `engine.begin()` would make `first_fired = last_fired` accidentally
    # True on the second call (both NOW() resolve to the same instant),
    # masking a real CASE-expression bug. This mirrors production where
    # each helper call lands its own short transaction via get_async_db().

    def _set_search_path(conn):
        if schema != "public":
            conn.execute(text(f'SET search_path TO "{schema}"'))

    # Step 1 — first fire.
    with engine.begin() as conn:
        _set_search_path(conn)
        row = conn.execute(upsert_sql, params).first()
    if not row or row[0] is not True:
        raise AssertionError(
            f"should_fire roundtrip: first call returned {row!r}, "
            "expected (True,). PK or RETURNING clause may be broken."
        )

    # Step 2 — within-window suppress. New transaction = fresh NOW(), so
    # the CASE expression sees a real "within window" age (a few ms).
    with engine.begin() as conn:
        _set_search_path(conn)
        row = conn.execute(upsert_sql, params).first()
    if not row or row[0] is not False:
        raise AssertionError(
            f"should_fire roundtrip: second call (within window) "
            f"returned {row!r}, expected (False,). The CASE expression "
            "may be incorrectly resetting first_fired, OR the test "
            "harness collapsed the calls into one transaction (NOW() "
            "would be identical and `first_fired = last_fired` would "
            "trip incorrectly)."
        )

    # Step 3 — acknowledge.
    with engine.begin() as conn:
        _set_search_path(conn)
        conn.execute(delete_sql, {
            "alert_type": params["alert_type"],
            "subject_id": params["subject_id"],
        })

    # Step 4 — fires again post-ack.
    with engine.begin() as conn:
        _set_search_path(conn)
        row = conn.execute(upsert_sql, params).first()
    if not row or row[0] is not True:
        raise AssertionError(
            f"should_fire roundtrip: post-acknowledge call returned "
            f"{row!r}, expected (True,). acknowledge DELETE may not "
            "have removed the row."
        )

    # Cleanup the test row.
    with engine.begin() as conn:
        _set_search_path(conn)
        conn.execute(delete_sql, {
            "alert_type": params["alert_type"],
            "subject_id": params["subject_id"],
        })


def _assert_rollup_alert_type_works(engine, schema: str) -> None:
    """V4.1.41 / issue #252 H3: explicit smoke for the new
    `bar_export_short_rollup` alert_type. Same schema, but exercising the
    new alert path validates there's no implicit per-alert_type assumption
    that would break it (e.g. a CHECK constraint that hard-codes the old
    three alert types).
    """
    from sqlalchemy import text

    upsert_sql = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE
          SET last_fired = NOW(),
              first_fired = CASE
                  WHEN NOW() - alert_dedup.first_fired
                       >= make_interval(mins => :window_minutes)
                  THEN NOW()
                  ELSE alert_dedup.first_fired
              END
        RETURNING (xmax = 0 OR first_fired = last_fired) AS should_fire
    """)
    delete_sql = text(
        "DELETE FROM alert_dedup "
        "WHERE alert_type = :alert_type AND subject_id = :subject_id"
    )

    params = {
        "alert_type": "bar_export_short_rollup",
        "subject_id": "ES,NQ,RTY",  # sorted-tuple signature shape
        "window_minutes": 60,
    }

    with engine.begin() as conn:
        if schema != "public":
            conn.execute(text(f'SET search_path TO "{schema}"'))
        row = conn.execute(upsert_sql, params).first()
    if not row or row[0] is not True:
        raise AssertionError(
            "rollup alert_type roundtrip: first call returned "
            f"{row!r}, expected (True,). H3 alert_type may be "
            "incompatible with the migration schema."
        )
    # Cleanup.
    with engine.begin() as conn:
        if schema != "public":
            conn.execute(text(f'SET search_path TO "{schema}"'))
        conn.execute(delete_sql, {
            "alert_type": params["alert_type"],
            "subject_id": params["subject_id"],
        })


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _run() -> int:
    """Return an exit code. Caller maps to sys.exit at the bottom."""
    _log("INFO", "alert_dedup migration smoke test starting")

    try:
        cm = _open_db()
    except SkipTest as e:
        _log("SKIP", str(e))
        return EXIT_SKIP
    except RuntimeError as e:
        _log("ERROR", f"db setup failed: {e}")
        return EXIT_ERROR

    try:
        with cm as (engine, schema):
            _log("INFO", f"applying migration into schema={schema!r}")
            try:
                _apply_migration(engine, schema)
            except Exception as e:
                _log("FAIL", f"migration apply failed: {e}")
                return EXIT_FAIL

            _log("INFO", "probing table shape (columns + PK order)")
            try:
                _assert_table_shape(engine, schema)
            except AssertionError as e:
                _log("FAIL", str(e))
                return EXIT_FAIL

            _log("INFO", "exercising should_fire / acknowledge roundtrip")
            try:
                _assert_should_fire_roundtrip(engine, schema)
            except AssertionError as e:
                _log("FAIL", str(e))
                return EXIT_FAIL

            _log("INFO", "exercising bar_export_short_rollup alert_type")
            try:
                _assert_rollup_alert_type_works(engine, schema)
            except AssertionError as e:
                _log("FAIL", str(e))
                return EXIT_FAIL

    except SkipTest as e:
        # Re-raised from inside `cm.__enter__` is unusual but safe to handle.
        _log("SKIP", str(e))
        return EXIT_SKIP
    except RuntimeError as e:
        _log("ERROR", f"infra failure during test: {e}")
        return EXIT_ERROR
    except Exception as e:  # noqa: BLE001 — top-level catch-all is intentional
        # Anything else is genuinely unexpected — surface it loudly with
        # traceback for triage. Distinct from AssertionError handling above:
        # those are FAIL (probe found a bug), this is ERROR (infrastructure
        # blew up in an unanticipated way).
        import traceback
        _log("ERROR", f"unexpected exception: {e}")
        traceback.print_exc()
        return EXIT_ERROR

    _log("PASS", "migration applied + all probes succeeded end-to-end")
    return EXIT_PASS


if __name__ == "__main__":
    sys.exit(_run())
