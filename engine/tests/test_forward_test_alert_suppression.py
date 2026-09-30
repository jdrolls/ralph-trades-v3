"""Tests for forward-test Telegram alert suppression (issue #239).

The helper `_should_alert_for_strategy` is a pure-logic boolean: True when
a LiveStrategy's broker_account_name does NOT start with "SimRalph" (the
forward-testing convention). Every strategy-bound `_notify_*` path in
StrategyExecutor early-returns when the helper says False.

The helper is module-level so it tests without invoking broker constructors.
Each `_notify_*` integration test calls the method against a stubbed strategy
and asserts the httpx transport was NEVER touched on a SimRalph row.

Note: skipped when running outside the production VPS — `src.live.executor`
imports `ib_async` for IBKR market data, which is not part of the dev-mode
install. CI on dora picks these tests up; local runs skip cleanly.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live._alert_audit import (  # noqa: E402
    OUTCOME_BENIGN_CLOSE_LAG,
    OUTCOME_EXPECTED_SUPPRESSED,
)
from src.live import executor as executor_module  # noqa: E402
from src.live.executor import (  # noqa: E402
    StrategyExecutor,
    _should_alert_for_strategy,
)


def _telegram_response(status_code: int = 200, *, ok: bool = True) -> SimpleNamespace:
    def raise_for_status() -> None:
        if status_code >= 400:
            raise RuntimeError(f"HTTP {status_code}")

    return SimpleNamespace(
        status_code=status_code,
        raise_for_status=raise_for_status,
        json=lambda: {"ok": ok},
    )


# ---------------------------------------------------------------------------
# Pure-logic helper tests
# ---------------------------------------------------------------------------


def _strat(broker_account_name: str = "") -> SimpleNamespace:
    """Minimal LiveStrategy-shaped proxy. Add fields per-test as needed."""
    return SimpleNamespace(
        id=42,
        broker_account_name=broker_account_name,
    )


@pytest.mark.parametrize(
    "name,expected",
    [
        # Forward-test convention — suppress
        ("SimRalph-1", False),
        ("SimRalph-4", False),
        ("SimRalph-99", False),
        ("simralph-1", False),  # case-insensitive
        ("SIMRALPH-1", False),
        ("  SimRalph-1  ", False),  # whitespace tolerated
        # Copy-trade masters — alert
        ("SimCT-Apex-1", True),
        ("SimCT-Bulenox-2", True),
        ("SimCT-Lucid-1", True),
        # Real PA account names — alert
        ("BX-M103090052061", True),
        ("APEX2573690000053", True),
        ("TDFYSL50213667410", True),
        # Edge cases — fail open (alert)
        ("", True),  # missing name = fail open, do not silence real alerts
        # Substring containing "SimRalph" but not as prefix — alert (defense-in-depth)
        ("NotASimRalphAccount", True),
        # Adjacent prefix that should NOT match
        ("SimRal", True),  # too short — does not start with "SimRalph"
    ],
)
def test_should_alert_for_strategy(name: str, expected: bool) -> None:
    strat = _strat(broker_account_name=name)
    assert _should_alert_for_strategy(strat) is expected


def test_should_alert_handles_none_broker_account() -> None:
    """Defensive: a None broker_account_name (somehow) should fail open to alert."""
    strat = SimpleNamespace(id=1, broker_account_name=None)
    assert _should_alert_for_strategy(strat) is True


# ---------------------------------------------------------------------------
# Integration: every strategy-bound _notify_* path respects the gate.
#
# Each test instantiates a bare StrategyExecutor and stubs the strategy. We
# patch httpx.AsyncClient at the module level so any network call would fail
# the assertion. The audit log line is captured via caplog.
# ---------------------------------------------------------------------------


@pytest.fixture
def executor() -> StrategyExecutor:
    """Bare StrategyExecutor — bypasses broker init via __new__."""
    e = StrategyExecutor.__new__(StrategyExecutor)
    e._strategy_names = {}
    e.broker = "crosstrade"
    return e


def _full_strat(broker_account_name: str) -> SimpleNamespace:
    """LiveStrategy-shaped proxy with every field touched by _notify_* methods."""
    return SimpleNamespace(
        id=42,
        winner_name="Test Strat",
        strategy_type_id="orb",
        instrument_id="MES.v.0",
        live_instrument_id=None,
        tick_size=0.25,
        current_position=0,
        sim_account_id=10,
        broker_account_name=broker_account_name,
        follower_accounts=[],
        follower_firms=[],
        orphan_quarantined_at=None,
    )


def _settings_with_telegram() -> SimpleNamespace:
    """Fake settings: present token + chat_id so the post-gate code would attempt to fire."""
    return SimpleNamespace(
        ralph_trade_notify="realtime",
        telegram_bot_token="FAKE_TOKEN",
        telegram_chat_id="-100123",
    )


def test_notify_trade_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Forward-test strategy: no httpx call, debug-log audit fires."""
    strat = _full_strat("SimRalph-3")
    signal = {"action": "Buy"}

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client:
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_trade(
                strat, signal, quantity=1, tp_ticks=10, sl_ticks=10,
                order_status="Filled",
            )
        )

    # Audit log line MUST fire (the canonical evidence operators grep for).
    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=trade_entry" in caplog.text
    assert "strategy_id=42" in caplog.text
    # httpx must never have been touched.
    mock_client.assert_not_called()


