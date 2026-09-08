"""Regression test for issue #538.

`VectorizedBacktester.run` had a legacy session-close fallback (taken whenever the
1m frame lacks the precomputed ``is_session_close`` column — e.g. SI, whose stitched
parquet predates V3.9) that called ``DatetimeIndex.strftime("%Y-%m-%d")`` on the
FULL index. Under pandas 3.0 that strftime costs ~260s on a 1.2M-row tz-aware index,
which is what made ``refresh_winner_scores.py --workers>1`` appear to "hang".

The fix replaces the per-row strftime with integer YYYYMMDD day-codes
(``times_et.year/month/day``), used only to match the ``HOLIDAY_EARLY_CLOSES`` keys.
These tests assert (1) the fallback NEVER calls strftime again, and (2) it produces
session-close flags byte-identical to an independent reference — including holiday
early-close days — and identical to the fast path.

Pollution-immune: several sibling engine tests stub ``sys.modules["pandas"]`` /
``["numpy"]`` with MagicMocks at import time. Under suite collection that would make
the real backtester import a mock. Drop any such stub (numpy before pandas, since
pandas reads numpy at import) before importing the module under test.
"""

from __future__ import annotations

import sys


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas"):  # numpy first — pandas imports it
    _drop_if_mocked(_m)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

import src.backtest.vectorized as V  # noqa: E402
from src.backtest.vectorized import (  # noqa: E402
    EASTERN_TZ,
    HOLIDAY_EARLY_CLOSES,
    SESSION_CLOSE_HOUR,
    SESSION_CLOSE_MINUTE,
    VectorizedBacktester,
)

_INST = {"tick_size": 0.25, "point_value": 20.0, "fee": 4.0}


def _reference_flags(idx_et: pd.DatetimeIndex) -> np.ndarray:
    """Independent (strftime-free, pure-Python) session-close reference."""
    holidays = {
        tuple(int(x) for x in d.split("-")): (h, m)
        for d, (h, m) in HOLIDAY_EARLY_CLOSES.items()
    }
    out = []
    for ts in idx_et:
        ch, cm = holidays.get(
            (ts.year, ts.month, ts.day), (SESSION_CLOSE_HOUR, SESSION_CLOSE_MINUTE)
        )
        out.append((ts.hour > ch) or (ts.hour == ch and ts.minute >= cm))
    return np.array(out, dtype=bool)


def _make_frame(with_column: bool) -> pd.DataFrame:
    # A normal day (2026-12-23) + a HOLIDAY_EARLY_CLOSES day (2026-12-24, 13:00 ET),
    # spanning both close windows. Built in ET, like the data the backtester sees.
    idx = pd.date_range(
        "2026-12-23 09:00", "2026-12-24 22:00", freq="1min", tz=EASTERN_TZ
    )
    df = pd.DataFrame(
        {"Open": 100.0, "High": 100.5, "Low": 99.5, "Close": 100.0, "Volume": 1},
        index=idx,
    )
    if with_column:
        df["is_session_close"] = _reference_flags(idx)
    return df


def _capture_isc(df: pd.DataFrame, monkeypatch, forbid_strftime: bool) -> np.ndarray:
    """Run the backtester with a no-trade numba stub that captures is_session_close_arr."""
    captured: dict = {}

    def fake_equity_path_numba(opens, highs, lows, closes, entry_long, entry_short, is_session_close, *rest):
        captured["isc"] = np.asarray(is_session_close).copy()
        empty_indices = np.array([], dtype=np.int64)
        empty_values = np.array([], dtype=np.float64)
        empty_ambiguous = np.array([], dtype=bool)
        return (
            empty_indices,
            empty_indices,
            empty_indices,
            empty_values,
            empty_values,
            empty_indices,
            empty_values,
            empty_values,
            0,
            empty_values,
            np.array([0], dtype=np.int64),
            empty_ambiguous,
        )

    monkeypatch.setattr(V, "run_backtest_equity_path_numba", fake_equity_path_numba)

    if forbid_strftime:
        def boom(self, *a, **k):  # noqa: ANN001
            raise AssertionError("#538 regression: fallback called DatetimeIndex.strftime")

        monkeypatch.setattr(pd.DatetimeIndex, "strftime", boom, raising=True)

    signals = pd.DataFrame(
        {
            "entry_long": False,
            "entry_short": False,
            "exit_long": False,
            "exit_short": False,
        },
        index=df.index,
    )
    VectorizedBacktester(_INST).run(df, signals, tp_ticks=40, sl_ticks=20)
    assert "isc" in captured, "numba stub was never reached"
    return captured["isc"]


def test_fallback_no_strftime_and_matches_reference(monkeypatch):
    """No is_session_close column → fallback path; must avoid strftime + be correct."""
    df = _make_frame(with_column=False)
    isc = _capture_isc(df, monkeypatch, forbid_strftime=True)
    expected = _reference_flags(df.index)
    assert isc.dtype == np.bool_
    assert np.array_equal(isc, expected), "fallback day-code flags diverge from reference"


def test_fallback_matches_fast_path(monkeypatch):
    """Fallback (computed) must equal the fast path (precomputed column)."""
    fast = _capture_isc(_make_frame(with_column=True), monkeypatch, forbid_strftime=False)
    slow = _capture_isc(_make_frame(with_column=False), monkeypatch, forbid_strftime=True)
    assert np.array_equal(fast, slow)


def test_holiday_early_close_flagged(monkeypatch):
    """The 2026-12-24 13:00 ET early close is flagged; a normal day's 13:00 is not."""
    df = _make_frame(with_column=False)
    isc = pd.Series(_capture_isc(df, monkeypatch, forbid_strftime=True), index=df.index)
    # Holiday early close (2026-12-24, close 13:00 ET)
    assert bool(isc.loc["2026-12-24 13:00"]) is True
    assert bool(isc.loc["2026-12-24 12:59"]) is False
    # Normal day (2026-12-23, close 16:59 ET) — 13:00 is mid-session, 16:59 is close
    assert bool(isc.loc["2026-12-23 13:00"]) is False
    assert bool(isc.loc["2026-12-23 16:59"]) is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
