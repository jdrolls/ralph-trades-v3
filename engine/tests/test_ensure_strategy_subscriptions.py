"""Tests for _ensure_strategy_subscriptions (issue #222 / V4.1.39 / PR #233).

Coverage check that re-subscribes IBKR bars for strategies whose
subscription failed transiently (qualify-contract failure, IBKR mid-
reconnect, ibkr_no_bars branch). Uses the StrategyExecutor.__new__()
bypass pattern from test_live_executor_news_gate.py to test the method
without invoking broker constructors.

Pins behaviors per PR #233 test-analyzer review:
  - Empty strategies list → early return, no md_feed access
  - All required instruments ready → no subscribe calls
  - Missing instrument → exactly one subscribe call for that id
  - subscribe_instrument returns False → loop continues for remaining
    missing (will retry next tick)
  - subscribe_instrument raises → caught, loop continues
  - md_feed missing is_ready → AttributeError caught, early return
  - required set uses strategy.instrument_id NOT live_instrument_id
    (gotcha #19 pin)
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


@pytest.fixture
def executor() -> StrategyExecutor:
    """Build a StrategyExecutor without invoking broker constructors."""
    return StrategyExecutor.__new__(StrategyExecutor)


def _strat(instrument_id: str, live_instrument_id: str | None = None) -> SimpleNamespace:
    """Build a LiveStrategy-shaped proxy. live_instrument_id defaults to base."""
    return SimpleNamespace(
        id=1,
        instrument_id=instrument_id,
        live_instrument_id=live_instrument_id or instrument_id,
    )


def _make_md_feed(ready_set: set[str], subscribe_result: bool = True,
                  subscribe_raises: Exception | None = None) -> MagicMock:
    """Build an md_feed stub with is_ready and subscribe_instrument."""
    feed = MagicMock()
    feed.is_ready = lambda i: i in ready_set
    if subscribe_raises:
        feed.subscribe_instrument = AsyncMock(side_effect=subscribe_raises)
    else:
        feed.subscribe_instrument = AsyncMock(return_value=subscribe_result)
    return feed


def _run(coro):
    return asyncio.run(coro)


def test_empty_strategies_early_returns(executor):
    """No enabled strategies → no md_feed touch, no subscribe call."""
    executor.strategies = []
    executor.md_feed = MagicMock()
    executor.md_feed.is_ready = MagicMock(side_effect=AssertionError("should not be called"))
    _run(executor._ensure_strategy_subscriptions())
    executor.md_feed.is_ready.assert_not_called()


def test_all_ready_no_subscribe(executor):
    """All required instruments ready → no subscribe call (idempotent)."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set={"ES.v.0", "NQ.v.0"})
    executor.md_feed = feed
    _run(executor._ensure_strategy_subscriptions())
    feed.subscribe_instrument.assert_not_called()


def test_missing_instrument_subscribes(executor):
    """One required instrument not ready → exactly one subscribe call."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set={"ES.v.0"})  # NQ.v.0 missing
    executor.md_feed = feed
    _run(executor._ensure_strategy_subscriptions())
    feed.subscribe_instrument.assert_awaited_once_with("NQ.v.0")


def test_subscribe_false_loop_continues(executor):
    """subscribe_instrument returns False for one → other still attempted."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0"), _strat("M2K.v.0")]
    feed = _make_md_feed(ready_set=set(), subscribe_result=False)
    executor.md_feed = feed
    _run(executor._ensure_strategy_subscriptions())
    # All 3 should have been attempted despite each returning False
    assert feed.subscribe_instrument.await_count == 3
    awaited = {call.args[0] for call in feed.subscribe_instrument.await_args_list}
    assert awaited == {"ES.v.0", "NQ.v.0", "M2K.v.0"}


def test_subscribe_raises_loop_continues(executor):
    """subscribe_instrument raises → caught, loop continues for remaining."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set(), subscribe_raises=RuntimeError("ibkr_boom"))
    executor.md_feed = feed
    # Should NOT raise out of the executor's reload loop.
    _run(executor._ensure_strategy_subscriptions())
    assert feed.subscribe_instrument.await_count == 2


def test_md_feed_missing_is_ready_bails_cleanly(executor):
    """md_feed without is_ready → AttributeError caught, early return."""
    executor.strategies = [_strat("ES.v.0")]
    # md_feed without is_ready attribute → AttributeError when accessed
    feed = SimpleNamespace()  # no is_ready
    executor.md_feed = feed
    # Should NOT raise.
    _run(executor._ensure_strategy_subscriptions())


def test_uses_instrument_id_not_live_instrument_id(executor):
    """Gotcha #19 pin: subscribe uses base (ES.v.0), not micro (MES.v.0)."""
    # ES strategy that trades the MES micro
    executor.strategies = [_strat("ES.v.0", live_instrument_id="MES.v.0")]
    feed = _make_md_feed(ready_set=set())
    executor.md_feed = feed
    _run(executor._ensure_strategy_subscriptions())
    feed.subscribe_instrument.assert_awaited_once_with("ES.v.0")
    # Critically: NEVER called with the micro form
    awaited = {call.args[0] for call in feed.subscribe_instrument.await_args_list}
    assert "MES.v.0" not in awaited
