"""#1323 — the HTF backtest entry index was one 1-minute bar late.

Background. `loader.resample_to_timeframe` labels an aggregated HTF bar at its RIGHT
edge (#827), so the 5m bucket [13:30, 13:35) is stamped 13:35 — the instant it becomes
knowable. `main.py` then reindexes that signal frame onto the 1m index, landing the
signal on the 1m bar labelled 13:35, whose OWN open is 13:35:00. The backtester's
`opens[i + 1]` then entered at the 13:36 bar — waiting for bar completion a SECOND
time, because the right-edge label already performed that wait.

`opens[i + 1]` is correct for a natively-1m signal (bar `i` is only complete at bar
`i + 1`'s open) and wrong for a right-edge-labelled HTF signal. Fleet measurement over
8,414 live/backtest pairs: `bt_t mod bar == 60` for BOTH 5m and 15m seats and `== 0`
for 1m seats — a 300s and a 900s bar sharing a +60s offset can only be a one-MINUTE
step, which is what these tests pin.
"""

import numpy as np
import pandas as pd
import pytest

from src.backtest.vectorized import VectorizedBacktester, VectorizedBacktesterLegacy
from src.backtest.signal_align import align_signals_to_1m


TICK = 0.25
CONFIG = {"tick_size": TICK, "point_value": 20.0, "fee": 0.0, "slippage_eta": 0.0}

# 13:30 UTC = 09:30 ET — an RTH 5m grid boundary, so the bucket [13:30, 13:35) is
# labelled 13:35 by the right-edge convention and the entry decision instant is
# 13:35:00 sharp.
BASE = pd.Timestamp("2026-07-28 13:30:00", tz="UTC")


def _frame(n=20, start=BASE, step="1min", open_series=None, high=None, low=None):
    """A 1m OHLCV frame with a flat, drift-free price unless overridden."""
    idx = pd.date_range(start, periods=n, freq=step, tz="UTC")
    opens = np.full(n, 100.0) if open_series is None else np.asarray(open_series, float)
    return pd.DataFrame(
        {
            "Open": opens,
            "High": opens + 1.0 if high is None else np.asarray(high, float),
            "Low": opens - 1.0 if low is None else np.asarray(low, float),
            "Close": opens,
            "Volume": np.full(n, 1000.0),
        },
        index=idx,
    )


def _signals(index, long_at=None, short_at=None):
    s = pd.DataFrame(
        {
            "entry_long": np.zeros(len(index), dtype=bool),
            "entry_short": np.zeros(len(index), dtype=bool),
        },
        index=index,
    )
    if long_at is not None:
        s.iloc[long_at, s.columns.get_loc("entry_long")] = True
    if short_at is not None:
        s.iloc[short_at, s.columns.get_loc("entry_short")] = True
    return s


class TestEntryInstant:
    """The core defect: which bar's open does an HTF signal fill at?"""

    def _run(self, offset):
        # A rising ramp so each bar's open is distinguishable by price alone.
        opens = 100.0 + np.arange(20) * 1.0
        df = _frame(20, open_series=opens)
        # The signal sits on the bar labelled 13:35 (index 5) — the 5m bucket close.
        sig = _signals(df.index, long_at=5)
        bt = VectorizedBacktester(CONFIG)
        return bt.run(df, sig, tp_ticks=400, sl_ticks=400, entry_offset_bars=offset)

    def test_htf_offset_zero_enters_at_the_bucket_close_bar(self):
        """offset=0 → fill at 13:35:00, the instant the HTF bucket closed."""
        trades = self._run(0)
        assert len(trades) == 1
        assert trades.iloc[0]["EntryTime"] == pd.Timestamp("2026-07-28 13:35:00", tz="UTC")
        # index 5 of the ramp
        assert trades.iloc[0]["EntryPrice"] == pytest.approx(105.0)

    def test_legacy_offset_one_enters_a_minute_late(self):
        """offset=1 reproduces today's (defective, for HTF) behavior exactly."""
        trades = self._run(1)
        assert len(trades) == 1
        assert trades.iloc[0]["EntryTime"] == pd.Timestamp("2026-07-28 13:36:00", tz="UTC")
        assert trades.iloc[0]["EntryPrice"] == pytest.approx(106.0)

    def test_the_gap_between_the_two_is_exactly_one_minute(self):
        """This 60s — not one base-timeframe bar — is the whole of #1323."""
        delta = self._run(1).iloc[0]["EntryTime"] - self._run(0).iloc[0]["EntryTime"]
        assert delta == pd.Timedelta(seconds=60)


class TestEntryBarExitIsEvaluated:
    """Regression: with offset=0 the entry bar's OWN high/low must still be tested.

    Resuming the scan at `i + 1` after an offset=0 entry would skip the entry bar's
    TP/SL check and make the backtest optimistic — it would miss a stop-out that
    happened inside the very bar it entered on.
    """

    def test_stop_on_the_entry_bar_is_honoured(self):
        n = 20
        opens = np.full(n, 100.0)
        highs = opens + 0.5
        lows = opens - 0.5
        # Bar 5 (the entry bar under offset=0) plunges far below the stop.
        lows[5] = 80.0
        df = _frame(n, open_series=opens, high=highs, low=lows)
        sig = _signals(df.index, long_at=5)

        bt = VectorizedBacktester(CONFIG)
        # sl 20 ticks = 5.0 points → stop at 95.0, breached by the entry bar's low.
        trades = bt.run(df, sig, tp_ticks=400, sl_ticks=20, entry_offset_bars=0)

        assert len(trades) == 1
        t = trades.iloc[0]
        assert t["EntryTime"] == pd.Timestamp("2026-07-28 13:35:00", tz="UTC")
        assert t["ExitReason"] == "SL", (
            "entry-bar stop was not evaluated — the scan skipped the entry bar, "
            "which makes the backtest optimistic (#1323)"
        )
        assert t["ExitTime"] == t["EntryTime"], "the stop happened on the entry bar itself"