def test_notify_trade_fires_on_copy_trade(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Copy-trade strategy: httpx post is reached (then we stub it)."""
    strat = _full_strat("SimCT-Apex-1")
    signal = {"action": "Buy"}

    fake_post = AsyncMock()
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = fake_post
    fake_client.__aexit__.return_value = None

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_trade(
                strat, signal, quantity=1, tp_ticks=10, sl_ticks=10,
                order_status="Filled",
            )
        )

    # Suppression log must NOT fire on a copy-trade row.
    assert "telegram_suppressed_forward_test" not in caplog.text
    # Telegram post must have been attempted.
    fake_post.assert_called_once()


def test_notify_rejection_alert_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Forward-test rejection: no httpx, audit log fires, DB audit recorded."""
    strat = _full_strat("SimRalph-2")

    # Capture _record_rejection_event so we can assert audit still happens
    # with the action_taken=alert_skipped_forward_test sentinel.
    recorded = []
    executor._record_rejection_event = lambda **kw: recorded.append(kw)

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client:
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_rejection_alert(strat, instrument="MES", count=1)
        )

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=rejection" in caplog.text
    mock_client.assert_not_called()
    # Audit row recorded with the correct sentinel
    assert len(recorded) == 1
    assert recorded[0]["event_type"] == "entry_rejection"
    assert recorded[0]["action_taken"] == "alert_skipped_forward_test"


def test_notify_reconcile_mismatch_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Forward-test reconcile mismatch: no httpx, audit log fires."""
    strat = _full_strat("SimRalph-1")
    recorded = []
    executor._record_rejection_event = lambda **kw: recorded.append(kw)
    fires = []
    # V5.4 (#1802/#1781): the dropped forensic fire must carry the
    # expected_suppressed outcome so R1/R2 stop promoting it.
    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client, \
         patch("src.live.executor.record_fire", side_effect=lambda *a, **kw: fires.append(kw)):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_reconcile_mismatch(strat, "MES", db_pos=1, nt_pos=0)
        )

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=reconcile_mismatch" in caplog.text
    mock_client.assert_not_called()
    assert len(recorded) == 1
    assert recorded[0]["action_taken"] == "alert_skipped_forward_test"
    # Ledger row stays forensic (CRITICAL, drop) but is tagged non-actionable.
    assert len(fires) == 1
    assert fires[0]["severity"] == "CRITICAL"
    assert fires[0]["delivery_action"] == "drop"
    assert fires[0]["delivered"] is False
    assert fires[0]["outcome"] == OUTCOME_EXPECTED_SUPPRESSED


def test_notify_reconcile_mismatch_benign_close_lag_outcome(
    executor: StrategyExecutor,
) -> None:
    """Issue #783's suppress_telegram path (#1802/#1781): forensic row tagged
    benign_close_lag, no Telegram emit, and severity stays CRITICAL — selection
    keys on outcome, not severity."""
    strat = _full_strat("APEX2573690000060")
    recorded = []
    executor._record_rejection_event = lambda **kw: recorded.append(kw)
    fires = []
    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client, \
         patch("src.live.executor.record_fire", side_effect=lambda *a, **kw: fires.append(kw)):
        asyncio.run(
            executor._notify_reconcile_mismatch(
                strat, "MES", db_pos=1, nt_pos=0, suppress_telegram=True,
            )
        )

    mock_client.assert_not_called()
    assert len(recorded) == 1
    assert recorded[0]["action_taken"] == "alert_suppressed_db_lag"
    assert len(fires) == 1
    assert fires[0]["severity"] == "CRITICAL"
    assert fires[0]["delivery_action"] == "drop"
    assert fires[0]["outcome"] == OUTCOME_BENIGN_CLOSE_LAG


def test_notify_reconcile_mismatch_genuine_paths_stay_unclassified(
    executor: StrategyExecutor,
) -> None:
    """Review guard (PR #1837): a copy-pasted outcome literal onto the
    missing-credentials drop or the real Telegram page would hide genuine
    pages from R1/R2 while every other test still passed. Both must stay
    outcome-NULL (actionable, fail-open)."""
    strat = _full_strat("APEX2573690000060")
    fires = []

    # Missing credentials: get_settings returns no token/chat_id.
    bare_settings = SimpleNamespace(
        ralph_trade_notify="realtime",
        telegram_bot_token="",
        telegram_chat_id="",
    )
    with patch("src.config.get_settings", return_value=bare_settings), \
         patch("src.live.executor.record_fire", side_effect=lambda *a, **kw: fires.append(kw)):
        asyncio.run(executor._notify_reconcile_mismatch(strat, "MES", db_pos=1, nt_pos=0))

    # Real page: credentials present, transport succeeds.
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = AsyncMock()
    fake_client.__aexit__.return_value = None
    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live.executor.record_fire", side_effect=lambda *a, **kw: fires.append(kw)):
        asyncio.run(executor._notify_reconcile_mismatch(strat, "MES", db_pos=1, nt_pos=0))

    assert len(fires) == 2
    assert fires[0]["delivery_action"] == "drop"
    assert "outcome" not in fires[0]
    assert fires[1]["delivery_action"] == "immediate"
    assert fires[1]["delivered"] is True
    assert "outcome" not in fires[1]


def test_notify_follower_divergence_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Defensive: SimRalph row shouldn't have followers, but if one leaks, suppress."""
    strat = _full_strat("SimRalph-7")
    recorded = []
    executor._record_rejection_event = lambda **kw: recorded.append(kw)

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client:
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_follower_divergence(
                strat, follower_account="FAKE-PA", sim_pos=0, follower_pos=1,
            )
        )

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=follower_divergence" in caplog.text
    mock_client.assert_not_called()
    assert len(recorded) == 1
    assert recorded[0]["action_taken"] == "alert_skipped_forward_test"


