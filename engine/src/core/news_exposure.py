"""
News exposure analysis — V4.1.33.

Computes the share of a strategy's profit attributable to trades closed
inside a firm's news-lockout window. Used by the firm scorer to mark
strategies as `news_safe` and by the Bulenox backtest variant to filter
out lockout-window trades.

For Bulenox specifically, lockout-window trades the executor would now
suppress are subtracted from the live edge, so scoring should reflect
what the strategy can actually earn under that firm-side rule.
"""
from __future__ import annotations

import logging
import math
import os
from typing import Any

import pandas as pd

from src.core.firm_news_calendar import all_windows_for, get_active_window

log = logging.getLogger(__name__)

_DEFAULT_THRESHOLD = 0.05


def _resolve_threshold() -> float:
    """Resolve the news-safe threshold from environment or default."""
    raw = os.environ.get("RALPH_NEWS_EXPOSURE_THRESHOLD")
    if raw is None or raw.strip() == "":
        return _DEFAULT_THRESHOLD
    try:
        value = float(raw)
    except ValueError:
        log.warning(
            "invalid_news_exposure_threshold: raw=%r default=%s",
            raw,
            _DEFAULT_THRESHOLD,
        )
        return _DEFAULT_THRESHOLD
    if not math.isfinite(value) or value < 0:
        log.warning(
            "invalid_news_exposure_threshold_range: value=%r default=%s",
            value,
            _DEFAULT_THRESHOLD,
        )
        return _DEFAULT_THRESHOLD
    return value


def _require_trade_columns(trades_df: pd.DataFrame) -> None:
    """Validate the trades DataFrame has the columns this module requires."""
    required = {"CloseTime", "Profit"}
    missing = required.difference(trades_df.columns)
    if missing:
        raise ValueError(
            "trades_df missing required columns: "
            + ", ".join(sorted(missing))
        )


def _normalize_close_times(trades_df: pd.DataFrame) -> pd.Series:
    """Return `CloseTime` values as tz-aware UTC timestamps."""
    return pd.to_datetime(trades_df["CloseTime"], utc=True)


def _default_exposure(n_trades_total: int) -> dict[str, Any]:
    """Return the zero-exposure payload."""
    return {
        "n_trades_total": int(n_trades_total),
        "n_trades_in_lockout": 0,
        "pct_pnl_in_lockout": 0.0,
        "dollars_in_lockout": 0.0,
        "news_safe": True,
    }


def compute_news_exposure(trades_df: pd.DataFrame, firm: str) -> dict[str, Any]:
    """Compute lockout-window exposure for a strategy trade set.

    Returns:
        Dictionary with total trade count, lockout trade count, dollars and
        percent of P&L attributable to lockout windows, and a `news_safe`
        boolean based on `RALPH_NEWS_EXPOSURE_THRESHOLD`.
    """
    threshold = _resolve_threshold()

    if trades_df is None or trades_df.empty:
        return _default_exposure(0)

    _require_trade_columns(trades_df)
    windows = all_windows_for(firm)
    if not windows:
        return _default_exposure(len(trades_df))

    close_utc = _normalize_close_times(trades_df)
    profits = trades_df["Profit"].astype(float)

    n_total = int(len(trades_df))
    n_locked = 0
    dollars_in_lockout = 0.0

    for idx, close_ts in close_utc.items():
        active_window = get_active_window(firm, close_ts.to_pydatetime())
        if active_window is None:
            continue
        n_locked += 1
        dollars_in_lockout += float(profits.loc[idx])

    total_profit = float(profits.sum())
    if total_profit > 0:
        pct = dollars_in_lockout / total_profit
    elif abs(total_profit) < 1e-9:
        pct = 0.0
    else:
        pct = dollars_in_lockout / abs(total_profit)

    # Negative-edge guard (issue #186 follow-up): a strategy whose
    # backtest is net-negative is never "safe to deploy on Bulenox" — it
    # is just losing differently. Without this guard, `pct < threshold`
    # can trip news_safe=True for strategies that lose more inside news
    # windows than out, which is exactly the wrong signal. Mark losing
    # strategies as news-unsafe regardless of news exposure share.
    if total_profit <= 0:
        news_safe = False
    else:
        news_safe = bool(pct < threshold)

    return {
        "n_trades_total": n_total,
        "n_trades_in_lockout": n_locked,
        "pct_pnl_in_lockout": float(pct),
        "dollars_in_lockout": float(dollars_in_lockout),
        "news_safe": news_safe,
    }


def filter_trades_by_lockout(trades_df: pd.DataFrame, firm: str) -> pd.DataFrame:
    """Return a copy of `trades_df` with lockout-window trades removed.

    Edge cases:
        * ``trades_df is None`` → return an empty ``pd.DataFrame``. Callers
          uniformly treat None and empty as "no trades to report" so we
          normalise on the way in rather than crashing on ``None.copy()``.
        * Empty DataFrame → return a fresh copy (preserves index/dtype).
    """
    if trades_df is None:
        return pd.DataFrame()
    if trades_df.empty:
        return trades_df.copy()

    _require_trade_columns(trades_df)
    windows = all_windows_for(firm)
    if not windows:
        return trades_df.copy()

    close_utc = _normalize_close_times(trades_df)
    keep_mask = pd.Series(True, index=trades_df.index, dtype=bool)
    for idx, close_ts in close_utc.items():
        if get_active_window(firm, close_ts.to_pydatetime()) is not None:
            keep_mask.loc[idx] = False
    return trades_df.loc[keep_mask].copy()
