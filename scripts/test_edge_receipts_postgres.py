#!/usr/bin/env python3
"""Disposable PostgreSQL contract test for #1936 edge-verdict receipts.

Run with ``pytest scripts/test_edge_receipts_postgres.py`` after the #1936
migration/code is present.  The test intentionally fails when Docker, the
migration, or the expected persistence interface is unavailable; it never
falls back to a fake database and never reads a production connection.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import time
import uuid

import psycopg2
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


ROOT = pathlib.Path(os.environ.get("RALPH_1936_TARGET_ROOT", pathlib.Path(__file__).parents[1]))
MIGRATION = ROOT / "engine/migrations/v5.2.12_edge_verdict_receipts.sql"


def _load_edge_validate():
    path = ROOT / "scripts/edge_validate.py"
    if not path.is_file():
        raise AssertionError(f"edge_validate.py missing at {path}")
    spec = importlib.util.spec_from_file_location("edge_validate_1936_target", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wait_connect(port: int):
    deadline = time.monotonic() + 45
    last = None
    while time.monotonic() < deadline:
        try:
            return psycopg2.connect(host="127.0.0.1", port=port, user="postgres", password="postgres", dbname="postgres")
        except Exception as exc:  # Docker/Postgres startup is asynchronous.
            last = exc
            time.sleep(0.5)
    raise AssertionError(f"disposable PostgreSQL did not become ready: {last}")


@pytest.fixture
def pg():
    name = f"ralph-1936-receipts-{uuid.uuid4().hex[:12]}"
    try:
        cid = subprocess.check_output([
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", "POSTGRES_PASSWORD=postgres", "-p", "127.0.0.1::5432", "postgres:16-alpine",
        ], text=True, stderr=subprocess.STDOUT).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.fail(f"cannot start disposable PostgreSQL (no skip permitted): {exc}")
    try:
        port = int(subprocess.check_output(["docker", "port", cid, "5432/tcp"], text=True).split(":")[-1])
        conn = _wait_connect(port)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
                cur.execute("CREATE ROLE ralph NOLOGIN")
                cur.execute("""
                    CREATE TABLE winners (
                      id uuid PRIMARY KEY, edge_status text NOT NULL,
                      edge_validated_at timestamp, edge_scored_at timestamptz,
                      edge_gate_version text, edge_fill_model text,
                      edge_oos_start date, edge_oos_end date,
                      oos_expectancy double precision, oos_ci_low double precision,
                      oos_trade_count integer, edge_appeal_count integer NOT NULL DEFAULT 0,
                      edge_appeal_outcome text, edge_appeal_at timestamp,
                      edge_appeal_ci_confidence double precision,
                      edge_first_verdict text, edge_first_verdict_at timestamptz,
                      edge_first_oos_n integer, edge_first_oos_expectancy double precision,
                      edge_first_oos_ci_low double precision,
                      edge_rescore_batch text, edge_rescore_at timestamptz,
                      edge_prior_verdict text, edge_prior_verdict_at timestamptz,
                      edge_prior_gate_version text, edge_prior_fill_model text,
                      edge_prior_oos_n integer, edge_prior_oos_expectancy double precision,
                      edge_prior_oos_ci_low double precision
                    )
                """)
                cur.execute("INSERT INTO winners(id, edge_status) VALUES (%s, 'edge_validated'), (%s, 'edge_rejected')", (str(uuid.uuid4()), str(uuid.uuid4())))
                if not MIGRATION.is_file():
                    raise AssertionError(f"#1936 migration missing at {MIGRATION}")
                with MIGRATION.open() as fh:
                    cur.execute(fh.read())
        finally:
            conn.close()
        yield f"postgresql+psycopg2://postgres:postgres@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _row(**overrides):
    row = dict(
        winner_id=str(uuid.uuid4()), attempt_kind="validation", edge_status="edge_validated",
        decisive_reason="pass_edge_generalizes", failed_conditions=[], human_reason="ok",
        edge_gate_version="edge_validate/2.1", edge_fill_model="pessimistic+conservative_tp",
        scoring_fingerprint="a" * 64, gate_config={"min_oos_trades": 20}, data_context={},
        oos_expectancy=1.0, oos_ci_low=0.2, oos_trade_count=30, is_error_defer=False,
        prior_verdict=None, rescore_batch=None, appeal_consumed=False,
        is_appeal=False, is_rescore=False, edge_oos_start=None, edge_oos_end=None,
        appeal_ci_confidence=None,
    )
    row.update(overrides)
    return row


def _rerun_migration(url: str) -> None:
    """Run the migration in its own autocommit DB session (it owns BEGIN/COMMIT)."""
    parsed = make_url(url)
    raw = psycopg2.connect(host=parsed.host, port=parsed.port, user=parsed.username,
                           password=parsed.password, dbname=parsed.database)
    raw.autocommit = True
    try:
        with raw.cursor() as cur, MIGRATION.open() as fh:
            cur.execute(fh.read())
    finally:
        raw.close()


def _assert_rejected(db, statement, params):
    with pytest.raises(Exception):
        with db.begin_nested():
            db.execute(text(statement), params)


def test_receipts_migration_and_persistence_contract(pg):
    ev = _load_edge_validate()
    engine = create_engine(pg)
    _rerun_migration(pg)
    with engine.begin() as db:
        winner = str(uuid.uuid4())
        db.execute(text("INSERT INTO winners(id, edge_status) VALUES (:id, 'edge_validated')"), {"id": winner})
        base = _row(winner_id=winner)

        # Reapplying the migration is required to be harmless (done in a
        # separate session because the migration owns its transaction).
        assert db.execute(text("SELECT count(*) FROM edge_verdict_receipts")).scalar_one() == 0

        # Exercise the actual restricted runtime role, not just the migration owner.
        db.execute(text("GRANT SELECT, UPDATE ON winners TO ralph"))
        db.execute(text("SET LOCAL ROLE ralph"))
        ev.persist_result(db, base, dry_run=False)
        db.execute(text("RESET ROLE"))
        assert db.execute(text("SELECT count(*) FROM edge_verdict_receipts WHERE winner_id=:id"), {"id": winner}).scalar_one() == 1

        # Closed enum and independent-condition uniqueness are database contracts.
        _assert_rejected(db, "INSERT INTO edge_verdict_receipts (winner_id,attempt_kind,verdict_status,decisive_reason,gate_version,fill_model,scoring_fingerprint,failed_conditions) VALUES (:id,'validation','discovered','bogus','v','f',:fp,'{}')", {"id": winner, "fp": "b" * 64})
        _assert_rejected(db, "INSERT INTO edge_verdict_receipts (winner_id,attempt_kind,verdict_status,decisive_reason,gate_version,fill_model,scoring_fingerprint,failed_conditions) VALUES (:id,'validation','discovered','unknown','v','f',:fp,ARRAY['ci_includes_zero','ci_includes_zero'])", {"id": winner, "fp": "c" * 64})

        deferred_winner = str(uuid.uuid4())
        db.execute(text("""
            INSERT INTO winners(id, edge_status, oos_expectancy, oos_ci_low, oos_trade_count,
                                edge_scored_at, edge_gate_version, edge_fill_model)
            VALUES (:id, 'edge_rejected', 2.5, -0.1, 30, '2026-01-02T03:04:05Z', 'old-gate', 'old-fill')
        """), {"id": deferred_winner})
        winner_cols = "edge_status, edge_appeal_count, oos_expectancy, oos_ci_low, oos_trade_count, edge_scored_at, edge_gate_version, edge_fill_model"
        before_defer = db.execute(text(f"SELECT {winner_cols} FROM winners WHERE id=:id"), {"id": deferred_winner}).one()
        deferred = _row(winner_id=deferred_winner, attempt_kind="appeal", edge_status="edge_rejected",
                        decisive_reason="defer_appeal_not_ripe", failed_conditions=["appeal_not_ripe"],
                        is_appeal=True, prior_verdict="edge_rejected", appeal_consumed=False)
        assert ev.persist_result(db, deferred, dry_run=False) is False
        after_defer = db.execute(text(f"SELECT {winner_cols} FROM winners WHERE id=:id"), {"id": deferred_winner}).one()
        assert after_defer == before_defer, "non-consuming appeal must leave the winner byte-for-byte unchanged"
        assert db.execute(text("SELECT count(*) FROM edge_verdict_receipts WHERE winner_id=:id AND attempt_kind='appeal' AND appeal_consumed=false"), {"id": deferred_winner}).scalar_one() == 1

        appeal_winner = str(uuid.uuid4())
        db.execute(text("INSERT INTO winners(id, edge_status) VALUES (:id, 'edge_rejected')"), {"id": appeal_winner})
        appeal = _row(winner_id=appeal_winner, attempt_kind="appeal", edge_status="edge_validated",
                      decisive_reason="pass_edge_generalizes", is_appeal=True,
                      prior_verdict="edge_rejected", appeal_consumed=True)
        assert ev.persist_result(db, appeal, dry_run=False) is True
        got = db.execute(text("SELECT edge_status, edge_appeal_count, edge_appeal_outcome, edge_first_verdict FROM winners WHERE id=:id"), {"id": appeal_winner}).one()
        assert got == ("edge_validated", 1, "overturned", "edge_rejected")
        assert db.execute(text("SELECT attempt_kind, appeal_consumed FROM edge_verdict_receipts WHERE winner_id=:id ORDER BY id DESC LIMIT 1"), {"id": appeal_winner}).one() == ("appeal", True)

        upheld_winner = str(uuid.uuid4())
        db.execute(text("INSERT INTO winners(id, edge_status) VALUES (:id, 'edge_rejected')"), {"id": upheld_winner})
        upheld = _row(winner_id=upheld_winner, attempt_kind="appeal", edge_status="edge_rejected_final",
                      decisive_reason="reject_ci_includes_zero", is_appeal=True,
                      prior_verdict="edge_rejected", appeal_consumed=True)
        assert ev.persist_result(db, upheld, dry_run=False) is True
        assert db.execute(text("SELECT edge_status, edge_appeal_count, edge_appeal_outcome FROM winners WHERE id=:id"), {"id": upheld_winner}).one() == ("edge_rejected_final", 1, "upheld")

        rescore_winner = str(uuid.uuid4())
        db.execute(text("INSERT INTO winners(id, edge_status) VALUES (:id, 'edge_validated')"), {"id": rescore_winner})
        rescore = _row(winner_id=rescore_winner, attempt_kind="rescore", is_rescore=True,
                       prior_verdict="edge_validated", rescore_batch="test-1936")
        assert ev.persist_result(db, rescore, dry_run=False) is True
        got = db.execute(text("SELECT edge_rescore_batch, edge_prior_verdict FROM winners WHERE id=:id"), {"id": rescore_winner}).one()
        assert got == ("test-1936", "edge_validated")
        assert db.execute(text("SELECT attempt_kind, rescore_batch, prior_verdict FROM edge_verdict_receipts WHERE winner_id=:id"), {"id": rescore_winner}).one() == ("rescore", "test-1936", "edge_validated")

        # Receipt rows are immutable and append-only.
        _assert_rejected(db, "UPDATE edge_verdict_receipts SET human_reason='tampered' WHERE winner_id=:id", {"id": winner})
        _assert_rejected(db, "DELETE FROM edge_verdict_receipts WHERE winner_id=:id", {"id": winner})

        _assert_rejected(db, "TRUNCATE edge_verdict_receipts", {})

        # A winner UPDATE failure must roll back its receipt insert atomically.
        db.execute(text("CREATE OR REPLACE FUNCTION fail_winner_update() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic winner update failure'; END $$"))
        db.execute(text("CREATE TRIGGER synthetic_winner_update_failure BEFORE UPDATE ON winners FOR EACH ROW EXECUTE FUNCTION fail_winner_update()"))
        before = db.execute(text("SELECT count(*) FROM edge_verdict_receipts WHERE winner_id=:id"), {"id": winner}).scalar_one()
        with pytest.raises(Exception):
            with db.begin_nested():
                ev.persist_result(db, _row(winner_id=winner), dry_run=False)
        assert db.execute(text("SELECT count(*) FROM edge_verdict_receipts WHERE winner_id=:id"), {"id": winner}).scalar_one() == before


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