def test_notify_auto_flatten_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    strat = _full_strat("SimRalph-9")

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client:
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_auto_flatten(
                strat, follower_account="FAKE-PA", follower_pos=1,
                action="ct_closeposition_sent",
            )
        )

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=auto_flatten" in caplog.text
    mock_client.assert_not_called()


def test_notify_flatten_failure_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Orphan/flatten failure: SimRalph has zero real-money exposure; suppress."""
    strat = _full_strat("SimRalph-4")

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client, \
         patch("src.live._alert_dedup.should_fire", new=AsyncMock(return_value=True)):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(executor._notify_flatten_failure(strat, instrument="MES"))

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=flatten_failure" in caplog.text
    mock_client.assert_not_called()


def test_notify_session_flatten_failure_pages_simralph_safety_case(
    executor: StrategyExecutor,
) -> None:
    """A session close failure is an exposed-position safety page, even on SimRalph."""
    strat = _full_strat("SimRalph-4")
    fake_post = AsyncMock()
    fake_post.return_value = SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"ok": True},
    )
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = fake_post
    fake_client.__aexit__.return_value = None

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.has_fired_once", new=AsyncMock(return_value=False)), \
         patch("src.live._alert_dedup.record_fired_once", new=AsyncMock()), \
         patch("src.live.executor.record_fire", MagicMock()):
        asyncio.run(executor._notify_flatten_failure(
            strat, "MES", force_safety_page=True,
        ))

    fake_post.assert_called_once()


@pytest.mark.parametrize("suppression_field", [
    "orphan_recovery_suppressed", "_session_close_recovery_suppressed",
])
def test_cross_trade_suppressed_recovery_uses_attended_close_page(
    executor: StrategyExecutor, suppression_field: str,
) -> None:
    """Non-session callers must not promise recovery that the CT latch disables."""
    executor.broker = "crosstrade"
    strat = _full_strat("SimRalph-4")
    setattr(strat, suppression_field, True)
    schedule_page = MagicMock()
    executor._schedule_session_close_safety_page = schedule_page

    with patch("src.live.executor._should_alert_for_strategy", return_value=False), \
         patch("src.config.get_settings", side_effect=AssertionError("generic notifier used")), \
         patch("src.live._alert_dedup.has_fired_once", new=AsyncMock(
             side_effect=AssertionError("orphan dedup used"),
         )):
        asyncio.run(executor._notify_flatten_failure(strat, "MES"))

    schedule_page.assert_called_once_with(strat, "MES")


def test_cross_trade_failure_with_recovery_enabled_keeps_recovery_notifier(
    executor: StrategyExecutor,
) -> None:
    """The safety-page override is tied to the durable recovery-suppression latch."""
    executor.broker = "crosstrade"
    strat = _full_strat("SimCT-Apex-1")
    strat.orphan_recovery_suppressed = False
    schedule_page = MagicMock()
    executor._schedule_session_close_safety_page = schedule_page
    success = SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"ok": True},
    )
    fake_post = AsyncMock(return_value=success)
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = fake_post

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.has_fired_once", new=AsyncMock(return_value=False)), \
         patch("src.live._alert_dedup.record_fired_once", new=AsyncMock()), \
         patch("src.live.executor.record_fire", MagicMock()) as audit:
        asyncio.run(executor._notify_flatten_failure(strat, "MES"))

    schedule_page.assert_not_called()
    fake_post.assert_awaited_once()
    assert "auto-recovery loop running" in audit.call_args.kwargs["message"]


@pytest.mark.asyncio
async def test_session_safety_page_retries_failure_without_burning_dedup(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    strat = _full_strat("SimRalph-4")
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = AsyncMock(side_effect=[OSError("network down"), _telegram_response()])
    has_fired_once = AsyncMock(return_value=False)
    record_fired_once = AsyncMock()
    record_fire = MagicMock()
    monkeypatch.setattr("src.config.get_settings", lambda: _settings_with_telegram())
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: fake_client)
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", has_fired_once)
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", record_fired_once)
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)
    monkeypatch.setattr("src.live.executor.asyncio.sleep", AsyncMock())

    await executor._notify_flatten_failure(strat, "MES", force_safety_page=True)
    tasks = tuple(executor._session_close_safety_alert_tasks)
    assert len(tasks) == 1
    await asyncio.gather(*tasks)

    assert fake_client.post.await_count == 2
    assert record_fired_once.await_count == 1
    assert record_fire.call_count == 2
    assert all(call.kwargs["severity"] == "CRITICAL" for call in record_fire.call_args_list)
    assert [call.kwargs["delivered"] for call in record_fire.call_args_list] == [False, True]
    assert all("Automatic recovery and counter-orders are suppressed" in call.kwargs["message"]
               for call in record_fire.call_args_list)


@pytest.mark.asyncio
async def test_session_safety_page_audits_missing_credentials_without_dedup_burn(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    strat = _full_strat("SimRalph-4")
    has_fired_once = AsyncMock(return_value=False)
    record_fired_once = AsyncMock()
    record_fire = MagicMock()
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: SimpleNamespace(telegram_bot_token="", telegram_chat_id=""),
    )
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", has_fired_once)
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", record_fired_once)
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)
    monkeypatch.setattr("src.live.executor.asyncio.sleep", AsyncMock())

    await executor._notify_flatten_failure(strat, "MES", force_safety_page=True)
    await asyncio.gather(*tuple(executor._session_close_safety_alert_tasks))

    assert has_fired_once.await_count == 3
    record_fired_once.assert_not_awaited()
    assert record_fire.call_count == 3
    assert all(call.kwargs["severity"] == "CRITICAL" for call in record_fire.call_args_list)
    assert all(call.kwargs["delivered"] is False for call in record_fire.call_args_list)
    assert all(call.kwargs["delivery_action"] == "drop" for call in record_fire.call_args_list)


@pytest.mark.asyncio
async def test_session_safety_page_sends_when_dedup_database_is_down(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dedup read outage must not prevent the critical operator page."""
    strat = _full_strat("SimRalph-4")
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = AsyncMock(return_value=_telegram_response())
    record_fire = MagicMock()
    monkeypatch.setattr("src.config.get_settings", lambda: _settings_with_telegram())
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: fake_client)
    monkeypatch.setattr(
        "src.live._alert_dedup.has_fired_once", AsyncMock(side_effect=OSError("db down")),
    )
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", AsyncMock())
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)

    assert await executor._deliver_session_close_safety_page(strat, "MES", 1) is True
    fake_client.post.assert_awaited_once()
    assert record_fire.call_args.kwargs["severity"] == "CRITICAL"
    assert record_fire.call_args.kwargs["delivered"] is True


