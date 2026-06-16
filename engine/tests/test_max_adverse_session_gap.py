"""Tests for the Gate E (#637) gap-sim producer `max_adverse_session_gap_ticks`.

The producer measures the worst historical adverse price gap (in TICKS) across session
boundaries / overnight halts — the input the held-overnight deploy kill-test consumes.

Pollution-immune (same class as test_session_close_no_strftime.py): several sibling engine
tests stub ``sys.modules["pandas"]`` / ``["numpy"]`` with MagicMocks at import time. Under
suite collection that would make the real backtester import a mock. Drop any such stub
(numpy first — pandas reads numpy at import) before importing the module under test.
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

from src.backtest.vectorized import EASTERN_TZ, max_adverse_session_gap_ticks  # noqa: E402

TICK = 0.25


def _intraday_bars(start: str, periods: int, *, base: float = 100.0) -> pd.DataFrame:
    """Continuous 1m bars (no session boundary) — flat OHLC."""
    idx = pd.date_range(start, periods=periods, freq="1min", tz=EASTERN_TZ)
    return pd.DataFrame(
        {"Open": base, "High": base + 0.5, "Low": base - 0.5, "Close": base}, index=idx
    )


def _two_session_frame(gap_ticks: float, *, tick: float = TICK) -> pd.DataFrame:
    """Two 1m sessions separated by an overnight boundary; the second session reopens
    `gap_ticks` ABOVE the first session's last close."""
    base = 100.0
    day1 = pd.date_range("2026-06-15 15:55", periods=5, freq="1min", tz=EASTERN_TZ)
    # Overnight halt (~2h later) then reopen, gapped up by gap_ticks * tick.
    reopen = base + gap_ticks * tick
    day2 = pd.date_range("2026-06-15 18:00", periods=5, freq="1min", tz=EASTERN_TZ)
    idx = day1.append(day2)
    opens = [base] * 5 + [reopen] * 5
    closes = [base] * 5 + [reopen] * 5
    return pd.DataFrame(
        {
            "Open": opens,
            "High": [o + 0.5 for o in opens],
            "Low": [o - 0.5 for o in opens],
            "Close": closes,
        },
        index=idx,
    )


def test_measures_single_overnight_gap_in_ticks() -> None:
    # Reopen 40 ticks above the prior close -> max adverse gap == 40 ticks.
    df = _two_session_frame(40.0)
    assert max_adverse_session_gap_ticks(df, TICK) == 40.0


def test_direction_agnostic_downward_gap() -> None:
    # A downward reopen (gap DOWN) is the adverse case for a long; abs() captures it.
    df = _two_session_frame(-30.0)
    assert max_adverse_session_gap_ticks(df, TICK) == 30.0


def test_takes_max_across_multiple_boundaries() -> None:
    base = 100.0
    s1 = pd.date_range("2026-06-15 15:55", periods=3, freq="1min", tz=EASTERN_TZ)
    s2 = pd.date_range("2026-06-15 18:00", periods=3, freq="1min", tz=EASTERN_TZ)  # +1h05
    s3 = pd.date_range("2026-06-16 18:00", periods=3, freq="1min", tz=EASTERN_TZ)  # next day
    idx = s1.append(s2).append(s3)
    # close at end of s1 = 100; s2 opens at 100 + 8*TICK (gap 8t); s3 opens at
    # s2-close(=100+8*TICK) + 20*TICK (gap 20t) -> max == 20 ticks.
    s2_price = base + 8 * TICK
    s3_price = s2_price + 20 * TICK
    opens = [base] * 3 + [s2_price] * 3 + [s3_price] * 3
    df = pd.DataFrame(
        {"Open": opens, "High": [o + 0.5 for o in opens],
         "Low": [o - 0.5 for o in opens], "Close": opens},
        index=idx,
    )
    assert max_adverse_session_gap_ticks(df, TICK) == 20.0


def test_no_session_boundary_returns_none_failclosed() -> None:
    # Continuous 1m bars (no gap > threshold) -> cannot characterize gap risk -> None.
    df = _intraday_bars("2026-06-15 09:30", 120)
    assert max_adverse_session_gap_ticks(df, TICK) is None


def test_boundary_threshold_respected() -> None:
    # A 10-minute step is NOT a session boundary at the default 20-min threshold -> None;
    # lowering the threshold below 10 detects it.
    base = 100.0
    a = pd.date_range("2026-06-15 09:30", periods=3, freq="1min", tz=EASTERN_TZ)
    b = pd.date_range("2026-06-15 09:42", periods=3, freq="1min", tz=EASTERN_TZ)  # +10min gap
    idx = a.append(b)
    opens = [base] * 3 + [base + 5 * TICK] * 3
    df = pd.DataFrame(
        {"Open": opens, "High": [o + 0.5 for o in opens],
         "Low": [o - 0.5 for o in opens], "Close": opens},
        index=idx,
    )
    assert max_adverse_session_gap_ticks(df, TICK) is None
    assert max_adverse_session_gap_ticks(df, TICK, min_boundary_minutes=5.0) == 5.0


def test_zero_gap_at_boundary_returns_zero() -> None:
    # A real session boundary that reopened EXACTLY at the prior close -> 0.0 (history exists,
    # adequate headroom), distinct from None (no history).
    df = _two_session_frame(0.0)
    assert max_adverse_session_gap_ticks(df, TICK) == 0.0


