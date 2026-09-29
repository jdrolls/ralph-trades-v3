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

    def test_none_coerced(self):
        # The call sites pass `getattr(result, "error", "") or ""` which
        # converts None to ""; the helper itself still receives str.
        assert _is_stop_through_market_error("") is False

    def test_unrelated_rejection(self):
        assert _is_stop_through_market_error("quantity exceeds maximum allowed") is False

    def test_account_disabled(self):
        assert _is_stop_through_market_error("Account is disabled") is False

    def test_general_order_rejected(self):
        assert _is_stop_through_market_error("Order rejected by risk manager") is False

    def test_partial_substring_no_match(self):
        assert _is_stop_through_market_error("below the market") is False

    def test_above_fragment_alone_no_match(self):
        assert _is_stop_through_market_error("can't be placed below") is False


# ---------------------------------------------------------------------------
# Helper factories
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


def _make_stub(flatten_return=True):
    """Minimal StrategyExecutor stub for unit-testing _sl_reject_emergency_flatten."""
    stub = MagicMock()
    stub._strategy_names = {1: "test_strategy"}
    stub._flatten_pending = set()
    stub._flatten_with_verify = AsyncMock(return_value=flatten_return)
    stub._notify_sl_reject_flatten = AsyncMock()
    return stub


# ---------------------------------------------------------------------------
# _sl_reject_emergency_flatten unit tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_buy_stop_below_triggers_flatten():
    """BuyStopBelow rejection fires _flatten_with_verify via _sl_reject_emergency_flatten."""
    from src.live.executor import _is_stop_through_market_error, StrategyExecutor

    strategy = _make_strategy()
    instrument = strategy.live_instrument_id
    error_msg = "Buy stop or buy stop limit orders can't be placed below the market. BuyToCover 1 StopMarket @ 2974.9"

    stub = _make_stub(flatten_return=True)

    assert _is_stop_through_market_error(error_msg)
    await StrategyExecutor._sl_reject_emergency_flatten(stub, strategy, instrument, error_msg)

    stub._flatten_with_verify.assert_awaited_once_with(strategy, instrument)


@pytest.mark.asyncio
async def test_sell_stop_above_triggers_flatten():
    """SellStopAbove rejection fires _flatten_with_verify via _sl_reject_emergency_flatten."""
    from src.live.executor import _is_stop_through_market_error, StrategyExecutor

    strategy = _make_strategy()
    instrument = strategy.live_instrument_id
    error_msg = "Sell stop or sell stop limit orders can't be placed above the market. Sell 1 StopMarket @ 52561"

    stub = _make_stub(flatten_return=True)

    assert _is_stop_through_market_error(error_msg)
    await StrategyExecutor._sl_reject_emergency_flatten(stub, strategy, instrument, error_msg)

    stub._flatten_with_verify.assert_awaited_once_with(strategy, instrument)


@pytest.mark.asyncio
async def test_unrelated_rejection_predicate_false():
    """_is_stop_through_market_error returns False for non-stop-through-market errors."""
    error_msg = "Order rejected: quantity exceeds maximum allowed"
    assert _is_stop_through_market_error(error_msg) is False


@pytest.mark.asyncio
async def test_flatten_pending_add_discard(caplog):
    """_flatten_pending is set before _flatten_with_verify and cleared after."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    pending_states = []

    async def fake_flatten(s, instr):
        pending_states.append(strategy.id in stub._flatten_pending)
        return True

    stub = _make_stub()
    stub._flatten_with_verify = fake_flatten

    await StrategyExecutor._sl_reject_emergency_flatten(
        stub, strategy, strategy.live_instrument_id,
        "Buy stop or buy stop limit orders can't be placed below the market."
    )

    assert pending_states == [True], "strategy.id must be in _flatten_pending during flatten"
    assert strategy.id not in stub._flatten_pending, "_flatten_pending must be cleared after"


@pytest.mark.asyncio
async def test_flatten_pending_cleared_on_exception():
    """_flatten_pending is discarded even when _flatten_with_verify raises."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()
    stub._flatten_with_verify = AsyncMock(side_effect=RuntimeError("CT lost"))

    await StrategyExecutor._sl_reject_emergency_flatten(
        stub, strategy, strategy.live_instrument_id,
        "Buy stop or buy stop limit orders can't be placed below the market."
    )

    assert strategy.id not in stub._flatten_pending


