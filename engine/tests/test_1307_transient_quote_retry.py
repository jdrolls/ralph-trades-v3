"""Tests for issue #1307: one bounded CrossTrade quote-lookup retry."""
from __future__ import annotations

import asyncio
from datetime import datetime as RealDateTime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

import src.live.executor as executor_module
from src.live.executor import (
    StrategyExecutor,
    _is_stop_through_market_error,
    _is_transient_quote_error,
    _transient_retry_price_guard_ok,
    _transient_retry_within_age,
)


@pytest.mark.parametrize("message", [
    "Failed to quote instrument MNQ SEP26",
    "Failed to quote instrument MES SEP26",
    "FAILED TO QUOTE INSTRUMENT mnq sep26",
    "fAiLeD tO qUoTe InStRuMeNt MES SEP26",
])
def test_transient_quote_classifier_matches_case_insensitively(message):
    assert _is_transient_quote_error(message) is True


@pytest.mark.parametrize("message", [
    "",
    "Buy stop or buy stop limit orders can't be placed below the market.",
    "Order rejected by risk manager",
    "Account is disabled",
])
def test_transient_quote_classifier_rejects_other_errors(message):
    assert _is_transient_quote_error(message) is False


def test_quote_and_stop_through_classifiers_are_disjoint():
    message = "Failed to quote instrument MNQ SEP26"
    assert _is_transient_quote_error(message) is True
    assert _is_stop_through_market_error(message) is False


@pytest.mark.parametrize("fresh_price, expected", [
    (100.49, True),
    (100.50, True),
    (100.51, False),
    (99.49, False),
])
def test_transient_retry_price_guard_bounds_both_directions(fresh_price, expected):
    # Half a 4-tick stop at 0.25/tick gives an inclusive 0.50 price bound.
    assert _transient_retry_price_guard_ok(100.0, fresh_price, 4, 0.25) is expected


@pytest.mark.parametrize("original, fresh, sl_ticks, tick_size", [
    (None, 100.0, 4, 0.25),
    (100.0, None, 4, 0.25),
    (100.0, 100.0, 0, 0.25),
    (100.0, 100.0, None, 0.25),
    (100.0, 100.0, 4, None),
    (100.0, 100.0, 4, 0),
])
def test_transient_retry_price_guard_fails_closed(original, fresh, sl_ticks, tick_size):
    assert _transient_retry_price_guard_ok(original, fresh, sl_ticks, tick_size) is False


def test_transient_retry_age_guard_is_inclusive_and_refuses_clock_skew():
    assert _transient_retry_within_age(0.0) is True
    assert _transient_retry_within_age(5.0) is True
    assert _transient_retry_within_age(5.1) is False
    assert _transient_retry_within_age(-0.1) is False


def _bar(price):
    return pd.DataFrame([{"Close": price, "High": price + 0.25, "Low": price - 0.25}])


def _result(status, error=""):
    return SimpleNamespace(status=status, error=error, order_id=0, entry_order_id=0)


def _make_strategy(sid=1307):
    return SimpleNamespace(
        id=sid,
        tradovate_account_id="12",
        contract_id=34,
        contract_symbol="MNQU6",
        live_quantity=1,
        contract_size=1,
        parameters={"tp_ticks": 8, "sl_ticks": 4},
        live_instrument_id="MNQ SEP26",
        instrument_id="MNQ.v.0",
        tick_size=0.25,
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        winner_name="quote-retry-test",
        follower_accounts=[],
        follower_firms=[],
        orphan_quarantined_at=None,
    )


def _make_executor(broker="crosstrade", prices=(100.0,)):
    executor = object.__new__(StrategyExecutor)
    executor.broker = broker
    executor.md_feed = MagicMock()
    executor.md_feed.get_bars.side_effect = [_bar(price) for price in prices]
    executor._in_cme_maintenance_halt = MagicMock(return_value=False)
    executor._check_firm_news_lockout = MagicMock(return_value=None)
    executor._resolve_crosstrade_order_format = MagicMock(return_value="atomic")
    executor._crosstrade_limit_eligible = MagicMock(return_value=True)
    executor._execute_crosstrade = AsyncMock()
    executor._execute_tradovate = AsyncMock()
    executor._record_order = MagicMock(return_value=None)
    executor._record_rejection_event = MagicMock()
    executor._save_strategy_state = MagicMock()
    executor._notify_trade = AsyncMock()
    executor._notify_rejection_alert = AsyncMock()
    executor._sl_reject_emergency_flatten = AsyncMock()
    executor._consecutive_failures = {}
    executor._failure_pause_until = {}
    executor._failure_recovery_until = {}
    executor._daily_rejections = {}
    executor._daily_rejection_date = None
    executor._sl_reject_tasks = set()
    executor._pending_orders = []
    executor._quarantine_unconfirmed_entry = MagicMock(return_value=True)
    executor._clear_orphan_state = MagicMock()
    executor._entry_admission_gate = MagicMock()
    return executor


