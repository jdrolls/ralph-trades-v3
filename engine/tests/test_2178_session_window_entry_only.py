"""#2178: in faithful mode a seat's session window is ENTRY-ONLY.

The selection backtest's only forced exit is the 16:59 ET daily close (holiday early
closes applied). Live must hold a windowed seat's open position past ``session_end``
and flatten it at 16:59 ET (or the product early close), exactly like the backtest.
Non-faithful mode keeps flattening at ``session_end``.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import src.live.executor as ex_mod
import src.live.session as sess_mod
from src.live.session import (
    DailyCloseExitSession,
    exit_session_for,
    get_session_config,
    held_across_daily_close,
)

ET = ZoneInfo("America/New_York")
# 2026-10-08 is a Thursday, 2026-10-09 a Friday, 2026-11-27 (day after Thanksgiving)
# an early-close day.
THU = datetime(2026, 10, 8, tzinfo=ET).date()
FRI = datetime(2026, 10, 9, tzinfo=ET).date()


def _et(d, hh, mm, ss=30):
    return datetime.combine(d, time(hh, mm, ss), tzinfo=ET)


def _clock(monkeypatch, now: datetime):
    real = datetime

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, real)

    class Clock(real, metaclass=_Meta):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.astimezone(ET).replace(tzinfo=None)

    monkeypatch.setattr(sess_mod, "datetime", Clock)
    monkeypatch.setattr(ex_mod, "datetime", Clock)


def _executor(faithful: bool, *, opened_at=None, early_close=None):
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex.risk = SimpleNamespace(backtest_faithful=faithful)
    ex._flatten_pending = set()
    ex._session_product_early_close = lambda strategy, now: early_close

    def _no_loop_db_read(strategy):  # #2178 Sol r1: the sweep must never read the DB
        raise AssertionError("synchronous ledger read on the event loop")

    ex._session_position_opened_at = _no_loop_db_read
    if opened_at is not None:
        # Durable open-row snapshot, as _update_position_prices records it.
        ex._daily_close_ledger = {7: (101, opened_at, 1)}
    return ex


def _seat(start=time(9, 30), end=time(16, 0), position=1, firms=(), has_prop=None,
          follower_firms=None):
    session = get_session_config(start, end, "Mon,Tue,Wed,Thu,Fri", instrument="NQ.v.0")
    return SimpleNamespace(
        id=7, session=session, current_position=position, last_signal_time=None,
        instrument_id="NQ.v.0", live_instrument_id="NQ.v.0",
        prop_firms=list(firms),
        has_real_prop_account=bool(firms) if has_prop is None else has_prop,
        follower_firms=list(firms if follower_firms is None else follower_firms),
        broker_account_name="SimCT-Test",
    )


def _due(ex, seat, monkeypatch, now):
    _clock(monkeypatch, now)
    ex.strategies = [seat]
    return ex._session_flatten_due(seat)


# --- the pure helpers --------------------------------------------------------


def test_exit_session_is_seat_session_when_not_faithful():
    s = get_session_config(time(9, 30), time(16, 0))
    assert exit_session_for(s, backtest_faithful=False) is s
    assert exit_session_for(None, backtest_faithful=True) is None
    assert isinstance(exit_session_for(s, backtest_faithful=True), DailyCloseExitSession)


@pytest.mark.parametrize("when,active,flatten", [
    (_et(THU, 15, 59), True, False),
    (_et(THU, 16, 0), True, False),
    (_et(THU, 16, 30), True, False),
    (_et(THU, 16, 59), True, True),
    (_et(THU, 17, 30), False, False),          # daily halt
    (_et(THU, 18, 30), True, False),           # Friday's trading day
    (_et(FRI, 16, 59), True, True),            # weekly close
    (_et(FRI, 18, 30), False, False),          # Friday evening: no reopen
    (_et(FRI + timedelta(days=2), 18, 30), True, False),  # Sunday reopen = Monday
    (_et(FRI + timedelta(days=1), 12, 0), False, False),  # Saturday
])
def test_daily_close_exit_session(when, active, flatten):
    x = exit_session_for(get_session_config(time(9, 30), time(16, 0)), backtest_faithful=True)
    assert x.is_active(when) is active
    assert x.should_flatten(when) is flatten


def test_held_across_daily_close():
    x = exit_session_for(get_session_config(time(9, 30), time(16, 0)), backtest_faithful=True)
    assert not held_across_daily_close(_et(THU, 15, 0), _et(THU, 16, 30), x)
    assert not held_across_daily_close(_et(THU, 18, 30), _et(FRI, 10, 0), x)  # same trading day
    assert held_across_daily_close(_et(THU, 15, 0), _et(THU, 18, 30), x)
    assert held_across_daily_close(_et(FRI, 15, 0), _et(FRI + timedelta(days=2), 18, 30), x)
    assert not held_across_daily_close(None, _et(FRI, 10, 0), x)  # never flatten on a guess
    # Non-faithful sessions never use this rule.
    assert not held_across_daily_close(_et(THU, 15, 0), _et(FRI, 10, 0), get_session_config())


# --- executor forced-exit decisions ---------------------------------------


@pytest.mark.parametrize("hh,mm", [(15, 59), (16, 0), (16, 30)])
def test_faithful_windowed_seat_not_flattened_at_window_end(monkeypatch, hh, mm):
    ex, seat = _executor(True), _seat()
    assert not _due(ex, seat, monkeypatch, _et(THU, hh, mm))


def test_faithful_morning_window_holds_past_1130(monkeypatch):
    ex, seat = _executor(True), _seat(time(8, 0), time(11, 30))
    assert not _due(ex, seat, monkeypatch, _et(THU, 11, 29))
    assert _due(ex, seat, monkeypatch, _et(THU, 16, 59))


def test_faithful_flattens_at_1659(monkeypatch):
    ex, seat = _executor(True), _seat()
    assert _due(ex, seat, monkeypatch, _et(THU, 16, 59))


def test_faithful_friday_close_flattens(monkeypatch):
    ex, seat = _executor(True), _seat()
    assert _due(ex, seat, monkeypatch, _et(FRI, 16, 59))


def test_faithful_holiday_early_close_flattens(monkeypatch):
    early = _et(THU, 13, 0, 0)
    ex, seat = _executor(True, early_close=early), _seat()
    assert _due(ex, seat, monkeypatch, _et(THU, 12, 59))
    assert not _due(ex, seat, monkeypatch, _et(THU, 12, 58))


def test_non_faithful_unchanged_flattens_at_window_end(monkeypatch):
    ex, seat = _executor(False), _seat()
    assert _due(ex, seat, monkeypatch, _et(THU, 15, 59))
    ex2, seat2 = _executor(False), _seat(time(8, 0), time(11, 30))
    assert _due(ex2, seat2, monkeypatch, _et(THU, 11, 29))


def test_entries_after_window_end_still_blocked(monkeypatch):
    seat = _seat()
    for when in (_et(THU, 15, 56), _et(THU, 16, 0), _et(THU, 16, 30)):
        assert not seat.session.can_enter(when)
    assert seat.session.can_enter(_et(THU, 15, 0))


def test_post_session_sweep_faithful_holds_then_sweeps(monkeypatch):
    seat = _seat()
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(THU, 16, 30))
    assert not ex._post_session_sweep_due(seat)
    _clock(monkeypatch, _et(THU, 17, 30))          # missed the 16:59 close
    assert ex._post_session_sweep_due(seat)


def test_post_session_sweep_faithful_catches_missed_daily_close(monkeypatch):
    seat = _seat()
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(THU, 18, 30))          # next trading day is active
    assert ex._post_session_sweep_due(seat)


def test_restart_mid_hold_keeps_holding(monkeypatch):
    # A fresh executor (restart) at 16:30 hydrates the durable open time: same
    # trading day, so neither the timed flatten nor the sweep fires.
    seat = _seat()
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(THU, 16, 30))
    ex.strategies = [seat]
    assert not ex._session_flatten_due(seat)
    assert not ex._post_session_sweep_due(seat)
    assert ex._session_flatten_missed_close(seat) is None
    assert ex._periodic_reconcile_session_open()


def test_post_session_sweep_non_faithful_unchanged(monkeypatch):
    seat = _seat()
    ex = _executor(False, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(THU, 16, 30))
    assert ex._post_session_sweep_due(seat)
    ex.strategies = [seat]
    assert not ex._periodic_reconcile_session_open()


def test_flat_or_pending_seat_never_swept(monkeypatch):
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(THU, 17, 30))
    assert not ex._post_session_sweep_due(_seat(position=0))
    seat = _seat()
    ex._flatten_pending.add(seat.id)
    assert not ex._post_session_sweep_due(seat)


# --- per-firm flat-by deadlines (#2178 follow-up) ---------------------------

from src.core.firm_configs import FIRM_FLAT_BY_ET  # noqa: E402
from src.live.session import firm_flatten_at  # noqa: E402


def test_firm_flatten_at_resolution():
    assert firm_flatten_at((), FIRM_FLAT_BY_ET) == time(16, 59)
    assert firm_flatten_at(["Tradeify"], FIRM_FLAT_BY_ET) == time(16, 44)
    assert firm_flatten_at(["goat"], FIRM_FLAT_BY_ET) == time(16, 54)
    assert firm_flatten_at(["bulenox"], FIRM_FLAT_BY_ET) == time(16, 59)
    assert firm_flatten_at(["apex"], FIRM_FLAT_BY_ET) == time(16, 59)
    assert firm_flatten_at(["bulenox", "goat"], FIRM_FLAT_BY_ET) == time(16, 54)
    assert firm_flatten_at(["mffu"], FIRM_FLAT_BY_ET) is None
    assert firm_flatten_at(["apex", "mffu"], FIRM_FLAT_BY_ET) is None
    # Never later than the backtest close, even if a firm allowed it.
    assert firm_flatten_at(["x"], {"x": time(16, 59, 30)}) == time(16, 59)


@pytest.mark.parametrize("firms,before,at", [
    (("tradeify",), (16, 43), (16, 44)),
    (("goat",), (16, 53), (16, 54)),
    (("bulenox",), (16, 58), (16, 59)),
    (("apex",), (16, 58), (16, 59)),
    ((), (16, 58), (16, 59)),                    # sim / bench seat: backtest close
])
def test_faithful_firm_flat_by(monkeypatch, firms, before, at):
    ex, seat = _executor(True), _seat(firms=firms)
    assert not _due(ex, seat, monkeypatch, _et(THU, 15, 59))
    assert not _due(ex, seat, monkeypatch, _et(THU, *before))
    assert _due(ex, seat, monkeypatch, _et(THU, *at))


def test_unknown_firm_keeps_legacy_1559(monkeypatch, caplog):
    ex, seat = _executor(True), _seat(firms=("mffu",))
    assert _due(ex, seat, monkeypatch, _et(THU, 15, 59))
    assert not _due(ex, seat, monkeypatch, _et(THU, 16, 30))
    _clock(monkeypatch, _et(THU, 16, 30))
    assert ex._post_session_sweep_due(seat)          # legacy sweep after session_end
    assert caplog.text.count("faithful_exit_firm_close_unresolved") == 1  # logged once


def test_holiday_early_close_beats_firm_close(monkeypatch):
    early = _et(THU, 13, 0, 0)
    ex, seat = _executor(True, early_close=early), _seat(firms=("tradeify",))
    assert _due(ex, seat, monkeypatch, _et(THU, 12, 59))
    assert not _due(ex, seat, monkeypatch, _et(THU, 12, 58))


def test_goat_seat_swept_after_firm_close(monkeypatch):
    # Missed the 16:54 flatten: the sweep catches it while CME is still open.
    seat = _seat(firms=("goat",))
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(THU, 16, 50))
    assert not ex._post_session_sweep_due(seat)
    _clock(monkeypatch, _et(THU, 16, 56))
    assert ex._post_session_sweep_due(seat)
    assert ex._session_flatten_missed_close(seat) is not None


def test_non_faithful_ignores_firm(monkeypatch):
    ex, seat = _executor(False), _seat(firms=("goat",))
    assert _due(ex, seat, monkeypatch, _et(THU, 15, 59))


# --- Sol round 1: no loop DB I/O, durable identity, audit truncation ------------

import asyncio  # noqa: E402
import time as _time  # noqa: E402


def _row(pid, sid, opened_at, qty=1):
    return SimpleNamespace(id=pid, live_strategy_id=sid, opened_at=opened_at, quantity=qty)


def test_replacement_position_not_swept_before_its_deadline(monkeypatch):
    # Sol probe 1: yesterday's row is closed; a new same-quantity position opens
    # today. The old row must never date the new one.
    seat = _seat()
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(FRI, 10, 0))
    assert ex._post_session_sweep_due(seat)                  # old row: missed close
    ex_mod._invalidate_daily_close_ledger(ex, seat.id)       # _close_position
    assert not ex._post_session_sweep_due(seat)              # unknown until re-read
    ex._record_daily_close_ledger([_row(202, seat.id, _et(FRI, 9, 45))], {})
    assert not ex._post_session_sweep_due(seat)              # new row: same trading day


def test_in_flight_select_cannot_restore_closed_row(monkeypatch):
    seat = _seat()
    ex = _executor(True)
    _clock(monkeypatch, _et(FRI, 10, 0))
    gens_before = dict(ex.__dict__.get("_daily_close_ledger_gen", {}))
    ex_mod._invalidate_daily_close_ledger(ex, seat.id)       # closed during the SELECT
    ex._record_daily_close_ledger([_row(101, seat.id, _et(THU, 15, 0))], gens_before)
    assert not ex._post_session_sweep_due(seat)


def test_quantity_mismatch_or_ambiguous_rows_are_unknown(monkeypatch):
    seat = _seat()
    ex = _executor(True)
    _clock(monkeypatch, _et(FRI, 10, 0))
    ex._record_daily_close_ledger([_row(101, seat.id, _et(THU, 15, 0), qty=2)], {})
    assert not ex._post_session_sweep_due(seat)
    ex._record_daily_close_ledger(
        [_row(101, seat.id, _et(THU, 15, 0)), _row(102, seat.id, _et(THU, 15, 5))], {},
    )
    assert not ex._post_session_sweep_due(seat)


def test_sweep_while_flat_does_nothing_and_clears_snapshot(monkeypatch):
    # Sol probe 2.
    seat = _seat(position=0)
    ex = _executor(True, opened_at=_et(THU, 15, 0))
    _clock(monkeypatch, _et(FRI, 10, 0))
    assert not ex._post_session_sweep_due(seat)
    assert not ex._held_across_daily_close(seat, ex._exit_session(seat), _et(FRI, 10, 0))
    assert seat.id not in ex._daily_close_ledger


def test_slow_ledger_select_does_not_stall_the_event_loop(monkeypatch):
    """A 600 ms DB read runs off-loop; the sweep decision itself does no I/O."""
    seat = _seat()
    ex = _executor(True)
    ex.strategies = []   # pricing pass skips the row; only the ledger snapshot matters
    ex._basis_drift_last_alert = {}
    ex._last_position_mark_bar_ts = {}

    def _slow_select():
        _time.sleep(0.6)
        return [_row(101, seat.id, _et(THU, 15, 0))]

    ex._select_open_positions = _slow_select

    async def _main():
        gaps, last = [], _time.monotonic()
        stop = asyncio.Event()

        async def _heartbeat():
            nonlocal last
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = _time.monotonic()
                gaps.append(now - last)
                last = now

        hb = asyncio.create_task(_heartbeat())
        _clock(monkeypatch, _et(FRI, 10, 0))
        t0 = _time.monotonic()
        for _ in range(200):                          # the per-tick sweep check
            ex._post_session_sweep_due(seat)
        sweep_cost = _time.monotonic() - t0
        await ex._update_position_prices()            # offloaded SELECT
        stop.set()
        await hb
        return max(gaps), sweep_cost

    max_gap, sweep_cost = asyncio.run(_main())
    assert sweep_cost < 0.05
    assert max_gap < 0.2, max_gap
    assert ex._daily_close_ledger[seat.id][0] == 101
    assert ex._post_session_sweep_due(seat)           # now evidenced by the snapshot


@pytest.mark.parametrize("firms,expect_et", [
    (("tradeify",), (16, 44)),
    (("goat",), (16, 54)),
    ((), (16, 59)),
    (("mffu",), (15, 59)),                            # legacy window flatten
])
def test_audit_truncates_at_the_live_flatten_minute(firms, expect_et):
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "audit_live_vs_backtest.py"
    spec = importlib.util.spec_from_file_location("audit_live_vs_backtest_2178", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    x = exit_session_for(
        get_session_config(time(9, 30), time(16, 0)), backtest_faithful=True,
        firms=firms, declared_flat_by_et=FIRM_FLAT_BY_ET,
    )
    end_utc = mod.audit_data_end_utc(THU, x)
    want = datetime.combine(THU, time(*expect_et), tzinfo=ET).astimezone(timezone.utc).replace(tzinfo=None)
    assert end_utc == want


# --- Sol round 2: fail-closed firm resolution, unverified-hold page -----------


def test_firm_flatten_at_fails_closed_for_unresolved_prop_seat():
    assert firm_flatten_at((), FIRM_FLAT_BY_ET, has_prop_account=True) is None
    assert firm_flatten_at([None], FIRM_FLAT_BY_ET, has_prop_account=True) is None
    assert firm_flatten_at(["tradeify", None], FIRM_FLAT_BY_ET, has_prop_account=True) is None
    assert firm_flatten_at(["  "], FIRM_FLAT_BY_ET, has_prop_account=True) is None
    assert firm_flatten_at((), FIRM_FLAT_BY_ET, has_prop_account=False) == time(16, 59)


def test_sol_probe_funded_tradeify_null_account_name_flattens_at_1644(monkeypatch):
    # A funded Tradeify row with NULL account_name: follower_firms (account_name
    # filtered) is empty, but prop_firms (has_real_prop_account predicate) is not.
    ex = _executor(True)
    seat = _seat(firms=("tradeify",), has_prop=True, follower_firms=())
    assert not _due(ex, seat, monkeypatch, _et(THU, 16, 43))
    assert _due(ex, seat, monkeypatch, _et(THU, 16, 44))


@pytest.mark.parametrize("firms", [(), (None,)])
def test_unresolvable_firm_on_prop_seat_keeps_legacy_1559(monkeypatch, firms):
    ex = _executor(True)
    seat = _seat(firms=firms, has_prop=True)
    assert _due(ex, seat, monkeypatch, _et(THU, 15, 59))
    assert not _due(ex, seat, monkeypatch, _et(THU, 16, 30))


def test_load_query_resolves_prop_firms_without_account_name_filter():
    import inspect
    import re

    src = inspect.getsource(ex_mod.StrategyExecutor.load_strategies)
    block = src[src.index("SELECT array_agg(DISTINCT pfa_firm.firm)"):src.index("AS prop_firms")]
    assert "account_name" not in block
    assert re.search(r"pfa_firm\.sim_account_id = sa\.id", block)
    for status in ("'eval'", "'eval_passed'", "'pa_pending'", "'pa_active'", "'funded'", "'payout_received'"):
        assert status in block
    assert "prop_firms=list(" in src


def _run_monitor_once(monkeypatch, ex):
    pages = []

    async def _notify(strategy, instrument, reason, alert_class=None, **_):
        pages.append((strategy.id, alert_class, reason))
        return True

    async def _stop_sleep(_s):
        ex.running = False

    ex._notify_flatten_deadline_missed = _notify
    ex._flatten_session_snapshot = lambda due: asyncio.sleep(0)
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _stop_sleep)
    ex.running = True
    asyncio.run(ex._session_flatten_deadline_monitor())
    return pages


def test_unknown_ledger_after_next_day_restart_pages_once(monkeypatch):
    # Sol r2 probe: restart next day with a timed-out ledger read -> must page.
    seat = _seat()
    ex = _executor(True)                       # no ledger snapshot (SELECT timed out)
    ex.strategies = [seat]
    ex._flatten_pending = set()
    _clock(monkeypatch, _et(FRI, 10, 0))
    clock = [1000.0]
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: clock[0])
    assert _run_monitor_once(monkeypatch, ex) == []                 # inside the grace
    clock[0] += ex_mod._DAILY_CLOSE_UNVERIFIED_PAGE_SECONDS + 1
    pages = _run_monitor_once(monkeypatch, ex)
    assert [(sid, cls) for sid, cls, _ in pages] == [(seat.id, "daily_close_unverified")]
    clock[0] += 120
    assert _run_monitor_once(monkeypatch, ex) == []                 # deduped per close


def test_proven_cross_pages_and_fresh_position_does_not(monkeypatch):
    seat = _seat()
    _clock(monkeypatch, _et(FRI, 10, 0))
    ex = _executor(True, opened_at=_et(THU, 15, 0))                 # crossed Thu 16:59
    ex.strategies = [seat]
    pages = _run_monitor_once(monkeypatch, ex)
    assert [(sid, cls) for sid, cls, _ in pages] == [(seat.id, "daily_close_unverified")]
    ex2 = _executor(True, opened_at=_et(FRI, 9, 45))                # opened today
    ex2.strategies = [seat]
    assert _run_monitor_once(monkeypatch, ex2) == []
