"""Regression tests for the shared Apex session-close mask (#1366)."""

import numpy as np
import pandas as pd

from src.backtest.vectorized import VectorizedBacktester, session_close_mask


_INST = {"tick_size": 0.25, "point_value": 20.0, "fee": 0.0, "slippage_eta": 0.0}


def _full_et_day_frame():
    # June is EDT: 04:00 UTC through 03:59 UTC spans exactly one ET calendar day.
    index = pd.date_range("2026-06-01 04:00", periods=24 * 60, freq="1min", tz="UTC")
    opens = np.linspace(100.0, 200.0, len(index))
    return pd.DataFrame(
        {"Open": opens, "High": opens + 3.0, "Low": opens - 0.1, "Close": opens + 0.5},
        index=index,
    )


def test_session_close_mask_matches_inline_derivation():
    df = _full_et_day_frame()
    mask = session_close_mask(df)
    et = df.index.tz_convert("America/New_York")
    expected = (et.hour > 16) | ((et.hour == 16) & (et.minute >= 59))
    assert np.array_equal(mask, expected)

    precomputed = np.arange(len(df)) % 3 == 0
    df["is_session_close"] = precomputed
    assert np.array_equal(session_close_mask(df), precomputed)


def test_signals_inside_session_close_window_produce_zero_trades():
    df = _full_et_day_frame()
    et = df.index.tz_convert("America/New_York")

    blocked_signals = pd.DataFrame(
        {"entry_long": et.hour == 23, "entry_short": False}, index=df.index
    )
    blocked = VectorizedBacktester(_INST).run(df, blocked_signals, tp_ticks=4, sl_ticks=16)
    assert len(blocked) == 0

    tradable_signals = pd.DataFrame(
        {"entry_long": et.hour == 10, "entry_short": False}, index=df.index
    )
    tradable = VectorizedBacktester(_INST).run(df, tradable_signals, tp_ticks=4, sl_ticks=16)
    assert len(tradable) >= 1
