#!/usr/bin/env python3
"""#2143: the daily loss limit latches new entries off for the trading day.

2026-10-08: strategies 1315/1326 were DLL-flattened at 16:18 UTC on IBKR marks
(unrealized -620/-1240) but the close booked -10/-20 at a frozen NT price, so
realized P&L sat under the limit and the stateless gates let both re-enter at
16:19 (-1400/-2800). These tests bind the real StrategyExecutor methods to a
minimal harness (no IBKR/Postgres).
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd

from src.live import executor as ex_mod

TODAY = date(2026, 10, 8)
TOMORROW = date(2026, 10, 9)


def _strategy(sid=1315, **overrides):
    s = SimpleNamespace(
        id=sid,
        current_position=1,
        daily_pnl=0.0,
        unrealized_pnl=-620.0,
        daily_loss_limit=500.0,
        live_instrument_id="NG NOV26",
        instrument_id="NG",
        broker_account_name="SimRalph-Test",
        orphan_recovery_suppressed=False,
        orphan_quarantined_at=None,
        tradovate_account_id=None,
        contract_id=None,
        _last_entry_bar_time=None,
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _executor(strategies):
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = strategies
    ex._flatten_pending = set()
    ex.flatten_calls = []
    ex.stamps = []

    async def _fake_flatten(strategy, instrument, *a, **kw):
        ex.flatten_calls.append(strategy.id)
        return True

    def _fake_close(strategy, exit_price, exit_kind, verified):
        # Frozen NT price: the flatten books a tiny loss, far under the limit.
        strategy.current_position = 0
        strategy.daily_pnl = -10.0
        strategy.unrealized_pnl = 0.0
        return True

    ex._flatten_with_verify = _fake_flatten
    ex._close_position = _fake_close
    ex._flatten_booking_price = lambda s, px: (px, None)
    def _fake_stamp(s, reason, pos_id=None):
        ex.stamps.append((s.id, reason))
        return ex.stamp_ok

    ex.stamp_ok = True
    ex._stamp_position_close_reason = _fake_stamp
    ex.md_feed = SimpleNamespace(get_bars=lambda *a, **k: pd.DataFrame({"Close": [3.26]}))
    return ex


def _msgs(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


def test_replay_2026_10_08_flatten_then_reentry_is_blocked(caplog):
    s = _strategy()
    ex = _executor([s])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        asyncio.run(ex._run_protective_dll_flatten())
    assert ex.flatten_calls == [1315]
    assert (1315, ex_mod._CLOSE_REASON_DLL_FLATTEN) in ex.stamps
    assert s.current_position == 0 and s.daily_pnl == -10.0
    assert _msgs(caplog, "daily_loss_latch_set: strategy_id=1315")
    # The stateless threshold now passes ...
    assert not ex_mod._unrealized_dll_breached(s.daily_pnl, s.unrealized_pnl, s.daily_loss_limit)
    # ... but the latch blocks the 16:19 re-entry at both entry gates.
    assert ex._daily_loss_latch_blocks_entry(s, "signal") is True

    dispatched = []

    async def _boom(*a, **k):  # any progress past the gate would reach here
        dispatched.append(a)
        raise AssertionError("dispatch must not proceed")

    ex._in_cme_maintenance_halt = _boom
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        asyncio.run(ex._send_order_now(s, {"action": "Buy"}, mode="signal_close"))
        asyncio.run(ex._send_order_now(s, {"action": "Buy"}, mode="next_bar_open"))
    assert dispatched == []
    assert _msgs(caplog, "entry_blocked: strategy_id=1315 reason=daily_loss_latched")


def test_other_strategy_is_not_latched():
    a, b = _strategy(1315), _strategy(1400, unrealized_pnl=-10.0, current_position=0)
    ex = _executor([a, b])
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex._daily_loss_latched(a)
    assert not ex._daily_loss_latched(b)


def test_exits_still_run_for_a_latched_seat():
    s = _strategy()
    ex = _executor([s])
    ex._set_daily_loss_latch(s, "can_trade")
    # Latched but still holding a breaching position: the protective flatten
    # (an exit) must still fire.
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex.flatten_calls == [1315]


def test_exit_paths_do_not_consult_the_latch():
    for name in (
        "_run_protective_dll_flatten", "_close_position", "_flatten_with_verify",
        "_run_heartbeat_time_exit", "_report_failed_flatten",
    ):
        src = inspect.getsource(getattr(ex_mod.StrategyExecutor, name))
        assert "_daily_loss_latched(" not in src, name
        assert "_daily_loss_latch_blocks_entry(" not in src, name


def test_can_trade_dll_branch_sets_latch_in_run_loop():
    src = inspect.getsource(ex_mod.StrategyExecutor.run)
    gate = src.index('self._daily_loss_latch_blocks_entry(strategy, "signal")')
    call = src.index("can_trade, reason = self.risk.can_trade(")
    assert gate < call
    tail = src[call:call + 4000]
    assert 'if reason == "daily_loss_limit":' in tail
    assert 'self._set_daily_loss_latch(strategy, "can_trade")' in tail
    assert "self._hydrate_daily_loss_latches(last_daily_reset)" in src


def test_dispatch_recheck_breach_sets_latch():
    s = _strategy(current_position=0, daily_pnl=-600.0, unrealized_pnl=0.0)
    ex = _executor([s])
    asyncio.run(ex._send_order_now(s, {"action": "Buy"}, mode="signal_close"))
    assert ex._daily_loss_latched(s)


def test_next_day_clears_and_stale_latch_never_blocks():
    s = _strategy()
    ex = _executor([s])
    ex._set_daily_loss_latch(s, "protective_flatten", today=TODAY)
    assert ex._daily_loss_latched(s, today=TODAY)
    # Date-keyed: even before the reset runs, yesterday's latch is inert.
    assert not ex._daily_loss_latched(s, today=TOMORROW)
    ex._clear_stale_daily_loss_latches(TOMORROW)
    assert ex._daily_loss_latches == {}
    assert "self._clear_stale_daily_loss_latches(today)" in inspect.getsource(
        ex_mod.StrategyExecutor._reset_daily_state
    )


def _row(sid, pnl, reason=None):
    return SimpleNamespace(live_strategy_id=sid, realized_pnl=pnl, close_reason=reason)


def test_ledger_derivation():
    limits = {1315: 500.0, 1326: 1000.0, 7: 300.0, 8: None}
    rows = [
        _row(1315, -10.0, "daily_loss_limit_flatten"),   # protective flatten
        _row(1326, -20.0, "flatten"),                    # generic flatten
        _row(7, -350.0, "bracket"), _row(7, 400.0, "bracket"),  # crossed, then won
        _row(8, -9999.0, "bracket"),                     # no limit configured
    ]
    assert ex_mod._daily_loss_latched_strategy_ids(rows, limits) == {1315, 7}


def _fake_db(rows=None, exc=None):
    @contextmanager
    def _get_db():
        if exc is not None:
            raise exc
        yield SimpleNamespace(
            execute=lambda *a, **k: SimpleNamespace(fetchall=lambda: list(rows or []))
        )
    return _get_db


def test_restart_rehydrates_latch_from_ledger(monkeypatch):
    s, other = _strategy(1315, current_position=0), _strategy(99, current_position=0)
    ex = _executor([s, other])  # fresh process: no in-memory latch
    assert not ex._daily_loss_latched(s, today=TODAY)
    monkeypatch.setattr(
        ex_mod, "get_db", _fake_db([_row(1315, -10.0, "daily_loss_limit_flatten")])
    )
    assert ex._hydrate_daily_loss_latches(TODAY) is True
    assert ex._daily_loss_latched(s, today=TODAY)
    assert not ex._daily_loss_latched(other, today=TODAY)


def test_hydration_failure_fails_closed_then_recovers(monkeypatch):
    s = _strategy(current_position=0)
    ex = _executor([s])
    monkeypatch.setattr(ex_mod, "get_db", _fake_db(exc=RuntimeError("db down")))
    assert ex._hydrate_daily_loss_latches(TODAY) is False
    assert ex._daily_loss_latched(s, today=TODAY) is True  # entries blocked
    # Retry is throttled; once due and the ledger is readable, entries reopen.
    monkeypatch.setattr(ex_mod, "get_db", _fake_db([]))
    ex._daily_loss_latch_retry_at = 0.0
    assert ex._daily_loss_latched(s, today=TODAY) is False
    # A failure on a prior day never blocks the next day.
    ex._daily_loss_latch_unknown_day = TODAY
    assert ex._daily_loss_latched(s, today=TOMORROW) is False


def test_latch_read_error_fails_closed():
    s = _strategy()
    ex = _executor([s])
    ex._daily_loss_latches = None  # corrupt state -> `or {}` path is fine
    assert ex._daily_loss_latched(s, today=TODAY) is False

    class _Broken(dict):
        def get(self, *a, **k):
            raise RuntimeError("boom")

    ex._daily_loss_latches = _Broken({1: TODAY})
    assert ex._daily_loss_latched(s, today=TODAY) is True
    # Setting never raises into the trading loop and fails toward blocking.
    ex._set_daily_loss_latch(s, "can_trade", today=TODAY)
    assert ex._daily_loss_latch_unknown_day == TODAY


# ---- primary durable store: engine/state/dll_latches.json (Sol review) ----

def _today_et():
    return datetime.now(ex_mod.ET).date()


def test_sol_stamp_failure_then_restart_still_latched(monkeypatch, tmp_path):
    """Sol HIGH: stamp write fails, flatten books -10 vs 500 DLL, restart."""
    path = tmp_path / "dll_latches.json"
    s = _strategy()
    ex = _executor([s])
    ex._dll_latch_state_path = str(path)
    ex.stamp_ok = False  # transient close_reason write failure
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex._daily_loss_latched(s)
    assert 1315 in ex._dll_stamp_pending  # queued for loop retry
    assert path.exists()

    # Restart: fresh process, ledger shows only a generic -10 "flatten".
    s2 = _strategy(current_position=0, daily_pnl=-10.0, unrealized_pnl=0.0)
    ex2 = _executor([s2])
    ex2._dll_latch_state_path = str(path)
    monkeypatch.setattr(ex_mod, "get_db", _fake_db([_row(1315, -10.0, "flatten")]))
    assert ex2._hydrate_daily_loss_latches(_today_et()) is True
    assert ex2._daily_loss_latched(s2)
    assert ex2._daily_loss_latch_blocks_entry(s2, "signal")


def test_failed_stamp_is_retried_from_the_loop(monkeypatch):
    s = _strategy()
    ex = _executor([s])
    ex.stamp_ok = False
    asyncio.run(ex._run_protective_dll_flatten())
    executed = []

    @contextmanager
    def _db():
        yield SimpleNamespace(execute=lambda q, params: executed.append(params))

    monkeypatch.setattr(ex_mod, "get_db", _db)
    ex._retry_daily_loss_latch_persistence()
    assert executed and executed[0]["reason"] == ex_mod._CLOSE_REASON_DLL_FLATTEN
    assert ex._dll_stamp_pending == {}


def test_state_file_write_failure_is_retried(tmp_path):
    s = _strategy()
    ex = _executor([s])
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    ex._dll_latch_state_path = str(blocker / "dll_latches.json")
    ex._set_daily_loss_latch(s, "can_trade")
    assert ex._daily_loss_latch_dirty is True
    assert ex._daily_loss_latched(s)  # in-memory latch still blocks
    ex._dll_latch_state_path = str(tmp_path / "dll_latches.json")
    ex._retry_daily_loss_latch_persistence()
    assert ex._daily_loss_latch_dirty is False
    assert ex._read_daily_loss_latch_file(_today_et()) == {1315}


def test_corrupt_state_file_fails_closed_then_recovers(monkeypatch, tmp_path):
    path = tmp_path / "dll_latches.json"
    path.write_text("{not json")
    s = _strategy(current_position=0)
    ex = _executor([s])
    ex._dll_latch_state_path = str(path)
    monkeypatch.setattr(ex_mod, "get_db", _fake_db([]))
    assert ex._hydrate_daily_loss_latches(TODAY) is False
    assert ex._daily_loss_latched(s, today=TODAY) is True
    path.write_text('{"version": 1, "latches": {}}')
    ex._daily_loss_latch_retry_at = 0.0
    assert ex._daily_loss_latched(s, today=TODAY) is False


def test_next_day_clear_rewrites_state_file(monkeypatch, tmp_path):
    path = tmp_path / "dll_latches.json"
    s = _strategy(current_position=0)
    ex = _executor([s])
    ex._dll_latch_state_path = str(path)
    ex._set_daily_loss_latch(s, "can_trade", today=TODAY, persist=False)
    ex._persist_daily_loss_latches(TODAY)
    assert ex._read_daily_loss_latch_file(TODAY) == {1315}
    ex._clear_stale_daily_loss_latches(TOMORROW)
    assert ex._read_daily_loss_latch_file(TODAY) == set()
    # Even an un-rewritten file never latches the next day.
    path.write_text('{"version": 1, "latches": {"1315": "2026-10-08"}}')
    ex2 = _executor([s])
    ex2._dll_latch_state_path = str(path)
    monkeypatch.setattr(ex_mod, "get_db", _fake_db([]))
    assert ex2._hydrate_daily_loss_latches(TOMORROW) is True
    assert not ex2._daily_loss_latched(s, today=TOMORROW)


def test_protective_flatten_defers_file_write_until_after_flatten(tmp_path):
    order = []
    s = _strategy()
    ex = _executor([s])
    ex._dll_latch_state_path = str(tmp_path / "dll_latches.json")
    real_persist = ex._persist_daily_loss_latches

    async def _flatten(strategy, instrument, *a, **k):
        order.append("flatten")
        return True

    def _persist(*a, **k):
        order.append("persist")
        return real_persist(*a, **k)

    ex._flatten_with_verify = _flatten
    ex._persist_daily_loss_latches = _persist
    asyncio.run(ex._run_protective_dll_flatten())
    assert order == ["flatten", "persist"]