class TestNativeOneMinuteUnchanged:
    """A natively-1m signal must be byte-identical to today. offset stays 1."""

    def test_default_is_offset_one(self):
        opens = 100.0 + np.arange(20) * 1.0
        df = _frame(20, open_series=opens)
        sig = _signals(df.index, long_at=5)
        bt = VectorizedBacktester(CONFIG)

        default = bt.run(df, sig, tp_ticks=400, sl_ticks=400)
        explicit = bt.run(df, sig, tp_ticks=400, sl_ticks=400, entry_offset_bars=1)
        pd.testing.assert_frame_equal(default, explicit)

    def test_short_side_matches_long_side_semantics(self):
        opens = 100.0 + np.arange(20) * 1.0
        df = _frame(20, open_series=opens)
        sig = _signals(df.index, short_at=5)
        bt = VectorizedBacktester(CONFIG)
        trades = bt.run(df, sig, tp_ticks=400, sl_ticks=400, entry_offset_bars=0)
        assert trades.iloc[0]["EntryTime"] == pd.Timestamp("2026-07-28 13:35:00", tz="UTC")


class TestBounds:
    """A signal at the frame edge must not IndexError under either offset."""

    @pytest.mark.parametrize("offset", [0, 1])
    def test_signal_on_final_bar(self, offset):
        df = _frame(10)
        sig = _signals(df.index, long_at=len(df) - 1)
        bt = VectorizedBacktester(CONFIG)
        trades = bt.run(df, sig, tp_ticks=400, sl_ticks=400, entry_offset_bars=offset)
        assert isinstance(trades, pd.DataFrame)

    @pytest.mark.parametrize("bad", [-1, "1", True, 1.5])
    def test_invalid_offset_rejected(self, bad):
        df = _frame(10)
        sig = _signals(df.index, long_at=3)
        bt = VectorizedBacktester(CONFIG)
        with pytest.raises((TypeError, ValueError)):
            bt.run(df, sig, tp_ticks=400, sl_ticks=400, entry_offset_bars=bad)


class TestLegacyBacktesterParity:
    """The pure-Python fallback must carry the same semantics as the njit kernel."""

    def test_legacy_offset_zero_enters_at_bucket_close(self):
        opens = 100.0 + np.arange(20) * 1.0
        df = _frame(20, open_series=opens)
        sig = _signals(df.index, long_at=5)
        trades = VectorizedBacktesterLegacy(CONFIG).run(
            df, sig, tp_ticks=400, sl_ticks=400, entry_offset_bars=0
        )
        assert len(trades) == 1
        assert trades.iloc[0]["EntryTime"] == pd.Timestamp("2026-07-28 13:35:00", tz="UTC")


class TestAlignSignalsToOneMinute:
    """The helper is the single place that decides the offset — pin its truth table."""

    def _idx(self, n=20):
        return pd.date_range(BASE, periods=n, freq="1min", tz="UTC")

    def test_htf_reindex_with_fix_on_yields_offset_zero(self):
        idx = self._idx(20)
        htf = _signals(pd.date_range(BASE, periods=4, freq="5min", tz="UTC"), long_at=1)
        aligned, offset = align_signals_to_1m(htf, idx, base_timeframe="5m", htf_fix=True)
        assert len(aligned) == len(idx)
        assert offset == 0

    def test_htf_reindex_with_fix_off_preserves_legacy_offset(self):
        idx = self._idx(20)
        htf = _signals(pd.date_range(BASE, periods=4, freq="5min", tz="UTC"), long_at=1)
        aligned, offset = align_signals_to_1m(htf, idx, base_timeframe="5m", htf_fix=False)
        assert len(aligned) == len(idx)
        assert offset == 1, "flag OFF must be byte-identical to today"

    def test_native_1m_never_shifts(self):
        idx = self._idx(20)
        sig = _signals(idx, long_at=5)
        _, offset = align_signals_to_1m(sig, idx, base_timeframe="1m", htf_fix=True)
        assert offset == 1

    def test_no_reindex_means_no_shift(self):
        """Trend MTF: base_timeframe says 15m but signals are already 1m-native.

        This is the fleet control group — same timeframe label, no reindex, and
        measurement shows it carries no offset. The helper must not shift it.
        """
        idx = self._idx(20)
        sig = _signals(idx, long_at=5)
        aligned, offset = align_signals_to_1m(sig, idx, base_timeframe="15m", htf_fix=True)
        assert offset == 1
        assert aligned is sig or len(aligned) == len(idx)

    def test_length_mismatch_after_reindex_is_fail_closed(self):
        idx = self._idx(20)
        htf = _signals(pd.date_range("2030-01-01", periods=4, freq="5min", tz="UTC"), long_at=1)
        aligned, _ = align_signals_to_1m(htf, idx, base_timeframe="5m", htf_fix=True)
        # A wholly disjoint index still reindexes to the right LENGTH (all False),
        # which is the documented fail-safe: no signals rather than misaligned ones.
        assert len(aligned) == len(idx)
        assert not aligned["entry_long"].any()
