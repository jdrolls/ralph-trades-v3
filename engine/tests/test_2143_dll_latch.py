#!/usr/bin/env python3
"""#2143: the daily loss limit latches new entries off for the trading day.

2026-10-08: strategies 1315/1326 were DLL-flattened at 16:18 UTC on IBKR marks
(unrealized -620/-1240) but the close booked -10/-20 at a frozen NT price, so
realized P&L sat under the limit and the stateless gates let both re-enter at
16:19 (-1400/-2800). These tests bind the real StrategyExecutor methods to a
minimal harness (no IBKR/Postgres). The durable store is the append-only
``live_daily_loss_latches`` table, faked here by an in-memory "DB".
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd

from src.live import executor as ex_mod

TODAY = date(2026, 10, 8)
TOMORROW = date(2026, 10, 9)


def _today_et():
    return datetime.now(ex_mod.ET).date()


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


class _LatchDB:
    """In-memory stand-in for live_daily_loss_latches + today's closed positions."""

    def __init__(self):
        self.latches: set[tuple[int, date]] = set()
        self.ledger: list = []
        self.fail_inserts = False
        self.fail_reads = False
        self.insert_gate: threading.Event | None = None  # set => inserts hang until released
        self.stamped: list[int] = []
        self.stamped_positions: list[tuple[int, int]] = []
        self.stamp_delay = 0.0
        self.insert_calls = 0


def _install_db(ex, db: _LatchDB):
    def _insert(rows):
        db.insert_calls += 1
        if db.insert_gate is not None:
            db.insert_gate.wait(5)
        if db.fail_inserts:
            raise RuntimeError("insert failed")
        for sid, day, _src, _det in rows:
            db.latches.add((sid, day))

    def _stamp(stamps):
        if db.stamp_delay:
            time.sleep(db.stamp_delay)
        db.stamped.extend(sid for sid, _pos in stamps)
        db.stamped_positions.extend(stamps)

    def _query(today):
        if db.fail_reads:
            raise RuntimeError("db down")
        table = {sid for sid, d in db.latches if d == today}
        ledger = ex_mod._daily_loss_latched_strategy_ids(db.ledger, {})
        return table, ledger

    ex._insert_daily_loss_latch_rows = _insert
    ex._query_daily_loss_latches = _query
    ex._stamp_dll_close_reasons = _stamp


def _executor(strategies, db: _LatchDB | None = None):
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = strategies
    ex._flatten_pending = set()
    ex.flatten_calls = []
    ex.stamps = []
    ex.db = db or _LatchDB()
    _install_db(ex, ex.db)

    async def _fake_flatten(strategy, instrument, *a, **kw):
        ex.flatten_calls.append(strategy.id)
        return True

    def _fake_close(strategy, exit_price, exit_kind, verified):
        # Frozen NT price: the flatten books a tiny loss, far under the limit.
        strategy.current_position = 0
        strategy.daily_pnl = -10.0
        strategy.unrealized_pnl = 0.0
        strategy._last_closed_position_id = 20000 + strategy.id  # exact closed row
        return True

    ex._flatten_with_verify = _fake_flatten
    ex._close_position = _fake_close
    ex._flatten_booking_price = lambda s, px: (px, None)
    def _no_inline_stamp(*a, **k):
        raise AssertionError("the DLL flatten must not stamp inline")

    ex._stamp_position_close_reason = _no_inline_stamp
    ex.md_feed = SimpleNamespace(get_bars=lambda *a, **k: _fresh_bars(3.26))
    return ex


def _fresh_bars(close):
    """#2151: one COMPLETED 1m bar whose close is < 60s old at call time, so the
    stale-mark entry gate sees a fresh mark whatever the wall clock / market hours."""
    ts = pd.Timestamp(datetime.utcnow()).floor("min") - pd.Timedelta(minutes=1)
    return pd.DataFrame({"Close": [close]}, index=pd.DatetimeIndex([ts]))


async def _drain(ex):
    for _ in range(20):  # flushes may respawn themselves for late-queued work
        tasks = list(getattr(ex, "_daily_loss_latch_tasks", set()))
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


def _hydrate(ex, day):
    if day != _today_et() and "_dll_trade_date" not in ex.__dict__:
        ex._dll_trade_date = lambda: day  # hydration only applies for the current date

    async def _go():
        ok = await ex._hydrate_daily_loss_latches(day)
        await _drain(ex)
        return ok
    return asyncio.run(_go())


