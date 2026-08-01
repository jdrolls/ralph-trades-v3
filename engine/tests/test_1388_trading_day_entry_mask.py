"""Regression tests for the #1388 trading-day entry and force-exit masks."""

import numpy as np
import pandas as pd

from src.backtest.vectorized import (
    VectorizedBacktester,
    session_close_mask,
    session_masks,
)


_INST = {"tick_size": 0.25, "point_value": 20.0, "fee": 0.0, "slippage_eta": 0.0}


def _frame(start, periods):
    """Deterministic 1m UTC-naive OHLCV, matching the production loader shape."""
    index = pd.date_range(start, periods=periods, freq="1min")
    opens = np.full(periods, 100.0)
    return pd.DataFrame(
        {
            "Open": opens,
            "High": opens + 0.1,
            "Low": opens - 0.1,
            "Close": opens,
            "Volume": np.full(periods, 1000.0),
        },
        index=index,
    )


def _et_index(index):
    return pd.DatetimeIndex(index).tz_localize("UTC").tz_convert("America/New_York")


def _signals(index, long_times=()):
    values = np.zeros(len(index), dtype=bool)
    for timestamp in long_times:
        values[index.get_loc(timestamp)] = True
    return pd.DataFrame({"entry_long": values, "entry_short": False}, index=index)


def _run(data, signals, trading_day_entries):
    return VectorizedBacktester(
        dict(_INST, trading_day_entries=trading_day_entries)
    ).run(data, signals, tp_ticks=400, sl_ticks=400)


def test_masks_default_off_are_byte_identical_to_legacy_mask():
    # June is EDT: 04:00 UTC through 03:59 UTC spans exactly one ET calendar day.
    data = _frame("2026-06-01 04:00", 24 * 60)
    legacy = session_close_mask(data)
    force_exit, entry_block = session_masks(data)

    assert np.array_equal(force_exit, legacy)
    assert np.array_equal(entry_block, legacy)


def test_entry_block_admits_globex_reopen_and_rejects_the_halt():
    data = _frame("2026-06-01 04:00", 24 * 60)
    et = _et_index(data.index)
    _, entry_block = session_masks(data, trading_day_entries=True)

    assert entry_block[(et.hour == 17)].all()
    assert entry_block[(et.hour == 16) & (et.minute == 59)].all()
    assert not entry_block[(et.hour >= 18) & (et.hour <= 23)].any()
    assert not entry_block[(et.hour < 16) | ((et.hour == 16) & (et.minute < 59))].any()


def test_friday_evening_and_saturday_are_not_a_reopen():
    """18:00 ET is only a reopen Sun-Thu.

    CME closes Friday 17:00 ET and does not reopen until Sunday 18:00 ET, so a
    Friday-evening or Saturday bar is not the start of a trading day. Admitting one
    would open a position that is then held across the weekend. Real CME data carries
    no such bars, but a resampled/forward-filled frame can manufacture them.
    """
    # 2026-06-05 is a Friday; the frame runs Fri 16:55 ET through Sun 19:00 ET.
    data = _frame("2026-06-05 20:55", 48 * 60 + 130)
    et = _et_index(data.index)
    _, entry_block = session_masks(data, trading_day_entries=True)

    # Only the 18:00+ ET band is in scope: those are the bars the reopen carve-out could
    # wrongly un-block. Saturday DAYTIME was never blocked under the legacy model either
    # (it is simply not "at or after the close"), so it is out of scope here.
    friday_evening = (et.weekday == 4) & (et.hour >= 18)
    saturday_evening = (et.weekday == 5) & (et.hour >= 18)
    sunday_reopen = (et.weekday == 6) & (et.hour >= 18)

    assert friday_evening.any() and saturday_evening.any() and sunday_reopen.any()
    assert entry_block[friday_evening].all(), "Friday evening is not a reopen"
    assert entry_block[saturday_evening].all(), "Saturday evening is not a reopen"
    assert not entry_block[sunday_reopen].any(), "Sunday 18:00 ET starts Monday's session"


def test_force_exit_still_fires_at_1659_et():
    data = _frame("2026-06-01 20:55", 10)  # 16:55-17:04 ET
    signal_time = pd.Timestamp("2026-06-01 20:57")  # opens at 16:58 ET
    expected_exit = pd.Timestamp("2026-06-01 20:59")

    for trading_day_entries in (False, True):
        trades = _run(data, _signals(data.index, [signal_time]), trading_day_entries)
        assert len(trades) == 1
        assert trades.iloc[0]["ExitReason"] == "SESSION_CLOSE"
        assert trades.iloc[0]["ExitTime"] == expected_exit


def test_force_exit_honours_holiday_early_close():
    data = _frame("2026-07-02 16:55", 10)  # 12:55-13:04 ET, early close at 13:00
    signal_time = pd.Timestamp("2026-07-02 16:57")  # opens at 12:58 ET
    expected_exit = pd.Timestamp("2026-07-02 17:00")

    for trading_day_entries in (False, True):
        trades = _run(data, _signals(data.index, [signal_time]), trading_day_entries)
        assert len(trades) == 1
        assert trades.iloc[0]["ExitReason"] == "SESSION_CLOSE"
        assert trades.iloc[0]["ExitTime"] == expected_exit


def test_overnight_hold_exits_at_next_day_1659_et():
    # Monday 18:58 ET through Tuesday 17:01 ET; signal at 19:00 ET opens at 19:01.
    data = _frame("2026-06-01 22:58", 1324)
    signal_time = pd.Timestamp("2026-06-01 23:00")
    expected_exit = pd.Timestamp("2026-06-02 20:59")
    signals = _signals(data.index, [signal_time])

    old = _run(data, signals, trading_day_entries=False)
    new = _run(data, signals, trading_day_entries=True)

    assert len(old) == 0
    assert len(new) == 1
    assert new.iloc[0]["EntryTime"] == pd.Timestamp("2026-06-01 23:01")
    assert new.iloc[0]["ExitReason"] == "SESSION_CLOSE"
    assert new.iloc[0]["ExitTime"] == expected_exit


def test_flag_defaults_off_from_env(monkeypatch):
    monkeypatch.delenv("RALPH_TRADING_DAY_ENTRIES", raising=False)
    assert VectorizedBacktester({}).trading_day_entries is False

    monkeypatch.setenv("RALPH_TRADING_DAY_ENTRIES", "true")
    assert VectorizedBacktester({}).trading_day_entries is True
