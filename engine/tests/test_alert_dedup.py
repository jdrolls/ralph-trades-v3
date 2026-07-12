"""Unit tests for `engine/src/live/_alert_dedup.py` (issue #224 / V4.1.38,
updated for #231 / V4.1.39 single-CTE + async-DB rewrite).

The helper is a thin wrapper around an INSERT ... ON CONFLICT upsert with a
CASE expression that conditionally resets first_fired when the window has
elapsed. We test the decision logic with a stubbed async DB layer
(`_StubAsyncDBCtx`) that records the SQL invocations and returns shaped
results without ever touching Postgres.

Coverage:
  1. First call (new row inserted) → True
  2. Second call within window (xmax != 0, age < window) → False
  3. Second call after window (xmax != 0, age >= window, server reset
     first_fired to NOW) → True
  4. acknowledge() clears the dedup → next call returns True
  5. DB error path → True (fail-OPEN, the alert is the recovery signal)
  6. Single SQL statement on every call (race-fix invariant, #231 H1)
  7. Helper uses `get_async_db` not `get_db` (async-pool invariant, #231 C2)
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Stub strategy — `_alert_dedup.should_fire` / `acknowledge` lazily import
# `from src.database.connection import get_async_db` and
# `from sqlalchemy import text` INSIDE the function body. So we don't need
# to pre-stub sys.modules at import time (which polluted other tests that
# legitimately import `src.database.models` later in the same pytest run).
# Instead, each test patches the lazy import resolution path via a small
# autouse fixture.
# ---------------------------------------------------------------------------

# Reusable SQL-statement marker passed back from our stub `text(...)`.
class _Stmt:
    def __init__(self, sql: str) -> None:
        self.sql = sql

    def __repr__(self) -> str:  # pragma: no cover — debug aid
        return f"<_Stmt {self.sql[:40]!r}>"


# State held by the per-test fixture, mutated via reset_state().
_state = {
    "next_upsert_row": None,   # (should_fire_bool,) — single column from RETURNING
    "raise_on_execute": False,
    "executed_sqls": [],       # list[str]
    "executed_params": [],     # list[dict]
    "used_async_db": False,    # invariant: helper must hit the async path
}


class _StubAsyncDBCtx:
    """Behaves like the async contextmanager `get_async_db()` returns.

    `await .execute(stmt, params)` records the call and returns an object
    whose `.first()` yields the pre-configured row. On
    `_state['raise_on_execute']` raises to simulate DB failure (drives the
    fail-OPEN test).
    """

    async def __aenter__(self):
        _state["used_async_db"] = True
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, stmt, params=None):
        if _state["raise_on_execute"]:
            # Per PR #230 review CRITICAL #1: simulate a realistic DB-side
            # exception. The helper's except clause was narrowed to catch
            # (sqlalchemy.exc.SQLAlchemyError, OSError, ConnectionError);
            # programming errors (RuntimeError, NameError, etc.) propagate
            # so tests/dev see them. OSError is the simplest match here.
            raise OSError("simulated DB outage")
        _state["executed_sqls"].append(stmt.sql)
        _state["executed_params"].append(params)

        class _Result:
            def __init__(self, row):
                self._row = row

            def first(self):
                return self._row

        return _Result(_state["next_upsert_row"])


def _make_db_stub_module():
    """Build a fresh stub module exposing `get_async_db` for the lazy import."""
    mod = type(sys)("stubbed.database.connection")

    # async contextmanager factory — returns an object usable with
    # `async with`. We bind a plain function (not coroutine); the helper
    # invokes it as `async with get_async_db() as db: ...`, which calls
    # `__aenter__` / `__aexit__` on the returned object.
    def _factory():
        return _StubAsyncDBCtx()

    mod.get_async_db = _factory
    # Provide get_db too so any straggler import path still resolves —
    # but the test invariant below asserts the async one was actually used.
    mod.get_db = _factory
    return mod


def _make_sqlalchemy_stub():
    """Build a fresh stub sqlalchemy module exposing `text`."""
    mod = type(sys)("stubbed.sqlalchemy")
    mod.text = lambda sql: _Stmt(sql)
    return mod


@pytest.fixture(autouse=True)
def stub_db_layer(monkeypatch):
    """Per-test sys.modules stubbing — auto-restored by monkeypatch teardown.

    This avoids the prior approach of permanently rewriting sys.modules,
    which broke `test_flatten_recovery.py` (and any future test importing
    `src.database.models`) when run in the same pytest session.
    """
    monkeypatch.setitem(sys.modules, "sqlalchemy", _make_sqlalchemy_stub())
    monkeypatch.setitem(sys.modules, "src.database.connection", _make_db_stub_module())
    _reset_state()
    yield


# Import the module under test. The lazy imports inside its functions will
# resolve against whatever sys.modules looks like at CALL time (which the
# fixture controls), so this top-level import is harmless.
from src.live._alert_dedup import acknowledge, has_fired_once, record_fired_once, should_fire  # noqa: E402


def _reset_state() -> None:
    _state["next_upsert_row"] = None
    _state["raise_on_execute"] = False
    _state["executed_sqls"] = []
    _state["executed_params"] = []
    _state["used_async_db"] = False


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_first_call_returns_true():
    """First fire of an alert key → row was inserted → must fire.

    Server-side: `xmax = 0` is true on a fresh INSERT, the OR short-circuits,
    RETURNING yields a single column `should_fire = True`.
    """
    _reset_state()
    _state["next_upsert_row"] = (True,)

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=120))
    assert result is True
    assert len(_state["executed_sqls"]) == 1, "should run exactly one INSERT"
    assert "INSERT INTO alert_dedup" in _state["executed_sqls"][0]
    # H1 invariant: window_minutes flows through as a bound param, not
    # interpolated SQL.
    assert _state["executed_params"][0]["window_minutes"] == 120


def test_second_call_within_window_returns_false():
    """Repeat fire INSIDE the window → suppress.

    Server-side: `xmax != 0` (row pre-existed), the CASE keeps first_fired
    at the original value (≠ NOW), so RETURNING yields False.
    """
    _reset_state()
    _state["next_upsert_row"] = (False,)

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=60))
    assert result is False
    # H1 invariant: still exactly ONE SQL statement — no separate reset UPDATE.
    assert len(_state["executed_sqls"]) == 1


def test_second_call_after_window_returns_true():
    """Repeat fire OUTSIDE the window → fire.

    Server-side: `xmax != 0` (row pre-existed), but the CASE expression
    detected window elapsed and set first_fired = NOW() (= last_fired), so
    RETURNING's `first_fired = last_fired` clause yields True.
    """
    _reset_state()
    _state["next_upsert_row"] = (True,)

    result = _run(should_fire("orphan_quarantine", "42", window_minutes=60))
    assert result is True
    # H1 invariant: still ONE statement — atomic CASE inside ON CONFLICT.
    assert len(_state["executed_sqls"]) == 1, (
        "race-fix regression: should_fire emitted a second UPDATE statement"
    )


def test_terminal_delivery_dedup_reads_before_and_records_after_send():
    """Terminal callers can avoid persisting a suppression key before delivery."""
    _reset_state()
    _state["next_upsert_row"] = (True,)
    assert _run(has_fired_once("orphan_recovery_exhausted", "42:incident")) is True
    assert "SELECT EXISTS" in _state["executed_sqls"][0]

    _reset_state()
    _run(record_fired_once("orphan_recovery_exhausted", "42:incident"))
    assert "INSERT INTO alert_dedup" in _state["executed_sqls"][0]
    assert "DO NOTHING" in _state["executed_sqls"][0]


def test_terminal_delivery_dedup_fails_open_on_db_error():
    _reset_state()
    _state["raise_on_execute"] = True
    assert _run(has_fired_once("orphan_recovery_exhausted", "42:incident")) is False
    _run(record_fired_once("orphan_recovery_exhausted", "42:incident"))


def test_single_statement_invariant_holds_for_all_paths():
    """#231 H1: the whole point of the rewrite was to eliminate the
    2-statement boundary race. Every code path must run exactly one SQL
    call — INSERT-or-FAIL only, no follow-up UPDATE. If a future refactor
    re-introduces a second statement, this guards against it.
    """
    for row, label in [
        ((True,), "fresh insert"),
        ((False,), "suppress within window"),
        ((True,), "reset on window expiry"),
    ]:
        _reset_state()
        _state["next_upsert_row"] = row
        _run(should_fire("orphan_quarantine", "1", window_minutes=60))
        assert len(_state["executed_sqls"]) == 1, (
            f"two-statement regression in {label!r}: "
            f"saw {len(_state['executed_sqls'])} SQL calls"
        )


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


def test_uses_async_db_not_sync():
    """#231 C2 invariant: helper must use the async pool. Sync `get_db()`
    inside async context stalls the executor event loop under pool
    exhaustion (3 sync + 5 max overflow, 4 hot paths competing — observed
    in PR #230 reviewer dialogue).
    """
    _reset_state()
    _state["next_upsert_row"] = (True,)
    _run(should_fire("orphan_quarantine", "42", window_minutes=60))
    assert _state["used_async_db"] is True, (
        "async-DB regression: should_fire did not enter the async context manager"
    )

    _reset_state()
    _run(acknowledge("orphan_quarantine", "42"))
    assert _state["used_async_db"] is True, (
        "async-DB regression: acknowledge did not enter the async context manager"
    )
