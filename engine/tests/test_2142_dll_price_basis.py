#!/usr/bin/env python3
"""#2142: the DLL decides on the IBKR `.v.0` mark; the ledger books NT fills.

2026-10-08 sid 1315 NG: the protective DLL flatten triggered on unrealized -620
(IBKR mark) but booked -10 because the NT sim feed was frozen near entry. #2143
latched the seat; #2142 pins the price-basis rule and makes the under-booking
visible: a protective DLL flatten whose booked loss is materially SMALLER than
the trigger-time loss logs ``dll_flatten_basis_divergence`` and appends an
``alert_fires`` audit row — without delaying or altering the flatten or latch.

Reuses the #2143 harness (real StrategyExecutor methods, no IBKR/Postgres).
"""
from __future__ import annotations

import asyncio
import inspect
import logging

from src.live import executor as ex_mod
from tests.test_2143_dll_latch import (
    _executor,
    _flatten_and_drain,
    _msgs,
    _strategy,
    _today_et,
)


def _ng_strategy(**overrides):
    # NG: tick 0.001, $10,000/pt -> $10/tick. 2 ticks x 1 lot = $20 < 10% of 500.
    base = dict(tick_size=0.001, point_value=10000.0)
    base.update(overrides)
    return _strategy(**base)


def _booking_close(booked_pnl, entry=3.250, exit_=3.249, qty=1):
    def _close(strategy, exit_price, exit_kind, verified):
        strategy.current_position = 0
        strategy.daily_pnl = booked_pnl
        strategy.unrealized_pnl = 0.0
        pos_id = 20000 + strategy.id
        strategy._last_closed_position_id = pos_id
        strategy._last_close_booking = {
            "position_id": pos_id,
            "entry_price": entry,
            "exit_price": exit_,
            "quantity": qty,
            "realized_pnl": booked_pnl,
            "exit_source": "passed",
        }
        return True
    return _close


def _capture_fires(monkeypatch, boom=False):
    fires = []

    def _fake_record_fire(alert_type, subject_id, **kw):
        fires.append((alert_type, subject_id, kw))
        if boom:
            raise RuntimeError("audit exploded")

    monkeypatch.setattr(ex_mod, "record_fire", _fake_record_fire)
    return fires


def _refuses_entry(ex, s):
    return ex._daily_loss_latch_blocks_entry(s, "signal") is True


# ---- (a) the 10-08 replay ----

