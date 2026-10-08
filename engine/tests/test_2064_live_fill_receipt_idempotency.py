"""Idempotent ``live_fills`` receipts (#2064).

Before this fix ``_record_fill`` was a plain INSERT and the only protection
against two bookers recording the same source order was a check-then-insert
preflight in each caller. Production accumulated 4,434 orders with exactly two
full-quantity receipts (median gap 0.17 s) from the fast-poll task racing the
regular CrossTrade poll on the same pending order.

PostgreSQL cases run with ``RALPH_TEST_PG=docker``. Each test gets a throwaway
``*_test`` database whose ``public.live_fills`` is shaped like production and
then migrated by the real migration file through ``psql``, so the code under
test meets the exact arbiter index it relies on.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import subprocess
from threading import Barrier, Thread
from unittest.mock import MagicMock
import uuid

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from src.database.connection import apply_hot_path_timeouts  # noqa: E402
from src.live import executor as executor_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "scripts" / "migrate_2026-10-08_2064_live_fill_receipt_key.sql"
NATIVE_TS = "2026-09-30T14:08:26.071173+00:00"


# --------------------------------------------------------------------------
# Isolated PostgreSQL
# --------------------------------------------------------------------------

class _PgDb:
    def __init__(self, dbname: str):
        import psycopg2

        self.dbname = dbname
        self.host = os.environ["POSTGRES_HOST"]
        self.port = int(os.environ["POSTGRES_PORT"])
        self.user = os.environ["POSTGRES_USER"]
        self.password = os.environ["POSTGRES_PASSWORD"]
        self.conn = psycopg2.connect(
            dbname=dbname, user=self.user, password=self.password,
            host=self.host, port=self.port,
        )
        self.conn.autocommit = True

    def sql(self, statement: str, params=None):
        with self.conn.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall() if cur.description else None

    def apply_migration(self) -> subprocess.CompletedProcess:
        assert self.dbname.endswith("_test")
        result = subprocess.run(
            [
                "psql", "-X", "-h", self.host, "-p", str(self.port), "-U", self.user,
                "-d", self.dbname, "-v", "ON_ERROR_STOP=1",
                "-v", f"expected_database={self.dbname}", "-f", str(MIGRATION),
            ],
            env={**os.environ, "PGPASSWORD": self.password},
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    def receipts(self, order_id: int):
        return self.sql(
            "SELECT quantity, price::float8, receipt_key FROM live_fills "
            "WHERE live_order_id = %s ORDER BY id",
            (order_id,),
        )


@pytest.fixture
def pg(monkeypatch):
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("run with RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL

    dbname = f"t2064_{uuid.uuid4().hex[:12]}_test"
    admin = psycopg2.connect(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{dbname}"')
    db = _PgDb(dbname)
    # Production shape of the two relations (scripts/migrate_v4-0_all.sql).
    db.sql("""
        CREATE TABLE live_orders (
            id integer PRIMARY KEY,
            quantity integer NOT NULL,
            filled_quantity integer DEFAULT 0,
            status varchar(20) NOT NULL DEFAULT 'Filled'
        );
        CREATE TABLE live_fills (
            id serial PRIMARY KEY,
            live_order_id integer NOT NULL REFERENCES live_orders(id),
            tradovate_fill_id integer,
            quantity integer NOT NULL,
            price numeric NOT NULL,
            fee numeric DEFAULT 0,
            filled_at timestamp DEFAULT now()
        );
        CREATE INDEX idx_live_fills_order ON live_fills(live_order_id);
    """)
    engine = create_engine(
        URL.create(
            "postgresql+psycopg2", username=db.user, password=db.password,
            host=db.host, port=db.port, database=dbname,
        ),
        pool_size=16, max_overflow=0,
    )

    @contextmanager
    def committed_db(*_args, **_kwargs):
        # Same commit-on-exit contract as src.database.connection.get_db.
        with engine.begin() as conn:
            yield conn

    @contextmanager
    def committed_bounded_db(statement_timeout="1s", lock_timeout="250ms"):
        with committed_db() as conn:
            apply_hot_path_timeouts(conn, statement_timeout, lock_timeout)
            yield conn

    monkeypatch.setattr(executor_mod, "get_db", committed_db)
    monkeypatch.setattr(executor_mod, "get_db_bounded", committed_bounded_db)
    try:
        yield db
    finally:
        engine.dispose()
        db.conn.close()
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        admin.close()


def _executor() -> StrategyExecutor:
    return StrategyExecutor.__new__(StrategyExecutor)


def _concurrently(n: int, call):
    """Run ``call(i)`` in ``n`` threads released together; return results."""
    barrier = Barrier(n)
    results: list = [None] * n
    errors: list = []

    def run(i):
        try:
            barrier.wait(timeout=10)
            results[i] = call(i)
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    return results


# --------------------------------------------------------------------------
# Migration
# --------------------------------------------------------------------------

def test_migration_applies_over_legacy_duplicates_and_is_idempotent(pg):
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (24690, 1, 1), (24700, 2, 2)")
    pg.sql("""
        INSERT INTO live_fills (live_order_id, quantity, price, filled_at) VALUES
          (24690, 1, 61.21, '2026-09-30 14:08:27.161621'),
          (24690, 1, 61.21, '2026-09-30 14:08:28.163156'),
          (24700, 2, 61.20, '2026-09-30 14:00:00'),
          (24700, 2, 61.215, '2026-09-30 14:00:00.17')
    """)

    pg.apply_migration()
    pg.apply_migration()  # re-run is a no-op

    # Legacy rows are untouched and carry no key.
    assert pg.sql("SELECT count(*), count(receipt_key) FROM live_fills") == [(4, 0)]
    index = pg.sql("""
        SELECT i.indisunique, i.indisvalid, pg_get_expr(i.indpred, i.indrelid)
          FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
         WHERE c.relname = 'uq_live_fills_receipt_key'
    """)
    assert index == [(True, True, "(receipt_key IS NOT NULL)")]
    with pytest.raises(Exception, match="uq_live_fills_receipt_key"):
        pg.sql("""
            INSERT INTO live_fills (live_order_id, quantity, price, receipt_key) VALUES
              (24700, 1, 1, 'k'), (24700, 1, 1, 'k')
        """)


def test_migration_refuses_wrong_database(pg):
    result = subprocess.run(
        [
            "psql", "-X", "-h", pg.host, "-p", str(pg.port), "-U", pg.user,
            "-d", pg.dbname, "-v", "expected_database=ralph", "-f", str(MIGRATION),
        ],
        env={**os.environ, "PGPASSWORD": pg.password},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert pg.sql(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'live_fills' AND column_name = 'receipt_key'"
    ) == [(0,)]


# --------------------------------------------------------------------------
# Writer idempotency
# --------------------------------------------------------------------------

def test_concurrent_recorders_of_one_authoritative_fill_write_one_receipt(pg):
    """Reproduces the #2064 race: N bookers, same source order, same instant."""
    pg.apply_migration()
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (24690, 1, 1)")
    ex = _executor()

    results = _concurrently(8, lambda _i: ex._record_fill(24690, 61.21, 1, NATIVE_TS))

    assert sorted(results) == [False] * 7 + [True]
    assert pg.receipts(24690) == [(1, pytest.approx(61.21), "live_order:24690:complete")]
    assert pg.sql("SELECT filled_at FROM live_fills") == [(datetime(2026, 9, 30, 14, 8, 26, 71173),)]


