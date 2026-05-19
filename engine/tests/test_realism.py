from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd

from src.learning.realism import compute_bar_range_realism_score


def _make_db_context(session: MagicMock) -> MagicMock:
    ctx = MagicMock()
    ctx.__enter__.return_value = session
    ctx.__exit__.return_value = False
    return ctx


def _make_query(first_result) -> MagicMock:
    query = MagicMock()
    filtered = MagicMock()
    filtered.first.side_effect = first_result
    query.filter.return_value = filtered
    return query


def _make_bars(
    start: str,
    periods: int,
    high_low_range: float,
    freq: str = "1min",
) -> pd.DataFrame:
    index = pd.date_range(start=start, periods=periods, freq=freq, tz="UTC")
    open_prices = [100.0] * periods
    high_prices = [100.0 + high_low_range] * periods
    low_prices = [100.0] * periods
    close_prices = [100.0 + (high_low_range / 2.0)] * periods
    volume = [1000] * periods
    return pd.DataFrame(
        {
            "Open": open_prices,
            "High": high_prices,
            "Low": low_prices,
            "Close": close_prices,
            "Volume": volume,
        },
        index=index,
    )


@patch("src.learning.realism.get_db")
@patch("src.learning.realism.DataLoader")
def test_normal_ratio_passes(mock_data_loader, mock_get_db):
    session = MagicMock()
    session.query.side_effect = [
        _make_query([MagicMock(tick_size=1.0)]),
        _make_query([MagicMock(tick_size=1.0)]),
    ]
    mock_get_db.return_value = _make_db_context(session)

    mock_data_loader.return_value.get_data.return_value = _make_bars(
        start="2026-01-01",
        periods=10,
        high_low_range=20.0,
    )

    with patch(
        "src.learning.realism.resample_to_timeframe",
        return_value=_make_bars(
            start="2026-01-01",
            periods=10,
            high_low_range=20.0,
            freq="5min",
        ),
    ):
        score, penalty = compute_bar_range_realism_score("YM.v.0", "5m", 10)
        assert score == 0.5
        assert penalty is None

        score, penalty = compute_bar_range_realism_score("YM.v.0", "5m", 4)
        assert score == 0.2
        assert penalty == "tight_sl_vs_bar_range"


def test_invalid_sl_ticks_returns_none():
    score, penalty = compute_bar_range_realism_score("YM.v.0", "1m", 0)
    assert score is None
    assert penalty == "invalid_sl_ticks"


@patch("src.learning.realism.get_db")
@patch("src.learning.realism.DataLoader")
def test_no_bars_returns_none_with_no_bars_reason(mock_data_loader, mock_get_db):
    session = MagicMock()
    session.query.return_value = _make_query([MagicMock(tick_size=1.0)])
    mock_get_db.return_value = _make_db_context(session)
    mock_data_loader.return_value.get_data.return_value = pd.DataFrame(
        columns=["Open", "High", "Low", "Close", "Volume"]
    )

    score, penalty = compute_bar_range_realism_score("YM.v.0", "1m", 5)

    assert score is None
    assert penalty == "no_bars_in_lookback"


@patch("src.learning.realism.get_db")
@patch("src.learning.realism.DataLoader")
def test_instrument_not_found_returns_none(mock_data_loader, mock_get_db):
    session = MagicMock()
    session.query.return_value = _make_query([None, None])
    mock_get_db.return_value = _make_db_context(session)

    score, penalty = compute_bar_range_realism_score("YM.v.0", "1m", 5)

    assert score is None
    assert penalty == "instrument_not_found"
    mock_data_loader.return_value.get_data.assert_not_called()


@patch("src.learning.realism.get_db")
@patch("src.learning.realism.DataLoader")
def test_lookback_window_uses_recent_bars_only(mock_data_loader, mock_get_db):
    session = MagicMock()
    session.query.return_value = _make_query([MagicMock(tick_size=1.0)])
    mock_get_db.return_value = _make_db_context(session)

    old_bars = _make_bars("2025-01-01", 185, 100.0, freq="1D")
    recent_bars = _make_bars("2025-07-05", 180, 10.0, freq="1D")
    bars = pd.concat([old_bars, recent_bars]).sort_index()
    mock_data_loader.return_value.get_data.return_value = bars

    score, penalty = compute_bar_range_realism_score(
        "YM.v.0",
        "1m",
        5,
        lookback_days=180,
    )

    assert score == 0.5
    assert penalty is None


@patch("src.learning.realism.get_db")
@patch("src.learning.realism.DataLoader")
def test_resample_applied_when_timeframe_not_1m(mock_data_loader, mock_get_db):
    session = MagicMock()
    session.query.return_value = _make_query([MagicMock(tick_size=1.0)])
    mock_get_db.return_value = _make_db_context(session)

    one_minute_bars = _make_bars(
        start="2026-01-01",
        periods=20,
        high_low_range=4.0,
    )
    mock_data_loader.return_value.get_data.return_value = one_minute_bars

    resampled_bars = _make_bars(
        start="2026-01-01",
        periods=4,
        high_low_range=20.0,
        freq="5min",
    )

    with patch(
        "src.learning.realism.resample_to_timeframe",
        return_value=resampled_bars,
    ) as mock_resample:
        score, penalty = compute_bar_range_realism_score("YM.v.0", "5m", 10)

    assert score == 0.5
    assert penalty is None
    mock_resample.assert_called_once_with(one_minute_bars, "5m")
