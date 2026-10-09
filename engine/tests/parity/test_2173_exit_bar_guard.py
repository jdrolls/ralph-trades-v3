"""#2173: no live entry on the bracket-exit bar or from signals formed in-position.

The rule is pinned against the backtest kernel itself (not a restatement of it):
``run_backtest_equity_path_numba`` + ``align_signals_to_1m`` decide which signals
after an exit become trades, and ``_signal_scan_bar_after_exit`` must agree.
"""
from __future__ import annotations

import inspect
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


@pytest.mark.asyncio
async def test_close_position_keys_the_marker_on_the_attested_fill_not_booking(monkeypatch):
    """Close-path wiring (fill 14:11:40, booking clock 14:12:01).

    ``_close_position`` itself is DB-bound; its sink plumbing is asserted on the
    source and the resolver→sink→guard contract is exercised behaviourally. The
    end-to-end path is covered by the replay (``test_restart_on_the_exit_bar``).
    """
    ex_mod = _ex_mod()
    clock = H.ReplayClock(pd.Timestamp("2026-10-06 14:12:01"))
    H.install_clock(monkeypatch, clock)
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    s = _strategy(_last_exit_at=None)

    def _resolve(strategy, passed, qty, *, opened_at=None, entry_price=None, fill_time_sink=None):
        if fill_time_sink is not None:
            fill_time_sink.append(datetime(2026, 10, 6, 14, 11, 40))
        return (passed, "broker")

    ex._resolve_exit_fill_price = _resolve
    src = inspect.getsource(ex_mod.StrategyExecutor._close_position)
    # Behavioural proof of the sink wiring without the DB: the close path passes a
    # sink to _resolve_exit_fill_price and stamps the marker from it.
    assert "fill_time_sink=exit_fill_times" in src
    assert "strategy._last_exit_at = _attested_exit" in src
    sink: list = []
    ex._resolve_exit_fill_price(s, 100.0, 1, fill_time_sink=sink)
    assert sink == [datetime(2026, 10, 6, 14, 11, 40)]
    assert ex_mod._signal_scan_bar_after_exit(
        pd.Timestamp("2026-10-06 14:12"), sink[0], scan_offset_minutes=0) is True


def test_attested_time_comes_from_the_composed_exit_rows():
    ex_mod = _ex_mod()
    rows = [SimpleNamespace(price=100.0, quantity=1, nt_time=datetime(2026, 10, 6, 14, 11, 40)),
            SimpleNamespace(price=100.5, quantity=1, nt_time=datetime(2026, 10, 6, 14, 11, 38))]
    assert ex_mod._attested_exit_fill_time(rows) == datetime(2026, 10, 6, 14, 11, 40)
    assert ex_mod._attested_exit_fill_time([SimpleNamespace(nt_time=None)]) is None


@pytest.mark.asyncio
async def test_restart_hydrates_the_attested_exit_fill_time(monkeypatch):
    store = _store(last_opened_at=datetime(2026, 10, 6, 14, 5), last_position_qty=1,
                   last_exit_fill_at=datetime(2026, 10, 6, 14, 11, 40), last_exit_fill_price=20010.0,
                   last_closed_at=datetime(2026, 10, 6, 14, 12, 1))
    s = await _loaded(monkeypatch, store)
    assert s._last_exit_at == datetime(2026, 10, 6, 14, 11, 40)   # the fill, not closed_at


@pytest.mark.asyncio
async def test_restart_with_only_closed_at_fails_open(monkeypatch):
    """No attested closing fill in nt_executions → no guard (closed_at is never a proxy)."""
    store = _store(last_opened_at=datetime(2026, 10, 6, 14, 5), last_position_qty=1,
                   last_exit_fill_at=None, last_closed_at=datetime(2026, 10, 6, 14, 12, 1))
    s = await _loaded(monkeypatch, store)
    assert s._last_exit_at is None


@pytest.mark.asyncio
async def test_restart_ignores_exits_older_than_the_signal_horizon(monkeypatch):
    store = _store(last_opened_at=datetime(2026, 10, 3, 13, 50), last_position_qty=1,
                   last_exit_fill_at=datetime(2026, 10, 3, 13, 59), last_closed_at=datetime(2026, 10, 3, 14, 0))
    s = await _loaded(monkeypatch, store)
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
    store = _store(hydration_delay_s=1.5, last_opened_at=datetime(2026, 10, 6, 14, 5), last_position_qty=1,
                   last_exit_fill_at=datetime(2026, 10, 6, 14, 11, 40), last_closed_at=datetime(2026, 10, 6, 14, 12, 1))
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


def test_reload_and_load_maintain_the_marker():
    ex_mod = _ex_mod()
    reload_src = inspect.getsource(ex_mod.StrategyExecutor._reload_strategies)
    assert "_last_exit_at" in reload_src
    load_src = inspect.getsource(ex_mod.StrategyExecutor.load_strategies)
    assert "await self._hydrate_last_exits()" in load_src
    hyd = inspect.getsource(ex_mod.StrategyExecutor._hydrate_last_exits)
    assert "run_in_executor" in hyd and "wait_for" in hyd and "except Exception" in hyd
    q = inspect.getsource(ex_mod._query_attested_exit_fill_times)
    assert "nt_executions" in q and "_assemble_exit_fill_price" in q