@pytest.mark.asyncio
async def test_session_safety_page_retries_telegram_ok_false(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    strat = _full_strat("SimRalph-4")
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = AsyncMock(side_effect=[
        _telegram_response(ok=False), _telegram_response(),
    ])
    record_fire = MagicMock()
    record_fired_once = AsyncMock()
    monkeypatch.setattr("src.config.get_settings", lambda: _settings_with_telegram())
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: fake_client)
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", AsyncMock(return_value=False))
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", record_fired_once)
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)

    assert await executor._deliver_session_close_safety_page(strat, "MES", 1) is False
    record_fired_once.assert_not_awaited()
    assert await executor._deliver_session_close_safety_page(strat, "MES", 2) is True
    assert [call.kwargs["delivered"] for call in record_fire.call_args_list] == [False, True]
    record_fired_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_safety_page_retries_unexpected_settings_failure_without_logging_secret(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    strat = _full_strat("SimRalph-4")
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = AsyncMock(return_value=_telegram_response())
    record_fire = MagicMock()
    calls = iter([RuntimeError("secret-value-must-not-be-logged"), _settings_with_telegram()])

    def get_settings_with_initial_failure():
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("src.config.get_settings", get_settings_with_initial_failure)
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: fake_client)
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", AsyncMock(return_value=False))
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", AsyncMock())
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)
    monkeypatch.setattr("src.live.executor.asyncio.sleep", AsyncMock())
    caplog.set_level(logging.CRITICAL, logger="src.live.executor")

    assert await executor._deliver_session_close_safety_page(strat, "MES", 1) is False
    assert await executor._deliver_session_close_safety_page(strat, "MES", 2) is True

    fake_client.post.assert_awaited_once()
    assert record_fire.call_count == 2
    assert record_fire.call_args_list[0].kwargs["delivered"] is False
    assert record_fire.call_args_list[1].kwargs["delivered"] is True
    assert "error_type=RuntimeError" in caplog.text
    assert "secret-value-must-not-be-logged" not in caplog.text


