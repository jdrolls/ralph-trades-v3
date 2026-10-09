from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


def _make_strategy_for_overlap(action_quantity: int = 2) -> SimpleNamespace:
    return SimpleNamespace(
        id=97,
        winner_name="Turbo Giant",
        strategy_type_id="donchian",
        instrument_id="YM.v.0",
        live_instrument_id=None,
        broker_account_name="SimCT-Apex-2",
        follower_accounts=["APEX2573690000055"],
        tick_size=1.0,
        contract_size=action_quantity,
        live_quantity=None,
        parameters={"sl_ticks": 5, "tp_ticks": 174},
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        _last_entry_bar_time=None,
        # Fields read by the dispatch chokepoint (#553 real-account flag and
        # the Apex intraday-eval telemetry predicate). Bench-seat defaults,
        # mirroring the LiveStrategy dataclass defaults.
        has_real_prop_account=False,
        real_firm=None,
        real_account_status=None,
        real_apex_trail_type=None,
        daily_pnl=0.0,
        unrealized_pnl=0.0,
        daily_loss_limit=None,
        # #1943/#2134 dispatch-boundary state (bench seat, no live quarantine).
        role="bench",
        authorization_revision=0,
        configuration_fingerprint="",
        orphan_quarantined_at=None,
        current_execution_intent_id=None,
    )


def _make_executor_for_overlap() -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = []
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._failure_recovery_until = {}
    ex._daily_rejections = {}
    ex._daily_rejection_date = None
    ex._pending_orders = []
    ex._suppressed_today = []
    bar_df = pd.DataFrame(
        [{"Open": 49750.0, "High": 49768.0, "Low": 49742.0, "Close": 49750.0}]
    )
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=bar_df))
    ex._execute_crosstrade = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=12345)
    )
    ex._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=0)
    )
    ex._check_firm_news_lockout = MagicMock(return_value=None)
    ex._save_strategy_state = MagicMock(return_value=None)
    ex._record_order = MagicMock(return_value=1)
    ex._fast_poll_after_send = AsyncMock(return_value=None)
    ex._record_news_suppression = MagicMock(return_value=None)
    ex._notify_trade = AsyncMock(return_value=None)
    # #2134 dispatch chokepoint: a registered, fresh dispatcher lease and the
    # durable pre-send writes (unconfirmed-entry quarantine claim + dispatch
    # reservation) are DB-backed; stub them as succeeding so the test reaches
    # the broker boundary it actually asserts on. The gates themselves are
    # covered by tests/test_2134_dispatch_reservations.py.
    ex._dispatcher_registered = True
    ex._dispatcher_lease_ok_at = time.monotonic()
    ex._quarantine_unconfirmed_entry = MagicMock(return_value=True)
    ex._unwind_unconfirmed_entry_quarantine = MagicMock(return_value=None)
    ex._reserve_entry_dispatch = MagicMock(return_value=True)
    ex._shadow_execution_ledger = MagicMock(side_effect=RuntimeError("no ledger in unit test"))
    # Post-send background watchers (#1854/#2020/#2122) — not under test here.
    ex._sl_overlap_flatten_pending = set()
    ex._sl_overlap_tasks = set()
    ex._sl_overlap_flatten_after_fill = AsyncMock(return_value=None)
    ex._copy_entry_reject_watchers = set()
    ex._watch_async_copy_entry_reject = AsyncMock(return_value=None)
    ex._spawn_copy_follower_watchers = MagicMock(return_value=None)
    ex._async_sl_reject_watchers = set()
    ex._watch_async_sl_reject = AsyncMock(return_value=None)
    return ex


@pytest.mark.asyncio
async def test_sl_bar_overlap_buy_no_longer_skips(caplog):
    ex = _make_executor_for_overlap()
    strat = _make_strategy_for_overlap()
    signal = {
        "action": "Buy",
        "reason": "test_entry_long",
        "_bar_time": "2026-05-18 13:45:00",
    }

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, signal)

    assert ex._execute_crosstrade.await_count == 1, (
        "V4.1.43 regression: signal-bar SL overlap still causes skip; broker "
        "dispatch never reached. Expected the overlap to fall through to broker "
        "now that backtest fidelity is restored."
    )
    overlap_logs = [
        record
        for record in caplog.records
        if "sl_bar_overlap_observed" in record.getMessage()
    ]
    assert overlap_logs, "missing the new INFO observability marker"
    assert all(record.levelno == logging.INFO for record in overlap_logs)
    assert "sl_bar_overlap_skip" not in caplog.text, (
        "old WARNING skip marker should be gone"
    )


@pytest.mark.asyncio
async def test_sl_bar_overlap_sell_no_longer_skips(caplog):
    ex = _make_executor_for_overlap()
    strat = _make_strategy_for_overlap()
    signal = {
        "action": "Sell",
        "reason": "test_entry_short",
        "_bar_time": "2026-05-18 13:45:00",
    }

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, signal)

    assert ex._execute_crosstrade.await_count == 1
    overlap_logs = [
        record
        for record in caplog.records
        if "sl_bar_overlap_observed" in record.getMessage()
    ]
    assert overlap_logs, "missing the new INFO observability marker"
    assert all(record.levelno == logging.INFO for record in overlap_logs)
    assert "sl_bar_overlap_skip" not in caplog.text
