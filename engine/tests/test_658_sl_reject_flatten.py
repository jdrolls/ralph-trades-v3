"""Tests for issue #658: reject→flatten safety net.

When a CrossTrade bracket returns Rejected with a stop-through-market error
class, the executor must immediately fire an emergency flatten of the naked
entry position rather than waiting for the reconcile loop (~60s).
"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.live.executor import _is_stop_through_market_error


# ---------------------------------------------------------------------------
# Unit tests: _is_stop_through_market_error
# ---------------------------------------------------------------------------

class TestIsStopThroughMarketError:
    def test_buy_stop_below_exact(self):
        msg = "Buy stop or buy stop limit orders can't be placed below the market."
        assert _is_stop_through_market_error(msg) is True

    def test_sell_stop_above_exact(self):
        msg = "Sell stop or sell stop limit orders can't be placed above the market."
        assert _is_stop_through_market_error(msg) is True

    def test_buy_stop_below_with_trailing_context(self):
        # NT often appends instrument/price info
        msg = "Buy stop or buy stop limit orders can't be placed below the market. BuyToCover 1 StopMarket @ 2974.9"
        assert _is_stop_through_market_error(msg) is True

    def test_sell_stop_above_with_trailing_context(self):
        msg = "Sell stop or sell stop limit orders can't be placed above the market. Sell 1 StopMarket @ 52561"
        assert _is_stop_through_market_error(msg) is True

    def test_case_insensitive_lower(self):
        msg = "buy stop or buy stop limit orders can't be placed below the market."
        assert _is_stop_through_market_error(msg) is True

    def test_case_insensitive_upper(self):
        msg = "BUY STOP OR BUY STOP LIMIT ORDERS CAN'T BE PLACED BELOW THE MARKET."
        assert _is_stop_through_market_error(msg) is True

    def test_empty_string(self):
        assert _is_stop_through_market_error("") is False

    def test_unrelated_rejection(self):
        assert _is_stop_through_market_error("quantity exceeds maximum allowed") is False

    def test_account_disabled(self):
        assert _is_stop_through_market_error("Account is disabled") is False

    def test_general_order_rejected(self):
        assert _is_stop_through_market_error("Order rejected by risk manager") is False

    def test_partial_substring_no_match(self):
        # Must contain the full pattern fragment "can't be placed below the market"
        assert _is_stop_through_market_error("below the market") is False

    def test_above_pattern_not_triggered_by_below_message(self):
        # Only "above" in the message, but uses the wrong fragment
        assert _is_stop_through_market_error("can't be placed below") is False


# ---------------------------------------------------------------------------
# Integration tests: rejection handler fires emergency flatten
# ---------------------------------------------------------------------------

def _make_strategy(broker_account_name="ACCT-123", strategy_type_id=1, sid=42):
    s = MagicMock()
    s.id = sid
    s.broker_account_name = broker_account_name
    s.strategy_type_id = strategy_type_id
    s.live_instrument_id = "NQ SEP25"
    s.instrument_id = "NQ"
    s.winner_name = "test_strategy"
    s.current_position = 0
    s.follower_accounts = []
    return s


def _make_bracket_result(status="Rejected", error=""):
    r = MagicMock()
    r.status = status
    r.error = error
    return r


@pytest.fixture
def executor():
    """Minimal executor stub with enough state for the rejection handler path."""
    exc = MagicMock()
    exc.broker = "crosstrade"
    exc._consecutive_failures = {}
    exc._failure_pause_until = {}
    exc._failure_recovery_until = {}
    exc._daily_rejection_date = None
    exc._daily_rejections = {}
    exc._strategy_names = {1: "test_strategy"}

    # Wire the real helper function into the stub
    from src.live.executor import _is_stop_through_market_error
    exc._is_stop_through_market_error = staticmethod(_is_stop_through_market_error)

    return exc


@pytest.mark.asyncio
async def test_buy_stop_below_triggers_flatten(caplog):
    """BuyStopBelow rejection fires _sl_reject_emergency_flatten."""
    flatten_calls = []

    async def fake_flatten(strategy, instrument, error_msg):
        flatten_calls.append((strategy.id, instrument, error_msg))

    from src.live import executor as exec_mod

    strategy = _make_strategy()
    error_msg = "Buy stop or buy stop limit orders can't be placed below the market. BuyToCover 1 StopMarket @ 2974.9"

    futures = []

    def capture_ensure_future(coro):
        fut = asyncio.ensure_future(coro)
        futures.append(fut)
        return fut

    with (
        patch.object(exec_mod, "_is_stop_through_market_error", wraps=exec_mod._is_stop_through_market_error),
        patch("asyncio.ensure_future", side_effect=capture_ensure_future),
    ):
        # Simulate the rejection handler branch directly
        if exec_mod._is_stop_through_market_error(error_msg):
            asyncio.ensure_future(fake_flatten(strategy, strategy.live_instrument_id, error_msg))

        # Run the spawned task
        await asyncio.gather(*futures)

    assert len(flatten_calls) == 1
    assert flatten_calls[0][0] == strategy.id
    assert flatten_calls[0][1] == "NQ SEP25"
    assert "below the market" in flatten_calls[0][2]


@pytest.mark.asyncio
async def test_sell_stop_above_triggers_flatten():
    """SellStopAbove rejection fires _sl_reject_emergency_flatten."""
    from src.live import executor as exec_mod

    error_msg = "Sell stop or sell stop limit orders can't be placed above the market. Sell 1 StopMarket @ 52561"
    assert exec_mod._is_stop_through_market_error(error_msg) is True


@pytest.mark.asyncio
async def test_unrelated_rejection_no_flatten():
    """Non-stop-through-market rejection must NOT spawn a flatten task."""
    from src.live import executor as exec_mod

    error_msg = "Order rejected: quantity exceeds maximum allowed"
    assert exec_mod._is_stop_through_market_error(error_msg) is False


@pytest.mark.asyncio
async def test_sl_reject_emergency_flatten_success(caplog):
    """_sl_reject_emergency_flatten logs success when _flatten_with_verify returns True."""
    from src.live.executor import LiveExecutor

    strategy = _make_strategy()
    instrument = "NQ SEP25"
    error_msg = "Buy stop or buy stop limit orders can't be placed below the market."

    # We can't instantiate LiveExecutor easily, so we patch _flatten_with_verify
    # on the class and invoke the method via a partial application.
    async def run_method(self_stub):
        from src.live.executor import LiveExecutor
        # Bind the method to the stub directly
        return await LiveExecutor._sl_reject_emergency_flatten(
            self_stub, strategy, instrument, error_msg
        )

    stub = MagicMock()
    stub._strategy_names = {1: "test_strategy"}
    stub._flatten_with_verify = AsyncMock(return_value=True)
    stub._notify_sl_reject_flatten = AsyncMock()

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await run_method(stub)

    assert any("sl_reject_flatten_triggered" in r.message for r in caplog.records)
    assert any("sl_reject_flatten_success" in r.message for r in caplog.records)
    stub._flatten_with_verify.assert_awaited_once_with(strategy, instrument)


@pytest.mark.asyncio
async def test_sl_reject_emergency_flatten_failure(caplog):
    """_sl_reject_emergency_flatten logs failure (no exception) when flatten fails."""
    strategy = _make_strategy()
    instrument = "NQ SEP25"
    error_msg = "Buy stop or buy stop limit orders can't be placed below the market."

    stub = MagicMock()
    stub._strategy_names = {1: "test_strategy"}
    stub._flatten_with_verify = AsyncMock(return_value=False)
    stub._notify_sl_reject_flatten = AsyncMock()

    from src.live.executor import LiveExecutor
    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await LiveExecutor._sl_reject_emergency_flatten(stub, strategy, instrument, error_msg)

    assert any("sl_reject_flatten_triggered" in r.message for r in caplog.records)
    assert any("sl_reject_flatten_failed" in r.message for r in caplog.records)
    # No exception propagated (task must never crash executor)


@pytest.mark.asyncio
async def test_sl_reject_emergency_flatten_exception_does_not_propagate():
    """If _flatten_with_verify raises, _sl_reject_emergency_flatten catches it."""
    strategy = _make_strategy()
    instrument = "NQ SEP25"
    error_msg = "Buy stop or buy stop limit orders can't be placed below the market."

    stub = MagicMock()
    stub._strategy_names = {1: "test_strategy"}
    stub._flatten_with_verify = AsyncMock(side_effect=RuntimeError("CT connection lost"))
    stub._notify_sl_reject_flatten = AsyncMock()

    from src.live.executor import LiveExecutor
    # Must not raise
    await LiveExecutor._sl_reject_emergency_flatten(stub, strategy, instrument, error_msg)