@pytest.mark.asyncio
async def test_session_safety_page_escapes_untrusted_html_fields(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    strat = _full_strat("SimRalph-4")
    strat.broker_account_name = "<PA & Ops>"
    executor._strategy_names[strat.strategy_type_id] = "<Strategy & Co>"
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = AsyncMock(return_value=_telegram_response())
    monkeypatch.setattr("src.config.get_settings", lambda: _settings_with_telegram())
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: fake_client)
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", AsyncMock(return_value=False))
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", AsyncMock())
    monkeypatch.setattr("src.live.executor.record_fire", MagicMock())

    assert await executor._deliver_session_close_safety_page(strat, "MES<&", 1) is True
    text = fake_client.post.await_args.kwargs["json"]["text"]
    assert "&lt;PA &amp; Ops&gt;" in text
    assert "&lt;Strategy &amp; Co&gt;" in text
    assert "MES&lt;&amp;" in text


@pytest.mark.asyncio
async def test_other_session_safety_pages_escape_html_fields(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    strat = _full_strat("SimRalph-4")
    strat.broker_account_name = "<PA & Ops>"
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post = AsyncMock(return_value=_telegram_response())
    monkeypatch.setattr("src.config.get_settings", lambda: _settings_with_telegram())
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: fake_client)
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", AsyncMock(return_value=False))
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", AsyncMock())
    monkeypatch.setattr("src.live.executor.record_fire", MagicMock())

    assert await executor._notify_flatten_cross_close_blocked(
        strat, "MES<&", "session_close",
    ) is True
    cross_close_text = fake_client.post.await_args.kwargs["json"]["text"]
    assert "&lt;PA &amp; Ops&gt;" in cross_close_text
    assert "MES&lt;&amp;" in cross_close_text

    deadline_messages: list[str] = []
    executor._send_telegram = AsyncMock(side_effect=lambda msg: deadline_messages.append(msg) or True)
    await executor._notify_flatten_deadline_missed(strat, "MES<&", "bad <reason & detail>")
    assert "&lt;PA &amp; Ops&gt;" in deadline_messages[0]
    assert "MES&lt;&amp;" in deadline_messages[0]
    assert "bad &lt;reason &amp; detail&gt;" in deadline_messages[0]


def test_notify_flatten_failure_fires_on_copy_trade(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Sanity check the inverse: copy-trade orphan still fires the alert."""
    strat = _full_strat("SimCT-Bulenox-2")

    fake_post = AsyncMock()
    fake_post.return_value = SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"ok": True},
    )
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = fake_post
    fake_client.__aexit__.return_value = None

    # #1871: patch the functions this path actually imports — has_fired_once /
    # record_fired_once, NOT should_fire (should_fire is not used here; the
    # unpatched has_fired_once escaped to a real Postgres connect and tripped
    # the #1335 connection guard in any sandbox without a *_test database).
    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.has_fired_once", new=AsyncMock(return_value=False)), \
         patch("src.live._alert_dedup.record_fired_once", new=AsyncMock()) as mock_record:
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(executor._notify_flatten_failure(strat, instrument="MES"))

    assert "telegram_suppressed_forward_test" not in caplog.text
    fake_post.assert_called_once()
    mock_record.assert_awaited_once()  # dedup-per-SENT: fired-once recorded only after delivery


# ---------------------------------------------------------------------------
# #1871: the two #906/#916 flatten guards (`flatten_cross_close_blocked`,
# `post_session_flatten_stuck`) are strategy-bound _notify_* paths too —
# SimRalph-* suppresses before creds-check AND dedup (#239), and missing
# Telegram creds returns before dedup (#231 M2).
# ---------------------------------------------------------------------------


def test_notify_flatten_cross_close_blocked_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """#1871: a SIM bench seat collision must never page — zero real-money exposure."""
    strat = _full_strat("SimRalph-24")
    mock_should_fire = AsyncMock(return_value=True)

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client, \
         patch("src.live._alert_dedup.should_fire", new=mock_should_fire):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_flatten_cross_close_blocked(
                strat, ct_instrument="SI.v.0", source="reconcile_orphan",
            )
        )

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=flatten_cross_close_blocked" in caplog.text
    mock_client.assert_not_called()
    mock_should_fire.assert_not_awaited()  # #239: never mutate dedup state on a suppressed row


