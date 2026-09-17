from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

import discovery_timed_paths
from discovery_timed_paths import build_timed_paths
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import _equity_paths_for_simulation, _transaction_costs_for_eval


def _run_actual(reason):
    # Omit 16:59 ET bars to exercise the historical cross-session failure.
    index = pd.DatetimeIndex([
        "2026-01-05 21:58:00+00:00", "2026-01-05 23:00:00+00:00",
        "2026-01-06 00:00:00+00:00", "2026-01-06 23:00:00+00:00",
        "2026-01-07 00:00:00+00:00",
    ])
    frame = pd.DataFrame({"Open": 100.0, "High": 100.25,
                          "Low": 99.75, "Close": 100.0}, index=index)
    if reason == "TP":
        frame.loc[index[3], "High"] = 101.5
    elif reason == "SL":
        frame.loc[index[3], "Low"] = 98.5
    signals = pd.DataFrame({"entry_long": [True, False, False, False, False],
                            "entry_short": False, "exit_long": False,
                            "exit_short": False}, index=index)
    bt = VectorizedBacktester({"symbol": "NQ", "tick_size": 0.25,
                               "point_value": 20.0, "fee": 0.0,
                               "slippage_eta": 0.0,
                               "trading_day_entries": True})
    trades = bt.run(frame, signals, tp_ticks=4, sl_ticks=4)
    assert len(trades) == 1
    assert trades.iloc[0]["ExitReason"] == reason
    costs = _transaction_costs_for_eval(trades)
    values, offsets, verified = _equity_paths_for_simulation(
        trades, bt.equity_path_contract)
    assert verified and costs is not None
    return trades, index, values, offsets, costs


@pytest.mark.parametrize("reason", ["TP", "SL", "DATA_END"])
def test_actual_vectorized_backtester_cross_session_path_clock(reason):
    trades, index, values, offsets, costs = _run_actual(reason)
    timed = build_timed_paths(
        trades, index, "cme-globex", values, offsets, costs)[0]
    base = getattr(timed, "trade_path", timed)
    assert timed.entry_session_day != base.session_day
    assert len(timed.point_session_days) == len(base.path_points)
    assert timed.point_session_days[0] == timed.entry_session_day
    assert timed.point_session_days[-1] == base.session_day
    assert timed.closed is (reason != "DATA_END")


def test_actual_backtester_path_clock_rejects_corrupt_offsets():
    trades, index, values, offsets, costs = _run_actual("TP")
    with pytest.raises(ValueError, match="offsets"):
        build_timed_paths(trades, index, "cme-globex", values,
                          np.asarray([0, len(values) - 1]), costs)


def test_prepared_bar_clock_is_reused_without_recomputing_session_ordinals(monkeypatch):
    trades, index, values, offsets, costs = _run_actual("TP")
    calls = 0
    original = discovery_timed_paths.trading_session_ordinals

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(discovery_timed_paths, "trading_session_ordinals", counted)
    clock = discovery_timed_paths.prepare_bar_clock(index, "cme-globex")
    assert calls == 1
    build_timed_paths(trades, index, "cme-globex", values, offsets, costs, clock=clock)
    build_timed_paths(trades, index, "cme-globex", values, offsets, costs, clock=clock)
    assert calls == 1


def test_prepared_bar_clock_rejects_a_different_bar_index():
    trades, index, values, offsets, costs = _run_actual("TP")
    clock = discovery_timed_paths.prepare_bar_clock(index, "cme-globex")
    shifted = index + pd.Timedelta(minutes=1)
    with pytest.raises(ValueError, match="prepared bar clock"):
        build_timed_paths(trades, shifted, "cme-globex", values, offsets, costs, clock=clock)


def test_prepared_bar_clock_rejects_a_changed_calendar_definition(monkeypatch):
    trades, index, values, offsets, costs = _run_actual("TP")
    clock = discovery_timed_paths.prepare_bar_clock(index, "cme-globex")
    original = discovery_timed_paths.get_trading_session_calendar("cme-globex")
    monkeypatch.setitem(
        discovery_timed_paths.__dict__, "get_trading_session_calendar",
        lambda _calendar: replace(original, version="changed-calendar-version"),
    )
    assert not clock.matches(index, "cme-globex")
    with pytest.raises(ValueError, match="prepared bar clock"):
        build_timed_paths(trades, index, "cme-globex", values, offsets, costs, clock=clock)