def test_failcloses_on_too_few_bars() -> None:
    one = _intraday_bars("2026-06-15 09:30", 1)
    assert max_adverse_session_gap_ticks(one, TICK) is None
    empty = _intraday_bars("2026-06-15 09:30", 0)
    assert max_adverse_session_gap_ticks(empty, TICK) is None


def test_failcloses_on_bad_tick_size() -> None:
    df = _two_session_frame(40.0)
    assert max_adverse_session_gap_ticks(df, 0.0) is None
    assert max_adverse_session_gap_ticks(df, -0.25) is None
    assert max_adverse_session_gap_ticks(df, float("nan")) is None
    assert max_adverse_session_gap_ticks(df, None) is None


def test_failcloses_on_none_and_missing_columns() -> None:
    assert max_adverse_session_gap_ticks(None, TICK) is None
    df = _two_session_frame(40.0).drop(columns=["Open"])
    assert max_adverse_session_gap_ticks(df, TICK) is None


def test_naive_utc_index_is_handled() -> None:
    # Production bars are tz-naive UTC; the boundary detection works on raw intervals so a
    # naive index produces the same result as a tz-aware one.
    df = _two_session_frame(40.0)
    df.index = df.index.tz_convert("UTC").tz_localize(None)
    assert max_adverse_session_gap_ticks(df, TICK) == 40.0


# --- Forge cross-vendor fail-open hardening (PR #640 review) --------------------

def test_partial_nonfinite_boundary_failcloses() -> None:
    # Forge CRITICAL: a frame with TWO detected boundaries where ONE boundary carries a
    # non-finite (NaN) Open must fail-closed (None) — NOT silently drop the bad boundary and
    # return the max of the FINITE survivors (which would under-report gap risk and ADMIT a
    # held seat). Three 1m sessions; boundary 2 reopens with a NaN Open.
    base = 100.0
    s1 = pd.date_range("2026-06-15 15:55", periods=3, freq="1min", tz=EASTERN_TZ)
    s2 = pd.date_range("2026-06-15 18:00", periods=3, freq="1min", tz=EASTERN_TZ)  # boundary 1
    s3 = pd.date_range("2026-06-16 18:00", periods=3, freq="1min", tz=EASTERN_TZ)  # boundary 2
    idx = s1.append(s2).append(s3)
    opens = [base] * 3 + [base + 8 * TICK] * 3 + [float("nan")] * 3  # boundary-2 open is NaN
    df = pd.DataFrame(
        {"Open": opens, "High": [base + 0.5] * 9, "Low": [base - 0.5] * 9,
         "Close": [base] * 3 + [base + 8 * TICK] * 3 + [base + 8 * TICK] * 3},
        index=idx,
    )
    # boundary 1 is a clean 8-tick gap; boundary 2 is non-finite -> the WHOLE result is None.
    assert max_adverse_session_gap_ticks(df, TICK) is None


def _coarse_frame(periods_per_session: int, *, gap_minutes: int | None) -> pd.DataFrame:
    """30-minute bars. If gap_minutes is None -> one continuous session (no boundary);
    else two sessions separated by a gap of gap_minutes, second reopens +40 ticks."""
    base = 100.0
    s1 = pd.date_range("2026-06-15 09:00", periods=periods_per_session, freq="30min", tz=EASTERN_TZ)
    if gap_minutes is None:
        idx = s1
        opens = [base] * len(idx)
        closes = [base] * len(idx)
    else:
        s1_end = s1[-1]
        s2_start = s1_end + pd.Timedelta(minutes=gap_minutes)
        s2 = pd.date_range(s2_start, periods=periods_per_session, freq="30min", tz=EASTERN_TZ)
        idx = s1.append(s2)
        reopen = base + 40 * TICK
        opens = [base] * periods_per_session + [reopen] * periods_per_session
        closes = opens
    return pd.DataFrame(
        {"Open": opens, "High": [o + 0.5 for o in opens],
         "Low": [o - 0.5 for o in opens], "Close": closes},
        index=idx,
    )


def test_coarse_resolution_continuous_frame_failcloses() -> None:
    # Forge HIGH: on 30m bars, a normal 30-min step must NOT read as a session boundary under
    # the default threshold (the resolution-adaptive median*3 = 90-min term binds, not the
    # 20-min floor). A continuous coarse frame -> no boundary -> None (NOT a finite false value).
    df = _coarse_frame(8, gap_minutes=None)
    assert max_adverse_session_gap_ticks(df, TICK) is None


def test_coarse_resolution_real_gap_detected() -> None:
    # The flip side: a 30m frame with a REAL 3-hour overnight gap (180 > 90-min adaptive
    # threshold) IS detected, while the ordinary 30-min steps are not -> 40-tick gap.
    df = _coarse_frame(4, gap_minutes=180)
    assert max_adverse_session_gap_ticks(df, TICK) == 40.0


def test_nondatetime_index_failcloses() -> None:
    # A non-datetime-coercible index (strings) makes pd.DatetimeIndex raise -> fail-closed None
    # rather than propagate the exception.
    df = pd.DataFrame({"Open": [1.0, 2.0], "Close": [1.0, 2.0]}, index=["foo", "bar"])
    assert max_adverse_session_gap_ticks(df, TICK) is None
