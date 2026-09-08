"""Tests for issue #578: resampled signal frames must exclude the trailing
PARTIAL bucket.

Root cause (reproduced on dora against the real PL_stitched parquet): the live
executor resamples completed 1m bars to the strategy's base_timeframe with
``df.resample(offset).agg(...).dropna()``, which includes the in-progress
bucket. Combined with the V4.1.42 watermark, every base_tf != 1m bucket was
evaluated exactly once — at its FIRST minute, as a ~1-minute partial bar — and
never re-evaluated once complete. The backtester only ever sees completed
buckets.

Concrete inversion (2026-06-11 16:15 UTC, ORB PL.v.0, sids 170/244/251):

  - live partial bucket 16:15 (one 1m bar: O=1684.9 H=1686.0 L=1684.4
    C=1685.7): close 1685.7 > rolling-5 high 1685.5 -> entry_long -> live Buy
  - completed bucket 16:15 (O=1684.9 H=1686.0 L=1671.0 C=1671.0): close
    1671.0 < rolling-5 low 1675.1 -> entry_short -> backtest Sell

Live bought the top of a 19-pt collapse; sids 170/251 each logged 2 direction
mismatches (PMC 2026-06-11).

The IBKR feed already excludes the in-progress 1m bar (issue #243); these
tests pin the missing half of that fix — completed-BUCKETS-only resampling.

Pollution-immune: pure-pandas fakes, no DB, no network, no module-level
mocking. ``src.live.executor`` imports ``ib_async`` (absent off-VPS), so the
suite importorskips it; CI on dora runs the full set.
"""
from __future__ import annotations

import asyncio
import inspect
import sys
from types import SimpleNamespace

# ---------------------------------------------------------------------------
# Pollution immunity (house pattern, see test_session_close_no_strftime.py):
# sibling suites (e.g. test_bar_export_alert.py) stub sys.modules["pandas"] /
# ["numpy"] (and various src.* infra modules) with MagicMocks at import time
# and never restore them. Under polluter-first ordering those mocks would feed
# numba's version probe (AttributeError: __version__) and bind our executor
# import to a mock pandas.
#
# Footprint is deliberately MINIMAL: drop only mocked numpy/pandas, then
# rebuild only the modules under test so they bind the real pandas/numpy. The
# polluter's OTHER stubs (src.config, src.database.*, sqlalchemy, ...) are
# left in place — src.live.executor imports cleanly against them (that is
# exactly how test_bar_export_alert.py itself imports it), and removing them
# breaks the polluter's own lazily-resolving tests.
# ---------------------------------------------------------------------------


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas"):  # numpy first — pandas imports it
    _drop_if_mocked(_m)

# Corrective only: if a sibling imported the strategy/indicator trees against
# a mocked numpy/pandas, those copies are unusable to anyone — re-import them
# fresh against the real stack. (Healthy copies are left untouched.)
for _tree in ("src.indicators", "src.strategies"):
    _cur = sys.modules.get(_tree)
    if _cur is not None and type(getattr(_cur, "np", None)).__name__ == "MagicMock":
        for _key in [k for k in list(sys.modules) if k == _tree or k.startswith(_tree + ".")]:
            sys.modules.pop(_key, None)

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

pytest.importorskip("ib_async")  # executor imports ib_async; skip off-VPS.

# Do NOT import (or pop) src.live.executor through sys.modules: the polluter
# imports it bound to mock pandas AND its tests patch string paths like
# "src.live.executor.datetime" at run time, so both reusing and replacing that
# entry breaks one side or the other. Instead load a PRIVATE copy of the
# module under a different name — it binds the real pandas restored above,
# and the polluter's world is left byte-for-byte intact.
import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

_EXECUTOR_PATH = Path(__file__).resolve().parents[1] / "src" / "live" / "executor.py"
_spec = importlib.util.spec_from_file_location("_t578_live_executor", _EXECUTOR_PATH)
_executor_mod = importlib.util.module_from_spec(_spec)
sys.modules["_t578_live_executor"] = _executor_mod
_spec.loader.exec_module(_executor_mod)

StrategyExecutor = _executor_mod.StrategyExecutor
_drop_incomplete_trailing_bucket = _executor_mod._drop_incomplete_trailing_bucket
_resample_live_bars_with_coverage = _executor_mod._resample_live_bars_with_coverage

from src.strategies.orb import ORBStrategy  # noqa: E402

# Use the executor's own aggregation spec so these tests can never drift from
# the production resample semantics.
RESAMPLE_AGG = StrategyExecutor._RESAMPLE_AGG


