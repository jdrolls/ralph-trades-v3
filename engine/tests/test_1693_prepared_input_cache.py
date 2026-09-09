"""Regression tests for #1693 HTF resample + prepared backtest input caches."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.backtest.prepared_inputs import (
    MAX_PREPARED_CACHE,
    clear_prepared_cache,
    get_prepared_cache_stats,
    prepare_backtest_arrays,
)
from src.backtest.vectorized import VectorizedBacktester
from src.data.loader import DataLoader
from src.utils.research_provenance import RESEARCH_CODE_PATHS, source_signature
from src.utils import trading_calendar


_INST = {"tick_size": 0.25, "point_value": 20.0, "fee": 0.0, "slippage_eta": 0.0}
_TRADE_COLS = [
    "EntryTime",
    "ExitTime",
    "Direction",
    "EntryPrice",
    "ExitPrice",
    "ExitReason",
    "Profit",
    "MAE",
]


def _ohlcv(start, periods, *, close=100.0, freq="1min"):
    """Deterministic 1m OHLCV, matching the production loader shape."""
    index = pd.date_range(start, periods=periods, freq=freq)
    opens = np.full(periods, float(close))
    return pd.DataFrame(
        {
            "Open": opens,
            "High": opens + 0.25,
            "Low": opens - 0.25,
            "Close": opens,
            "Volume": np.full(periods, 1000.0),
        },
        index=index,
    )


def _inject_1m(tmp_path, symbol, frame):
    """Put a synthetic 1m frame into DataLoader._global_cache with a fake signature."""
    DataLoader.clear_cache()
    nt = tmp_path / "nt"
    nt.mkdir(exist_ok=True)
    (tmp_path / "legacy").mkdir(exist_ok=True)
    loader = DataLoader(cache_dir=str(tmp_path / "legacy"))
    loader.nt_exports_dir = nt
    DataLoader._global_cache[symbol] = frame
    DataLoader._global_cache_signatures[symbol] = source_signature(
        loader._matching_source_paths(symbol)
    )
    DataLoader._global_cache_provenance[symbol] = {
        "schema_version": "research-provenance/v1",
        "symbol": symbol,
        "source_kind": "test-fixture",
        "files": [],
    }
    return loader


def _signals(index, *, long_every=None, long_at=(), short_at=()):
    n = len(index)
    entry_long = np.zeros(n, dtype=bool)
    entry_short = np.zeros(n, dtype=bool)
    if long_every is not None:
        entry_long[:: int(long_every)] = True
    for timestamp in long_at:
        entry_long[index.get_loc(timestamp)] = True
    for timestamp in short_at:
        entry_short[index.get_loc(timestamp)] = True
    return pd.DataFrame(
        {"entry_long": entry_long, "entry_short": entry_short},
        index=index,
    )


def _trade_view(trades: pd.DataFrame) -> pd.DataFrame:
    return trades[_TRADE_COLS].reset_index(drop=True)


@pytest.fixture(autouse=True)
def _reset_caches():
    DataLoader.clear_cache()
    clear_prepared_cache()
    yield
    DataLoader.clear_cache()
    clear_prepared_cache()


def test_prepared_inputs_listed_in_research_code_paths():
    assert "src/backtest/prepared_inputs.py" in RESEARCH_CODE_PATHS
    vectorized = RESEARCH_CODE_PATHS.index("src/backtest/vectorized.py")
    prepared = RESEARCH_CODE_PATHS.index("src/backtest/prepared_inputs.py")
    assert prepared == vectorized + 1


def test_mtf_second_call_is_tf_cache_hit_and_frames_equal(tmp_path):
    frame = _ohlcv("2026-09-01 14:00", 3 * 60)
    loader = _inject_1m(tmp_path, "ES", frame)

    first = loader.get_multi_timeframe_data("ES", ["1m", "5m"])
    stats_after_miss = DataLoader.get_cache_stats()
    assert stats_after_miss["tf_misses"] == 1
    assert stats_after_miss["tf_hits"] == 0
    assert stats_after_miss["tf_cache_size"] == 1
    assert not first["5m"].empty

    second = loader.get_multi_timeframe_data("ES", ["1m", "5m"])
    stats_after_hit = DataLoader.get_cache_stats()
    assert stats_after_hit["tf_hits"] == 1
    assert stats_after_hit["tf_misses"] == 1

    pd.testing.assert_frame_equal(first["5m"], second["5m"])
    pd.testing.assert_frame_equal(first["1m"], second["1m"])
    coverage_cols = [col for col in first["5m"].columns if str(col).startswith("_")]
    assert coverage_cols
    for col in coverage_cols:
        pd.testing.assert_series_equal(first["5m"][col], second["5m"][col])


def test_htf_key_isolation_timeframe_resample_calendar_selection(tmp_path, monkeypatch):
    frame = _ohlcv("2026-09-01 14:00", 4 * 60)
    loader = _inject_1m(tmp_path, "ES", frame)

    loader.get_multi_timeframe_data("ES", ["5m"])
    after_5m = DataLoader.get_cache_stats()["tf_misses"]

    loader.get_multi_timeframe_data("ES", ["15m"])
    after_15m = DataLoader.get_cache_stats()["tf_misses"]
    assert after_15m == after_5m + 1

    loader.get_multi_timeframe_data("ES", ["5m"], resample=True)
    after_resample = DataLoader.get_cache_stats()["tf_misses"]
    assert after_resample == after_15m + 1

    monkeypatch.setattr(
        trading_calendar, "TRADING_SESSION_CALENDAR_VERSION", "cme-globex-session-test-v2"
    )
    loader.get_multi_timeframe_data("ES", ["5m"])
    after_calendar = DataLoader.get_cache_stats()["tf_misses"]
    assert after_calendar == after_resample + 1

    eligible = DataLoader._build_tf_cache_key(
        symbol="ES",
        signature=(),
        timeframe="5m",
        resample=False,
        selection_eligible=True,
        coverage_stamp="none",
    )
    raw = DataLoader._build_tf_cache_key(
        symbol="ES",
        signature=(),
        timeframe="5m",
        resample=False,
        selection_eligible=False,
        coverage_stamp="none",
    )
    assert eligible != raw


def test_mutating_returned_htf_frame_does_not_affect_cache(tmp_path):
    frame = _ohlcv("2026-09-01 14:00", 2 * 60)
    loader = _inject_1m(tmp_path, "ES", frame)
    first = loader.get_multi_timeframe_data("ES", ["5m"])["5m"]
    assert not first.empty
    original_close = float(first["Close"].iloc[0])
    first.iloc[0, first.columns.get_loc("Close")] = 999.0
    second = loader.get_multi_timeframe_data("ES", ["5m"])["5m"]
    assert float(second["Close"].iloc[0]) == original_close
    assert float(second["Close"].iloc[0]) != 999.0


def test_clear_cache_drops_htf_and_resets_hit_counter(tmp_path):
    frame = _ohlcv("2026-09-01 14:00", 2 * 60)
    loader = _inject_1m(tmp_path, "ES", frame)
    loader.get_multi_timeframe_data("ES", ["5m"])
    loader.get_multi_timeframe_data("ES", ["5m"])
    assert DataLoader.get_cache_stats()["tf_hits"] >= 1

    DataLoader.clear_cache()
    stats = DataLoader.get_cache_stats()
    assert stats["tf_cache_size"] == 0
    assert stats["tf_hits"] == 0
    assert stats["tf_misses"] == 0

    loader = _inject_1m(tmp_path, "ES", frame)
    loader.get_multi_timeframe_data("ES", ["5m"])
    stats = DataLoader.get_cache_stats()
    assert stats["tf_misses"] == 1
    assert stats["tf_hits"] == 0
    assert stats["tf_cache_size"] == 1


def test_signature_mismatch_drops_symbol_htf_entries(tmp_path):
    frame = _ohlcv("2026-09-01 14:00", 2 * 60)
    loader = _inject_1m(tmp_path, "ES", frame)
    loader.get_multi_timeframe_data("ES", ["5m"])
    assert DataLoader.get_cache_stats()["tf_cache_size"] == 1
    prepare_backtest_arrays(frame, trading_day_entries=False)
    assert get_prepared_cache_stats()["size"] == 1

    DataLoader._global_cache_signatures["ES"] = (("fake", 1, 2, 3, 4),)
    loader.get_multi_timeframe_data("ES", ["5m"])
    leftover = [key for key in DataLoader._tf_cache if key[0] == "ES"]
    assert leftover == []
    assert get_prepared_cache_stats()["size"] == 0


def test_unpinned_signature_does_not_cache_htf(tmp_path):
    frame = _ohlcv("2026-09-01 14:00", 2 * 60)
    loader = _inject_1m(tmp_path, "ES", frame)
    DataLoader._global_cache_signatures.pop("ES", None)
    loader.get_multi_timeframe_data("ES", ["5m"])
    loader.get_multi_timeframe_data("ES", ["5m"])
    assert DataLoader.get_cache_stats()["tf_cache_size"] == 0


def test_same_sum_different_bar_does_not_collide():
    """A +0.01 high on bar 1 must not reuse arrays from a +0.01 high on bar 2."""
    base = _ohlcv("2026-01-05 14:00", 7)
    a = base.copy()
    b = base.copy()
    a.iloc[1, a.columns.get_loc("High")] = float(a["High"].iloc[1]) + 0.01
    b.iloc[2, b.columns.get_loc("High")] = float(b["High"].iloc[2]) + 0.01
    first = prepare_backtest_arrays(a, trading_day_entries=False)
    second = prepare_backtest_arrays(b, trading_day_entries=False)
    assert not np.array_equal(first.highs, second.highs)
    assert get_prepared_cache_stats()["misses"] == 2


def test_interior_ohlc_revision_misses_prepared_cache():
    data = _ohlcv("2026-06-01 14:00", 40)
    first = prepare_backtest_arrays(data, trading_day_entries=False)
    revised = data.copy()
    # Keep endpoints and max-high identical; change an interior low/close.
    mid = 10
    revised.iloc[mid, revised.columns.get_loc("Low")] = float(revised["Low"].iloc[mid]) - 3.0
    revised.iloc[mid, revised.columns.get_loc("Close")] = float(revised["Close"].iloc[mid]) - 0.5
    second = prepare_backtest_arrays(revised, trading_day_entries=False)
    assert not np.array_equal(first.lows, second.lows)
    assert get_prepared_cache_stats()["misses"] == 2
    assert get_prepared_cache_stats()["size"] == 2


def _assert_cold_warm_trades(data, signals):
    clear_prepared_cache()
    bt = VectorizedBacktester(dict(_INST))
    cold = bt.run(data, signals, tp_ticks=40, sl_ticks=40)
    warm = bt.run(data, signals, tp_ticks=40, sl_ticks=40)
    pd.testing.assert_frame_equal(_trade_view(cold), _trade_view(warm), check_exact=True)
    return cold, warm


def test_backtest_trades_match_across_signal_patterns():
    dense = _ohlcv("2026-06-01 14:00", 400)
    _assert_cold_warm_trades(dense, _signals(dense.index, long_every=50))

    sparse = _ohlcv("2026-06-01 14:00", 80)
    signal_time = sparse.index[10]
    _assert_cold_warm_trades(sparse, _signals(sparse.index, long_at=(signal_time,)))

    # 16:50-17:14 ET on 2026-06-01 (EDT): session close at 16:59 ET = 20:59 UTC.
    mixed = _ohlcv("2026-06-01 20:50", 25)
    long_time = pd.Timestamp("2026-06-01 20:51")
    short_time = pd.Timestamp("2026-06-01 20:56")
    close_bar = pd.Timestamp("2026-06-01 20:59")
    assert close_bar in mixed.index
    cold, warm = _assert_cold_warm_trades(
        mixed, _signals(mixed.index, long_at=(long_time,), short_at=(short_time,))
    )
    assert len(cold) >= 1
    assert (cold["ExitReason"] == "SESSION_CLOSE").any()
    pd.testing.assert_frame_equal(_trade_view(cold), _trade_view(warm), check_exact=True)


def test_baked_session_close_column_is_part_of_cache_key():
    data = _ohlcv("2026-06-01 14:00", 40)
    none = prepare_backtest_arrays(data, trading_day_entries=False)
    with_close = data.copy()
    with_close["is_session_close"] = False
    with_close.iloc[-5:, with_close.columns.get_loc("is_session_close")] = True
    flagged = prepare_backtest_arrays(with_close, trading_day_entries=False)
    assert not np.array_equal(none.is_session_close_arr, flagged.is_session_close_arr)
    flipped = with_close.copy()
    flipped["is_session_close"] = True
    flipped_prep = prepare_backtest_arrays(flipped, trading_day_entries=False)
    assert not np.array_equal(flagged.is_session_close_arr, flipped_prep.is_session_close_arr)
    again = prepare_backtest_arrays(with_close, trading_day_entries=False)
    assert np.array_equal(again.is_session_close_arr, flagged.is_session_close_arr)
    same_count = with_close.copy()
    same_count["is_session_close"] = False
    same_count.iloc[0, same_count.columns.get_loc("is_session_close")] = True
    same_count.iloc[-1, same_count.columns.get_loc("is_session_close")] = True
    same_count.iloc[3:6, same_count.columns.get_loc("is_session_close")] = True
    other_interior = with_close.copy()
    other_interior["is_session_close"] = False
    other_interior.iloc[0, other_interior.columns.get_loc("is_session_close")] = True
    other_interior.iloc[-1, other_interior.columns.get_loc("is_session_close")] = True
    other_interior.iloc[8:11, other_interior.columns.get_loc("is_session_close")] = True
    a = prepare_backtest_arrays(same_count, trading_day_entries=False)
    b = prepare_backtest_arrays(other_interior, trading_day_entries=False)
    assert int(np.sum(a.is_session_close_arr)) == int(np.sum(b.is_session_close_arr))
    assert not np.array_equal(a.is_session_close_arr, b.is_session_close_arr)


def test_trading_day_entries_do_not_share_mask_arrays():
    # 16:55 ET through 18:34 ET so the 18:00 reopen carve-out is in-sample.
    data = _ohlcv("2026-06-01 20:55", 100)
    calendar_day = prepare_backtest_arrays(data, trading_day_entries=False)
    trading_day = prepare_backtest_arrays(data, trading_day_entries=True)
    assert not np.array_equal(calendar_day.entry_block_arr, trading_day.entry_block_arr)
    assert calendar_day.entry_block_arr is not trading_day.entry_block_arr

    original = calendar_day.entry_block_arr.copy()
    mutated = False
    try:
        calendar_day.entry_block_arr[0] = not bool(calendar_day.entry_block_arr[0])
        mutated = True
    except (ValueError, RuntimeError):
        mutated = False
    again = prepare_backtest_arrays(data, trading_day_entries=False)
    if mutated:
        assert np.array_equal(again.entry_block_arr, original)
    else:
        assert np.array_equal(again.entry_block_arr, original)


def test_changing_tp_sl_still_changes_trades():
    data = _ohlcv("2026-06-01 14:00", 120)
    # Ramp the range so 8-tick TP (2.0 pts) is hit and 400-tick TP is not.
    data["High"] = data["Open"] + np.linspace(0.25, 6.0, len(data))
    data["Close"] = data["Open"] + np.linspace(0.0, 4.0, len(data))
    signals = _signals(data.index, long_at=(data.index[5],))
    bt = VectorizedBacktester(dict(_INST))
    wide = bt.run(data, signals, tp_ticks=400, sl_ticks=400)
    tight = bt.run(data, signals, tp_ticks=8, sl_ticks=8)
    assert not _trade_view(wide).equals(_trade_view(tight))
    assert tight.iloc[0]["ExitReason"] == "TP"
    assert wide.iloc[0]["ExitReason"] != "TP"


def test_warm_prep_ms_cheaper_or_cache_hit_on_20k_bars():
    data = _ohlcv("2026-06-01 04:00", 20_000)
    signals = _signals(data.index, long_every=50)
    bt = VectorizedBacktester(dict(_INST))
    # Compile Numba outside the measured pair.
    bt.run(data.iloc[:64], signals.iloc[:64], tp_ticks=400, sl_ticks=400)

    cold_ms = []
    warm_ms = []
    for _ in range(3):
        clear_prepared_cache()
        bt.run(data, signals, tp_ticks=400, sl_ticks=400)
        cold_ms.append(float(bt._last_timing["prep_ms"]))
        bt.run(data, signals, tp_ticks=400, sl_ticks=400)
        warm_ms.append(float(bt._last_timing["prep_ms"]))

    stats = get_prepared_cache_stats()
    faster = min(warm_ms) < max(cold_ms)
    # Timing can be noisy on a short synthetic; a cache hit is the behavioral
    # contract. Record timings: cold={cold_ms} warm={warm_ms}
    assert faster or stats["hits"] >= 1, (
        f"warm prep was not cheaper and cache did not hit; "
        f"cold_ms={cold_ms} warm_ms={warm_ms} stats={stats}"
    )


def test_prepared_lru_does_not_grow_past_max():
    assert MAX_PREPARED_CACHE == 8
    clear_prepared_cache()
    for day in range(10):
        data = _ohlcv(pd.Timestamp("2026-01-02") + pd.Timedelta(days=day), 40)
        prepare_backtest_arrays(data, trading_day_entries=False)
    stats = get_prepared_cache_stats()
    assert stats["size"] == MAX_PREPARED_CACHE
    assert stats["size"] <= 8


def test_prepared_arrays_are_nonwriteable_or_copied():
    data = _ohlcv("2026-06-01 14:00", 32)
    first = prepare_backtest_arrays(data, trading_day_entries=False)
    original = float(first.opens[0])
    mutated = False
    try:
        first.opens[0] = 999.0
        mutated = True
    except (ValueError, RuntimeError):
        mutated = False
    second = prepare_backtest_arrays(data, trading_day_entries=False)
    if mutated:
        assert float(second.opens[0]) == original
        assert float(second.opens[0]) != 999.0
    else:
        assert float(second.opens[0]) == original
        assert not first.opens.flags.writeable
