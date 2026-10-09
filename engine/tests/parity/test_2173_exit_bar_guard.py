"""#2173: no live entry on the bracket-exit bar or from signals formed in-position.

The rule is pinned against the backtest kernel itself (not a restatement of it):
``run_backtest_equity_path_numba`` + ``align_signals_to_1m`` decide which signals
after an exit become trades, and ``_signal_scan_bar_after_exit`` must agree.
"""
from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from tests.parity import harness as H

ONE = pd.Timedelta(minutes=1)


def _ex_mod():
    import src.live.executor as ex_mod

    return ex_mod


# ---------------------------------------------------------------------------
# Kernel pinning
# ---------------------------------------------------------------------------


def _flat_1m(start: str, n: int, price: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq="1min")
    df = pd.DataFrame({"Open": price, "High": price + 0.25, "Low": price - 0.25, "Close": price,
                       "Volume": 1.0}, index=idx)
    return df


def _kernel_entries(df_1m, signals_frame, base_tf):
    from src.backtest.signal_align import align_signals_to_1m
    from src.backtest.vectorized import VectorizedBacktester

    aligned, offset = align_signals_to_1m(signals_frame, df_1m.index, base_timeframe=base_tf, htf_fix=True)
    bt = VectorizedBacktester(H.instrument_config("NQ"))
    trades = bt.run(df_1m, aligned, tp_ticks=400, sl_ticks=4, entry_offset_bars=offset)
    return list(pd.DatetimeIndex(trades["EntryTime"]).tz_localize(None)) if len(trades) else [], trades


@pytest.mark.parametrize("exit_offset_min, second_signal_offset_min", [(0, 0), (0, 1), (2, 2), (2, 3)])
def test_native_1m_kernel_vs_guard(exit_offset_min, second_signal_offset_min):
    """1m: the kernel takes a signal on bar t only if t > exit bar."""
    df = _flat_1m("2026-10-06 14:00", 60)
    entry1 = pd.Timestamp("2026-10-06 14:11")
    exit_bar = entry1 + exit_offset_min * ONE
    df.loc[exit_bar, "Low"] = 90.0          # long stop (4 ticks) hit on this bar
    sig_bar = exit_bar + second_signal_offset_min * ONE
    s = pd.DataFrame(False, index=df.index, columns=["entry_long", "entry_short"])
    s.loc[entry1 - ONE, "entry_long"] = True
    s.loc[sig_bar, "entry_long"] = True
    entries, trades = _kernel_entries(df, s, "1m")
    assert entries[0] == entry1 and trades.iloc[0]["ExitReason"] == "SL"
    assert pd.Timestamp(trades.iloc[0]["ExitTime"]).tz_localize(None) == exit_bar
    kernel_took = (sig_bar + ONE) in entries
    guard = _ex_mod()._signal_scan_bar_after_exit(
        sig_bar, (exit_bar + pd.Timedelta(seconds=2)).to_pydatetime(), scan_offset_minutes=0)
    assert guard == kernel_took == (sig_bar > exit_bar)


@pytest.mark.parametrize("exit_bar, bucket_left, expect", [
    ("2026-10-06 14:14", "2026-10-06 14:10", True),   # exit inside the bucket, before its right edge
    ("2026-10-06 14:15", "2026-10-06 14:10", False),  # exit ON the right-edge bar
    ("2026-10-06 14:16", "2026-10-06 14:10", False),
    ("2026-10-06 14:16", "2026-10-06 14:15", True),
])
def test_5m_kernel_vs_guard_right_label_mapping(exit_bar, bucket_left, expect):
    """5m: backtest buckets are RIGHT-labelled; live buckets LEFT-labelled (+tf)."""
    from src.data.loader import resample_to_timeframe

    df = _flat_1m("2026-10-06 13:30", 90)
    exit_bar, bucket_left = pd.Timestamp(exit_bar), pd.Timestamp(bucket_left)
    df.loc[exit_bar, "Low"] = 90.0
    df5 = resample_to_timeframe(df, "5m")
    s = pd.DataFrame(False, index=df5.index, columns=["entry_long", "entry_short"])
    first_right = pd.Timestamp("2026-10-06 14:00")   # entry at 14:00 open, held to the stop
    s.loc[first_right, "entry_long"] = True
    s.loc[bucket_left + pd.Timedelta(minutes=5), "entry_long"] = True
    entries, trades = _kernel_entries(df, s, "5m")
    assert entries[0] == first_right
    assert pd.Timestamp(trades.iloc[0]["ExitTime"]).tz_localize(None) == exit_bar
    kernel_took = (bucket_left + pd.Timedelta(minutes=5)) in entries
    guard = _ex_mod()._signal_scan_bar_after_exit(
        bucket_left, (exit_bar + pd.Timedelta(seconds=2)).to_pydatetime(), scan_offset_minutes=5)
    assert guard == kernel_took == expect


