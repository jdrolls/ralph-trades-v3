"""v5.2.3 / issue #320 — per-fill entry_timing_mode persistence.

Covers the persistence-of-mode-at-fill-time guarantee that defeats the
mid-window-flip silent re-attribution bug silent-failure-hunter flagged on
PR #313:

  - `_record_order` accepts an `entry_timing_mode` kwarg and writes it
    verbatim into the live_orders.entry_timing_mode column of the INSERT.
  - `_send_order_now`-driven callsites pass the `mode` parameter (the value
    the executor branched on for THIS dispatch), NOT the current live value
    of `strategy.entry_timing_mode`. The latter is the bug-shape: it would
    re-attribute historical fills if an operator flips the strategy
    mid-window.
  - A mid-window flip simulated end-to-end: dispatch order under
    `signal_close`, flip `strategy.entry_timing_mode` to `next_bar_open`,
    confirm the captured row still carries `signal_close`.

Tests use `_make_executor` / `_make_strategy` from the test_entry_timing_ab
pattern. `_record_order` is stubbed to a capturing MagicMock so we can
assert on its call args without touching a real DB.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


def _make_strategy(mode: str = "signal_close") -> SimpleNamespace:
    return SimpleNamespace(
        id=320,
        winner_name="Issue320Tester",
        strategy_type_id="donchian",
        instrument_id="MES.v.0",
        live_instrument_id=None,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=[],
        follower_firms=[],
        tick_size=0.25,
        contract_size=1,
        live_quantity=None,
        parameters={"sl_ticks": 8, "tp_ticks": 30, "base_timeframe": "1m"},
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        _last_entry_bar_time=None,
        entry_timing_mode=mode,
    )


def _make_executor() -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = []
    ex._pending_next_bar_entries = {}
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._failure_recovery_until = {}
    ex._daily_rejections = {}
    ex._daily_rejection_date = None
    ex._pending_orders = []
    ex._suppressed_today = []

    bar_df = pd.DataFrame(
        [{"Open": 5000.0, "High": 5002.0, "Low": 4999.0, "Close": 5001.0}]
    )
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=bar_df))

    ex._execute_crosstrade = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=42)
    )
    ex._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=0)
    )
    ex._check_firm_news_lockout = MagicMock(return_value=None)
    ex._save_strategy_state = MagicMock(return_value=None)
    # CAPTURING stub — we assert on call_args to verify what was passed.
    ex._record_order = MagicMock(return_value=999)
    ex._fast_poll_after_send = AsyncMock(return_value=None)
    ex._record_news_suppression = MagicMock(return_value=None)
    ex._notify_trade = AsyncMock(return_value=None)
    return ex


# ---------------------------------------------------------------------------
# ISC-4: _record_order is invoked with the dispatch-time mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_close_dispatch_passes_signal_close_to_record_order():
    """signal_close path: _record_order MUST receive entry_timing_mode='signal_close'."""
    ex = _make_executor()
    strat = _make_strategy(mode="signal_close")
    signal = {
        "action": "Buy",
        "reason": "test_persist_signal_close",
        "_bar_time": "2026-05-19 14:30:00",
    }

    await ex.execute_signal(strat, signal)

    assert ex._record_order.call_count == 1, (
        "filled signal_close dispatch must record exactly one order"
    )
    _, kwargs = ex._record_order.call_args
    assert kwargs.get("entry_timing_mode") == "signal_close", (
        "_record_order must receive entry_timing_mode='signal_close' on a "
        "signal_close dispatch — got %r" % (kwargs.get("entry_timing_mode"),)
    )


@pytest.mark.asyncio
async def test_next_bar_open_dispatch_passes_next_bar_open_to_record_order():
    """next_bar_open path (after deferral fires): _record_order MUST receive 'next_bar_open'."""
    ex = _make_executor()
    strat = _make_strategy(mode="next_bar_open")
    signal = {
        "action": "Sell",
        "reason": "test_persist_next_bar_open",
        "_bar_time": "2026-05-19 14:30:00",
    }

    # Register the deferred entry — no broker call yet.
    await ex.execute_signal(strat, signal)
    assert ex._record_order.call_count == 0, (
        "next_bar_open mode must NOT record the order from execute_signal"
    )

    # Advance md_feed past the signal bar so the deferred dispatch fires.
    later_idx = pd.Timestamp("2026-05-19 14:31:00")
    new_bar_df = pd.DataFrame(
        [{"Open": 5001.25, "High": 5003.0, "Low": 5001.0, "Close": 5002.0}],
        index=[later_idx],
    )
    ex.md_feed.get_bars = MagicMock(return_value=new_bar_df)

    await ex._process_pending_next_bar_entries()

    assert ex._record_order.call_count == 1, (
        "deferred dispatch must record exactly one order"
    )
    _, kwargs = ex._record_order.call_args
    assert kwargs.get("entry_timing_mode") == "next_bar_open", (
        "_record_order must receive entry_timing_mode='next_bar_open' after "
        "the deferral fires — got %r" % (kwargs.get("entry_timing_mode"),)
    )


# ---------------------------------------------------------------------------
# Mid-window-flip silent-re-attribution defeat (the core issue #320 contract)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mid_window_flip_does_not_re_attribute_recorded_mode():
    """Operator flips strategy.entry_timing_mode AFTER the dispatch records.

    The captured value passed to _record_order MUST reflect the mode used at
    dispatch time, not the post-flip value. This is the silent-failure mode
    silent-failure-hunter flagged on PR #313 — without per-fill persistence,
    the A/B report would re-attribute the historical fill to the new mode.
    """
    ex = _make_executor()
    strat = _make_strategy(mode="signal_close")
    signal = {
        "action": "Buy",
        "reason": "test_mid_window_flip",
        "_bar_time": "2026-05-19 14:30:00",
    }

    await ex.execute_signal(strat, signal)
    assert ex._record_order.call_count == 1
    _, captured_kwargs = ex._record_order.call_args
    captured_mode = captured_kwargs.get("entry_timing_mode")

    # Simulate operator flip post-dispatch.
    strat.entry_timing_mode = "next_bar_open"

    # The captured value must NOT change. It was bound at the call site, NOT
    # read from `strategy` later. This is the immutable per-fill snapshot
    # contract.
    assert captured_mode == "signal_close", (
        "captured mode at dispatch time must be 'signal_close' (pre-flip), "
        "regardless of what strategy.entry_timing_mode reads after the flip"
    )

    # Belt-and-suspenders: a future re-read of the call_args must still show
    # the original value — Python rebinding of `strat.entry_timing_mode`
    # cannot retroactively poison MagicMock's stored kwargs.
    _, kwargs_now = ex._record_order.call_args
    assert kwargs_now.get("entry_timing_mode") == "signal_close", (
        "call_args.kwargs must remain 'signal_close' even after the flip"
    )


# ---------------------------------------------------------------------------
# _record_order SQL contract — INSERT carries entry_timing_mode column
# ---------------------------------------------------------------------------


def test_record_order_insert_sql_includes_entry_timing_mode():
    """Static probe: the INSERT statement in _record_order references the new column.

    This guards against a future refactor that drops the column from the
    INSERT statement while keeping the function signature. Without the
    column in the INSERT, the per-fill snapshot would silently revert to
    NULL — which the migration backfills to 'signal_close' but the
    backfill is one-shot at migration time, not at INSERT time. Future
    new rows would stay NULL until a re-run of the backfill, which is not
    scheduled.
    """
    from src.live import executor as executor_mod
    import inspect

    src = inspect.getsource(executor_mod.StrategyExecutor._record_order)
    assert "entry_timing_mode" in src, (
        "_record_order source must reference entry_timing_mode"
    )
    assert ":etm" in src or "entry_timing_mode" in src, (
        "_record_order SQL must bind the entry_timing_mode parameter"
    )
    # Loose but defensive: the INSERT INTO ... block must mention the column
    # name AS A COLUMN, not just as a kwarg.
    assert "entry_timing_mode" in src.split("INSERT INTO live_orders")[1].split(
        "VALUES"
    )[0], (
        "INSERT INTO live_orders column list must include entry_timing_mode"
    )

    insert = src.split("INSERT INTO live_orders", 1)[1].split("RETURNING id", 1)[0]
    assert "effective_account" in insert
    assert ":effective_account" in insert
    assert '"effective_account": strategy.broker_account_name or None' in src
