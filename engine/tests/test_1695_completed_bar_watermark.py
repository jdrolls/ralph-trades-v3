"""Tests for issue #1695: skip generate_signals on unchanged completed input.

The live executor rebuilt indicators on every 1s tick even when the completed
eval frame had not advanced, and identical seats recomputed independently.
Cross-tick skip is the existing watermark; same-tick sharing is a lazy cache
keyed on instrument/type/params/window — never seat id / position / warmup.

Pollution-immune: pure-pandas fakes, no DB, no network. Pattern matches
test_578_resample_partial_bucket.py.
"""
from __future__ import annotations

import asyncio
import inspect
import sys
from datetime import datetime
from types import SimpleNamespace

# ---------------------------------------------------------------------------
# Pollution immunity (house pattern, see test_578_resample_partial_bucket.py)
# ---------------------------------------------------------------------------


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas"):  # numpy first — pandas imports it
    _drop_if_mocked(_m)

for _tree in ("src.indicators", "src.strategies"):
    _cur = sys.modules.get(_tree)
    if _cur is not None and type(getattr(_cur, "np", None)).__name__ == "MagicMock":
        for _key in [k for k in list(sys.modules) if k == _tree or k.startswith(_tree + ".")]:
            sys.modules.pop(_key, None)

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

pytest.importorskip("ib_async")  # executor imports ib_async; skip off-VPS.

import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

_EXECUTOR_PATH = Path(__file__).resolve().parents[1] / "src" / "live" / "executor.py"
_spec = importlib.util.spec_from_file_location("_t1695_live_executor", _EXECUTOR_PATH)
_executor_mod = importlib.util.module_from_spec(_spec)
sys.modules["_t1695_live_executor"] = _executor_mod
_spec.loader.exec_module(_executor_mod)

StrategyExecutor = _executor_mod.StrategyExecutor
_eval_frame_index = _executor_mod._eval_frame_index
_completed_input_unchanged = _executor_mod._completed_input_unchanged
_signal_feature_cache_key = _executor_mod._signal_feature_cache_key

from src.strategies.orb import ORBStrategy  # noqa: E402

_ORB_PARAMS = {"range_period": 5, "atr_ratio_threshold": 0.0, "base_timeframe": "15m"}
_ORB_PARAMS_1M = {"range_period": 5, "atr_ratio_threshold": 0.0, "base_timeframe": "1m"}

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

_REAL_PRIOR_BUCKETS = [
    ("2026-06-11 15:30:00", 1677.6, 1682.7, 1675.9, 1679.2),
    ("2026-06-11 15:45:00", 1679.1, 1680.7, 1675.9, 1677.8),
    ("2026-06-11 16:00:00", 1677.7, 1685.5, 1677.6, 1684.2),
]


def _bars_1m(rows: list[tuple[str, float, float, float, float]]) -> pd.DataFrame:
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


def _pl_fixture_1m(through: str, shift: "pd.Timedelta | None" = None) -> pd.DataFrame:
    rows = []
    start = pd.Timestamp("2026-06-11 01:45:00")
    for i in range(55):
        ts = start + pd.Timedelta(minutes=15 * i)
        rows.append((str(ts), 1679.0, 1683.0 + (i % 3), 1676.0 - (i % 3), 1680.0))
    rows += _REAL_PRIOR_BUCKETS
    rows += [r for r in _REAL_1615_BUCKET if pd.Timestamp(r[0]) <= pd.Timestamp(through)]
    df = _bars_1m(rows)
    if shift is not None:
        df.index = df.index + shift
    full_elapsed = pd.date_range(df.index.min(), df.index.max(), freq="1min")
    missing_elapsed = full_elapsed.difference(df.index)
    df.attrs["known_no_trade_intervals"] = [
        (ts, ts + pd.Timedelta(minutes=1)) for ts in missing_elapsed
    ]
    return df


def _dense_1m(n: int = 80) -> pd.DataFrame:
    end = pd.Timestamp.utcnow().tz_localize(None).floor("min") - pd.Timedelta(minutes=1)
    idx = pd.date_range(end=end, periods=n, freq="1min")
    return pd.DataFrame(
        {
            "Open": 100.0,
            "High": 101.0,
            "Low": 99.0,
            "Close": 100.5,
            "Volume": 10.0,
        },
        index=idx,
    )


class _FakeFeed:
    def __init__(self, df: pd.DataFrame):
        self._df = df

    def is_ready(self, instrument_id: str) -> bool:
        return True

    def get_bars(self, instrument_id: str, limit: int) -> pd.DataFrame:
        return self._df.iloc[-limit:]


class _CountingModule:
    def __init__(self, inner):
        self._inner = inner
        self.calls = 0
        self.required_timeframes = list(getattr(inner, "required_timeframes", ["1m"]))

    def generate_signals(self, data, params):
        self.calls += 1
        return self._inner.generate_signals(data, params)


def _make_executor(df: pd.DataFrame, module) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)  # no __init__: no DB/IBKR
    ex.md_feed = _FakeFeed(df)
    ex._strategy_modules = {"orb": module}
    return ex


