"""#2181 F4: signal-bar dedup re-arm after a provably-unsent transient refusal.

``execute_signal`` arms ``strategy._last_entry_bar_time`` BEFORE dispatch. A
transient refusal inside ``_send_order_now`` that sent nothing used to consume
the signal bar for good. ``_send_order_now`` now returns a
``_TransientEntryRefusal`` from an explicit allowlist only, and in faithful mode
``execute_signal`` restores the prior mark. Everything else — terminal refusals,
broker rejection, unknown outcome, success, any exception, any refusal after a
webhook went out, a quarantine unwind that did not commit — keeps the mark, and
faithful OFF keeps it for every outcome.
"""
from __future__ import annotations

import inspect
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

import src.live.executor as executor_module
from src.live.executor import StrategyExecutor, _TransientEntryRefusal

PRIOR = pd.Timestamp("2026-10-09 13:20:00")
BAR = pd.Timestamp("2026-10-09 13:29:00")


def _bar():
    return pd.DataFrame(
        {"Open": [100.0], "High": [100.0], "Low": [100.0], "Close": [100.0], "Volume": [1]},
        index=pd.DatetimeIndex([datetime(2026, 10, 9, 13, 30)], name="timestamp"),
    )


def _sent(*_a, **_k):
    return SimpleNamespace(status="Sent", error=None, order_id=0, entry_order_id=0)


def _executor(*, faithful=True, broker="crosstrade"):
    """Real ``execute_signal`` + ``_send_order_now`` with I/O seams faked (test_2134 shape)."""
    ex = object.__new__(StrategyExecutor)
    ex.broker = broker
    ex.risk = SimpleNamespace(backtest_faithful=faithful)
    ex.feature_router = None
    ex.md_feed = MagicMock()
    ex.md_feed.get_bars.return_value = _bar()
    ex._in_cme_maintenance_halt = MagicMock(return_value=False)
    ex._daily_loss_latch_blocks_entry = MagicMock(return_value=False)
    ex._dll_mark_stale_blocks_entry = MagicMock(return_value=False)
    ex._check_firm_news_lockout = MagicMock(return_value=None)
    ex._resolve_crosstrade_order_format = MagicMock(return_value="atomic")
    ex._crosstrade_limit_eligible = MagicMock(return_value=True)
    ex._dispatcher_lease_fresh = MagicMock(return_value=True)
    ex._entry_authorization_required = MagicMock(return_value=True)
    ex._entry_eligibility_snapshot = MagicMock(return_value=(True, 7))

    def quarantine(strategy, *_a):
        strategy.orphan_quarantined_at = datetime(2026, 10, 9, 13, 30, 1)
        return True

    def unwind(strategy, acquired_at, reason):
        strategy.orphan_quarantined_at = None
        return True

    ex._quarantine_unconfirmed_entry = MagicMock(side_effect=quarantine)
    ex._unwind_unconfirmed_entry_quarantine = MagicMock(side_effect=unwind)
    ex._reserve_entry_dispatch = MagicMock(return_value=True)
    ex._execute_crosstrade = AsyncMock(side_effect=_sent)
    ex._execute_tradovate = AsyncMock(side_effect=_sent)
    ex._shadow_execution_ledger = MagicMock(side_effect=RuntimeError("ledger is DB-backed"))
    ex._schedule_candidate_evidence_write = MagicMock()
    ex._record_order = MagicMock(return_value=2181)
    ex._record_rejection_event = MagicMock()
    ex._record_news_suppression = MagicMock()
    ex._clear_orphan_state = MagicMock()
    ex._save_strategy_state = MagicMock()
    ex._notify_trade = AsyncMock()
    ex._notify_rejection_alert = AsyncMock()
    ex._fast_poll_after_send = AsyncMock()
    ex._watch_async_sl_reject = AsyncMock(return_value=None)
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._failure_recovery_until = {}
    ex._daily_rejections = {}
    ex._daily_rejection_date = None
    ex._sl_reject_tasks = set()
    ex._async_sl_reject_watchers = set()
    ex._pending_orders = []
    return ex


