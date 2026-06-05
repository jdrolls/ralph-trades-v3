"""Issue #461/#459 regression coverage for entry-fill price resolution.

The old #453 validator left suspect CrossTrade entry prices pending. For #461
and the #459 late-fill case, detected real broker positions must be booked and
exit-managed. This file keeps the old regression target name but now pins the
resolver and booking sites instead of the deleted leave-pending helpers.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.live.executor import StrategyExecutor


# NOTE: deliberately NO `import pandas as pd`. A sibling test
# (test_bar_export_alert.py) stubs ``sys.modules["pandas"] = MagicMock()`` at
# import time; under alphabetical collection that runs before this file, so a
# real DataFrame fixture would become a MagicMock and silently flip the
# resolver's no-mark fallback (graduated sibling-pollution gotcha). The resolver
# only touches ``bars.empty`` and ``bars.iloc[-1]["Close"]``, so a faithful fake
# of exactly that interface keeps the test order-independent AND true to the
# real consumer's access pattern.
class _FakeIloc:
    def __init__(self, close):
        self._close = close

    def __getitem__(self, idx):  # iloc[-1] -> a row mapping
        return {"Close": self._close}


class _FakeBars:
    def __init__(self, close):
        self.empty = close is None
        self.iloc = _FakeIloc(close)


def _executor():
    return StrategyExecutor.__new__(StrategyExecutor)


def _strategy(sl_ticks=63, tick_size=0.1, instrument_id="GC.v.0"):
    return SimpleNamespace(
        id=243,
        instrument_id=instrument_id,
        broker_account_name="SimCT-Apex-3",
        parameters={"sl_ticks": sl_ticks},
        tick_size=tick_size,
        point_value=100.0,
        strategy_type_id="donchian",
        follower_accounts=None,
        contract_symbol=None,
        live_instrument_id=None,
        session=None,
    )


def _mark_feed(close):
    feed = MagicMock()
    feed.get_bars.return_value = _FakeBars(close)
    return feed


def _pending(strategy):
    return {
        "strategy": strategy,
        "instrument": "GC.v.0",
        "order_db_id": 1,
        "placed_at": datetime.utcnow(),
        "quantity": -1,
        "action": "Sell",
    }


def _wire_entry_resolution(ex, mark=4460.0, broker_price=0.0):
    ex.md_feed = _mark_feed(mark)
    ex._lookup_broker_entry_fill_price = MagicMock(return_value=broker_price)
    ex._record_rejection_event = MagicMock()


def test_resolver_tags_suspect_ct_but_returns_bookable_price():
    ex = _executor()
    _wire_entry_resolution(ex, mark=4460.0, broker_price=0.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4427.40,
        instrument="GC.v.0",
        account="SimCT-Apex-3",
        action="Sell",
        placed_at=datetime.utcnow(),
    )

    assert out == (4427.40, "ct_suspect")
    ex._record_rejection_event.assert_called_once()


def test_resolver_accepts_within_band_ct_without_audit():
    ex = _executor()
    _wire_entry_resolution(ex, mark=4460.0, broker_price=0.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4461.0,
        instrument="GC.v.0",
        account="SimCT-Apex-3",
        action="Sell",
        placed_at=datetime.utcnow(),
    )

    assert out == (4461.0, "ct")
    ex._record_rejection_event.assert_not_called()


def test_resolver_prefers_broker_fill_when_available():
    ex = _executor()
    _wire_entry_resolution(ex, mark=4460.0, broker_price=4430.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4460.0,
        instrument="GC.v.0",
        account="SimCT-Apex-3",
        action="Sell",
        placed_at=datetime.utcnow(),
    )

    assert out == (4430.0, "broker")
    ex._record_rejection_event.assert_called_once()


def test_resolver_fails_open_to_ct_on_feed_gap():
    ex = _executor()
    _wire_entry_resolution(ex, mark=None, broker_price=0.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4427.40,
        instrument="GC.v.0",
        account="SimCT-Apex-3",
        action="Sell",
        placed_at=datetime.utcnow(),
    )

    assert out == (4427.40, "ct")
    ex._record_rejection_event.assert_not_called()


def _fast_poll_executor(avg_price, mark=4460.0, broker_price=0.0):
    ex = _executor()
    _wire_entry_resolution(ex, mark=mark, broker_price=broker_price)
    ct = MagicMock()
    ct.get_positions = AsyncMock(
        return_value=[SimpleNamespace(instrument="GC", avg_price=avg_price)]
    )
    ex.ct_trader = ct
    ex._create_position = MagicMock()
    ex._record_fill = MagicMock()
    ex._update_order_fill = MagicMock()
    ex._lookup_broker_fill_time = MagicMock(return_value="")
    ex._try_save_bracket_order_ids = AsyncMock()
    ex._notify_suspect_fill_booked = AsyncMock()
    ex._consecutive_failures = {}
    return ex


@patch("asyncio.sleep", new=AsyncMock())
async def test_fast_poll_books_suspect_ct_price_as_ct_suspect():
    ex = _fast_poll_executor(avg_price=4427.40)
    strategy = _strategy()
    pending = _pending(strategy)
    ex._pending_orders = [pending]

    await ex._fast_poll_after_send(pending)

    ex._create_position.assert_called_once_with(strategy, pending, 4427.40)
    ex._record_fill.assert_called_once_with(1, 4427.40, -1)
    assert pending not in ex._pending_orders
    ex._record_rejection_event.assert_called_once()
    # #461: a booked suspect fill pages the operator.
    ex._notify_suspect_fill_booked.assert_awaited_once()


@patch("asyncio.sleep", new=AsyncMock())
async def test_fast_poll_books_broker_price_when_nt_entry_fill_present():
    ex = _fast_poll_executor(avg_price=4460.0, broker_price=4430.0)
    strategy = _strategy()
    pending = _pending(strategy)
    ex._pending_orders = [pending]

    await ex._fast_poll_after_send(pending)

    ex._create_position.assert_called_once_with(strategy, pending, 4430.0)
    ex._record_fill.assert_called_once_with(1, 4430.0, -1)
    assert pending not in ex._pending_orders
    # Booking the REAL broker price is not suspect — no operator page.
    ex._notify_suspect_fill_booked.assert_not_awaited()


def _check_fills_executor(positions_side_effect, mark=4460.0, broker_price=0.0):
    ex = _executor()
    _wire_entry_resolution(ex, mark=mark, broker_price=broker_price)
    ct = MagicMock()
    ct.get_positions = AsyncMock(side_effect=positions_side_effect)
    ex.ct_trader = ct
    ex._create_position = MagicMock()
    ex._record_fill = MagicMock()
    ex._update_order_fill = MagicMock()
    ex._lookup_broker_fill_time = MagicMock(return_value="")
    ex._try_save_bracket_order_ids = AsyncMock()
    ex._try_nt_execution_recovery = MagicMock(return_value=False)
    ex._try_nt_entry_only_recovery = MagicMock(return_value=False)
    ex._mark_order_discarded = MagicMock()
    ex._notify_suspect_fill_booked = AsyncMock()
    # _check_fills_crosstrade unconditionally ends with _update_position_prices(),
    # which opens a real DB connection. Mock it so the booking-site assertions
    # stay hermetic (mirrors the fast-poll tests, which never reach it).
    ex._update_position_prices = AsyncMock()
    ex._consecutive_failures = {}
    ex.strategies = []
    return ex


async def test_regular_poll_books_suspect_ct_price_and_resolves_pending():
    strategy = _strategy()
    pending = _pending(strategy)
    ex = _check_fills_executor([[SimpleNamespace(instrument="GC", avg_price=4427.40)]])
    ex._pending_orders = [pending]

    await ex._check_fills_crosstrade()

    ex._create_position.assert_called_once_with(strategy, pending, 4427.40)
    assert pending not in ex._pending_orders
    ex._record_rejection_event.assert_called_once()
    ex._notify_suspect_fill_booked.assert_awaited_once()


async def test_late_fill_books_suspect_real_position_instead_of_leaving_pending():
    strategy = _strategy()
    pending = _pending(strategy)
    pending["placed_at"] = datetime.utcnow() - timedelta(seconds=61)
    ex = _check_fills_executor(
        [[], [SimpleNamespace(instrument="GC", avg_price=4427.40)]]
    )
    ex._pending_orders = [pending]

    await ex._check_fills_crosstrade()

    ex._create_position.assert_called_once_with(strategy, pending, 4427.40)
    assert pending not in ex._pending_orders
    ex._mark_order_discarded.assert_not_called()
    ex._record_rejection_event.assert_called_once()
    # #459: the most-urgent suspect case (confirmed-real late position) pages loudly.
    ex._notify_suspect_fill_booked.assert_awaited_once()