def test_replay_frozen_feed_underbooking_is_flagged(caplog, monkeypatch):
    s = _ng_strategy()
    ex = _executor([s])
    ex._close_position = _booking_close(-10.0)
    fires = _capture_fires(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _flatten_and_drain(ex)

    msgs = _msgs(caplog, "dll_flatten_basis_divergence: strategy_id=1315")
    assert len(msgs) == 1
    m = msgs[0]
    assert "trigger_unrealized=-620.00" in m
    assert "booked_pnl=-10.00" in m
    assert "delta=610.00" in m
    assert "limit=500.00" in m
    assert "threshold=50.00" in m
    assert "entry=3.25" in m and "exit=3.249" in m

    assert len(fires) == 1
    alert_type, subject, kw = fires[0]
    assert alert_type == "dll_flatten_basis_divergence"
    assert subject == "1315"
    assert kw["severity"] == ex_mod.SEVERITY_WARNING
    assert kw["delivered"] is False
    assert kw.get("outcome") is None  # actionable — must reach #1311/#1312
    assert kw["payload"]["trigger_unrealized"] == -620.0
    assert kw["payload"]["booked_pnl"] == -10.0
    assert kw["payload"]["position_id"] == 21315

    # The flatten, the latch and the entry refusal are unchanged by the check.
    assert ex.flatten_calls == [1315]
    assert ex.db.stamped_positions == [(1315, 21315)]
    assert (1315, _today_et()) in ex.db.latches
    assert _refuses_entry(ex, s)


# ---- (b) booked ~= trigger: no divergence ----

def test_booked_close_to_trigger_is_not_flagged(caplog, monkeypatch):
    s = _ng_strategy()
    ex = _executor([s])
    ex._close_position = _booking_close(-610.0, exit_=3.188)
    fires = _capture_fires(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _flatten_and_drain(ex)
    assert _msgs(caplog, "dll_flatten_basis_divergence") == []
    assert fires == []
    assert (1315, _today_et()) in ex.db.latches
    assert _refuses_entry(ex, s)


def test_booked_loss_larger_than_trigger_is_not_flagged(monkeypatch):
    """Over-booking (slippage past the mark) is not the frozen-feed failure."""
    s = _ng_strategy()
    ex = _executor([s])
    ex._close_position = _booking_close(-900.0)
    fires = _capture_fires(monkeypatch)
    _flatten_and_drain(ex)
    assert fires == []


def test_threshold_uses_two_ticks_when_larger_than_ten_percent(monkeypatch):
    # tick value $100 x 2 ticks x 2 lots = $400 > 10% of 500 ($50).
    s = _ng_strategy(tick_size=0.01, point_value=10000.0)
    ex = _executor([s])
    ex._close_position = _booking_close(-300.0, qty=2)  # delta 320 < 400
    fires = _capture_fires(monkeypatch)
    _flatten_and_drain(ex)
    assert fires == []


def test_missing_booking_is_skipped_quietly(caplog, monkeypatch):
    """The #2143 fake close records no booking -> no divergence, no crash."""
    s = _ng_strategy()
    ex = _executor([s])  # default fake close: no _last_close_booking
    fires = _capture_fires(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _flatten_and_drain(ex)
    assert fires == []
    assert _msgs(caplog, "dll_flatten_basis_divergence") == []
    assert (1315, _today_et()) in ex.db.latches


def test_stale_booking_from_earlier_close_is_not_reused(monkeypatch):
    s = _ng_strategy()
    s._last_close_booking = {
        "position_id": 999, "entry_price": 3.25, "exit_price": 3.249,
        "quantity": 1, "realized_pnl": -10.0, "exit_source": "passed",
    }
    ex = _executor([s])
    fires = _capture_fires(monkeypatch)
    _flatten_and_drain(ex)  # default close sets no new booking
    assert fires == []


# ---- (c) audit failure never touches the flatten or the latch ----

def test_record_fire_raising_does_not_break_flatten_or_latch(caplog, monkeypatch):
    s = _ng_strategy()
    ex = _executor([s])
    ex._close_position = _booking_close(-10.0)
    _capture_fires(monkeypatch, boom=True)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _flatten_and_drain(ex)
    assert _msgs(caplog, "dll_flatten_basis_divergence: strategy_id=1315")
    assert _msgs(caplog, "dll_flatten_basis_divergence_check_failed: strategy_id=1315")
    assert _msgs(caplog, "daily_loss_limit_flatten_error") == []
    assert ex.flatten_calls == [1315]
    assert s.current_position == 0
    assert ex.db.stamped_positions == [(1315, 21315)]
    assert (1315, _today_et()) in ex.db.latches
    assert _refuses_entry(ex, s)


def test_divergence_check_never_awaits():
    """Static: the check is a plain def — it cannot add an await to the flatten."""
    fn = ex_mod.StrategyExecutor._check_dll_flatten_basis_divergence
    assert not inspect.iscoroutinefunction(fn)
    src = inspect.getsource(fn)
    assert "await" not in src
    assert "get_db" not in src and "to_thread" not in src


# ---- the booking is captured in-memory by the real _close_position ----

def test_close_position_records_booking_for_exact_row():
    src = inspect.getsource(ex_mod.StrategyExecutor._close_position)
    assert "strategy._last_close_booking = {" in src
    assert '"position_id": int(pos.id)' in src


def test_flatten_resets_booking_before_close():
    src = inspect.getsource(ex_mod.StrategyExecutor._run_protective_dll_flatten)
    assert "_s._last_close_booking = None" in src
    assert src.index("_s._last_close_booking = None") < src.index("self._close_position(")


def test_unrealized_dll_breached_documents_basis():
    doc = ex_mod._unrealized_dll_breached.__doc__ or ""
    assert "#2142" in doc and ".v.0" in doc


# ---- (d) the alert_fires static guard still holds ----

def test_alert_fires_static_guard_passes():
    from tests.test_alert_fires_audit import test_every_telegram_sender_records_an_alert_fire

    test_every_telegram_sender_records_an_alert_fire("src/live/executor.py")
