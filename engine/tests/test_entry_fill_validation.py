"""Issue #453 — validate CrossTrade entry fill price against the IBKR mark.

The fast-poll / regular CrossTrade poll books ``pos.avg_price`` from CrossTrade
REST ``/positions``. On 2026-06-03 that read returned GC ``4427.40`` (~34 pts off
the real ~4460 market) with no corroborating NinjaTrader execution, turning a
~$630 trade into a $3,440 phantom loss on a funded Apex account.

``StrategyExecutor._validate_entry_fill_price`` rejects any CT fill price that
deviates from the live IBKR mark by more than ``2 * sl_ticks`` (price), with a
0.5%-of-mark fallback when ``sl_ticks <= 0``. Rejected fills are NOT booked; the
order is left pending for re-poll. A within-band fill books unchanged.

Run in isolation (``pytest tests/test_entry_fill_validation.py``) — these tests
do not stub ``sys.modules`` and resolve real imports under the engine venv.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.live.executor import StrategyExecutor, _FILL_REJECT_ALERT_THRESHOLD


# NOTE: deliberately NO `import pandas as pd`. A sibling test
# (test_bar_export_alert.py) stubs ``sys.modules["pandas"] = MagicMock()`` at
# import time; under alphabetical collection that runs before this file, so a
# real DataFrame fixture would become a MagicMock and silently flip the
# fail-open path (graduated sibling-pollution gotcha). The validator only ever
# touches ``bars.empty`` and ``bars.iloc[-1]["Close"]``, so a faithful fake of
# exactly that interface keeps the test order-independent AND true to the
# real consumer's access pattern.
class _FakeIloc:
    def __init__(self, close):
        self._close = close

    def __getitem__(self, idx):  # iloc[-1] → a row mapping
        return {"Close": self._close}


class _FakeBars:
    def __init__(self, close):
        self.empty = close is None
        self.iloc = _FakeIloc(close)


def _executor():
    # __new__ skips the heavy __init__ wiring; we set only what each test needs.
    return StrategyExecutor.__new__(StrategyExecutor)


def _strategy(sl_ticks=63, tick_size=0.1, instrument_id="GC.v.0"):
    return SimpleNamespace(
        id=243,
        instrument_id=instrument_id,
        broker_account_name="SimCT-Apex-3",  # real (non-forward-test) → alerts fire
        parameters={"sl_ticks": sl_ticks},
        tick_size=tick_size,
        strategy_type_id="donchian",
        follower_accounts=None,
    )


def _mark_feed(close):
    """md_feed mock whose get_bars returns a 1-row bars frame with the given Close.

    Uses _FakeBars (not pandas) so the test is immune to sibling sys.modules
    pollution of the pandas module; mirrors the exact .empty / .iloc[-1]["Close"]
    interface the validator reads.
    """
    feed = MagicMock()
    feed.get_bars.return_value = _FakeBars(close)
    return feed


# ── ISC-1..4: _validate_entry_fill_price unit behaviour ──────────────────────

def test_rejects_incident_case_gc_34pts_off():
    # ISC-1: GC fill 4427.40 vs mark 4460, sl_ticks 63, tick_size 0.1
    #        → band = 2*63*0.1 = 12.6, deviation = 32.6 > band → REJECT.
    ex = _executor()
    ex.md_feed = _mark_feed(4460.0)
    assert ex._validate_entry_fill_price(_strategy(), 4427.40, "GC.v.0") is False


def test_accepts_within_band_fill():
    # ISC-2: 4461 vs 4460 → deviation 1.0 < band 12.6 → ACCEPT.
    ex = _executor()
    ex.md_feed = _mark_feed(4460.0)
    assert ex._validate_entry_fill_price(_strategy(), 4461.0, "GC.v.0") is True


def test_band_boundary_accepts_inside_rejects_outside():
    # band = 2*63*0.1 = 12.6. Just inside accepts; just outside rejects.
    # (Exact-equality on tick floats is FP-meaningless, so probe either side.)
    ex = _executor()
    ex.md_feed = _mark_feed(4460.0)
    assert ex._validate_entry_fill_price(_strategy(), 4472.0, "GC.v.0") is True   # dev 12.0 < 12.6
    assert ex._validate_entry_fill_price(_strategy(), 4473.0, "GC.v.0") is False  # dev 13.0 > 12.6


def test_sl_ticks_zero_uses_pct_fallback_and_still_catches_corruption():
    # ISC-3: bracketless (sl_ticks 0) → band = 0.5% * 4460 = 22.3.
    ex = _executor()
    ex.md_feed = _mark_feed(4460.0)
    s = _strategy(sl_ticks=0)
    # 34-pt corruption (4427.40) > 22.3 → REJECT
    assert ex._validate_entry_fill_price(s, 4427.40, "GC.v.0") is False
    # a 10-pt move (< 22.3) → ACCEPT
    assert ex._validate_entry_fill_price(s, 4450.0, "GC.v.0") is True


def test_no_mark_fails_open_empty():
    # ISC-4: empty IBKR bars → fail-OPEN (return True), behaviour unchanged.
    ex = _executor()
    feed = MagicMock()
    feed.get_bars.return_value = _FakeBars(None)  # .empty is True
    ex.md_feed = feed
    assert ex._validate_entry_fill_price(_strategy(), 4427.40, "GC.v.0") is True


def test_no_mark_fails_open_on_exception():
    # ISC-4: get_bars raising → fail-OPEN (return True).
    ex = _executor()
    feed = MagicMock()
    feed.get_bars.side_effect = RuntimeError("feed down")
    ex.md_feed = feed
    assert ex._validate_entry_fill_price(_strategy(), 4427.40, "GC.v.0") is True


# ── ISC-6/7: fast-poll booking-site integration ──────────────────────────────

def _fast_poll_executor(avg_price, mark=4460.0):
    ex = _executor()
    ex.md_feed = _mark_feed(mark)
    ct = MagicMock()
    ct.get_positions = AsyncMock(
        return_value=[SimpleNamespace(instrument="GC", avg_price=avg_price)]
    )
    ex.ct_trader = ct
    # Booking helpers — spies; on the reject path none should be called.
    ex._create_position = MagicMock()
    ex._record_fill = MagicMock()
    ex._update_order_fill = MagicMock()
    ex._lookup_broker_fill_time = MagicMock(return_value="")
    ex._try_save_bracket_order_ids = AsyncMock()
    ex._notify_fill_reject_alert = AsyncMock()
    ex._consecutive_failures = {}
    return ex


def _pending(strategy):
    return {
        "strategy": strategy,
        "instrument": "GC.v.0",
        "order_db_id": 1,
        "placed_at": datetime.utcnow(),
        "quantity": -1,
        "action": "Sell",
    }


@patch("asyncio.sleep", new=AsyncMock())
async def test_fast_poll_rejects_suspect_fill_leaves_pending():
    # ISC-6: suspect CT avg_price (4427.40 vs mark 4460) → no booking, stays pending.
    ex = _fast_poll_executor(avg_price=4427.40)
    strategy = _strategy()
    pending = _pending(strategy)
    ex._pending_orders = [pending]

    await ex._fast_poll_after_send(pending)

    ex._create_position.assert_not_called()
    ex._record_fill.assert_not_called()
    assert pending in ex._pending_orders  # never claimed
    # 3 fast-poll ticks each reject → counter hits the alert threshold once.
    assert pending["fill_reject_count"] == _FILL_REJECT_ALERT_THRESHOLD
    ex._notify_fill_reject_alert.assert_awaited_once()


@patch("asyncio.sleep", new=AsyncMock())
async def test_fast_poll_books_within_band_fill():
    # ISC-7: within-band fill (4461 vs 4460) → books normally, pending removed.
    ex = _fast_poll_executor(avg_price=4461.0)
    strategy = _strategy()
    pending = _pending(strategy)
    ex._pending_orders = [pending]

    await ex._fast_poll_after_send(pending)

    ex._create_position.assert_called_once()
    assert pending not in ex._pending_orders  # claimed + booked
    ex._notify_fill_reject_alert.assert_not_called()


# ── ISC-8: repeated-rejection alert threshold ────────────────────────────────

async def test_handle_suspect_fill_alerts_once_at_threshold():
    ex = _executor()
    ex._notify_fill_reject_alert = AsyncMock()
    strategy = _strategy()
    pending = {}
    for _ in range(_FILL_REJECT_ALERT_THRESHOLD + 2):
        await ex._handle_suspect_fill(pending, strategy, "GC.v.0")
    # Fires once at the threshold; +2 more rejects do not re-fire until the
    # %12 cadence — so still exactly one alert across THRESHOLD+2 rejects.
    ex._notify_fill_reject_alert.assert_awaited_once()
    assert pending["fill_reject_count"] == _FILL_REJECT_ALERT_THRESHOLD + 2


async def test_handle_suspect_fill_real_position_alerts_immediately():
    # A confirmed-real unmanaged position is urgent → alert on the FIRST reject
    # (count==1), not at the transient threshold of 3.
    ex = _executor()
    ex._notify_fill_reject_alert = AsyncMock()
    strategy = _strategy()
    pending = {}
    await ex._handle_suspect_fill(pending, strategy, "GC.v.0", position_confirmed_real=True)
    ex._notify_fill_reject_alert.assert_awaited_once()
    # position_confirmed_real propagates to the notifier.
    _, kwargs = ex._notify_fill_reject_alert.await_args
    assert kwargs.get("position_confirmed_real") is True
    assert pending["fill_reject_count"] == 1


async def test_notify_fill_reject_alert_suppressed_on_forward_test_records_audit():
    # Forward-test (SimRalph-*) rows suppress the Telegram emit but still write
    # the audit row — mirrors _notify_rejection_alert (finding [82]).
    ex = _executor()
    ex._record_rejection_event = MagicMock()
    strategy = _strategy()
    strategy.broker_account_name = "SimRalph-16"  # forward-test prefix
    await ex._notify_fill_reject_alert(strategy, "GC.v.0", 3)
    ex._record_rejection_event.assert_called_once()
    _, kwargs = ex._record_rejection_event.call_args
    assert kwargs.get("action_taken") == "alert_skipped_forward_test"
    assert kwargs.get("event_type") == "suspect_fill"


# ── regular-poll + late-fill booking-site integration (the 2 untested sites) ──

def _check_fills_executor(positions_side_effect):
    ex = _executor()
    ex.md_feed = _mark_feed(4460.0)
    ct = MagicMock()
    ct.get_positions = AsyncMock(side_effect=positions_side_effect)
    ex.ct_trader = ct
    ex._create_position = MagicMock()
    ex._record_fill = MagicMock()
    ex._update_order_fill = MagicMock()
    ex._lookup_broker_fill_time = MagicMock(return_value="")
    ex._notify_fill_reject_alert = AsyncMock()
    ex.strategies = []  # exit-detection loop is a no-op
    return ex


def _check_strategy():
    s = _strategy()
    s.session = None  # session gate skipped
    return s


async def test_regular_poll_rejects_suspect_fill_leaves_pending():
    # Regular _check_fills_crosstrade entry site (~5114): suspect CT avg_price
    # → not booked, order stays pending.
    strategy = _check_strategy()
    pending = _pending(strategy)
    # get_positions returns a matching position with a suspect price.
    ex = _check_fills_executor([[SimpleNamespace(instrument="GC", avg_price=4427.40)]])
    ex._pending_orders = [pending]

    await ex._check_fills_crosstrade()

    ex._create_position.assert_not_called()
    assert pending in ex._pending_orders


async def test_late_fill_rejects_suspect_real_position_leaves_pending_and_alerts():
    # Late-fill site (~5176): >60s elapsed, no position on first poll, then a
    # REAL position appears at a suspect price on recheck → not booked, stays
    # pending, and the confirmed-real alert fires.
    strategy = _check_strategy()
    pending = _pending(strategy)
    pending["placed_at"] = datetime.utcnow() - timedelta(seconds=61)  # elapsed > 60
    # 1st get_positions: none (no entry yet) → 2nd (recheck): real suspect position.
    ex = _check_fills_executor(
        [[], [SimpleNamespace(instrument="GC", avg_price=4427.40)]]
    )
    ex._pending_orders = [pending]

    await ex._check_fills_crosstrade()

    ex._create_position.assert_not_called()
    assert pending in ex._pending_orders
    ex._notify_fill_reject_alert.assert_awaited_once()
    _, kwargs = ex._notify_fill_reject_alert.await_args
    assert kwargs.get("position_confirmed_real") is True
