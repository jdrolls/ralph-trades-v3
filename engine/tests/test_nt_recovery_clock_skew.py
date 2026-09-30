"""Recovery books entry basis only from exact reconciler-linked native fills."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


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


def test_entry_only_recovery_books_exact_link_even_when_broker_clock_precedes_dispatch():
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    ex = _make_executor()
    ex._lookup_bound_entry_fills = MagicMock(return_value={
        "status": "matched", "price": 4524.7,
        "nt_time": datetime(2026, 5, 29, 13, 31, 0),
        "native_order_id": "NT-ENTRY-3106", "quantity": 1,
    })
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    assert recovered is True
    ex._lookup_bound_entry_fills.assert_called_once_with(
        3106, "SimRalph-10", "GC", "Sell", 1, 42,
    )
    ex._create_position.assert_called_once()


def test_entry_only_recovery_defers_when_exact_order_identity_is_missing():
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    ex = _make_executor()
    ex._lookup_bound_entry_fills = MagicMock(return_value={"status": "unmatched"})
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    assert recovered is False
    ex._create_position.assert_not_called()


def test_entry_only_recovery_defers_on_incomplete_native_quantity():
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    ex = _make_executor()
    ex._lookup_bound_entry_fills = MagicMock(return_value={
        "status": "incomplete_quantity", "quantity": 1,
    })
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    assert recovered is False
    ex._create_position.assert_not_called()