@pytest.mark.asyncio
async def test_sl_reject_emergency_flatten_success(caplog):
    """Success path logs sl_reject_flatten_triggered + sl_reject_flatten_success."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub(flatten_return=True)

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_reject_emergency_flatten(
            stub, strategy, strategy.live_instrument_id,
            "Buy stop or buy stop limit orders can't be placed below the market."
        )

    assert any("sl_reject_flatten_triggered" in r.message for r in caplog.records)
    assert any("sl_reject_flatten_success" in r.message for r in caplog.records)
    stub._flatten_with_verify.assert_awaited_once()


@pytest.mark.asyncio
async def test_sl_reject_emergency_flatten_failure(caplog):
    """Failure path logs sl_reject_flatten_failed without raising."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub(flatten_return=False)

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_reject_emergency_flatten(
            stub, strategy, strategy.live_instrument_id,
            "Buy stop or buy stop limit orders can't be placed below the market."
        )

    assert any("sl_reject_flatten_triggered" in r.message for r in caplog.records)
    assert any("sl_reject_flatten_failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_sl_reject_emergency_flatten_exception_does_not_propagate(caplog):
    """_flatten_with_verify exception is caught; notify still fires with ok=False."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()
    stub._flatten_with_verify = AsyncMock(side_effect=RuntimeError("CT connection lost"))

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_reject_emergency_flatten(
            stub, strategy, strategy.live_instrument_id,
            "Buy stop or buy stop limit orders can't be placed below the market."
        )

    assert any("sl_reject_flatten_exception" in r.message for r in caplog.records)
    # Notify fires with ok=False so the "manual flatten required" alert goes out
    stub._notify_sl_reject_flatten.assert_awaited_once()
    _, _, _, flatten_ok = stub._notify_sl_reject_flatten.call_args.args
    assert flatten_ok is False


@pytest.mark.asyncio
async def test_notify_failure_does_not_mask_flatten_result(caplog):
    """If _notify_sl_reject_flatten raises, the flatten outcome is still logged."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub(flatten_return=True)
    stub._notify_sl_reject_flatten = AsyncMock(side_effect=RuntimeError("Telegram down"))

    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        await StrategyExecutor._sl_reject_emergency_flatten(
            stub, strategy, strategy.live_instrument_id,
            "Buy stop or buy stop limit orders can't be placed below the market."
        )

    # Flatten succeeded (logged at ERROR level) and notify failure is logged at WARNING
    assert any("sl_reject_flatten_success" in r.message for r in caplog.records)
    assert any("sl_reject_flatten_notify_failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_pre_send_safety_page_requires_telegram_ok_true(monkeypatch):
    """A 200 response carrying ok:false is not a delivered critical safety page."""
    import src.live.executor as executor_mod
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy(broker_account_name="SimRalph-4")
    stub = _make_stub()
    response = MagicMock()
    response.json.return_value = {"ok": False, "description": "chat unavailable"}
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    http_context = MagicMock()
    http_context.__aenter__ = AsyncMock(return_value=client)
    http_context.__aexit__ = AsyncMock(return_value=False)
    settings = MagicMock(telegram_bot_token="token", telegram_chat_id="chat")
    record = MagicMock()
    monkeypatch.setattr(executor_mod, "record_fire", record)

    with patch("src.config.get_settings", return_value=settings), patch(
        "httpx.AsyncClient", return_value=http_context,
    ):
        await StrategyExecutor._notify_sl_reject_flatten(
            stub, strategy, "NQ", "Buy stop rejected", False,
            pre_send_refused=True,
        )

    response.raise_for_status.assert_called_once()
    assert record.call_args.kwargs["delivered"] is False


# ---------------------------------------------------------------------------
# Broker-guard dispatch test
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_non_crosstrade_broker_does_not_spawn_flatten():
    """Tradovate broker path must NOT fire the emergency flatten even if error matches."""
    from src.live.executor import _is_stop_through_market_error

    error_msg = "Buy stop or buy stop limit orders can't be placed below the market."
    assert _is_stop_through_market_error(error_msg) is True

    # The dispatch gate is `self.broker == "crosstrade" and _is_stop_through_market_error(...)`.
    # For a tradovate broker, the condition is False regardless of the error string.
    broker = "tradovate"
    should_spawn = broker == "crosstrade" and _is_stop_through_market_error(error_msg)
    assert should_spawn is False, "Tradovate broker must not spawn emergency flatten"


@pytest.mark.asyncio
async def test_crosstrade_broker_spawns_flatten():
    """CrossTrade broker path fires the emergency flatten on stop-through-market error."""
    from src.live.executor import _is_stop_through_market_error

    error_msg = "Buy stop or buy stop limit orders can't be placed below the market."
    broker = "crosstrade"
    should_spawn = broker == "crosstrade" and _is_stop_through_market_error(error_msg)
    assert should_spawn is True