async def _send(executor, strategy):
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "test"})


def _skip_retry_delay(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(executor_module.asyncio, "sleep", AsyncMock())
    return real_sleep


@pytest.mark.asyncio
async def test_transient_quote_rejection_then_fill_retries_without_failure_accounting(monkeypatch):
    real_sleep = _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0, 100.25))
    strategy = _make_strategy()
    executor._execute_crosstrade.side_effect = [
        _result("Rejected", "Failed to quote instrument MNQ SEP26"),
        _result("Sent"),
    ]

    await _send(executor, strategy)

    assert executor._execute_crosstrade.await_count == 2
    # The rejected pre-placement attempt and final accepted order are both recorded.
    assert executor._record_order.call_count == 2
    # A Sent acknowledgement is not a fill; position state remains flat until
    # independent broker evidence arrives.
    assert strategy.current_position == 0
    assert executor._consecutive_failures.get(strategy.id, 0) == 0
    executor._notify_rejection_alert.assert_not_called()
    executor._record_rejection_event.assert_called_once_with(
        event_type="entry_rejection_retry", strategy_id=strategy.id,
        instrument="MNQ SEP26", reason="Failed to quote instrument MNQ SEP26",
        action_taken="retry_attempted",
    )
    # Let no-op scheduled work use the unpatched event-loop yield point.
    await real_sleep(0)


@pytest.mark.asyncio
async def test_transient_quote_rejection_twice_counts_one_final_failure(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0, 100.0))
    strategy = _make_strategy()
    executor._execute_crosstrade.side_effect = [
        _result("Rejected", "Failed to quote instrument MNQ SEP26"),
        _result("Rejected", "Failed to quote instrument MNQ SEP26"),
    ]

    await _send(executor, strategy)

    assert executor._execute_crosstrade.await_count == 2
    assert executor._consecutive_failures[strategy.id] == 1
    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_risk_rejection_is_not_retried(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0,))
    strategy = _make_strategy()
    executor._execute_crosstrade.return_value = _result("Rejected", "Order rejected by risk manager")

    await _send(executor, strategy)

    executor._execute_crosstrade.assert_awaited_once()
    assert executor._consecutive_failures[strategy.id] == 1


@pytest.mark.asyncio
async def test_stop_through_market_rejection_is_not_retried_and_flattens(monkeypatch):
    real_sleep = _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0,))
    strategy = _make_strategy()
    executor._execute_crosstrade.return_value = _result(
        "Rejected", "Buy stop or buy stop limit orders can't be placed below the market.",
    )

    await _send(executor, strategy)
    await real_sleep(0)

    executor._execute_crosstrade.assert_awaited_once()
    executor._sl_reject_emergency_flatten.assert_awaited_once()


@pytest.mark.asyncio
async def test_price_moved_guard_refuses_transient_quote_retry(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0, 100.75))
    strategy = _make_strategy()
    executor._execute_crosstrade.return_value = _result("Rejected", "Failed to quote instrument MNQ SEP26")

    await _send(executor, strategy)

    executor._execute_crosstrade.assert_awaited_once()
    assert executor._consecutive_failures[strategy.id] == 1
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "refused_price_moved"


@pytest.mark.asyncio
async def test_price_unavailable_guard_refuses_transient_quote_retry(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0,))
    executor.md_feed.get_bars.side_effect = [_bar(100.0), RuntimeError("feed unavailable")]
    strategy = _make_strategy()
    executor._execute_crosstrade.return_value = _result("Rejected", "Failed to quote instrument MNQ SEP26")

    await _send(executor, strategy)

    executor._execute_crosstrade.assert_awaited_once()
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "refused_price_unavailable"


@pytest.mark.asyncio
async def test_stale_signal_guard_refuses_transient_quote_retry(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0, 100.0))
    strategy = _make_strategy()
    executor._execute_crosstrade.return_value = _result("Rejected", "Failed to quote instrument MNQ SEP26")

    class ClockSixSecondsLater:
        mt_now_calls = 0

        @classmethod
        def now(cls, tz=None):
            if tz == executor_module.MT:
                cls.mt_now_calls += 1
                base = RealDateTime(2026, 7, 28, 14, 0, tzinfo=tz)
                return base + timedelta(seconds=6 if cls.mt_now_calls > 1 else 0)
            return RealDateTime.now(tz)

        @classmethod
        def utcnow(cls):
            return RealDateTime.utcnow()

    monkeypatch.setattr(executor_module, "datetime", ClockSixSecondsLater)

    await _send(executor, strategy)

    executor._execute_crosstrade.assert_awaited_once()
    assert executor._record_rejection_event.call_args.kwargs["action_taken"] == "refused_stale"


