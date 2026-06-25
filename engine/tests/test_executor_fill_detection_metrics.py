"""#751 (AC-3 follow-up): tests for `_record_fill_detection_metrics` in
`engine/src/live/executor.py`.

The helper mirrors each `fast_poll_entry_fill_detected` journal line into the
`fill_detection_metrics` table so the db-vs-ct_rest detection-lag distribution
can be queried from SQL (and joined to fills) instead of scraping the
finite-retention journal.

Two guarantees the live executor relies on:
  1. It issues exactly one INSERT INTO fill_detection_metrics with the bound
     telemetry (live_order_id key, strategy_id, instrument, detect_method,
     detect_lag_s, db_poll_count, lag_from_placed_s, fill_source).
  2. It is NON-FATAL — a DB failure during the write must NOT propagate, since
     instrumentation must never break order dispatch.

Pattern mirrors test_executor_alert_dedup_wiring.py: bypass StrategyExecutor's
broker-instantiating __init__ via __new__, patch the sync get_db context, and
assert the executed statement + bound params. ib_async is a hard import of
executor.py, so skip the whole module when it's unavailable.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


def _make_executor() -> StrategyExecutor:
    """The helper uses no executor state beyond get_db, so __new__ is enough."""
    return StrategyExecutor.__new__(StrategyExecutor)


def test_record_fill_detection_metrics_inserts_row():
    """Happy path: one INSERT INTO fill_detection_metrics with the bound AC-3
    telemetry keyed by live_order_id."""
    ex = _make_executor()
    executed: list[tuple[str, dict]] = []

    class _StubDB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            executed.append((str(stmt), params or {}))
            return SimpleNamespace(first=lambda: None)

    with patch("src.live.executor.get_db", return_value=_StubDB()):
        ex._record_fill_detection_metrics(
            order_db_id=4074,
            strategy_id=243,
            instrument="ES.v.0",
            detect_method="db",
            detect_lag_s=0.412,
            db_poll_count=2,
            lag_from_placed_s=0.83,
            fill_source="book",
        )

    inserts = [
        (stmt, params)
        for stmt, params in executed
        if "INSERT INTO fill_detection_metrics" in stmt
    ]
    assert len(inserts) == 1, (
        "#751 regression: _record_fill_detection_metrics must issue exactly one "
        "INSERT INTO fill_detection_metrics per detected fill."
    )
    _, params = inserts[0]
    assert params == {
        "oid": 4074,
        "sid": 243,
        "instrument": "ES.v.0",
        "method": "db",
        "lag": 0.412,
        "polls": 2,
        "lag_placed": 0.83,
        "source": "book",
    }


def test_record_fill_detection_metrics_ct_rest_method_passthrough():
    """The ct_rest call site binds detect_method='ct_rest' verbatim — the value
    must reach the row unchanged (the CHECK constraint accepts db|ct_rest)."""
    ex = _make_executor()
    captured: dict = {}

    class _StubDB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            captured.update(params or {})
            return SimpleNamespace(first=lambda: None)

    with patch("src.live.executor.get_db", return_value=_StubDB()):
        ex._record_fill_detection_metrics(
            order_db_id=10,
            strategy_id=11,
            instrument="NQ.v.0",
            detect_method="ct_rest",
            detect_lag_s=1.01,
            db_poll_count=0,
            lag_from_placed_s=-1.0,
            fill_source="ct_suspect",
        )

    assert captured["method"] == "ct_rest"
    assert captured["polls"] == 0
    assert captured["lag_placed"] == -1.0


def test_record_fill_detection_metrics_swallows_db_error():
    """A DB failure during the instrumentation write must NOT propagate —
    instrumentation can never break order dispatch."""
    ex = _make_executor()

    class _StubDB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            raise OSError("simulated DB outage")

    with patch("src.live.executor.get_db", return_value=_StubDB()):
        # Must not raise.
        ex._record_fill_detection_metrics(
            order_db_id=1,
            strategy_id=2,
            instrument="CL.v.0",
            detect_method="db",
            detect_lag_s=0.2,
            db_poll_count=1,
            lag_from_placed_s=0.5,
            fill_source="book",
        )
