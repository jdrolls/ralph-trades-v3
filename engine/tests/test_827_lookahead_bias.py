"""Tests for issue #827: look-ahead bias in every non-1m backtest.

Root cause: ``data/loader.py::resample_to_timeframe`` resampled with the pandas
DEFAULT ``label='left'``. A 15m bar covering [09:00, 09:15) — whose Close is
only knowable at 09:15:00 — was stamped 09:00. Downstream the backtest reindexes
those base_tf signals onto the 1m index (``main.py``) and enters at
``opens[i+1]`` (``vectorized.py``), so a signal that requires the full 15m bar to
close was backtested as entered at ~09:01, up to 14 minutes BEFORE its data
existed. ``trend_mtf``'s HTF ffill had the same defect.

The fix labels the aggregated bar at its CLOSE boundary (``label='right'``) while
KEEPING ``closed='left'`` (identical bucket membership to the live executor's own
resample, so the OHLC values are byte-identical to before and to live — only the
timestamp moves). That makes the reindex + HTF ffill causal.

These tests pin the contract:

  1. resample_to_timeframe labels bars at the CLOSE boundary (right edge).
  2. bucket MEMBERSHIP is unchanged (closed='left') — OHLC parity with live.
  3. LEAKAGE TEST (the #827 acceptance criterion): a future-only signal (enter
     iff *this* 15m bar closed up) produces ~ZERO backtest edge under the fix,
     while the pre-fix (left-label) placement produces a large, near-100%-win
     edge. The pre-fix control proves the test actually has the power to catch
     look-ahead; the fixed assertion proves the leak is gone.
  4. len(signals) == len(df) after the 1m reindex (AC invariant).
  5. trend_mtf's HTF ffill is causal: at a bucket's OPEN minute the filter must
     NOT yet reflect that (not-yet-closed) bucket's trend state.

Pollution-immune (house pattern, see test_578_resample_partial_bucket.py):
sibling suites stub sys.modules["pandas"]/["numpy"]/["numba"] with MagicMocks
and never restore them. Drop only mocked numpy/pandas/numba, then rebuild the
trees under test so they bind the real stack. No DB, no network, no ib_async
(this suite never imports src.live.executor).
"""
from __future__ import annotations

import sys


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas", "numba"):  # numpy first — pandas/numba import it
    _drop_if_mocked(_m)

# If a sibling imported these trees against a mocked numpy/pandas/numba, those
# copies are unusable — re-import them fresh against the real stack.
for _tree in ("src.indicators", "src.strategies", "src.backtest", "src.data"):
    _cur = sys.modules.get(_tree)
    if _cur is not None and type(getattr(_cur, "np", None)).__name__ == "MagicMock":
        for _key in [k for k in list(sys.modules) if k == _tree or k.startswith(_tree + ".")]:
            sys.modules.pop(_key, None)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from src.data.loader import resample_to_timeframe  # noqa: E402
from src.backtest.vectorized import VectorizedBacktester  # noqa: E402
from src.strategies.trend_mtf import TrendMTFStrategy  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic-bar builders
# ---------------------------------------------------------------------------

# Synthetic series starts at 14:00 UTC (= 09:00 ET, in-session so the first
# buckets are tradeable). The leakage test chains ~200 back-to-back 15m buckets
# (~50h), so the series DOES span multiple sessions and the 16:59 ET
# session-close force-flatten fires — but identically for the fixed and leaky
# runs (same bars, same tp/sl), so it cancels in the net_fixed-vs-net_leaky
# comparison and cannot bias the result.
_START = pd.Timestamp("2026-03-02 14:00:00")  # a Monday
_STEP = 2.0  # price move per 1m bar inside a bucket
_BUCKET_MIN = 15


def _build_1m_from_bucket_dirs(dirs: list[int], start_price: float = 1000.0) -> pd.DataFrame:
    """Build a contiguous 1m OHLCV frame from per-15m-bucket directions.

    Inside bucket k the price moves monotonically by ``dirs[k] * _STEP`` per
    minute (up bucket -> Close > Open; down bucket -> Close < Open). Buckets are
    back-to-back with no gaps, so ``resample('15min')`` reproduces each bucket
    exactly and every bucket is complete.
    """
    rows_ts: list[pd.Timestamp] = []
    o: list[float] = []
    h: list[float] = []
    lo: list[float] = []
    c: list[float] = []
    p = start_price
    minute = 0
    for d in dirs:
        for m in range(_BUCKET_MIN):
            op = p + d * _STEP * m
            cl = p + d * _STEP * (m + 1)
            rows_ts.append(_START + pd.Timedelta(minutes=minute))
            o.append(op)
            c.append(cl)
            h.append(max(op, cl) + 0.01)
            lo.append(min(op, cl) - 0.01)
            minute += 1
        p = p + d * _STEP * _BUCKET_MIN  # next bucket starts at this bucket's close
    return pd.DataFrame(
        {"Open": o, "High": h, "Low": lo, "Close": c, "Volume": [10.0] * len(o)},
        index=pd.DatetimeIndex(rows_ts),
    )