@pytest.mark.asyncio
async def test_stop_through_market_wins_when_both_classifiers_match(monkeypatch):
    """The stop-through-market exclusion must hold even on a message that ALSO
    matches the transient-quote pattern.

    Without this case the `and not _is_stop_through_market_error(err)` clause in
    the retry predicate is unfalsifiable: every other stop-through message fails
    `_is_transient_quote_error` on its own, so deleting the clause changes
    nothing observable. A naked entry must never be re-submitted.
    """
    real_sleep = _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0, 100.0))
    strategy = _make_strategy()
    combined = (
        "Failed to quote instrument MNQ SEP26; "
        "Buy stop or buy stop limit orders can't be placed below the market."
    )
    assert _is_transient_quote_error(combined) is True
    assert _is_stop_through_market_error(combined) is True
    executor._execute_crosstrade.return_value = _result("Rejected", combined)

    await _send(executor, strategy)
    await real_sleep(0)

    executor._execute_crosstrade.assert_awaited_once()
    executor._record_rejection_event.assert_not_called()
    executor._sl_reject_emergency_flatten.assert_awaited_once()
    assert executor._consecutive_failures[strategy.id] == 1


@pytest.mark.asyncio
async def test_tradovate_never_retries_transient_looking_rejection(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(broker="tradovate", prices=(100.0,))
    strategy = _make_strategy()
    executor._execute_tradovate.return_value = _result("Rejected", "Failed to quote instrument MNQ SEP26")

    await _send(executor, strategy)

    executor._execute_tradovate.assert_awaited_once()
    assert executor._consecutive_failures[strategy.id] == 1


@pytest.mark.asyncio
async def test_retry_rebuilds_order_with_fresh_price(monkeypatch):
    _skip_retry_delay(monkeypatch)
    executor = _make_executor(prices=(100.0, 100.25))
    strategy = _make_strategy()
    executor._resolve_crosstrade_order_format.return_value = "limit"
    executor._crosstrade_limit_eligible.return_value = True
    executor._execute_crosstrade.side_effect = [
        _result("Rejected", "Failed to quote instrument MNQ SEP26"),
        _result("Sent"),
    ]

    await _send(executor, strategy)

    assert executor._execute_crosstrade.await_args_list[0].kwargs["entry_price"] == 100.0
    assert executor._execute_crosstrade.await_args_list[1].kwargs["entry_price"] == 100.25


@pytest.mark.asyncio
async def test_transient_retry_uses_new_shadow_intent_and_unknown_does_not_retry(monkeypatch):
    """Each CrossTrade marker is unique; an Unknown outcome remains one-shot."""
    _skip_retry_delay(monkeypatch)

    class Intent:
        def __init__(self, identifier):
            self.id = identifier

    class Ledger:
        def __init__(self):
            self.intents = []
            self.records = []

        def begin_intent(self, **_kwargs):
            intent = Intent(f"intent-{len(self.intents) + 1}")
            self.intents.append(intent)
            return intent

        def record_transport(self, intent, **kwargs):
            self.records.append((intent.id, kwargs["outcome"]))

        def resolve_live_order(self, *_args):
            return None

    ledger = Ledger()
    executor = _make_executor(prices=(100.0, 100.25))
    executor._shadow_execution_ledger = MagicMock(return_value=ledger)
    strategy = _make_strategy()
    executor._execute_crosstrade.side_effect = [
        _result("Rejected", "Failed to quote instrument MNQ SEP26"),
        _result("Sent"),
    ]

    await _send(executor, strategy)
    assert [call.kwargs["order_id"] for call in executor._execute_crosstrade.await_args_list] == [
        "intent-1", "intent-2",
    ]
    assert [item[0] for item in ledger.records] == ["intent-1", "intent-2"]

    unknown_executor = _make_executor(prices=(100.0, 100.25))
    unknown_executor._shadow_execution_ledger = MagicMock(return_value=Ledger())
    unknown_executor._execute_crosstrade.return_value = _result("Unknown", "timeout")
    await _send(unknown_executor, _make_strategy())
    unknown_executor._execute_crosstrade.assert_awaited_once()
