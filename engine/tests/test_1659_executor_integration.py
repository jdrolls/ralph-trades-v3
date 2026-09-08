"""Executor-level #1659 containment regressions; no broker/transport calls."""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.copy_episode import CopyEpisode, CopyEpisodeTracker, CopyRoute, CopyRouteKey
from src.live.executor import StrategyExecutor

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
    executor._copy_episode_halt_enabled = True
    return executor


@pytest.mark.asyncio
async def test_apex_20260901_source_only_roundtrip_halts_normal_source_route():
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
    assert executor._copy_episode_tracker.is_halted(route)
    allowed, reason = executor._copy_episode_entry_permitted(strategy, "NQ SEP26")
    assert not allowed and reason == "copy_episode_route_halted"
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

    assert executor._copy_episode_tracker.episode(route).state == "copy_pass"
    assert not executor._copy_episode_tracker.is_halted(route)


@pytest.mark.asyncio
async def test_later_flat_never_acknowledges_halt_and_restart_hydration_holds_it():
    executor, strategy = _executor(), _strategy()
    key = CopyRouteKey(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26")
    executor._copy_episode_tracker.restore_halts({key})

    await executor._observe_copy_episodes_from_divergences(strategy, [])
    assert executor._copy_episode_tracker.is_halted(key)

    restarted = _executor()
    restarted._copy_episode_tracker.restore_halts({key})
    allowed, reason = restarted._copy_episode_entry_permitted(strategy, "NQ SEP26")
    assert not allowed and reason == "copy_episode_route_halted"


@pytest.mark.asyncio
async def test_rehydrated_open_episode_recovers_identity_on_source_flat_read():
    executor, strategy = _executor(), _strategy()
    route = CopyRoute(strategy.broker_account_name, strategy.follower_accounts[0], "NQ SEP26", "restored-intent")
    restored_tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    restored_tracker.observe(route, source_position=1, follower_position=0, observed_at=T0)
    executor._copy_episode_tracker = restored_tracker
    executor._copy_episode_source_identities = {}
    executor._last_follower_check_ok = True
    executor._last_follower_check_sim_net = 0

    await executor._observe_copy_episodes_from_divergences(strategy, [])

    assert executor._copy_episode_source_identities[(strategy.id, route.source_account, route.follower_account, route.canonical_contract)] == route.source_trade_id
    assert restored_tracker.episode(route).pending_source_exit_at is not None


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

    assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") == "copy_episode_episode_pending"
    unrelated = _strategy(source="SimCT-Apex-2")
    assert executor._copy_episode_entry_block_reason(unrelated, "NQ SEP26") is None


def test_fanout_fails_closed_before_normal_entry_dispatch_and_rearm():
    executor = _executor()
    strategy = _strategy(followers=("APEX-A", "APEX-B"))
    allowed, reason = executor._copy_episode_entry_permitted(strategy, "NQ SEP26")
    assert not allowed and reason == "copy_episode_topology_not_one_to_one: fanout=2"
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
    ) == "copy_episode_route_halted"
    assert StrategyExecutor._copy_episode_canonical_contract(SimpleNamespace(
        canonical_contract="", live_instrument_id="NQ 09-26", instrument_id="NQ",
    )) == "NQ 09-26"
    assert StrategyExecutor._copy_episode_canonical_contract(SimpleNamespace(
        canonical_contract=None, live_instrument_id=None, instrument_id="NQ",
    )) == "NQ"
    assert StrategyExecutor._copy_episode_canonical_contract(SimpleNamespace(
        canonical_contract=None, live_instrument_id="", instrument_id=None,
    )) == ""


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

    assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") == "copy_episode_halt_persistence_unavailable"
    unrelated = _strategy(source="SimCT-Apex-2")
    assert executor._copy_episode_entry_block_reason(unrelated, "NQ SEP26") is None
    assert executor._hydrate_copy_episode_halts.call_args.kwargs == {"force": True}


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

    assert executor._copy_episode_entry_block_reason(strategy, "NQ SEP26") == "copy_episode_halt_persistence_unavailable"
    assert executor._copy_episode_entry_block_reason(_strategy(source="SimCT-Apex-2"), "NQ SEP26") is None
    assert executor._hydrate_copy_episode_halts.call_args.kwargs == {"force": True}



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
    ) == "copy_episode_halt_state_unavailable"
    executor._hydrate_copy_episode_halts.assert_called_once_with()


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


def test_normal_entry_gate_is_between_existing_recovery_and_live_entry_checks_only():
    source = __import__("inspect").getsource(StrategyExecutor.run)
    assert source.index("self._failure_recovery_until.get(") < source.index("_copy_episode_entry_block_reason(")
    assert source.index("_copy_episode_entry_block_reason(") < source.index("self._live_only_entry_block(")
    assert "self._copy_episode_canonical_contract(strategy)" in source
    assert "_copy_episode_entry_block_reason(" not in __import__("inspect").getsource(StrategyExecutor._close_position)


def test_complete_observation_bridge_precedes_existing_divergence_handler():
    source = __import__("inspect").getsource(StrategyExecutor._check_and_track_follower_divergences)
    assert source.rindex("_observe_copy_episodes_from_divergences") < source.rindex("_handle_follower_divergences")
