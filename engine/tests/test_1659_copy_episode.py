"""Hermetic #1659 source/follower copy-episode regression tests."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.live.copy_episode import (
    CopyEpisodeTracker,
    CopyRoute,
    CopyRouteKey,
    load_active_copy_route_halts,
    notify_missed_roundtrip,
    persist_copy_episode,
    persist_copy_route_halt,
    persist_rejected_entry_route_halt,
    rearm_copy_route_halt,
)

T0 = datetime(2026, 9, 1, 14, 0, tzinfo=timezone.utc)
APEX_NQ = CopyRoute("SimCT-Apex-1", "APEX2573690000054", "NQ SEP26", "nt-source-100")
BULENOX_MYM = CopyRoute("SimCT-Bulenox-1", "BX-M103090070163", "MYM SEP26", "nt-source-101")


def test_apex_nq_source_only_miss_is_terminal_and_route_scoped():
    """2026-09-01 Apex NQ fixture: later flat reads cannot auto-ack it."""
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=1))
    other = CopyRoute("SimCT-Apex-1", "APEX2573690000055", "NQ SEP26", "nt-source-100")

    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0, halt_enabled=True)
    pending = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1), halt_enabled=True)
    assert pending and pending.state == "open"
    missed = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=2), halt_enabled=True)

    assert missed and missed.state == "follower_missed_roundtrip"
    assert missed.causal_classification == "source_open_follower_flat_then_source_exit_without_follower_entry"
    assert missed.source_entry_at == T0 and missed.source_exit_at == T0 + timedelta(seconds=1)
    assert missed.evidence()["follower"]["window_start"].endswith("Z")
    assert tracker.is_halted(APEX_NQ)
    assert not tracker.is_halted(other), "halt must not spill into another follower route"

    later_flat = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(hours=1), halt_enabled=True)
    assert later_flat is missed
    assert later_flat.state == "follower_missed_roundtrip"


def test_bulenox_mym_copy_pass_allows_one_tick_lag_and_never_halts():
    """Positive 2026-09-01 Bulenox MYM fixture, allowing one settled tick lag."""
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=2))
    tracker.observe(BULENOX_MYM, source_position=-1, follower_position=0, observed_at=T0)
    tracker.observe(BULENOX_MYM, source_position=-1, follower_position=-1, observed_at=T0 + timedelta(seconds=1))
    pending = tracker.observe(BULENOX_MYM, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=2), halt_enabled=True)
    # #2141: one flat follower read is provisional until a second confirms it.
    assert pending and pending.state == "open"
    result = tracker.observe(BULENOX_MYM, source_position=0, follower_position=0, observed_at=T0 + timedelta(minutes=5), halt_enabled=True)

    assert result and result.state == "copy_pass"
    assert result.causal_classification == "follower_entry_observed"
    assert result.follower_entry_at == T0 + timedelta(seconds=1)
    assert result.follower_exit_at == T0 + timedelta(seconds=2)
    assert not tracker.is_halted(BULENOX_MYM)


def test_copy_pass_is_immutable_on_duplicate_source_trade_observation():
    """A stale duplicate cannot reopen or backdate a terminal copy pass."""
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    tracker.observe(BULENOX_MYM, source_position=1, follower_position=0, observed_at=T0)
    tracker.observe(
        BULENOX_MYM, source_position=1, follower_position=1,
        observed_at=T0 + timedelta(seconds=1), follower_order_id="follower-entry",
    )
    passed = tracker.observe(
        BULENOX_MYM, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(seconds=2), source_order_id="source-exit",
    )
    # #2141: a confirming second flat follower read terminalizes the pass.
    passed = tracker.observe(
        BULENOX_MYM, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(minutes=5),
    )
    assert passed and passed.state == "copy_pass"
    evidence_before_duplicate = passed.evidence()

    stale = tracker.observe(
        BULENOX_MYM, source_position=1, follower_position=0,
        observed_at=T0 + timedelta(hours=1), source_order_id="stale-reopen",
    )

    assert stale is passed
    assert stale.state == "copy_pass"
    assert stale.evidence() == evidence_before_duplicate


def test_exit_debounce_avoids_false_miss_then_accepts_late_follower_entry():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=3))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1))
    still_open = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=3))
    assert still_open and still_open.state == "open"
    copied = tracker.observe(APEX_NQ, source_position=0, follower_position=1, observed_at=T0 + timedelta(seconds=4))
    assert copied and copied.follower_entry_at == T0 + timedelta(seconds=4)


def test_sep2_follower_exit_while_source_open_then_reverse_is_early_exit():
    """A copied follower TP followed by a source-close reverse cannot pass."""
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    tracker.observe(BULENOX_MYM, source_position=1, follower_position=1, observed_at=T0)
    tracker.observe(BULENOX_MYM, source_position=1, follower_position=0,
                    observed_at=T0 + timedelta(minutes=1))
    early = tracker.observe(BULENOX_MYM, source_position=0, follower_position=-1,
                            observed_at=T0 + timedelta(minutes=38), halt_enabled=True)

    assert early and early.state == "follower_early_exit"
    assert early.causal_classification == "follower_exited_while_source_open_then_reversed"
    assert early.follower_entry_position == 1
    assert tracker.is_halted(BULENOX_MYM)


def test_small_follower_lead_before_source_exit_remains_copy_pass():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    tracker.observe(BULENOX_MYM, source_position=1, follower_position=1, observed_at=T0)
    tracker.observe(BULENOX_MYM, source_position=1, follower_position=0,
                    observed_at=T0 + timedelta(seconds=1))
    passed = tracker.observe(BULENOX_MYM, source_position=0, follower_position=0,
                             observed_at=T0 + timedelta(seconds=3))

    assert passed and passed.state == "copy_pass"
    assert not tracker.is_halted(BULENOX_MYM)


def test_source_identity_episode_survives_flat_debounce():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=5))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    tracker.observe(APEX_NQ, source_position=0, follower_position=0,
                    observed_at=T0 + timedelta(seconds=1))
    pending = tracker.episode(APEX_NQ)
    assert pending and pending.route.source_trade_id == APEX_NQ.source_trade_id
    assert pending.state == "open"
    terminal = tracker.observe(APEX_NQ, source_position=0, follower_position=0,
                               observed_at=T0 + timedelta(seconds=7), halt_enabled=True)
    assert terminal and terminal.route.source_trade_id == APEX_NQ.source_trade_id
    assert terminal.state == "follower_missed_roundtrip"


def test_source_reopen_replaces_provisional_exit_audit_evidence_with_terminal_exit():
    persisted = []

    def persist(episode):
        persisted.append((episode.source_exit_at, episode.source_exit_id, episode.state))
        return True

    tracker = CopyEpisodeTracker(exit_debounce=timedelta(seconds=1), persist=persist)
    tracker.observe(
        APEX_NQ, source_position=1, follower_position=0, observed_at=T0,
        source_order_id="source-entry",
    )
    tracker.observe(
        APEX_NQ, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(seconds=1), source_order_id="provisional-exit",
    )
    reopened = tracker.observe(
        APEX_NQ, source_position=1, follower_position=0,
        observed_at=T0 + timedelta(seconds=2), source_order_id="source-reopen",
    )
    assert reopened and reopened.source_exit_at is None and reopened.source_exit_id is None

    tracker.observe(
        APEX_NQ, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(seconds=3), source_order_id="terminal-exit",
    )
    terminal = tracker.observe(
        APEX_NQ, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(seconds=4), source_order_id="terminal-confirmation",
    )

    assert terminal and terminal.state == "follower_missed_roundtrip"
    assert terminal.source_exit_at == T0 + timedelta(seconds=3)
    assert terminal.source_exit_id == "terminal-exit"
    assert persisted[-1] == (
        T0 + timedelta(seconds=3), "terminal-exit", "follower_missed_roundtrip",
    )


def test_flat_without_prior_source_open_is_not_a_copy_pass_or_episode():
    tracker = CopyEpisodeTracker()
    assert tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0) is None


def test_halt_gate_off_preserves_observation_but_never_halts():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    missed = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1), halt_enabled=False)
    assert missed and missed.state == "follower_missed_roundtrip"
    assert not tracker.is_halted(APEX_NQ)


def test_armed_terminal_episode_persistence_failure_preserves_local_containment(caplog):
    calls = []

    def broken_writer(episode):
        calls.append(episode.state)
        raise RuntimeError("database unavailable")

    tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0),
        persist=broken_writer,
        persist_halt=lambda *_: True,
    )
    with caplog.at_level("ERROR"):
        tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
        result = tracker.observe(
            APEX_NQ, source_position=0, follower_position=0,
            observed_at=T0 + timedelta(seconds=1), halt_enabled=True,
        )

    assert calls == ["open", "follower_missed_roundtrip"]
    assert result and result.state == "follower_missed_roundtrip"
    assert tracker.is_halted(APEX_NQ)
    assert tracker.halt_persistence_failed_for(APEX_NQ)
    assert not tracker.halt_persistence_failed_for(BULENOX_MYM)
    assert "copy_episode_terminal_persistence_unavailable" in caplog.text


def test_persistence_contract_contains_exact_route_and_separate_leg_evidence():
    captured = {}
    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, statement, params=None):
            captured["sql"], captured["params"] = str(statement), params
        def commit(self): captured["committed"] = True

    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0), persist=lambda episode: persist_copy_episode(lambda: Session(), episode))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0, source_order_id="source-entry")
    episode = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1), source_order_id="source-exit")
    assert episode and captured["committed"]
    assert "ON CONFLICT (source_account, follower_account, canonical_contract, source_trade_id, source_entry_at)" in captured["sql"]
    assert captured["params"]["source_account"] == "SimCT-Apex-1"
    assert captured["params"]["follower_account"] == "APEX2573690000054"
    assert captured["params"]["canonical_contract"] == "NQ SEP26"
    assert captured["params"]["source_entry_id"] == "source-entry"
    assert captured["params"]["source_exit_id"] == "source-exit"


def test_persist_failure_has_no_side_effect_or_exception():
    class BrokenSession:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, *_): raise RuntimeError("migration missing")
        def commit(self): raise AssertionError("must not commit")

    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    episode = tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    assert episode is not None
    assert not persist_copy_episode(lambda: BrokenSession(), episode)


def test_terminal_alert_uses_dedup_and_audited_chokepoint_only():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    missed = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1))
    assert missed is not None
    delivered, fired = [], []

    async def notifier(episode):
        # This is the adapter contract executor code must satisfy; a legacy
        # (strategy, reason) notifier would raise here rather than be hidden.
        assert episode is missed
        delivered.append(episode.route.alert_subject)

    def record_fire(alert_type, subject):
        fired.append((alert_type, subject))

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)) as should_fire:
        assert asyncio.run(notify_missed_roundtrip(missed, notifier, record_fire=record_fire))
    should_fire.assert_awaited_once_with("follower_missed_roundtrip", APEX_NQ.alert_subject, window_minutes=30)
    assert delivered == [APEX_NQ.alert_subject]
    assert fired == [("follower_missed_roundtrip", APEX_NQ.alert_subject)]


def test_terminal_alert_audits_dedup_drop_and_delivery_failure():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    missed = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1))
    assert missed is not None
    drops = []

    def record_drop(alert_type, subject, reason):
        drops.append((alert_type, subject, reason))

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)):
        assert not asyncio.run(notify_missed_roundtrip(missed, lambda _: None, record_drop=record_drop))
    assert drops == [("follower_missed_roundtrip", APEX_NQ.alert_subject, "dedup_suppressed")]

    async def broken_notifier(_episode):
        raise RuntimeError("telegram unavailable")

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)):
        assert not asyncio.run(notify_missed_roundtrip(missed, broken_notifier, record_drop=record_drop))
    assert drops[-1] == ("follower_missed_roundtrip", APEX_NQ.alert_subject, "delivery_failed")


def test_suppressed_or_failed_alert_has_no_dispatch_side_effect():
    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    missed = tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1))
    notifier = AsyncMock()
    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)):
        assert not asyncio.run(notify_missed_roundtrip(missed, notifier))
    notifier.assert_not_awaited()


def test_migration_contract_is_forward_only_and_preserves_foundation():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    migration = (root / "scripts" / "migrate_2026-09-03_1659_copy_episodes.sql").read_text()
    foundation = (root / "scripts" / "migrate_2026-09-02_1659_1660_execution_evidence_foundation.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS public.follower_copy_episodes" in migration
    assert "follower_missed_roundtrip" in migration
    assert "source_account, follower_account, canonical_contract, source_trade_id, source_entry_at" in migration
    assert "evidence                JSONB NOT NULL" in migration
    assert "CREATE INDEX CONCURRENTLY" in migration
    assert "CREATE TABLE IF NOT EXISTS public.follower_copy_route_halts" in migration
    assert "follower_copy_route_halts_verified_rearm" in migration
    assert "rearm_history         JSONB NOT NULL DEFAULT '[]'::jsonb" in migration
    assert "follower_copy_route_halts_rearm_history_array" in migration
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.follower_copy_episodes, public.follower_copy_route_halts TO ralph" in migration
    assert "GRANT USAGE, SELECT ON SEQUENCE public.follower_copy_episodes_id_seq TO ralph" in migration
    assert "follower_copy_episodes" not in foundation


def test_route_halt_is_scoped_by_exact_route_not_source_trade_identity():
    persisted = []
    tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0),
        persist_halt=lambda route, episode: persisted.append((route, episode)) or True,
    )
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1), halt_enabled=True)

    next_source_trade = CopyRoute("SimCT-Apex-1", "APEX2573690000054", "NQ SEP26", "nt-source-101")
    unrelated_contract = CopyRoute("SimCT-Apex-1", "APEX2573690000054", "ES SEP26", "nt-source-100")
    assert tracker.is_halted(next_source_trade), "restart/new entry must retain the exact route halt"
    assert not tracker.is_halted(unrelated_contract)
    assert persisted == [(APEX_NQ, tracker.episode(APEX_NQ))]


def test_restart_restore_and_documented_rearm_are_the_only_clear_path():
    key = APEX_NQ.halt_key
    tracker = CopyEpisodeTracker()
    tracker.restore_halts({key})
    assert tracker.is_halted(APEX_NQ)
    # A flat observation cannot clear a reloaded halt or create a false episode.
    assert tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0) is None
    assert tracker.is_halted(APEX_NQ)

    calls = []
    assert tracker.rearm(
        key,
        verified_by="ops-verified-2026-09-01",
        verification_evidence="ticket-1659/manual-broker-reconcile",
        persist_rearm=lambda route, operator, evidence: calls.append((route, operator, evidence)) or True,
    )
    assert calls == [(key, "ops-verified-2026-09-01", "ticket-1659/manual-broker-reconcile")]
    assert not tracker.is_halted(APEX_NQ)


def test_strict_halt_load_refuses_to_mistake_database_failure_for_no_halts():
    class BrokenSession:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, *_): raise RuntimeError("database unavailable")

    assert load_active_copy_route_halts(lambda: BrokenSession()) == set()
    with pytest.raises(RuntimeError, match="halt state unavailable"):
        load_active_copy_route_halts(lambda: BrokenSession(), strict=True)


def test_halt_persistence_load_and_verified_rearm_contracts():
    captured = []

    class Result:
        rowcount = 1
        def fetchall(self):
            return [("SimCT-Apex-1", "APEX2573690000054", "NQ SEP26")]

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, statement, params=None):
            captured.append((str(statement), params))
            return Result()
        def commit(self): captured.append(("commit", None))

    tracker = CopyEpisodeTracker(exit_debounce=timedelta(0))
    opened = tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    assert opened is not None
    assert persist_copy_route_halt(lambda: Session(), APEX_NQ, opened)
    assert load_active_copy_route_halts(lambda: Session()) == {APEX_NQ.halt_key}
    assert rearm_copy_route_halt(lambda: Session(), APEX_NQ.halt_key, "ops", "ticket")

    sql = "\n".join(item[0] for item in captured if item[0] != "commit")
    assert "INSERT INTO follower_copy_route_halts" in sql
    assert "rearmed_at = NULL" in sql
    assert "rearm_history = rearm_history || jsonb_build_array" in sql
    assert "WHERE rearmed_at IS NULL" in sql
    assert "rearmed_by = :verified_by" in sql


def test_rearm_rejects_missing_operator_evidence():
    tracker = CopyEpisodeTracker()
    tracker.restore_halts({APEX_NQ.halt_key})
    with pytest.raises(ValueError):
        tracker.rearm(APEX_NQ, verified_by="", verification_evidence="ticket", persist_rearm=lambda *_: True)
    with pytest.raises(ValueError):
        rearm_copy_route_halt(lambda: None, APEX_NQ.halt_key, "ops", "")


def test_second_halt_after_verified_rearm_is_durable_and_reloads_active():
    """A new incident must reactivate a rearmed route, not update zero rows."""
    captured = []

    class Result:
        rowcount = 1
        def fetchall(self):
            return [(APEX_NQ.source_account, APEX_NQ.follower_account, APEX_NQ.canonical_contract)]

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, statement, params=None):
            captured.append((str(statement), params))
            return Result()
        def commit(self): captured.append(("commit", None))

    first = CopyEpisodeTracker(exit_debounce=timedelta(0))
    first.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    incident = first.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1))
    assert incident is not None
    assert persist_copy_route_halt(lambda: Session(), APEX_NQ, incident)
    assert rearm_copy_route_halt(lambda: Session(), APEX_NQ.halt_key, "ops", "verified-ticket")

    second_route = CopyRoute(
        APEX_NQ.source_account, APEX_NQ.follower_account, APEX_NQ.canonical_contract, "nt-source-102"
    )
    second = CopyEpisodeTracker(exit_debounce=timedelta(0))
    second.observe(second_route, source_position=1, follower_position=0, observed_at=T0 + timedelta(minutes=5))
    second_incident = second.observe(second_route, source_position=0, follower_position=0, observed_at=T0 + timedelta(minutes=5, seconds=1))
    assert second_incident is not None
    assert persist_copy_route_halt(lambda: Session(), second_route, second_incident)
    restarted = CopyEpisodeTracker()
    restarted.restore_halts(load_active_copy_route_halts(lambda: Session()))
    assert restarted.is_halted(second_route)

    sql = "\n".join(item[0] for item in captured if item[0] != "commit")
    assert "rearmed_at = NULL" in sql
    assert "rearm_history = rearm_history || jsonb_build_array" in sql


def test_zero_row_halt_persistence_remains_fail_closed_in_memory():
    """A denied/zero-row upsert cannot be mistaken for a durable success."""
    class Result:
        rowcount = 0

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, *_): return Result()
        def rollback(self): pass
        def commit(self): raise AssertionError("zero-row upsert must not commit")

    tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0),
        persist_halt=lambda route, episode: persist_copy_route_halt(lambda: Session(), route, episode),
    )
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    tracker.observe(APEX_NQ, source_position=0, follower_position=0, observed_at=T0 + timedelta(seconds=1), halt_enabled=True)
    assert tracker.is_halted(APEX_NQ)
    assert tracker.halt_persistence_failed


def test_halt_persistence_fails_closed_on_unknown_rowcount():
    """A driver without rowcount cannot prove durable containment."""
    calls = []

    class Result:
        pass

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, *_): return Result()
        def rollback(self): calls.append("rollback")
        def commit(self): raise AssertionError("unknown-rowcount upsert must not commit")

    episode = CopyEpisodeTracker(exit_debounce=timedelta(0)).observe(
        APEX_NQ, source_position=1, follower_position=0, observed_at=T0,
    )
    assert episode is not None
    assert not persist_copy_route_halt(lambda: Session(), APEX_NQ, episode)
    assert calls == ["rollback"]


def test_containment_callback_distinguishes_observation_persistence_and_verified_rearm():
    events = []
    calls = []

    def record(event, outcome, route, before, after):
        events.append((event, outcome, route, before, after))

    def persist(episode):
        calls.append(("episode", episode.state))
        return episode.state != "follower_missed_roundtrip"

    def persist_halt(route, episode):
        calls.append(("halt", episode.state))
        return True

    tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0), persist=persist, persist_halt=persist_halt,
        record_containment=record,
    )
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    terminal = tracker.observe(
        APEX_NQ, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(seconds=1), halt_enabled=True,
    )
    assert terminal and terminal.state == "follower_missed_roundtrip"
    assert tracker.is_halted(APEX_NQ)
    assert tracker.halt_persistence_failed_for(APEX_NQ)
    assert calls == [("episode", "open"), ("episode", "follower_missed_roundtrip"), ("halt", "follower_missed_roundtrip")]
    assert ("copy_episode_observed", "observed") in {(event, outcome) for event, outcome, *_ in events}
    assert ("copy_episode_persist", "failed") in {(event, outcome) for event, outcome, *_ in events}
    assert ("copy_route_halt_persist", "succeeded") in {(event, outcome) for event, outcome, *_ in events}

    assert tracker.rearm(
        APEX_NQ, verified_by="ops", verification_evidence="ticket",
        persist_rearm=lambda *_: True,
    )
    assert not tracker.is_halted(APEX_NQ)
    assert ("copy_route_rearm", "verified") in {(event, outcome) for event, outcome, *_ in events}


def test_telemetry_exception_does_not_change_tracker_persistence_or_fail_closed_order():
    calls = []

    def persist(episode):
        calls.append(("episode", episode.state))
        return True

    def persist_halt(route, episode):
        calls.append(("halt", episode.state))
        return False

    tracker = CopyEpisodeTracker(
        exit_debounce=timedelta(0), persist=persist, persist_halt=persist_halt,
        record_containment=lambda *_: (_ for _ in ()).throw(RuntimeError("audit unavailable")),
    )
    tracker.observe(APEX_NQ, source_position=1, follower_position=0, observed_at=T0)
    terminal = tracker.observe(
        APEX_NQ, source_position=0, follower_position=0,
        observed_at=T0 + timedelta(seconds=1), halt_enabled=True,
    )
    assert terminal and terminal.state == "follower_missed_roundtrip"
    assert calls == [("episode", "open"), ("episode", "follower_missed_roundtrip"), ("halt", "follower_missed_roundtrip")]
    assert tracker.is_halted(APEX_NQ)
    assert tracker.halt_persistence_failed_for(APEX_NQ)


def test_rejected_follower_entry_halt_is_independent_and_rearm_clears_both_sets():
    calls = []
    tracker = CopyEpisodeTracker()
    assert tracker.arm_rejected_entry_halt(
        APEX_NQ, evidence={"nt_time": T0.isoformat(), "native_reason": None},
        persist=lambda route, evidence: calls.append((route, evidence)) or True,
    )
    assert tracker.is_rejected_entry_halted(APEX_NQ)
    assert tracker.is_halted(APEX_NQ)
    assert tracker.rearm(
        APEX_NQ, verified_by="ops", verification_evidence="ticket-2020",
        persist_rearm=lambda *_: True,
    )
    assert not tracker.is_rejected_entry_halted(APEX_NQ)
    assert not tracker.is_halted(APEX_NQ)
    assert calls


def test_rejected_route_halt_persistence_does_not_rearm_verified_route_from_old_event():
    class Result:
        rowcount = 0

    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, *args): return Result()
        def rollback(self): pass
        def commit(self): raise AssertionError("old rejection must not clear rearm")

    assert not persist_rejected_entry_route_halt(
        lambda: Session(), APEX_NQ, {"nt_time": T0.isoformat(), "native_reason": None},
    )
