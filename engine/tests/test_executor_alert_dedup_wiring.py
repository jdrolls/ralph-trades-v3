"""V4.1.39 / issue #231 H2: integration tests for the alert_dedup wiring
inside `engine/src/live/executor.py`.

The dedup helper is well-tested in isolation (see test_alert_dedup.py).
What had been left to visual review is whether the 3 executor.py call sites
actually invoke `should_fire` / `acknowledge` with the right keys, windows,
and ordering relative to other branches (creds check, message build, etc.).

This file covers:

  1. `_notify_flatten_failure(strategy, instrument)` →
     - looks up and records `orphan_quarantine` only after Telegram delivery
     - calls AFTER the Telegram-creds check (#231 M2): if token/chat_id
        are missing, should_fire must NOT be called (otherwise we mutate
        dedup state for an alert we never send and silently suppress the
        next real one when creds reappear).
     - suppresses the Telegram POST when should_fire returns False.

  2. `_handle_follower_divergences(strategy, [(follower, sim, foll), ...])` →
     - calls `should_fire("follower_divergence",
        f"{strategy.id}:{follower}", window_minutes=30)`
     - one call per (strategy, follower) pair in the divergence list.
     - routine divergence pages are delegated to the canonical heartbeat,
       while sim-flat/follower-open naked positions retain their T1 page.

  3. `_clear_orphan_state(strategy)` →
     - issues a DELETE FROM alert_dedup row inline against the sync DB
        (PR #230 CRITICAL #3 — sync DELETE so it doesn't get swallowed by
        loop shutdown).
     - the DELETE uses alert_type='orphan_quarantine' and
        subject_id=str(strategy.id).

Pattern: mirrors test_follower_account_validation.py — bypasses
StrategyExecutor's broker-instantiating __init__ via __new__, AsyncMocks
the dedup helper, asserts awaited args.

ib_async is a hard import of executor.py; skip the whole module when it's
unavailable.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_strategy(
    *,
    strategy_id: int = 56,
    strategy_type_id: str = "trend_mtf",
    # V4.1.40 (issue #239 cross-cutting): default to a copy-trade name so the
    # alert path is exercised. SimRalph-* is forward-test and would short-circuit
    # at _should_alert_for_strategy before reaching should_fire. Tests that want
    # to assert suppression on forward-test rows live in test_forward_test_alert_suppression.py.
    broker_account_name: str = "SimCT-Apex-1",
    instrument_id: str = "ES.v.0",
    live_instrument_id: str | None = None,
) -> SimpleNamespace:
    """Minimal LiveStrategy stand-in. Only the attributes touched by the
    three call sites under test."""
    return SimpleNamespace(
        id=strategy_id,
        strategy_type_id=strategy_type_id,
        broker_account_name=broker_account_name,
        instrument_id=instrument_id,
        live_instrument_id=live_instrument_id,
        orphan_quarantined_at=datetime(2026, 7, 12, 12, 0),
    )


def _make_executor() -> StrategyExecutor:
    """Build a StrategyExecutor with __new__ to skip broker init, then attach
    just enough surface for the 3 call sites."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = []
    ex._strategy_names = {"trend_mtf": "Trend MTF"}
    # ct_trader exists but flatten_position isn't called in these paths.
    ex.ct_trader = SimpleNamespace(flatten_position=AsyncMock(return_value=True))
    # _record_rejection_event is sync; stub it to a no-op spy.
    ex._record_rejection_event = MagicMock(return_value=None)
    # _notify_follower_divergence / _notify_auto_flatten are async fire-and-
    # forget; stub them with AsyncMock so asyncio.ensure_future doesn't blow up.
    ex._notify_follower_divergence = AsyncMock(return_value=None)
    ex._notify_auto_flatten = AsyncMock(return_value=None)
    return ex


class _SettingsStub:
    """A get_settings() stand-in. Defaults: Telegram is configured."""

    def __init__(
        self,
        *,
        telegram_bot_token: str = "fake-token",
        telegram_chat_id: str = "12345",
        ralph_auto_flatten_follower_divergence: bool = False,
    ) -> None:
        self.telegram_bot_token = telegram_bot_token
        self.telegram_chat_id = telegram_chat_id
        self.ralph_auto_flatten_follower_divergence = (
            ralph_auto_flatten_follower_divergence
        )


