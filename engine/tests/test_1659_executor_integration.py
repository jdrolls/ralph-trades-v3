"""Executor-level #1659 containment regressions; no broker/transport calls."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.copy_episode import CopyEpisode, CopyEpisodeTracker, CopyRoute, CopyRouteKey
from src.live.executor import StrategyExecutor
from src.live.feature_router import FeatureRouter

_CANARY_TEST_SPEC = importlib.util.spec_from_file_location(
    "test_copy_path_canary", Path(__file__).with_name("test_copy_path_canary.py"),
)
assert _CANARY_TEST_SPEC is not None and _CANARY_TEST_SPEC.loader is not None
_CANARY_TESTS = importlib.util.module_from_spec(_CANARY_TEST_SPEC)
sys.modules[_CANARY_TEST_SPEC.name] = _CANARY_TESTS
_CANARY_TEST_SPEC.loader.exec_module(_CANARY_TESTS)
ExecutionTests = _CANARY_TESTS.ExecutionTests
FakeTrader = _CANARY_TESTS.FakeTrader
FillDb = _CANARY_TESTS.FillDb
canary = _CANARY_TESTS.canary

T0 = datetime(2026, 9, 1, 14, 0, tzinfo=timezone.utc)


def _strategy(
    *,
    source="SimCT-Apex-1",
    followers=("APEX2573690000058",),
    contract="NQ SEP26",
    live_contract=None,
    instrument_id=None,
    strategy_id=1659,
):
    return SimpleNamespace(
        id=strategy_id,
        broker_account_name=source,
        follower_accounts=list(followers),
        canonical_contract=contract,
        live_instrument_id=contract if live_contract is None else live_contract,
        instrument_id=instrument_id,
    )


def _executor() -> StrategyExecutor:
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._copy_episode_tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    executor._copy_episode_halts_hydrated = True
    executor._copy_episode_halt_load_failed = False
    executor._copy_episode_source_identities = {}
    executor._follower_divergence_active = set()
    executor._follower_divergence_streak = {}
    executor._follower_divergence_streak_ts = {}
    executor._copy_leg_halted = {}
    executor._copy_leg_halt_last_divergence = {}
    executor._last_follower_check_ok = True
    executor._last_follower_check_sim_net = 0
    # Keep the restored episode open relative to the observation clock so
    # this test exercises identity recovery, not exit-debounce terminalization.
    from unittest.mock import patch as mock_patch
    executor._copy_episode_halt_enabled = True
    executor._copy_entry_reject_recovery_enabled = False
    return executor


@pytest.mark.parametrize("strategy_id,source,follower,contract", [
    (1308, "SimCT-Bulenox-3", "BX103090-09", "CL NOV26"),
    (803, "SimCT-Bulenox-1", "BX-M103090070163", "MYM SEP26"),
])
def test_historical_route_and_legacy_halts_never_require_rearm(
    strategy_id, source, follower, contract,
):
    executor = _executor()
    strategy = _strategy(
        strategy_id=strategy_id, source=source, followers=(follower,), contract=contract,
    )
    route_key = CopyRouteKey(source, follower, contract)
    executor._copy_episode_tracker.restore_halts({route_key})
    executor._copy_episode_halts_hydrated = False
    executor._copy_leg_halted[strategy_id] = "legacy persisted in-memory state"
    executor._hydrate_copy_episode_halts = MagicMock(return_value=False)

    assert executor._copy_episode_entry_permitted(strategy, contract) == (True, None)
    executor._hydrate_copy_episode_halts.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_id,source,follower,contract", [
    (1308, "SimCT-Bulenox-3", "BX103090-09", "CL NOV26"),
    (803, "SimCT-Bulenox-1", "BX-M103090070163", "MYM SEP26"),
])
async def test_successful_canary_signal_dispatches_with_historical_unrearmed_route(
    strategy_id, source, follower, contract,
):
    executor = _executor()
    strategy = _strategy(strategy_id=strategy_id, source=source, followers=(follower,), contract=contract)
    strategy.role = "bench"
    strategy.executor_revision = "canary"
    strategy.entry_timing_mode = "signal_close"
    strategy._last_entry_bar_time = None
    strategy.current_position = 0
    key = CopyRouteKey(source, follower, contract)
    executor._copy_episode_tracker.restore_halts({key})
    executor._copy_leg_halted[strategy_id] = "legacy historical incident"
    pair = canary.Pair(source, follower, "bulenox", strategy_id, "CL" if strategy_id == 1308 else "MYM", 5.0, 1.25, 2.0)
    symbol = "CL" if strategy_id == 1308 else "MYM"
    instrument_id = "CL.v.0" if symbol == "CL" else "MYM.v.0"
    trader = FakeTrader()
    db = FillDb(1, 1, leader_account=source, follower_account=follower)
    outcome = await ExecutionTests()._execute_async(
        db, trader, pair=pair, instrument_id=instrument_id, symbol=symbol,
    )
    assert outcome.verdict == canary.VERDICT_PASS
    assert outcome.flat_verified
    # The canary submits the source order; the fake FillDb supplies its mirrored follower fill.
    assert trader.orders == [(source, instrument_id)]
    assert db.leader_fills == db.mirror_fills == 1
    assert trader.flattens == [(source, instrument_id)]

    executor.feature_router = FeatureRouter({})
    executor._send_order_now = AsyncMock()
    rearm = MagicMock(return_value=False)
    executor.rearm_copy_episode_route = rearm
    historical_halts = executor._copy_episode_tracker.halted_routes

    with patch("src.live.executor.exercised_signal_context", return_value=None):
        await executor.execute_signal(strategy, {"action": "Buy", "_bar_time": "bar-1"})

    executor._send_order_now.assert_awaited_once()
    assert executor._send_order_now.await_args.args[0] is strategy
    assert executor._send_order_now.await_args.args[1]["action"] == "Buy"
    rearm.assert_not_called()
    assert executor._copy_episode_tracker.halted_routes == historical_halts
    assert executor._copy_episode_tracker.is_halted(key)
    assert executor._copy_episode_entry_permitted(strategy, contract) == (True, None)


@pytest.mark.asyncio
async def test_apex_20260901_source_only_roundtrip_records_evidence_without_entry_lock():
    """Regression: Apex NQ source entry/exit and zero follower executions."""
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "local-apex")

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)), patch.object(
        executor, "_notify_copy_episode_missed_roundtrip", AsyncMock()
    ) as notifier:
        await executor._observe_copy_episode(
            strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
            source_position=1, follower_position=0, observed_at=T0, source_trade_id=route.source_trade_id,
            complete=True,
        )
        await executor._observe_copy_episode(
            strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
            source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1),
            source_trade_id=route.source_trade_id, complete=True,
        )

    assert executor._copy_episode_tracker.episode(route).state == "follower_missed_roundtrip"
    assert not executor._copy_episode_tracker.is_halted(route)
    allowed, reason = executor._copy_episode_entry_permitted(strategy, "NQ SEP26")
    assert allowed and reason is None
    notifier.assert_awaited_once()


@pytest.mark.asyncio
async def test_bulenox_mym_copy_pass_and_expected_lag_do_not_halt():
    executor = _executor()
    strategy = _strategy(source="SimCT-Bulenox-1", followers=("BX-M103090070163",), contract="MYM SEP26")
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "MYM SEP26", "local-mym")

    await executor._observe_copy_episode(
        strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
        source_position=-1, follower_position=0, observed_at=T0, source_trade_id=route.source_trade_id, complete=True,
    )
    # One settled observation tick of follower lag is normal.
    await executor._observe_copy_episode(
        strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
        source_position=-1, follower_position=-1, observed_at=T0 + timedelta(seconds=1),
        source_trade_id=route.source_trade_id, complete=True,
    )
    await executor._observe_copy_episode(
        strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
        source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=2),
        source_trade_id=route.source_trade_id, complete=True,
    )
    # #2141: the first flat follower read is provisional; the next confirms it.
    assert executor._copy_episode_tracker.episode(route).state == "open"
    await executor._observe_copy_episode(
        strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
        source_position=0, follower_position=0, observed_at=T0 + timedelta(minutes=5),
        source_trade_id=route.source_trade_id, complete=True,
    )

    assert executor._copy_episode_tracker.episode(route).state == "copy_pass"
    assert not executor._copy_episode_tracker.is_halted(route)


@pytest.mark.asyncio
async def test_2141_follower_open_after_source_exit_pages_late_exit_once():
    """2026-10-08 episode 4006 shape: follower held the leg after source exit."""
    executor = _executor()
    strategy = _strategy(source="SimCT-Apex-4", followers=("APEX2573690000066",), contract="NG.v.0")
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NG.v.0", "local-ng")

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)), patch.object(
        executor, "_notify_copy_episode_missed_roundtrip", AsyncMock()
    ) as notifier:
        for offset, source, follower in [
            (timedelta(0), 1, 1), (timedelta(minutes=25), 0, 1),
            (timedelta(minutes=31), 0, 1), (timedelta(minutes=36), 0, 1),
        ]:
            await executor._observe_copy_episode(
                strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
                source_position=source, follower_position=follower, observed_at=T0 + offset,
                source_trade_id=route.source_trade_id, complete=True,
            )

    episode = executor._copy_episode_tracker.episode(route)
    assert episode.state == "follower_late_exit"
    assert episode.causal_classification == "follower_open_after_source_exit"
    notifier.assert_awaited_once()
    assert executor._copy_episode_entry_permitted(strategy, "NG.v.0") == (True, None)


@pytest.mark.asyncio
async def test_2141_late_exit_found_at_supersession_still_pages():
    executor = _executor()
    strategy = _strategy(source="SimCT-Apex-4", followers=("APEX2573690000066",), contract="NG.v.0")
    old = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NG.v.0", "trade-1")
    new = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NG.v.0", "trade-2")

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)), patch.object(
        executor, "_notify_copy_episode_missed_roundtrip", AsyncMock()
    ) as notifier:
        for route, offset, source, follower in [
            (old, timedelta(0), 1, 1), (old, timedelta(minutes=1), 0, 0),
            (new, timedelta(minutes=6), -1, 1),
        ]:
            await executor._observe_copy_episode(
                strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
                source_position=source, follower_position=follower, observed_at=T0 + offset,
                source_trade_id=route.source_trade_id, complete=True,
            )

    superseded = executor._copy_episode_tracker.episode(old)
    assert superseded.state == "follower_late_exit"
    notifier.assert_awaited_once()
    assert notifier.await_args.args[1] is superseded
    assert executor._copy_episode_entry_permitted(strategy, "NG.v.0") == (True, None)


@pytest.mark.asyncio
async def test_later_flat_preserves_historical_halt_without_entry_veto():
    executor, strategy = _executor(), _strategy()
    key = CopyRouteKey(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26")
    executor._copy_episode_tracker.restore_halts({key})

    await executor._observe_copy_episodes_from_divergences(strategy, [])
    assert executor._copy_episode_tracker.is_halted(key)

    restarted = _executor()
    restarted._copy_episode_tracker.restore_halts({key})
    allowed, reason = restarted._copy_episode_entry_permitted(strategy, "NQ SEP26")
    assert allowed and reason is None


@pytest.mark.asyncio
async def test_rehydrated_open_episode_recovers_identity_on_source_flat_read():
    executor, strategy = _executor(), _strategy()
    executor._copy_episode_tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "restored-intent")
    # Anchor the restored open episode to this observation window so the test
    # covers identity recovery without elapsed exit-debounce terminalization.
    episode = CopyEpisode(route=route, source_entry_at=datetime.now(timezone.utc), state="open")
    module = __import__(StrategyExecutor.__module__, fromlist=["load_open_copy_episodes"])
    executor._copy_episode_halts_hydrated = False
    executor._copy_episode_source_identities = {}
    executor._last_follower_check_ok = True
    executor._last_follower_check_sim_net = 0

    with patch.object(module, "load_active_copy_route_halts", return_value={route.halt_key}), patch.object(
        module, "load_open_copy_episodes", return_value=[episode]
    ), patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)):
        await executor._observe_copy_episodes_from_divergences(strategy, [])

    assert executor._copy_episode_source_identities[(strategy.id, route.source_account, route.follower_account, route.canonical_contract)] == route.source_trade_id
    assert executor._copy_episode_tracker.episode(route).route.source_trade_id == route.source_trade_id
    assert executor._copy_episode_tracker.is_halted(route.halt_key)
    assert executor._copy_episode_entry_permitted(strategy, route.canonical_contract) == (True, None)
    assert executor._copy_episode_halts_hydrated is True


@pytest.mark.asyncio
async def test_hydration_read_failure_does_not_block_entry_and_retries():
    executor, strategy = _executor(), _strategy()
    module = __import__(StrategyExecutor.__module__, fromlist=["load_active_copy_route_halts"])
    executor._copy_episode_halts_hydrated = False
    executor._last_follower_check_sim_net = 1
    executor._observe_copy_episode = AsyncMock()
    route = CopyRoute(
        strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "restored-intent",
    )
    episode = CopyEpisode(route=route, source_entry_at=datetime.now(timezone.utc), state="open")
    with patch.object(module, "load_active_copy_route_halts", side_effect=[RuntimeError("db"), set(), set()]) as loader, patch.object(
        module, "load_open_copy_episodes", return_value=[episode]
    ):
        await executor._observe_copy_episodes_from_divergences(strategy, [])
        executor._observe_copy_episode.assert_not_awaited()
        assert executor._copy_episode_entry_permitted(strategy, "NQ SEP26") == (True, None)
        await executor._observe_copy_episodes_from_divergences(strategy, [])
    # Successful hydration reads both ordinary halts and rejected-entry
    # evidence, so it retries the loader twice after the initial failed read.
    assert loader.call_count == 3
    assert executor._copy_episode_halts_hydrated is True
    executor._observe_copy_episode.assert_awaited_once()
    assert executor._observe_copy_episode.await_args.kwargs["source_trade_id"] == "restored-intent"


@pytest.mark.asyncio
async def test_divergence_handler_runs_when_episode_observation_hydration_fails():
    executor, strategy = _executor(), _strategy()
    executor.broker = "crosstrade"
    executor._copy_episode_halts_hydrated = False
    module = __import__(StrategyExecutor.__module__, fromlist=["load_active_copy_route_halts"])
    divergence = (strategy.follower_accounts[0], 1, 0)
    executor._check_follower_divergence = AsyncMock(return_value=[divergence])
    executor._handle_follower_divergences = AsyncMock()
    executor._observe_copy_episode = AsyncMock()
    with patch.object(module, "load_active_copy_route_halts", side_effect=RuntimeError("db")):
        await executor._check_and_track_follower_divergences(strategy)
    executor._observe_copy_episode.assert_not_awaited()
    executor._handle_follower_divergences.assert_awaited_once_with(strategy, [divergence])


@pytest.mark.asyncio
async def test_current_source_intent_wins_over_stale_rehydrated_episode():
    executor, strategy = _executor(), _strategy()
    executor._last_follower_check_sim_net = 1
    old_route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "old-intent")
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    tracker.observe(old_route, source_position=1, follower_position=0, observed_at=T0)
    executor._copy_episode_tracker = tracker
    strategy.current_execution_intent_id = "new-intent"
    executor._observe_copy_episode = AsyncMock()

    await executor._observe_copy_episodes_from_divergences(
        strategy, [(strategy.follower_accounts[0], 1, 0)]
    )

    assert executor._observe_copy_episode.await_args.kwargs["source_trade_id"] == "new-intent"


def test_pending_source_exit_blocks_exact_route_normal_entry():
    executor, strategy = _executor(), _strategy()
    executor._copy_episode_tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "pending-intent")
    executor._copy_episode_tracker.observe(route, source_position=1, follower_position=0, observed_at=T0)
    executor._copy_episode_tracker.observe(route, source_position=0, follower_position=0,
                                           observed_at=T0 + timedelta(seconds=1))

    assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") is None
    unrelated = _strategy(source="SimCT-Apex-2")
    assert executor._copy_episode_entry_block_reason(unrelated, "NQ SEP26") is None


def test_fanout_topology_does_not_gate_entry_or_rearm():
    executor = _executor()
    strategy = _strategy(followers=("APEX-A", "APEX-B"))
    allowed, reason = executor._copy_episode_entry_permitted(strategy, "NQ SEP26")
    assert allowed and reason is None
    assert not executor.rearm_copy_episode_route(
        strategy, follower_account="APEX-A", canonical_contract="NQ SEP26",
        verified_by="ops", verification_evidence="ticket", observation_complete=True,
        source_position=1, follower_position=1,
    )


def test_default_off_observation_mode_does_not_block_zero_follower_sim_strategy():
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    allowed, reason = executor._copy_episode_entry_permitted(
        _strategy(source="SimRalph-7", followers=()), "NQ SEP26"
    )
    assert allowed and reason is None


def test_unidentifiable_follower_topology_does_not_gate_strategy_entry():
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    executor._copy_entry_reject_recovery_enabled = True
    strategy = _strategy(contract="GC.v.0", followers=("APEX-A", ""))
    assert executor._copy_episode_entry_permitted(strategy, "GC.v.0") == (True, None)
    strategy.broker_account_name = ""
    assert executor._copy_episode_entry_permitted(strategy, "GC.v.0") == (True, None)
    strategy.broker_account_name = "SimCT-Apex-1"
    strategy.follower_accounts = None
    assert executor._copy_episode_entry_permitted(strategy, "GC.v.0") == (True, None)


@pytest.mark.parametrize("followers", [("APEX-A",), ("APEX-A", "APEX-B")])
def test_unidentified_contract_does_not_gate_strategy_entry(followers):
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    assert executor._copy_episode_entry_permitted(_strategy(followers=followers), "") == (True, None)


def test_canonical_contract_resolver_precedence_and_entry_halt_match():
    executor = _executor()
    strategy = _strategy(contract="NQ SEP26", live_contract="NQ 09-26", instrument_id="NQ")
    canonical_key = CopyRouteKey(
        strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26",
    )
    executor._copy_episode_tracker.restore_halts({canonical_key})

    assert executor._copy_episode_canonical_contract(strategy) == "NQ SEP26"
    assert executor._copy_episode_entry_block_reason(
        strategy, executor._copy_episode_canonical_contract(strategy),
    ) is None
    assert StrategyExecutor._copy_episode_canonical_contract(SimpleNamespace(
        canonical_contract="", live_instrument_id="NQ 09-26", instrument_id="NQ",
    )) == "NQ 09-26"
    assert StrategyExecutor._copy_episode_canonical_contract(SimpleNamespace(
        canonical_contract=None, live_instrument_id=None, instrument_id="NQ",
    )) == "NQ"
    assert StrategyExecutor._copy_episode_canonical_contract(SimpleNamespace(
        canonical_contract=None, live_instrument_id="", instrument_id=None,
    )) == ""


def test_rejected_route_halt_is_preserved_as_evidence_without_entry_veto():
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    strategy = _strategy(contract="GC.v.0")
    key = CopyRouteKey(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0")
    executor._copy_episode_tracker.restore_rejected_entry_halts({key})

    assert executor._copy_episode_tracker.is_rejected_entry_halted(key)
    assert executor._copy_episode_entry_block_reason(strategy, "GC.v.0") is None


def test_failed_forced_halt_reload_preserves_history_without_entry_veto():
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    strategy = _strategy(contract="GC.v.0")
    with patch("src.live.executor.load_active_copy_route_halts", side_effect=RuntimeError("database unavailable")):
        assert not executor._hydrate_copy_episode_halts(force=True)
        assert not executor._copy_episode_halts_hydrated
        assert executor._copy_episode_entry_permitted(strategy, "GC.v.0") == (True, None)


def test_unreadable_rejection_feed_remains_observable_without_entry_veto():
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    strategy = _strategy(contract="GC.v.0")
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0", "source-order")
    executor._copy_episode_tracker.arm_route_unavailable(route)
    executor._hydrate_copy_episode_halts = MagicMock(return_value=True)

    assert executor._copy_episode_tracker.halt_persistence_failed_for(route)
    assert executor._copy_episode_entry_permitted(strategy, "GC.v.0") == (True, None)


def test_verified_rearm_wins_over_late_reject_watch():
    tracker = CopyEpisodeTracker()
    route = CopyRoute("SimCT-Apex-1", "APEX2573690000063", "GC.v.0", "old-source-order")
    assert not tracker.arm_rejected_entry_halt(
        route, evidence={"nt_time": T0.isoformat()}, persist=lambda *_: None,
    )
    assert not tracker.is_halted(route)
    assert not tracker.halt_persistence_failed_for(route)


def test_entry_permission_does_not_recover_or_persist_rejection_state():
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    executor._copy_entry_reject_recovery_enabled = True
    strategy = _strategy(contract="GC.v.0")
    key = CopyRouteKey(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0")
    executor._copy_episode_tracker.restore_halts({key})
    executor._lookup_recent_copy_entry_rejection = MagicMock(return_value={
        "order_id": "nt-reject-2020", "order_action": "Buy", "order_type": "Market",
        "nt_time": T0, "native_reason": None,
    })

    with patch("src.live.executor.persist_rejected_entry_route_halt", return_value=True):
        assert executor._copy_episode_entry_block_reason(strategy, "GC.v.0") is None
    executor._lookup_recent_copy_entry_rejection.assert_not_called()
    assert not executor._copy_episode_tracker.is_rejected_entry_halted(key)


def test_rejection_observation_receipt_marks_halt_policy_disabled():
    executor = _executor()
    audit = SimpleNamespace(record=MagicMock())
    executor._containment_audit_state = lambda: audit
    tracker = CopyEpisodeTracker(record_containment=executor._record_copy_episode_containment)
    route = CopyRoute("SimCT-Apex-1", "APEX2573690000063", "GC.v.0", "source-order-2020")

    assert tracker.arm_rejected_entry_halt(
        route,
        evidence={"nt_time": T0.isoformat(), "order_id": "nt-reject-2020"},
        persist=lambda *_: True,
    )

    audit.record.assert_called_once()
    args, kwargs = audit.record.call_args
    assert args[:2] == ("copy_route_halt_persist", "succeeded")
    assert kwargs["after"]["reason"] == "follower_entry_rejected"
    assert kwargs["policy_snapshot"]["halt_enabled"] is False


@pytest.mark.asyncio
async def test_rejected_nt_event_is_recorded_without_rearm_requirement(caplog):
    executor = _executor()
    executor._copy_episode_halt_enabled = False
    strategy = _strategy(contract="GC.v.0")
    event_time = T0 + timedelta(seconds=2)
    executor._lookup_rejected_copy_entry_event = MagicMock(return_value={
        "order_id": "nt-reject-2020", "order_action": "Buy", "order_type": "Market",
        "nt_time": event_time, "native_reason": None,
    })
    with caplog.at_level("CRITICAL", logger="src.live.executor"), patch(
        "src.live.executor.persist_rejected_entry_route_halt", return_value=True,
    ) as persist:
        await executor._watch_async_copy_entry_reject(
            strategy, "GC.v.0", "Buy", T0, "source-order-2020", strategy.follower_accounts[0],
        )

    route = CopyRoute(
        strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0", "source-order-2020",
    )
    assert executor._copy_episode_tracker.is_rejected_entry_halted(route)
    assert "copy_follower_entry_rejected_observed" in caplog.text
    assert "entry_policy=observation_only" in caplog.text
    persist.assert_called_once()
    # The strategy can proceed immediately; the native rejection and persisted
    # route evidence remain available to operators and audit consumers.
    assert executor._copy_episode_entry_block_reason(strategy, "GC.v.0") is None
    assert executor._copy_episode_tracker.is_rejected_entry_halted(route)
    assert executor._copy_episode_tracker.rearm(
        route, verified_by="ops", verification_evidence="ticket-2020",
        persist_rearm=lambda *_: True,
    )
    assert not executor._copy_episode_tracker.is_halted(route)


@pytest.mark.asyncio
async def test_deferred_entry_dispatches_with_rejected_route_evidence_without_rearm():
    import pandas as pd

    executor = _executor()
    strategy = _strategy(contract="GC.v.0")
    key = CopyRouteKey(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0")
    executor._copy_episode_tracker.restore_rejected_entry_halts({key})
    executor._pending_next_bar_entries = {
        strategy.id: {
            "strategy": strategy,
            "signal": {"action": "Buy"},
            "bar_close_ts": "2026-09-01 14:00:00",
            "timeout_at_monotonic": float("inf"),
            "timeout_seconds": 30.0,
        },
    }
    executor._eval_pending_sim_accounts = set()
    executor.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=pd.DataFrame(
        [{"Close": 5000.0}], index=[pd.Timestamp("2026-09-01 14:01:00")],
    )))
    executor._send_order_now = AsyncMock()
    rearm = MagicMock(return_value=False)
    executor.rearm_copy_episode_route = rearm

    await executor._process_pending_next_bar_entries()

    executor._send_order_now.assert_awaited_once()
    assert executor._send_order_now.await_args.args[0] is strategy
    assert executor._send_order_now.await_args.args[1]["action"] == "Buy"
    assert executor._send_order_now.await_args.kwargs["mode"] == "next_bar_open"
    rearm.assert_not_called()
    assert executor._copy_episode_tracker.is_rejected_entry_halted(key)


@pytest.mark.asyncio
async def test_healthy_copy_reject_watch_does_not_halt_after_empty_window():
    executor = _executor()
    strategy = _strategy(contract="GC.v.0")
    executor._lookup_rejected_copy_entry_event = MagicMock(return_value=None)
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0", "source-order")

    with patch("src.live.executor._COPY_ENTRY_REJECT_WINDOW_S", 2), patch(
        "src.live.executor.asyncio.sleep", AsyncMock()
    ):
        await executor._watch_async_copy_entry_reject(
            strategy, "GC.v.0", "Buy", T0, route.source_trade_id, route.follower_account,
        )

    assert not executor._copy_episode_tracker.is_halted(route)
    assert not executor._copy_episode_tracker.halt_persistence_failed_for(route)


@pytest.mark.asyncio
async def test_copy_reject_feed_error_after_empty_read_closes_route():
    executor = _executor()
    strategy = _strategy(contract="GC.v.0")
    executor._lookup_rejected_copy_entry_event = MagicMock(
        side_effect=[None, RuntimeError("read unavailable")],
    )
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0", "source-order")

    with patch("src.live.executor._COPY_ENTRY_REJECT_WINDOW_S", 2), patch(
        "src.live.executor.asyncio.sleep", AsyncMock()
    ):
        await executor._watch_async_copy_entry_reject(
            strategy, "GC.v.0", "Buy", T0, route.source_trade_id, route.follower_account,
        )

    assert executor._copy_episode_tracker.is_halted(route)
    assert executor._copy_episode_tracker.halt_persistence_failed_for(route)


@pytest.mark.asyncio
async def test_rearmed_old_rejection_does_not_hide_later_rejection_in_watch():
    executor = _executor()
    strategy = _strategy(contract="GC.v.0")
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "GC.v.0", "24093")
    old = {"event_id": 1, "order_id": "old", "order_action": "Buy", "order_type": "Market", "nt_time": T0}
    new = {**old, "event_id": 2, "order_id": "new", "nt_time": T0 + timedelta(seconds=1)}
    executor._lookup_rejected_copy_entry_event = MagicMock(side_effect=[old, new])
    with patch("src.live.executor.persist_rejected_entry_route_halt", side_effect=[None, True]) as persist, patch(
        "src.live.executor.asyncio.sleep", AsyncMock()
    ):
        await executor._watch_async_copy_entry_reject(
            strategy, "GC.v.0", "Buy", T0, route.source_trade_id, route.follower_account,
        )
    assert persist.call_count == 2
    assert executor._copy_episode_tracker.is_rejected_entry_halted(route)
    assert executor._lookup_rejected_copy_entry_event.call_args.args[-3:-1] == (strategy.id, "24093")
    assert executor._lookup_rejected_copy_entry_event.call_args.args[-1] == [1]


def test_copy_reject_watch_query_requires_matching_source_order():
    executor = _executor()
    captured = {}

    class Result:
        def fetchone(self): return None

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, statement, params=None):
            if params and "live_order_id" in params:
                captured["sql"] = str(statement)
                captured["params"] = params
            return Result()

    with patch("src.live.executor.get_db", return_value=Session()):
        assert executor._lookup_rejected_copy_entry_event(
            "APEX2573690000063", "GC.v.0", "Buy", T0.replace(tzinfo=None),
            "GC.v.0", "SimCT-Apex-1", 1283, "24093", [11]
        ) is None
    assert captured["params"]["live_order_id"] == 24093
    assert captured["params"]["strategy_id"] == 1283
    assert captured["params"]["skipped_event_ids"] == [11]
    assert captured["params"]["since_ts"].tzinfo is not None
    assert "lo.id = :live_order_id" in captured["sql"]
    assert "e.id <> ALL(CAST(:skipped_event_ids AS bigint[]))" in captured["sql"]
    assert "ei.source_account = :source_account" in captured["sql"]
    assert "ei.canonical_contract = :canonical_contract" in captured["sql"]


def test_restart_recovery_uses_instrument_root_for_canonical_contract():
    executor = _executor()
    captured = {}

    class Result:
        def fetchone(self):
            return None

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, _sql, params=None):
            if params:
                captured.update(params)
            return Result()

    route = CopyRouteKey("SimCT-Apex-1", "APEX2573690000058", "GC.v.0")
    with patch("src.live.executor.get_db", return_value=Session()):
        assert executor._lookup_recent_copy_entry_rejection(route, max_age_seconds=60, strategy_id=1659) is None
    assert captured["instrument_pattern"] == "GC %"


@pytest.mark.asyncio
async def test_observation_bridge_uses_canonical_contract_not_live_instrument_id():
    executor = _executor()
    strategy = _strategy(contract="NQ SEP26", live_contract="NQ 09-26")
    strategy.current_execution_intent_id = "local-canonical-intent"
    executor._last_follower_check_sim_net = 1
    executor._observe_copy_episode = AsyncMock()

    await executor._observe_copy_episodes_from_divergences(strategy, [])

    executor._observe_copy_episode.assert_awaited_once()
    assert executor._observe_copy_episode.await_args.kwargs["canonical_contract"] == "NQ SEP26"


@pytest.mark.asyncio
async def test_missing_strategy_ids_with_distinct_sources_do_not_share_identity_cache_or_observe():
    executor = _executor()
    first = _strategy(source="SimCT-Apex-1", strategy_id=None)
    second = _strategy(source="SimCT-Apex-2", strategy_id=None)
    first.current_execution_intent_id = "first-source-intent"
    executor._last_follower_check_sim_net = 1
    executor._observe_copy_episode = AsyncMock()
    executor._lookup_copy_episode_source_identity = MagicMock(return_value=None)

    await executor._observe_copy_episodes_from_divergences(first, [])
    await executor._observe_copy_episodes_from_divergences(second, [])

    executor._observe_copy_episode.assert_awaited_once()
    assert executor._observe_copy_episode.await_args.kwargs["source_trade_id"] == "first-source-intent"
    assert executor._copy_episode_source_identities == {
        (None, "SimCT-Apex-1", first.follower_accounts[0], "NQ SEP26"): "first-source-intent",
    }
    executor._lookup_copy_episode_source_identity.assert_called_once_with("SimCT-Apex-2", "NQ SEP26")


@pytest.mark.asyncio
async def test_same_position_duplicate_follower_divergences_collapse_to_one_observation():
    executor, strategy = _executor(), _strategy()
    strategy.current_execution_intent_id = "duplicate-safe-intent"
    executor._last_follower_check_sim_net = 1
    executor._observe_copy_episode = AsyncMock()

    await executor._observe_copy_episodes_from_divergences(
        strategy,
        [(strategy.follower_accounts[0], 1, 0), (strategy.follower_accounts[0], 1, 0)],
    )

    executor._observe_copy_episode.assert_awaited_once()
    assert executor._observe_copy_episode.await_args.kwargs["follower_position"] == 0


@pytest.mark.asyncio
async def test_conflicting_duplicate_follower_divergences_log_and_refuse_observation(caplog):
    executor, strategy = _executor(), _strategy()
    strategy.current_execution_intent_id = "duplicate-safe-intent"
    executor._last_follower_check_sim_net = 1
    executor._observe_copy_episode = AsyncMock()

    with caplog.at_level("ERROR"):
        await executor._observe_copy_episodes_from_divergences(
            strategy,
            [(strategy.follower_accounts[0], 1, 0), (strategy.follower_accounts[0], 1, 1)],
        )

    executor._observe_copy_episode.assert_not_awaited()
    assert "copy_episode_conflicting_follower_divergences" in caplog.text


def test_failed_armed_halt_write_blocks_only_its_exact_route_after_hydration():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "failed-write")
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0), persist_halt=lambda *_: False)
    tracker.observe(route, source_position=1, follower_position=0, observed_at=T0, halt_enabled=True)
    tracker.observe(route, source_position=0, follower_position=0, observed_at=T0, halt_enabled=True)
    executor._copy_episode_tracker = tracker
    executor._hydrate_copy_episode_halts = MagicMock(return_value=True)

    assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") is None
    unrelated = _strategy(source="SimCT-Apex-2")
    assert executor._copy_episode_entry_block_reason(unrelated, "NQ SEP26") is None
    executor._hydrate_copy_episode_halts.assert_not_called()


def test_failed_terminal_episode_write_blocks_only_its_exact_route_after_hydration():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "failed-episode-write")
    tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0),
        persist=lambda episode: episode.state != "follower_missed_roundtrip",
        persist_halt=lambda *_: True,
    )
    tracker.observe(route, source_position=1, follower_position=0, observed_at=T0, halt_enabled=True)
    tracker.observe(route, source_position=0, follower_position=0, observed_at=T0, halt_enabled=True)
    executor._copy_episode_tracker = tracker
    executor._hydrate_copy_episode_halts = MagicMock(return_value=True)

    assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") is None
    assert executor._copy_episode_entry_block_reason(_strategy(source="SimCT-Apex-2"), "NQ SEP26") is None
    executor._hydrate_copy_episode_halts.assert_not_called()



def test_failed_halt_write_blocks_all_routes_when_strict_durable_reload_is_unavailable():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "failed-write")
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0), persist_halt=lambda *_: False)
    tracker.observe(route, source_position=1, follower_position=0, observed_at=T0, halt_enabled=True)
    tracker.observe(route, source_position=0, follower_position=0, observed_at=T0, halt_enabled=True)
    executor._copy_episode_tracker = tracker
    executor._hydrate_copy_episode_halts = MagicMock(return_value=False)

    assert executor._copy_episode_entry_block_reason(
        _strategy(source="SimCT-Apex-2"), "NQ SEP26",
    ) is None
    executor._hydrate_copy_episode_halts.assert_not_called()


@pytest.mark.asyncio
async def test_observation_uses_current_durable_intent_and_never_invents_identity():
    executor, strategy = _executor(), _strategy()
    strategy.current_execution_intent_id = "7b9bc5d6-0c3a-4e27-96ec-7ecdb9a9c511"
    executor._lookup_copy_episode_source_identity = MagicMock()
    executor._observe_copy_episode = AsyncMock()
    executor._last_follower_check_sim_net = 1

    await executor._observe_copy_episodes_from_divergences(
        strategy, [(strategy.follower_accounts[0], 1, 0)]
    )
    executor._last_follower_check_sim_net = 0
    await executor._observe_copy_episodes_from_divergences(strategy, [])

    executor._lookup_copy_episode_source_identity.assert_not_called()
    assert [call.kwargs["source_trade_id"] for call in executor._observe_copy_episode.await_args_list] == [
        strategy.current_execution_intent_id,
        strategy.current_execution_intent_id,
    ]
    # The identity remains until the tracker proves the episode terminal;
    # mocked observation cannot safely authorize deletion during debounce.
    assert executor._copy_episode_source_identities == {
        (strategy.id, strategy.broker_account_name, strategy.follower_accounts[0], strategy.canonical_contract):
            strategy.current_execution_intent_id,
    }


@pytest.mark.asyncio
async def test_missed_roundtrip_notifier_escapes_html_controlled_identifiers():
    executor, strategy = _executor(), _strategy()
    strategy.id = "1659<&"
    route = CopyRoute("Sim<&", "Follower>&", "NQ<& SEP26", "intent<&")
    episode = CopyEpisode(route=route, source_entry_at=T0, state="follower_missed_roundtrip")
    captured = {}

    class SuccessfulResponse:
        def raise_for_status(self):
            return None

    class Client:
        def __init__(self, *, timeout):
            assert timeout == 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, _url, *, json):
            captured.update(json)
            return SuccessfulResponse()

    executor_module = __import__(StrategyExecutor.__module__, fromlist=["record_fire"])
    settings = SimpleNamespace(telegram_bot_token="token", telegram_chat_id="chat")
    with (
        patch.object(executor_module, "_should_alert_for_strategy", return_value=True),
        patch("src.config.get_settings", return_value=settings),
        patch.dict(sys.modules, {"httpx": SimpleNamespace(AsyncClient=Client)}),
        patch.object(executor_module, "record_fire"),
    ):
        await executor._notify_copy_episode_missed_roundtrip(strategy, episode)

    assert "Sim&lt;&amp;" in captured["text"]
    assert "Follower&gt;&amp;" in captured["text"]
    assert "NQ&lt;&amp; SEP26" in captured["text"]
    assert "intent&lt;&amp;" in captured["text"]
    assert "entries remain enabled" in captured["text"]
    assert "verified rearm" not in captured["text"]


@pytest.mark.asyncio
async def test_missed_roundtrip_notifier_records_http_error_as_undelivered():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "local-apex")
    episode = CopyEpisode(route=route, source_entry_at=T0, state="follower_missed_roundtrip")

    class HttpErrorResponse:
        def raise_for_status(self):
            raise RuntimeError("HTTP 500")

    class Client:
        def __init__(self, *, timeout):
            assert timeout == 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, _url, *, json):
            return HttpErrorResponse()

    executor_module = __import__(StrategyExecutor.__module__, fromlist=["record_fire"])
    settings = SimpleNamespace(telegram_bot_token="token", telegram_chat_id="chat")
    with (
        patch.object(executor_module, "_should_alert_for_strategy", return_value=True),
        patch("src.config.get_settings", return_value=settings),
        patch.dict(sys.modules, {"httpx": SimpleNamespace(AsyncClient=Client)}),
        patch.object(executor_module, "record_fire") as record_fire,
    ):
        await executor._notify_copy_episode_missed_roundtrip(strategy, episode)

    record_fire.assert_called_once()
    assert record_fire.call_args.args[:2] == ("follower_missed_roundtrip", route.alert_subject)
    assert record_fire.call_args.kwargs["delivered"] is False


@pytest.mark.asyncio
async def test_missed_roundtrip_notifier_records_audited_drop_without_arity_error():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "local-apex")
    episode = CopyEpisode(route=route, source_entry_at=T0, state="follower_missed_roundtrip")

    executor_module = __import__(StrategyExecutor.__module__, fromlist=["record_fire"])
    with patch.object(executor_module, "_should_alert_for_strategy", return_value=False), patch.object(
        executor_module, "record_fire"
    ) as record_fire:
        await executor._notify_copy_episode_missed_roundtrip(strategy, episode)

    record_fire.assert_called_once()
    assert record_fire.call_args.args[:2] == ("follower_missed_roundtrip", route.alert_subject)


def test_copy_episode_entry_state_is_not_a_gate():
    source = __import__("inspect").getsource(StrategyExecutor.run)
    assert "_copy_episode_entry_block_reason(" not in source
    assert "_copy_episode_entry_block_reason(" not in __import__("inspect").getsource(StrategyExecutor._close_position)
    assert "_live_only_entry_block(" in source
    assert "_copy_leg_halted.get(strategy.id)" not in source


def test_complete_observation_bridge_precedes_existing_divergence_handler():
    source = __import__("inspect").getsource(StrategyExecutor._check_and_track_follower_divergences)
    assert source.rindex("_observe_copy_episodes_from_divergences") < source.rindex("_handle_follower_divergences")


async def _drain_audit(audit) -> None:
    """Wait only for the bounded audit queue used by these hermetic tests."""
    for _ in range(20):
        if not audit.health()["pending"]:
            return
        await asyncio.sleep(0)
    raise AssertionError("containment audit writer did not drain")


@pytest.mark.asyncio
async def test_lifecycle_receipts_freeze_exact_route_and_actual_follower_set_in_fake_db():
    """The executor adapter must not reduce a binding to a follower count."""
    from src.live._containment_audit import ContainmentAudit

    executor = _executor()
    strategy = _strategy(followers=("FOLLOWER-A", "FOLLOWER-B"))
    strategy.strategy_type_id = 17
    audit = ContainmentAudit(epoch="00000000-0000-0000-0000-000000001659")
    executor._containment_audit = audit
    writes = []

    class Result:
        def scalar_one_or_none(self):
            return "inserted"

    class DB:
        async def execute(self, _statement, params):
            writes.append(dict(params))
            return Result()

    @asynccontextmanager
    async def database():
        yield DB()

    first_before = {"halted": False, "followers": 2}
    first_after = {"halted": True, "followers": 2}
    with patch("src.database.connection.get_async_db", database):
        executor._record_containment(
            "follower_binding", "refreshed", strategy=strategy,
            follower="FOLLOWER-A", before=first_before, after=first_after,
            halt_enabled=False,
        )
        # Freeze occurs before scheduling; caller mutation must not rewrite history.
        first_before["halted"] = True
        strategy.follower_accounts[:] = ["FOLLOWER-A", "FOLLOWER-C"]
        executor._record_containment(
            "follower_binding", "refreshed", strategy=strategy,
            follower="FOLLOWER-A", before={"halted": True, "followers": 2},
            after={"halted": True, "followers": 2}, halt_enabled=True,
        )
        await _drain_audit(audit)

    assert len(writes) == 2
    first, second = writes
    assert first["process_epoch"] == second["process_epoch"] == audit.epoch
    assert first["strategy_id"] == second["strategy_id"] == strategy.id
    assert first["source_account"] == second["source_account"] == strategy.broker_account_name
    assert first["follower_account"] == second["follower_account"] == "FOLLOWER-A"
    assert first["canonical_contract"] == second["canonical_contract"] == "NQ SEP26"
    assert json.loads(first["before_state"]) == {"followers": 2, "halted": False}
    first_policy, second_policy = map(lambda row: json.loads(row["policy_snapshot"]), writes)
    assert first_policy["halt_enabled"] is False
    assert second_policy["halt_enabled"] is True
    assert first_policy["strategy_type"] == second_policy["strategy_type"] == "17"
    # Same cardinality is not the same route topology. The receipt must retain
    # actual allowlisted identities so an audit can distinguish this replacement.
    assert first_policy["follower_accounts"] == ["FOLLOWER-A", "FOLLOWER-B"]
    assert second_policy["follower_accounts"] == ["FOLLOWER-A", "FOLLOWER-C"]


def test_policy_snapshot_does_not_invent_unknown_effective_halt_state():
    executor, strategy = _executor(), _strategy()
    unknown = executor._containment_policy_snapshot(strategy, follower=strategy.follower_accounts[0])
    disabled = executor._containment_policy_snapshot(
        strategy, follower=strategy.follower_accounts[0], halt_enabled=False,
    )

    assert "halt_enabled" not in unknown
    assert disabled["halt_enabled"] is False
    assert unknown["follower_accounts"] == strategy.follower_accounts


@pytest.mark.asyncio
async def test_hydration_baseline_receipt_carries_epoch_and_actual_halted_routes():
    """Startup baseline must identify, not merely count, restored route halts."""
    from src.live._containment_audit import ContainmentAudit

    executor = _executor()
    executor._copy_episode_halts_hydrated = False
    audit = ContainmentAudit(epoch="00000000-0000-0000-0000-000000001660")
    executor._containment_audit = audit
    restored = {
        CopyRouteKey("SimCT-Apex-1", "FOLLOWER-A", "NQ SEP26"),
        CopyRouteKey("SimCT-Apex-2", "FOLLOWER-B", "ES SEP26"),
    }
    writes = []

    class Result:
        def scalar_one_or_none(self):
            return "inserted"

    class DB:
        async def execute(self, _statement, params):
            writes.append(dict(params))
            return Result()

    @asynccontextmanager
    async def database():
        yield DB()

    module = __import__(StrategyExecutor.__module__, fromlist=["load_active_copy_route_halts"])
    with (
        patch.object(module, "load_active_copy_route_halts", return_value=restored),
        patch.object(module, "load_open_copy_episodes", return_value=[]),
        patch("src.database.connection.get_async_db", database),
    ):
        assert executor._hydrate_copy_episode_halts()
        await _drain_audit(audit)

    assert all(row["process_epoch"] == audit.epoch for row in writes)
    # Persist only supported policy keys; historical evidence is in after_state.
    snapshots = [json.loads(row["policy_snapshot"]) for row in writes]
    after_states = [json.loads(row["after_state"]) for row in writes]
    assert all(snapshot["halt_enabled"] is False for snapshot in snapshots)
    assert all(state["halted"] is True for state in after_states)
    assert sorted(
        [snapshot["bindings"] for snapshot in snapshots],
        key=lambda bindings: bindings[0]["canonical_contract"],
    ) == [
        [{"canonical_contract": "ES SEP26", "enabled": False, "follower_account": "FOLLOWER-B", "source_account": "SimCT-Apex-2"}],
        [{"canonical_contract": "NQ SEP26", "enabled": False, "follower_account": "FOLLOWER-A", "source_account": "SimCT-Apex-1"}],
    ]


def test_hydration_failure_preserves_history_and_does_not_fail_closed_entry():
    executor, strategy = _executor(), _strategy()
    key = CopyRouteKey(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26")
    executor._copy_episode_tracker.restore_halts({key})
    executor._copy_episode_halts_hydrated = False
    module = __import__(StrategyExecutor.__module__, fromlist=["load_active_copy_route_halts"])

    with patch.object(module, "load_active_copy_route_halts", side_effect=RuntimeError("DB unavailable")):
        assert not executor._hydrate_copy_episode_halts()
        assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") is None

    assert executor._copy_episode_tracker.is_halted(key)


@pytest.mark.asyncio
async def test_containment_callback_exception_cannot_change_halt_or_entry_decision():
    executor, strategy = _executor(), _strategy()
    executor._copy_episode_tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0), record_containment=executor._record_copy_episode_containment,
    )
    executor._containment_audit = SimpleNamespace(record=MagicMock(side_effect=RuntimeError("audit down")))
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "intent-1659")

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)):
        await executor._observe_copy_episode(
            strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
            source_position=1, follower_position=0, observed_at=T0, source_trade_id=route.source_trade_id,
            complete=True,
        )
        await executor._observe_copy_episode(
            strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
            source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1), source_trade_id=route.source_trade_id,
            complete=True,
        )

    assert not executor._copy_episode_tracker.is_halted(route)
    assert executor._copy_episode_entry_block_reason(strategy, route.canonical_contract) is None


@pytest.mark.asyncio
async def test_copy_episode_writer_adapter_freezes_observed_strategy_identity_only_in_context():
    """Observation callbacks carry the live strategy; rearm/startup callbacks do not guess it."""
    from src.live._containment_audit import ContainmentAudit

    executor, strategy = _executor(), _strategy()
    audit = ContainmentAudit(epoch="00000000-0000-0000-0000-000000001661")
    executor._containment_audit = audit
    executor._copy_episode_tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0), record_containment=executor._record_copy_episode_containment,
    )
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "identity-1659")
    writes = []

    class Result:
        def scalar_one_or_none(self):
            return "inserted"

    class DB:
        async def execute(self, _statement, params):
            writes.append(dict(params))
            return Result()

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        await executor._observe_copy_episode(
            strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
            source_position=1, follower_position=0, observed_at=T0, source_trade_id=route.source_trade_id,
            complete=True,
        )
        # This is the same writer adapter after its bounded observation context
        # has been released, as it is for startup restore/rearm callbacks.
        executor._record_copy_episode_containment(
            "copy_route_rearm", "verified", route, {"halted": True}, {"halted": False},
        )
        await _drain_audit(audit)

    assert writes[-1]["strategy_id"] is None
    assert any(row["strategy_id"] == strategy.id for row in writes[:-1])


class _FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


async def _timing_phases_after_active_frames(timing) -> tuple[dict, ...]:
    while timing.active_name is not None:
        timing.finish_active()
    result = timing.finish_pass()
    assert result is not None
    return result["phases"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("running", "expected_outcome"),
    [(False, "partial"), (True, "success")],
)
async def test_reconciliation_parent_timing_is_partial_only_when_shutdown_interrupts(
    running, expected_outcome,
):
    from src.live._loop_timing import LoopTiming

    executor = _executor()
    executor.broker = "crosstrade"
    executor.running = running
    executor.strategies = []
    timing = LoopTiming()
    timing.begin_pass()
    timing.start("reconciliation")
    executor._loop_timing = timing

    await executor._reconcile_positions()

    phases = await _timing_phases_after_active_frames(timing)
    assert {phase["name"]: phase["outcome"] for phase in phases}["reconciliation"] == expected_outcome


@pytest.mark.asyncio
async def test_follower_position_read_records_error_after_real_await_with_fake_clock():
    from src.live._loop_timing import LoopTiming

    clock = _FakeClock()
    executor, strategy = _executor(), _strategy()
    executor.broker = "crosstrade"
    executor.running = True
    timing = LoopTiming(clock=clock)
    timing.begin_pass()
    timing.start("reconciliation")
    timing.start("reconciliation.follower_sweep")
    executor._loop_timing = timing
    executor._timing_reconcile_follower_task = asyncio.current_task()

    async def failed_read(*_args, **_kwargs):
        await asyncio.sleep(0)
        clock.value += 1.0
        raise RuntimeError("CT unavailable")

    executor.ct_trader = SimpleNamespace(get_positions=failed_read)

    assert await executor._check_follower_divergence(strategy) == []
    phases = await _timing_phases_after_active_frames(timing)
    follower_read = [phase for phase in phases if phase["name"] == "reconciliation.follower_position_read"]
    assert follower_read == [{
        "name": "reconciliation.follower_position_read",
        "elapsed_seconds": 1.0,
        "outcome": "error",
        "context": str(strategy.id),
    }]


@pytest.mark.asyncio
async def test_source_reconfirm_records_error_after_real_await_with_fake_clock():
    from src.live._loop_timing import LoopTiming

    clock = _FakeClock()
    executor, strategy = _executor(), _strategy(followers=())
    executor.broker = "crosstrade"
    executor.running = True
    executor.strategies = [strategy]
    executor._last_mismatch_alert_sent = {}
    strategy.current_position = 1
    timing = LoopTiming(clock=clock)
    timing.begin_pass()
    timing.start("reconciliation")
    executor._loop_timing = timing

    async def positions_then_error(*_args, **_kwargs):
        await asyncio.sleep(0)
        clock.value += 1.0
        if clock.value == 1.0:
            return []
        raise RuntimeError("CT reconfirm unavailable")

    executor.ct_trader = SimpleNamespace(get_positions=positions_then_error)
    with (
        patch.object(executor, "_had_recent_broker_fill", return_value=False),
        patch.object(executor, "_notify_reconcile_mismatch", AsyncMock()),
    ):
        await executor._reconcile_positions()

    phases = await _timing_phases_after_active_frames(timing)
    outcomes = {phase["name"]: phase["outcome"] for phase in phases}
    assert outcomes["reconciliation.source_position_read"] == "success"
    assert outcomes["reconciliation.source_position_reconfirm"] == "error"


@pytest.mark.asyncio
async def test_follower_sweep_and_nested_read_record_cancelled_after_real_await_with_fake_clock():
    from src.live._loop_timing import LoopTiming

    clock = _FakeClock()
    executor, strategy = _executor(), _strategy()
    executor.broker = "crosstrade"
    executor.running = True
    executor.strategies = [strategy]
    strategy.current_position = 0
    executor._loop_timing = LoopTiming(clock=clock)
    executor._loop_timing.begin_pass()
    executor._loop_timing.start("reconciliation")

    async def positions_or_cancel(*args, **_kwargs):
        await asyncio.sleep(0)
        clock.value += 1.0
        if args:
            return []  # The source read completes; cancellation interrupts the follower sweep.
        raise asyncio.CancelledError()

    executor.ct_trader = SimpleNamespace(get_positions=positions_or_cancel)

    with pytest.raises(asyncio.CancelledError):
        await executor._reconcile_positions()

    phases = await _timing_phases_after_active_frames(executor._loop_timing)
    outcomes = {phase["name"]: phase["outcome"] for phase in phases}
    assert outcomes["reconciliation.source_position_read"] == "success"
    assert outcomes["reconciliation.follower_position_read"] == "cancelled"
    assert outcomes["reconciliation.follower_sweep"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_followers", "new_followers"),
    [
        ((), ("FOLLOWER-A",)),
        (("FOLLOWER-A",), ()),
        ((), ()),
        (("FOLLOWER-A",), ("FOLLOWER-B",)),
    ],
)
async def test_follower_refresh_receipts_are_truthful_topology_snapshots(
    old_followers, new_followers,
):
    executor, strategy = _executor(), _strategy(followers=old_followers)
    executor.broker = "crosstrade"
    executor.strategies = [strategy]
    executor._read_follower_accounts_from_db = MagicMock(return_value={strategy.id: list(new_followers)})
    executor._validate_follower_accounts_against_broker = AsyncMock()
    events = []
    executor._record_containment = MagicMock(side_effect=lambda *args, **kwargs: events.append((args, kwargs)))

    await executor._maybe_refresh_follower_accounts()

    if set(old_followers) == set(new_followers):
        assert events == []
        return
    assert [event[0] for event in events] == [
        ("follower_binding", "before_refresh"),
        ("follower_binding", "after_refresh"),
    ]
    assert events[0][1]["before"] == events[0][1]["after"] == {"followers": len(old_followers)}
    assert events[1][1]["before"] == {"followers": len(old_followers)}
    assert events[1][1]["after"] == {"followers": len(new_followers)}
    assert events[0][1]["policy_snapshot"]["follower_accounts"] == list(old_followers)
    assert events[1][1]["policy_snapshot"]["follower_accounts"] == list(new_followers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_followers", "new_followers"),
    [
        (("FOLLOWER-A",), ()),
        (("FOLLOWER-A",), ("FOLLOWER-B",)),
    ],
)
async def test_follower_refresh_freezes_scalar_state_and_exact_policy_in_fake_db(
    old_followers, new_followers,
):
    """Real audit freezing must retain topology without malformed state loss."""
    from src.live._containment_audit import ContainmentAudit

    executor, strategy = _executor(), _strategy(followers=old_followers)
    executor.broker = "crosstrade"
    executor.strategies = [strategy]
    executor._containment_audit = ContainmentAudit(
        epoch="00000000-0000-0000-0000-000000001662",
    )
    executor._read_follower_accounts_from_db = MagicMock(
        return_value={strategy.id: list(new_followers)},
    )
    executor._validate_follower_accounts_against_broker = AsyncMock()
    writes = []

    class Result:
        def scalar_one_or_none(self):
            return "inserted"

    class DB:
        async def execute(self, _statement, params):
            writes.append(dict(params))
            return Result()

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        await executor._maybe_refresh_follower_accounts()
        await _drain_audit(executor._containment_audit)

    assert executor._containment_audit.health()["losses"] == {}
    assert [json.loads(row["before_state"]) for row in writes] == [
        {"followers": len(old_followers)},
        {"followers": len(old_followers)},
    ]
    assert [json.loads(row["after_state"]) for row in writes] == [
        {"followers": len(old_followers)},
        {"followers": len(new_followers)},
    ]
    assert [json.loads(row["policy_snapshot"])["follower_accounts"] for row in writes] == [
        list(old_followers), list(new_followers),
    ]


@pytest.mark.asyncio
async def test_follower_refresh_policy_snapshot_failure_preserves_update_and_validation():
    executor, strategy = _executor(), _strategy(followers=("FOLLOWER-A",))
    executor.broker = "crosstrade"
    executor.strategies = [strategy]
    executor._read_follower_accounts_from_db = MagicMock(
        return_value={strategy.id: ["FOLLOWER-B"]},
    )
    executor._validate_follower_accounts_against_broker = AsyncMock()
    executor._record_containment = MagicMock()

    with patch.object(
        executor, "_containment_policy_snapshot", side_effect=RuntimeError("telemetry unavailable"),
    ) as snapshot:
        await executor._maybe_refresh_follower_accounts()

    assert strategy.follower_accounts == ["FOLLOWER-B"]
    executor._read_follower_accounts_from_db.assert_called_once_with([strategy.id])
    executor._validate_follower_accounts_against_broker.assert_awaited_once()
    assert snapshot.call_count == 2
    assert [call.kwargs["policy_snapshot"] for call in executor._record_containment.call_args_list] == [{}, {}]


@pytest.mark.asyncio
async def test_policy_snapshot_failure_does_not_prevent_tracker_observation():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(
        strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "snapshot-failure",
    )

    with patch.object(
        executor, "_containment_policy_snapshot", side_effect=RuntimeError("telemetry unavailable"),
    ) as snapshot:
        await executor._observe_copy_episode(
            strategy, follower_account=route.follower_account, canonical_contract=route.canonical_contract,
            source_position=1, follower_position=0, observed_at=T0, source_trade_id=route.source_trade_id,
            complete=True,
        )

    assert snapshot.call_count == 1
    assert executor._copy_episode_tracker.episode(route) is not None


@pytest.mark.asyncio
async def test_2141_divergence_handler_runs_when_episode_observation_raises():
    """#2141 security: a copy-episode failure never skips the protective handler."""
    executor, strategy = _executor(), _strategy()
    executor.broker = "crosstrade"
    divergence = (strategy.follower_accounts[0], 1, 0)
    executor._check_follower_divergence = AsyncMock(return_value=[divergence])
    executor._handle_follower_divergences = AsyncMock()
    executor._observe_copy_episodes_from_divergences = AsyncMock(
        side_effect=OverflowError("date value out of range"),
    )

    await executor._check_and_track_follower_divergences(strategy)

    executor._observe_copy_episodes_from_divergences.assert_awaited_once()
    executor._handle_follower_divergences.assert_awaited_once_with(strategy, [divergence])