def test_guard_without_exit_and_tz_aware_inputs():
    f = _ex_mod()._signal_scan_bar_after_exit
    assert f(pd.Timestamp("2026-10-06 14:00"), None, scan_offset_minutes=0) is True
    aware_exit = pd.Timestamp("2026-10-06 10:05:30", tz="America/New_York").to_pydatetime()  # 14:05 UTC
    assert f(pd.Timestamp("2026-10-06 14:05", tz="UTC"), aware_exit, scan_offset_minutes=0) is False
    assert f(pd.Timestamp("2026-10-06 14:06"), aware_exit, scan_offset_minutes=0) is True


# ---------------------------------------------------------------------------
# generate_signal behaviour
# ---------------------------------------------------------------------------


class _ScriptedModule:
    """Real generate_signals contract, scripted signal bars (frame-agnostic)."""

    required_timeframes = ["1m"]

    def __init__(self, signal_labels):
        self.signal_labels = set(pd.DatetimeIndex(signal_labels))

    def generate_signals(self, data, params):
        df = data if isinstance(data, pd.DataFrame) else data["1m"]
        out = pd.DataFrame(index=df.index)
        out["entry_long"] = df.index.isin(list(self.signal_labels))
        out["entry_short"] = False
        return out


def _gen_executor(monkeypatch, df, module, now):
    ex_mod = _ex_mod()
    clock = H.ReplayClock(pd.Timestamp(now))
    H.install_clock(monkeypatch, clock)
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    feed = H.FakeFeed({"NQ.v.0": df})
    feed.visible_through = df.index[-1]
    ex.md_feed = feed
    ex._strategy_modules = {"scripted": module}
    ex._pending_orders = []
    return ex


def _strategy(**kw):
    base = dict(id=2173, strategy_type_id="scripted", instrument_id="NQ.v.0",
                parameters={"base_timeframe": "1m", "tp_ticks": 40, "sl_ticks": 20},
                current_position=0, warmup_position=0, warmup_entry_price=0.0, session=None,
                _last_evaluated_bar_time=None, _last_entry_bar_time=None, _last_exit_at=None, tick_size=0.25)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_in_position_signal_is_not_replayed_after_exit(monkeypatch, caplog):
    """D2: the watermark froze at entry; the in-position signal must not fire after exit."""
    df = H.synthetic_bars("2026-10-06 12:00", "2026-10-06 14:31", seed=3, start_price=20000.0, tick_size=0.25)
    in_position_sig = pd.Timestamp("2026-10-06 14:20")
    # Flat tape after the signal so the #837 adverse-move gate stays neutral and the
    # control below isolates the watermark replay itself.
    px = df.loc[in_position_sig, "Close"]
    df.loc[df.index > in_position_sig, ["Open", "High", "Low", "Close"]] = px
    exit_at = datetime(2026, 10, 6, 14, 27, 40)
    module = _ScriptedModule([in_position_sig])
    ex = _gen_executor(monkeypatch, df, module, df.index[-1] + H.DECISION_LAG)
    s = _strategy(_last_evaluated_bar_time=datetime(2026, 10, 6, 14, 10), _last_exit_at=exit_at)
    caplog.set_level(logging.INFO, logger="src.live.executor")
    assert await ex.generate_signal(s) is None
    assert "signal_exit_bar_skip" in caplog.text
    # Control: the same frame without a recorded exit DOES replay it (the bug).
    s2 = _strategy(_last_evaluated_bar_time=datetime(2026, 10, 6, 14, 10))
    ex._signal_feature_cache = {}
    got = await ex.generate_signal(s2)
    assert got is not None and pd.Timestamp(got["_bar_time"]) == in_position_sig