def test_repeated_recording_of_one_fill_writes_one_receipt(pg):
    pg.apply_migration()
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (24690, 1, 1)")
    ex = _executor()

    results = [ex._record_fill(24690, 61.21, 1, NATIVE_TS) for _ in range(3)]

    assert results == [True, False, False]
    assert len(pg.receipts(24690)) == 1


def test_complete_receipt_is_not_appended_beside_a_legacy_receipt(pg):
    """A pre-migration (NULL-key) receipt still blocks a second full receipt."""
    pg.apply_migration()
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (24690, 1, 1)")
    pg.sql("INSERT INTO live_fills (live_order_id, quantity, price) VALUES (24690, 1, 61.21)")

    assert _executor()._record_fill(24690, 61.21, 1, NATIVE_TS) is False
    assert pg.receipts(24690) == [(1, pytest.approx(61.21), None)]


def test_distinct_split_native_executions_each_keep_a_receipt(pg):
    pg.apply_migration()
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (900, 2, 2)")
    ex = _executor()

    results = _concurrently(2, lambda i: ex._record_fill(
        900, 61.20 + i / 100, 1, NATIVE_TS, receipt_key=f"nt_execution:X-{i}",
    ))
    assert results == [True, True]
    # Replaying either execution is a no-op; a third execution would overfill.
    assert ex._record_fill(900, 61.20, 1, NATIVE_TS, receipt_key="nt_execution:X-0") is False
    assert ex._record_fill(900, 61.25, 1, NATIVE_TS, receipt_key="nt_execution:X-9") is False

    rows = pg.receipts(900)
    assert sorted(r[2] for r in rows) == ["nt_execution:X-0", "nt_execution:X-1"]
    assert sum(r[0] for r in rows) == 2


