"""Tests for #1379: webhook timeouts are UNKNOWN outcomes, never rejections."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pandas as pd
import pytest

import src.config as config_module
import src.live.executor as executor_module
from src.crosstrade.client import (
    CrossTradeAPIError,
    CrossTradeClient,
    CrossTradeTimeoutError,
)
from src.crosstrade.trading import CrossTradeTrader
from src.live.executor import StrategyExecutor
from src.live.session import ET, instrument_market_open


def _settings(**overrides):
    values = {
        "ralph_crosstrade_webhook_timeout_s": 15.0,
        "ralph_crosstrade_webhook_max_concurrency": 8,
        "ralph_crosstrade_webhook_jitter_ms": 0,
        "ralph_copy_aware_emergency_flatten": True,
        "ralph_copy_aware_flatten_settle_s": 15.0,
        "telegram_bot_token": "token",
        "telegram_chat_id": "chat",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _client():
    return CrossTradeClient(SimpleNamespace(webhook_url="https://example.invalid/webhook", secret_key="key"))


@pytest.mark.asyncio
async def test_send_webhook_timeout_is_unknown_and_generic_error_is_diagnosable(monkeypatch):
    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    client = _client()
    fake_http = SimpleNamespace(post=AsyncMock(side_effect=httpx.ReadTimeout("")))
    client._get_client = AsyncMock(return_value=fake_http)

    with pytest.raises(CrossTradeTimeoutError) as timeout_error:
        await client.send_webhook("signal")
    assert "ReadTimeout" in str(timeout_error.value)
    assert str(timeout_error.value)

    fake_http.post.side_effect = ValueError("")
    with pytest.raises(CrossTradeAPIError) as generic_error:
        await client.send_webhook("signal")
    assert type(generic_error.value) is CrossTradeAPIError
    assert "ValueError" in str(generic_error.value)
    assert str(generic_error.value)


@pytest.mark.asyncio
async def test_place_bracket_timeout_is_unknown_and_other_error_is_rejected():
    client = SimpleNamespace(
        auth=SimpleNamespace(secret_key="key"),
        send_webhook=AsyncMock(side_effect=CrossTradeTimeoutError("ReadTimeout")),
    )
    trader = CrossTradeTrader(client)
    unknown = await trader.place_bracket("acct", "NQ.v.0", "Buy", 1)
    assert unknown.status == "Unknown"
    assert unknown.status != "Rejected"

    client.send_webhook.side_effect = ValueError("bad request")
    rejected = await trader.place_bracket("acct", "NQ.v.0", "Buy", 1)
    assert rejected.status == "Rejected"


def _bar(price=100.0):
    return pd.DataFrame([{"Close": price, "High": price + 0.25, "Low": price - 0.25}])


def _unknown_executor():
    """Use the same minimal real-_send_order_now seam as test_1307."""
    executor = object.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    executor.md_feed = MagicMock()
    executor.md_feed.get_bars.return_value = _bar()
    executor._in_cme_maintenance_halt = MagicMock(return_value=False)
    executor._check_firm_news_lockout = MagicMock(return_value=None)
    executor._resolve_crosstrade_order_format = MagicMock(return_value="atomic")
    executor._crosstrade_limit_eligible = MagicMock(return_value=True)
    executor._execute_crosstrade = AsyncMock()
    # This outcome-reconciliation test is not a database durability test; it
    # needs the pre-send gate to succeed so it can exercise the real dispatch
    # and pending-order path without a live database.
    executor._quarantine_unconfirmed_entry = MagicMock(return_value=True)
    executor._record_order = MagicMock(return_value=1379)
    executor._record_rejection_event = MagicMock()
    executor._save_strategy_state = MagicMock()
    executor._notify_trade = AsyncMock()
    executor._fast_poll_after_send = AsyncMock()
    executor._consecutive_failures = {}
    executor._failure_pause_until = {}
    executor._failure_recovery_until = {}
    executor._daily_rejections = {}
    executor._daily_rejection_date = None
    executor._sl_reject_tasks = set()
    # A bracket dispatch starts the bounded async SL-rejection watcher; keep the
    # real task-retention seam while isolating this timeout-reconciliation test
    # from its separate nt_order_events polling behavior.
    executor._async_sl_reject_watchers = set()
    executor._watch_async_sl_reject = AsyncMock(return_value=None)
    executor._pending_orders = []
    return executor


def _strategy():
    return SimpleNamespace(
        id=1379,
        live_quantity=1,
        contract_size=1,
        parameters={"tp_ticks": 8, "sl_ticks": 4},
        live_instrument_id="NQ SEP26",
        instrument_id="NQ.v.0",
        tick_size=0.25,
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        winner_name="webhook-timeout-test",
        follower_accounts=[],
        has_real_prop_account=False,
        orphan_quarantined_at=None,
    )


@pytest.mark.asyncio
async def test_unknown_send_registers_pending_at_actual_send_time_without_retry():
    executor = _unknown_executor()
    strategy = _strategy()
    send_started_utc = None

    async def timed_unknown(*_args, **_kwargs):
        nonlocal send_started_utc
        send_started_utc = datetime.utcnow()
        await asyncio.sleep(0.02)
        return SimpleNamespace(status="Unknown", error="ReadTimeout", order_id=0, entry_order_id=0)

    executor._execute_crosstrade.side_effect = timed_unknown
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "test"})

    assert executor._execute_crosstrade.await_count == 1, "Unknown must never be blindly resent"
    executor._quarantine_unconfirmed_entry.assert_called_once_with(strategy, "NQ SEP26", 0)
    assert len(executor._pending_orders) == 1
    pending = executor._pending_orders[0]
    assert executor._consecutive_failures.get(strategy.id, 0) == 0
    assert pending["placed_at"] <= send_started_utc
    assert executor._record_order.call_args.args[2].status == "Unknown"
    assert executor._record_rejection_event.call_args.kwargs["event_type"] == "entry_outcome_unknown"


class _Response:
    def json(self):
        return {"ok": True}


@pytest.mark.asyncio
async def test_webhook_throttle_caps_entries_and_emergency_bypasses(monkeypatch):
    monkeypatch.setattr(
        config_module, "get_settings",
        lambda: _settings(ralph_crosstrade_webhook_max_concurrency=2),
    )
    client = _client()
    active = 0
    maximum = 0

    async def post(*_args, **_kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.02)
        active -= 1
        return _Response()

    client._get_client = AsyncMock(return_value=SimpleNamespace(post=post))
    await asyncio.gather(*(client.send_webhook(str(i)) for i in range(6)))
    assert maximum <= 2

    client = _client()
    active = 0
    maximum = 0
    client._get_client = AsyncMock(return_value=SimpleNamespace(post=post))
    await asyncio.gather(*(client.send_webhook(str(i), throttle=False) for i in range(6)))
    assert maximum > 2


def _follower_executor():
    executor = object.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    executor._record_rejection_event = MagicMock()
    executor._notify_follower_divergence = AsyncMock()
    executor._is_cme_exit_send_safe = lambda **kwargs: executor._is_cme_market_open(**kwargs)
    executor._quarantine_orphan = MagicMock()
    return executor


@pytest.mark.asyncio
async def test_copy_aware_reconcile_flattens_only_naked_follower(monkeypatch):
    executor = _follower_executor()
    open_market_clock = datetime(2026, 9, 28, 12, 0, tzinfo=ET)
    executor._is_cme_market_open = lambda **kwargs: instrument_market_open(
        kwargs.get("instrument"), open_market_clock,
    )
    strategy = SimpleNamespace(
        id=1379,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=["APEX2573690000058"],
    )
    executor._check_follower_divergence = AsyncMock(
        return_value=[("APEX2573690000058", 0, -1)]
    )
    executor.ct_trader = SimpleNamespace(
        flatten_position=AsyncMock(return_value=True),
        get_positions=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(executor_module.asyncio, "sleep", AsyncMock())

    await executor._reconcile_followers_after_master_flatten(strategy, "NQ SEP26", "test")
    executor.ct_trader.flatten_position.assert_awaited_once_with("APEX2573690000058", "NQ SEP26")
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "ct_closeposition_verified_flat"

    executor.ct_trader.flatten_position.reset_mock()
    executor._record_rejection_event.reset_mock()
    executor._check_follower_divergence.return_value = [("APEX2573690000058", 0, -1)]
    monkeypatch.setattr(
        config_module, "get_settings",
        lambda: _settings(ralph_copy_aware_emergency_flatten=False),
    )
    await executor._reconcile_followers_after_master_flatten(strategy, "NQ SEP26", "test")
    executor.ct_trader.flatten_position.assert_not_awaited()
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "copy_aware_flatten_disabled"

    executor._record_rejection_event.reset_mock()
    executor._check_follower_divergence.return_value = [("APEX2573690000058", -1, -1)]
    await executor._reconcile_followers_after_master_flatten(strategy, "NQ SEP26", "test")
    executor._record_rejection_event.assert_not_called()


@pytest.mark.asyncio
async def test_follower_unknown_close_durably_suppresses_retry():
    executor = _follower_executor()
    executor._is_cme_market_open = lambda **kwargs: True
    strategy = SimpleNamespace(
        id=1379, broker_account_name="SimCT-Apex-1",
        orphan_quarantined_at=None, orphan_recovery_suppressed=False,
    )
    executor._quarantine_orphan.side_effect = lambda s, _instrument, **_kwargs: setattr(
        s, "orphan_recovery_suppressed", True,
    )
    executor.ct_trader = SimpleNamespace(
        flatten_position=AsyncMock(return_value=False),
        get_positions=AsyncMock(return_value=[]),
    )

    first = await executor._flatten_follower_once_with_durable_latch(
        strategy, "APEX2573690000058", "NQ SEP26",
    )
    second = await executor._flatten_follower_once_with_durable_latch(
        strategy, "APEX2573690000058", "NQ SEP26",
    )

    assert first.startswith("ct_closeposition_unknown:")
    assert second == "durable_unknown_close_suppressed"
    executor.ct_trader.flatten_position.assert_awaited_once_with(
        "APEX2573690000058", "NQ SEP26",
    )
    executor._quarantine_orphan.assert_called_once_with(
        strategy, "NQ SEP26", suppress_recovery=True,
    )


@pytest.mark.asyncio
async def test_copy_aware_reconcile_closed_market_preserves_funded_follower_state(monkeypatch):
    executor = _follower_executor()
    closed_market_clock = datetime(2026, 9, 26, 12, 0, tzinfo=ET)  # Saturday
    executor._is_cme_market_open = lambda **kwargs: instrument_market_open(
        kwargs.get("instrument"), closed_market_clock,
    )
    executor._notify_flatten_deadline_missed = AsyncMock()
    strategy = SimpleNamespace(
        id=1379,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=["APEX2573690000058"],
    )
    # Keep the source and funded follower as separate broker facts. A closed
    # market must not manufacture a follower flatten or change either state.
    broker_positions = {"SimCT-Apex-1": 0, "APEX2573690000058": -1}

    async def flatten(account, _instrument):
        broker_positions[account] = 0
        return True

    executor._check_follower_divergence = AsyncMock(
        return_value=[("APEX2573690000058", 0, -1)]
    )
    executor.ct_trader = SimpleNamespace(
        flatten_position=AsyncMock(side_effect=flatten),
        get_positions=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(executor_module.asyncio, "sleep", AsyncMock())

    await executor._reconcile_followers_after_master_flatten(strategy, "NQ SEP26", "test")

    executor.ct_trader.flatten_position.assert_not_awaited()
    assert broker_positions == {"SimCT-Apex-1": 0, "APEX2573690000058": -1}
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "market_closed_preserved_oco"
    executor._notify_flatten_deadline_missed.assert_awaited_once()


@pytest.mark.asyncio
async def test_copy_aware_reconcile_preserves_funded_follower_after_midweek_early_close(monkeypatch):
    """An authoritative Thanksgiving early close cannot imply an 18:00 reopen."""
    from src.utils import trading_calendar

    executor = _follower_executor()
    thanksgiving = datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)
    after_close = datetime(2026, 11, 26, 18, 0, tzinfo=ET)
    monkeypatch.setattr(
        trading_calendar,
        "get_early_close",
        lambda d, root: thanksgiving if d == after_close.date() and root == "NQ" else None,
    )
    executor._is_cme_market_open = lambda **kwargs: instrument_market_open(
        kwargs.get("instrument"), after_close,
    )
    executor._notify_flatten_deadline_missed = AsyncMock()
    strategy = SimpleNamespace(
        id=1379,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=["APEX2573690000058"],
    )
    executor._check_follower_divergence = AsyncMock(
        return_value=[("APEX2573690000058", 0, -1)]
    )
    executor.ct_trader = SimpleNamespace(
        flatten_position=AsyncMock(return_value=True),
        get_positions=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(executor_module.asyncio, "sleep", AsyncMock())

    await executor._reconcile_followers_after_master_flatten(strategy, "NQ SEP26", "test")

    executor.ct_trader.flatten_position.assert_not_awaited()
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "market_closed_preserved_oco"
    executor._notify_flatten_deadline_missed.assert_awaited_once()


@pytest.mark.asyncio
async def test_copy_aware_reconcile_preserves_funded_follower_before_full_monday_closure(monkeypatch):
    """A calendar-confirmed Monday closure blocks Sunday's apparent 18:00 reopen."""
    from src.utils.trading_calendar import is_trading_day

    executor = _follower_executor()
    sunday_reopen = datetime(2028, 12, 24, 18, 0, tzinfo=ET)
    assert is_trading_day(date(2028, 12, 25)) is False
    executor._is_cme_market_open = lambda **kwargs: instrument_market_open(
        kwargs.get("instrument"), sunday_reopen,
    )
    executor._notify_flatten_deadline_missed = AsyncMock()
    strategy = SimpleNamespace(
        id=1379,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=["APEX2573690000058"],
    )
    executor._check_follower_divergence = AsyncMock(
        return_value=[("APEX2573690000058", 0, -1)]
    )
    executor.ct_trader = SimpleNamespace(
        flatten_position=AsyncMock(return_value=True),
        get_positions=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(executor_module.asyncio, "sleep", AsyncMock())

    await executor._reconcile_followers_after_master_flatten(strategy, "NQ SEP26", "test")

    executor.ct_trader.flatten_position.assert_not_awaited()
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "market_closed_preserved_oco"
    executor._notify_flatten_deadline_missed.assert_awaited_once()


@pytest.mark.asyncio
async def test_describe_follower_orders_fails_closed_and_reports_observed_stop():
    executor = _follower_executor()
    executor.ct_trader = SimpleNamespace(get_orders=AsyncMock(side_effect=RuntimeError("degraded")))
    unavailable = await executor._describe_follower_working_orders("follower", "NQ.v.0")
    assert "unavailable" in unavailable
    assert "NAKED" not in unavailable

    executor.ct_trader.get_orders = AsyncMock(return_value=[
        {"instrument": "NQ SEP26", "orderType": "StopMarket", "orderId": "stop-1"},
    ])
    stopped = await executor._describe_follower_working_orders("follower", "NQ.v.0")
    assert "STOP working" in stopped

    executor.ct_trader.get_orders = AsyncMock(return_value=[])
    naked = await executor._describe_follower_working_orders("follower", "NQ.v.0")
    assert "NAKED" in naked


@pytest.mark.asyncio
async def test_critical_alert_reports_working_orders_without_guessed_cause(monkeypatch):
    executor = _follower_executor()
    # _follower_executor() stubs _notify_follower_divergence for the reconcile
    # tests; this test exercises the REAL method, so drop the instance override
    # and let attribute lookup fall through to the class implementation.
    executor.__dict__.pop("_notify_follower_divergence", None)
    executor._strategy_names = {1: "test"}
    executor._describe_follower_working_orders = AsyncMock(return_value="STOP working (id=stop-1)")
    strategy = SimpleNamespace(
        id=1379,
        strategy_type_id=1,
        broker_account_name="SimCT-Apex-1",
        live_instrument_id="NQ SEP26",
        instrument_id="NQ.v.0",
    )
    messages = []

    class FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, _url, json):
            messages.append(json["text"])

    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: FakeHttpClient())
    await executor._notify_follower_divergence(strategy, "APEX2573690000058", 0, -1)

    assert len(messages) == 1
    assert "Working orders:" in messages[0]
    assert "PARTIAL fill" not in messages[0]
