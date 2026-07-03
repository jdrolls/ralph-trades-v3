"""Coverage guard for rebacktest_winners (issue #822).

A `--winner-id` run on ralph-discovery once loaded a 2-day live-stub parquet
(2,815 rows) instead of the stitched full history and wrote a junk 311-trade run
OVER runs.raw_results. The guard refuses to score/write when the loaded frame
covers < MIN_COVERAGE_DAYS. These tests pin the span measurement and the skip
without needing a DB or real price data.
"""
from __future__ import annotations

import pandas as pd
import pytest

# The module inserts engine/src onto sys.path at import time (mirrors #855 test).
from scripts.rebacktest_winners import (
    _loaded_coverage_days,
    MIN_COVERAGE_DAYS,
    run_backtest_for_winner,
)
import scripts.rebacktest_winners as rbw


def _df_days(days: int, rows: int = 200) -> pd.DataFrame:
    """A DatetimeIndex-ed OHLC frame spanning exactly `days` calendar days."""
    end = pd.Timestamp("2026-01-01") + pd.Timedelta(days=days)
    idx = pd.date_range("2026-01-01", end, periods=rows)
    return pd.DataFrame(
        {"Open": range(rows), "High": range(rows), "Low": range(rows), "Close": range(rows)},
        index=idx,
    )


class _StubLoader:
    def __init__(self, df):
        self._df = df

    def get_data(self, symbol):  # noqa: D401 - matches DataLoader.get_data signature
        return self._df


# --------------------------- span measurement ---------------------------

def test_coverage_days_from_datetimeindex():
    assert _loaded_coverage_days(_df_days(2)) == 2
    assert _loaded_coverage_days(_df_days(90)) == 90


def test_coverage_days_from_timestamp_column():
    # RangeIndex (numeric) -> must fall back to the datetime column, NOT misread
    # the integer index as epoch-nanoseconds.
    df = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=3, freq="30D")})
    assert _loaded_coverage_days(df) == 60


def test_coverage_days_numeric_index_not_misread_as_epoch():
    # A numeric index with no datetime column is UNMEASURABLE, not ~0 days.
    df = pd.DataFrame({"x": [1, 2, 3]})
    assert _loaded_coverage_days(df) is None


# ------------------------------ the guard ------------------------------

def test_guard_skips_short_cache(monkeypatch):
    """A sub-threshold span returns None BEFORE any strategy/backtest work."""
    def _tripwire(*_a, **_k):
        raise AssertionError("reached strategy lookup despite short-cache guard")

    monkeypatch.setattr(rbw, "get_strategy_module", _tripwire)
    short = _df_days(2)  # 2 days < MIN_COVERAGE_DAYS (default 30)
    assert MIN_COVERAGE_DAYS >= 3
    out = run_backtest_for_winner("w1", "r1", "trend", "ES.v.0", {}, _StubLoader(short))
    assert out is None


def test_guard_allows_measurable_long_cache(monkeypatch):
    """A span >= threshold passes the guard (reaches strategy lookup)."""
    reached = {"strategy": False}

    def _stub_strategy(*_a, **_k):
        reached["strategy"] = True
        return None  # -> function returns None via strategy_not_found, past the guard

    monkeypatch.setattr(rbw, "get_strategy_module", _stub_strategy)
    out = run_backtest_for_winner("w1", "r1", "trend", "ES.v.0", {}, _StubLoader(_df_days(90)))
    assert reached["strategy"] is True
    assert out is None


def test_guard_fails_open_on_unmeasurable(monkeypatch):
    """An unmeasurable frame must NOT be blocked by the guard (fail-open)."""
    reached = {"strategy": False}

    def _stub_strategy(*_a, **_k):
        reached["strategy"] = True
        return None

    monkeypatch.setattr(rbw, "get_strategy_module", _stub_strategy)
    df = pd.DataFrame({"Open": [1, 2, 3], "High": [1, 2, 3], "Low": [1, 2, 3], "Close": [1, 2, 3]})
    out = run_backtest_for_winner("w1", "r1", "trend", "ES.v.0", {}, _StubLoader(df))
    assert reached["strategy"] is True  # passed the coverage guard (not blocked)
    assert out is None
