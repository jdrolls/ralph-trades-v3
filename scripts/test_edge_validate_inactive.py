"""Contracts for issue #1934 inactive-instrument handling."""
from __future__ import annotations

import os
import sqlite3
import sys
import types
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edge_validate  # noqa: E402


class Db:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append(str(sql))
        return self

    def fetchall(self):
        return self.rows


class SQLiteDb:
    """Small DB-API adapter; only PostgreSQL's interval expression is normalized."""
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript("""
            CREATE TABLE instruments (id TEXT PRIMARY KEY, symbol TEXT, active INTEGER NOT NULL);
            CREATE TABLE winners (
              id TEXT PRIMARY KEY, strategy_type_id TEXT, instrument_id TEXT, parameters TEXT,
              created_at TEXT, discovery_data_end TEXT, edge_status TEXT, status TEXT,
              apex_potential_score REAL, oos_trade_count INTEGER, edge_appeal_count INTEGER,
              edge_first_oos_n INTEGER, edge_validated_at TEXT, edge_rescore_batch TEXT
            );
        """)

    def execute(self, sql, params=None):
        sql = str(sql).replace(
            "(now() - make_interval(days => :win))", "CURRENT_TIMESTAMP"
        )
        self.cursor = self.conn.execute(sql, params or {})
        return self

    def fetchall(self):
        rows = self.cursor.fetchall()
        names = [column[0] for column in self.cursor.description or ()]
        if "instrument_active" in names:
            i = names.index("instrument_active")
            rows = [tuple(bool(value) if j == i and value is not None else value
                          for j, value in enumerate(row)) for row in rows]
        return rows

    def fetchone(self):
        return self.cursor.fetchone()


def args(**overrides):
    values = dict(
        rescore_validated=False, winner_id=None, strategy_id=None,
        include_all_statuses=False, appeal_batch_size=0, appeal_window_days=90, limit=None,
        rescore_from=None, rescore_to=None, rescore_batch_tag="default", rescore_batch_size=10,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def seed(db):
    db.conn.executemany(
        "INSERT INTO instruments VALUES (?, ?, ?)",
        [("ES.v.0", "ES", 1), ("ES.v.1", "ES", 0), ("MBT", "MBT", 0)],
    )
    db.conn.executemany(
        "INSERT INTO winners VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("active", "trend", "ES.v.0", "{}", "2020-01-01", "2020-01-01", "discovered", "discovered", 2, 0, 0, None, None, None),
            ("inactive-sibling", "trend", "ES.v.1", "{}", "2020-01-01", "2020-01-01", "discovered", "discovered", 1, 0, 0, None, None, None),
            ("mbt", "trend", "MBT", "{}", "2020-01-01", "2020-01-01", "discovered", "discovered", 1, 0, 0, None, None, None),
        ],
    )
    db.conn.commit()


def test_default_query_excludes_inactive_by_primary_key_and_keeps_v0_identity(monkeypatch):
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    db = SQLiteDb()
    seed(db)
    assert edge_validate._count_inactive_winners(db) == 2
    winners = edge_validate._load_winners(db, args(), appeals_enabled=False)
    assert [w["instrument_id"] for w in winners] == ["ES.v.0"]

    # Reactivation is data-driven: no code or symbol list changes are needed.
    db.conn.execute("UPDATE instruments SET active=1 WHERE id='MBT'")
    db.conn.commit()
    assert edge_validate._count_inactive_winners(db) == 1
    winners = edge_validate._load_winners(db, args(), appeals_enabled=False)
    assert {w["instrument_id"] for w in winners} == {"ES.v.0", "MBT"}