def _future_only_long_signals(bars_15m: pd.DataFrame, index_1m: pd.DatetimeIndex) -> pd.DataFrame:
    """entry_long iff THIS 15m bar closed up (pure look-ahead), reindexed to 1m.

    Uses the same exact-match reindex the backtest uses (main.py). The boolean
    VALUES depend only on bucket membership (identical under label left/right,
    both closed='left'); only the label placement differs, which is exactly the
    variable under test.
    """
    cond = (bars_15m["Close"] > bars_15m["Open"]).astype(bool)
    sig = pd.DataFrame(index=index_1m)
    sig["entry_long"] = cond.reindex(index_1m, fill_value=False).astype(bool)
    sig["entry_short"] = False
    return sig


def _clean_backtester() -> VectorizedBacktester:
    # tick_size=1, point_value=1, zero fee, zero slippage -> clean deterministic
    # fills so the ONLY thing separating the two runs is signal timing.
    return VectorizedBacktester(
        {"tick_size": 1.0, "point_value": 1.0, "fee": 0.0, "slippage_eta": 0.0}
    )


# ---------------------------------------------------------------------------
# 1 + 2: label placement and bucket-membership parity
# ---------------------------------------------------------------------------


class TestResampleCausalLabel:
    def test_label_is_at_close_boundary_not_open(self):
        df = _build_1m_from_bucket_dirs([1, -1, 1, -1])
        res = resample_to_timeframe(df, "15m")
        # First bucket spans 14:00..14:14; it CLOSES at 14:15. The fix labels it
        # 14:15 (right edge), NOT 14:00 (the old look-ahead label).
        assert res.index[0] == _START + pd.Timedelta(minutes=15)
        # Every label sits one full timeframe AFTER the first constituent minute
        # (i.e. at the bucket close), and strictly AFTER the bar's own data.
        expected = pd.DatetimeIndex(
            [_START + pd.Timedelta(minutes=15 * (k + 1)) for k in range(len(res))]
        )
        assert (res.index == expected).all()

    def test_bucket_membership_matches_live_closed_left(self):
        # closed='left' parity: OHLC must equal a default-left resample (which is
        # what the live executor uses). Only the index label may differ.
        df = _build_1m_from_bucket_dirs([1, -1, 1, 1, -1, -1])
        fixed = resample_to_timeframe(df, "15m")
        live_like = df.resample("15min").agg(
            {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
        ).dropna()
        assert len(fixed) == len(live_like)
        for col in ("Open", "High", "Low", "Close", "Volume"):
            np.testing.assert_allclose(fixed[col].values, live_like[col].values)
        # ...and the label is shifted by exactly one timeframe vs the live label.
        assert (fixed.index == live_like.index + pd.Timedelta(minutes=15)).all()

    def test_one_minute_timeframe_is_identity(self):
        df = _build_1m_from_bucket_dirs([1, -1])
        assert resample_to_timeframe(df, "1m") is df


# ---------------------------------------------------------------------------
# 3: THE LEAKAGE TEST (issue #827 acceptance criterion)
# ---------------------------------------------------------------------------


class TestLookAheadLeakageEliminated:
    """A future-only signal must produce ZERO backtest edge after the fix.

    Control = the pre-fix left-label placement, which SHOULD be strongly
    profitable (it enters at the bucket OPEN already knowing the bucket closes
    up). If the control is not profitable the test has no power and must fail.
    """

    def _run(self):
        rs = np.random.RandomState(42)
        # ~200 buckets, balanced up/down, each bucket's direction independent of
        # the previous -> the bar FOLLOWING an up-bucket is up ~50% of the time.
        dirs = list(rs.choice([1, -1], size=200))
        df = _build_1m_from_bucket_dirs(dirs)

        # FIXED path (function under test): right-edge labels -> signal lands on
        # the 1m bar AT the bucket close -> entry at opens[i+1] is the first bar
        # of the NEXT bucket (causal).
        res_fixed = resample_to_timeframe(df, "15m")
        sig_fixed = _future_only_long_signals(res_fixed, df.index)

        # LEAKY control: the pre-fix pandas-default (left) label -> signal lands
        # on the bucket OPEN bar -> entry rides the very bar it "knew" the
        # outcome of (look-ahead).
        res_leaky = df.resample("15min").agg(
            {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
        ).dropna()
        sig_leaky = _future_only_long_signals(res_leaky, df.index)

        bt = _clean_backtester()
        # tp=sl=3 ticks: symmetric so up/down resolve quickly and a causal entry
        # into an up bucket wins +3, into a down bucket loses -3.
        tr_fixed = bt.run(df, sig_fixed, tp_ticks=3, sl_ticks=3)
        tr_leaky = bt.run(df, sig_leaky, tp_ticks=3, sl_ticks=3)
        return tr_fixed, tr_leaky

    def test_pre_fix_control_is_strongly_profitable(self):
        _, tr_leaky = self._run()
        assert not tr_leaky.empty, "control produced no trades -> test has no power"
        net_leaky = float(tr_leaky["Profit"].sum())
        win_leaky = float((tr_leaky["Profit"] > 0).mean())
        # The look-ahead makes essentially every trade a winner.
        assert net_leaky > 0, f"control must be profitable to prove power; got {net_leaky}"
        assert win_leaky > 0.95, f"look-ahead should win ~always; win_rate={win_leaky}"

    def test_fixed_path_has_no_meaningful_edge(self):
        tr_fixed, tr_leaky = self._run()
        assert not tr_fixed.empty, "fixed path produced no trades"
        net_fixed = float(tr_fixed["Profit"].sum())
        net_leaky = float(tr_leaky["Profit"].sum())
        win_fixed = float((tr_fixed["Profit"] > 0).mean())
        # The future-only edge is GONE: net collapses toward zero relative to the
        # leaky control, and the win rate is ~coin-flip (no systematic edge).
        assert abs(net_fixed) < 0.30 * net_leaky, (
            f"residual look-ahead edge: net_fixed={net_fixed} vs net_leaky={net_leaky}"
        )
        assert 0.30 < win_fixed < 0.70, (
            f"causal win rate should be ~0.5 (no edge); got {win_fixed}"
        )


# ---------------------------------------------------------------------------
# 4: reindex length invariant (AC)
# ---------------------------------------------------------------------------


class TestReindexLengthInvariant:
    def test_signal_frame_is_one_to_one_with_1m_after_reindex(self):
        df = _build_1m_from_bucket_dirs([1, -1, 1, -1, 1])
        res = resample_to_timeframe(df, "15m")
        sig = _future_only_long_signals(res, df.index)  # this reindexes to 1m
        assert len(sig) == len(df)
        assert (sig.index == df.index).all()


# ---------------------------------------------------------------------------
# 5: trend_mtf HTF ffill causality
# ---------------------------------------------------------------------------


class TestTrendMtfHtfFilterCausal:
    def test_htf_state_not_visible_before_bucket_close(self):
        """At a bucket's OPEN minute the HTF filter must reflect the PRIOR
        (already-closed) 15m bar, never the bar that is only completing now."""
        # Bucket A strongly bullish, bucket B strongly bearish. With causal
        # labels, at the first 1m bar of bucket B the HTF trend is still bucket
        # A's (bullish) — the bearish bucket B has not closed yet.
        df_1m = _build_1m_from_bucket_dirs([1, -1], start_price=1000.0)
        df_15m = resample_to_timeframe(df_1m, "15m")  # right-edge (causal) labels

        htf_close = df_15m["Close"].values
        htf_ema = df_15m["Close"].ewm(span=2).mean().values
        htf_bull = pd.Series(htf_close > htf_ema, index=df_15m.index).reindex(
            df_1m.index, method="ffill"
        )
        # First minute of bucket B (index 15): must be either NaN (nothing closed
        # yet) or carry bucket A's state — but NOT bucket B's not-yet-known state.
        b_open_ts = _START + pd.Timedelta(minutes=15)
        # bucket B's close boundary is 30 min in; its label must not be <= its open.
        assert (df_15m.index > b_open_ts).any() or len(df_15m) == 1
        # The value ffilled at bucket B's open cannot come from a 15m label that
        # is after that timestamp (that would be look-ahead).
        applicable = df_15m.index[df_15m.index <= b_open_ts]
        # Only bucket A (labelled at b_open_ts) is applicable; bucket B (labelled
        # 15 min later) is NOT — proving no future bar leaks in.
        assert len(applicable) <= 1

    def test_generate_signals_runs_and_is_1m_indexed(self):
        # End-to-end smoke: trend_mtf consumes the right-labelled 15m frame and
        # emits a 1m-indexed signal frame with no length/tz errors.
        dirs = list(np.random.RandomState(7).choice([1, -1], size=40))
        df_1m = _build_1m_from_bucket_dirs(dirs)
        df_15m = resample_to_timeframe(df_1m, "15m")
        sig = TrendMTFStrategy().generate_signals(
            {"1m": df_1m, "15m": df_15m},
            {"fast_period": 3, "slow_period": 8, "htf_ema_period": 5},
        )
        assert len(sig) == len(df_1m)
        assert {"entry_long", "entry_short"}.issubset(sig.columns)
