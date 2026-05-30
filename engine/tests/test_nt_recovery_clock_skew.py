"""Issue #352 — NT-execution recovery must tolerate broker-clock skew.

Root cause (diagnosed against 30 days of live dora data): both
`_try_nt_execution_recovery` and `_try_nt_entry_only_recovery` searched
`nt_executions` with `nt_time >= placed_at`. But `placed_at` is
`datetime.utcnow()` captured AFTER the order is dispatched, while
`nt_executions.nt_time` is the BROKER fill clock — which is routinely a
fraction of a second to (observed) ~50s EARLIER than placed_at. The tight
lower bound excluded the very fill the recovery looked for, so the order was
discarded despite a real, reconciler-matched NT fill. This was the dominant
residual cause of same-winner forward-test fill divergence after PR #368/#372.

These tests pin the fix: the recovery query's lower bound is now
`placed_at - NT_RECOVERY_ENTRY_LOOKBACK_SECONDS`, and a fill whose nt_time
precedes placed_at is recovered rather than discarded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("ib_async")

from src.live import executor as executor_mod  # noqa: E402
from src.live.executor import (  # noqa: E402
    NT_RECOVERY_ENTRY_LOOKBACK_SECONDS,
    StrategyExecutor,
)


# Worst observed skew was -50.3s; the lookback must comfortably exceed it.
def test_lookback_constant_covers_observed_skew():
    assert NT_RECOVERY_ENTRY_LOOKBACK_SECONDS >= 60, (
        "lookback must exceed the worst measured broker-clock skew (-50.3s) "
        "with margin"
    )


def _as_utc(dt: datetime) -> datetime:
    """Coerce a naive datetime to UTC-aware (mirrors Postgres treating a naive
    bound param as UTC when comparing against a `timestamptz` column)."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _make_strategy() -> SimpleNamespace:
    return SimpleNamespace(
        id=42,
        instrument_id="GC.v.0",
        broker_account_name="SimRalph-10",
    )


def _make_pending(placed_at: datetime) -> dict:
    return {
        "order_db_id": 3106,
        "strategy": _make_strategy(),
        "action": "Sell",  # entry_side == "Short"
        "quantity": 1,
        "placed_at": placed_at,
        "instrument": "GC.v.0",
    }


def _make_executor() -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._update_order_fill = MagicMock(return_value=None)
    ex._record_fill = MagicMock(return_value=None)
    ex._create_position = MagicMock(return_value=None)
    return ex


class _CapturingDB:
    """Mock DB context manager that records the bound params of execute()
    and returns a configured entry row only when the query window would
    actually include the fill's nt_time."""

    def __init__(self, fill_nt_time: datetime, fill_price: float):
        self.fill_nt_time = fill_nt_time
        self.fill_price = fill_price
        self.captured_params: dict | None = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, _stmt, params):
        self.captured_params = params
        # Postgres compares the naive (UTC) bound params against the tz-aware
        # nt_time column by treating the naive literal as UTC. Emulate that
        # coercion so the test exercises the REAL window predicate.
        start_t = _as_utc(params["start_t"])
        end_t = _as_utc(params["end_t"])
        # Faithfully emulate the SQL window predicate so the test exercises
        # the REAL bound, not a stubbed always-return row.
        if start_t <= self.fill_nt_time <= end_t:
            row = SimpleNamespace(
                id=999,
                price=self.fill_price,
                quantity=1,
                nt_time=self.fill_nt_time,
            )
        else:
            row = None
        return SimpleNamespace(fetchone=lambda: row)


def test_entry_only_recovery_recovers_fill_before_placed_at(monkeypatch):
    """A real fill whose broker nt_time precedes placed_at by ~30s is now
    recovered (was discarded before the fix)."""
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    # Broker clock 30s behind placed_at — inside the 90s lookback, outside the
    # old `nt_time >= placed_at` bound.
    fill_nt_time = (placed_at - timedelta(seconds=30)).replace(
        tzinfo=timezone.utc
    )
    db = _CapturingDB(fill_nt_time, fill_price=4524.7)
    monkeypatch.setattr(executor_mod, "get_db", lambda: db)

    ex = _make_executor()
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    assert recovered is True
    # Bound must have been widened by exactly the lookback constant.
    expected_start = placed_at - timedelta(
        seconds=NT_RECOVERY_ENTRY_LOOKBACK_SECONDS
    )
    assert db.captured_params["start_t"] == expected_start
    assert db.captured_params["side"] == "Short"
    ex._create_position.assert_called_once()


def test_old_bound_would_have_missed_fill_before_placed_at(monkeypatch):
    """Regression guard: with the pre-fix bound (start_t == placed_at), the
    same fill is excluded — proving the lookback is load-bearing."""
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    fill_nt_time = (placed_at - timedelta(seconds=30)).replace(
        tzinfo=timezone.utc
    )

    # Emulate the OLD behavior: window starts at placed_at, not placed_at-90s.
    class _OldBoundDB(_CapturingDB):
        def execute(self, _stmt, params):
            self.captured_params = params
            if placed_at.replace(tzinfo=timezone.utc) <= self.fill_nt_time <= _as_utc(params["end_t"]):
                row = SimpleNamespace(
                    id=999, price=self.fill_price, quantity=1,
                    nt_time=self.fill_nt_time,
                )
            else:
                row = None
            return SimpleNamespace(fetchone=lambda: row)

    db = _OldBoundDB(fill_nt_time, fill_price=4524.7)
    monkeypatch.setattr(executor_mod, "get_db", lambda: db)

    ex = _make_executor()
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    # Under the old bound this fill is missed → discard would fire.
    assert recovered is False


def test_no_fill_in_window_still_discards(monkeypatch):
    """V4.1.16 phantom-position guard preserved: when nt_executions has NO
    matching entry (genuine 'CT acked, NT refused'), recovery returns False
    and the caller's discard path takes over — even with the widened window."""
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    # Fill is OUTSIDE even the widened lookback (e.g. 5 minutes earlier).
    fill_nt_time = (placed_at - timedelta(seconds=300)).replace(
        tzinfo=timezone.utc
    )
    db = _CapturingDB(fill_nt_time, fill_price=4524.7)
    monkeypatch.setattr(executor_mod, "get_db", lambda: db)

    ex = _make_executor()
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    assert recovered is False
    ex._create_position.assert_not_called()