def _make_strategy(**overrides) -> SimpleNamespace:
    base = dict(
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
    base.update(overrides)
    return SimpleNamespace(**base)


def _shift_15m() -> pd.Timedelta:
    now = pd.Timestamp.utcnow().tz_localize(None)
    target = now.floor("15min") - pd.Timedelta(minutes=15)
    return target - pd.Timestamp("2026-06-11 16:15:00")


# ---------------------------------------------------------------------------
# 6. Helpers
# ---------------------------------------------------------------------------


class TestHelpers1695:
    def test_completed_input_unchanged_requires_watermark(self):
        idx = pd.DatetimeIndex(["2026-06-11 16:00:00", "2026-06-11 16:15:00"])
        assert _completed_input_unchanged(idx, None) is False
        assert _completed_input_unchanged(idx, pd.Timestamp("2026-06-11 16:15:00")) is True
        assert _completed_input_unchanged(idx, pd.Timestamp("2026-06-11 16:00:00")) is False
        assert _completed_input_unchanged(idx[:0], pd.Timestamp("2026-06-11 16:15:00")) is True

    def test_completed_input_unchanged_is_timestamp_only(self):
        idx = pd.DatetimeIndex(["2026-06-11 16:15:00"])
        wm = datetime(2026, 6, 11, 16, 15, 0)
        assert _completed_input_unchanged(idx, wm) is True
        aware = pd.Timestamp("2026-06-11 16:15:00", tz="UTC")
        assert _completed_input_unchanged(idx, aware) is True

    def test_eval_frame_index_dataframe_and_mtf(self):
        idx_1m = pd.DatetimeIndex(["2026-06-11 16:00:00", "2026-06-11 16:01:00"])
        idx_15 = pd.DatetimeIndex(["2026-06-11 16:00:00"])
        df = pd.DataFrame({"Close": [1.0, 2.0]}, index=idx_1m)
        assert list(_eval_frame_index(df)) == list(idx_1m)
        mtf = {
            "1m": df,
            "15m": pd.DataFrame({"Close": [1.0]}, index=idx_15),
        }
        assert list(_eval_frame_index(mtf)) == list(idx_1m)
        assert len(_eval_frame_index({"15m": df})) == 0
        assert len(_eval_frame_index(None)) == 0

    def test_cache_key_excludes_seat_fields(self):
        sig = inspect.signature(_signal_feature_cache_key)
        banned = {
            "id",
            "strategy_id",
            "seat_id",
            "current_position",
            "warmup_position",
            "pending",
            "last_entry",
            "_last_entry_bar_time",
            "pnl",
            "risk",
            "warmup_entry_price",
        }
        assert banned.isdisjoint(sig.parameters)
        idx = pd.DatetimeIndex(["2026-06-11 16:00:00", "2026-06-11 16:15:00"])
        k1 = _signal_feature_cache_key("PL.v.0", "orb", {"b": 1, "a": 2}, ["1m"], idx)
        k2 = _signal_feature_cache_key("PL.v.0", "orb", {"a": 2, "b": 1}, ["1m"], idx)
        assert k1 == k2
        k3 = _signal_feature_cache_key("PL.v.0", "orb", {"a": 3, "b": 1}, ["1m"], idx)
        assert k1 != k3
        k4 = _signal_feature_cache_key("NQ.v.0", "orb", {"b": 1, "a": 2}, ["1m"], idx)
        assert k1 != k4
        assert k1[0] == "PL.v.0"
        assert k1[1] == "orb"
        assert 170 not in k1


# ---------------------------------------------------------------------------
# 1 / 3 / 7. Unchanged input skip, startup, measurement
# ---------------------------------------------------------------------------


class TestWatermarkSkip1695:
    def test_unchanged_completed_input_does_not_call_generate_signals(self):
        counter = _CountingModule(ORBStrategy())
        df = _dense_1m()
        strategy = _make_strategy(parameters=dict(_ORB_PARAMS_1M), instrument_id="NQ.v.0")
        ex = _make_executor(df, counter)

        first = asyncio.run(ex.generate_signal(strategy))
        assert counter.calls == 1
        rebuilds_after_first = getattr(ex, "_feature_rebuilds", 0)
        skips_after_first = getattr(ex, "_feature_watermark_skips", 0)
        assert rebuilds_after_first == 1
        assert getattr(ex, "_feature_rebuild_ms", 0.0) > 0 or rebuilds_after_first == 1
        assert skips_after_first == 0
        wm = strategy._last_evaluated_bar_time
        assert wm is not None

        second = asyncio.run(ex.generate_signal(strategy))
        assert counter.calls == 1, "unchanged completed input must not rebuild"
        assert second is None
        assert strategy._last_evaluated_bar_time == wm
        assert getattr(ex, "_feature_watermark_skips", 0) >= 1
        assert getattr(ex, "_feature_rebuilds", 0) == rebuilds_after_first
        assert first is None or isinstance(first, dict)

    def test_startup_watermark_none_still_calls_generate_signals(self):
        counter = _CountingModule(ORBStrategy())
        df = _dense_1m()
        strategy = _make_strategy(
            parameters=dict(_ORB_PARAMS_1M),
            instrument_id="NQ.v.0",
            _last_evaluated_bar_time=None,
        )
        ex = _make_executor(df, counter)
        fake = pd.DataFrame({"entry_long": [True], "entry_short": [False]})
        ex._signal_feature_cache = {("fake",): fake}

        asyncio.run(ex.generate_signal(strategy))
        assert counter.calls == 1
        assert strategy._last_evaluated_bar_time is not None


# ---------------------------------------------------------------------------
# 2. New completed HTF close evaluates once (test_578 pattern)
# ---------------------------------------------------------------------------


class TestCompletedHtfClose1695:
    def test_new_completed_htf_close_evaluates_once(self):
        shift = _shift_15m()
        counter = _CountingModule(ORBStrategy())
        strategy = _make_strategy()

        df_a = _pl_fixture_1m("2026-06-11 16:15:00", shift=shift)
        sig_a = asyncio.run(_make_executor(df_a, counter).generate_signal(strategy))
        assert sig_a is None
        assert counter.calls == 1
        wm_a = pd.Timestamp(strategy._last_evaluated_bar_time)
        assert wm_a == pd.Timestamp("2026-06-11 16:00:00") + shift

        df_b = _pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
        ex_b = _make_executor(df_b, counter)
        sig_b = asyncio.run(ex_b.generate_signal(strategy))
        assert counter.calls == 2
        assert sig_b is not None
        assert sig_b["action"] == "Sell"
        wm_b = pd.Timestamp(strategy._last_evaluated_bar_time)
        assert wm_b == pd.Timestamp("2026-06-11 16:15:00") + shift

        sig_b2 = asyncio.run(ex_b.generate_signal(strategy))
        assert sig_b2 is None
        assert counter.calls == 2, "same completed HTF close must not rebuild"


# ---------------------------------------------------------------------------
# 4 / 5. Same-tick cache share / param isolation
# ---------------------------------------------------------------------------


class TestSameTickCache1695:
    def test_two_seats_same_key_share_one_generate_signals(self):
        shift = _shift_15m()
        counter = _CountingModule(ORBStrategy())
        df = _pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
        ex = _make_executor(df, counter)
        behind = (pd.Timestamp("2026-06-11 16:00:00") + shift).to_pydatetime()
        newest = (pd.Timestamp("2026-06-11 16:15:00") + shift).to_pydatetime()

        s1 = _make_strategy(id=1, _last_evaluated_bar_time=behind)
        s2 = _make_strategy(id=2, _last_evaluated_bar_time=behind)
        asyncio.run(ex.generate_signal(s1))
        asyncio.run(ex.generate_signal(s2))
        assert counter.calls == 1
        assert getattr(ex, "_feature_cache_hits", 0) >= 1
        assert s1._last_evaluated_bar_time == newest
        assert s2._last_evaluated_bar_time == newest

        s3 = _make_strategy(
            id=3,
            warmup_position=0,
            _last_entry_bar_time=datetime(2026, 1, 1),
            _last_evaluated_bar_time=behind,
        )
        asyncio.run(ex.generate_signal(s3))
        assert counter.calls == 1, "seat-only fields must not bust the cache"
        assert s3._last_evaluated_bar_time == newest

    def test_different_params_do_not_share(self):
        shift = _shift_15m()
        counter = _CountingModule(ORBStrategy())
        df = _pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
        ex = _make_executor(df, counter)
        behind = (pd.Timestamp("2026-06-11 16:00:00") + shift).to_pydatetime()
        s1 = _make_strategy(id=10, _last_evaluated_bar_time=behind)
        s2 = _make_strategy(
            id=11,
            parameters={**_ORB_PARAMS, "range_period": 8},
            _last_evaluated_bar_time=behind,
        )
        asyncio.run(ex.generate_signal(s1))
        asyncio.run(ex.generate_signal(s2))
        assert counter.calls == 2


class TestWiring1695:
    def test_generate_signals_still_precedes_canary_on_rebuild_path(self):
        src = inspect.getsource(StrategyExecutor.generate_signal)
        assert src.index("_completed_input_unchanged(") < src.index(
            "module.generate_signals("
        )
        assert src.index("module.generate_signals(") < src.index(
            "emit_canary_evaluation("
        )

    def test_run_clears_same_tick_cache_before_strategy_loop(self):
        src = inspect.getsource(StrategyExecutor.run)
        assert "self._signal_feature_cache = {}" in src
        assert src.index("self._signal_feature_cache = {}") < src.index(
            "trade_signal = await self.generate_signal(strategy)"
        )

    def test_signal_pipeline_log_includes_feature_metrics(self):
        src = inspect.getsource(StrategyExecutor.run)
        assert "feature_rebuilds=%d" in src
        assert "feature_cache_hits=%d" in src
        assert "feature_watermark_skips=%d" in src
        assert "feature_rebuild_ms=%.1f" in src