@pytest.mark.asyncio
async def test_exit_bar_signal_skipped_next_bar_signal_taken(monkeypatch):
    df = H.synthetic_bars("2026-10-06 12:00", "2026-10-06 14:31", seed=3, start_price=20000.0, tick_size=0.25)
    exit_bar = pd.Timestamp("2026-10-06 14:29")
    exit_at = datetime(2026, 10, 6, 14, 29, 20)
    # Exit-bar signal only → no entry.
    ex = _gen_executor(monkeypatch, df.loc[:exit_bar], _ScriptedModule([exit_bar]), exit_bar + H.DECISION_LAG)
    s = _strategy(_last_evaluated_bar_time=datetime(2026, 10, 6, 14, 28), _last_exit_at=exit_at)
    assert await ex.generate_signal(s) is None
    # Next bar's signal → entry (kernel resumes its scan at exit+1).
    nxt = exit_bar + ONE
    ex2 = _gen_executor(monkeypatch, df.loc[:nxt], _ScriptedModule([exit_bar, nxt]), nxt + H.DECISION_LAG)
    s2 = _strategy(_last_evaluated_bar_time=exit_bar.to_pydatetime(), _last_exit_at=exit_at)
    got = await ex2.generate_signal(s2)
    assert got is not None and pd.Timestamp(got["_bar_time"]) == nxt


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_at, expect_entry", [
    (datetime(2026, 10, 6, 14, 22, 30), True),   # exit inside bucket [14:20,14:25): right edge 14:25 > 14:22
    (datetime(2026, 10, 6, 14, 25, 10), False),  # exit on the 14:25 bar (the bucket's right-edge bar)
])
async def test_5m_bucket_exit_mapping_in_generate_signal(monkeypatch, exit_at, expect_entry):
    df = H.synthetic_bars("2026-10-06 08:00", "2026-10-06 14:26", seed=5, start_price=20000.0, tick_size=0.25)
    bucket = pd.Timestamp("2026-10-06 14:20")   # live LEFT label; completes with the 14:24 1m bar
    module = _ScriptedModule([bucket])
    module.required_timeframes = ["1m"]
    ex = _gen_executor(monkeypatch, df.loc[: "2026-10-06 14:25"], module, pd.Timestamp("2026-10-06 14:26:02"))
    s = _strategy(parameters={"base_timeframe": "5m", "tp_ticks": 40, "sl_ticks": 20},
                  _last_evaluated_bar_time=datetime(2026, 10, 6, 14, 15), _last_exit_at=exit_at)
    got = await ex.generate_signal(s)
    if expect_entry:
        assert got is not None and pd.Timestamp(got["_bar_time"]) == bucket
    else:
        assert got is None


# ---------------------------------------------------------------------------
# Restart / reload safety
# ---------------------------------------------------------------------------


async def _loaded(monkeypatch, store):
    H._configure_settings(monkeypatch, {})
    clock = H.ReplayClock(pd.Timestamp("2026-10-06 14:30:02"))
    H.install_clock(monkeypatch, clock)
    broker = H.FakeNinjaTrader(tick_size=0.25, fill_model=H.declared_fill_model("NQ"), clock=clock)
    ex = H.build_executor(monkeypatch, store=store, feed=H.FakeFeed({}), broker=broker, recorder=H.LiveRecorder())
    return await H.load_seat(ex, monkeypatch, store)


def _store(**kw):
    base = dict(seat_id=2173, strategy_type="mr", instrument_id="NQ.v.0", params={"tp_ticks": 4, "sl_ticks": 4})
    base.update(kw)
    return H.SeatStore(**base)


def test_sol_probe_booking_after_the_boundary_does_not_suppress_the_next_bar():
    """Sol #2176 r1: exit fill 14:11, booked 14:12:01, signal 14:12 → the kernel enters it."""
    f = _ex_mod()._signal_scan_bar_after_exit
    fill = datetime(2026, 10, 6, 14, 11, 40)
    booked = datetime(2026, 10, 6, 14, 12, 1)
    sig = pd.Timestamp("2026-10-6 14:12")
    assert f(sig, fill, scan_offset_minutes=0) is True          # attested fill time: allowed
    assert f(sig, booked, scan_offset_minutes=0) is False       # what a booking-time key would do


