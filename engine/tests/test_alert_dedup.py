"""Unit tests for `engine/src/live/_alert_dedup.py` (issue #224 / V4.1.38).

The helper is a thin wrapper around an INSERT ... ON CONFLICT upsert plus a
conditional window-reset UPDATE. We test the decision logic with a stubbed
DB layer (`_StubDBCtx`) that records the SQL invocations and returns shaped
results without ever touching Postgres — same pattern as
`tests/test_live_executor_news_gate.py` and friends.

Coverage:
  1. First call (new row inserted) → True
  2. Second call within window (xmax != 0, age < window) → False
  3. Second call after window (xmax != 0, age >= window) → True + reset
  4. acknowledge() clears the dedup → next call returns True
  5. DB error path → True (fail-OPEN, the alert is the recovery signal)
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Stub `sqlalchemy` + `src.database.connection` BEFORE importing the helper.
# Mirrors the pattern in test_bar_export_alert.py — the helper imports these
# lazily inside the function body, so module-import doesn't touch them yet,
# but `should_fire`'s first call would. We replace both globally for the
# whole test module.
# ---------------------------------------------------------------------------

# A reusable SQL-statement marker. The helper passes objects produced by
# sqlalchemy.text(...) into db.execute. We just need something we can hand
# back from the stub `text` callable.
class _Stmt:
    def __init__(self, sql: str) -> None:
        self.sql = sql

    def __repr__(self) -> str:  # pragma: no cover — debug aid
        return f"<_Stmt {self.sql[:40]!r}>"


_sqlalchemy_stub = MagicMock()
_sqlalchemy_stub.text = lambda sql: _Stmt(sql)
sys.modules["sqlalchemy"] = _sqlalchemy_stub


# State held by the test fixtures, mutated per-test via reset_state().
_state = {
    "next_upsert_row": None,   # (inserted_bool, first_fired, age_seconds)
    "raise_on_execute": False,
    "executed_sqls": [],       # list[str]
    "executed_params": [],     # list[dict]
}


class _StubDBCtx:
    """Behaves like the contextmanager `get_db()` returns.

    `.execute(stmt, params)` records the call and returns an object whose
    `.first()` yields the pre-configured row. On `_state['raise_on_execute']`
    raises to simulate DB failure (drives the fail-OPEN test).
    """

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def execute(self, stmt, params=None):
        if _state["raise_on_execute"]:
            raise RuntimeError("simulated DB outage")
        _state["executed_sqls"].append(stmt.sql)
        _state["executed_params"].append(params)

        class _Result:
            def __init__(self, row):
                self._row = row

            def first(self):
                return self._row

        return _Result(_state["next_upsert_row"])


_db_module_stub = MagicMock()
_db_module_stub.get_db = lambda: _StubDBCtx()
sys.modules["src.database"] = MagicMock()
sys.modules["src.database.connection"] = _db_module_stub


# Now import the module under test.
from src.live._alert_dedup import should_fire, acknowledge  # noqa: E402


def _reset_state() -> None:
    _state["next_upsert_row"] = None
    _state["raise_on_execute"] = False
    _state["executed_sqls"] = []
    _state["executed_params"] = []


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_first_call_returns_true():
    """First fire of an alert key → row was inserted → must fire."""
    _reset_state()
    # `xmax = 0` true (inserted), age irrelevant.
    _state["next_upsert_row"] = (True, "2026-05-13T00:00:00Z", 0.0)

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=120))
    assert result is True
    assert len(_state["executed_sqls"]) == 1, "should run exactly one INSERT"
    assert "INSERT INTO alert_dedup" in _state["executed_sqls"][0]


def test_second_call_within_window_returns_false():
    """Repeat fire INSIDE the window → suppress."""
    _reset_state()
    # Row pre-existed (xmax != 0 → inserted False), only 60s old, window 60min.
    _state["next_upsert_row"] = (False, "2026-05-13T00:00:00Z", 60.0)

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=60))
    assert result is False
    # No window-reset UPDATE should have fired — only the upsert.
    assert len(_state["executed_sqls"]) == 1


def test_second_call_after_window_returns_true_and_resets():
    """Repeat fire OUTSIDE the window → fire AND reset first_fired."""
    _reset_state()
    # 61 minutes old (>60 min window). xmax != 0 (pre-existing row).
    _state["next_upsert_row"] = (False, "2026-05-12T22:59:00Z", 61 * 60.0)

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=60))
    assert result is True
    # Both the upsert AND the window-reset UPDATE should have run.
    assert len(_state["executed_sqls"]) == 2
    assert "UPDATE alert_dedup" in _state["executed_sqls"][1]
    assert "SET first_fired = NOW()" in _state["executed_sqls"][1]


def test_acknowledge_clears_row():
    """`acknowledge` must DELETE the dedup row so the next call re-fires."""
    _reset_state()
    _run(acknowledge("orphan_quarantine", "42"))
    assert len(_state["executed_sqls"]) == 1
    assert "DELETE FROM alert_dedup" in _state["executed_sqls"][0]
    assert _state["executed_params"][0] == {
        "alert_type": "orphan_quarantine",
        "subject_id": "42",
    }


def test_db_error_returns_true_fail_open():
    """If the DB throws, `should_fire` must return True (better to send a
    duplicate alert than to silently drop one — the alert IS the recovery
    signal for the operator)."""
    _reset_state()
    _state["raise_on_execute"] = True
    _state["next_upsert_row"] = None  # would never be read anyway

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=60))
    assert result is True, (
        "fail-OPEN posture broken — should_fire returned False on a DB error, "
        "which would silently swallow a real alert"
    )


def test_acknowledge_swallows_db_error():
    """`acknowledge` must NOT raise on DB failure — failed ack is at worst
    a delayed re-alert, never a crash in the executor's hot path."""
    _reset_state()
    _state["raise_on_execute"] = True
    # Should not raise.
    _run(acknowledge("orphan_quarantine", "42"))
