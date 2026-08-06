#!/usr/bin/env python3
"""Regression tests for the #1483 seat-lookup defect in the #1474 re-score batch.

Why this file exists SEPARATELY from ``test_edge_validate_rescore.py``: that suite stubs
``sqlalchemy.text`` with ``lambda sql: sql`` and feeds ``_load_rescore_associated_seats``'s
output in by hand as a literal dict. It therefore never executed the seat query at all, and
could not have executed it meaningfully even if it tried — a stub cannot type-check SQL.
That is precisely how a query that fails on EVERY row against the real schema shipped green.

The defect: ``winner_id`` is ``uuid`` in both ``live_strategies`` and ``forward_test_bench``,
psycopg2 binds a Python ``list[str]`` as a concretely-typed ``text[]``, and
``uuid = ANY(text[])`` raises ``operator does not exist: uuid = text``. The function's
fail-soft ``except`` swallowed it and returned ``{}``, so the #1474 dry-run reported
``seat downgrade warnings: 0`` — the guardrail reading as "all clear" while blind.

So the load-bearing test here (``test_seat_lookup_survives_real_uuid_columns``) runs the real
function against a real uuid-typed PostgreSQL. It is skipped when docker is unavailable; the
offline tests below cover the input-shape and fail-loud contracts unconditionally.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edge_validate  # noqa: E402


# ---------------------------------------------------------------------------
# Real-postgres regression (the test that would have caught #1483)
# ---------------------------------------------------------------------------

CONTAINER = "ralph-1483-seat-lookup-test"

SEAT_SCHEMA = """
CREATE TABLE live_strategies (
    id serial PRIMARY KEY,
    winner_id uuid NOT NULL,
    role character varying(20) DEFAULT 'live' NOT NULL
);
CREATE TABLE forward_test_bench (
    id serial PRIMARY KEY,
    winner_id uuid NOT NULL,
    status character varying(20) DEFAULT 'testing' NOT NULL
);
"""


def _docker(*args, timeout=120.0):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


@pytest.fixture(scope="module")
def uuid_seat_db():
    """An ephemeral postgres whose seat tables carry the PRODUCTION uuid column type.

    Safety (#1335 rules): random host port (never 5432), throwaway database, container
    removed on teardown. Nothing here can reach a shared or production host.
    """
    if shutil.which("docker") is None:
        pytest.skip("#1483 real-schema regression needs docker")
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("psycopg2")
    import sqlalchemy as sa

    _docker("rm", "-f", CONTAINER)
    started = _docker(
        "run", "-d", "--name", CONTAINER,
        "-e", "POSTGRES_USER=ralph", "-e", "POSTGRES_PASSWORD=ralph",
        "-e", "POSTGRES_DB=ralph_test",
        "-p", "127.0.0.1:0:5432", "postgres:17-alpine",
    )
    if started.returncode != 0:
        pytest.skip(f"#1483 could not start docker postgres: {started.stderr.strip()[:200]}")

    try:
        mapping = _docker("port", CONTAINER, "5432/tcp").stdout.strip().splitlines()
        host, _, port = mapping[0].rpartition(":") if mapping else ("", "", "")
        # Refuse the production port outright rather than trusting the mapping.
        assert host == "127.0.0.1" and port.isdigit() and port != "5432", f"unsafe mapping {mapping!r}"

        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            if _docker("exec", CONTAINER, "pg_isready", "-U", "ralph", "-d", "ralph_test",
                       timeout=15.0).returncode == 0:
                break
            time.sleep(1.0)
        else:
            pytest.skip("#1483 docker postgres never became ready")

        engine = sa.create_engine(
            f"postgresql+psycopg2://ralph:ralph@127.0.0.1:{port}/ralph_test")
        for _ in range(10):
            try:
                with engine.connect() as conn:
                    conn.execute(sa.text("SELECT 1"))
                break
            except Exception:
                time.sleep(1.0)
        else:
            pytest.skip("#1483 docker postgres never accepted SQL")

        with engine.begin() as conn:
            # DB-safety: prove the target before any DDL.
            db_name, db_port = conn.execute(
                sa.text("SELECT current_database(), inet_server_port()")).fetchone()
            assert db_name == "ralph_test", f"refusing DDL against {db_name!r}"
            assert int(db_port) == 5432 and port != "5432"  # in-container port; host port is random
            for statement in filter(None, (s.strip() for s in SEAT_SCHEMA.split(";"))):
                conn.execute(sa.text(statement))
        yield engine
        engine.dispose()
    finally:
        _docker("rm", "-f", CONTAINER)


def test_seat_lookup_survives_real_uuid_columns(uuid_seat_db):
    """The whole bug in one assertion: str ids against uuid columns must return seats.

    Pre-fix (`WHERE winner_id = ANY(:wids)`) this raises `uuid = text` inside the function's
    fail-soft except, making it return an empty mapping — a green-looking zero.
    """
    import sqlalchemy as sa

    seated = uuid.uuid4()
    unseated = uuid.uuid4()
    with uuid_seat_db.begin() as conn:
        conn.execute(sa.text("INSERT INTO live_strategies (winner_id, role) VALUES (:w, 'live')"),
                     {"w": str(seated)})
        conn.execute(sa.text("INSERT INTO forward_test_bench (winner_id, status) "
                             "VALUES (:w, 'testing')"), {"w": str(seated)})

    with uuid_seat_db.connect() as conn:
        seats = edge_validate._load_rescore_associated_seats(conn, [str(seated), str(unseated)])

    assert seats is not None, "lookup FAILED — a failure must never be reported as no-seats"
    assert list(seats) == [str(seated)], "unseated winner must not appear"
    assert [(s["kind"], s["label"]) for s in seats[str(seated)]] == [
        ("bench", "testing"), ("live", "live"),
    ]


def test_seat_lookup_accepts_uuid_objects_and_non_uuid_strings(uuid_seat_db):
    """The two input shapes that break the naive one-line fixes, measured not assumed.

    ``ANY(CAST(:wids AS uuid[]))`` — the obvious alternative — raises
    ``invalid input syntax for type uuid`` on the non-uuid element below, converting an
    input surprise back into the silent zero this guardrail exists to prevent. And a bare
    ``winner_id::text = ANY(:wids)`` without the Python-side ``str()`` normalization raises
    the mirror error ``text = uuid`` on the UUID-object input. Only both halves together pass.
    """
    import sqlalchemy as sa

    seated = uuid.uuid4()
    with uuid_seat_db.begin() as conn:
        conn.execute(sa.text("INSERT INTO live_strategies (winner_id, role) VALUES (:w, 'bench')"),
                     {"w": str(seated)})

    with uuid_seat_db.connect() as conn:
        by_object = edge_validate._load_rescore_associated_seats(conn, [seated])
        mixed = edge_validate._load_rescore_associated_seats(
            conn, [str(seated), "winner-1", "not-a-uuid"])

    assert by_object is not None and str(seated) in by_object
    assert mixed is not None and str(seated) in mixed, "a non-uuid id must match nothing, not raise"


# ---------------------------------------------------------------------------
# Offline contracts (run everywhere, no docker)
# ---------------------------------------------------------------------------

class _ExplodingDb:
    def execute(self, *_args, **_kwargs):
        raise RuntimeError("operator does not exist: uuid = text")


class _RecordingDb:
    def __init__(self):
        self.params = None

    def execute(self, sql, params=None):
        self.params = dict(params or {})
        return self

    def fetchall(self):
        return []


def test_failed_lookup_returns_none_so_zero_can_never_mean_blind(capsys):
    seats = edge_validate._load_rescore_associated_seats(_ExplodingDb(), ["w-1"])
    assert seats is None, "a failed probe must be distinguishable from an empty result"
    assert "could not load associated seats" in capsys.readouterr().out


def test_empty_input_returns_empty_mapping_not_a_failure():
    assert edge_validate._load_rescore_associated_seats(_ExplodingDb(), []) == {}


def test_generator_input_does_not_defeat_the_emptiness_guard():
    """The production call site passes a comprehension; a generator must still be safe.

    A generator object is unconditionally truthy, so the pre-#1483 ``if not winner_ids``
    guard was dead code for the exact shape the caller used.
    """
    empty = (w for w in [])
    assert edge_validate._load_rescore_associated_seats(_ExplodingDb(), empty) == {}


def test_bound_ids_are_normalized_to_strings():
    db = _RecordingDb()
    wid = uuid.uuid4()
    edge_validate._load_rescore_associated_seats(db, iter([wid, "w-2"]))
    assert db.params == {"wids": [str(wid), "w-2"]}


def _report(**kwargs):
    return edge_validate.rescore_distribution_report(
        [{"id": "w1", "strategy_type_id": "trend", "instrument_id": "ES.v.0"}],
        [{"winner_id": "w1", "edge_status": "edge_rejected"}],
        [], batch_tag="june-2026", date_from="2026-06-01", date_to="2026-07-01",
        gate_version="edge_validate/2.1", fill_model="pessimistic+conservative_tp",
        dry_run=True, **kwargs,
    )


def test_report_says_unknown_when_the_seat_lookup_failed():
    blind = _report(seat_lookup_failed=True)
    assert "seat downgrade warnings: UNKNOWN" in blind
    assert "guardrail BLIND" in blind
    assert "DO NOT APPLY" in blind
    assert "seat downgrade warnings: 0" not in blind, "a blind probe must never render as 0"
    assert "ZERO SEAT MUTATIONS" in blind, "the no-mutation guarantee still holds when blind"
    assert all(line.startswith(edge_validate.RESCORE_REPORT_MARKER)
               for line in blind.splitlines() if line.strip())


def test_report_is_unchanged_on_the_healthy_path():
    healthy = _report()
    assert "seat downgrade warnings: 0; ZERO SEAT MUTATIONS (DRY-RUN)" in healthy
    assert "UNKNOWN" not in healthy
    assert healthy == _report(seat_lookup_failed=False)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
