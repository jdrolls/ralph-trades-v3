#!/usr/bin/env python3
"""#2151: a stale IBKR `.v.0` mark must not blind the DLL.

The DLL decides on the IBKR `.v.0` bar close (#2142, GOTCHAS #127). Before
#2151, ``_update_position_prices`` took ``get_bars(limit=1)`` with no age check
(a stalled feed froze unrealized P&L at the last bar) and an empty-bars read
``continue``d, leaving that position contributing 0. Now, while the
instrument's market is open:

  * a completed bar older than ``ralph_dll_mark_max_age_seconds`` (or no bar)
    is flagged ``dll_mark_stale`` (log + non-sent ``alert_fires`` row);
  * empty bars carry the last persisted mark forward instead of 0;
  * the unrealized P&L is the WORSE of the stale IBKR mark and a fresh,
    exact-contract NT quote (only when ``entry_v0_mark > 0`` puts
    ``avg_entry_price`` in the traded-contract frame) — NT never improves it;
  * the seat refuses NEW entries until a fresh bar arrives. Exits never consult
    the gate.

Harness binds real StrategyExecutor methods; no IBKR/Postgres.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from src.live import executor as ex_mod
from tests.test_2143_dll_latch import _executor as _latch_executor
from tests.test_2143_dll_latch import _msgs, _strategy

NOW = datetime(2026, 10, 8, 16, 18, 30)  # naive UTC; NG open (12:18 ET Thursday)
FRESH_TS = NOW - timedelta(seconds=90)    # completed at NOW-30s -> age 30s
STALE_TS = NOW - timedelta(minutes=10)    # completed at NOW-9m -> age 540s


def _bars(ts, close):
    return pd.DataFrame({"Close": [close]}, index=pd.DatetimeIndex([ts]))


def _ng(**kw):
    base = dict(
        tick_size=0.001, point_value=10000.0, unrealized_pnl=0.0,
        session=None, instrument_id="NG",
    )
    base.update(kw)
    return _strategy(**base)


def _pos(pid=1, sid=1315, qty=1, entry=3.300, v0=3.280, contract="NG 11-26", upnl=None,
         cprice=None):
    return SimpleNamespace(
        id=pid, live_strategy_id=sid, quantity=qty, avg_entry_price=entry,
        contract_symbol=contract, entry_v0_mark=v0, opened_at=None,
        current_price=cprice, unrealized_pnl=upnl,
    )


def _nt_row(instrument="NG NOV26", bid=3.240, ask=3.242, age_s=5.0, quote_age_s=None):
    recv = (NOW - timedelta(seconds=age_s)).replace(tzinfo=timezone.utc)
    q_at = (NOW - timedelta(seconds=age_s if quote_age_s is None else quote_age_s))
    q_iso = q_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return SimpleNamespace(
        instrument=instrument, received_at=recv,
        raw_json={"bid": bid, "ask": ask, "bid_utc": q_iso, "ask_utc": q_iso,
                  "provider": "Rithmic"},
    )


class _Feed:
    def __init__(self, df):
        self.df = df
        self.raise_exc = None

    def get_bars(self, instrument_id, limit=500, **_kw):
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.df


def _executor(strategies, positions, df, *, market_open=True, nt_rows=None,
              nt_raise=None, monkeypatch=None):
    ex = _latch_executor(strategies)
    ex.md_feed = _Feed(df)
    ex._select_open_positions = lambda: list(positions)
    ex.persisted = []

    def _persist(marks):
        ex.persisted.extend(marks)
        return [(m[0], m[3]) for m in marks if m[3] is not None]

    ex._batch_update_position_marks = _persist
    ex.effective_writes = []
    ex._persist_dll_effective_marks = lambda writes: ex.effective_writes.extend(writes)
    ex._last_position_mark_bar_ts = {}
    ex._basis_drift_last_alert = {}
    ex._basis_drift_tasks = set()
    ex.market_open = market_open
    ex.market_calls = []

    def _status(now=None, instrument=None):
        ex.market_calls.append((now, instrument))
        if callable(ex.market_open):
            return ex.market_open(now)
        return ex.market_open

    ex._cme_market_open_status = _status
    ex.nt_queries = 0
    ex.nt_rows = nt_rows or []
    ex.nt_raise = nt_raise

    def _query():
        ex.nt_queries += 1
        if ex.nt_raise is not None:
            raise ex.nt_raise
        return list(ex.nt_rows)

    ex._query_nt_dll_marks = _query
    if monkeypatch is not None:
        monkeypatch.setattr(ex_mod, "_dll_mark_now_utc", lambda: NOW)
    return ex


def _capture_fires(monkeypatch):
    fires = []
    monkeypatch.setattr(
        ex_mod, "record_fire",
        lambda alert_type, subject_id, **kw: fires.append((alert_type, subject_id, kw)),
    )
    return fires


def _tick(ex):
    asyncio.run(ex._update_position_prices())


def _tick_with_nt(ex):
    """First tick submits the bounded NT read; the second consumes it."""
    _tick(ex)
    fut = ex.__dict__.get("_dll_nt_mark_future")
    if fut is not None:
        try:
            fut.result(timeout=5)
        except Exception:  # noqa: BLE001 — the tick harvests and logs it
            pass
    _tick(ex)


# ---- fresh mark: unchanged behaviour ----

def test_fresh_bar_is_not_stale_and_pnl_unchanged(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(FRESH_TS, 3.250), monkeypatch=monkeypatch)
    fires = _capture_fires(monkeypatch)
    with caplog.at_level(logging.INFO, logger=ex_mod.log.name):
        _tick(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)  # (3.250-3.280)*1e4, #461 frame
    assert fires == []
    assert _msgs(caplog, "dll_mark_stale") == []
    assert ex.nt_queries == 0
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is False
    assert ex.market_calls == []  # healthy path never consults the calendar


# ---- stale during open market ----

def test_stale_bar_open_market_flags_and_blocks_entry_not_exit(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos(v0=None)], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)
    fires = _capture_fires(monkeypatch)
    with caplog.at_level(logging.INFO, logger=ex_mod.log.name):
        _tick(ex)
        _tick(ex)  # throttled: a second tick does not re-fire
    # IBKR stale mark is kept (no NT eligibility: entry_v0_mark is NULL).
    assert math.isclose(s.unrealized_pnl, -500.0)  # (3.250-3.300)*1e4 fallback frame
    stale = [f for f in fires if f[0] == "dll_mark_stale"]
    assert len(stale) == 1
    _, subject, kw = stale[0]
    assert subject == "1315"
    assert kw["severity"] == ex_mod.SEVERITY_WARNING
    assert kw["delivery_action"] == ex_mod.ACTION_DROP
    assert kw["delivered"] is False
    assert kw.get("outcome") is None  # actionable for #1311/#1312
    assert kw["payload"]["position_id"] == 1
    assert kw["payload"]["bar_age_seconds"] == pytest.approx(540.0)
    assert len(_msgs(caplog, "dll_mark_stale: strategy_id=1315")) == 1
    assert ex.nt_queries == 0

    # Entry blocked at both gates.
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        assert ex._dll_mark_stale_blocks_entry(s, "signal") is True
    assert _msgs(caplog, "entry_blocked: strategy_id=1315 reason=dll_mark_stale source=signal")

    dispatched = []

    def _boom(*a, **k):
        dispatched.append(a)
        raise AssertionError("dispatch must not proceed")

    ex._in_cme_maintenance_halt = _boom
    s.unrealized_pnl = 0.0  # isolate the staleness gate from the DLL threshold
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        asyncio.run(ex._send_order_now(s, {"action": "Buy"}, mode="next_bar_open"))
    assert dispatched == []
    assert _msgs(
        caplog, "entry_blocked: strategy_id=1315 reason=dll_mark_stale source=dispatch:next_bar_open",
    )

    # Fresh bar: the same dispatch gets past the gate (reaches the halt seam).
    ex.md_feed.df = _bars(FRESH_TS, 3.250)
    s.has_real_prop_account = False  # not an Apex intraday eval
    s.follower_accounts = []
    with pytest.raises(AssertionError, match="dispatch must not proceed"):
        asyncio.run(ex._send_order_now(s, {"action": "Buy"}, mode="next_bar_open"))
    assert len(dispatched) == 1
    ex.md_feed.df = _bars(STALE_TS, 3.250)

    # Exit not blocked: the protective flatten never consults the gate.
    def _gate_boom(*a, **k):
        raise AssertionError("exit path consulted the entry gate")

    ex._dll_mark_stale_blocks_entry = _gate_boom
    s.unrealized_pnl = -620.0
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex.flatten_calls == [1315]


def test_stale_gate_blocks_only_dll_seats_and_respects_flag(monkeypatch):
    s = _ng(daily_loss_limit=None)
    ex = _executor([s], [], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is False
    s.daily_loss_limit = 500.0
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is True
    from src.config import get_settings
    monkeypatch.setattr(
        get_settings(), "ralph_dll_mark_stale_entry_block_enabled", False, raising=False,
    )
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is False


# ---- closed market ----

def test_stale_during_closed_market_not_flagged(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250), market_open=False,
                   nt_rows=[_nt_row(bid=3.0)], monkeypatch=monkeypatch)
    fires = _capture_fires(monkeypatch)
    with caplog.at_level(logging.INFO, logger=ex_mod.log.name):
        _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)
    assert fires == []
    assert ex.nt_queries == 0
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is False


def test_recent_reopen_grace_not_flagged(monkeypatch):
    """Open now but closed max_age ago (just after the 18:00 reopen): the
    pre-halt bar is old by construction, not stale."""
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)
    ex.market_open = lambda now: now >= NOW.replace(tzinfo=timezone.utc) - timedelta(seconds=60)
    fires = _capture_fires(monkeypatch)
    _tick(ex)
    assert fires == []
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is False


def test_unknown_calendar_status_treated_as_open(monkeypatch):
    s = _ng()
    ex = _executor([s], [], _bars(STALE_TS, 3.250), market_open=None, monkeypatch=monkeypatch)
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is True


# ---- empty bars ----

def test_empty_bars_carry_forward_last_mark_not_zero(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos(upnl=-250.0)], pd.DataFrame(), monkeypatch=monkeypatch)
    fires = _capture_fires(monkeypatch)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -250.0)
    assert [f[0] for f in fires] == ["dll_mark_stale"]
    assert fires[0][2]["payload"]["bar_age_seconds"] is None
    assert ex.persisted == []  # nothing new to persist
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is True


def test_empty_bars_closed_market_still_carries_forward(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos(upnl=-250.0)], pd.DataFrame(), market_open=False,
                   monkeypatch=monkeypatch)
    fires = _capture_fires(monkeypatch)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -250.0)
    assert fires == []


# ---- worse-of NT ----

def test_worse_of_uses_nt_when_worse_and_flatten_fires(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _tick_with_nt(ex)
    # IBKR (#461 frame) = -300; NT long exits at the bid: (3.240-3.300)*1e4 = -600.
    assert math.isclose(s.unrealized_pnl, -600.0)
    assert _msgs(caplog, "dll_mark_nt_worse: strategy_id=1315")
    # The NT-worse mark breaches the 500 DLL -> the protective flatten fires.
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex.flatten_calls == [1315]


def test_worse_of_short_uses_ask(monkeypatch):
    s = _ng(current_position=-1)
    pos = _pos(qty=-1, entry=3.200, v0=3.180)
    ex = _executor([s], [pos], _bars(STALE_TS, 3.190),
                   nt_rows=[_nt_row(bid=3.228, ask=3.230)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    # IBKR = (3.190-3.180)*-1*1e4 = -100; NT = (3.230-3.200)*-1*1e4 = -300.
    assert math.isclose(s.unrealized_pnl, -300.0)


def test_nt_never_improves_pnl(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.290)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)  # NT -100 would be better: ignored


@pytest.mark.parametrize("v0", [None, 0, 0.0])
def test_nt_ignored_without_entry_v0_mark(monkeypatch, v0):
    s = _ng()
    ex = _executor([s], [_pos(v0=v0)], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.0)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -500.0)  # fallback frame, IBKR only
    assert ex.nt_queries == 0  # no eligible position -> no DB read


def test_nt_ignored_on_contract_mismatch(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(instrument="NG DEC26", bid=3.0)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)


@pytest.mark.parametrize("age_s,quote_age_s", [(600.0, None), (5.0, 600.0)])
def test_nt_ignored_when_stale(monkeypatch, age_s, quote_age_s):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.0, age_s=age_s, quote_age_s=quote_age_s)],
                   monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)


def test_nt_ignored_on_nonpositive_quote(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=0.0)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)


def test_nt_read_failure_keeps_ibkr_and_does_not_raise(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_raise=RuntimeError("statement timeout"), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)
    assert _msgs(caplog, "dll_mark_nt_read_failed")


def test_nt_read_is_off_loop_and_never_awaited(monkeypatch):
    """The tick never waits on the NT read: a wedged query leaves the tick
    finishing immediately on the stale IBKR mark, and stays single-flight."""
    import threading

    gate = threading.Event()
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)

    def _wedged():
        ex.nt_queries += 1
        gate.wait(5)
        return []

    ex._query_nt_dll_marks = _wedged
    try:
        for _ in range(3):
            _tick(ex)
        assert math.isclose(s.unrealized_pnl, -300.0)
        assert ex.nt_queries == 1
    finally:
        gate.set()
        ex._dll_nt_mark_future.result(timeout=5)


# ---- recovery ----

def test_recovery_clears_block_and_logs_fresh(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)
    fires = _capture_fires(monkeypatch)
    _tick(ex)
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is True
    ex.md_feed.df = _bars(FRESH_TS, 3.260)
    with caplog.at_level(logging.INFO, logger=ex_mod.log.name):
        _tick(ex)
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is False
    assert math.isclose(s.unrealized_pnl, -200.0)
    assert _msgs(caplog, "dll_mark_fresh: strategy_id=1315")
    fresh = [f for f in fires if f[0] == "dll_mark_fresh"]
    assert len(fresh) == 1
    assert fresh[0][2]["severity"] == ex_mod.SEVERITY_INFO
    assert fresh[0][2]["outcome"] == ex_mod.OUTCOME_LIFECYCLE_RESOLVED


# ---- fail-closed gate ----

def test_entry_gate_exception_fails_closed(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [], _bars(FRESH_TS, 3.250), monkeypatch=monkeypatch)
    ex.md_feed.raise_exc = RuntimeError("feed exploded")
    with caplog.at_level(logging.ERROR, logger=ex_mod.log.name):
        assert ex._dll_mark_stale_blocks_entry(s, "signal") is True
    assert _msgs(caplog, "dll_mark_stale_check_failed")


def test_staleness_failure_in_price_loop_never_raises(monkeypatch, caplog):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)

    def _status_boom(now=None, instrument=None):
        raise RuntimeError("calendar exploded")

    ex._cme_market_open_status = _status_boom
    _capture_fires(monkeypatch)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -300.0)


# ---- settings ----

@pytest.mark.parametrize("raw", ["0", "-5", "nan", "inf", "garbage", True])
def test_max_age_setting_fails_safe(monkeypatch, raw):
    from src.config import Settings

    monkeypatch.setenv("RALPH_DLL_MARK_MAX_AGE_SECONDS", str(raw))
    assert Settings().ralph_dll_mark_max_age_seconds == 300.0


def test_max_age_setting_defaults():
    from src.config import Settings

    st = Settings()
    assert st.ralph_dll_mark_max_age_seconds == 300.0
    assert st.ralph_dll_mark_stale_entry_block_enabled is True


# ---- static wiring ----

def test_gate_wired_at_every_latch_entry_site_and_no_exit_path():
    src = inspect.getsource(ex_mod.StrategyExecutor)
    latch_sites = src.count("self._daily_loss_latch_blocks_entry(")
    stale_sites = src.count("self._dll_mark_stale_blocks_entry(")
    assert latch_sites >= 2
    assert stale_sites == latch_sites
    for exit_fn in (
        ex_mod.StrategyExecutor._run_protective_dll_flatten,
        ex_mod.StrategyExecutor._flatten_with_verify,
        ex_mod.StrategyExecutor._close_position,
        ex_mod.StrategyExecutor._update_position_prices,
    ):
        assert "_dll_mark_stale_blocks_entry" not in inspect.getsource(exit_fn)


# ---- effective-mark ratchet (Sol review round 1) ----

def _expire_nt(ex):
    ex.nt_rows = []
    ex._dll_nt_mark_rows = []  # cached rows gone too: the NT quote has expired
    ex._dll_nt_mark_submitted_at = None


def test_ratchet_nt_worse_then_expiry_with_empty_bars_stays_worse(monkeypatch):
    """Sol probe: NT-worse -600, then IBKR bars go empty (persisted IBKR-only
    mark -300) and the NT quote expires — must NOT improve to -300."""
    s = _ng()
    pos = _pos()
    ex = _executor([s], [pos], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)
    pos.unrealized_pnl = -300.0  # persisted mark stays the IBKR close
    ex.md_feed.df = pd.DataFrame()
    _expire_nt(ex)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)
    assert ex._dll_mark_stale_blocks_entry(s, "signal") is True


def test_ratchet_nt_worse_then_expiry_with_stale_bar_stays_worse(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)
    _expire_nt(ex)
    _tick_with_nt(ex)  # same frozen IBKR bar recomputes -300; NT gone
    assert math.isclose(s.unrealized_pnl, -600.0)


def test_ratchet_held_when_market_closes_without_fresh_bar(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    _expire_nt(ex)
    ex.market_open = False  # a closure is not fresh price evidence
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)


def test_ratchet_fresh_bar_recovers_to_ibkr_value(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)
    ex.md_feed.df = _bars(FRESH_TS, 3.270)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -100.0)  # (3.270-3.280)*1e4
    assert 1 not in ex.__dict__.get("_dll_mark_effective", {})
    # A later stale episode starts from the fresh value, not the old ratchet.
    ex.md_feed.df = _bars(STALE_TS, 3.270)
    _expire_nt(ex)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -100.0)


def test_ratchet_can_still_worsen(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    ex.nt_rows = [_nt_row(bid=3.200)]
    ex._dll_nt_mark_submitted_at = None
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -1000.0)


def test_ratchet_cleared_when_position_closes(monkeypatch):
    s = _ng()
    positions = [_pos()]
    ex = _executor([s], positions, _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    ex._select_open_positions = lambda: list(positions)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert 1 in ex._dll_mark_effective
    positions.clear()
    _tick(ex)
    assert ex._dll_mark_effective == {}
    assert s.unrealized_pnl == 0.0


def test_ratchet_not_applied_to_non_dll_seat(monkeypatch):
    s = _ng(daily_loss_limit=None)
    pos = _pos(upnl=-250.0)
    ex = _executor([s], [pos], _bars(STALE_TS, 3.250), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick(ex)
    ex.md_feed.df = pd.DataFrame()
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -250.0)  # plain carry-forward
    assert not ex.__dict__.get("_dll_mark_effective")


# ---- persisted effective mark + restart hydration (Sol review round 2) ----

def test_effective_mark_persisted_only_when_lower(monkeypatch):
    s = _ng()
    pos = _pos(upnl=-300.0, cprice=3.250)  # DB holds the last fresh IBKR mark
    ex = _executor([s], [pos], _bars(STALE_TS, 3.250),
                   nt_rows=[_nt_row(bid=3.240)], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick(ex)  # submits the NT read; no NT mark yet
    assert ex.effective_writes == []  # effective == persisted: no write
    ex._dll_nt_mark_future.result(timeout=5)
    _tick(ex)  # NT-worse -600 applies
    # (pos_id, new, read current_price, read unrealized, close-if-NULL, generation)
    assert ex.effective_writes == [(1, -600.0, 3.250, -300.0, 3.250, 0)]
    pos.unrealized_pnl = -600.0  # the write landed; next SELECT sees it
    _tick(ex)
    _tick(ex)
    assert len(ex.effective_writes) == 1  # no write storm
    assert ex.persisted == []  # the stale IBKR mark is never persisted


def test_restart_empty_bars_expired_nt_keeps_persisted_worse_mark(monkeypatch):
    """Sol probe: effective -450 persisted, restart, bars empty, NT expired."""
    s = _ng(daily_pnl=-100.0)
    ex = _executor([s], [_pos(upnl=-450.0)], pd.DataFrame(), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -450.0)
    assert ex_mod._unrealized_dll_breached(s.daily_pnl, s.unrealized_pnl, s.daily_loss_limit)


def test_restart_stale_bar_expired_nt_keeps_persisted_worse_mark(monkeypatch):
    s = _ng(daily_pnl=-100.0)
    # Persisted EFFECTIVE mark: current_price is the IBKR close (recompute -300)
    # but unrealized_pnl is lower — the self-inconsistency marks it as effective.
    ex = _executor([s], [_pos(upnl=-450.0, cprice=3.250)], _bars(STALE_TS, 3.250),
                   monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    # Stale IBKR computes -300, but the persisted effective mark is -450.
    assert math.isclose(s.unrealized_pnl, -450.0)
    assert ex_mod._unrealized_dll_breached(s.daily_pnl, s.unrealized_pnl, s.daily_loss_limit)
    # Empty dedup map after restart must not let the stale IBKR -300 overwrite it.
    assert ex.persisted == []
    assert ex.effective_writes == []


def test_restart_then_fresh_bar_recovers_and_persists(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos(upnl=-450.0)], _bars(FRESH_TS, 3.270),
                   monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -100.0)
    assert ex.persisted and ex.persisted[0][2] == -100.0


@pytest.mark.parametrize("raw_overrides", [
    {"bid": 3.500, "ask": 3.400},          # crossed
    {"quote_snapshot_ok": False},
    {"quote_snapshot_ok": None},
])
def test_invalid_nt_quote_ignored(monkeypatch, raw_overrides):
    """Sol probe: crossed / snapshot-failed NT quote must not drive a flatten."""
    s = _ng(current_position=-1)
    pos = _pos(qty=-1, entry=3.500, v0=3.480)
    row = _nt_row(bid=3.240, ask=3.242)
    row.raw_json.update(raw_overrides)
    ex = _executor([s], [pos], _bars(STALE_TS, 3.470),
                   nt_rows=[row], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, 100.0)  # (3.470-3.480)*-1*1e4, IBKR only
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex.flatten_calls == []


def test_valid_nt_quote_with_snapshot_ok_true_still_used(monkeypatch):
    s = _ng()
    row = _nt_row(bid=3.240)
    row.raw_json["quote_snapshot_ok"] = True
    ex = _executor([s], [_pos()], _bars(STALE_TS, 3.250),
                   nt_rows=[row], monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick_with_nt(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)


# ---- hydration only from effective marks + race-safe persistence (round 3) ----

def test_old_normal_mark_not_seeded_no_false_flatten(monkeypatch):
    """Sol probe: an old CONSISTENT normal mark (-600 at 3.220) must not override
    the current stale IBKR -100 / fresh exact-contract NT -100."""
    s = _ng(daily_pnl=0.0)
    ex = _executor([s], [_pos(upnl=-600.0, cprice=3.220)], _bars(STALE_TS, 3.270),
                   monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    ex._dll_nt_marks = lambda *a: {"NG 11-26": (3.290, 3.292)}
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -100.0)
    asyncio.run(ex._run_protective_dll_flatten())
    assert ex.flatten_calls == []


def test_fresh_insert_null_price_zero_not_seeded(monkeypatch):
    """A fresh INSERT (unrealized_pnl DEFAULT 0, current_price NULL) is not an
    effective mark and must not floor the stale value at 0."""
    s = _ng()
    ex = _executor([s], [_pos(upnl=0.0, cprice=None)], _bars(STALE_TS, 3.270),
                   monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -100.0)


def test_null_price_nonzero_mark_is_effective_and_seeded(monkeypatch):
    s = _ng()
    ex = _executor([s], [_pos(upnl=-600.0, cprice=None)], _bars(STALE_TS, 3.270),
                   monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -600.0)


def test_empty_initial_mark_restart_stale_bar_keeps_loss(monkeypatch):
    """Sol round-4 probe: NT-effective -450 persisted while bars were empty
    (current_price stays NULL); after a restart a stale IBKR bar recomputes -100
    — the NULL-price effective row must still hydrate and the breach must hold."""
    s = _ng(daily_pnl=-100.0)
    p = _pos(upnl=None, cprice=None)
    ex = _executor([s], [p], pd.DataFrame(), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    ex._dll_nt_marks = lambda *a: {"NG 11-26": (3.255, 3.257)}
    row = {"cp": None, "upnl": None, "closed": False}
    persist, _ = _real_persist(ex, monkeypatch, row)
    ex._persist_dll_effective_marks = persist
    _tick(ex)
    assert math.isclose(s.unrealized_pnl, -450.0)
    assert row["upnl"] == -450.0 and row["cp"] is None
    p.unrealized_pnl, p.current_price = row["upnl"], row["cp"]

    s2 = _ng(daily_pnl=-100.0)
    ex2 = _executor([s2], [p], _bars(STALE_TS, 3.270), monkeypatch=monkeypatch)
    ex2._dll_nt_marks = lambda *a: {}
    _tick(ex2)
    assert math.isclose(s2.unrealized_pnl, -450.0)
    assert ex_mod._unrealized_dll_breached(s2.daily_pnl, s2.unrealized_pnl, s2.daily_loss_limit)


def test_effective_mark_durable_across_restart(monkeypatch):
    """Sol round-2 probe through the REAL persistence body: -450 effective is
    written, a restarted executor re-hydrates it and the breach holds."""
    from contextlib import contextmanager

    s = _ng(daily_pnl=-100.0)
    p = _pos(upnl=-100.0, cprice=3.270)  # consistent fresh mark (3.270-3.280)*1e4
    ex = _executor([s], [p], _bars(STALE_TS, 3.270), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    ex._dll_nt_marks = lambda *a: {"NG 11-26": (3.255, 3.257)}

    class _DB:
        def execute(self, sql, params):
            assert "IS NOT DISTINCT FROM :read_upnl" in str(sql)
            if (p.current_price == params["read_cp"]
                    and p.unrealized_pnl == params["read_upnl"]
                    and p.unrealized_pnl > params["upnl"]):
                p.unrealized_pnl = params["upnl"]
                return SimpleNamespace(rowcount=1)
            return SimpleNamespace(rowcount=0)

    @contextmanager
    def _fake_db(**_kw):
        yield _DB()

    monkeypatch.setattr(ex_mod, "get_db_bounded", _fake_db)
    ex._persist_dll_effective_marks = (
        ex_mod.StrategyExecutor._persist_dll_effective_marks.__get__(ex)
    )
    _tick(ex)
    assert p.unrealized_pnl == -450.0  # (3.255-3.300)*1e4
    assert p.current_price == 3.270

    s2 = _ng(daily_pnl=-100.0)
    restarted = _executor([s2], [p], _bars(STALE_TS, 3.270), monkeypatch=monkeypatch)
    restarted._dll_nt_marks = lambda *a: {}
    _tick(restarted)
    assert math.isclose(s2.unrealized_pnl, -450.0)
    assert ex_mod._unrealized_dll_breached(s2.daily_pnl, s2.unrealized_pnl, s2.daily_loss_limit)
    assert restarted.persisted == []


def _real_persist(ex, monkeypatch, row):
    """Bind the real persistence body to a fake DB that enforces the CAS predicate."""
    from contextlib import contextmanager

    calls = []

    class _DB:
        def execute(self, sql, params):
            calls.append(params)
            ok = (
                not row["closed"]
                and row["cp"] == params["read_cp"]
                and row["upnl"] == params["read_upnl"]
                and (row["upnl"] is None or row["upnl"] > params["upnl"])
            )
            if ok:
                row["upnl"] = params["upnl"]
                if row["cp"] is None:
                    row["cp"] = params["set_cp"]
            return SimpleNamespace(rowcount=1 if ok else 0)

    @contextmanager
    def _fake_db(**_kw):
        yield _DB()

    monkeypatch.setattr(ex_mod, "get_db_bounded", _fake_db)
    return ex_mod.StrategyExecutor._persist_dll_effective_marks.__get__(ex), calls


def test_cas_rejects_when_row_changed(monkeypatch, caplog):
    """Sol probe: a stale write submitted before a fresh +100 landed must not
    clobber it (row no longer holds the values the stale pass read)."""
    s = _ng()
    ex = _executor([s], [], _bars(STALE_TS, 3.270), monkeypatch=monkeypatch)
    row = {"cp": 3.270, "upnl": -100.0, "closed": False}
    persist, calls = _real_persist(ex, monkeypatch, row)
    stale_write = (1, -600.0, 3.270, -100.0, 3.270, 0)
    row.update(cp=3.290, upnl=100.0)  # fresh mark persisted meanwhile
    with caplog.at_level(logging.DEBUG, logger=ex_mod.log.name):
        persist([stale_write])
    assert row["upnl"] == 100.0
    assert len(calls) == 1
    assert _msgs(caplog, "dll_mark_effective_persist_skipped: position_id=1 reason=cas")


def test_cas_applies_when_row_unchanged(monkeypatch):
    s = _ng()
    ex = _executor([s], [], _bars(STALE_TS, 3.270), monkeypatch=monkeypatch)
    row = {"cp": None, "upnl": -100.0, "closed": False}
    persist, _ = _real_persist(ex, monkeypatch, row)
    persist([(1, -600.0, None, -100.0, 3.270, 0)])
    assert row == {"cp": 3.270, "upnl": -600.0, "closed": False}


def test_generation_skip_after_fresh_mark(monkeypatch, caplog):
    """A fresh bar bumps the generation; a stale write captured before it is
    skipped before any SQL runs."""
    s = _ng()
    p = _pos(upnl=-100.0, cprice=3.270)
    ex = _executor([s], [p], _bars(STALE_TS, 3.270), monkeypatch=monkeypatch)
    _capture_fires(monkeypatch)
    row = {"cp": 3.270, "upnl": -100.0, "closed": False}
    persist, calls = _real_persist(ex, monkeypatch, row)
    stale_write = (1, -600.0, 3.270, -100.0, 3.270, ex.__dict__.get(
        "_dll_mark_generation", {}).get(1, 0))
    ex.md_feed.df = _bars(FRESH_TS, 3.290)
    _tick(ex)  # fresh mark -> generation bump
    assert ex._dll_mark_generation[1] >= 1
    with caplog.at_level(logging.DEBUG, logger=ex_mod.log.name):
        persist([stale_write])
    assert calls == []
    assert row["upnl"] == -100.0
    assert _msgs(caplog, "dll_mark_effective_persist_skipped: position_id=1 reason=generation")
