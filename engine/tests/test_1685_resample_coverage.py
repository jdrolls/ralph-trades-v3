"""Regression tests for #1685 coverage-aware resampling."""

from __future__ import annotations

import pandas as pd

from src.data.resampling import (
    COVERAGE_FEED_GAP,
    COVERAGE_SPARSE_NO_TRADE,
    COVERAGE_UNKNOWN_GAP,
    COVERAGE_STATUS,
    EXPECTED_INTERVAL_COUNT,
    GAP_STATUS,
    LAST_SOURCE_TIMESTAMP,
    SESSION_BOUNDARY_RELEVANT,
    SELECTION_ELIGIBLE,
    SOURCE_COUNT,
    SYNTHETIC_SOURCE_BAR,
    cme_globex_session_windows,
    filter_selection_eligible,
    resample_ohlcv_with_coverage,
)
from src.data.loader import DataLoader, resample_to_continuous


def _bars(minutes: list[int], *, start: str = "2026-09-01 14:00") -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [pd.Timestamp(start) + pd.Timedelta(minutes=minute) for minute in minutes]
    )
    values = [float(i + 1) for i in range(len(index))]
    return pd.DataFrame(
        {
            "Open": values,
            "High": [value + 1 for value in values],
            "Low": [value - 1 for value in values],
            "Close": values,
            "Volume": [10.0] * len(index),
        },
        index=index,
    )


def test_partial_interior_and_final_buckets_are_marked_and_rejected():
    # Minute 2 is an interior source gap in the first bucket; the final bucket
    # has only two of five source minutes. Neither can become valid selection
    # evidence merely because pandas has enough values to aggregate it.
    source = _bars([0, 1, 3, 4, 5, 6, 7])
    result = resample_ohlcv_with_coverage(source, "5m")

    assert list(result.index) == [
        pd.Timestamp("2026-09-01 14:05"),
        pd.Timestamp("2026-09-01 14:10"),
    ]
    assert result.iloc[0][SOURCE_COUNT] == 4
    assert result.iloc[0][EXPECTED_INTERVAL_COUNT] == 5
    assert result.iloc[0][COVERAGE_STATUS] == COVERAGE_UNKNOWN_GAP
    assert result.iloc[0][GAP_STATUS] == "unknown_gap"
    assert bool(result.iloc[0][SELECTION_ELIGIBLE]) is False
    # No close/open/high/low/volume value was manufactured by a forward fill.
    assert result.iloc[0]["Close"] == 4.0
    assert result.iloc[0][LAST_SOURCE_TIMESTAMP] == pd.Timestamp("2026-09-01 14:04")
    assert result.iloc[1][SOURCE_COUNT] == 3
    assert result.iloc[1][COVERAGE_STATUS] == COVERAGE_UNKNOWN_GAP
    assert filter_selection_eligible(result).empty


def test_known_feed_gap_is_distinct_from_known_no_trade_interval():
    source = _bars([0, 1, 3, 4])
    feed_gap = resample_ohlcv_with_coverage(
        source,
        "5m",
        known_feed_gaps=[("2026-09-01 14:02", "2026-09-01 14:03")],
    )
    assert feed_gap.iloc[0][COVERAGE_STATUS] == COVERAGE_FEED_GAP
    assert bool(feed_gap.iloc[0][SELECTION_ELIGIBLE]) is False

    no_trade = resample_ohlcv_with_coverage(
        source,
        "5m",
        known_no_trade_intervals=[("2026-09-01 14:02", "2026-09-01 14:03")],
    )
    assert no_trade.iloc[0][COVERAGE_STATUS] == COVERAGE_SPARSE_NO_TRADE
    assert bool(no_trade.iloc[0][SELECTION_ELIGIBLE]) is True
    assert len(filter_selection_eligible(no_trade)) == 1