def test_attested_time_comes_from_the_composed_exit_rows():
    ex_mod = _ex_mod()
    rows = [SimpleNamespace(price=100.0, quantity=1, nt_time=datetime(2026, 10, 6, 14, 11, 40)),
            SimpleNamespace(price=100.5, quantity=1, nt_time=datetime(2026, 10, 6, 14, 11, 38))]
    assert ex_mod._attested_exit_fill_time(rows) == datetime(2026, 10, 6, 14, 11, 40)
    assert ex_mod._attested_exit_fill_time([SimpleNamespace(nt_time=None)]) is None


ACCT = "SimRalph-Parity"
OPENED = datetime(2026, 10, 6, 14, 5)
EXIT = datetime(2026, 10, 6, 14, 9, 40)
BOOKED = datetime(2026, 10, 6, 14, 12, 1)


def _ledger(executions, *, opened=OPENED, closed=BOOKED, stop="SL-1", tp="TP-1", **kw):
    store = _store(executions=list(executions), **kw)
    store.positions[501] = H._Row(id=501, live_strategy_id=2173, quantity=1, avg_entry_price=20000.0,
                                  opened_at=opened, closed_at=closed, entry_v0_mark=None,
                                  stop_order_id=stop, take_profit_order_id=tp)
    return store


def _ex(order_id, ts, *, account=ACCT, pid=None, moid=None):
    if order_id.startswith("E-") and moid is None:
        moid = 77  # entry fills are reconciler-linked to their dispatched live_orders row
    return {"account": account, "order_id": order_id, "matched_position_id": pid,
            "matched_order_id": moid, "nt_time": ts}


@pytest.mark.asyncio
async def test_restart_hydrates_the_durably_linked_bracket_exit(monkeypatch):
    s = await _loaded(monkeypatch, _ledger([_ex("E-1", OPENED, pid=501), _ex("SL-1", EXIT)]))
    assert s._last_exit_at == EXIT   # the linked fill, not closed_at


@pytest.mark.asyncio
async def test_sol_r2_unrelated_later_fill_never_arms(monkeypatch):
    """Sol #2176 r2: exit 14:09:40 (booked 14:12:01) + unrelated 14:12:20 closing fill."""
    s = await _loaded(monkeypatch, _ledger([
        _ex("E-1", OPENED, pid=501), _ex("SL-1", EXIT), _ex("X-99", datetime(2026, 10, 6, 14, 12, 20)),
    ]))
    assert s._last_exit_at == EXIT
    assert _ex_mod()._signal_scan_bar_after_exit(pd.Timestamp("2026-10-06 14:12"), s._last_exit_at,
                                                 scan_offset_minutes=0) is True
    # The same unrelated fill with the real exit NOT linked → no guard at all.
    s2 = await _loaded(monkeypatch, _ledger([
        _ex("E-1", OPENED, pid=501), _ex("X-99", datetime(2026, 10, 6, 14, 12, 20)),
    ]))
    assert s2._last_exit_at is None


@pytest.mark.asyncio
async def test_recycled_order_id_in_other_account_or_earlier_lifetime_is_ignored(monkeypatch):
    s = await _loaded(monkeypatch, _ledger([
        _ex("E-1", OPENED, pid=501),
        _ex("SL-1", datetime(2026, 10, 6, 14, 11, 0), account="OtherAccount"),   # other account
        _ex("SL-1", datetime(2026, 10, 6, 13, 30, 0)),                            # earlier lifetime
    ]))
    assert s._last_exit_at is None
    s2 = await _loaded(monkeypatch, _ledger([
        _ex("E-1", OPENED, pid=501), _ex("SL-1", EXIT),
        _ex("SL-1", datetime(2026, 10, 6, 14, 11, 0), account="OtherAccount"),
        _ex("SL-1", datetime(2026, 10, 6, 13, 30, 0)),
    ]))
    assert s2._last_exit_at == EXIT


