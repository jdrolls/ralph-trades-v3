"""Regression coverage for issue #1680 (causal open-time entry slippage)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.backtest.vectorized import (
    VectorizedBacktester,
    VectorizedBacktesterLegacy,
    run_backtest_equity_path_numba,
)


CONFIG = {
    "tick_size": 0.25,
    "point_value": 1.0,
    "fee": 0.0,
    "slippage_eta": 0.1,
}


def _frame(highs, lows, closes=None):
    n = len(highs)
    if closes is None:
        closes = [100.0] * n
    index = pd.date_range("2026-01-05 14:00", periods=n, freq="min", tz="UTC")
    return pd.DataFrame(
        {
            "Open": [100.0] * n,
            "High": highs,
            "Low": lows,
            "Close": closes,
        },
        index=index,
    )


def _signals(n, index, signal_index, long):
    return pd.DataFrame(
        {
            "entry_long": [i == signal_index and long for i in range(n)],
            "entry_short": [i == signal_index and not long for i in range(n)],
            "exit_long": [False] * n,
            "exit_short": [False] * n,
        },
        index=index,
    )


@pytest.mark.parametrize("offset", [0, 1, 2])
@pytest.mark.parametrize("long", [True, False])
def test_entry_slippage_ignores_execution_bar_future_range(offset, long):
    """An open fill uses only the last completed bar's volatility."""
    n = 7
    signal_index = 1
    base_highs = [101.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    base_lows = [99.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    changed_highs = list(base_highs)
    changed_lows = list(base_lows)
    execution_index = signal_index + offset
    changed_highs[execution_index] = 100.01
    changed_lows[execution_index] = 99.99
    # Keep the test focused on slippage input: no TP/SL can be reached.
    changed_highs[execution_index] = 100.01 if long else 100.0
    changed_lows[execution_index] = 100.0 if long else 99.99

    baseline = _frame(base_highs, base_lows)
    changed = _frame(changed_highs, changed_lows)
    baseline_signals = _signals(n, baseline.index, signal_index, long)
    changed_signals = _signals(n, changed.index, signal_index, long)

    for backtester in (VectorizedBacktester(CONFIG), VectorizedBacktesterLegacy(CONFIG)):
        first = backtester.run(baseline, baseline_signals, tp_ticks=400, sl_ticks=400,
                               entry_offset_bars=offset)
        second = backtester.run(changed, changed_signals, tp_ticks=400, sl_ticks=400,
                                entry_offset_bars=offset)
        assert len(first) == len(second) == 1
        assert first.iloc[0]["EntryPrice"] == pytest.approx(second.iloc[0]["EntryPrice"])


@pytest.mark.parametrize("long", [True, False])
def test_first_previous_close_is_not_final_close(long):
    """Changing the final close cannot alter an earlier first-bar TR/fill."""
    highs = [101.0, 100.0, 100.0, 100.0]
    lows = [99.0, 100.0, 100.0, 100.0]
    original = _frame(highs, lows, [100.0, 100.0, 100.0, 100.0])
    changed = _frame(highs, lows, [100.0, 100.0, 100.0, 1000.0])
    original_signals = _signals(4, original.index, 0, long)
    changed_signals = _signals(4, changed.index, 0, long)

    for backtester in (VectorizedBacktester(CONFIG), VectorizedBacktesterLegacy(CONFIG)):
        first = backtester.run(original, original_signals, tp_ticks=400, sl_ticks=400)
        second = backtester.run(changed, changed_signals, tp_ticks=400, sl_ticks=400)
        assert len(first) == len(second) == 1
        assert first.iloc[0]["EntryPrice"] == pytest.approx(second.iloc[0]["EntryPrice"])


def test_numba_compiled_and_python_fallback_match_causal_entry_contract():
    """The compiled kernel and its ``.py_func`` fallback use the same prior bar."""
    n = 6
    opens = np.full(n, 100.0)
    highs = np.array([101.0, 110.0, 102.0, 100.0, 100.0, 100.0])
    lows = np.array([99.0, 90.0, 98.0, 100.0, 100.0, 100.0])
    closes = np.full(n, 100.0)
    long_signal = np.array([False, True, False, False, False, False])
    short_signal = np.zeros(n, dtype=np.bool_)
    empty = np.zeros(n, dtype=np.bool_)
    volatility = np.array([0.01, 0.20, 0.04, 0.01, 0.01, 0.01])
    signal_indices = np.array([1], dtype=np.int64)
    args = (
        opens, highs, lows, closes, long_signal, short_signal, empty, empty,
        volatility, signal_indices, 100.0, 100.0, 1.0, 0.0, 0.1,
        np.ones(n), False, False, 2,
    )
    compiled = run_backtest_equity_path_numba(*args)
    fallback = run_backtest_equity_path_numba.py_func(*args)
    for compiled_item, fallback_item in zip(compiled, fallback):
        if isinstance(compiled_item, np.ndarray):
            np.testing.assert_array_equal(compiled_item, fallback_item)
        else:
            assert compiled_item == fallback_item
    # offset=2 executes at bar 3, so the latest completed bar is bar 2.
    assert compiled[3][0] == pytest.approx(100.0 * (1.0 + 0.1 * 0.04))


def test_first_bar_open_entry_has_a_bounded_fallback_without_index_error():
    """An offset-zero signal on the first bar has no prior TR to consult."""
    data = _frame([100.0] * 4, [100.0] * 4)
    signals = _signals(4, data.index, 0, True)
    compiled = VectorizedBacktester(CONFIG).run(
        data, signals, tp_ticks=400, sl_ticks=400, entry_offset_bars=0
    )
    fallback = VectorizedBacktesterLegacy(CONFIG).run(
        data, signals, tp_ticks=400, sl_ticks=400, entry_offset_bars=0
    )
    assert len(compiled) == len(fallback) == 1
    assert compiled.iloc[0]["EntryPrice"] == pytest.approx(100.01)
    assert fallback.iloc[0]["EntryPrice"] == pytest.approx(compiled.iloc[0]["EntryPrice"])
