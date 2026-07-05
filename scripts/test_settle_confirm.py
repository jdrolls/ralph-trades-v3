#!/usr/bin/env python3
"""Deterministic unit tests for scripts/settle_confirm.py (issue #535 Phase 5).

No IBKR dependency: exercises the pure decision core (expected_session_close_et,
_et_date_slice, evaluate_settlement) against hand-built UTC-indexed frames.

The completeness tests deliberately include the useRTH=False reality: the ET
calendar date carries the NEXT session's evening-reopen bars, so an interior
afternoon truncation with evening bars present must hard-FAIL, while a shortfall
with NO evening reopen (Fri / pre-holiday / early-close) is an advisory WARN.

Run on dora's real py3.12 engine venv (the Mac venv is dead):
    python -m pytest scripts/test_settle_confirm.py -p no:cacheprovider -q
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settle_confirm as sc  # noqa: E402

UTC = timezone.utc


def _mk(rows: list[tuple[str, float, float, float, float, int]]) -> pd.DataFrame:
    """Build a UTC-indexed OHLCV frame. rows = [(utc_iso, o,h,l,c,v), ...]."""
    if not rows:
        return pd.DataFrame(columns=sc._OHLCV)
    idx = pd.to_datetime([r[0] for r in rows], utc=True)
    df = pd.DataFrame(
        {
            "Open": [r[1] for r in rows],
            "High": [r[2] for r in rows],
            "Low": [r[3] for r in rows],
            "Close": [r[4] for r in rows],
            "Volume": [r[5] for r in rows],
        },
        index=idx,
    )
    df.sort_index(inplace=True)
    return df


# A normal (non-early-close) EDT trading day. 16:59 ET == 20:59 UTC (UTC-4);
# 17:00 EDT day-session halt == 21:00 UTC; 18:30 EDT evening reopen == 22:30 UTC.
D_NORMAL = date(2026, 7, 6)  # Monday
# An early-close date in loader.HOLIDAY_EARLY_CLOSES -> 13:00 ET == 17:00 UTC.
D_EARLY = date(2026, 7, 2)


def _complete_day(price: float = 100.0) -> pd.DataFrame:
    # A realistic Mon-Thu full day: morning RTH + day-session close bar (17:00
    # EDT, >= the 16:59 ET close) + an evening-reopen bar (18:30 EDT).
    return _mk([
        ("2026-07-06T13:30:00Z", price, price, price, price, 10),   # 09:30 EDT
        ("2026-07-06T20:00:00Z", price, price, price, price, 20),   # 16:00 EDT
        ("2026-07-06T21:00:00Z", price, price, price, price, 30),   # 17:00 EDT (day close)
        ("2026-07-06T22:30:00Z", price, price, price, price, 40),   # 18:30 EDT (evening reopen)
    ])


# --- expected_session_close_et ---------------------------------------------

def test_close_default_is_1659_et():
    assert sc.expected_session_close_et(D_NORMAL) == dtime(16, 59)


def test_close_honors_early_close_date():
    assert sc.expected_session_close_et(D_EARLY) == dtime(13, 0)


# --- _et_date_slice tz correctness (EDT + EST) -----------------------------

def test_et_date_slice_maps_utc_to_correct_et_calendar_date_edt():
    df = _mk([
        ("2026-07-06T03:00:00Z", 1, 1, 1, 1, 1),  # 2026-07-05 23:00 EDT -> ET 07-05
        ("2026-07-06T13:30:00Z", 2, 2, 2, 2, 2),  # 2026-07-06 09:30 EDT -> ET 07-06
        ("2026-07-07T02:00:00Z", 3, 3, 3, 3, 3),  # 2026-07-06 22:00 EDT -> ET 07-06
    ])
    got = sc._et_date_slice(df, D_NORMAL)
    assert len(got) == 2  # the 07-05 bar is excluded, both 07-06 bars kept


def test_et_date_slice_est_winter():
    # January = EST (UTC-5). 09:30 EST == 14:30 UTC; 21:00 EST == 02:00 UTC next.
    df = _mk([
        ("2026-01-06T02:00:00Z", 1, 1, 1, 1, 1),  # 2026-01-05 21:00 EST -> ET 01-05
        ("2026-01-06T14:30:00Z", 2, 2, 2, 2, 2),  # 2026-01-06 09:30 EST -> ET 01-06
    ])
    got = sc._et_date_slice(df, date(2026, 1, 6))
    assert len(got) == 1


# --- happy path ------------------------------------------------------------

def test_settled_and_complete_passes():
    a = _complete_day(); b = _complete_day()
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b)
    assert v.passed is True
    assert v.reason == "settled"
    assert v.stable and v.complete


# --- INTERIOR TRUNCATION WITH EVENING PRESENT -> hard FAIL ------------------
# (the Engineer-HIGH / Forge-MED bug: evening bars must NOT satisfy completeness)

def test_interior_truncation_with_evening_present_fails():
    trunc = _mk([
        ("2026-07-06T13:30:00Z", 100, 100, 100, 100, 10),  # 09:30 EDT
        ("2026-07-06T18:00:00Z", 100, 100, 100, 100, 20),  # 14:00 EDT (afternoon cut, no 16:59)
        ("2026-07-06T22:30:00Z", 100, 100, 100, 100, 40),  # 18:30 EDT (evening reopen present)
    ])
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", trunc, trunc.copy())
    assert v.stable is True          # bars themselves are stable
    assert v.complete is False       # day session did not reach 16:59
    assert v.passed is False         # evening present -> truncation is FATAL
    assert v.reason == "incomplete_session"
    assert any("day_session_short" in d for d in v.details)


# --- SHORTFALL WITHOUT EVENING -> advisory WARN (Fri / early-close) ---------

def test_truncation_without_evening_is_warn_not_fail():
    # No evening-reopen bars: cannot distinguish truncation from a legit
    # Friday/pre-holiday/early-close short session -> WARN, stability governs.
    short = _mk([
        ("2026-07-06T13:30:00Z", 100, 100, 100, 100, 10),  # 09:30 EDT
        ("2026-07-06T18:00:00Z", 100, 100, 100, 100, 20),  # 14:00 EDT (no evening)
    ])
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", short, short.copy())
    assert v.complete is False
    assert v.passed is True           # not fatal (no evening reopen)
    assert v.reason == "settled"
    assert any("completeness_indeterminate" in d for d in v.details)


# --- COMPLETE-but-UNSTABLE: value revision ---------------------------------

def test_complete_but_value_revised_fails_unstable():
    a = _complete_day(100.0)
    b = _complete_day(100.0)
    # revise the close of the 16:00 EDT bar in fetch b (a late print)
    b.iloc[1, b.columns.get_loc("Close")] = 100.25
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b)
    assert v.complete is True
    assert v.stable is False
    assert v.passed is False
    assert v.reason == "unstable_bars"
    assert any("ohlcv_values_changed" in d for d in v.details)


# --- COMPLETE-but-UNSTABLE: a bar appears between fetches -------------------

def test_complete_but_bar_appears_fails_unstable():
    a = _complete_day(100.0)
    b = _complete_day(100.0)
    extra = _mk([("2026-07-06T21:01:00Z", 100, 100, 100, 100, 5)])  # 17:01 EDT
    b = pd.concat([b, extra]).sort_index()
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b)
    assert v.stable is False
    assert v.passed is False
    assert v.reason == "unstable_bars"


# --- early-close date completeness -----------------------------------------

def test_early_close_complete_at_1300_et_passes():
    a = _mk([
        ("2026-07-02T13:30:00Z", 100, 100, 100, 100, 10),  # 09:30 EDT
        ("2026-07-02T17:05:00Z", 100, 100, 100, 100, 20),  # 13:05 EDT (>= 13:00 close)
        ("2026-07-02T22:30:00Z", 100, 100, 100, 100, 40),  # 18:30 EDT (evening reopen)
    ])
    v = sc.evaluate_settlement(D_EARLY, "ES.v.0", a, a.copy())
    assert v.complete is True and v.passed is True


def test_early_close_truncated_before_1300_with_evening_fails():
    a = _mk([
        ("2026-07-02T13:30:00Z", 100, 100, 100, 100, 10),  # 09:30 EDT
        ("2026-07-02T16:00:00Z", 100, 100, 100, 100, 20),  # 12:00 EDT (< 13:00 close)
        ("2026-07-02T22:30:00Z", 100, 100, 100, 100, 40),  # 18:30 EDT (evening reopen present)
    ])
    v = sc.evaluate_settlement(D_EARLY, "ES.v.0", a, a.copy())
    assert v.complete is False and v.reason == "incomplete_session" and v.passed is False


# --- missing date ----------------------------------------------------------

def test_missing_date_fails():
    other = _mk([("2026-07-01T13:30:00Z", 100, 100, 100, 100, 10)])  # 06-30..07-01
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", other, other.copy())
    assert v.passed is False
    assert v.reason == "missing_date_bars"


# --- cache-check axis ------------------------------------------------------

def test_cache_consistent_passes():
    a = _complete_day(); b = _complete_day(); cache = _complete_day()
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b, cache_df=cache)
    assert v.cache_consistent is True and v.passed is True


def test_cache_mismatch_fails_even_when_stable_and_complete():
    a = _complete_day(); b = _complete_day()
    cache = _complete_day()
    cache.iloc[0, cache.columns.get_loc("Close")] = 99.5  # stale/truncated cache value
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b, cache_df=cache)
    assert v.stable is True and v.complete is True
    assert v.cache_consistent is False
    assert v.passed is False
    assert v.reason == "cache_mismatch"


def test_cache_requested_but_missing_fails():
    # --cache-check asked for, but the on-disk parquet was missing/unreadable
    # (cache_df is None). Must FAIL, not silently skip to PASS.
    a = _complete_day(); b = _complete_day()
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b, cache_df=None, cache_requested=True)
    assert v.stable is True and v.complete is True
    assert v.cache_consistent is False
    assert v.passed is False
    assert v.reason == "cache_mismatch"
    assert any("cache_unreadable" in d for d in v.details)


# --- NaN-aware stability compare -------------------------------------------

def test_identical_frames_with_nan_are_stable():
    import numpy as np
    a = _complete_day()
    a.iloc[0, a.columns.get_loc("Volume")] = np.nan
    b = a.copy()
    v = sc.evaluate_settlement(D_NORMAL, "ES.v.0", a, b)
    assert v.stable is True  # NaN == NaN under equal_nan, not a spurious change


# --- main() guards ---------------------------------------------------------

def test_empty_instruments_exits_nonzero_without_ibkr():
    # Returns before any IBKR connection; a misconfig must not look green.
    rc = sc.main(["--instruments", ""])
    assert rc == 2


# --- most_recent_completed_trading_day -------------------------------------

def test_most_recent_completed_is_prior_trading_day_pinned():
    # A Monday 10:00 UTC -> most recent completed CME day is Friday 2026-07-03.
    monday = datetime(2026, 7, 6, 10, 0, tzinfo=UTC)
    d = sc.most_recent_completed_trading_day(monday)
    assert d == date(2026, 7, 3)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-p", "no:cacheprovider", "-q"]))
