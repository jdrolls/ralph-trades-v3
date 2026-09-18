"""Tests for issue #1432: self-clearing copy-leg new-entry halt.

Logic-only tests use ``StrategyExecutor.__new__`` so no broker, database, or
network constructor is reached.
"""
from __future__ import annotations

import asyncio
import inspect
import time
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
    ex._follower_divergence_streak_ts = {}
    ex._copy_leg_halted = {}
    ex._copy_leg_halt_last_divergence = {}
    ex._last_follower_check_ok = False
    ex._last_follower_check_sim_net = None
    ex._record_rejection_event = MagicMock()
    ex._notify_copy_leg_halt = AsyncMock()
    return ex


async def _handle_fired(
    ex: StrategyExecutor,
    strategy: SimpleNamespace,
    *,
    halt_streak: int = 3,
    ttl_minutes: int = 180,
    clear_minutes: int = 60,
) -> None:
    settings = SimpleNamespace(
        ralph_auto_flatten_follower_divergence=False,
        ralph_follower_divergence_halt_streak=halt_streak,
        ralph_follower_divergence_streak_ttl_minutes=ttl_minutes,
        ralph_follower_divergence_halt_clear_minutes=clear_minutes,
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
    ex._last_follower_check_sim_net = 2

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
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 1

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
    ex._last_follower_check_sim_net = 1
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
    assert ex._last_follower_check_sim_net is None

    ex.ct_trader.get_positions = AsyncMock(return_value=[])
    assert await ex._check_follower_divergence(strategy) == []
    assert ex._last_follower_check_ok is True
    assert ex._last_follower_check_sim_net == 0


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


def test_production_clear_minutes_default_is_sticky():
    from src.config import Settings

    field = Settings.model_fields["ralph_follower_divergence_halt_clear_minutes"]
    assert field.default == 0


@pytest.mark.asyncio
async def test_flat_resolve_retains_streak_so_next_fired_alert_arms_halt():
    ex = _executor()
    strategy = _strategy()
    follower = strategy.follower_accounts[0]

    await _handle_fired(ex, strategy)
    await _handle_fired(ex, strategy)
    ex._follower_divergence_active.add((strategy.id, follower))
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0

    with patch("src.live._alert_dedup.acknowledge", AsyncMock()):
        await ex._check_and_track_follower_divergences(strategy)

    assert ex._follower_divergence_streak[(strategy.id, follower)] == 2
    await _handle_fired(ex, strategy)
    assert strategy.id in ex._copy_leg_halted


@pytest.mark.asyncio
async def test_informative_resolve_pops_streak_and_clears_halt_with_proof_reason():
    ex = _executor()
    strategy = _strategy()
    follower = strategy.follower_accounts[0]
    ex._copy_leg_halted[strategy.id] = "prior halt"
    ex._follower_divergence_streak[(strategy.id, follower)] = 3
    ex._follower_divergence_streak_ts[(strategy.id, follower)] = 123.0
    ex._follower_divergence_active.add((strategy.id, follower))
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 2

    with patch("src.live._alert_dedup.acknowledge", AsyncMock()):
        await ex._check_and_track_follower_divergences(strategy)
    await asyncio.sleep(0)

    assert strategy.id not in ex._copy_leg_halted
    assert (strategy.id, follower) not in ex._follower_divergence_streak
    assert (strategy.id, follower) not in ex._follower_divergence_streak_ts
    assert ex._record_rejection_event.call_args.kwargs["reason"] == "divergence_resolved"


@pytest.mark.asyncio
async def test_flat_resolve_before_dwell_keeps_halt_without_clear_audit_row():
    ex = _executor()
    strategy = _strategy()
    ex._copy_leg_halted[strategy.id] = "prior halt"
    # Anchor to the real clock: time.monotonic() is boot-relative on Linux, so a
    # literal sentinel would make the dwell arithmetic depend on host uptime.
    ex._copy_leg_halt_last_divergence[strategy.id] = time.monotonic()
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0

    await ex._check_and_track_follower_divergences(strategy)

    assert strategy.id in ex._copy_leg_halted
    assert not any(
        call.kwargs.get("action_taken") == "halt_cleared"
        for call in ex._record_rejection_event.call_args_list
    )


@pytest.mark.asyncio
async def test_flat_resolve_after_dwell_clears_with_quiet_dwell_reason():
    ex = _executor()
    strategy = _strategy()
    ex._copy_leg_halted[strategy.id] = "prior halt"
    ex._copy_leg_halt_last_divergence[strategy.id] = time.monotonic() - 7200.0
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0
    settings = SimpleNamespace(ralph_follower_divergence_halt_clear_minutes=60)

    with patch("src.config.get_settings", return_value=settings):
        await ex._check_and_track_follower_divergences(strategy)
    await asyncio.sleep(0)

    assert strategy.id not in ex._copy_leg_halted
    assert ex._record_rejection_event.call_args.kwargs["reason"] == "divergence_quiet_dwell"


@pytest.mark.asyncio
async def test_zero_clear_minutes_is_sticky_until_informative_resolve():
    ex = _executor()
    strategy = _strategy()
    ex._copy_leg_halted[strategy.id] = "prior halt"
    ex._copy_leg_halt_last_divergence[strategy.id] = time.monotonic() - 7200.0
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0
    settings = SimpleNamespace(ralph_follower_divergence_halt_clear_minutes=0)

    with patch("src.config.get_settings", return_value=settings):
        await ex._check_and_track_follower_divergences(strategy)
    assert strategy.id in ex._copy_leg_halted

    ex._last_follower_check_sim_net = 1
    with patch("src.config.get_settings", return_value=settings):
        await ex._check_and_track_follower_divergences(strategy)
    assert strategy.id not in ex._copy_leg_halted


@pytest.mark.asyncio
async def test_missing_clear_setting_defaults_sticky_until_positive_runtime_proof():
    """#1967: all-flat quiet time must not claim a dead copier recovered.

    Production had no env override, so the fallback is part of the money-path
    contract: only a later non-flat source/follower match may release the halt.
    """
    ex = _executor()
    strategy = _strategy()
    ex._copy_leg_halted[strategy.id] = "prior halt"
    ex._copy_leg_halt_last_divergence[strategy.id] = time.monotonic() - 7200.0
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0

    with patch("src.config.get_settings", return_value=SimpleNamespace()):
        await ex._check_and_track_follower_divergences(strategy)
    assert strategy.id in ex._copy_leg_halted

    ex._last_follower_check_sim_net = 1
    with patch("src.config.get_settings", return_value=SimpleNamespace()):
        await ex._check_and_track_follower_divergences(strategy)
    assert strategy.id not in ex._copy_leg_halted


@pytest.mark.asyncio
async def test_settings_failure_falls_back_to_sticky_halt(caplog):
    """A config read failure must fail closed instead of timing the halt out."""
    ex = _executor()
    strategy = _strategy()
    ex._copy_leg_halted[strategy.id] = "prior halt"
    ex._copy_leg_halt_last_divergence[strategy.id] = time.monotonic() - 7200.0
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0

    with patch("src.config.get_settings", side_effect=RuntimeError("config unavailable")):
        await ex._check_and_track_follower_divergences(strategy)

    assert strategy.id in ex._copy_leg_halted
    assert "copy_leg_halt_clear_config_unavailable" in caplog.text


@pytest.mark.asyncio
async def test_streak_ttl_resets_retained_incident_before_next_alert():
    ex = _executor()
    strategy = _strategy()
    follower = strategy.follower_accounts[0]
    ex._follower_divergence_streak[(strategy.id, follower)] = 2
    ex._follower_divergence_streak_ts[(strategy.id, follower)] = time.monotonic() - 7200.0

    await _handle_fired(ex, strategy, ttl_minutes=1)

    assert ex._follower_divergence_streak[(strategy.id, follower)] == 1
    assert strategy.id not in ex._copy_leg_halted


@pytest.mark.asyncio
async def test_follower_check_stamps_sim_net_on_reconfirmed_read():
    ex = _executor()
    strategy = _strategy()
    sim = SimpleNamespace(instrument="MYM", account_name=strategy.broker_account_name, net_pos=2)
    follower = SimpleNamespace(instrument="MYM", account_name=strategy.follower_accounts[0], net_pos=0)
    ex.ct_trader = SimpleNamespace(get_positions=AsyncMock(side_effect=[[sim, follower], [sim, follower]]))

    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        assert await ex._check_follower_divergence(strategy) == [(strategy.follower_accounts[0], 2, 0)]

    assert ex._last_follower_check_ok is True
    assert ex._last_follower_check_sim_net == 2


@pytest.mark.asyncio
async def test_reload_preserves_new_halt_state_only_for_surviving_strategies():
    ex = _executor()
    survivor, removed = _strategy(803), _strategy(804)
    ex.strategies = [survivor, removed]
    ex._pending_orders = []
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._follower_divergence_streak_ts = {(803, "BX-A"): 10.0, (804, "BX-B"): 20.0}
    ex._copy_leg_halt_last_divergence = {803: 30.0, 804: 40.0}
    ex.load_strategies = AsyncMock(side_effect=lambda: setattr(ex, "strategies", [_strategy(803)]))
    ex.md_feed = SimpleNamespace(subscribe_instrument=AsyncMock(return_value=True), unsubscribe_instrument=MagicMock())
    ex._reconcile_positions = AsyncMock()

    await ex._reload_strategies()

    assert ex._follower_divergence_streak_ts == {(803, "BX-A"): 10.0}
    assert ex._copy_leg_halt_last_divergence == {803: 30.0}


@pytest.mark.asyncio
async def test_reload_keeps_a_halt_armed_during_the_load_strategies_await():
    """A halt armed by a concurrent task inside the reload await must survive.

    `_reload_strategies` snapshots state, then awaits `load_strategies()`. A
    follower-divergence task can arm a halt inside that window. Rebuilding the
    dicts from the pre-await snapshot would silently drop that halt and re-open
    the entry gate on a seat whose mirror leg is dead — so reload PRUNES.
    """
    ex = _executor()
    ex.strategies = [_strategy(803)]
    ex._pending_orders = []
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex.md_feed = SimpleNamespace(
        subscribe_instrument=AsyncMock(return_value=True),
        unsubscribe_instrument=MagicMock(),
    )
    ex._reconcile_positions = AsyncMock()

    async def _load_and_arm_midway() -> None:
        # The yield is the whole point: it models the real await inside
        # load_strategies() during which another task can arm the halt.
        await asyncio.sleep(0)
        ex._copy_leg_halted[803] = "armed mid-reload"
        ex._copy_leg_halt_last_divergence[803] = time.monotonic()
        ex._follower_divergence_streak[(803, "BX-A")] = 3
        ex._follower_divergence_streak_ts[(803, "BX-A")] = time.monotonic()
        ex.strategies = [_strategy(803)]

    ex.load_strategies = AsyncMock(side_effect=_load_and_arm_midway)

    await ex._reload_strategies()

    assert ex._copy_leg_halted.get(803) == "armed mid-reload"
    assert 803 in ex._copy_leg_halt_last_divergence
    assert ex._follower_divergence_streak.get((803, "BX-A")) == 3


@pytest.mark.asyncio
async def test_armed_halt_without_a_timestamp_backfills_instead_of_wedging():
    """A missing dwell anchor must start the dwell, not re-anchor every poll."""
    ex = _executor()
    strategy = _strategy()
    ex._copy_leg_halted[strategy.id] = "prior halt"
    ex._copy_leg_halt_last_divergence.clear()
    ex._check_follower_divergence = AsyncMock(return_value=[])
    ex._last_follower_check_ok = True
    ex._last_follower_check_sim_net = 0
    settings = SimpleNamespace(ralph_follower_divergence_halt_clear_minutes=60)

    with patch("src.config.get_settings", return_value=settings):
        await ex._check_and_track_follower_divergences(strategy)
    # Backfilled, halt held (dwell has not elapsed yet).
    assert strategy.id in ex._copy_leg_halted
    anchor = ex._copy_leg_halt_last_divergence[strategy.id]

    # A later poll must NOT re-anchor — otherwise the seat stays halted forever.
    with patch("src.config.get_settings", return_value=settings):
        await ex._check_and_track_follower_divergences(strategy)
    assert ex._copy_leg_halt_last_divergence[strategy.id] == anchor

    # Once that anchor ages past the dwell, the halt releases.
    ex._copy_leg_halt_last_divergence[strategy.id] = time.monotonic() - 7200.0
    with patch("src.config.get_settings", return_value=settings):
        await ex._check_and_track_follower_divergences(strategy)
    await asyncio.sleep(0)
    assert strategy.id not in ex._copy_leg_halted