@pytest.mark.asyncio
async def test_ambiguous_links_fail_open(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="src.live.executor")
    both = await _loaded(monkeypatch, _ledger([_ex("SL-1", EXIT), _ex("TP-1", datetime(2026, 10, 6, 14, 10))]))
    assert both._last_exit_at is None
    three = await _loaded(monkeypatch, _ledger(
        [_ex("E-1", OPENED, pid=501), _ex("F-1", EXIT, pid=501), _ex("F-2", datetime(2026, 10, 6, 14, 11), pid=501)],
        stop=None, tp=None))
    assert three._last_exit_at is None
    assert "exit_fill_time_unattested" in caplog.text


@pytest.mark.asyncio
async def test_sol_r3_competing_linked_flatten_and_bracket_fail_open(monkeypatch):
    """Sol #2176 r3: linked flatten 14:09:40 + bracket execution 14:12:20 → ambiguous."""
    s = await _loaded(monkeypatch, _ledger([
        _ex("E-1", OPENED, pid=501), _ex("FLAT-9", EXIT, pid=501), _ex("SL-1", datetime(2026, 10, 6, 14, 12, 20)),
    ]))
    assert s._last_exit_at is None
    # The kernel's 14:10 signal (exit bar 14:09) must therefore not be suppressed.
    assert _ex_mod()._signal_scan_bar_after_exit(pd.Timestamp("2026-10-06 14:10"), s._last_exit_at,
                                                 scan_offset_minutes=0) is True


@pytest.mark.asyncio
async def test_one_exit_order_in_two_separate_bursts_is_ambiguous(monkeypatch):
    s = await _loaded(monkeypatch, _ledger([
        _ex("E-1", OPENED, pid=501), _ex("SL-1", EXIT), _ex("SL-1", datetime(2026, 10, 6, 14, 12, 20)),
    ]))
    assert s._last_exit_at is None


# ---------------------------------------------------------------------------
# Booking path: the REAL _close_position + off-loop attestation
# ---------------------------------------------------------------------------


async def _close_via_real_path(monkeypatch, executions, *, stop="SL-1", tp="TP-1"):
    store = _ledger(executions, stop=stop, tp=tp, closed=None)
    store.booking_time = BOOKED
    store.current_position = 1
    H._configure_settings(monkeypatch, {})
    clock = H.ReplayClock(pd.Timestamp(BOOKED))
    H.install_clock(monkeypatch, clock)
    broker = H.FakeNinjaTrader(tick_size=0.25, fill_model=H.declared_fill_model("NQ"), clock=clock)
    df = H.synthetic_bars("2026-10-06 12:00", "2026-10-06 14:12", seed=3, start_price=20000.0, tick_size=0.25)
    feed = H.FakeFeed({"NQ.v.0": df})
    feed.visible_through = df.index[-1]
    ex = H.build_executor(monkeypatch, store=store, feed=feed, broker=broker, recorder=H.LiveRecorder())
    s = await H.load_seat(ex, monkeypatch, store)
    assert s.current_position == 1
    ex._resolve_exit_fill_price = lambda *a, **k: (20010.0, "broker")
    assert ex._close_position(s, 20010.0, "bracket") is True
    assert s.current_position == 0 and store.positions[501].closed_at == BOOKED
    pending = ex._exit_attestation_pending(s.id)
    deferred = await ex.generate_signal(s)          # attestation in flight → defer
    await ex._exit_attestations()[s.id][2]
    assert not ex._exit_attestation_pending(s.id)
    return s, pending, deferred


@pytest.mark.asyncio
async def test_real_close_stamps_the_linked_bracket_fill_not_the_booking(monkeypatch):
    s, pending, deferred = await _close_via_real_path(
        monkeypatch, [_ex("E-1", OPENED, pid=501), _ex("SL-1", datetime(2026, 10, 6, 14, 11, 40))])
    assert pending is True and deferred is None
    assert s._last_exit_at == datetime(2026, 10, 6, 14, 11, 40)       # not BOOKED 14:12:01
    assert _ex_mod()._signal_scan_bar_after_exit(pd.Timestamp("2026-10-06 14:12"), s._last_exit_at,
                                                 scan_offset_minutes=0) is True