def test_explicit_single_print_sparse_policy_is_shared_and_feed_provenance_wins():
    source = _bars([0])
    no_trade = [("2026-09-01 14:01", "2026-09-01 14:05")]
    historical = resample_ohlcv_with_coverage(
        source, "5m", label="right", known_no_trade_intervals=no_trade
    )
    live = resample_ohlcv_with_coverage(
        source, "5m", label="left", known_no_trade_intervals=no_trade
    )

    for result in (historical, live):
        assert result.iloc[0][COVERAGE_STATUS] == COVERAGE_SPARSE_NO_TRADE
        assert result.iloc[0][GAP_STATUS] == "known_no_trade"
        assert bool(result.iloc[0][SELECTION_ELIGIBLE]) is True

    known_gap = resample_ohlcv_with_coverage(
        source,
        "5m",
        known_feed_gaps=[("2026-09-01 14:01", "2026-09-01 14:05")],
        known_no_trade_intervals=no_trade,
    )
    assert known_gap.iloc[0][COVERAGE_STATUS] == COVERAGE_FEED_GAP
    assert bool(known_gap.iloc[0][SELECTION_ELIGIBLE]) is False


def test_duplicate_source_minute_cannot_hide_a_different_missing_minute():
    source = _bars([0, 1, 2, 3])
    source = pd.concat([source, source.iloc[[-1]]]).sort_index()
    result = resample_ohlcv_with_coverage(source, "5m")

    assert result.iloc[0][SOURCE_COUNT] == 4
    assert result.iloc[0][COVERAGE_STATUS] == COVERAGE_UNKNOWN_GAP
    assert bool(result.iloc[0][SELECTION_ELIGIBLE]) is False


def test_selection_filter_keeps_only_contiguous_suffix_after_gap():
    source = _bars([0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14])
    result = resample_ohlcv_with_coverage(source, "5m")
    eligible = filter_selection_eligible(result)

    assert list(eligible.index) == [pd.Timestamp("2026-09-01 14:15")]
    assert eligible.attrs["coverage_summary"]["selection_rejected_bars"] == 2


def test_session_boundary_short_bucket_uses_permitted_minutes_not_blanket_five():
    source = _bars([2, 3, 4])
    result = resample_ohlcv_with_coverage(
        source,
        "5m",
        session_windows=[("2026-09-01 14:02", "2026-09-01 14:05")],
    )
    row = result.iloc[0]
    assert row[EXPECTED_INTERVAL_COUNT] == 3
    assert bool(row[SESSION_BOUNDARY_RELEVANT]) is True
    assert row[SOURCE_COUNT] == 3
    assert row[COVERAGE_STATUS] == "complete"
    assert bool(row[SELECTION_ELIGIBLE]) is True


def test_out_of_session_print_is_not_vacuously_complete():
    source = _bars([0])
    result = resample_ohlcv_with_coverage(
        source,
        "5m",
        session_windows=[("2026-09-01 15:00", "2026-09-01 16:00")],
    )

    assert result.empty


