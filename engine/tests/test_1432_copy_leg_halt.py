"""Tests for issue #1432: self-clearing copy-leg new-entry halt.

Logic-only tests use ``StrategyExecutor.__new__`` so no broker, database, or
network constructor is reached.
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


def _strategy(
    sid: int = 803, followers: tuple[str, ...] = ("BX-M103090070163",)
) -> SimpleNamespace:
    return SimpleNamespace(
        id=sid,
        broker_account_name="SimCT-Bulenox-1",
        follower_accounts=list(followers),
        live_instrument_id="MYM.v.0",
        instrument_id="MYM.v.0",
        strategy_type_id="orb",
    )


def _executor() -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex._follower_divergence_active = set()
    ex._follower_divergence_streak = {}
    ex._copy_leg_halted = {}
    ex._last_follower_check_ok = False
    ex._record_rejection_event = MagicMock()
    ex._notify_copy_leg_halt = AsyncMock()
    return ex


async def _handle_fired(
    ex: StrategyExecutor, strategy: SimpleNamespace, *, halt_streak: int = 3
) -> None:
    settings = SimpleNamespace(
        ralph_auto_flatten_follower_divergence=False,
        ralph_follower_divergence_halt_streak=halt_streak,
    )
    with (
        patch("src.config.get_settings", return_value=settings),
        patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)),
    ):
        await ex._handle_follower_divergences(
            strategy, [(strategy.follower_accounts[0], 1, 0)]
        )
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_arms_at_configured_fired_streak():
    ex = _executor()
    strategy = _strategy()

    await _handle_fired(ex, strategy)
    await _handle_fired(ex, strategy)
    assert strategy.id not in ex._copy_leg_halted

    await _handle_fired(ex, strategy)
    assert strategy.id in ex._copy_leg_halted
    assert ex._follower_divergence_streak[(strategy.id, strategy.follower_accounts[0])] == 3


@pytest.mark.asyncio
async def test_arms_exactly_once_per_halt_episode():
    ex = _executor()
    strategy = _strategy()

    for _ in range(5):
        await _handle_fired(ex, strategy)

    assert ex._notify_copy_leg_halt.await_count == 1
    assert ex._copy_leg_halted[strategy.id] == (
        "follower=BX-M103090070163 streak=3 instrument=MYM.v.0"
    )


@pytest.mark.asyncio
async def test_dedup_suppressed_alerts_do_not_advance_streak():
    ex = _executor()
    strategy = _strategy()
    settings = SimpleNamespace(
        ralph_auto_flatten_follower_divergence=False,
        ralph_follower_divergence_halt_streak=3,
    )
    with (
        patch("src.config.get_settings", return_value=settings),
        patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)),
    ):
        for _ in range(10):
            await ex._handle_follower_divergences(
                strategy, [(strategy.follower_accounts[0], 1, 0)]
            )

    assert ex._follower_divergence_streak == {}
    assert ex._copy_leg_halted == {}


@pytest.mark.asyncio
async def test_resolve_clears_halt_and_streak():
    ex = _executor()
    strategy = _strategy()
    await _handle_fired(ex, strategy)
    await _handle_fired(ex, strategy)
    await _handle_fired(ex, strategy)
    ex._follower_divergence_active.add((strategy.id, strategy.follower_accounts[0]))
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True

    with patch("src.live._alert_dedup.acknowledge", AsyncMock()):
        await ex._check_and_track_follower_divergences(strategy)
    await asyncio.sleep(0)

    assert strategy.id not in ex._copy_leg_halted
    assert (strategy.id, strategy.follower_accounts[0]) not in ex._follower_divergence_streak


@pytest.mark.asyncio
async def test_partial_resolve_keeps_halt():
    follower_a, follower_b = "BX-A", "BX-B"
    ex = _executor()
    strategy = _strategy(followers=(follower_a, follower_b))
    ex._copy_leg_halted[strategy.id] = "follower=BX-A streak=3 instrument=MYM.v.0"
    ex._follower_divergence_streak = {(strategy.id, follower_a): 3, (strategy.id, follower_b): 3}
    ex._follower_divergence_active = {(strategy.id, follower_a), (strategy.id, follower_b)}
    ex._check_follower_divergence = AsyncMock(return_value=[(follower_b, 1, 0)])
    ex._handle_follower_divergences = AsyncMock()

    with patch("src.live._alert_dedup.acknowledge", AsyncMock()):
        await ex._check_and_track_follower_divergences(strategy)

    assert strategy.id in ex._copy_leg_halted
    assert (strategy.id, follower_a) not in ex._follower_divergence_streak
    assert (strategy.id, follower_b) in ex._follower_divergence_streak


@pytest.mark.asyncio
async def test_losing_follower_accounts_clears_halt_and_streak():
    ex = _executor()
    strategy = _strategy()
    follower = strategy.follower_accounts[0]
    ex._copy_leg_halted[strategy.id] = "follower=BX-M103090070163 streak=3 instrument=MYM.v.0"
    ex._follower_divergence_streak[(strategy.id, follower)] = 3
    strategy.follower_accounts = []

    await ex._check_and_track_follower_divergences(strategy)

    assert strategy.id not in ex._copy_leg_halted
    assert (strategy.id, follower) not in ex._follower_divergence_streak


@pytest.mark.asyncio
async def test_failed_read_does_not_clear_halt_but_clean_read_does():
    """An ambiguous [] must retain the halt until CT has read cleanly."""
    ex = _executor()
    strategy = _strategy()
    reason = "follower=BX-M103090070163 streak=3 instrument=MYM.v.0"
    ex._copy_leg_halted[strategy.id] = reason
    ex._check_follower_divergence = AsyncMock(return_value=[])

    ex._last_follower_check_ok = False
    await ex._check_and_track_follower_divergences(strategy)
    assert ex._copy_leg_halted[strategy.id] == reason

    ex._last_follower_check_ok = True
    await ex._check_and_track_follower_divergences(strategy)
    await asyncio.sleep(0)
    assert strategy.id not in ex._copy_leg_halted
    assert ex._notify_copy_leg_halt.await_args.args[1] == reason


@pytest.mark.asyncio
async def test_follower_check_records_read_status_for_failure_and_clean_read():
    """The detector distinguishes a failed CT read from a clean all-flat read."""
    ex = _executor()
    strategy = _strategy()
    ex.ct_trader = SimpleNamespace(
        get_positions=AsyncMock(side_effect=RuntimeError("CT down"))
    )

    assert await ex._check_follower_divergence(strategy) == []
    assert ex._last_follower_check_ok is False

    ex.ct_trader.get_positions = AsyncMock(return_value=[])
    assert await ex._check_follower_divergence(strategy) == []
    assert ex._last_follower_check_ok is True


@pytest.mark.asyncio
async def test_non_positive_halt_streak_disables_feature():
    ex = _executor()
    strategy = _strategy()

    for _ in range(10):
        await _handle_fired(ex, strategy, halt_streak=0)

    assert strategy.id not in ex._copy_leg_halted
    assert ex._notify_copy_leg_halt.await_count == 0


def test_entry_gate_is_wired_into_the_signal_loop():
    """A unit test cannot drive the 500-line loop, so pin the gate and its position."""
    ex = _executor()
    assert not ex._copy_leg_halted.get(803)
    ex._copy_leg_halted[803] = "follower=BX-M103090070163 streak=3 instrument=MYM.v.0"
    assert ex._copy_leg_halted.get(803)
    source = inspect.getsource(StrategyExecutor.run)
    failure_recovery = source.index("self._failure_recovery_until.get(")
    copy_leg_halt = source.index("self._copy_leg_halted.get(strategy.id)")
    live_only_block = source.index("self._live_only_entry_block(")
    assert failure_recovery < copy_leg_halt < live_only_block