# ---------------------------------------------------------------------------
# _notify_flatten_failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_flatten_failure_calls_should_fire_with_correct_args():
    """When creds are present and dedup says fire, the call site must:
      - call should_fire_once("orphan_quarantine", str(strategy.id))
      - then POST to Telegram.
    """
    ex = _make_executor()
    strat = _make_strategy(strategy_id=42)
    fake_has_fired_once = AsyncMock(return_value=False)
    fake_record_fired_once = AsyncMock()
    fake_settings = _SettingsStub()

    # httpx.AsyncClient.post must not actually hit the network.
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"ok": True}
    mock_client.post = AsyncMock(return_value=response)

    with patch("src.live._alert_dedup.has_fired_once", fake_has_fired_once), patch(
        "src.live._alert_dedup.record_fired_once", fake_record_fired_once
    ), patch(
        "src.config.get_settings", return_value=fake_settings
    ), patch("httpx.AsyncClient", return_value=mock_client):
        await ex._notify_flatten_failure(strat, "ES.v.0")

    fake_has_fired_once.assert_awaited_once_with(
        "orphan_quarantine", "42:2026-07-12T12:00:00"
    )
    fake_record_fired_once.assert_awaited_once_with(
        "orphan_quarantine", "42:2026-07-12T12:00:00"
    )
    # Telegram POST fired (creds present, dedup said fire).
    mock_client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_flatten_failure_suppresses_when_dedup_returns_false():
    """should_fire=False → no Telegram POST, but should_fire still ran."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=42)
    fake_has_fired_once = AsyncMock(return_value=True)
    fake_record_fired_once = AsyncMock()
    fake_settings = _SettingsStub()

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"ok": True}
    mock_client.post = AsyncMock(return_value=response)

    with patch("src.live._alert_dedup.has_fired_once", fake_has_fired_once), patch(
        "src.live._alert_dedup.record_fired_once", fake_record_fired_once
    ), patch(
        "src.config.get_settings", return_value=fake_settings
    ), patch("httpx.AsyncClient", return_value=mock_client):
        await ex._notify_flatten_failure(strat, "ES.v.0")

    fake_has_fired_once.assert_awaited_once()
    fake_record_fired_once.assert_not_called()
    mock_client.post.assert_not_called()


@pytest.mark.asyncio
async def test_notify_flatten_failure_is_single_shot_until_orphan_is_cleared():
    """#1011: post-session retries cannot repeat the initial orphan page."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=42)
    fake_has_fired_once = AsyncMock(side_effect=[False, True])
    fake_record_fired_once = AsyncMock()
    fake_settings = _SettingsStub()

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"ok": True}
    mock_client.post = AsyncMock(return_value=response)

    with patch("src.live._alert_dedup.has_fired_once", fake_has_fired_once), patch(
        "src.live._alert_dedup.record_fired_once", fake_record_fired_once
    ), patch(
        "src.config.get_settings", return_value=fake_settings
    ), patch("httpx.AsyncClient", return_value=mock_client):
        await ex._notify_flatten_failure(strat, "ES.v.0")
        await ex._notify_flatten_failure(strat, "ES.v.0")

    assert fake_has_fired_once.await_count == 2
    fake_record_fired_once.assert_awaited_once()
    mock_client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_flatten_failure_records_only_after_confirmed_delivery():
    """A Telegram transport failure leaves the incident eligible for a retry."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=42)
    fake_has_fired_once = AsyncMock(side_effect=[False, False])
    fake_record_fired_once = AsyncMock()
    fake_settings = _SettingsStub()

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"ok": True}
    mock_client.post = AsyncMock(side_effect=[OSError("telegram unavailable"), response])

    with patch("src.live._alert_dedup.has_fired_once", fake_has_fired_once), patch(
        "src.live._alert_dedup.record_fired_once", fake_record_fired_once
    ), patch(
        "src.config.get_settings", return_value=fake_settings
    ), patch("httpx.AsyncClient", return_value=mock_client):
        await ex._notify_flatten_failure(strat, "ES.v.0")
        await ex._notify_flatten_failure(strat, "ES.v.0")

    assert mock_client.post.await_count == 2
    fake_record_fired_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_flatten_failure_does_not_dedup_when_creds_missing():
    """#231 M2: creds-check runs BEFORE should_fire. If Telegram is not
    configured the dedup row must NOT be mutated — otherwise the first
    real alert after creds get added at runtime would be suppressed.
    """
    ex = _make_executor()
    strat = _make_strategy(strategy_id=42)
    fake_has_fired_once = AsyncMock(return_value=False)
    fake_settings_no_creds = _SettingsStub(
        telegram_bot_token="", telegram_chat_id=""
    )

    with patch("src.live._alert_dedup.has_fired_once", fake_has_fired_once), patch(
        "src.config.get_settings", return_value=fake_settings_no_creds
    ):
        await ex._notify_flatten_failure(strat, "ES.v.0")

    fake_has_fired_once.assert_not_called(), (
        "M2 regression: dedup ran even though Telegram creds were "
        "missing — first real alert after creds are added at runtime will "
        "be silently suppressed by the dedup row this no-op wrote"
    )


# ---------------------------------------------------------------------------
# _handle_follower_divergences
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_follower_divergences_calls_should_fire_per_pair():
    """One should_fire per (strategy, follower) pair, key
    f"{strategy.id}:{follower}", window 30 min."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=56)
    divergences = [
        ("APEX2573690000054", 0, 1),
        ("BX-M103090052061", 2, 0),
    ]
    fake_should_fire = AsyncMock(return_value=True)
    fake_settings = _SettingsStub()

    with patch("src.live._alert_dedup.should_fire", fake_should_fire), patch(
        "src.config.get_settings", return_value=fake_settings
    ):
        await ex._handle_follower_divergences(strat, divergences)

    # Two pairs → two calls.
    assert fake_should_fire.await_count == 2
    keys = [call.args[1] for call in fake_should_fire.await_args_list]
    assert keys == ["56:APEX2573690000054", "56:BX-M103090052061"]
    # All calls use the follower_divergence alert_type and 30-min window.
    for call in fake_should_fire.await_args_list:
        assert call.args[0] == "follower_divergence"
        assert call.kwargs.get("window_minutes") == 30


