"""Staged activation must enforce the affected route without arming other seats."""
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import pytest

from src.live.copy_episode import CopyEpisodeTracker, CopyRoute, CopyRouteKey
from src.live.executor import StrategyExecutor


def test_scoped_activation_enforces_halt_and_preserves_other_sources(monkeypatch):
    settings = SimpleNamespace(
        ralph_copy_episode_route_halt_enabled=False,
        ralph_copy_episode_route_halt_source_allowlist=" SimCT-Bulenox-1 ",
    )
    monkeypatch.setattr("src.config.get_settings", lambda: settings)
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._copy_episode_tracker = CopyEpisodeTracker()
    executor._copy_episode_halts_hydrated = True
    executor._copy_episode_halt_load_failed = False
    executor._copy_entry_reject_recovery_enabled = False
    key = CopyRouteKey("SimCT-Bulenox-1", "BX-M103090070163", "MYM.v.0")
    executor._copy_episode_tracker.restore_halts({key})
    strategy = SimpleNamespace(
        broker_account_name=key.source_account,
        follower_accounts=[key.follower_account],
    )

    assert executor._copy_episode_entry_permitted(strategy, key.canonical_contract) == (
        False, "copy_episode_route_halted",
    )
    assert executor._copy_episode_entry_permitted(strategy, "MES.v.0") == (True, None)
    # A similarly named source is not a match; its topology is not subject to
    # the staged one-to-one gate when global containment remains disabled.
    unrelated = SimpleNamespace(broker_account_name="SimCT-Bulenox-10", follower_accounts=[])
    assert executor._copy_episode_entry_permitted(unrelated, key.canonical_contract) == (True, None)


def test_scoped_activation_fails_closed_when_halt_store_cannot_be_read(monkeypatch):
    settings = SimpleNamespace(
        ralph_copy_episode_route_halt_enabled=False,
        ralph_copy_episode_route_halt_source_allowlist="SimCT-Bulenox-1",
    )
    monkeypatch.setattr("src.config.get_settings", lambda: settings)
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._hydrate_copy_episode_halts = lambda **_kwargs: False
    strategy = SimpleNamespace(
        broker_account_name="SimCT-Bulenox-1", follower_accounts=["BX-M103090070163"],
    )
    assert executor._copy_episode_entry_permitted(strategy, "MYM.v.0") == (
        False, "copy_episode_halt_state_unavailable",
    )


@pytest.mark.parametrize("initial_follower", [0, -1])
def test_opposite_follower_never_proves_original_entry(initial_follower):
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    route = CopyRoute("source", "follower", "MYM.v.0", "source-order")
    start = datetime(2026, 9, 2, 14, tzinfo=timezone.utc)
    for seconds, source, follower in [(0, 1, initial_follower), (10, 1, -1), (20, 0, 0), (26, 0, 0)]:
        episode = tracker.observe(route, source_position=source, follower_position=follower,
                                  observed_at=start + timedelta(seconds=seconds), halt_enabled=True)
    assert episode.follower_entry_at is None
    assert episode.state == "follower_missed_roundtrip"
    assert tracker.is_halted(route)


def test_early_exit_keeps_first_order_identity_after_later_reversal():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    route = CopyRoute("source", "follower", "MYM.v.0", "source-order")
    start = datetime(2026, 9, 2, 14, tzinfo=timezone.utc)
    for seconds, source, follower, order in [
        (0, 1, 1, "entry"), (10, 1, 0, "early-exit"), (20, 1, 0, None),
        (40, 0, -1, "reverse-entry"),
    ]:
        episode = tracker.observe(route, source_position=source, follower_position=follower,
                                  observed_at=start + timedelta(seconds=seconds),
                                  follower_order_id=order, halt_enabled=True)
    assert episode.state == "follower_early_exit"
    assert episode.follower_exit_at == start + timedelta(seconds=10)
    assert episode.follower_exit_id == "early-exit"
    assert tracker.is_halted(route)


def test_observed_reversal_is_not_excused_by_short_exit_lag():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    route = CopyRoute("source", "follower", "MYM.v.0", "source-order")
    start = datetime(2026, 9, 2, 14, tzinfo=timezone.utc)
    for seconds, source, follower in [(0, 1, 1), (10, 1, -1), (12, 0, 0)]:
        episode = tracker.observe(route, source_position=source, follower_position=follower,
                                  observed_at=start + timedelta(seconds=seconds), halt_enabled=True)
    assert episode.state == "follower_early_exit"
    assert episode.causal_classification == "follower_exited_while_source_open_then_reversed"
    assert tracker.is_halted(route)


def test_normal_copy_preserves_supplied_exit_identity():
    tracker = CopyEpisodeTracker()
    route = CopyRoute("source", "follower", "MYM.v.0", "source-order")
    start = datetime(2026, 9, 2, 14, tzinfo=timezone.utc)
    tracker.observe(route, source_position=1, follower_position=1, observed_at=start)
    episode = tracker.observe(route, source_position=0, follower_position=0,
                              observed_at=start + timedelta(minutes=2),
                              follower_order_id="normal-follower-exit")
    assert episode.state == "copy_pass"
    assert episode.follower_exit_id == "normal-follower-exit"


def test_forced_reload_cannot_erase_newer_pending_exit():
    from src.live.copy_episode import CopyEpisode

    tracker = CopyEpisodeTracker()
    route = CopyRoute("source", "follower", "MYM.v.0", "source-order")
    start = datetime(2026, 9, 2, 14, tzinfo=timezone.utc)
    tracker.observe(route, source_position=1, follower_position=1, observed_at=start)
    current = tracker.observe(route, source_position=1, follower_position=0,
                              observed_at=start + timedelta(minutes=2))
    tracker.restore_episodes([CopyEpisode(route=route, source_entry_at=start)])
    assert tracker.episode(route) is current
    assert current.pending_follower_exit_at == start + timedelta(minutes=2)