def test_complete_receipt_cannot_double_count_recorded_split_executions(pg):
    pg.apply_migration()
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (901, 2, 2)")
    ex = _executor()
    assert ex._record_fill(901, 61.20, 1, NATIVE_TS, receipt_key="nt_execution:A") is True
    assert ex._record_fill(901, 61.22, 1, NATIVE_TS, receipt_key="nt_execution:B") is True

    assert ex._record_fill(901, 61.21, 2, NATIVE_TS) is False
    assert len(pg.receipts(901)) == 2


def test_partial_without_execution_identity_is_capped_by_order_quantity(pg):
    """Identity-less partials cannot be told apart, but can never overfill."""
    pg.apply_migration()
    pg.sql("INSERT INTO live_orders (id, quantity, filled_quantity) VALUES (902, 2, 0)")
    ex = _executor()

    results = _concurrently(4, lambda _i: ex._record_fill(902, 61.2, 1, NATIVE_TS))

    assert sorted(results) == [False, False, True, True]
    assert [(r[0], r[2]) for r in pg.receipts(902)] == [(1, None), (1, None)]


def test_receipt_for_missing_source_order_raises(pg):
    pg.apply_migration()
    with pytest.raises(RuntimeError, match="source order missing"):
        _executor()._record_fill(424242, 61.21, 1, NATIVE_TS)
    assert pg.sql("SELECT count(*) FROM live_fills") == [(0,)]