@pytest.mark.asyncio
async def test_handle_follower_divergences_suppresses_per_pair_on_false():
    """If should_fire returns False for a given (strategy, follower) pair,
    the Telegram task for that pair must NOT be scheduled."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=56)
    divergences = [
        ("APEX2573690000054", 0, 1),  # suppressed by dedup
        ("BX-M103090052061", 2, 0),   # routine: heartbeat owns page
    ]
    # First call False, second True.
    fake_should_fire = AsyncMock(side_effect=[False, True])
    fake_settings = _SettingsStub()

    with patch("src.live._alert_dedup.should_fire", fake_should_fire), patch(
        "src.config.get_settings", return_value=fake_settings
    ):
        await ex._handle_follower_divergences(strat, divergences)
        # Let any ensure_future tasks drain so AsyncMock spies see the call.
        await asyncio.sleep(0)

    assert fake_should_fire.await_count == 2
    ex._notify_follower_divergence.assert_not_called()
    ex._record_rejection_event.assert_called_once_with(
        event_type="follower_divergence",
        strategy_id=56,
        sim_account="SimCT-Apex-1",
        follower_account="BX-M103090052061",
        instrument="ES.v.0",
        sim_pos=2,
        follower_pos=0,
        reason="sim_vs_follower_disagreement",
        # #1414 item 4: the non-naked branch now stamps what it did, so an empty
        # action_taken is a real defect signal rather than the silent default.
        action_taken="recorded_no_remediation",
    )


@pytest.mark.asyncio
async def test_handle_follower_divergence_keeps_naked_position_t1_page():
    """Sim flat + funded follower open is a naked-position T1 exception."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=56)

    with patch(
        "src.live._alert_dedup.should_fire", AsyncMock(return_value=True)
    ), patch("src.config.get_settings", return_value=_SettingsStub()):
        await ex._handle_follower_divergences(
            strat, [("APEX2573690000054", 0, 1)]
        )
        await asyncio.sleep(0)

    ex._notify_follower_divergence.assert_awaited_once_with(
        strat, "APEX2573690000054", 0, 1
    )
    # The notifier owns the durable event for this T1 path; the handler must
    # not insert a second delegated-page audit record.
    ex._record_rejection_event.assert_not_called()


@pytest.mark.asyncio
async def test_handle_follower_divergences_empty_list_is_a_noop():
    """No divergences → no dedup calls, no Telegram tasks. Defensive guard."""
    ex = _make_executor()
    strat = _make_strategy(strategy_id=56)
    fake_should_fire = AsyncMock(return_value=True)

    with patch("src.live._alert_dedup.should_fire", fake_should_fire):
        await ex._handle_follower_divergences(strat, [])

    fake_should_fire.assert_not_called()
    ex._notify_follower_divergence.assert_not_called()


# ---------------------------------------------------------------------------
# _clear_orphan_state
# ---------------------------------------------------------------------------


