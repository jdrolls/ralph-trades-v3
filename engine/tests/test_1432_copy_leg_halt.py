"""Issue #2023: divergence is observable but never an autonomous entry lock."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor


def _strategy(sid: int = 803, followers=("BX-M103090070163",)):
    return SimpleNamespace(
        id=sid,
        broker_account_name="SimCT-Bulenox-1",
        follower_accounts=list(followers),
        live_instrument_id="MYM.v.0",
        instrument_id="MYM.v.0",
        strategy_type_id="orb",
    )


def _executor():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex._follower_divergence_active = set()
    ex._follower_divergence_streak = {}
    ex._follower_divergence_streak_ts = {}
    ex._copy_leg_halted = {}
    ex._copy_leg_halt_last_divergence = {}
    ex._last_follower_check_ok = False
    ex._last_follower_check_sim_net = None
    ex._record_rejection_event = MagicMock()
    ex._notify_copy_leg_halt = AsyncMock()
    return ex


@pytest.mark.asyncio
async def test_repeated_divergence_stays_observable_without_creating_a_halt():
    ex, strategy = _executor(), _strategy()
    settings = SimpleNamespace(ralph_auto_flatten_follower_divergence=False,
                               ralph_follower_divergence_streak_ttl_minutes=180)
    with patch("src.config.get_settings", return_value=settings), patch(
        "src.live._alert_dedup.should_fire", AsyncMock(return_value=True)
    ):
        for _ in range(4):
            await ex._handle_follower_divergences(
                strategy, [(strategy.follower_accounts[0], 1, 0)]
            )
    await asyncio.sleep(0)

    assert ex._follower_divergence_streak[(strategy.id, strategy.follower_accounts[0])] == 4
    assert ex._copy_leg_halted == {}
    assert ex._notify_copy_leg_halt.await_count == 0
    assert ex._record_rejection_event.call_count == 4


def test_legacy_memory_halt_is_not_entry_permission():
    ex, strategy = _executor(), _strategy()
    ex._copy_leg_halted[strategy.id] = "historical incident"
    assert ex._copy_episode_entry_permitted(strategy, "MYM.v.0") == (True, None)
    assert "_copy_leg_halted.get(strategy.id)" not in __import__(
        "inspect"
    ).getsource(StrategyExecutor.run)


def test_existing_risk_and_position_checks_remain_in_signal_loop():
    source = __import__("inspect").getsource(StrategyExecutor.run)
    assert "_live_only_entry_block(" in source
    assert "_check_risk" in source or "risk_blocked" in source
    assert "_copy_episode_entry_block_reason(" not in source


@pytest.mark.asyncio
async def test_follower_check_records_broker_read_success_and_failure():
    ex, strategy = _executor(), _strategy()
    ex.ct_trader = SimpleNamespace(get_positions=AsyncMock(side_effect=RuntimeError("CT down")))

    assert await ex._check_follower_divergence(strategy) == []
    assert ex._last_follower_check_ok is False
    assert ex._last_follower_check_sim_net is None

    ex.ct_trader.get_positions = AsyncMock(return_value=[])
    assert await ex._check_follower_divergence(strategy) == []
    assert ex._last_follower_check_ok is True
    assert ex._last_follower_check_sim_net == 0


@pytest.mark.asyncio
async def test_reload_keeps_historical_incident_receipts_only_for_surviving_strategies():
    ex = _executor()
    survivor, removed = _strategy(803), _strategy(804)
    ex.strategies = [survivor, removed]
    ex._pending_orders = []
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._follower_divergence_streak_ts = {(803, "BX-A"): 10.0, (804, "BX-B"): 20.0}
    ex._copy_leg_halt_last_divergence = {803: 30.0, 804: 40.0}
    ex._copy_leg_halted = {803: "historical survivor", 804: "historical removed"}
    ex.load_strategies = AsyncMock(side_effect=lambda: setattr(ex, "strategies", [_strategy(803)]))
    ex.md_feed = SimpleNamespace(subscribe_instrument=AsyncMock(return_value=True), unsubscribe_instrument=MagicMock())
    ex._reconcile_positions = AsyncMock()
    events = []
    ex._record_containment = MagicMock(side_effect=lambda *args, **kwargs: events.append((args, kwargs)))

    await ex._reload_strategies()

    assert ex._follower_divergence_streak_ts == {(803, "BX-A"): 10.0}
    assert ex._copy_leg_halted == {803: "historical survivor"}
    assert ex._copy_episode_entry_permitted(_strategy(803), "MYM.v.0") == (True, None)
    assert any(event[0] == ("strategy_reload", "removed_seat_pruned") for event in events)


@pytest.mark.asyncio
async def test_removed_follower_prunes_legacy_incident_with_exact_receipt():
    ex = _executor()
    strategy = _strategy()
    follower = strategy.follower_accounts[0]
    ex._copy_leg_halted[strategy.id] = "historical incident"
    ex._copy_leg_halt_last_divergence[strategy.id] = 10.0
    ex._follower_divergence_active.add((strategy.id, follower))
    ex._follower_divergence_streak[(strategy.id, follower)] = 3
    ex._follower_divergence_streak_ts[(strategy.id, follower)] = 9.0
    events = []
    ex._record_containment = MagicMock(side_effect=lambda *args, **kwargs: events.append((args, kwargs)))
    strategy.follower_accounts = []

    await ex._check_and_track_follower_divergences(strategy)

    assert ex._copy_leg_halted == {}
    assert ex._follower_divergence_active == set()
    assert ex._follower_divergence_streak == {}
    receipt = next(event for event in events if event[0] == ("legacy_copy_leg_halt", "follower_removed_pruned"))
    assert receipt[1]["strategy"].id == strategy.id
    assert receipt[1]["before"]["reason"] == "historical incident"
    assert receipt[1]["halt_enabled"] is False
    assert ex._copy_episode_entry_permitted(strategy, "MYM.v.0") == (True, None)


@pytest.mark.asyncio
async def test_new_divergence_keeps_alert_evidence_without_activation_receipt():
    ex, strategy = _executor(), _strategy()
    ex._record_containment = MagicMock()
    events = []
    ex._record_rejection_event = MagicMock(side_effect=lambda **kwargs: events.append(kwargs))
    settings = SimpleNamespace(
        ralph_auto_flatten_follower_divergence=False,
        ralph_follower_divergence_streak_ttl_minutes=180,
    )
    with patch("src.config.get_settings", return_value=settings), patch(
        "src.live._alert_dedup.should_fire", AsyncMock(return_value=True)
    ):
        for _ in range(4):
            await ex._handle_follower_divergences(strategy, [(strategy.follower_accounts[0], 1, 0)])
    await asyncio.sleep(0)

    assert ex._record_containment.call_count == 0
    assert all(event["event_type"] != "follower_divergence_halt" for event in events)
    assert ex._follower_divergence_streak[(strategy.id, strategy.follower_accounts[0])] == 4
