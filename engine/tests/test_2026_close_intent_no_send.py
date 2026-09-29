"""Regression coverage for proven pre-webhook close refusals (#2026)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from src.crosstrade.trading import CrossTradeTrader
from src.live import executor as ex_mod
from src.live.executor import StrategyExecutor


class _DbContext:
    def __init__(self, rowcount: int, after_exit=None):
        self.db = MagicMock()
        self.db.execute.return_value.rowcount = rowcount
        self.after_exit = after_exit

    def __enter__(self):
        return self.db

    def __exit__(self, *_args):
        if self.after_exit:
            self.after_exit()
        return False


class _Clock:
    def __init__(self):
        self.now = 19.0
        self.cutoff = 20.0


def _strategy():
    from types import SimpleNamespace

    return SimpleNamespace(
        id=93, current_position=1, broker_account_name="SimCT-93",
        orphan_quarantined_at=None, orphan_recovery_suppressed=False,
    )


def _executor(trader, strategy, clock):
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    executor.ct_trader = trader
    executor._is_cme_exit_send_safe = lambda **_kwargs: clock.now < clock.cutoff

    async def no_alert(*_args, **_kwargs):
        return None

    executor._notify_flatten_deadline_missed = no_alert
    return executor


def test_claim_cas_miss_is_proven_no_send_and_restores_memory(monkeypatch):
    strategy = _strategy()
    client = MagicMock()
    client.send_webhook = AsyncMock(return_value={"ok": True})
    trader = CrossTradeTrader(client)
    executor = _executor(trader, strategy, _Clock())
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: _DbContext(0))

    result = asyncio.run(ex_mod.StrategyExecutor._flatten_with_verify.__get__(
        executor, type(executor),
    )(strategy, "NQ.v.0"))

    assert result is False
    client.send_webhook.assert_not_awaited()
    assert strategy.orphan_recovery_suppressed is False
    assert not hasattr(strategy, "_session_close_recovery_suppressed")
    assert strategy.orphan_quarantined_at is None
    assert strategy._last_flatten_refused_before_send is True
    quarantine = MagicMock()
    executor._quarantine_orphan = quarantine
    assert executor._quarantine_failed_flatten(
        strategy, "NQ.v.0", suppress_recovery=True,
    ) is False
    quarantine.assert_not_called()
    assert strategy._last_flatten_refused_before_send is False


def test_unknown_exit_calendar_preserves_missed_close_alert_key(monkeypatch):
    strategy = _strategy()
    client = MagicMock()
    client.send_webhook = AsyncMock(return_value={"ok": True})
    executor = _executor(CrossTradeTrader(client), strategy, _Clock())
    executor._is_cme_exit_send_safe = StrategyExecutor._is_cme_exit_send_safe.__get__(
        executor, type(executor),
    )
    executor._notify_flatten_deadline_missed = AsyncMock(return_value=True)
    monkeypatch.setattr(ex_mod, "cme_exit_send_status", lambda *_args: None)

    result = asyncio.run(executor._flatten_with_verify(strategy, "NQ.v.0"))

    assert result is False
    client.send_webhook.assert_not_awaited()
    assert strategy._last_flatten_refused_before_send is True
    assert executor._notify_flatten_deadline_missed.await_args.kwargs == {
        "alert_class": "calendar_unavailable",
    }



def test_second_send_cutoff_veto_releases_just_claimed_intent(monkeypatch):
    """A DB claim delay crossing the cutoff causes no webhook and no sticky latch."""
    clock = _Clock()
    strategy = _strategy()
    client = MagicMock()
    client.send_webhook = AsyncMock(return_value={"ok": True})
    trader = CrossTradeTrader(client)
    executor = _executor(trader, strategy, clock)

    # The precheck occurs at 19s (safe); the claim transaction completes at 20s
    # (inside the cutoff), where CrossTradeTrader performs its own final check.
    def after_claim_commit():
        clock.now = clock.cutoff

    contexts = iter([
        _DbContext(1, after_claim_commit),  # durable claim
        _DbContext(1),                      # exact-CAS release after proven no-send
    ])
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: next(contexts))
    monkeypatch.setattr(
        "src.live.session.cme_exit_send_safe",
        lambda *_args: clock.now < clock.cutoff,
    )

    result = asyncio.run(ex_mod.StrategyExecutor._flatten_with_verify.__get__(
        executor, type(executor),
    )(strategy, "NQ.v.0"))

    assert result is False
    client.send_webhook.assert_not_awaited()
    assert trader._last_flatten_refused_before_send is True
    assert strategy._last_flatten_refused_before_send is True
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert not hasattr(strategy, "_session_close_recovery_suppressed")


def test_release_cas_miss_keeps_intent_suppressed(monkeypatch):
    """If release persistence is ambiguous, retain the safety latch fail-closed."""
    strategy = _strategy()
    strategy.orphan_quarantined_at = datetime.utcnow()
    strategy.orphan_recovery_suppressed = True
    strategy._close_intent_claimed_at = strategy.orphan_quarantined_at
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: _DbContext(0))

    released = executor._release_unexecuted_close_intent(strategy)

    assert released is False
    assert strategy.orphan_recovery_suppressed is True
    assert strategy.orphan_quarantined_at is not None
    assert not getattr(strategy, "_last_flatten_refused_before_send", False)


def test_proven_pre_send_refusal_gets_retryable_deadline_page_without_orphan_dedup():
    strategy = _strategy()
    strategy._last_flatten_refused_before_send = True
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    executor._quarantine_orphan = MagicMock()
    executor._notify_flatten_deadline_missed = AsyncMock(return_value=True)
    executor._notify_flatten_failure = AsyncMock()
    executor._quarantine_failed_flatten = StrategyExecutor._quarantine_failed_flatten.__get__(
        executor, type(executor),
    )

    quarantined = asyncio.run(executor._report_failed_flatten(
        strategy, "NQ.v.0", suppress_recovery=True,
    ))

    assert quarantined is False
    executor._quarantine_orphan.assert_not_called()
    executor._notify_flatten_failure.assert_not_awaited()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert "not sent by this attempt" in executor._notify_flatten_deadline_missed.await_args.args[2]
    assert executor._notify_flatten_deadline_missed.await_args.kwargs["alert_class"] == "pre_send_refusal"
    assert strategy._last_flatten_refused_before_send is False
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False


def test_close_preflight_refusal_page_uses_neutral_message_and_distinct_dedup(monkeypatch):
    strategy = _strategy()
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._send_telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(ex_mod, "record_fire", MagicMock())
    monkeypatch.setattr(
        "src.live._alert_dedup.has_fired_once", AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "src.live._alert_dedup.record_fired_once", AsyncMock(return_value=None),
    )

    delivered = asyncio.run(StrategyExecutor._notify_flatten_deadline_missed(
        executor, strategy, "NQ.v.0", "closeposition not sent", alert_class="pre_send_refusal",
    ))

    assert delivered is True
    message = executor._send_telegram.await_args.args[0]
    assert "close not sent" in message.lower()
    assert "This attempt sent no" in message
    assert "after-hours" not in message
    assert "session flatten deadline missed" not in message.lower()