def test_out_of_session_print_does_not_break_cross_session_history():
    source = _bars([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
    result = resample_ohlcv_with_coverage(
        source,
        "5m",
        session_windows=[
            ("2026-09-01 14:00", "2026-09-01 14:05"),
            ("2026-09-01 14:06", "2026-09-01 14:10"),
        ],
    )

    eligible = filter_selection_eligible(result)
    assert list(eligible.index) == [
        pd.Timestamp("2026-09-01 14:05"),
        pd.Timestamp("2026-09-01 14:10"),
    ]


def test_historical_right_label_and_live_left_label_have_same_values_and_status():
    source = _bars([0, 1, 2, 3, 4])
    historical = resample_ohlcv_with_coverage(source, "5m", label="right")
    live = resample_ohlcv_with_coverage(source, "5m", label="left")

    assert historical.index[0] == pd.Timestamp("2026-09-01 14:05")
    assert live.index[0] == pd.Timestamp("2026-09-01 14:00")
    assert historical.iloc[0][["Open", "High", "Low", "Close", "Volume"]].to_dict() == live.iloc[0][["Open", "High", "Low", "Close", "Volume"]].to_dict()
    for column in (SOURCE_COUNT, EXPECTED_INTERVAL_COUNT, COVERAGE_STATUS, GAP_STATUS, SELECTION_ELIGIBLE):
        assert historical.iloc[0][column] == live.iloc[0][column]


def test_forward_filled_minute_is_not_recounted_as_source_evidence():
    source = _bars([0, 1, 3, 4])
    continuous = resample_to_continuous(source)
    assert SYNTHETIC_SOURCE_BAR in continuous.columns
    assert int(continuous[SYNTHETIC_SOURCE_BAR].sum()) == 1

    result = resample_ohlcv_with_coverage(continuous, "5m")
    assert result.iloc[0][SOURCE_COUNT] == 4
    assert result.iloc[0][COVERAGE_STATUS] == COVERAGE_UNKNOWN_GAP
    assert bool(result.iloc[0][SELECTION_ELIGIBLE]) is False


def test_multi_timeframe_loader_never_returns_forward_filled_1m_evidence(monkeypatch):
    source = _bars([0, 1, 3, 4])
    continuous = resample_to_continuous(source)
    loader = DataLoader.__new__(DataLoader)
    monkeypatch.setattr(loader, "get_data", lambda *_args, **_kwargs: continuous)

    result = loader.get_multi_timeframe_data("TEST", ["1m", "5m"], resample=True)

    assert list(result["1m"].index) == list(source.index)
    assert SYNTHETIC_SOURCE_BAR in result["1m"].columns
    assert result["5m"].empty


def test_multi_timeframe_loader_propagates_session_boundary_policy(monkeypatch):
    source = _bars([2, 3, 4])
    source.attrs["coverage_session_windows"] = [
        ("2026-09-01 14:02", "2026-09-01 14:05")
    ]
    loader = DataLoader.__new__(DataLoader)
    monkeypatch.setattr(loader, "get_data", lambda *_args, **_kwargs: source)

    result = loader.get_multi_timeframe_data("TEST", ["1m", "5m"])

    assert len(result["5m"]) == 1
    assert bool(result["5m"].iloc[0][SESSION_BOUNDARY_RELEVANT]) is True
    assert bool(result["5m"].iloc[0][SELECTION_ELIGIBLE]) is True


def test_cme_session_windows_are_built_in_source_timezone():
    index = pd.date_range("2026-09-07 22:00", "2026-09-08 21:00", freq="h")
    windows = cme_globex_session_windows(index, "NQ.v.0")

    assert (
        pd.Timestamp("2026-09-07 22:00"),
        pd.Timestamp("2026-09-08 21:00"),
    ) in windows
    # Labor Day's product calendar closes equity futures at 13:00 ET.
    assert (
        pd.Timestamp("2026-09-06 22:00"),
        pd.Timestamp("2026-09-07 17:00"),
    ) in windows


def test_data_loader_attaches_production_session_provenance(tmp_path, monkeypatch):
    source = _bars([0, 1, 2, 3, 4], start="2026-09-07 14:00")
    monkeypatch.setattr(DataLoader, "_global_cache_signatures", {})
    monkeypatch.setattr(DataLoader, "_global_cache_provenance", {})
    loader = DataLoader(cache_dir=str(tmp_path))
    loader._data_cache = {"NQ": source}

    result = loader.get_data("NQ.v.0")

    assert result.attrs["coverage_instrument_id"] == "NQ"
    assert result.attrs["coverage_session_windows"]


def test_ibkr_feed_attaches_observed_outage_provenance():
    from src.tradovate.ibkr_feed import IBKRFeed

    feed = IBKRFeed()
    instrument = "ES.v.0"
    source = _bars([0, 1, 3, 4])
    feed._bars[instrument] = [
        {
            "timestamp": timestamp.to_pydatetime(),
            "open": row.Open,
            "high": row.High,
            "low": row.Low,
            "close": row.Close,
            "volume": row.Volume,
        }
        for timestamp, row in source.iterrows()
    ]
    feed._known_feed_gaps = [
        (
            pd.Timestamp("2026-09-01 14:02").to_pydatetime(),
            pd.Timestamp("2026-09-01 14:03").to_pydatetime(),
        )
    ]

    live = feed.get_bars(instrument)
    result = resample_ohlcv_with_coverage(
        live,
        "5m",
        label="left",
        session_windows=live.attrs["coverage_session_windows"],
        known_feed_gaps=live.attrs["known_feed_gaps"],
    )

    assert live.attrs["coverage_instrument_id"] == instrument
    assert result.iloc[0][COVERAGE_STATUS] == COVERAGE_FEED_GAP
    assert bool(result.iloc[0][SELECTION_ELIGIBLE]) is False
