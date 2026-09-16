"""Contracts for issue #1934 inactive-instrument handling."""
from __future__ import annotations

import os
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


def args(**overrides):
    values = dict(
        rescore_validated=False, winner_id=None, strategy_id=None,
        include_all_statuses=False, appeal_batch_size=0, limit=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_default_query_excludes_inactive_by_primary_key_and_keeps_v0_identity(monkeypatch):
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    db = Db([])
    edge_validate._load_winners(db, args(), appeals_enabled=False)
    sql = db.calls[0]
    assert "instrument_id NOT IN (SELECT id FROM instruments WHERE active = false)" in sql
    assert "symbol" not in sql


def test_explicit_inactive_diagnostic_is_distinct_and_report_only(monkeypatch):
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    row = ("w-1", "trend", "ES.v.0", {}, None, None, "edge_rejected", "discovered", 1.0, False)
    db = Db([row])
    winner = edge_validate._load_winners(db, args(winner_id="w-1"), appeals_enabled=False)[0]
    assert winner["instrument_id"] == "ES.v.0"
    assert winner["instrument_active"] is False
    verdict = edge_validate.compute_winner_verdict(
        winner, SimpleNamespace(tp_optimistic_fill=False), 0.1
    )
    assert verdict["edge_status"] == "inactive"
    assert verdict["disposition"] == edge_validate.INACTIVE_INSTRUMENT_DISPOSITION
    assert verdict["appeal_consumed"] is False
    assert edge_validate.persist_result(db, verdict, dry_run=False) is False
    assert len(db.calls) == 1