def _bars_1m(rows: list[tuple[str, float, float, float, float]]) -> pd.DataFrame:
    """Build a 1m OHLCV frame from (timestamp, O, H, L, C) tuples."""
    idx = pd.DatetimeIndex([pd.Timestamp(ts) for ts, *_ in rows])
    return pd.DataFrame(
        {
            "Open": [r[1] for r in rows],
            "High": [r[2] for r in rows],
            "Low": [r[3] for r in rows],
            "Close": [r[4] for r in rows],
            "Volume": [10.0] * len(rows),
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# Unit tests: _drop_incomplete_trailing_bucket
# ---------------------------------------------------------------------------


class TestDropIncompleteTrailingBucket:
    def test_partial_trailing_bucket_dropped(self):
        # One 1m bar into the 16:15 bucket -> bucket is partial -> dropped.
        df = _bars_1m(
            [(f"2026-06-11 16:{m:02d}:00", 1, 2, 0.5, 1.5) for m in range(0, 16)]
        )
        res = df.resample("15min").agg(RESAMPLE_AGG).dropna()
        assert res.index[-1] == pd.Timestamp("2026-06-11 16:15:00")
        out = _drop_incomplete_trailing_bucket(res, df.index, 15)
        assert out.index[-1] == pd.Timestamp("2026-06-11 16:00:00")
        assert len(out) == len(res) - 1

    def test_complete_trailing_bucket_kept(self):
        # 1m bars 16:00..16:14 cover the full 16:00 bucket -> kept.
        df = _bars_1m(
            [(f"2026-06-11 16:{m:02d}:00", 1, 2, 0.5, 1.5) for m in range(0, 15)]
        )
        res = df.resample("15min").agg(RESAMPLE_AGG).dropna()
        out = _drop_incomplete_trailing_bucket(res, df.index, 15)
        assert out.index[-1] == pd.Timestamp("2026-06-11 16:00:00")
        assert len(out) == len(res)

    def test_one_minute_timeframe_is_noop(self):
        df = _bars_1m([("2026-06-11 16:00:00", 1, 2, 0.5, 1.5)])
        out = _drop_incomplete_trailing_bucket(df, df.index, 1)
        assert out is df

    def test_empty_frames_are_noop(self):
        df = _bars_1m([("2026-06-11 16:00:00", 1, 2, 0.5, 1.5)])
        empty = df.iloc[0:0]
        assert _drop_incomplete_trailing_bucket(empty, df.index, 15) is empty
        assert _drop_incomplete_trailing_bucket(df, empty.index, 15) is df

    def test_sparse_bucket_completes_when_next_bucket_prints(self):
        # Last print of the 16:15 bucket is 16:25 (no 16:26..16:29 trades).
        sparse = _bars_1m(
            [(f"2026-06-11 16:{m:02d}:00", 1, 2, 0.5, 1.5) for m in (15, 20, 25)]
        )
        res = sparse.resample("15min").agg(RESAMPLE_AGG).dropna()
        # Coverage-based completeness: 16:25+1m < 16:30 -> still partial.
        out = _drop_incomplete_trailing_bucket(res, sparse.index, 15)
        assert out.empty
        # A 16:31 print arrives: the 16:15 bucket is now complete (the new
        # trailing partial 16:30 bucket is what gets dropped).
        more = _bars_1m(
            [(f"2026-06-11 16:{m:02d}:00", 1, 2, 0.5, 1.5) for m in (15, 20, 25, 31)]
        )
        res2 = more.resample("15min").agg(RESAMPLE_AGG).dropna()
        out2 = _drop_incomplete_trailing_bucket(res2, more.index, 15)
        assert out2.index[-1] == pd.Timestamp("2026-06-11 16:15:00")

    def test_does_not_mutate_input(self):
        df = _bars_1m(
            [(f"2026-06-11 16:{m:02d}:00", 1, 2, 0.5, 1.5) for m in range(0, 16)]
        )
        res = df.resample("15min").agg(RESAMPLE_AGG).dropna()
        n_before = len(res)
        _drop_incomplete_trailing_bucket(res, df.index, 15)
        assert len(res) == n_before

    @pytest.mark.parametrize("tf_minutes,offset", [(5, "5min"), (30, "30min"), (60, "60min")])
    def test_other_timeframes(self, tf_minutes, offset):
        # Full first bucket + one 1m bar into the second -> partial dropped.
        df = _bars_1m(
            [
                (str(pd.Timestamp("2026-06-11 12:00:00") + pd.Timedelta(minutes=m)), 1, 2, 0.5, 1.5)
                for m in range(0, tf_minutes + 1)
            ]
        )
        res = df.resample(offset).agg(RESAMPLE_AGG).dropna()
        assert len(res) == 2
        out = _drop_incomplete_trailing_bucket(res, df.index, tf_minutes)
        assert len(out) == 1
        assert out.index[-1] == pd.Timestamp("2026-06-11 12:00:00")

    def test_tf_minutes_constant_covers_every_resample_offset(self):
        # #578 (Forge LOW-1): a TF present in _TF_TO_OFFSET but missing from
        # _TF_MINUTES would silently fall back to 1 minute and disable the
        # partial-bucket drop for that timeframe.
        assert set(_executor_mod._TF_MINUTES) == set(StrategyExecutor._TF_TO_OFFSET)

    def test_coverage_classified_session_boundary_tail_is_kept(self):
        df = _bars_1m(
            [(f"2026-09-01 14:0{m}:00", 1, 2, 0.5, 1.5) for m in (2, 3, 4)]
        )
        df.attrs["coverage_session_windows"] = [
            ("2026-09-01 14:02", "2026-09-01 14:05")
        ]
        eligible = _resample_live_bars_with_coverage(df, "5min", "5m")
        out = _drop_incomplete_trailing_bucket(eligible, df.index, 5)
        assert len(out) == 1
        assert out.index[0] == pd.Timestamp("2026-09-01 14:00:00")


# ---------------------------------------------------------------------------
# Regression: ORB direction agreement on the PL fixture spanning the
# diverging 2026-06-11 16:00-16:30 UTC window (issue #578 acceptance).
# ---------------------------------------------------------------------------

# Real PL.v.0 1m bars for the 16:15 bucket (dora PL_stitched parquet,
# byte-identical to the live IBKR feed's bar: hi=1686.0 lo=1684.4).
_REAL_1615_BUCKET = [
    ("2026-06-11 16:15:00", 1684.9, 1686.0, 1684.4, 1685.7),
    ("2026-06-11 16:16:00", 1685.0, 1685.1, 1683.5, 1683.7),
    ("2026-06-11 16:17:00", 1682.6, 1682.6, 1681.3, 1681.7),
    ("2026-06-11 16:18:00", 1681.5, 1681.5, 1680.6, 1680.8),
    ("2026-06-11 16:19:00", 1681.3, 1681.3, 1680.3, 1681.0),
    ("2026-06-11 16:20:00", 1681.4, 1682.0, 1681.2, 1682.0),
    ("2026-06-11 16:21:00", 1681.4, 1681.5, 1677.9, 1680.3),
    ("2026-06-11 16:22:00", 1680.4, 1680.4, 1678.7, 1678.7),
    ("2026-06-11 16:23:00", 1679.2, 1679.7, 1678.9, 1679.0),
    ("2026-06-11 16:24:00", 1677.7, 1677.7, 1675.7, 1676.5),
    ("2026-06-11 16:25:00", 1676.8, 1676.8, 1674.6, 1674.7),
    ("2026-06-11 16:26:00", 1674.6, 1675.2, 1673.2, 1673.4),
    ("2026-06-11 16:27:00", 1673.4, 1673.5, 1673.1, 1673.5),
    ("2026-06-11 16:28:00", 1673.0, 1674.2, 1672.8, 1673.5),
    ("2026-06-11 16:29:00", 1672.4, 1672.4, 1671.0, 1671.0),
]

# Real preceding 15m buckets (one synthetic 1m bar per bucket reproduces the
# bucket OHLC exactly under resample).
_REAL_PRIOR_BUCKETS = [
    ("2026-06-11 15:30:00", 1677.6, 1682.7, 1675.9, 1679.2),
    ("2026-06-11 15:45:00", 1679.1, 1680.7, 1675.9, 1677.8),
    ("2026-06-11 16:00:00", 1677.7, 1685.5, 1677.6, 1684.2),
]

# Direction is the contract under test; the ATR-expansion gate is a
# direction-neutral SUPPRESSION filter, so it is opened (threshold 0) to keep
# the fixture small. range_period=5 matches sids 170/244/251.
_ORB_PARAMS = {"range_period": 5, "atr_ratio_threshold": 0.0, "base_timeframe": "15m"}


def _pl_fixture_1m(through: str, shift: "pd.Timedelta | None" = None) -> pd.DataFrame:
    """1m PL fixture: 55 quiet background buckets + the real diverging window.

    Background lows sit above the real full-bar close (1671.0) and highs below
    the real partial-bar close (1685.7) so the rolling-5 range edges replicate
    the live geometry: partial close breaks ABOVE, full close breaks BELOW.

    ``shift`` (a multiple of 15min) translates every timestamp — used by the
    end-to-end test, whose bars must be wall-clock-recent to clear the
    executor's max_age staleness gate.
    """
    rows = []
    start = pd.Timestamp("2026-06-11 01:45:00")
    for i in range(55):  # ATR(50) + rolling(5) warmup
        ts = start + pd.Timedelta(minutes=15 * i)
        rows.append((str(ts), 1679.0, 1683.0 + (i % 3), 1676.0 - (i % 3), 1680.0))
    rows += _REAL_PRIOR_BUCKETS
    rows += [r for r in _REAL_1615_BUCKET if pd.Timestamp(r[0]) <= pd.Timestamp(through)]
    df = _bars_1m(rows)
    if shift is not None:
        df.index = df.index + shift
    # The compact fixture intentionally uses one print for each old background
    # bucket. Classify only elapsed absent minutes as legitimate no-trade
    # intervals; the still-future tail of the current bucket remains unknown,
    # so the production fail-closed coverage policy and #578 tail guard are
    # both exercised rather than bypassed by an implicit sparse heuristic.
    full_elapsed = pd.date_range(df.index.min(), df.index.max(), freq="1min")
    missing_elapsed = full_elapsed.difference(df.index)
    df.attrs["known_no_trade_intervals"] = [
        (ts, ts + pd.Timedelta(minutes=1)) for ts in missing_elapsed
    ]
    return df


class TestOrbPlDirectionRegression578:
    def test_old_behavior_reproduces_the_live_buy_inversion(self):
        """Without the fix, the 1-minute partial 16:15 bucket emits entry_long
        (this is the exact live Buy of 2026-06-11 16:16:00)."""
        df = _pl_fixture_1m("2026-06-11 16:15:00")
        res = df.resample("15min").agg(RESAMPLE_AGG).dropna()
        assert res.index[-1] == pd.Timestamp("2026-06-11 16:15:00")
        assert res.iloc[-1]["Close"] == 1685.7  # partial: 1m close, not 1671.0
        sig = ORBStrategy().generate_signals(res, _ORB_PARAMS)
        assert bool(sig.iloc[-1]["entry_long"]) is True  # the inverted live Buy
        assert bool(sig.iloc[-1]["entry_short"]) is False

    def test_fixed_behavior_no_signal_while_bucket_is_partial(self):
        """With the fix, at 16:16 the newest evaluable bucket is the completed
        16:00 bar, which carries no signal (matches the backtest)."""
        df = _pl_fixture_1m("2026-06-11 16:15:00")
        res = df.resample("15min").agg(RESAMPLE_AGG).dropna()
        res = _drop_incomplete_trailing_bucket(res, df.index, 15)
        assert res.index[-1] == pd.Timestamp("2026-06-11 16:00:00")
        sig = ORBStrategy().generate_signals(res, _ORB_PARAMS)
        assert bool(sig.iloc[-1]["entry_long"]) is False
        assert bool(sig.iloc[-1]["entry_short"]) is False

    def test_fixed_behavior_completed_bucket_matches_backtest_sell(self):
        """Once the 16:15 bucket completes, the fixed path emits entry_short on
        it — the backtest's Sell direction on the very same bar."""
        df = _pl_fixture_1m("2026-06-11 16:29:00")
        res = df.resample("15min").agg(RESAMPLE_AGG).dropna()
        res = _drop_incomplete_trailing_bucket(res, df.index, 15)
        assert res.index[-1] == pd.Timestamp("2026-06-11 16:15:00")
        assert res.iloc[-1]["Close"] == 1671.0  # the completed bar
        sig = ORBStrategy().generate_signals(res, _ORB_PARAMS)
        assert bool(sig.iloc[-1]["entry_short"]) is True  # backtest direction
        assert bool(sig.iloc[-1]["entry_long"]) is False


# ---------------------------------------------------------------------------
# Source-contract guards: the helper must stay wired into BOTH resample sites
# of BOTH consumers, and staleness must stay bar-close-based.
# ---------------------------------------------------------------------------


class TestWiringContracts578:
    """Assignment-anchored (the helper is pure — a call whose result is
    discarded would leave every behavioral test green while fully
    reintroducing the live inversion)."""

    def test_generate_signal_wires_helper_at_both_resample_sites(self):
        src = inspect.getsource(StrategyExecutor.generate_signal)
        assert src.count("= _drop_incomplete_trailing_bucket(") >= 2, (
            "#578: generate_signal must ASSIGN the helper's result on both "
            "the MTF and the single-TF resample paths"
        )

    def test_warmup_replay_wires_helper_at_both_resample_sites(self):
        src = inspect.getsource(StrategyExecutor._warmup_position_state)
        assert src.count("= _drop_incomplete_trailing_bucket(") >= 2, (
            "#578: warmup replay must ASSIGN the helper's result on both "
            "resample paths or it can fabricate phantom warmup positions"
        )
        assert "warmup_mtf_htf_frame_empty_skipping_replay" in src, (
            "coverage rejection of a required HTF frame must skip replay "
            "instead of silently running the strategy without its filter"
        )

    def test_stale_check_is_bar_close_based(self):
        src = inspect.getsource(StrategyExecutor.generate_signal)
        assert "bar_close = bt + pd.Timedelta(minutes=tf_mult)" in src, (
            "#578: max_age must measure from bucket CLOSE (label + tf), or "
            "completed-bucket evaluation burns the budget on bar duration"
        )
        assert "if now_utc - bar_close > max_age:" in src, (
            "#578: the stale comparison itself must consume bar_close — the "
            "definition alone proves nothing"
        )


# ---------------------------------------------------------------------------
# End-to-end: generate_signal through a fake feed — the watermark × partial-
# bucket interaction that produced #578, exercised behaviorally.
# ---------------------------------------------------------------------------


class _FakeFeed:
    def __init__(self, df: pd.DataFrame):
        self._df = df

    def is_ready(self, instrument_id: str) -> bool:
        return True

    def get_bars(self, instrument_id: str, limit: int) -> pd.DataFrame:
        return self._df.iloc[-limit:]


def _make_executor(df: pd.DataFrame) -> "StrategyExecutor":
    ex = StrategyExecutor.__new__(StrategyExecutor)  # no __init__: no DB/IBKR
    ex.md_feed = _FakeFeed(df)
    ex._strategy_modules = {"orb": ORBStrategy()}
    return ex


def _make_strategy() -> SimpleNamespace:
    return SimpleNamespace(
        id=170,
        strategy_type_id="orb",
        instrument_id="PL.v.0",
        parameters=dict(_ORB_PARAMS),
        current_position=0,
        warmup_position=0,
        warmup_entry_price=0.0,
        session=None,
        _last_evaluated_bar_time=None,
        _last_entry_bar_time=None,
        tick_size=0.1,
    )


class TestGenerateSignalEndToEnd578:
    """Two-tick replay of the 2026-06-11 incident, time-shifted to the present
    so the bars clear the executor's wall-clock max_age gate.

    Tick A = 16:16 (first minute of the 16:15 bucket has closed): pre-fix the
    partial bucket emitted the inverted Buy; post-fix the newest evaluable bar
    is the completed 16:00 bucket (no signal) and the watermark parks there.

    Tick B = 16:30 (16:15 bucket complete): the completed bar is newly unseen,
    evaluated exactly once, and emits the backtest's Sell.
    """

    @staticmethod
    def _shift() -> pd.Timedelta:
        now = pd.Timestamp.utcnow().tz_localize(None)
        target = now.floor("15min") - pd.Timedelta(minutes=15)
        return target - pd.Timestamp("2026-06-11 16:15:00")

    def test_partial_then_completed_bucket_evaluates_once_with_bt_direction(self):
        shift = self._shift()
        strategy = _make_strategy()

        # --- Tick A: feed holds bars through the 16:15 1m bar (1-min partial)
        df_a = _pl_fixture_1m("2026-06-11 16:15:00", shift=shift)
        sig_a = asyncio.run(_make_executor(df_a).generate_signal(strategy))
        assert sig_a is None, (
            f"partial 16:15 bucket must not signal (pre-fix this was the "
            f"inverted live Buy); got {sig_a!r}"
        )
        # Watermark parked on the completed 16:00 bucket, NOT the partial.
        wm_a = pd.Timestamp(strategy._last_evaluated_bar_time)
        assert wm_a == pd.Timestamp("2026-06-11 16:00:00") + shift

        # --- Tick B: feed holds the completed 16:15 bucket
        df_b = _pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
        sig_b = asyncio.run(_make_executor(df_b).generate_signal(strategy))
        assert sig_b is not None, "completed 16:15 bucket must emit the BT signal"
        assert sig_b["action"] == "Sell"  # the backtest's direction
        assert pd.Timestamp(sig_b["_bar_time"]) == pd.Timestamp("2026-06-11 16:15:00") + shift
        wm_b = pd.Timestamp(strategy._last_evaluated_bar_time)
        assert wm_b == pd.Timestamp("2026-06-11 16:15:00") + shift

        # --- Tick B again (same data): watermark dedup — evaluated ONCE.
        sig_b2 = asyncio.run(_make_executor(df_b).generate_signal(strategy))
        assert sig_b2 is None, "no new complete bucket -> no re-evaluation"
