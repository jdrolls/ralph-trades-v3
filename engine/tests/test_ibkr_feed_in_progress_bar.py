"""Tests for issue #243: IBKR feed must exclude the in-progress 1m bar.

The phantom-trade bug (Strategy 89 / bb_squeeze ES.v.0, 2026-05-14 16:33:51 UTC)
came from ``IBKRFeed.get_bars()`` returning the partially-built 1m bar as the
last entry of the buffer. When the live executor resampled those 1m bars to 5m,
the latest 5m bar was a partial bar (e.g. only 4 of 5 expected 1m bars present)
whose OHLC values fluctuated tick-by-tick. A partial 5m bar with an early-in-bar
spike below the lower Bollinger band produced an ``entry_short`` signal that
disappeared once the bar completed (because the bar's final close had recovered
above the band). The backtester only ever sees completed bars, so this is pure
live-vs-backtest divergence — a textbook execution-fidelity failure.

The fix in ``IBKRFeed.get_bars()`` drops the trailing in-progress bar by default.
A 1m bar timestamped ``T`` is considered complete once wall-clock UTC ≥ T+60s
(tightened by issue #2083: a trailing bar with no successor needs T+60s+grace).
Callers can opt back in with ``include_in_progress=True`` (currently no caller
does — all paths benefit from completed-bars-only semantics).
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd

from src.tradovate import ibkr_feed as ibkr_feed_module
from src.tradovate.ibkr_feed import IBKRFeed


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _make_bar_dict(ts: datetime, close: float = 100.0) -> dict:
    """Build the internal bar-dict shape that _bar_to_dict produces."""
    return {
        "timestamp": ts,
        "open": close - 0.25,
        "high": close + 0.25,
        "low": close - 0.50,
        "close": close,
        "volume": 1000,
    }


def _make_feed_with_bars(instrument_id: str, timestamps: list[datetime]) -> IBKRFeed:
    """Construct a feed and seed its internal buffer with the given timestamps."""
    feed = IBKRFeed()
    feed._bars[instrument_id] = [
        _make_bar_dict(ts, close=100.0 + i * 0.25) for i, ts in enumerate(timestamps)
    ]
    return feed


# --------------------------------------------------------------------------
# Issue #243 — the in-progress bar must be excluded by default
# --------------------------------------------------------------------------


def test_in_progress_bar_excluded_by_default():
    """``get_bars()`` MUST drop the last bar if its timestamp is in the current minute.

    Scenario: buffer ends at 16:30 UTC; wall-clock is 16:30:48 UTC (48 seconds
    into the 16:30 minute). The 16:30 bar is in-progress and must not appear in
    the returned DataFrame — only the completed 16:29 bar and earlier should
    be visible.
    """
    timestamps = [
        datetime(2026, 5, 14, 16, 25),
        datetime(2026, 5, 14, 16, 26),
        datetime(2026, 5, 14, 16, 27),
        datetime(2026, 5, 14, 16, 28),
        datetime(2026, 5, 14, 16, 29),
        datetime(2026, 5, 14, 16, 30),  # ← in progress at wall-clock 16:30:48
    ]
    feed = _make_feed_with_bars("ES.v.0", timestamps)

    now = datetime(2026, 5, 14, 16, 30, 48, tzinfo=timezone.utc)
    with patch.object(ibkr_feed_module, "datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        df = feed.get_bars("ES.v.0", limit=10)

    assert len(df) == 5, f"expected 5 completed bars, got {len(df)}: {list(df.index)}"
    assert df.index[-1] == datetime(2026, 5, 14, 16, 29), (
        f"latest bar should be the completed 16:29 bar, got {df.index[-1]}"
    )
    assert datetime(2026, 5, 14, 16, 30) not in df.index, (
        "in-progress 16:30 bar leaked into get_bars output"
    )


def test_completed_last_bar_included():
    """If the last bar's minute is fully past, it is a completed bar and stays.

    Scenario: buffer ends at 16:30 UTC; wall-clock is 16:31:11 UTC. With no
    successor bar appended, issue #2083 requires T+60s+grace (default 10s)
    before the trailing bar counts as final; 71s have elapsed, so the 16:30
    bar must appear in the output. (Pre-#2083 this used 16:31:05 — 5s past
    the minute is now still provisional; see test_2083_ibkr_final_bar.py.)
    """
    timestamps = [
        datetime(2026, 5, 14, 16, 28),
        datetime(2026, 5, 14, 16, 29),
        datetime(2026, 5, 14, 16, 30),
    ]
    feed = _make_feed_with_bars("ES.v.0", timestamps)

    now = datetime(2026, 5, 14, 16, 31, 11, tzinfo=timezone.utc)
    with patch.object(ibkr_feed_module, "datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        df = feed.get_bars("ES.v.0", limit=10)

    assert len(df) == 3, f"expected all 3 completed bars, got {len(df)}"
    assert df.index[-1] == datetime(2026, 5, 14, 16, 30)


def test_include_in_progress_opt_in():
    """``include_in_progress=True`` returns the in-progress bar (no exclusion)."""
    timestamps = [
        datetime(2026, 5, 14, 16, 29),
        datetime(2026, 5, 14, 16, 30),  # in progress
    ]
    feed = _make_feed_with_bars("ES.v.0", timestamps)

    now = datetime(2026, 5, 14, 16, 30, 48, tzinfo=timezone.utc)
    with patch.object(ibkr_feed_module, "datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        df = feed.get_bars("ES.v.0", limit=10, include_in_progress=True)

    assert len(df) == 2, "include_in_progress=True must return all bars including partial"
    assert df.index[-1] == datetime(2026, 5, 14, 16, 30)


def test_limit_does_not_double_count_dropped_bar():
    """``limit=N`` must return N COMPLETED bars, not N including the dropped partial.

    Regression guard: a naive fix that slices ``bars[-limit:]`` first and THEN
    drops the in-progress bar would silently return N-1 completed bars when
    a partial bar exists. The fix slices AFTER exclusion.
    """
    # Seed with 6 completed bars + 1 in-progress.
    completed = [datetime(2026, 5, 14, 16, 25 + i) for i in range(6)]  # 16:25-16:30
    in_progress = datetime(2026, 5, 14, 16, 31)
    feed = _make_feed_with_bars("ES.v.0", completed + [in_progress])

    now = datetime(2026, 5, 14, 16, 31, 30, tzinfo=timezone.utc)
    with patch.object(ibkr_feed_module, "datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        df = feed.get_bars("ES.v.0", limit=5)

    assert len(df) == 5, (
        f"limit=5 must return 5 completed bars, got {len(df)}. "
        "If 4: the in-progress drop happened AFTER the limit slice (bug)."
    )
    assert in_progress not in df.index
    # Should be the 5 newest completed bars: 16:26-16:30.
    assert df.index[0] == datetime(2026, 5, 14, 16, 26)
    assert df.index[-1] == datetime(2026, 5, 14, 16, 30)


def test_empty_buffer_returns_empty_df():
    """No bars buffered → empty DataFrame (no crash)."""
    feed = IBKRFeed()
    df = feed.get_bars("ES.v.0", limit=10)
    assert df.empty


def test_only_in_progress_bar_returns_empty_df():
    """Buffer contains only an in-progress bar → empty DataFrame (no crash)."""
    feed = _make_feed_with_bars("ES.v.0", [datetime(2026, 5, 14, 16, 30)])
    now = datetime(2026, 5, 14, 16, 30, 10, tzinfo=timezone.utc)
    with patch.object(ibkr_feed_module, "datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        df = feed.get_bars("ES.v.0", limit=10)
    assert df.empty, "single in-progress bar must be dropped, yielding empty DataFrame"


# --------------------------------------------------------------------------
# Phantom-trade regression — direct reproduction of the 2026-05-14 incident
# --------------------------------------------------------------------------


def test_phantom_trade_5m_resample_regression():
    """End-to-end regression of issue #243's exact failure mode.

    Reconstructs the 2026-05-14 16:33:48 UTC moment for ES.v.0:
    - 1m bars 16:28, 16:29, 16:30, 16:31, 16:32, 16:33 are buffered.
    - 16:33 is the in-progress bar.
    - Resampling 1m → 5m with the in-progress bar PRESENT yields a partial 5m
      bar labelled 16:30 with close=7519.75 (the partial 16:33 close).
    - Resampling AFTER excluding the in-progress 16:33 bar yields a 5m bar
      labelled 16:30 with close=7523.25 (the completed 16:32 close, no 16:33).
    - The first variant breaches a hypothetical lower band at 7520.46 (BUG).
    - The second variant does not (FIX).
    """
    # Real 1m bar data from production at 16:33:48 UTC on 2026-05-14.
    bar_data = [
        # (timestamp, open, high, low, close, volume)
        (datetime(2026, 5, 14, 16, 28), 7527.75, 7527.75, 7525.00, 7525.75, 3465),
        (datetime(2026, 5, 14, 16, 29), 7526.00, 7526.00, 7522.75, 7524.25, 4901),
        (datetime(2026, 5, 14, 16, 30), 7524.50, 7527.00, 7523.75, 7526.50, 3672),
        (datetime(2026, 5, 14, 16, 31), 7526.50, 7527.00, 7525.00, 7525.75, 2346),
        (datetime(2026, 5, 14, 16, 32), 7525.75, 7526.25, 7523.25, 7523.25, 2993),
        (datetime(2026, 5, 14, 16, 33), 7523.25, 7523.50, 7519.75, 7519.75, 6297),  # IN PROGRESS
    ]

    feed = IBKRFeed()
    feed._bars["ES.v.0"] = [
        {
            "timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v,
        }
        for ts, o, h, l, c, v in bar_data
    ]

    # Wall-clock at the moment of the phantom trade: 16:33:48 UTC.
    now = datetime(2026, 5, 14, 16, 33, 48, tzinfo=timezone.utc)
    with patch.object(ibkr_feed_module, "datetime") as mock_dt:
        mock_dt.now.return_value = now
        mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

        # Fix path: default exclusion of in-progress bar.
        df_fixed = feed.get_bars("ES.v.0", limit=100)
        # Bug path: include in-progress.
        df_bug = feed.get_bars("ES.v.0", limit=100, include_in_progress=True)

    # Fixed: 5 completed 1m bars (16:28-16:32). In-progress 16:33 excluded.
    assert len(df_fixed) == 5
    assert df_fixed.index[-1] == datetime(2026, 5, 14, 16, 32)
    assert datetime(2026, 5, 14, 16, 33) not in df_fixed.index

    # Bug: 6 bars including the partial 16:33.
    assert len(df_bug) == 6
    assert df_bug.index[-1] == datetime(2026, 5, 14, 16, 33)

    # Resample both to 5m and compare the 16:30 5m bar's close.
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    fixed_5m = df_fixed.resample("5min").agg(agg).dropna()
    bug_5m = df_bug.resample("5min").agg(agg).dropna()

    # 5m bar labelled 16:30 covers 1m bars 16:30, 16:31, 16:32 (fixed) or
    # 16:30, 16:31, 16:32, 16:33 (bug).
    fixed_close = fixed_5m.loc[pd.Timestamp("2026-05-14 16:30:00"), "Close"]
    bug_close = bug_5m.loc[pd.Timestamp("2026-05-14 16:30:00"), "Close"]

    # The fix returns the 16:32 close (last completed bar); the bug returns the
    # partial 16:33 close.
    assert fixed_close == 7523.25, (
        f"fixed 5m close should be 7523.25 (16:32 close, no partial); got {fixed_close}"
    )
    assert bug_close == 7519.75, (
        f"buggy 5m close should be 7519.75 (partial 16:33 close); got {bug_close}"
    )

    # The bug variant has a $3.50 lower close — enough to breach a Bollinger
    # lower band sitting at $7520.46 and emit a phantom entry_short signal.
    # The fix variant does not.
    HYPOTHETICAL_LOWER_BAND = 7520.46  # actual lower band on 2026-05-14 16:30 5m bar
    assert bug_close < HYPOTHETICAL_LOWER_BAND, (
        "bug repro precondition: partial-bar close should breach lower band"
    )
    assert fixed_close > HYPOTHETICAL_LOWER_BAND, (
        "fix postcondition: completed-bar close must NOT breach the band — "
        "this is the regression guard for the entire bug class."
    )