@pytest.mark.asyncio
async def test_real_close_competing_linked_exits_leave_guard_unarmed(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="src.live.executor")
    s, _pending, _deferred = await _close_via_real_path(monkeypatch, [
        _ex("E-1", OPENED, pid=501), _ex("FLAT-9", EXIT, pid=501), _ex("SL-1", datetime(2026, 10, 6, 14, 12, 0)),
    ])
    assert s._last_exit_at is None
    assert "exit_fill_time_unattested" in caplog.text


@pytest.mark.asyncio
async def test_real_close_unrelated_fill_never_arms(monkeypatch):
    s, _p, _d = await _close_via_real_path(monkeypatch, [
        _ex("E-1", OPENED, pid=501), _ex("X-99", datetime(2026, 10, 6, 14, 11, 50)),
    ])
    assert s._last_exit_at is None


@pytest.mark.asyncio
async def test_reconciler_linked_exit_without_brackets(monkeypatch):
    s = await _loaded(monkeypatch, _ledger(
        [_ex("E-1", OPENED, pid=501), _ex("F-1", EXIT, pid=501)], stop=None, tp=None))
    assert s._last_exit_at == EXIT


@pytest.mark.asyncio
async def test_restart_with_only_closed_at_fails_open(monkeypatch):
    """No durably linked exit execution → no guard (closed_at is never a proxy)."""
    s = await _loaded(monkeypatch, _ledger([_ex("E-1", OPENED, pid=501)]))
    assert s._last_exit_at is None


@pytest.mark.asyncio
async def test_restart_ignores_exits_older_than_the_signal_horizon(monkeypatch):
    old_exit = datetime(2026, 10, 3, 13, 59)
    s = await _loaded(monkeypatch, _ledger([_ex("SL-1", old_exit)], opened=datetime(2026, 10, 3, 13, 50),
                                           closed=datetime(2026, 10, 3, 14, 0)))
    assert s._last_exit_at is None


@pytest.mark.asyncio
async def test_restart_hydration_failure_is_fail_open_and_logged(monkeypatch, caplog):
    store = _store(hydration_error=RuntimeError("canceling statement due to statement timeout"))
    caplog.set_level(logging.WARNING, logger="src.live.executor")
    s = await _loaded(monkeypatch, store)
    assert s._last_exit_at is None
    assert "last_exit_hydration_failed" in caplog.text


@pytest.mark.asyncio
async def test_slow_hydration_never_stalls_the_event_loop(monkeypatch, caplog):
    """The ledger read runs off-loop and is abandoned at the timeout (fail-open)."""
    import asyncio
    import time

    ex_mod = _ex_mod()
    monkeypatch.setattr(ex_mod, "LAST_EXIT_HYDRATION_TIMEOUT_S", 0.5)
    store = _ledger([_ex("SL-1", EXIT)], hydration_delay_s=1.5)
    beats: list = []

    async def heartbeat():
        while True:
            beats.append(time.monotonic())
            await asyncio.sleep(0.05)

    hb = asyncio.create_task(heartbeat())
    caplog.set_level(logging.WARNING, logger="src.live.executor")
    t0 = time.monotonic()
    s = await _loaded(monkeypatch, store)
    elapsed = time.monotonic() - t0
    hb.cancel()
    gaps = [b - a for a, b in zip(beats, beats[1:])]
    assert elapsed < 1.2, f"load blocked for {elapsed:.2f}s"
    assert gaps and max(gaps) < 0.3, f"event loop stalled: max heartbeat gap {max(gaps):.2f}s"
    assert s._last_exit_at is None and "last_exit_hydration_failed" in caplog.text
    assert "TimeoutError" in caplog.text


