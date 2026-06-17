"""Tests for _ensure_strategy_subscriptions (issue #222 / #620).

Coverage check that re-subscribes IBKR bars for strategies whose
subscription failed transiently (qualify-contract failure, IBKR mid-
reconnect, ibkr_no_bars branch), and — per issue #620 — recovers a
qualified-but-not-ready instrument that the old optimistic
``subscribe_instrument`` short-circuit (``if id in self._contracts: return
True``) left silently dark (stuck-at-5) for 28+ minutes until a restart.

Uses the StrategyExecutor.__new__() bypass pattern from
test_live_executor_news_gate.py to test the method without invoking broker
constructors. Mocks are pollution-immune (MagicMock / SimpleNamespace /
AsyncMock — no real pandas/numpy import).

Pins behaviors:
  - Empty strategies list → early return, no md_feed access
  - All required instruments ready → no recovery call
  - md_feed missing is_ready → AttributeError caught, early return
  - required set uses strategy.instrument_id NOT live_instrument_id (gotcha #19)
  - #620: recovery uses resubscribe_instrument (force-pop _contracts), NOT the
    short-circuiting subscribe_instrument
  - #620: success logged ONLY when is_ready() actually advances (not on the
    optimistic resubscribe return)
  - #620: an ineffective recovery (resubscribe True but still not ready, or
    False / timeout / raise) increments a per-instrument counter and escalates
    via _notify_ensure_subscriptions_failing after K consecutive cycles
  - #620: shared cooldown ledger (_watchdog_resubscribe_last_at) prevents
    double-resubscribe with the dark-instrument / stale watchdog paths
  - #620: kill-switch (ralph_dark_instrument_recovery_enabled) → detection-only
  - #620: ineffective counter clears when the instrument recovers
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

from src.live import executor as ex_mod  # noqa: E402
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


def _settings(enabled: bool = True, cooldown: int = 300,
              token: str = "tok", chat_id: str = "chat") -> SimpleNamespace:
    return SimpleNamespace(
        ralph_dark_instrument_recovery_enabled=enabled,
        ralph_watchdog_resubscribe_cooldown_seconds=cooldown,
        telegram_bot_token=token,
        telegram_chat_id=chat_id,
    )


def _make_md_feed(ready_set: set[str], *, resubscribe_result: bool = True,
                  resubscribe_raises: Exception | None = None,
                  ready_after_resub: bool = False) -> MagicMock:
    """Build an md_feed stub.

    ``ready_set`` is the live mutable set is_ready() consults.
    ``ready_after_resub`` — when True, a successful resubscribe adds the
    instrument to ``ready_set`` (models a feed that actually recovered).
    """
    feed = MagicMock()
    feed.is_ready = lambda i: i in ready_set

    async def _resub(instrument_id):
        if resubscribe_raises:
            raise resubscribe_raises
        if resubscribe_result and ready_after_resub:
            ready_set.add(instrument_id)
        return resubscribe_result

    feed.resubscribe_instrument = AsyncMock(side_effect=_resub)
    # subscribe_instrument MUST NOT be used by the self-heal any more (#620).
    feed.subscribe_instrument = AsyncMock(
        side_effect=AssertionError("self-heal must use resubscribe_instrument, not subscribe_instrument"))
    return feed


def _prep(monkeypatch, executor, feed, *, enabled=True, cooldown=300, now=5000.0):
    # Pollution-immune settings patch: patch the module OBJECT in sys.modules
    # directly rather than the "src.config.get_settings" string path. A sibling
    # test (test_bar_export_alert.py) does `sys.modules.setdefault("src.config",
    # MagicMock())` at import, which leaves the `src` package WITHOUT a `config`
    # attribute — so monkeypatch's string-path resolve (getattr(src,"config"))
    # raises AttributeError under polluter-first collection. The executor reads
    # settings via `from src.config import get_settings`, which resolves through
    # sys.modules["src.config"], so patching that object's attribute works whether
    # it is the real module or the polluter's MagicMock.
    import src.config as cfg_mod  # binds to sys.modules["src.config"] (real or mock)
    monkeypatch.setattr(cfg_mod, "get_settings",
                        lambda: _settings(enabled, cooldown), raising=False)
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: now)
    executor.md_feed = feed
    executor._notify_ensure_subscriptions_failing = AsyncMock()
    return executor


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Preserved structural behaviors (no settings/recovery reached)
# ---------------------------------------------------------------------------

def test_empty_strategies_early_returns(executor):
    """No enabled strategies → no md_feed touch, no recovery."""
    executor.strategies = []
    executor.md_feed = MagicMock()
    executor.md_feed.is_ready = MagicMock(side_effect=AssertionError("should not be called"))
    _run(executor._ensure_strategy_subscriptions())
    executor.md_feed.is_ready.assert_not_called()


def test_all_ready_no_recovery(executor):
    """All required instruments ready → no resubscribe call (idempotent)."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set={"ES.v.0", "NQ.v.0"})
    executor.md_feed = feed
    _run(executor._ensure_strategy_subscriptions())
    feed.resubscribe_instrument.assert_not_called()