def test_clear_orphan_state_deletes_dedup_row_inline():
    """The sync DELETE path (PR #230 CRITICAL #3) must:
      - mutate strategy.orphan_quarantined_at to None
      - execute a DELETE FROM alert_dedup with the right bound params
    Failure of the DELETE must NOT raise.
    """
    ex = _make_executor()
    strat = _make_strategy(strategy_id=99)
    strat.orphan_quarantined_at = "2026-05-13T20:00:00Z"
    ex._orphan_retry_state = {99: object()}
    ex._recovery_tasks = {99: object()}

    # Spy on the sync get_db context — capture every db.execute call's stmt
    # text and bound params.
    executed: list[tuple[str, dict]] = []

    class _StubDB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            # SQLAlchemy `text(...)` objects expose .text or stringify.
            executed.append((str(stmt), params or {}))
            return SimpleNamespace(first=lambda: None, rowcount=1)

    with patch("src.live.executor.get_db", return_value=_StubDB()):
        ex._clear_orphan_state(strat)

    # Quarantine flag cleared in memory.
    assert strat.orphan_quarantined_at is None
    # In-memory retry/recovery state evicted.
    assert 99 not in ex._orphan_retry_state
    assert 99 not in ex._recovery_tasks

    # At least one DELETE FROM alert_dedup ran for both orphan incident keys.
    deletes = [
        (stmt, params)
        for stmt, params in executed
        if "DELETE FROM alert_dedup" in stmt
    ]
    assert deletes, (
        "PR #230 CRITICAL #3 regression: _clear_orphan_state did not issue "
        "the inline DELETE FROM alert_dedup. The async acknowledge() call "
        "had a shutdown race; the inline sync DELETE is what guarantees "
        "the dedup row is gone before the next orphan event."
    )
    stmt, params = deletes[0]
    assert "orphan_quarantine" in stmt
    assert "orphan_recovery_exhausted" in stmt
    assert params == {"s": "99", "prefix": "99:%"}


def test_clear_orphan_state_swallows_dedup_db_error():
    """A DB failure during the inline DELETE must NOT propagate — at worst
    the dedup row times out naturally on the 120-min boundary. The orphan
    state in memory must still be cleared.
    """
    ex = _make_executor()
    strat = _make_strategy(strategy_id=99)
    strat.orphan_quarantined_at = "2026-05-13T20:00:00Z"

    call_count = {"n": 0}

    class _StubDB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            call_count["n"] += 1
            # Fail on the alert_dedup DELETE, but let the UPDATE of
            # live_strategies pass so we can isolate the DELETE swallow.
            if "DELETE FROM alert_dedup" in str(stmt):
                raise OSError("simulated DB outage")
            return SimpleNamespace(first=lambda: None, rowcount=1)

    with patch("src.live.executor.get_db", return_value=_StubDB()):
        # Must not raise.
        ex._clear_orphan_state(strat)

    # Quarantine flag still cleared in memory even though DB DELETE failed.
    assert strat.orphan_quarantined_at is None


def test_clear_orphan_state_preserves_ambiguous_close_until_operator_clear():
    ex = _make_executor()
    strat = _make_strategy(strategy_id=99)
    claim_time = datetime(2026, 9, 28, 12, 0)
    strat.orphan_quarantined_at = claim_time
    strat.orphan_recovery_suppressed = True
    strat._session_close_recovery_suppressed = True
    ex._orphan_retry_state = {99: object()}
    ex._recovery_tasks = {99: object()}

    with patch("src.live.executor.get_db") as get_db:
        ex._clear_orphan_state(strat)

    get_db.assert_not_called()
    assert strat.orphan_quarantined_at == claim_time
    assert strat.orphan_recovery_suppressed is True
    assert strat._session_close_recovery_suppressed is True
    assert 99 in ex._orphan_retry_state
    assert 99 in ex._recovery_tasks


def test_clear_orphan_state_keeps_runtime_latch_when_db_cas_misses():
    ex = _make_executor()
    strat = _make_strategy(strategy_id=99)
    claim_time = datetime(2026, 9, 28, 12, 0)
    strat.orphan_quarantined_at = claim_time
    strat.orphan_recovery_suppressed = False

    class _StubDB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *_args, **_kwargs):
            return SimpleNamespace(rowcount=0)

    with patch("src.live.executor.get_db", return_value=_StubDB()):
        ex._clear_orphan_state(strat)

    assert strat.orphan_quarantined_at == claim_time