def _strategy(**overrides):
    s = SimpleNamespace(
        id=2181,
        live_quantity=1,
        contract_size=1,
        parameters={"tp_ticks": 8, "sl_ticks": 4},
        live_instrument_id="ZF.v.0",
        instrument_id="ZF.v.0",
        broker_account_name="SimRalph-2181",
        tick_size=0.0078125,
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        winner_name="f4-rearm",
        follower_accounts=[],
        follower_firms=[],
        has_real_prop_account=False,
        real_firm=None,
        real_account_status=None,
        real_apex_trail_type=None,
        orphan_quarantined_at=None,
        configuration_fingerprint="fp",
        authorization_revision=7,
        entry_timing_mode="signal_close",
        _last_entry_bar_time=PRIOR,
        daily_pnl=0.0,
        unrealized_pnl=0.0,
        daily_loss_limit=None,
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _signal():
    return {"action": "Buy", "reason": "entry_long", "_bar_time": BAR}


async def _run(ex, strategy, caplog):
    with caplog.at_level(logging.INFO, logger=executor_module.log.name):
        await ex.execute_signal(strategy, _signal())


# ---------------------------------------------------------------------------
# Allowlisted transient refusals re-arm in faithful mode
# ---------------------------------------------------------------------------


def _dll_mark_stale(ex):
    ex._dll_mark_stale_blocks_entry = MagicMock(return_value=True)


def _lease_stale(ex):
    ex._dispatcher_lease_fresh = MagicMock(return_value=False)


def _gate_unpersisted(ex):
    ex._quarantine_unconfirmed_entry = MagicMock(return_value=False)


def _reservation_refused(ex):
    ex._reserve_entry_dispatch = MagicMock(return_value=False)


def _reservation_raised(ex):
    ex._reserve_entry_dispatch = MagicMock(side_effect=RuntimeError("statement timeout"))


def _revision_changed(ex):
    ex._entry_eligibility_snapshot = MagicMock(return_value=(True, 8))


def _revision_changed_at_dispatch(ex):
    ex._entry_eligibility_snapshot = MagicMock(side_effect=[(True, 7), (True, 8)])


TRANSIENT = [
    ("dll_mark_stale", _dll_mark_stale, "crosstrade"),
    ("dispatcher_lease_stale", _lease_stale, "crosstrade"),
    ("quarantine_gate_unpersisted", _gate_unpersisted, "crosstrade"),
    ("reservation_refused", _reservation_refused, "crosstrade"),
    ("reservation_refused", _reservation_raised, "crosstrade"),
    ("authorization_revision_changed", _revision_changed, "crosstrade"),
    ("authorization_revision_changed_at_dispatch", _revision_changed_at_dispatch, "crosstrade"),
    ("authorization_revision_changed", _revision_changed, "tradovate"),
    ("authorization_revision_changed_at_dispatch", _revision_changed_at_dispatch, "tradovate"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,setup,broker", TRANSIENT, ids=[f"{r}-{s.__name__}-{b}" for r, s, b in TRANSIENT])
async def test_transient_refusal_rearms_in_faithful_mode(reason, setup, broker, caplog):
    ex = _executor(broker=broker)
    setup(ex)
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    ex._execute_crosstrade.assert_not_awaited()
    ex._execute_tradovate.assert_not_awaited()
    assert strategy._last_entry_bar_time == PRIOR
    assert strategy.orphan_quarantined_at is None
    assert (
        f"signal_bar_dedup_rearmed: strategy_id=2181 bar_time={BAR} reason={reason}" in caplog.text
    ), caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,setup,broker", TRANSIENT, ids=[f"{r}-{s.__name__}-{b}" for r, s, b in TRANSIENT])
async def test_send_order_now_returns_the_disposition(reason, setup, broker):
    ex = _executor(broker=broker)
    setup(ex)
    out = await ex._send_order_now(_strategy(), {"action": "Buy", "reason": "entry_long"})
    assert out == _TransientEntryRefusal(reason)


@pytest.mark.asyncio
async def test_rearm_restores_none_when_no_prior_mark(caplog):
    ex = _executor()
    _lease_stale(ex)
    strategy = _strategy(_last_entry_bar_time=None)
    await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time is None


# ---------------------------------------------------------------------------
# Faithful OFF: byte-for-byte unchanged (mark kept) even for transient refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,setup,broker", TRANSIENT, ids=[f"{r}-{s.__name__}-{b}" for r, s, b in TRANSIENT])
async def test_faithful_off_keeps_the_mark(reason, setup, broker, caplog):
    ex = _executor(faithful=False, broker=broker)
    setup(ex)
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time == BAR
    assert "signal_bar_dedup_rearmed" not in caplog.text


@pytest.mark.asyncio
async def test_non_bool_faithful_flag_fails_closed(caplog):
    ex = _executor()
    ex.risk = MagicMock()  # truthy attribute, but not `True`
    _lease_stale(ex)
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time == BAR


# ---------------------------------------------------------------------------
# Terminal / unknown / submitted outcomes keep the mark (faithful ON)
# ---------------------------------------------------------------------------


def _latched(ex):
    ex._daily_loss_latch_blocks_entry = MagicMock(return_value=True)


def _halt(ex):
    ex._in_cme_maintenance_halt = MagicMock(return_value=True)


def _news(ex):
    ex._check_firm_news_lockout = MagicMock(return_value="bulenox:NFP")


def _not_eligible(ex):
    ex._entry_eligibility_snapshot = MagicMock(return_value=(False, 7))


def _not_eligible_at_dispatch(ex):
    ex._entry_eligibility_snapshot = MagicMock(side_effect=[(True, 7), (False, 7)])


def _rejected(ex):
    ex._execute_crosstrade = AsyncMock(return_value=SimpleNamespace(
        status="Rejected", error="trades can only be executed by administrators", order_id=0, entry_order_id=0))


def _unknown(ex):
    ex._execute_crosstrade = AsyncMock(return_value=SimpleNamespace(
        status="Unknown", error="webhook_timeout", order_id=0, entry_order_id=0))


def _sent_ok(ex):
    pass


def _unwind_not_applied(ex):
    # Refused reservation, but the quarantine this call claimed was NOT released.
    ex._reserve_entry_dispatch = MagicMock(return_value=False)
    ex._unwind_unconfirmed_entry_quarantine = MagicMock(return_value=False)


TERMINAL = [
    # (name, setup, strategy overrides, webhook expected to have been sent)
    ("daily_loss_latched", _latched, {}, False),
    ("daily_loss_limit_hit", lambda ex: None, {"daily_pnl": -600.0, "daily_loss_limit": 500.0}, False),
    ("cme_halt", _halt, {}, False),
    ("zero_quantity", lambda ex: None, {"live_quantity": 0, "contract_size": 0}, False),
    ("firm_news_lockout", _news, {"follower_firms": ["bulenox"], "follower_accounts": ["BX-1"]}, False),
    ("authorization_gate", _not_eligible, {}, False),
    ("authorization_changed_at_dispatch", _not_eligible_at_dispatch, {}, False),
    ("order_rejected", _rejected, {}, True),
    ("order_outcome_unknown", _unknown, {}, True),
    ("submitted", _sent_ok, {}, True),
    ("unwind_not_applied", _unwind_not_applied, {}, False),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,setup,overrides,sent", TERMINAL, ids=[t[0] for t in TERMINAL])
async def test_terminal_unknown_and_submitted_keep_the_mark(name, setup, overrides, sent, caplog):
    ex = _executor()
    setup(ex)
    strategy = _strategy(**overrides)
    await _run(ex, strategy, caplog)
    assert ex._execute_crosstrade.await_count == (1 if sent else 0)
    assert strategy._last_entry_bar_time == BAR
    assert "signal_bar_dedup_rearmed" not in caplog.text


@pytest.mark.asyncio
async def test_grain_hours_keep_the_mark(monkeypatch, caplog):
    ex = _executor()
    monkeypatch.setattr(executor_module, "grain_can_enter", lambda *a, **k: False)
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time == BAR
    assert "grain_session_entry_suppressed" in caplog.text


@pytest.mark.asyncio
async def test_exception_after_send_started_keeps_the_mark(caplog):
    ex = _executor()
    ex._execute_crosstrade = AsyncMock(side_effect=RuntimeError("connection reset"))
    strategy = _strategy()
    with pytest.raises(RuntimeError):
        await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time == BAR


@pytest.mark.asyncio
async def test_quarantine_claim_exception_keeps_the_mark(caplog):
    ex = _executor()
    ex._quarantine_unconfirmed_entry = MagicMock(side_effect=RuntimeError("db down"))
    strategy = _strategy()
    with pytest.raises(RuntimeError):
        await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time == BAR


@pytest.mark.asyncio
async def test_refusal_after_a_webhook_went_out_keeps_the_mark(monkeypatch, caplog):
    # Attempt 1 sent (transient quote reject) -> attempt 2's reservation fails:
    # a webhook already left in this call, so the refusal is not "provably unsent".
    ex = _executor()
    ex._reserve_entry_dispatch = MagicMock(side_effect=[True, False])
    ex._execute_crosstrade = AsyncMock(return_value=SimpleNamespace(
        status="Rejected", error="Failed to get quote for instrument", order_id=0, entry_order_id=0))
    monkeypatch.setattr(executor_module, "_TRANSIENT_QUOTE_RETRY_DELAY_S", 0)
    monkeypatch.setattr(executor_module, "_is_transient_quote_error", lambda err: "quote" in (err or ""))
    monkeypatch.setattr(executor_module, "_transient_retry_within_age", lambda elapsed: True)
    monkeypatch.setattr(executor_module, "_transient_retry_price_guard_ok", lambda *a: True)
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    assert ex._reserve_entry_dispatch.call_count == 2
    assert ex._execute_crosstrade.await_count == 1
    assert "ct_entry_dispatch_blocked_unreserved" in caplog.text
    assert strategy._last_entry_bar_time == BAR
    assert "signal_bar_dedup_rearmed" not in caplog.text


@pytest.mark.asyncio
async def test_unclassified_return_value_keeps_the_mark(caplog):
    ex = _executor()
    ex._send_order_now = AsyncMock(return_value="refused_transient")  # not the class
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time == BAR


@pytest.mark.asyncio
async def test_mark_moved_during_dispatch_is_not_overwritten(caplog):
    ex = _executor()

    async def _flattened_mid_dispatch(strategy, signal, mode="signal_close"):
        strategy._last_entry_bar_time = None  # a flatten-clear site ran during the await
        return _TransientEntryRefusal("dispatcher_lease_stale")

    ex._send_order_now = _flattened_mid_dispatch
    strategy = _strategy()
    await _run(ex, strategy, caplog)
    assert strategy._last_entry_bar_time is None
    assert "signal_bar_dedup_rearmed" not in caplog.text


@pytest.mark.asyncio
async def test_next_bar_open_path_is_unchanged(caplog):
    ex = _executor()
    ex._register_pending_next_bar_entry = MagicMock()
    ex._send_order_now = AsyncMock(return_value=_TransientEntryRefusal("dispatcher_lease_stale"))
    strategy = _strategy(entry_timing_mode="next_bar_open")
    await _run(ex, strategy, caplog)
    ex._send_order_now.assert_not_awaited()
    ex._register_pending_next_bar_entry.assert_called_once()
    assert strategy._last_entry_bar_time == BAR


def test_allowlist_is_exactly_the_documented_sites():
    src = inspect.getsource(StrategyExecutor._send_order_now)
    reasons = sorted(
        line.split('_TransientEntryRefusal("')[1].split('"')[0]
        for line in src.splitlines()
        if '_TransientEntryRefusal("' in line
    )
    assert reasons == sorted([
        "dll_mark_stale",
        "authorization_revision_changed",
        "dispatcher_lease_stale",
        "quarantine_gate_unpersisted",
        "authorization_revision_changed_at_dispatch",
        "reservation_refused",
        "authorization_revision_changed_at_dispatch",  # fallback-broker twin
    ])