def test_md_feed_missing_is_ready_bails_cleanly(executor):
    """md_feed without is_ready → AttributeError caught, early return."""
    executor.strategies = [_strat("ES.v.0")]
    executor.md_feed = SimpleNamespace()  # no is_ready
    _run(executor._ensure_strategy_subscriptions())  # must NOT raise


# ---------------------------------------------------------------------------
# #620 core: resubscribe + is_ready verification
# ---------------------------------------------------------------------------

def test_missing_instrument_resubscribes_not_subscribes(executor, monkeypatch):
    """Missing instrument → exactly one resubscribe_instrument call (NOT subscribe)."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set={"ES.v.0"}, ready_after_resub=True)  # NQ missing
    _prep(monkeypatch, executor, feed)
    _run(executor._ensure_strategy_subscriptions())
    feed.resubscribe_instrument.assert_awaited_once_with("NQ.v.0")
    feed.subscribe_instrument.assert_not_called()


def test_success_only_when_is_ready_advances(executor, monkeypatch):
    """Confirmed recovery (is_ready True after) → counter cleared, ledger stamped."""
    executor.strategies = [_strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set(), ready_after_resub=True)
    _prep(monkeypatch, executor, feed, now=5000.0)
    executor._ensure_sub_ineffective = {"NQ.v.0": 2}
    _run(executor._ensure_strategy_subscriptions())
    assert "NQ.v.0" not in executor._ensure_sub_ineffective  # cleared on success
    assert executor._watchdog_resubscribe_last_at["NQ.v.0"] == 5000.0
    executor._notify_ensure_subscriptions_failing.assert_not_awaited()


def test_optimistic_true_but_not_ready_is_ineffective(executor, monkeypatch):
    """resubscribe returns True but is_ready stays False → ineffective, no success."""
    executor.strategies = [_strat("NQ.v.0")]
    # ready_after_resub=False → resubscribe returns True yet is_ready stays False
    feed = _make_md_feed(ready_set=set(), resubscribe_result=True, ready_after_resub=False)
    _prep(monkeypatch, executor, feed)
    _run(executor._ensure_strategy_subscriptions())
    assert executor._ensure_sub_ineffective["NQ.v.0"] == 1
    executor._notify_ensure_subscriptions_failing.assert_not_awaited()  # not yet K


def test_resubscribe_false_increments_ineffective(executor, monkeypatch):
    """resubscribe False → ineffective counter increments, loop survives."""
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set(), resubscribe_result=False)
    _prep(monkeypatch, executor, feed)
    _run(executor._ensure_strategy_subscriptions())
    assert feed.resubscribe_instrument.await_count == 2
    assert executor._ensure_sub_ineffective == {"ES.v.0": 1, "NQ.v.0": 1}


def test_resubscribe_timeout_increments_and_survives(executor, monkeypatch):
    """resubscribe times out → ineffective, ledger stamped, no raise."""
    executor.strategies = [_strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set(), resubscribe_raises=asyncio.TimeoutError())
    _prep(monkeypatch, executor, feed, now=5000.0)
    _run(executor._ensure_strategy_subscriptions())  # must NOT raise
    assert executor._ensure_sub_ineffective["NQ.v.0"] == 1
    assert executor._watchdog_resubscribe_last_at["NQ.v.0"] == 5000.0


def test_resubscribe_raises_increments_counter_and_survives(executor, monkeypatch):
    """resubscribe raises a generic error → caught, counter incremented, ledger stamped.

    The fix for issue #620 REMOVES the `continue` from the generic-exception
    branch so a persistently-erroring resubscribe eventually reaches K and
    triggers Telegram escalation instead of looping silently forever.
    Both instruments must be attempted (no early exit) and both must have their
    ineffective counter incremented exactly once.
    """
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set(), resubscribe_raises=RuntimeError("ib_boom"))
    _prep(monkeypatch, executor, feed, now=5000.0)
    _run(executor._ensure_strategy_subscriptions())  # must NOT raise
    assert feed.resubscribe_instrument.await_count == 2
    # Generic exception MUST increment the counter (the old `continue` skipped
    # it; the fix falls through to the shared counter+escalation block).
    assert executor._ensure_sub_ineffective == {"ES.v.0": 1, "NQ.v.0": 1}
    # Cooldown ledger is still stamped (unchanged from pre-fix behavior).
    assert executor._watchdog_resubscribe_last_at == {"ES.v.0": 5000.0, "NQ.v.0": 5000.0}


# ---------------------------------------------------------------------------
# #620: cooldown sharing, escalation, kill-switch, counter clearing
# ---------------------------------------------------------------------------

def test_cooldown_gated_shares_watchdog_ledger(executor, monkeypatch):
    """Instrument resubscribed by another path <cooldown ago → self-heal skips it."""
    executor.strategies = [_strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set())
    _prep(monkeypatch, executor, feed, cooldown=300, now=5200.0)
    executor._watchdog_resubscribe_last_at = {"NQ.v.0": 5000.0}  # 200s ago, < 300
    _run(executor._ensure_strategy_subscriptions())
    feed.resubscribe_instrument.assert_not_called()
    # not our attempt → no ineffective increment
    assert "NQ.v.0" not in getattr(executor, "_ensure_sub_ineffective", {})


def test_escalates_after_k_consecutive_ineffective(executor, monkeypatch):
    """Kth consecutive ineffective cycle → escalation Telegram fires."""
    executor.strategies = [_strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set(), resubscribe_result=False)
    _prep(monkeypatch, executor, feed)
    executor._ensure_sub_ineffective = {"NQ.v.0": ex_mod._ENSURE_SUB_ESCALATE_AFTER - 1}
    _run(executor._ensure_strategy_subscriptions())
    assert executor._ensure_sub_ineffective["NQ.v.0"] == ex_mod._ENSURE_SUB_ESCALATE_AFTER
    executor._notify_ensure_subscriptions_failing.assert_awaited_once_with(
        "NQ.v.0", ex_mod._ENSURE_SUB_ESCALATE_AFTER)


def test_kill_switch_disables_recovery(executor, monkeypatch):
    """ralph_dark_instrument_recovery_enabled=False → detection-only, no resubscribe."""
    executor.strategies = [_strat("NQ.v.0")]
    feed = _make_md_feed(ready_set=set())
    _prep(monkeypatch, executor, feed, enabled=False)
    _run(executor._ensure_strategy_subscriptions())
    feed.resubscribe_instrument.assert_not_called()


def test_recovered_instrument_clears_stale_counter(executor, monkeypatch):
    """Instrument that recovered via another path → stale ineffective counter pruned."""
    # ES recovered (now ready), NQ still missing
    executor.strategies = [_strat("ES.v.0"), _strat("NQ.v.0")]
    feed = _make_md_feed(ready_set={"ES.v.0"}, resubscribe_result=False)
    _prep(monkeypatch, executor, feed)
    executor._ensure_sub_ineffective = {"ES.v.0": 2, "NQ.v.0": 1}
    _run(executor._ensure_strategy_subscriptions())
    assert "ES.v.0" not in executor._ensure_sub_ineffective  # pruned (recovered)
    assert executor._ensure_sub_ineffective["NQ.v.0"] == 2   # still missing → bumped


def test_uses_instrument_id_not_live_instrument_id(executor, monkeypatch):
    """Gotcha #19 pin: recovery uses base (ES.v.0), not micro (MES.v.0)."""
    executor.strategies = [_strat("ES.v.0", live_instrument_id="MES.v.0")]
    feed = _make_md_feed(ready_set=set(), resubscribe_result=False)
    _prep(monkeypatch, executor, feed)
    _run(executor._ensure_strategy_subscriptions())
    feed.resubscribe_instrument.assert_awaited_once_with("ES.v.0")
    awaited = {call.args[0] for call in feed.resubscribe_instrument.await_args_list}
    assert "MES.v.0" not in awaited
