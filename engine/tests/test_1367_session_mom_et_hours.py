"""#1367 — Session Momentum parameters are ET hours, not UTC hours."""

import numpy as np
import pandas as pd
import pytest

from src.strategies.session_mom import SESSION_TZ, SessionMomentumStrategy, _et_hours


def _breakout_frame():
    """Two UTC days of 1m bars whose ET London windows break above Asian highs."""
    index = pd.date_range("2026-07-01", periods=2 * 24 * 60, freq="1min")
    close = 100.0 + np.arange(len(index), dtype=float) * 0.1
    return pd.DataFrame(
        {
            "Open": close - 0.02,
            "High": close + 0.02,
            "Low": close - 0.04,
            "Close": close,
            "Volume": np.full(len(index), 1000.0),
        },
        index=index,
    )


def _params(london_start):
    return {
        "asian_start": 22,
        "london_start": london_start,
        "entry_window_min": 90,
    }


def test_et_hours_converts_utc_index():
    summer = pd.DatetimeIndex(["2026-07-01 07:00:00"])
    winter = pd.DatetimeIndex(["2026-01-01 08:00:00"])

    assert _et_hours(summer).tolist() == [3]
    assert _et_hours(winter).tolist() == [3]


def test_et_hours_accepts_tz_aware_index():
    naive_utc = pd.DatetimeIndex(["2026-07-01 07:00:00"])
    aware_utc = naive_utc.tz_localize("UTC")

    np.testing.assert_array_equal(_et_hours(aware_utc), _et_hours(naive_utc))


@pytest.mark.parametrize("london_start", [2, 3, 4])
def test_london_window_lands_in_reachable_band(london_start):
    frame = _breakout_frame()
    signals = SessionMomentumStrategy().generate_signals(frame, _params(london_start))
    entry_mask = signals[["entry_long", "entry_short"]].to_numpy().any(axis=1)

    assert entry_mask.any(), "synthetic breakout frame must produce an entry signal"
    entry_times_et = pd.DatetimeIndex(frame.index[entry_mask]).tz_localize("UTC").tz_convert(
        SESSION_TZ
    )
    assert (entry_times_et.hour < 16).all()


@pytest.mark.parametrize("london_start", [2, 3, 4])
def test_signals_are_non_empty_for_each_legal_london_start(london_start):
    signals = SessionMomentumStrategy().generate_signals(
        _breakout_frame(), _params(london_start)
    )

    assert signals[["entry_long", "entry_short"]].to_numpy().any()