async def _executor_with_open_seat(monkeypatch, executions):
    store = _ledger(executions, closed=None)
    store.booking_time = BOOKED
    store.current_position = 1
    H._configure_settings(monkeypatch, {})
    clock = H.ReplayClock(pd.Timestamp(BOOKED))
    H.install_clock(monkeypatch, clock)
    broker = H.FakeNinjaTrader(tick_size=0.25, fill_model=H.declared_fill_model("NQ"), clock=clock)
    df = H.synthetic_bars("2026-10-06 12:00", "2026-10-06 14:12", seed=3, start_price=20000.0, tick_size=0.25)
    feed = H.FakeFeed({"NQ.v.0": df})
    feed.visible_through = df.index[-1]
    ex = H.build_executor(monkeypatch, store=store, feed=feed, broker=broker, recorder=H.LiveRecorder())
    s = await H.load_seat(ex, monkeypatch, store)
    for attr in ("_follower_divergence_streak", "_follower_divergence_streak_ts", "_copy_leg_halted",
                 "_copy_leg_halt_last_divergence"):
        setattr(ex, attr, getattr(ex, attr, {}) or {})
    ex._ensure_strategy_subscriptions = lambda *a, **k: _noop()
    ex._resolve_exit_fill_price = lambda *a, **k: (20010.0, "broker")
    return ex, s, store


@pytest.mark.asyncio
async def test_sol_r4_attestation_finishing_inside_a_reload_cannot_strand_pending(monkeypatch):
    """Sol #2176 r4: the task completes after load_strategies swapped the objects
    but before the reload's carry-over runs. No stale marker may survive."""
    fill = datetime(2026, 10, 6, 14, 11, 40)
    ex, old, store = await _executor_with_open_seat(monkeypatch, [_ex("E-1", OPENED, pid=501), _ex("SL-1", fill)])
    assert ex._close_position(old, 20010.0, "bracket") is True
    task = ex._exit_attestations()[old.id][2]
    real_load = ex.load_strategies

    async def load_then_finish_attestation():
        await real_load()
        await task                 # completes exactly inside the reload window

    ex.load_strategies = load_then_finish_attestation
    await ex._reload_strategies()
    new = ex.strategies[0]
    assert new is not old and task.done()
    assert ex._exit_attestation_pending(new.id) is False
    assert new._last_exit_at == fill


@pytest.mark.asyncio
async def test_pending_marker_has_a_hard_expiry(monkeypatch, caplog):
    import time

    ex_mod = _ex_mod()
    ex, s, _store = await _executor_with_open_seat(monkeypatch, [_ex("E-1", OPENED, pid=501)])
    caplog.set_level(logging.WARNING, logger="src.live.executor")
    ex._exit_attestations()[s.id] = (501, time.monotonic() - ex_mod.EXIT_ATTESTATION_MAX_PENDING_S - 1, None)
    assert ex._exit_attestation_pending(s.id) is False
    assert s.id not in ex._exit_attestations()
    assert "exit_attestation_expired" in caplog.text
    ex._exit_attestations()[s.id] = (501, time.monotonic(), None)
    assert ex._exit_attestation_pending(s.id) is True


@pytest.mark.asyncio
async def test_reload_keeps_the_newer_in_memory_marker(monkeypatch):
    """Behavioural: a 60s reload rebuilds LiveStrategy objects from the DB."""
    store = _ledger([_ex("E-1", OPENED, pid=501), _ex("SL-1", EXIT)])
    H._configure_settings(monkeypatch, {})
    clock = H.ReplayClock(pd.Timestamp("2026-10-06 14:30:02"))
    H.install_clock(monkeypatch, clock)
    broker = H.FakeNinjaTrader(tick_size=0.25, fill_model=H.declared_fill_model("NQ"), clock=clock)
    ex = H.build_executor(monkeypatch, store=store, feed=H.FakeFeed({"NQ.v.0": pd.DataFrame()}), broker=broker,
                          recorder=H.LiveRecorder())
    old = await H.load_seat(ex, monkeypatch, store)
    assert old._last_exit_at == EXIT
    newer = datetime(2026, 10, 6, 14, 29, 50)
    old._last_exit_at = newer
    for attr in ("_follower_divergence_streak", "_follower_divergence_streak_ts", "_copy_leg_halted",
                 "_copy_leg_halt_last_divergence"):
        setattr(ex, attr, getattr(ex, attr, {}) or {})
    ex._ensure_strategy_subscriptions = lambda *a, **k: _noop()
    await ex._reload_strategies()
    new = ex.strategies[0]
    assert new is not old and new._last_exit_at == newer


async def _noop():
    return None
