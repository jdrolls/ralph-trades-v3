"""#2141: late follower exits and reconnect flat reads in copy episodes.

Both 2026-10-08 NG fixtures are replayed from production evidence:

* episode 4006 (SimCT-Apex-4 -> APEX2573690000066): observations copied from
  ``follower_copy_episodes.evidence``; scored ``copy_pass`` in production even
  though the follower stayed long for an hour after the source exit.
* episode 4007 (SimCT-Bulenox-4 -> BX103090-11): the first six observations are
  copied from the episode evidence; the rest are the executor's follower
  checks for that route from ``journalctl -u ralph-live`` (``follower_pos=2``
  until the 17:49:56 resolved read). Production terminalized the episode on the
  16:48:09 flat read taken during a Rithmic reconnect.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from src.live.copy_episode import (
    INCIDENT_STATES,
    LATE_EXIT_CLASSIFICATION,
    TERMINAL_STATES,
    UNCONFIRMED_EXIT_CLASSIFICATION,
    CopyEpisodeTracker,
    CopyRoute,
    load_open_copy_episodes,
    notify_missed_roundtrip,
)

APEX_4006 = CopyRoute("SimCT-Apex-4", "APEX2573690000066", "NG.v.0", "0694392c-b400-4f65-ab3e-71b76dce066b")
BULENOX_4007 = CopyRoute("SimCT-Bulenox-4", "BX103090-11", "NG.v.0", "4ed2f163-af50-44f5-ae3f-84a57309aa3f")


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


EPISODE_4006 = [
    ("2026-10-08T16:23:28.955147Z", 1, 1), ("2026-10-08T16:28:34.588305Z", 1, 1),
    ("2026-10-08T16:33:42.238599Z", 1, 1), ("2026-10-08T16:38:50.282342Z", 1, 1),
    ("2026-10-08T16:43:57.398569Z", 1, 1), ("2026-10-08T16:48:11.705369Z", 0, 1),
    ("2026-10-08T16:48:26.443830Z", 0, 1), ("2026-10-08T16:49:00.719696Z", 0, 1),
    ("2026-10-08T16:54:15.933346Z", 0, 1), ("2026-10-08T16:59:24.017866Z", 0, 1),
    ("2026-10-08T17:04:30.688028Z", 0, 1), ("2026-10-08T17:09:37.051807Z", 0, 1),
    ("2026-10-08T17:14:37.142711Z", 0, 1), ("2026-10-08T17:19:44.574785Z", 0, 1),
    ("2026-10-08T17:24:46.194700Z", 0, 1), ("2026-10-08T17:29:50.705235Z", 0, 1),
    ("2026-10-08T17:34:53.800828Z", 0, 1), ("2026-10-08T17:39:53.991085Z", 0, 1),
    ("2026-10-08T17:42:09.109186Z", 0, 1), ("2026-10-08T17:44:55.290203Z", 0, 1),
    ("2026-10-08T17:49:56.042524Z", 0, 0),
]

EPISODE_4007 = [
    ("2026-10-08T16:23:29.952247Z", 2, 2), ("2026-10-08T16:28:35.587468Z", 2, 2),
    ("2026-10-08T16:33:43.228423Z", 2, 2), ("2026-10-08T16:38:51.228762Z", 2, 2),
    ("2026-10-08T16:43:58.404362Z", 2, 2),
    # Rithmic reconnect 16:47:58-16:48:10; position restored 16:48:10.251.
    ("2026-10-08T16:48:09.525107Z", 0, 0),
    ("2026-10-08T16:48:24.466000Z", 0, 2), ("2026-10-08T16:49:04.811000Z", 0, 2),
    ("2026-10-08T16:54:20.026000Z", 0, 2), ("2026-10-08T16:59:28.100000Z", 0, 2),
    ("2026-10-08T17:04:34.774000Z", 0, 2), ("2026-10-08T17:09:41.140000Z", 0, 2),
    ("2026-10-08T17:14:41.219000Z", 0, 2), ("2026-10-08T17:19:48.712000Z", 0, 2),
    ("2026-10-08T17:24:50.284000Z", 0, 2), ("2026-10-08T17:29:54.792000Z", 0, 2),
    ("2026-10-08T17:34:57.886000Z", 0, 2), ("2026-10-08T17:39:58.070000Z", 0, 2),
    ("2026-10-08T17:42:13.193000Z", 0, 2), ("2026-10-08T17:44:59.356000Z", 0, 2),
    ("2026-10-08T17:49:56.881000Z", 0, 0),
]


def _production_tracker(**kwargs) -> CopyEpisodeTracker:
    # Production exit debounce (ralph_copy_episode_exit_debounce_seconds=5).
    return CopyEpisodeTracker(exit_debounce=timedelta(seconds=5), **kwargs)


def _replay(tracker, route, rows, *, halt_enabled=False):
    states = []
    episode = None
    for at, source, follower in rows:
        episode = tracker.observe(
            route, source_position=source, follower_position=follower,
            observed_at=_ts(at), halt_enabled=halt_enabled,
        )
        states.append(episode.state)
    return episode, states


def test_episode_4006_follower_open_after_source_exit_is_late_exit_not_pass():
    tracker = _production_tracker()
    episode, states = _replay(tracker, APEX_4006, EPISODE_4006)

    assert episode.state == "follower_late_exit"
    assert episode.causal_classification == LATE_EXIT_CLASSIFICATION
    assert episode.source_exit_at == _ts("2026-10-08T16:48:11.705369Z")
    # First observation proving the follower open beyond the 120s tolerance.
    assert episode.follower_open_after_source_exit_at == _ts("2026-10-08T16:54:15.933346Z")
    assert episode.follower_window_end == _ts("2026-10-08T16:54:15.933346Z")
    # Within tolerance the follower is only lagging; the episode stays open.
    assert states[5:8] == ["open", "open", "open"]
    assert states[8] == "follower_late_exit"
    # Terminal evidence is immutable: the later flat read cannot rewrite it.
    assert episode.follower_exit_at is None
    assert "copy_pass" not in states


def test_episode_4007_reconnect_flat_read_does_not_end_follower_leg():
    tracker = _production_tracker()
    episode, states = _replay(tracker, BULENOX_4007, EPISODE_4007)

    # The 16:48:09 flat/flat read is provisional, not a follower exit.
    assert states[5] == "open"
    assert episode.state == "follower_late_exit"
    assert episode.causal_classification == LATE_EXIT_CLASSIFICATION
    assert episode.source_exit_at == _ts("2026-10-08T16:48:09.525107Z")
    assert episode.follower_exit_at is None
    assert episode.follower_open_after_source_exit_at == _ts("2026-10-08T16:54:20.026000Z")
    assert episode.disproved_follower_flat_at == _ts("2026-10-08T16:48:09.525107Z")
    assert episode.pending_follower_flat_at is None


def test_episode_4007_flat_read_confirmed_by_second_flat_read_is_copy_pass():
    """Had the follower really exited at 16:48:09, the next flat read confirms it."""
    tracker = _production_tracker()
    rows = EPISODE_4007[:6] + [
        # 15s later: inside the 30s confirmation span, still provisional.
        ("2026-10-08T16:48:24.466000Z", 0, 0),
        ("2026-10-08T16:49:04.811000Z", 0, 0),
    ]
    episode, states = _replay(tracker, BULENOX_4007, rows)

    assert states[-3:] == ["open", "open", "copy_pass"]
    assert episode.causal_classification == "follower_entry_observed"
    assert episode.follower_exit_at == _ts("2026-10-08T16:48:09.525107Z")
    assert episode.follower_flat_confirmation == "consecutive_flat_reads"


def test_second_flat_read_inside_reconnect_window_does_not_confirm():
    tracker = _production_tracker(follower_flat_confirm=timedelta(seconds=30))
    rows = EPISODE_4007[:6] + [
        ("2026-10-08T16:48:10.000000Z", 0, 0),  # still inside the reconnect
        ("2026-10-08T16:48:24.466000Z", 0, 2),  # position restored
    ]
    episode, states = _replay(tracker, BULENOX_4007, rows)
    assert states[-3:] == ["open", "open", "open"]
    assert episode.follower_exit_at is None
    assert episode.pending_follower_flat_at is None


def test_follower_exit_execution_corroborates_single_flat_read():
    tracker = _production_tracker()
    start = _ts("2026-10-08T16:23:29Z")
    tracker.observe(BULENOX_4007, source_position=2, follower_position=2, observed_at=start)
    episode = tracker.observe(
        BULENOX_4007, source_position=0, follower_position=0,
        observed_at=start + timedelta(minutes=5), follower_order_id="follower-exit-fill",
    )
    assert episode.state == "copy_pass"
    assert episode.follower_exit_id == "follower-exit-fill"
    assert episode.follower_flat_confirmation == "follower_exit_execution"


def test_follower_exit_within_tolerance_after_source_exit_is_copy_pass():
    tracker = _production_tracker(late_exit_tolerance=timedelta(seconds=120))
    start = _ts("2026-10-08T14:00:00Z")
    for seconds, source, follower in [(0, 1, 1), (60, 0, 1), (170, 0, 1), (200, 0, 0)]:
        episode = tracker.observe(
            APEX_4006, source_position=source, follower_position=follower,
            observed_at=start + timedelta(seconds=seconds),
        )
        assert episode.state == "open"
    episode = tracker.observe(
        APEX_4006, source_position=0, follower_position=0, observed_at=start + timedelta(seconds=500),
    )
    assert episode.state == "copy_pass"
    assert episode.follower_exit_at == start + timedelta(seconds=200)


def test_late_exit_tolerance_is_configurable():
    tracker = _production_tracker(late_exit_tolerance=timedelta(hours=2))
    episode, states = _replay(tracker, APEX_4006, EPISODE_4006 + [("2026-10-08T17:55:00Z", 0, 0)])
    assert episode.state == "copy_pass"
    assert episode.follower_exit_at == _ts("2026-10-08T17:49:56.042524Z")


@pytest.mark.asyncio
async def test_late_exit_is_an_incident_that_alerts_and_arms_an_enabled_halt():
    halts = []
    tracker = _production_tracker(persist_halt=lambda route, episode: halts.append(episode.causal_classification) or True)
    episode, _ = _replay(tracker, APEX_4006, EPISODE_4006, halt_enabled=True)

    assert episode.state in INCIDENT_STATES and episode.state in TERMINAL_STATES
    assert "copy_pass" not in INCIDENT_STATES
    assert tracker.is_halted(APEX_4006)
    assert halts == [LATE_EXIT_CLASSIFICATION]

    notifier = AsyncMock()
    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)):
        assert await notify_missed_roundtrip(episode, notifier)
    notifier.assert_awaited_once_with(episode)


OLD_TRADE = CopyRoute("source", "follower", "NG.v.0", "trade-1")
NEW_TRADE = CopyRoute("source", "follower", "NG.v.0", "trade-2")
START = _ts("2026-10-08T14:00:00Z")


def _supersede(new_source, new_follower, *, new_at, flat_at=timedelta(minutes=1), **kwargs):
    """trade-1 +1/+1, unconfirmed 0/0 flat read, then trade-2 opens."""
    tracker = _production_tracker(**kwargs)
    tracker.observe(OLD_TRADE, source_position=1, follower_position=1, observed_at=START)
    pending = tracker.observe(OLD_TRADE, source_position=0, follower_position=0, observed_at=START + flat_at)
    assert pending.state == "open" and pending.pending_follower_flat_at == START + flat_at
    tracker.observe(NEW_TRADE, source_position=new_source, follower_position=new_follower,
                    observed_at=START + new_at, halt_enabled=True)
    assert tracker.open_episode_for_route("source", "follower", "NG.v.0").route == NEW_TRADE
    return tracker, tracker.episode(OLD_TRADE)


def test_sol_probe_supersession_cannot_launder_late_exit_into_pass():
    """Follower still holds the old long 5 min after source exit as trade-2 opens short."""
    tracker, old = _supersede(-1, 1, new_at=timedelta(minutes=6))
    assert old.state == "follower_late_exit"
    assert old.causal_classification == LATE_EXIT_CLASSIFICATION
    assert old.follower_exit_at is None
    assert old.follower_open_after_source_exit_at == START + timedelta(minutes=6)
    assert old.disproved_follower_flat_at == START + timedelta(minutes=1)
    assert tracker.take_superseded_incidents() == [old]
    assert tracker.take_superseded_incidents() == []
    assert tracker.is_halted(OLD_TRADE)


def test_follower_larger_than_new_same_side_trade_still_holds_old_leg():
    _, old = _supersede(1, 2, new_at=timedelta(minutes=6))
    assert old.state == "follower_late_exit"


def test_flat_read_confirmed_by_superseding_flat_read_is_copy_pass():
    tracker, old = _supersede(1, 0, new_at=timedelta(minutes=6))
    assert old.state == "copy_pass"
    assert old.follower_exit_at == START + timedelta(minutes=1)
    assert old.follower_flat_confirmation == "consecutive_flat_reads"
    assert tracker.take_superseded_incidents() == []


def test_supersession_without_corroboration_is_never_a_pass():
    for new_source, new_follower, new_at in [
        (1, 0, timedelta(minutes=1, seconds=10)),  # second flat read inside confirm span
        (1, 1, timedelta(minutes=6)),              # follower explained by the new trade
        (-1, -1, timedelta(minutes=6)),            # follower already reversed with the source
        (-1, 1, timedelta(minutes=2)),             # old leg held, but within tolerance
    ]:
        tracker, old = _supersede(new_source, new_follower, new_at=new_at)
        assert old.state == "follower_exit_unconfirmed", (new_source, new_follower, new_at)
        assert old.state not in INCIDENT_STATES and old.state in TERMINAL_STATES
        assert old.causal_classification == UNCONFIRMED_EXIT_CLASSIFICATION
        assert old.follower_flat_confirmation == "superseded_by_next_source_trade"
        assert tracker.take_superseded_incidents() == []
        assert not tracker.is_halted(OLD_TRADE)


def test_supersession_of_follower_open_without_flat_read():
    """4006 shape: follower open after source exit when the next trade opens."""
    tracker = _production_tracker()
    tracker.observe(OLD_TRADE, source_position=1, follower_position=1, observed_at=START)
    tracker.observe(OLD_TRADE, source_position=0, follower_position=1, observed_at=START + timedelta(minutes=1))
    tracker.observe(NEW_TRADE, source_position=-1, follower_position=1, observed_at=START + timedelta(minutes=4))
    assert tracker.episode(OLD_TRADE).state == "follower_late_exit"


def test_pending_flat_and_late_exit_evidence_survive_restart():
    tracker = _production_tracker()
    episode, _ = _replay(tracker, BULENOX_4007, EPISODE_4007[:6])
    assert episode.state == "open"
    evidence = episode.evidence()
    assert evidence["pending_follower_flat_at"] == "2026-10-08T16:48:09.525107Z"

    row = (
        episode.route.source_account, episode.route.follower_account, episode.route.canonical_contract,
        episode.route.source_trade_id, episode.source_entry_at, episode.source_entry_position,
        episode.source_entry_id, episode.source_exit_at, episode.source_exit_id,
        episode.follower_entry_at, episode.follower_entry_id, episode.follower_entry_position,
        episode.follower_exit_at, episode.follower_exit_id, episode.follower_window_start,
        episode.follower_window_end, episode.state, episode.causal_classification, evidence,
    )

    class _Result:
        def fetchall(self):
            return [row]

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, *_args, **_kwargs):
            return _Result()

    restored = load_open_copy_episodes(lambda: _Session(), strict=True)
    assert len(restored) == 1
    assert restored[0].pending_follower_flat_at == _ts("2026-10-08T16:48:09.525107Z")

    resumed = _production_tracker()
    resumed.restore_episodes(restored)
    rest, _ = _replay(resumed, BULENOX_4007, EPISODE_4007[6:])
    assert rest.state == "follower_late_exit"
    assert rest.disproved_follower_flat_at == _ts("2026-10-08T16:48:09.525107Z")


def test_migration_admits_late_exit_state_classification_and_halt_reason():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    sql = (root / "scripts" / "migrate_2026-10-08_2141_follower_late_exit.sql").read_text()
    assert "'follower_late_exit'" in sql
    assert f"'{LATE_EXIT_CLASSIFICATION}'" in sql
    assert "'follower_exit_unconfirmed'" in sql
    assert f"'{UNCONFIRMED_EXIT_CLASSIFICATION}'" in sql
    # Every pre-existing state, classification, and halt reason is preserved.
    for preserved in (
        "'open'", "'copy_pass'", "'follower_missed_roundtrip'", "'follower_early_exit'",
        "'source_open_follower_flat_then_source_exit_without_follower_entry'",
        "'follower_exited_while_source_open'", "'follower_exited_while_source_open_then_reversed'",
        "'follower_entry_rejected'",
    ):
        assert preserved in sql
    assert "follower_copy_route_halts_reason_known" in sql


# --------------------------------------------------------------------------
# #2141 security follow-up: unbounded copy-episode settings
# --------------------------------------------------------------------------

_COPY_EPISODE_SETTINGS = (
    ("ralph_copy_episode_exit_debounce_seconds", 5.0),
    ("ralph_copy_episode_late_exit_tolerance_seconds", 120.0),
    ("ralph_copy_episode_follower_flat_confirm_seconds", 30.0),
)


@pytest.mark.parametrize("name,default", _COPY_EPISODE_SETTINGS)
@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "garbage", "", "-5", True, None])
def test_bad_copy_episode_setting_falls_back_to_default(monkeypatch, name, default, raw):
    from src.config import Settings

    assert getattr(Settings(_env_file=None, **{name: raw}), name) == default
    if isinstance(raw, str):
        monkeypatch.setenv(name.upper(), raw)
        assert getattr(Settings(_env_file=None), name) == default


@pytest.mark.parametrize("name,default", _COPY_EPISODE_SETTINGS)
def test_copy_episode_setting_finite_values_pass_and_clamp_to_one_day(monkeypatch, name, default):
    from src.config import Settings

    assert getattr(Settings(_env_file=None, **{name: "45.5"}), name) == 45.5
    assert getattr(Settings(_env_file=None, **{name: 0}), name) == 0.0
    # Finite but absurd values clamp to one day (never overflow timedelta).
    assert getattr(Settings(_env_file=None, **{name: "1e9"}), name) == 86400.0
    assert getattr(Settings(_env_file=None, **{name: "1e100"}), name) == 86400.0
    assert getattr(Settings(_env_file=None, **{name: 1e308}), name) == 86400.0
    monkeypatch.setenv(name.upper(), "1e100")
    assert getattr(Settings(_env_file=None), name) == 86400.0
    monkeypatch.setenv(name.upper(), "7")
    assert getattr(Settings(_env_file=None), name) == 7.0


def test_tracker_construction_survives_unbounded_settings_values(monkeypatch):
    """Defence in depth: values that bypass validation never overflow timedelta."""
    from types import SimpleNamespace

    from src.live.executor import StrategyExecutor

    settings = SimpleNamespace(
        ralph_copy_episode_exit_debounce_seconds=float("inf"),
        ralph_copy_episode_late_exit_tolerance_seconds=1e100,
        ralph_copy_episode_follower_flat_confirm_seconds=float("nan"),
    )
    monkeypatch.setattr("src.config.get_settings", lambda: settings)
    executor = StrategyExecutor.__new__(StrategyExecutor)
    tracker = executor._copy_episode_state()
    assert tracker.exit_debounce == timedelta(seconds=5)
    assert tracker.late_exit_tolerance == timedelta(days=1)
    assert tracker.follower_flat_confirm == timedelta(seconds=30)