def test_read_only_evidence_query_lists_issue_shape_and_writes_nothing(pg):
    pg.apply_migration()
    pg.sql("""
        ALTER TABLE live_orders
          ADD COLUMN live_strategy_id integer, ADD COLUMN effective_account text,
          ADD COLUMN contract_symbol text, ADD COLUMN action text,
          ADD COLUMN avg_fill_price numeric, ADD COLUMN filled_at timestamp;
        CREATE TABLE nt_executions (
            id bigserial PRIMARY KEY, order_id text, quantity numeric,
            price numeric, nt_time timestamptz, matched_order_id integer
        );
        INSERT INTO live_orders (id, quantity, filled_quantity, live_strategy_id, action)
        VALUES (24690, 1, 1, 1105, 'Buy'), (24691, 1, 1, 1105, 'Buy');
        INSERT INTO live_fills (live_order_id, quantity, price, filled_at) VALUES
          (24690, 1, 61.21, '2026-09-30 14:08:27.161621'),
          (24690, 1, 61.21, '2026-09-30 14:08:28.163156'),
          (24691, 1, 61.30, '2026-09-30 14:20:00');
        INSERT INTO nt_executions (id, order_id, quantity, price, nt_time, matched_order_id)
        VALUES (49129, 'NT-1', 1, 61.21, '2026-09-30 14:08:26.071173+00', 24690);
    """)
    before = pg.sql("SELECT count(*), sum(quantity) FROM live_fills")
    result = subprocess.run(
        [
            "psql", "-X", "-A", "-F", "|", "-t", "-h", pg.host, "-p", str(pg.port),
            "-U", pg.user, "-d", pg.dbname,
            "-f", str(ROOT / "scripts" / "live_fills_duplicate_receipts_evidence.sql"),
        ],
        env={**os.environ, "PGPASSWORD": pg.password},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    rows = [line for line in result.stdout.splitlines() if line.startswith("24")]
    assert len(rows) == 1
    assert rows[0].startswith("24690|1105|")
    assert rows[0].endswith("|exact_double_full_receipt")
    assert pg.sql("SELECT count(*), sum(quantity) FROM live_fills") == before


# --------------------------------------------------------------------------
# Non-PostgreSQL unit coverage
# --------------------------------------------------------------------------

def _mock_db(monkeypatch, *, order_quantity=1, recorded=0, inserted_id=7, order_missing=False):
    db = MagicMock()

    def execute(statement, params=None):
        sql = str(statement)
        result = MagicMock()
        if "FOR UPDATE" in sql:
            result.fetchone.return_value = (
                None if order_missing else MagicMock(quantity=order_quantity)
            )
        elif "SUM(quantity)" in sql:
            result.scalar.return_value = recorded
        elif "INSERT INTO live_fills" in sql:
            result.fetchone.return_value = (inserted_id,) if inserted_id else None
        return result

    db.execute.side_effect = execute
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    monkeypatch.setattr(executor_mod, "get_db", lambda *a, **k: cm)
    monkeypatch.setattr(executor_mod, "get_db_bounded", lambda *a, **k: cm)
    return db


def _insert_call(db):
    calls = [c for c in db.execute.call_args_list if "INSERT INTO live_fills" in str(c.args[0])]
    return calls[0] if calls else None


def test_unit_full_fill_derives_source_order_key_and_conflict_clause(monkeypatch):
    db = _mock_db(monkeypatch)
    assert _executor()._record_fill(24690, 61.21, 1, NATIVE_TS) is True
    call = _insert_call(db)
    assert "ON CONFLICT (receipt_key) WHERE receipt_key IS NOT NULL DO NOTHING" in str(call.args[0])
    assert call.args[1]["receipt_key"] == "live_order:24690:complete"
    lock_sql = str(db.execute.call_args_list[0].args[0])
    assert "FOR UPDATE" in lock_sql and "live_orders" in lock_sql


def test_unit_conflict_no_op_returns_false_without_raising(monkeypatch, caplog):
    _mock_db(monkeypatch, inserted_id=None)
    with caplog.at_level("INFO", logger=executor_mod.log.name):
        assert _executor()._record_fill(24690, 61.21, 1, NATIVE_TS) is False
    assert "live_fill_receipt_already_recorded" in caplog.text


def test_unit_overfill_refused_before_insert(monkeypatch):
    db = _mock_db(monkeypatch, order_quantity=1, recorded=1)
    assert _executor()._record_fill(24690, 61.21, 1, NATIVE_TS) is False
    assert _insert_call(db) is None


def test_unit_explicit_execution_key_and_partial_without_key(monkeypatch):
    db = _mock_db(monkeypatch, order_quantity=2)
    assert _executor()._record_fill(5, 1.0, 1, NATIVE_TS, receipt_key="nt_execution:9") is True
    assert _insert_call(db).args[1]["receipt_key"] == "nt_execution:9"

    db = _mock_db(monkeypatch, order_quantity=2)
    assert _executor()._record_fill(5, 1.0, 1, NATIVE_TS) is True
    assert _insert_call(db).args[1]["receipt_key"] is None


def test_unit_missing_order_raises_and_invalid_quantity_is_refused(monkeypatch):
    _mock_db(monkeypatch, order_missing=True)
    with pytest.raises(RuntimeError, match="source order missing"):
        _executor()._record_fill(5, 1.0, 1, NATIVE_TS)
    db = _mock_db(monkeypatch)
    assert _executor()._record_fill(5, 1.0, 0, NATIVE_TS) is False
    assert _executor()._record_fill(5, 1.0, None, NATIVE_TS) is False
    db.execute.assert_not_called()