def _flatten_and_drain(ex):
    async def _go():
        await ex._run_protective_dll_flatten()
        await _drain(ex)
    asyncio.run(_go())


def _msgs(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


def _row(sid, pnl, reason=None, limit=None):
    return SimpleNamespace(
        live_strategy_id=sid, realized_pnl=pnl, close_reason=reason, daily_loss_limit=limit,
    )


# ---- the 10-08 replay ----

def test_replay_2026_10_08_flatten_then_reentry_is_blocked(caplog):
    s = _strategy()
    ex = _executor([s])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _flatten_and_drain(ex)
    assert ex.flatten_calls == [1315]
    assert ex.db.stamped_positions == [(1315, 21315)]  # exact row, off the urgent path
    assert (1315, _today_et()) in ex.db.latches  # durable row written
    assert s.current_position == 0 and s.daily_pnl == -10.0
    assert _msgs(caplog, "daily_loss_latch_set: strategy_id=1315")
    # The stateless threshold now passes ...
    assert not ex_mod._unrealized_dll_breached(s.daily_pnl, s.unrealized_pnl, s.daily_loss_limit)
    # ... but the latch blocks the 16:19 re-entry at both entry gates.
    assert ex._daily_loss_latch_blocks_entry(s, "signal") is True

    dispatched = []

    def _boom(*a, **k):  # any progress past the gate would reach here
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
    _flatten_and_drain(ex)
    assert ex._daily_loss_latched(a)
    assert not ex._daily_loss_latched(b)


def test_exits_still_run_for_a_latched_seat():
    s = _strategy()
    ex = _executor([s])
    ex._set_daily_loss_latch(s, "can_trade")
    # Latched but still holding a breaching position: the protective flatten
    # (an exit) must still fire.
    _flatten_and_drain(ex)
    assert ex.flatten_calls == [1315]


def test_unknown_gate_never_blocks_exits():
    s = _strategy()
    ex = _executor([s])
    ex._daily_loss_latch_unknown = True
    _flatten_and_drain(ex)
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
    assert "await self._hydrate_daily_loss_latches(last_daily_reset)" in src
    assert "self._daily_loss_latch_maintenance_loop()" in src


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
    # Yesterday's durable row never hydrates today.
    ex.db.latches.add((1315, TODAY))
    ex2 = _executor([s], db=ex.db)
    assert _hydrate(ex2, TOMORROW) is True
    assert not ex2._daily_loss_latched(s, today=TOMORROW)


def test_ledger_derivation():
    limits = {1326: 1000.0, 7: 300.0}
    rows = [
        _row(1315, -10.0, "daily_loss_limit_flatten"),   # protective flatten
        _row(1326, -20.0, "flatten"),                    # generic flatten
        _row(7, -350.0, "bracket"), _row(7, 400.0, "bracket"),  # crossed, then won
        _row(8, -9999.0, "bracket"),                     # no limit configured
        _row(9, -600.0, "bracket", limit=500.0),         # unloaded seat: row limit
    ]
    assert ex_mod._daily_loss_latched_strategy_ids(rows, limits) == {1315, 7, 9}


# ---- restart persistence ----

def test_restart_rehydrates_latch_from_table():
    db = _LatchDB()
    s = _strategy()
    ex = _executor([s], db)
    _flatten_and_drain(ex)
    # Fresh process: ledger shows only a generic -10 "flatten" (stamp lost).
    db.ledger = [_row(1315, -10.0, "flatten", limit=500.0)]
    s2 = _strategy(current_position=0, daily_pnl=-10.0, unrealized_pnl=0.0)
    ex2 = _executor([s2], db)
    assert not ex2._daily_loss_latched(s2)
    assert _hydrate(ex2, _today_et()) is True
    assert ex2._daily_loss_latch_blocks_entry(s2, "signal")


def test_restart_rehydrates_from_ledger_and_backfills_table():
    db = _LatchDB()
    db.ledger = [_row(1315, -10.0, "daily_loss_limit_flatten", limit=500.0)]
    s = _strategy(current_position=0)
    ex = _executor([s], db)

    async def _go():
        assert await ex._hydrate_daily_loss_latches(_today_et()) is True
        await _drain(ex)
    asyncio.run(_go())
    assert ex._daily_loss_latched(s)
    assert (1315, _today_et()) in db.latches


# ---- Sol round-2 regressions ----

def test_sol1_unloaded_seat_latch_survives_hydration_and_reload():
    db = _LatchDB()
    db.latches.add((777, _today_et()))  # seat latched earlier today, now disabled
    loaded = _strategy(1315, current_position=0)
    ex = _executor([loaded], db)
    assert _hydrate(ex, _today_et()) is True
    # Re-enabled later today: _reload_strategies rebuilds LiveStrategy objects.
    reloaded = _strategy(777, current_position=0)
    ex.strategies = [loaded, reloaded]
    assert ex._daily_loss_latched(reloaded)
    assert not ex._daily_loss_latched(loaded)
    # Writes are per-row inserts: nothing was deleted or overwritten.
    assert (777, _today_et()) in db.latches


def test_sol2_protective_insert_during_unknown_gate_does_not_clear_it():
    db = _LatchDB()
    db.fail_reads = True
    a, b = _strategy(1315), _strategy(1400, current_position=0, unrealized_pnl=0.0)
    ex = _executor([a, b], db)
    assert _hydrate(ex, _today_et()) is False
    assert ex._daily_loss_latched(b)  # fleet gate
    _flatten_and_drain(ex)            # protective latch + successful insert for a
    assert (1315, _today_et()) in db.latches
    assert ex._daily_loss_latch_unknown is True
    assert ex._daily_loss_latched(b)  # still blocked: only hydration clears
    # Maintenance retry while reads still fail: gate stays up.
    asyncio.run(ex._daily_loss_latch_maintenance_once())
    assert ex._daily_loss_latched(b)
    # Reads recover: the next maintenance pass hydrates and lifts the gate.
    db.fail_reads = False
    asyncio.run(ex._daily_loss_latch_maintenance_once())
    assert ex._daily_loss_latch_unknown is False
    assert not ex._daily_loss_latched(b)
    assert ex._daily_loss_latched(a)


def test_sol3_crash_after_latch_before_booking_restart_still_latched():
    db = _LatchDB()
    s = _strategy()
    ex = _executor([s], db)

    async def _crash_in_flatten(strategy, instrument, *a, **kw):
        # The latch insert was scheduled before dispatch; let it commit, then
        # the process dies mid-flatten — nothing is booked, no stamp.
        await asyncio.sleep(0.05)
        raise SystemExit("process died")

    ex._flatten_with_verify = _crash_in_flatten
    try:
        asyncio.run(ex._run_protective_dll_flatten())
    except SystemExit:
        pass
    assert ex.db.stamped == []
    assert (1315, _today_et()) in db.latches
    ex2 = _executor([_strategy(current_position=0)], db)
    assert _hydrate(ex2, _today_et()) is True
    assert ex2._daily_loss_latched(ex2.strategies[0])


def test_sol4_hung_insert_does_not_delay_next_seats_flatten():
    db = _LatchDB()
    db.insert_gate = threading.Event()  # every insert hangs until released
    a, b = _strategy(1315), _strategy(1326, unrealized_pnl=-1240.0, daily_loss_limit=1000.0)
    ex = _executor([a, b], db)

    async def _go():
        await asyncio.wait_for(ex._run_protective_dll_flatten(), timeout=2.0)
        flattened = list(ex.flatten_calls)
        db.insert_gate.set()
        await _drain(ex)
        return flattened

    assert asyncio.run(_go()) == [1315, 1326]
    assert {(1315, _today_et()), (1326, _today_et())} <= db.latches


def test_flatten_path_never_awaits_persistence():
    src = inspect.getsource(ex_mod.StrategyExecutor._run_protective_dll_flatten)
    assert "await self._persist_daily_loss_latch" not in src
    assert "fsync" not in src


# ---- failure handling ----

def test_failed_insert_is_retried_by_maintenance():
    db = _LatchDB()
    db.fail_inserts = True
    s = _strategy()
    ex = _executor([s], db)
    _flatten_and_drain(ex)
    assert ex._daily_loss_latched(s)  # in-memory latch still blocks
    assert (1315, _today_et()) in ex._daily_loss_latch_pending
    db.fail_inserts = False
    asyncio.run(ex._daily_loss_latch_maintenance_once())
    assert (1315, _today_et()) in db.latches
    assert ex._daily_loss_latch_pending == {}


def test_latch_set_without_running_loop_is_queued():
    s = _strategy()
    ex = _executor([s])
    ex._set_daily_loss_latch(s, "can_trade")
    assert (1315, _today_et()) in ex._daily_loss_latch_pending
    asyncio.run(ex._daily_loss_latch_maintenance_once())
    assert (1315, _today_et()) in ex.db.latches


def test_latch_read_error_fails_closed():
    s = _strategy()
    ex = _executor([s])

    class _Broken(dict):
        def get(self, *a, **k):
            raise RuntimeError("boom")

    ex._daily_loss_latches = _Broken({1: TODAY})
    assert ex._daily_loss_latched(s, today=TODAY) is True
    # Setting never raises into the trading loop and fails toward blocking.
    ex._set_daily_loss_latch(s, "can_trade", today=TODAY)
    assert ex._daily_loss_latch_unknown is True


def test_maintenance_loop_yields_even_with_stubbed_sleep(monkeypatch):
    ex = _executor([_strategy(current_position=0)])
    ex.running = True

    async def _no_sleep(_s):
        pass

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    async def _go():
        t = asyncio.get_running_loop().create_task(ex._daily_loss_latch_maintenance_loop())
        for _ in range(3):
            await asyncio.wait_for(asyncio.shield(asyncio.ensure_future(_noop())), 1)
        t.cancel()

    async def _noop():
        return None

    asyncio.run(_go())


# ---- Sol round-3 regressions: isolation + bounded transactions ----

def test_sol_r3_blocked_insert_does_not_starve_default_executor():
    db = _LatchDB()
    db.insert_gate = threading.Event()  # the latch insert wedges
    s = _strategy()
    ex = _executor([s], db)

    async def _go():
        await ex._run_protective_dll_flatten()
        await asyncio.sleep(0.05)  # let the wedged insert occupy its thread
        # Unrelated money-path to_thread work still runs promptly.
        starved = False
        try:
            await asyncio.wait_for(asyncio.to_thread(lambda: 42), timeout=1.0)
        except asyncio.TimeoutError:
            starved = True
        # Retries while the attempt is still running are single-flight skips.
        await ex._daily_loss_latch_maintenance_once()
        await ex._daily_loss_latch_maintenance_once()
        calls_while_wedged = db.insert_calls
        db.insert_gate.set()
        await _drain(ex)
        return starved, calls_while_wedged

    starved, calls = asyncio.run(_go())
    assert starved is False
    assert calls == 1
    pool = ex._daily_loss_latch_pool
    assert pool._max_workers == 1
    assert pool._thread_name_prefix == "dll-latch"
    ex._daily_loss_latch_pool.shutdown(wait=False)


def test_sol_r3_slow_stamp_does_not_delay_second_seats_flatten():
    db = _LatchDB()
    db.stamp_delay = 0.15
    a, b = _strategy(1315), _strategy(1326, unrealized_pnl=-1240.0, daily_loss_limit=1000.0)
    ex = _executor([a, b], db)
    flatten_times = []

    async def _flatten(strategy, instrument, *aa, **kw):
        flatten_times.append(time.monotonic())
        ex.flatten_calls.append(strategy.id)
        return True

    ex._flatten_with_verify = _flatten

    async def _go():
        t0 = time.monotonic()
        await ex._run_protective_dll_flatten()
        elapsed = time.monotonic() - t0
        await _drain(ex)
        return elapsed

    elapsed = asyncio.run(_go())
    assert ex.flatten_calls == [1315, 1326]
    assert flatten_times[1] - flatten_times[0] < 0.1
    assert elapsed < 0.1
    assert sorted(db.stamped) == [1315, 1326]  # stamps still land, later


class _RecordingSession:
    def __init__(self):
        self.sql: list[str] = []
        self.params: list = []

    def execute(self, stmt, params=None):
        self.sql.append(str(stmt))
        self.params.append(params)
        return SimpleNamespace(fetchall=lambda: [])


def test_latch_db_ops_run_in_bounded_transactions(monkeypatch):
    calls = []
    session = _RecordingSession()

    @contextmanager
    def _bounded(statement_timeout=None, lock_timeout=None):
        calls.append((statement_timeout, lock_timeout))
        yield session

    def _unbounded(*a, **k):
        raise AssertionError("latch DB work must use get_db_bounded")

    monkeypatch.setattr(ex_mod, "get_db_bounded", _bounded)
    monkeypatch.setattr(ex_mod, "get_db", _unbounded)
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex._insert_daily_loss_latch_rows([(1315, TODAY, "protective_flatten", {}), (1326, TODAY, "can_trade", {})])
    ex._query_daily_loss_latches(TODAY)
    ex._stamp_dll_close_reasons([(1315, 22589)])
    assert calls == [("5s", "2s")] * 3
    inserts = [q for q in session.sql if "INSERT INTO live_daily_loss_latches" in q]
    assert len(inserts) == 1  # one batched statement for both rows
    assert "ON CONFLICT (strategy_id, trade_date) DO NOTHING" in inserts[0]


def test_get_db_bounded_issues_set_local_timeouts(monkeypatch):
    """The bound itself: SET LOCAL (set_config(..., true)) statement + lock timeouts."""
    from src.database import connection as conn

    session = _RecordingSession()

    @contextmanager
    def _fake_get_db():
        yield session

    monkeypatch.setattr(conn, "get_db", _fake_get_db)
    with conn.get_db_bounded(
        statement_timeout=ex_mod.PRE_SEND_STATEMENT_TIMEOUT,
        lock_timeout=ex_mod.PRE_SEND_LOCK_TIMEOUT,
    ):
        pass
    joined = " ".join(session.sql)
    assert "set_config('lock_timeout'" in joined and "set_config('statement_timeout'" in joined
    assert {"lock_timeout": "2s"} in session.params
    assert {"statement_timeout": "5s"} in session.params


def test_no_latch_db_work_on_default_executor():
    src = inspect.getsource(ex_mod.StrategyExecutor)
    start = src.index("# ── #2143: per-strategy")
    end = src.index("async def _run_protective_dll_flatten")
    block = src[start:end]
    assert "asyncio.to_thread(" not in block
    assert "run_in_executor(None" not in block


# ---- Sol round-4 regressions: ET-midnight hydration + reset races ----

def _clocked(ex, day):
    box = {"day": day}
    ex._dll_trade_date = lambda: box["day"]
    return box


def _gated_query(ex, db, gate_day):
    """Query fake that blocks the ``gate_day`` read until released."""
    release = threading.Event()
    started = threading.Event()
    queried = []
    base = ex._query_daily_loss_latches

    def _query(day):
        queried.append(day)
        if day == gate_day:
            started.set()
            release.wait(5)
        return base(day)

    ex._query_daily_loss_latches = _query
    return release, started, queried


def test_sol_r4_hydration_spanning_midnight_never_downgrades_new_latch():
    db = _LatchDB()
    db.latches |= {(1315, TODAY), (1400, TODAY)}  # yesterday's latches
    s1315 = _strategy(1315, current_position=1)
    s1400 = _strategy(1400, current_position=0)
    ex = _executor([s1315, s1400], db)
    clock = _clocked(ex, TODAY)
    ex._daily_loss_latch_unknown = True
    release, started, queried = _gated_query(ex, db, TODAY)

    async def _go():
        t = asyncio.get_running_loop().create_task(ex._hydrate_daily_loss_latches(TODAY))
        while not started.is_set():
            await asyncio.sleep(0.005)
        clock["day"] = TOMORROW                                  # ET midnight passes
        ex._clear_stale_daily_loss_latches(TOMORROW)             # daily reset runs
        ex._set_daily_loss_latch(s1315, "protective_flatten")    # new Oct-9 latch
        release.set()
        ok = await t
        await _drain(ex)
        return ok

    assert asyncio.run(_go()) is True
    assert queried == [TODAY, TOMORROW]                 # stale result discarded, re-hydrated
    assert ex._daily_loss_latches[1315] == TOMORROW     # never downgraded to Oct 8
    assert ex._daily_loss_latch_blocks_entry(s1315, "signal")
    assert not ex._daily_loss_latched(s1400)            # yesterday not resurrected
    assert ex._daily_loss_latch_unknown is False        # cleared only by the Oct-9 read
    assert (1315, TOMORROW) in db.latches


def test_sol_r4_stale_hydration_does_not_clear_unknown_gate():
    db = _LatchDB()
    s = _strategy(1400, current_position=0)
    ex = _executor([s], db)
    clock = _clocked(ex, TODAY)
    ex._daily_loss_latch_unknown = True
    release, started, queried = _gated_query(ex, db, TODAY)
    base = ex._query_daily_loss_latches

    def _query(day):
        if day == TOMORROW:
            raise RuntimeError("db down for the current-day read")
        return base(day)

    ex._query_daily_loss_latches = _query

    async def _go():
        t = asyncio.get_running_loop().create_task(ex._hydrate_daily_loss_latches(TODAY))
        while not started.is_set():
            await asyncio.sleep(0.005)
        clock["day"] = TOMORROW
        release.set()
        return await t

    assert asyncio.run(_go()) is False
    assert queried == [TODAY]                     # Oct-8 result was never applied
    assert ex._daily_loss_latch_unknown is True   # gate still up
    assert ex._daily_loss_latched(s)


def test_sol_r4_reset_racing_inflight_insert_keeps_today_drops_yesterday():
    db = _LatchDB()
    db.insert_gate = threading.Event()
    yesterday_seat, today_seat = _strategy(1315), _strategy(1326)
    ex = _executor([yesterday_seat, today_seat], db)
    clock = _clocked(ex, TODAY)

    async def _go():
        ex._set_daily_loss_latch(yesterday_seat, "protective_flatten")  # Oct 8, insert wedges
        await asyncio.sleep(0.02)
        clock["day"] = TOMORROW
        ex._clear_stale_daily_loss_latches(TOMORROW)                    # reset mid-insert
        ex._set_daily_loss_latch(today_seat, "can_trade")              # Oct 9
        db.insert_gate.set()
        await _drain(ex)
        await ex._daily_loss_latch_maintenance_once()
        await _drain(ex)

    asyncio.run(_go())
    assert not ex._daily_loss_latched(yesterday_seat)        # not resurrected in memory
    assert ex._daily_loss_latched(today_seat)                # today's kept
    assert (1326, TOMORROW) in db.latches                    # today's persisted
    assert ex._daily_loss_latch_pending == {}


def test_rollover_never_drops_a_current_or_newer_latch():
    s = _strategy()
    ex = _executor([s])
    ex._daily_loss_latches = {1315: TOMORROW, 7: TODAY}
    ex._clear_stale_daily_loss_latches(TODAY)
    assert ex._daily_loss_latches == {1315: TOMORROW, 7: TODAY}
    ex._clear_stale_daily_loss_latches(TOMORROW)
    assert ex._daily_loss_latches == {1315: TOMORROW}


# ---- Sol round-5: stamp only the exact row the DLL flatten closed ----

def test_sol_r5_no_exact_position_id_means_no_stamp(caplog):
    """Sol probe: runtime had no matching open ledger row. The broker flatten
    succeeded, but no exact id is known -> nothing is stamped (an Oct-7 row must
    never be rewritten); the latch itself is still set and persisted."""
    s = _strategy()
    ex = _executor([s])

    def _close_without_row(strategy, exit_price, exit_kind, verified):
        strategy.current_position = 0
        return True  # closed state, but no ledger row identified

    ex._close_position = _close_without_row
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _flatten_and_drain(ex)
    assert ex.db.stamped_positions == []
    assert _msgs(caplog, "dll_close_reason_stamp_skipped: strategy_id=1315")
    assert ex._daily_loss_latched(s)
    assert (1315, _today_et()) in ex.db.latches


def test_failed_close_is_never_stamped():
    s = _strategy()
    ex = _executor([s])
    ex._close_position = lambda *a, **k: False
    _flatten_and_drain(ex)
    assert ex.db.stamped_positions == []
    assert ex._daily_loss_latched(s)


def test_stale_closed_position_id_is_not_reused():
    s = _strategy()
    s._last_closed_position_id = 999  # left over from an earlier close
    ex = _executor([s])

    def _close_without_row(strategy, exit_price, exit_kind, verified):
        strategy.current_position = 0
        return True

    ex._close_position = _close_without_row
    _flatten_and_drain(ex)
    assert ex.db.stamped_positions == []


def test_stamp_sql_targets_exact_row_only(monkeypatch):
    session = _RecordingSession()

    @contextmanager
    def _bounded(statement_timeout=None, lock_timeout=None):
        yield session

    monkeypatch.setattr(ex_mod, "get_db_bounded", _bounded)
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex._stamp_dll_close_reasons([(1315, 22589)])
    sql = " ".join(session.sql[0].split())
    assert "WHERE id = :pos_id AND live_strategy_id = :sid" in sql
    assert "opened_at" not in sql and "ORDER BY" not in sql  # no historical fallback
    assert session.params[0] == {
        "reason": "daily_loss_limit_flatten", "pos_id": 22589, "sid": 1315, "generic": "flatten",
    }


def test_close_position_records_exact_closed_row_id():
    src = inspect.getsource(ex_mod.StrategyExecutor._close_position)
    assert "strategy._last_closed_position_id = int(pos.id)" in src
