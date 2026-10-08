"""Recovery books entry basis only from exact reconciler-linked native fills."""

from __future__ import annotations

from datetime import datetime, timezone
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
    ex._pending_entry_open_position_match = MagicMock(return_value={
        "status": "open_position_count_mismatch", "count": 0,
    })
    ex._preflight_ct_entry_booking = MagicMock(return_value={
        "ok": True, "already_recorded": False, "already_owned": False,
    })
    return ex


def test_entry_only_recovery_books_exact_link_even_when_broker_clock_precedes_dispatch():
    placed_at = datetime(2026, 5, 29, 13, 31, 30, 186147)
    ex = _make_executor()
    native_time = datetime.fromisoformat("2026-05-29T07:31:00-06:00")
    ex._lookup_bound_entry_fills = MagicMock(return_value={
        "status": "matched", "price": 4524.7,
        "nt_time": native_time,
        "native_order_id": "NT-ENTRY-3106", "quantity": 1,
    })
    recovered = ex._try_nt_entry_only_recovery(_make_pending(placed_at))

    assert recovered is True
    ex._lookup_bound_entry_fills.assert_called_once_with(
        3106, "SimRalph-10", "GC", "Sell", 1, 42,
    )
    native_timestamp = "2026-05-29T07:31:00-06:00"
    ex._update_order_fill.assert_called_once_with(
        3106, fill_price=4524.7, quantity=1, fill_timestamp=native_timestamp,
    )
    ex._record_fill.assert_called_once_with(3106, 4524.7, 1, native_timestamp)
    ex._create_position.assert_called_once_with(
        _make_strategy(), _make_pending(placed_at), 4524.7, native_timestamp,
    )


def test_create_position_persists_native_timestamp_as_naive_utc(monkeypatch):
    native_time = "2026-05-29T07:31:00-06:00"
    strategy = _make_strategy()
    strategy.contract_symbol = "GC DEC26"
    strategy.current_position = 0
    strategy.orphan_quarantined_at = None
    strategy.orphan_recovery_suppressed = False
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.md_feed = SimpleNamespace(get_bars=lambda *_args, **_kwargs: None)
    ex.strategies = [strategy]

    db = MagicMock()
    seat = MagicMock()
    seat.fetchone.return_value = (True,)
    existing = MagicMock()
    existing.fetchone.return_value = None
    db.execute.side_effect = [MagicMock(), seat, existing, MagicMock(), MagicMock()]
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    monkeypatch.setattr("src.live.executor.get_db", lambda: cm)

    ex._create_position(
        strategy,
        {"quantity": 1, "action": "Buy"},
        4524.7,
        native_time,
    )

    insert = next(call for call in db.execute.call_args_list if "INSERT INTO live_positions" in str(call.args[0]))
    params = insert.args[1]
    assert params["opened_at"] == datetime(2026, 5, 29, 13, 31, tzinfo=timezone.utc).replace(tzinfo=None)


def test_record_fill_persists_native_timestamp_as_naive_utc(monkeypatch):
    db = MagicMock()
    # #2064: locked source-order read, recorded-quantity sum, keyed insert.
    order_read, recorded_sum, insert = MagicMock(), MagicMock(), MagicMock()
    order_read.fetchone.return_value = SimpleNamespace(quantity=1)
    recorded_sum.scalar.return_value = 0
    insert.fetchone.return_value = (1,)
    db.execute.side_effect = [order_read, recorded_sum, insert]
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    monkeypatch.setattr("src.live.executor.get_db", lambda: cm)
    monkeypatch.setattr("src.live.executor.get_db_bounded", lambda **_k: cm)
    ex = StrategyExecutor.__new__(StrategyExecutor)

    ex._record_fill(3106, 4524.7, 1, "2026-05-29T07:31:00-06:00")

    params = db.execute.call_args.args[1]
    assert params["filled_at"] == datetime(2026, 5, 29, 13, 31)


def test_record_fill_rejects_invalid_provided_timestamp(monkeypatch):
    db = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    monkeypatch.setattr("src.live.executor.get_db", lambda: cm)
    ex = StrategyExecutor.__new__(StrategyExecutor)

    with pytest.raises(ValueError, match="invalid native fill timestamp"):
        ex._record_fill(3106, 4524.7, 1, "not-a-time")

    db.execute.assert_not_called()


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