def test_appeal_and_rescore_queries_use_the_same_exact_active_id_gate(monkeypatch):
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    db = SQLiteDb()
    seed(db)
    db.conn.execute("UPDATE winners SET edge_status='edge_rejected', edge_appeal_count=0 WHERE id IN ('active', 'mbt')")
    db.conn.commit()
    appeal_winners = edge_validate._load_winners(
        db, args(appeal_batch_size=10), appeals_enabled=True
    )
    assert [w["instrument_id"] for w in appeal_winners] == ["ES.v.0"]

    rescore_db = SQLiteDb()
    seed(rescore_db)
    rescore_db.conn.execute(
        "UPDATE winners SET edge_status='edge_validated', edge_validated_at='2025-01-01' "
        "WHERE id='active'"
    )
    rescore_db.conn.execute(
        "UPDATE winners SET edge_status='edge_validated', edge_validated_at='2025-01-01' "
        "WHERE id='mbt'"
    )
    rescore_db.conn.commit()
    rescore_winners = edge_validate._load_winners(
        rescore_db, args(rescore_validated=True, rescore_from="2019-01-01", rescore_to="2030-01-01",
                 rescore_batch_tag="t", rescore_batch_size=10), appeals_enabled=False
    )
    assert [w["instrument_id"] for w in rescore_winners] == ["ES.v.0"]


def test_explicit_inactive_diagnostic_is_distinct_and_report_only(monkeypatch):
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    db = SQLiteDb()
    seed(db)
    # The real join is PK-resolved: the inactive ES sibling is not confused with ES.v.0.
    winner = edge_validate._load_winners(db, args(winner_id="inactive-sibling"), appeals_enabled=False)[0]
    assert winner["instrument_id"] == "ES.v.1"
    assert winner["instrument_active"] is False
    monkeypatch.setattr(edge_validate, "run_full_backtest", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("inactive diagnostics must not backtest")))
    verdict = edge_validate.compute_winner_verdict(
        winner, SimpleNamespace(tp_optimistic_fill=False), 0.1
    )
    assert verdict["edge_status"] == "inactive"
    assert verdict["disposition"] == edge_validate.INACTIVE_INSTRUMENT_DISPOSITION
    assert verdict["appeal_consumed"] is False
    before = db.conn.total_changes
    assert edge_validate.persist_result(db, verdict, dry_run=False) is False
    assert db.conn.total_changes == before


def test_worker_error_for_inactive_is_report_only_and_does_not_write():
    winner = {"id": "inactive", "strategy_type_id": "trend", "instrument_id": "MBT",
              "parameters": {}, "edge_status": "edge_rejected", "instrument_active": False}
    args_obj = SimpleNamespace(tp_optimistic_fill=False, min_oos_trades=20,
                               ci_confidence=.95, ci_bootstrap=10,
                               ci_seed=486, expectancy_bound_frac=.5)
    verdict = edge_validate._compute_error_defer(winner, RuntimeError("worker died"), args_obj)
    assert verdict["disposition"] == edge_validate.INACTIVE_INSTRUMENT_DISPOSITION
    assert verdict["edge_status"] == "inactive"
    db = Db([])
    assert edge_validate.persist_result(db, verdict, dry_run=False) is False
    assert db.calls == []


def test_inactive_diagnostic_main_is_successful_report_only(monkeypatch, capsys):
    import contextlib

    winner = {"id": "inactive", "strategy_type_id": "trend", "instrument_id": "MBT",
              "parameters": {}, "edge_status": "edge_rejected_final",
              "instrument_active": False}

    class ReadOnlyDb:
        def begin_nested(self):
            return contextlib.nullcontext()

        def commit(self):
            pass

    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: contextlib.nullcontext(ReadOnlyDb())
    monkeypatch.setitem(sys.modules, "src.database.connection", connection)
    monkeypatch.setattr(edge_validate, "_load_winners", lambda *a, **k: [winner])
    monkeypatch.setattr(edge_validate, "_conservative_slippage_eta", lambda: 0.1)
    monkeypatch.setattr(edge_validate, "_report_overturn_rate", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["edge_validate.py", "--winner-id", "inactive", "--no-appeals"])
    edge_validate.main()
    output = capsys.readouterr().out
    assert "inactive/undeployable: 1" in output
    assert "discovered/defer: 0" in output
    assert "ZERO-PROGRESS" not in output


def test_unknown_instrument_is_not_silently_classified_as_inactive(monkeypatch):
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    db = SQLiteDb()
    seed(db)
    db.conn.execute("UPDATE winners SET instrument_id=NULL WHERE id='mbt'")
    db.conn.commit()
    winners = edge_validate._load_winners(db, args(), appeals_enabled=False)
    assert {w["id"] for w in winners} == {"active", "mbt"}
    assert edge_validate._count_inactive_winners(db) == 1
