"""Tests for news_exposure module."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.core.news_exposure import (
    compute_news_exposure,
    filter_trades_by_lockout,
)

UTC = ZoneInfo("UTC")
ET = ZoneInfo("America/New_York")


def _trades(rows: list[tuple[datetime, float]]) -> pd.DataFrame:
    """Build a trades_df from list of (close_dt, profit) tuples."""
    return pd.DataFrame(
        {
            "CloseTime": [r[0] for r in rows],
            "Profit": [r[1] for r in rows],
        }
    )


def test_compute_no_trades_returns_zero() -> None:
    """Empty DataFrame returns zero exposure and news_safe=True."""
    df = pd.DataFrame({"CloseTime": [], "Profit": []})
    out = compute_news_exposure(df, "bulenox")
    assert out["n_trades_total"] == 0
    assert out["n_trades_in_lockout"] == 0
    assert out["pct_pnl_in_lockout"] == 0.0
    assert out["dollars_in_lockout"] == 0.0
    assert out["news_safe"] is True


def test_compute_unknown_firm_returns_no_exposure() -> None:
    """Firms with no calendar treat all trades as out-of-lockout."""
    df = _trades([(datetime(2026, 5, 6, 14, 30, tzinfo=ET), 100.0)])
    out = compute_news_exposure(df, "apex")
    assert out["n_trades_total"] == 1
    assert out["n_trades_in_lockout"] == 0
    assert out["pct_pnl_in_lockout"] == 0.0
    assert out["news_safe"] is True


def test_compute_one_trade_in_fomc_window() -> None:
    """A trade closed inside FOMC window contributes to lockout exposure."""
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), 200.0),
            (datetime(2026, 5, 8, 10, 0, tzinfo=ET), 800.0),
        ]
    )
    out = compute_news_exposure(df, "bulenox")
    assert out["n_trades_total"] == 2
    assert out["n_trades_in_lockout"] == 1
    assert out["dollars_in_lockout"] == 200.0
    assert out["pct_pnl_in_lockout"] == pytest.approx(0.20)
    # Default threshold 0.05; 20% > 5% → not news_safe
    assert out["news_safe"] is False


def test_compute_news_safe_when_under_threshold() -> None:
    """1% lockout exposure < 5% threshold → news_safe."""
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), 10.0),
            (datetime(2026, 5, 8, 10, 0, tzinfo=ET), 990.0),
        ]
    )
    out = compute_news_exposure(df, "bulenox")
    assert out["news_safe"] is True


def test_threshold_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """RALPH_NEWS_EXPOSURE_THRESHOLD env var overrides default."""
    monkeypatch.setenv("RALPH_NEWS_EXPOSURE_THRESHOLD", "0.005")
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), 10.0),
            (datetime(2026, 5, 8, 10, 0, tzinfo=ET), 990.0),
        ]
    )
    out = compute_news_exposure(df, "bulenox")
    # 1% exposure now > 0.5% threshold → not news_safe
    assert out["news_safe"] is False


def test_threshold_env_invalid_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Garbage env var falls back to default 0.05."""
    monkeypatch.setenv("RALPH_NEWS_EXPOSURE_THRESHOLD", "not-a-number")
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), 10.0),
            (datetime(2026, 5, 8, 10, 0, tzinfo=ET), 990.0),
        ]
    )
    out = compute_news_exposure(df, "bulenox")
    # Should use default 0.05 → 1% < 5% → news_safe
    assert out["news_safe"] is True


def test_compute_missing_columns_raises() -> None:
    """Missing required columns raises ValueError."""
    df = pd.DataFrame({"foo": [1], "bar": [2]})
    with pytest.raises(ValueError):
        compute_news_exposure(df, "bulenox")


def test_filter_trades_by_lockout_drops_rows() -> None:
    """filter_trades_by_lockout removes lockout-window rows."""
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), 200.0),  # FOMC — drop
            (datetime(2026, 5, 8, 10, 0, tzinfo=ET), 800.0),  # outside — keep
            (datetime(2026, 5, 14, 8, 32, tzinfo=ET), 100.0),  # CPI — drop
        ]
    )
    filtered = filter_trades_by_lockout(df, "bulenox")
    assert len(filtered) == 1
    assert filtered.iloc[0]["Profit"] == 800.0


def test_filter_trades_unknown_firm_returns_copy() -> None:
    """Unknown firm → return copy of original (no rows dropped)."""
    df = _trades([(datetime(2026, 5, 6, 14, 30, tzinfo=ET), 200.0)])
    filtered = filter_trades_by_lockout(df, "apex")
    assert len(filtered) == 1


def test_filter_trades_empty_df() -> None:
    """Empty df returns empty df."""
    df = pd.DataFrame({"CloseTime": [], "Profit": []})
    filtered = filter_trades_by_lockout(df, "bulenox")
    assert filtered.empty


def test_filter_trades_all_in_lockout_returns_empty() -> None:
    """If all trades are inside lockout, filtered df is empty."""
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), 200.0),
            (datetime(2026, 5, 14, 8, 32, tzinfo=ET), 100.0),
        ]
    )
    filtered = filter_trades_by_lockout(df, "bulenox")
    assert len(filtered) == 0


def test_compute_with_negative_total_profit_marks_news_unsafe() -> None:
    """Negative-edge guard: a losing strategy is never news_safe regardless
    of news exposure share. Without this guard, `pct < threshold` can
    return True for strategies that lose more inside news windows than
    out — exactly the wrong signal for "safe to deploy on Bulenox"."""
    df = _trades(
        [
            (datetime(2026, 5, 6, 14, 30, tzinfo=ET), -50.0),
            (datetime(2026, 5, 8, 10, 0, tzinfo=ET), -50.0),
        ]
    )
    out = compute_news_exposure(df, "bulenox")
    assert out["n_trades_in_lockout"] == 1
    assert out["dollars_in_lockout"] == -50.0
    # Total profit is -100 (net-negative). Even with mathematically-low
    # pct_pnl_in_lockout, news_safe must be False — losing strategies are
    # never "safe" on any prop firm.
    assert out["news_safe"] is False


def test_filter_trades_by_lockout_handles_none_input() -> None:
    """filter_trades_by_lockout(None, ...) must NOT crash on .copy() — it
    returns an empty DataFrame so downstream callers (backtest variant
    runner) can chain transformations without None-checks."""
    out = filter_trades_by_lockout(None, "bulenox")
    assert isinstance(out, pd.DataFrame)
    assert out.empty