def test_notify_session_cross_close_blocked_pages_simralph_safety_case(
    executor: StrategyExecutor,
) -> None:
    """A session-close collision can leave a seat open; page even for SimRalph."""
    strat = _full_strat("SimRalph-4")
    fake_post = AsyncMock()
    fake_post.return_value = _telegram_response()
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = fake_post
    fake_client.__aexit__.return_value = None

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.has_fired_once", new=AsyncMock(return_value=False)), \
         patch("src.live._alert_dedup.record_fired_once", new=AsyncMock()), \
         patch("src.live.executor.record_fire", MagicMock()):
        delivered = asyncio.run(executor._notify_flatten_cross_close_blocked(
            strat, ct_instrument="MES.v.0", source="session_close",
        ))

    assert delivered is True
    fake_post.assert_called_once()


def test_notify_flatten_cross_close_blocked_fires_on_copy_trade(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Sanity check the inverse: a real-account cross-close risk still pages."""
    strat = _full_strat("SimCT-Bulenox-2")
    mock_should_fire = AsyncMock(return_value=True)

    fake_post = AsyncMock()
    fake_post.return_value = _telegram_response()
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = fake_post
    fake_client.__aexit__.return_value = None

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.should_fire", new=mock_should_fire):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_flatten_cross_close_blocked(
                strat, ct_instrument="MES.v.0", source="post_session",
            )
        )

    assert "telegram_suppressed_forward_test" not in caplog.text
    fake_post.assert_called_once()
    mock_should_fire.assert_awaited_once()  # happy path still goes through dedup


@pytest.mark.asyncio
async def test_non_session_cross_close_reject_is_audited_retryable_and_redacted(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch, caplog,
) -> None:
    """Telegram HTTP 200 with ok=false is failure; release dedup so it can retry."""
    from src.live import _alert_dedup

    secret_url = "https://api.telegram.org/bot123456:TOP_SECRET/sendMessage"
    strat = _full_strat("SimCT-Bulenox-2")
    should_fire = AsyncMock(side_effect=[True, True, True])
    acknowledge = AsyncMock()
    audit = MagicMock()
    post = AsyncMock(side_effect=[
        _telegram_response(ok=False),
        RuntimeError(secret_url),
        _telegram_response(ok=True),
    ])
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    client.post = post
    monkeypatch.setattr("src.config.get_settings", lambda: _settings_with_telegram())
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: client)
    monkeypatch.setattr(_alert_dedup, "should_fire", should_fire)
    monkeypatch.setattr(_alert_dedup, "acknowledge", acknowledge)
    monkeypatch.setattr("src.live.executor.record_fire", audit)

    caplog.set_level(logging.WARNING, logger="src.live.executor")
    assert await executor._notify_flatten_cross_close_blocked(
        strat, "MES.v.0", "post_session",
    ) is False
    assert await executor._notify_flatten_cross_close_blocked(
        strat, "MES.v.0", "post_session",
    ) is False
    assert await executor._notify_flatten_cross_close_blocked(
        strat, "MES.v.0", "post_session",
    ) is True

    assert post.await_count == 3
    assert should_fire.await_count == 3
    assert acknowledge.await_count == 2
    assert [call.kwargs["delivered"] for call in audit.call_args_list] == [False, False, True]
    assert secret_url not in caplog.text
    assert "error_type=RuntimeError" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("first_response", [_telegram_response(503), _telegram_response(ok=False)])
async def test_notify_flatten_cross_close_blocked_releases_dedup_after_delivery_failure(
    executor: StrategyExecutor, first_response: SimpleNamespace,
) -> None:
    """An HTTP error or Telegram rejection leaves the monitor eligible to retry."""
    strat = _full_strat("SimCT-Bulenox-2")
    mock_has_fired_once = AsyncMock(return_value=False)
    mock_record_fired_once = AsyncMock()
    record_fire = MagicMock()
    fake_post = AsyncMock(side_effect=[
        first_response, _telegram_response(),
    ])
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value.post = fake_post
    fake_client.__aexit__.return_value = None

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.has_fired_once", new=mock_has_fired_once), \
         patch("src.live._alert_dedup.record_fired_once", new=mock_record_fired_once), \
         patch("src.live.executor.record_fire", record_fire):
        delivered = await executor._notify_flatten_cross_close_blocked(
            strat, ct_instrument="MES.v.0", source="session_close",
        )

    assert delivered is False
    mock_record_fired_once.assert_not_awaited()
    # A later monitor retry can send because failure did not create a success row.
    key = next(iter(executor._session_safety_page_retry_after))
    executor._session_safety_page_retry_after[key] = 0
    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient", return_value=fake_client), \
         patch("src.live._alert_dedup.has_fired_once", new=mock_has_fired_once), \
         patch("src.live._alert_dedup.record_fired_once", new=mock_record_fired_once), \
         patch("src.live.executor.record_fire", record_fire):
        assert await executor._notify_flatten_cross_close_blocked(
            strat, ct_instrument="MES.v.0", source="session_close",
        ) is True
    assert fake_post.await_count == 2  # session source takes dedicated success-only branch
    assert fake_client.__aenter__.return_value.post.await_count == 2
    mock_record_fired_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_deadline_page_failure_remains_retryable_and_dedup_is_post_success(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.live import _alert_dedup

    strat = _full_strat("SimRalph-4")
    has_fired_once = AsyncMock(return_value=False)
    record_fired_once = AsyncMock()
    record_fire = MagicMock()
    sends = AsyncMock(side_effect=[False, True])
    executor._send_telegram = sends
    monkeypatch.setattr(_alert_dedup, "has_fired_once", has_fired_once)
    monkeypatch.setattr(_alert_dedup, "record_fired_once", record_fired_once)
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)

    assert await executor._notify_flatten_deadline_missed(
        strat, "MES", "position remained open",
    ) is False
    assert record_fired_once.await_count == 0
    assert record_fire.call_args.kwargs["delivered"] is False
    key = next(iter(executor._session_safety_page_retry_after))
    executor._session_safety_page_retry_after[key] = 0
    assert await executor._notify_flatten_deadline_missed(
        strat, "MES", "position remained open",
    ) is True
    assert sends.await_count == 2
    record_fired_once.assert_awaited_once()
    assert record_fire.call_args.kwargs["delivered"] is True


@pytest.mark.asyncio
async def test_entry_identity_and_ledger_failure_pages_have_distinct_subjects_and_titles(
    executor: StrategyExecutor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Distinct safety causes must not consume the generic deadline dedup slot."""
    from src.live import _alert_dedup

    strat = _full_strat("SimCT-Apex-1")
    sends = AsyncMock(return_value=True)
    executor._send_telegram = sends
    has_fired_once = AsyncMock(return_value=False)
    record_fired_once = AsyncMock()
    record_fire = MagicMock()
    monkeypatch.setattr(_alert_dedup, "has_fired_once", has_fired_once)
    monkeypatch.setattr(_alert_dedup, "record_fired_once", record_fired_once)
    monkeypatch.setattr("src.live.executor.record_fire", record_fire)

    assert await executor._notify_flatten_deadline_missed(
        strat, "MES.v.0", "native entry ownership unavailable",
        alert_class="entry_identity_unresolved",
    )
    assert await executor._notify_flatten_deadline_missed(
        strat, "MES.v.0", "verified broker close but ledger write failed",
        alert_class="ledger_booking_failed",
    )
    assert await executor._notify_flatten_deadline_missed(
        strat, "MES.v.0", "flat broker snapshot but prior close claim remains unresolved",
        alert_class="prior_close_unresolved",
    )
    assert await executor._notify_flatten_deadline_missed(
        strat, "MES.v.0", "session close deadline reached",
    )

    messages = [call.args[0] for call in sends.await_args_list]
    assert "entry identity unresolved" in messages[0].lower()
    assert "ledger repair" in messages[1].lower()
    assert "prior close outcome unresolved" in messages[2].lower()
    assert "deadline missed" in messages[3].lower()
    alert_types = [call.args[0] for call in record_fire.call_args_list]
    subjects = [call.args[1] for call in record_fire.call_args_list]
    assert alert_types == [
        "entry_identity_unresolved_safety",
        "verified_close_ledger_booking_failed_safety",
        "prior_close_outcome_unresolved_safety",
        "session_flatten_deadline_safety",
    ]
    assert len(set(subjects)) == 4
    assert record_fired_once.await_count == 4


def test_notify_post_session_flatten_stuck_suppressed_on_simralph(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """#1871: the sibling stuck-flatten pager suppresses SimRalph the same way."""
    strat = _full_strat("SimRalph-4")
    mock_should_fire = AsyncMock(return_value=True)

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("httpx.AsyncClient") as mock_client, \
         patch("src.live._alert_dedup.should_fire", new=mock_should_fire):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_post_session_flatten_stuck(
                strat, ct_instrument="MES.v.0", consecutive_failures=3,
            )
        )

    assert "telegram_suppressed_forward_test" in caplog.text
    assert "alert=post_session_flatten_stuck" in caplog.text
    mock_client.assert_not_called()
    mock_should_fire.assert_not_awaited()


def test_notify_post_session_flatten_stuck_fires_on_copy_trade(
    executor: StrategyExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    """Sanity check the inverse: a real-account stuck flatten still pages."""
    strat = _full_strat("SimCT-Bulenox-2")
    mock_has_fired = AsyncMock(return_value=False)
    mock_record_fired = AsyncMock()
    executor._send_telegram = AsyncMock(return_value=True)

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("src.live._alert_dedup.has_fired_once", new=mock_has_fired), \
         patch("src.live._alert_dedup.record_fired_once", new=mock_record_fired):
        caplog.set_level(logging.DEBUG, logger="src.live.executor")
        asyncio.run(
            executor._notify_post_session_flatten_stuck(
                strat, ct_instrument="MES.v.0", consecutive_failures=3,
            )
        )

    assert "telegram_suppressed_forward_test" not in caplog.text
    executor._send_telegram.assert_awaited_once()
    mock_has_fired.assert_awaited_once()
    mock_record_fired.assert_awaited_once()


def test_post_session_stuck_page_retries_after_delivery_failure(
    executor: StrategyExecutor,
) -> None:
    strat = _full_strat("SimCT-Apex-1")
    has_fired = AsyncMock(return_value=False)
    record_fired = AsyncMock()
    record = MagicMock()
    executor._send_telegram = AsyncMock(return_value=False)

    with patch("src.config.get_settings", return_value=_settings_with_telegram()), \
         patch("src.live._alert_dedup.has_fired_once", new=has_fired), \
         patch("src.live._alert_dedup.record_fired_once", new=record_fired), \
         patch.object(executor_module, "record_fire", new=record):
        for _ in range(2):
            asyncio.run(executor._notify_post_session_flatten_stuck(
                strat, ct_instrument="MES.v.0", consecutive_failures=3,
            ))

    assert executor._send_telegram.await_count == 2
    assert has_fired.await_count == 2
    record_fired.assert_not_awaited()
    assert [call.kwargs["delivered"] for call in record.call_args_list] == [False, False]


def test_suppressed_crosstrade_stuck_page_routes_to_manual_safety_pager(
    executor: StrategyExecutor,
) -> None:
    strat = _full_strat("SimCT-Apex-1")
    strat.orphan_recovery_suppressed = True
    executor._schedule_session_close_safety_page = MagicMock()

    asyncio.run(executor._notify_post_session_flatten_stuck(
        strat, ct_instrument="MES.v.0", consecutive_failures=3,
    ))

    executor._schedule_session_close_safety_page.assert_called_once_with(
        strat, "MES.v.0",
    )


@pytest.mark.parametrize(
    "notify_call",
    [
        lambda ex, strat: ex._notify_flatten_cross_close_blocked(
            strat, ct_instrument="SI.v.0", source="reconcile_orphan",
        ),
        lambda ex, strat: ex._notify_post_session_flatten_stuck(
            strat, ct_instrument="SI.v.0", consecutive_failures=3,
        ),
    ],
    ids=["flatten_cross_close_blocked", "post_session_flatten_stuck"],
)
def test_notify_flatten_guards_no_creds_skips_dedup(
    executor: StrategyExecutor, notify_call: "Callable[[StrategyExecutor, SimpleNamespace], Coroutine[Any, Any, None]]"
) -> None:
    """#231 M2 ordering: missing Telegram creds returns BEFORE dedup, so a
    silent no-op run can never burn the dedup window for #1871's guards."""
    strat = _full_strat("BX-M103090052061")
    mock_has_fired = AsyncMock(return_value=False)

    with patch("src.config.get_settings", return_value=SimpleNamespace(telegram_bot_token=None, telegram_chat_id=None)), \
         patch("src.live._alert_dedup.has_fired_once", new=mock_has_fired):
        asyncio.run(notify_call(executor, strat))

    mock_has_fired.assert_not_awaited()
