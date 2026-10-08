"""Tests for issue #2083: signal evaluation must use IBKR's FINAL 1m bar.

Incident (2026-10-01, strategy 913 micro_scalp GC 15m-from-1m): the executor
decided at 17:15:03.60 UTC on 1m bar 17:14 with close 4201.6. IBKR's final
value for that bar — delivered at 17:15:05.36 together with ``has_new_bar=True``
for 17:15 — was 4201.4, which flips ``entry_long@17:00`` to False. The
post-market backtest correctly showed zero signals; live entered long.

Two defects:

1. ``get_bars`` (and the session-close snapshot) treated bar ``T`` as final as
   soon as wall-clock ≥ T+60s. IBKR keepUpToDate keeps revising ``T`` for a few
   seconds after that; the final value only arrives with the successor bar.
2. On ``has_new_bar`` the feed persisted ``bars[-2]`` (the final ``T``) to
   ``live_bars`` but never wrote it back into the in-memory buffer, so
   ``buf[-1]`` could keep a stale intra-bar value for ``T`` even after the
   successor arrived.

Fix contract pinned here:

* the buffer always holds final values for every completed bar;
* the trailing buffered bar is final only once a successor is appended, or —
  fallback for thin instruments with no successor — wall-clock ≥ T + 60s +
  ``ralph_ibkr_bar_final_grace_seconds`` (default 10s);
* ``get_bars`` and the snapshot writer share that one rule;
* the executor merely DELAYS the decision until the final bar is visible —
  the candidate bar is evaluated exactly once, on final values, never skipped.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src.tradovate import ibkr_feed as ibkr_feed_module
from src.tradovate.ibkr_feed import IBKRFeed


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _bar(ts: datetime, close: float) -> dict:
    """Internal bar-dict shape produced by ``_bar_to_dict``."""
    return {
        "timestamp": ts,
        "open": close,
        "high": close + 0.5,
        "low": close - 0.5,
        "close": close,
        "volume": 10,
    }


def _ib_bar(ts: datetime, close: float) -> SimpleNamespace:
    """Minimal ib_async BarData shape consumed by ``_bar_to_dict``."""
    return SimpleNamespace(
        date=ts, open=close, high=close + 0.5, low=close - 0.5,
        close=close, volume=10,
    )


def _feed(instrument_id: str, bars: list[dict]) -> IBKRFeed:
    feed = IBKRFeed()
    feed._bars[instrument_id] = list(bars)
    return feed


def _clock(naive_utc: datetime):
    """Pin the feed's wall clock (shared seam for get_bars + snapshot)."""
    return patch.object(IBKRFeed, "_now_utc_naive", staticmethod(lambda: naive_utc))


def _grace(seconds):
    """Pin the configured finality grace."""
    return patch.object(ibkr_feed_module, "_bar_final_grace_seconds", lambda: seconds)


class _FakeDB:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, stmt, params=None):  # noqa: ANN001
        sql = str(stmt)
        if "SET LOCAL" in sql or "set_config(" in sql:
            return SimpleNamespace(rowcount=0)
        self.calls.append((sql, params or {}))
        return SimpleNamespace(rowcount=1)


class _FakeDBContext:
    def __init__(self, db) -> None:
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *exc) -> bool:
        return False


def _snapshot_minutes(feed: IBKRFeed, instrument_id: str, now: datetime) -> set[int]:
    db = _FakeDB()
    with _clock(now), patch(
        "src.database.connection.get_db", return_value=_FakeDBContext(db)
    ):
        feed.snapshot_md_feed_to_live_bars(instrument_id)
    return {p["bar_start_utc"].minute for _sql, p in db.calls}


_T13 = datetime(2026, 10, 1, 17, 13)
_T14 = datetime(2026, 10, 1, 17, 14)
_T15 = datetime(2026, 10, 1, 17, 15)


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def test_grace_setting_defaults_to_ten_seconds():
    from src.config import Settings

    assert Settings.model_fields["ralph_ibkr_bar_final_grace_seconds"].default == 10.0


@pytest.mark.parametrize("bad", [MagicMock(), "abc", float("nan"), float("inf"), None, True])
def test_grace_reader_fails_safe_to_default(bad):
    """A polluted/garbage setting must never silently shrink the grace."""
    settings = SimpleNamespace(ralph_ibkr_bar_final_grace_seconds=bad)
    with patch("src.config.get_settings", return_value=settings):
        assert ibkr_feed_module._bar_final_grace_seconds() == (
            ibkr_feed_module.DEFAULT_BAR_FINAL_GRACE_SECONDS
        )


def test_grace_reader_honors_valid_override():
    settings = SimpleNamespace(ralph_ibkr_bar_final_grace_seconds=4)
    with patch("src.config.get_settings", return_value=settings):
        assert ibkr_feed_module._bar_final_grace_seconds() == 4.0


# --------------------------------------------------------------------------
# Finality rule — trailing bar with no successor
# --------------------------------------------------------------------------


def test_trailing_bar_3s_past_minute_excluded_by_get_bars():
    """17:14 bar at 17:15:03 with no successor is still provisional."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with _clock(_T15 + timedelta(seconds=3)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert list(df.index) == [pd.Timestamp(_T13)]


def test_trailing_bar_3s_past_minute_excluded_by_snapshot():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    assert _snapshot_minutes(feed, "GC.v.0", _T15 + timedelta(seconds=3)) == {13}


def test_trailing_bar_past_grace_included_by_get_bars():
    """Thin-instrument fallback: no successor, but T+60s+grace has elapsed."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with _clock(_T15 + timedelta(seconds=11)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert list(df.index) == [pd.Timestamp(_T13), pd.Timestamp(_T14)]


def test_trailing_bar_exactly_at_grace_boundary_included():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with _clock(_T15 + timedelta(seconds=10)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert df.index[-1] == pd.Timestamp(_T14)


def test_trailing_bar_past_grace_included_by_snapshot():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    assert _snapshot_minutes(feed, "GC.v.0", _T15 + timedelta(seconds=11)) == {13, 14}


def test_get_bars_and_snapshot_share_one_rule():
    """Sweep the boundary: both call sites must agree at every instant."""
    for offset in range(55, 75):
        now = _T15 - timedelta(seconds=60) + timedelta(seconds=offset)
        feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
        with _clock(now):
            in_get_bars = pd.Timestamp(_T14) in feed.get_bars("GC.v.0", limit=10).index
        in_snapshot = 14 in _snapshot_minutes(feed, "GC.v.0", now)
        assert in_get_bars == in_snapshot == (offset >= 70), offset


def test_grace_is_configurable():
    """Patching the reader to 0 restores the legacy T+60s rule (proves the
    helper honors it; the configured value itself is clamped to >= 2s)."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with _grace(0.0):
        with _clock(_T15 + timedelta(seconds=3)):
            df = feed.get_bars("GC.v.0", limit=10)
        minutes = _snapshot_minutes(feed, "GC.v.0", _T15 + timedelta(seconds=3))
    assert df.index[-1] == pd.Timestamp(_T14)
    assert minutes == {13, 14}


def test_include_in_progress_unchanged():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with _clock(_T14 + timedelta(seconds=5)):
        df = feed.get_bars("GC.v.0", limit=10, include_in_progress=True)
    assert list(df.index) == [pd.Timestamp(_T13), pd.Timestamp(_T14)]


# --------------------------------------------------------------------------
# has_new_bar — the buffer must hold the FINAL value of the completed bar
# --------------------------------------------------------------------------


def test_has_new_bar_overwrites_stale_intrabar_value_913_case():
    """Strategy 913: 4201.6 buffered intra-bar, IBKR final 4201.4."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    final_14 = _ib_bar(_T14, 4201.4)
    new_15 = _ib_bar(_T15, 4201.5)

    with patch.object(feed, "_record_live_bars") as record:
        feed._on_bar_update("GC.v.0", [final_14, new_15], has_new_bar=True)

    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T14, _T15]
    assert buf[-2]["close"] == 4201.4, "buffer kept the stale intra-bar close"
    # The audit write is unchanged: the completed bar, final values.
    assert record.call_args.args[1][0]["close"] == 4201.4

    # 17:15:05.36 — the moment the final bar landed. The successor exists, so
    # 17:14 is final and returned with its FINAL close; 17:15 is in progress.
    with _clock(datetime(2026, 10, 1, 17, 15, 5, 360000)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert df.index[-1] == pd.Timestamp(_T14)
    assert df["Close"].iloc[-1] == 4201.4


def test_has_new_bar_appends_missed_completed_bar():
    """Buffer ends at 17:13 (17:14 never seen): append the completed bar."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T14, 4201.4), _ib_bar(_T15, 4201.5)], has_new_bar=True
        )
    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T14, _T15]
    assert buf[1]["close"] == 4201.4


def test_has_new_bar_empty_buffer_seeds_completed_bar():
    feed = _feed("GC.v.0", [])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T14, 4201.4), _ib_bar(_T15, 4201.5)], has_new_bar=True
        )
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]] == [_T14, _T15]


def test_has_new_bar_older_completed_bar_updates_in_place_never_reorders():
    """A completed bar OLDER than buf[-1] updates that minute's existing row
    with IBKR's final values (review: write-back must not assume buf[-1]), but
    never reorders history or inserts a missing minute."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T13, 4201.2), _ib_bar(_T15, 4201.5)], has_new_bar=True
        )
    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T14, _T15]
    assert [b["close"] for b in buf] == [4201.2, 4201.6, 4201.5]

    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T15, 4201.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T14, 9999.0), _ib_bar(_T15, 4201.5)], has_new_bar=True
        )
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]][:2] == [_T13, _T15]
    assert all(b["close"] != 9999.0 for b in feed._bars["GC.v.0"])


# --------------------------------------------------------------------------
# Executor scheduling: excluding the provisional bar DELAYS, never skips
# --------------------------------------------------------------------------


@pytest.fixture
def _t578():
    pytest.importorskip("ib_async")
    from tests import test_578_resample_partial_bucket as t578

    return t578


def _feed_from_fixture(df: pd.DataFrame, provisional_close: float) -> IBKRFeed:
    """Seed a real IBKRFeed with the fixture, the LAST 1m bar provisional."""
    bars = [
        {
            "timestamp": ts.to_pydatetime(),
            "open": float(r["Open"]), "high": float(r["High"]),
            "low": float(r["Low"]), "close": float(r["Close"]),
            "volume": 10,
        }
        for ts, r in df.iterrows()
    ]
    last = dict(bars[-1])
    last["close"] = provisional_close
    last["high"] = max(last["high"], provisional_close)
    last["low"] = min(last["low"], provisional_close)
    bars[-1] = last
    feed = _feed("PL.v.0", bars)
    feed._history_complete.add("PL.v.0")
    return feed


def _keep_fixture_attrs(fixture: pd.DataFrame):
    """The fixture's sparse background needs its no-trade provenance attrs."""

    def _attach(df, instrument_id, known_feed_gaps=None):  # noqa: ARG001
        df.attrs.update(fixture.attrs)
        return df

    return patch.object(ibkr_feed_module, "attach_cme_coverage_provenance", _attach)


def _executor_over(t578, feed: IBKRFeed):
    ex = t578.StrategyExecutor.__new__(t578.StrategyExecutor)
    ex.md_feed = feed
    ex._strategy_modules = {"orb": t578.ORBStrategy()}
    return ex


def _shift() -> pd.Timedelta:
    now = pd.Timestamp.now("UTC").tz_localize(None)
    target = now.floor("15min") - pd.Timedelta(minutes=15)
    return target - pd.Timestamp("2026-06-11 16:15:00")


def _rollover_bars(df: pd.DataFrame, shift: pd.Timedelta) -> list:
    """has_new_bar payload: final 16:29 (from the fixture) + newly opened 16:30."""
    final = df.iloc[-1]
    final_ts = df.index[-1].to_pydatetime()
    completed = SimpleNamespace(
        date=final_ts, open=float(final["Open"]), high=float(final["High"]),
        low=float(final["Low"]), close=float(final["Close"]), volume=10,
    )
    opened = _ib_bar(final_ts + timedelta(minutes=1), float(final["Close"]))
    return [completed, opened]


def test_executor_delays_until_final_bar_then_evaluates_once(_t578):
    """16:30:03 (shifted): the 16:29 bar is provisional with a stale close.

    It is excluded, so the 16:15 15m bucket is incomplete → no decision and the
    watermark stays parked on 16:00. When the final 16:29 arrives with the
    16:30 successor, the very next tick evaluates the 16:15 bucket on FINAL
    values (backtest Sell) — delayed by seconds, not skipped.
    """
    shift = _shift()
    fixture = _t578._pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
    feed = _feed_from_fixture(fixture, provisional_close=1680.0)
    ex = _executor_over(_t578, feed)
    strategy = _t578._make_strategy()
    strategy._last_evaluated_bar_time = (
        pd.Timestamp("2026-06-11 16:00:00") + shift
    ).to_pydatetime()
    bar_1629 = fixture.index[-1].to_pydatetime()

    with _keep_fixture_attrs(fixture):
        # Tick A: 3s past 16:29's minute, successor not yet delivered.
        with _clock(bar_1629 + timedelta(seconds=63)):
            sig_a = asyncio.run(ex.generate_signal(strategy))
        assert sig_a is None
        assert pd.Timestamp(strategy._last_evaluated_bar_time) == (
            pd.Timestamp("2026-06-11 16:00:00") + shift
        ), "watermark advanced past a bucket that was never evaluated on final data"

        # IBKR delivers the final 16:29 together with has_new_bar for 16:30.
        with patch.object(feed, "_record_live_bars"):
            feed._on_bar_update("PL.v.0", _rollover_bars(fixture, shift), has_new_bar=True)

        # Tick B: 2s later.
        with _clock(bar_1629 + timedelta(seconds=65)):
            sig_b = asyncio.run(ex.generate_signal(strategy))
        assert sig_b is not None, "candidate bucket was skipped instead of delayed"
        assert sig_b["action"] == "Sell"
        assert pd.Timestamp(sig_b["_bar_time"]) == (
            pd.Timestamp("2026-06-11 16:15:00") + shift
        )

        # Tick C: same data — evaluated exactly once.
        with _clock(bar_1629 + timedelta(seconds=66)):
            assert asyncio.run(ex.generate_signal(strategy)) is None


def test_legacy_rule_evaluates_provisional_value_and_loses_the_signal(_t578):
    """Bug repro (grace=0 == the pre-#2083 T+60s rule).

    The provisional 16:29 close is consumed, the 16:15 bucket is evaluated on
    the wrong value (no signal), the watermark advances, and the true Sell is
    permanently lost even after the final bar arrives.
    """
    shift = _shift()
    fixture = _t578._pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
    feed = _feed_from_fixture(fixture, provisional_close=1680.0)
    ex = _executor_over(_t578, feed)
    strategy = _t578._make_strategy()
    strategy._last_evaluated_bar_time = (
        pd.Timestamp("2026-06-11 16:00:00") + shift
    ).to_pydatetime()
    bar_1629 = fixture.index[-1].to_pydatetime()

    with _keep_fixture_attrs(fixture), _grace(0.0):
        with _clock(bar_1629 + timedelta(seconds=63)):
            assert asyncio.run(ex.generate_signal(strategy)) is None
        with patch.object(feed, "_record_live_bars"):
            feed._on_bar_update("PL.v.0", _rollover_bars(fixture, shift), has_new_bar=True)
        with _clock(bar_1629 + timedelta(seconds=65)):
            assert asyncio.run(ex.generate_signal(strategy)) is None


# --------------------------------------------------------------------------
# #2083 review: duplicate timestamps after a reconnect / historical reload
# --------------------------------------------------------------------------


def _dup_buffer() -> list[dict]:
    """Raw buffer as the pre-review reload left it: history appended blindly
    onto the retained buffer, so 17:14 exists twice — an OLD provisional copy
    earlier (4201.6) and a newer copy last (4201.4)."""
    return [
        _bar(_T13, 4201.0), _bar(_T14, 4201.6),   # retained (stale intra-bar)
        _bar(_T13, 4201.0), _bar(_T14, 4201.4),   # reloaded overlap
    ]


def test_duplicate_trailing_minute_excluded_entirely_at_t_plus_63():
    feed = _feed("GC.v.0", _dup_buffer())
    with _clock(_T15 + timedelta(seconds=3)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert list(df.index) == [pd.Timestamp(_T13)], (
        "an older provisional copy of the trailing minute leaked through"
    )
    assert _snapshot_minutes(feed, "GC.v.0", _T15 + timedelta(seconds=3)) == {13}


def test_duplicate_trailing_minute_after_successor_returns_final_value():
    feed = _feed("GC.v.0", _dup_buffer())
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T14, 4201.3), _ib_bar(_T15, 4201.5)], has_new_bar=True
        )
    with _clock(_T15 + timedelta(seconds=5)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert list(df.index) == [pd.Timestamp(_T13), pd.Timestamp(_T14)]
    assert df["Close"].iloc[-1] == 4201.3


def test_has_new_bar_writes_back_when_minute_is_not_buf_last():
    """Write-back finds the last copy of the minute even if it isn't buf[-1]."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6), _bar(_T15, 4201.5)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T14, 4201.4), _ib_bar(_T15, 4201.5)], has_new_bar=True
        )
    with _clock(_T15 + timedelta(seconds=75)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert df.loc[pd.Timestamp(_T14), "Close"] == 4201.4
    assert not df.index.duplicated().any()


def test_reload_merges_by_timestamp_without_duplicates():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._process_historical_bars(
            "GC.v.0", [_ib_bar(_T13, 4201.1), _ib_bar(_T14, 4201.4)]
        )
    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T14]
    assert [b["close"] for b in buf] == [4201.1, 4201.4]  # reloaded copy wins
    with _clock(_T15 + timedelta(seconds=3)):
        assert list(feed.get_bars("GC.v.0", limit=10).index) == [pd.Timestamp(_T13)]


def test_intrabar_update_for_newer_minute_appends_not_overwrites():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.4)])
    feed._on_bar_update("GC.v.0", [_ib_bar(_T15, 4201.5)], has_new_bar=False)
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]] == [_T13, _T14, _T15]


def test_steady_state_normalization_is_identity():
    bars = [_bar(_T13, 1.0), _bar(_T14, 2.0), _bar(_T15, 3.0)]
    out = ibkr_feed_module._normalize_bar_series(bars)
    assert out == bars and out is not bars


def test_executor_after_reload_with_duplicate_provisional_minute(_t578):
    """Reload → executor: an older provisional 16:29 copy sits mid-buffer, a
    newer provisional copy last. At T+63s no decision, watermark parked; after
    the final bar + successor the bucket is evaluated once on final values."""
    shift = _shift()
    fixture = _t578._pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
    feed = _feed_from_fixture(fixture, provisional_close=1680.0)
    # Simulate the pre-review blind append: retained buffer + overlapping reload.
    reloaded = _feed_from_fixture(fixture, provisional_close=1679.0)._bars["PL.v.0"]
    feed._bars["PL.v.0"] = feed._bars["PL.v.0"] + reloaded[-20:]
    ex = _executor_over(_t578, feed)
    strategy = _t578._make_strategy()
    wm0 = pd.Timestamp("2026-06-11 16:00:00") + shift
    strategy._last_evaluated_bar_time = wm0.to_pydatetime()
    bar_1629 = fixture.index[-1].to_pydatetime()

    with _keep_fixture_attrs(fixture):
        with _clock(bar_1629 + timedelta(seconds=63)):
            assert asyncio.run(ex.generate_signal(strategy)) is None
        assert pd.Timestamp(strategy._last_evaluated_bar_time) == wm0

        with patch.object(feed, "_record_live_bars"):
            feed._on_bar_update("PL.v.0", _rollover_bars(fixture, shift), has_new_bar=True)
        with _clock(bar_1629 + timedelta(seconds=65)):
            sig = asyncio.run(ex.generate_signal(strategy))
        assert sig is not None and sig["action"] == "Sell"
        assert pd.Timestamp(sig["_bar_time"]) == (
            pd.Timestamp("2026-06-11 16:15:00") + shift
        )


# --------------------------------------------------------------------------
# #2112 security review: grace clamp, malformed bars, bounded growth
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "configured,expected",
    [(0, 2.0), (0.5, 2.0), (-5.0, 2.0), (1000, 30.0), (30.5, 30.0), (2, 2.0), (30, 30.0), (10, 10.0)],
)
def test_grace_is_clamped_to_safe_range(configured, expected):
    settings = SimpleNamespace(ralph_ibkr_bar_final_grace_seconds=configured)
    with patch("src.config.get_settings", return_value=settings):
        assert ibkr_feed_module._bar_final_grace_seconds() == expected


def test_grace_clamp_warns_once_per_value(caplog):
    ibkr_feed_module._grace_clamp_logged_for.discard(777.0)
    settings = SimpleNamespace(ralph_ibkr_bar_final_grace_seconds=777.0)
    with patch("src.config.get_settings", return_value=settings):
        with caplog.at_level("WARNING", logger=ibkr_feed_module.log.name):
            ibkr_feed_module._bar_final_grace_seconds()
            ibkr_feed_module._bar_final_grace_seconds()
    assert sum("ibkr_bar_final_grace_clamped" in r.message for r in caplog.records) == 1


_BAD_BARS = [
    ("none_ts", SimpleNamespace(date=None, open=1.0, high=1.5, low=0.5, close=1.0, volume=1)),
    ("nat_ts", SimpleNamespace(date=pd.NaT, open=1.0, high=1.5, low=0.5, close=1.0, volume=1)),
    ("str_ts", SimpleNamespace(date="2026-10-01 17:14", open=1.0, high=1.5, low=0.5, close=1.0, volume=1)),
    ("int_epoch_ts", SimpleNamespace(date=1790874840, open=1.0, high=1.5, low=0.5, close=1.0, volume=1)),
    ("float_epoch_ts", SimpleNamespace(date=1790874840.0, open=1.0, high=1.5, low=0.5, close=1.0, volume=1)),
    ("nan_close", _ib_bar(_T14, float("nan"))),
    ("inf_high", SimpleNamespace(date=_T14, open=1.0, high=float("inf"), low=0.5, close=1.0, volume=1)),
    ("none_open", SimpleNamespace(date=_T14, open=None, high=1.5, low=0.5, close=1.0, volume=1)),
    ("str_close", SimpleNamespace(date=_T14, open=1.0, high=1.5, low=0.5, close="1.0", volume=1)),
    ("nan_volume", SimpleNamespace(date=_T14, open=1.0, high=1.5, low=0.5, close=1.0, volume=float("nan"))),
]


@pytest.mark.parametrize("label,bad", _BAD_BARS, ids=[b[0] for b in _BAD_BARS])
def test_malformed_intrabar_update_is_skipped(label, bad):
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.4)])
    before = [dict(b) for b in feed._bars["GC.v.0"]]
    feed._on_bar_update("GC.v.0", [bad], has_new_bar=False)  # must not raise
    assert feed._bars["GC.v.0"] == before


@pytest.mark.parametrize("label,bad", _BAD_BARS, ids=[b[0] for b in _BAD_BARS])
def test_malformed_completed_bar_skipped_valid_current_kept(label, bad):
    """#2112 r2: the rejected completed minute's provisional copy (17:14 4201.6)
    is REMOVED — never promoted to final by the 17:15 successor."""
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0), _bar(_T14, 4201.6)])
    with patch.object(feed, "_record_live_bars") as record:
        feed._on_bar_update("GC.v.0", [bad, _ib_bar(_T15, 4201.5)], has_new_bar=True)
    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T15]
    record.assert_not_called()
    assert "GC.v.0" in feed._last_bar_update  # valid current bar = fresh


def test_malformed_current_bar_does_not_refresh_staleness_clock():
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update("GC.v.0", [_ib_bar(_T14, 4201.4), _BAD_BARS[0][1]], has_new_bar=True)
    assert "GC.v.0" not in feed._last_bar_update
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]] == [_T13, _T14]


@pytest.mark.parametrize("label,bad", _BAD_BARS, ids=[b[0] for b in _BAD_BARS])
def test_malformed_historical_bar_skipped(label, bad):
    feed = _feed("GC.v.0", [])
    with patch.object(feed, "_record_live_bars") as record:
        feed._process_historical_bars("GC.v.0", [_ib_bar(_T13, 1.0), bad, _ib_bar(_T14, 2.0)])
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]] == [_T13, _T14]
    assert len(record.call_args.args[1]) == 2


def test_malformed_bar_warning_is_rate_limited(caplog):
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0)])
    with caplog.at_level("WARNING", logger=ibkr_feed_module.log.name):
        for _ in range(5):
            feed._on_bar_update("GC.v.0", [_BAD_BARS[0][1]], has_new_bar=False)
    assert sum("ibkr_malformed_bar_skipped" in r.message for r in caplog.records) == 1


def test_on_bar_update_never_raises(caplog):
    feed = _feed("GC.v.0", [_bar(_T13, 4201.0)])
    with patch.object(feed, "_apply_bar_update", side_effect=RuntimeError("boom")):
        with caplog.at_level("ERROR", logger=ibkr_feed_module.log.name):
            feed._on_bar_update("GC.v.0", [_ib_bar(_T14, 1.0)], has_new_bar=True)
    assert any("ibkr_bar_update_failed" in r.message and "GC.v.0" in r.message
               for r in caplog.records)


def test_helpers_ignore_invalid_timestamps_without_raising():
    bars = [_bar(_T13, 1.0), {"timestamp": None, "close": 9.0},
            {"timestamp": pd.NaT, "close": 9.0}, {"timestamp": "x", "close": 9.0},
            _bar(_T14, 2.0)]
    out = ibkr_feed_module._normalize_bar_series(bars)
    assert [b["timestamp"] for b in out] == [_T13, _T14]
    kept = ibkr_feed_module._drop_provisional_trailing_bar(bars, _T15 + timedelta(seconds=3))
    assert [b["timestamp"] for b in kept] == [_T13]
    assert ibkr_feed_module._drop_provisional_trailing_bar(
        [{"timestamp": None}], _T15) == []


def _full_buffer(n: int) -> list[dict]:
    start = datetime(2026, 10, 1, 0, 0)
    return [_bar(start + timedelta(minutes=i), 1.0) for i in range(n)]


def test_intrabar_append_path_is_trimmed():
    cap = ibkr_feed_module.MAX_BARS_PER_INSTRUMENT
    feed = _feed("GC.v.0", _full_buffer(cap))
    newer = feed._bars["GC.v.0"][-1]["timestamp"] + timedelta(minutes=1)
    feed._on_bar_update("GC.v.0", [_ib_bar(newer, 2.0)], has_new_bar=False)
    buf = feed._bars["GC.v.0"]
    assert len(buf) == cap and buf[-1]["timestamp"] == newer


def test_completed_and_current_appends_are_trimmed():
    cap = ibkr_feed_module.MAX_BARS_PER_INSTRUMENT
    feed = _feed("GC.v.0", _full_buffer(cap))
    last = feed._bars["GC.v.0"][-1]["timestamp"]
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0",
            [_ib_bar(last + timedelta(minutes=1), 2.0), _ib_bar(last + timedelta(minutes=2), 3.0)],
            has_new_bar=True,
        )
    buf = feed._bars["GC.v.0"]
    assert len(buf) == cap
    assert [b["close"] for b in buf[-2:]] == [2.0, 3.0]
    # Subsequent in-place write-back still targets the live buffer (alias safe).
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0",
            [_ib_bar(last + timedelta(minutes=2), 3.5), _ib_bar(last + timedelta(minutes=3), 4.0)],
            has_new_bar=True,
        )
    buf = feed._bars["GC.v.0"]
    assert len(buf) == cap and buf[-2]["close"] == 3.5


# --------------------------------------------------------------------------
# #2112 security round 2
# --------------------------------------------------------------------------


def test_rejected_final_bar_never_promotes_provisional_value():
    """T provisional 1.6; completed T arrives with NaN close plus valid T+1.
    At T+65s get_bars must not return the provisional 1.6 for T."""
    feed = _feed("GC.v.0", [_bar(_T13, 1.0), _bar(_T14, 1.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_ib_bar(_T14, float("nan")), _ib_bar(_T15, 1.7)], has_new_bar=True
        )
    with _clock(_T15 + timedelta(seconds=5)):  # T+65s
        df = feed.get_bars("GC.v.0", limit=10)
    assert pd.Timestamp(_T14) not in df.index
    assert 1.6 not in set(df["Close"])


def test_rejected_completed_unnamed_minute_keeps_bar_newer_than_successor():
    """Unnameable completed minute: only a bar OLDER than the successor is
    removed; the successor's own minute is never dropped."""
    feed = _feed("GC.v.0", [_bar(_T13, 1.0), _bar(_T15, 1.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._on_bar_update(
            "GC.v.0", [_BAD_BARS[0][1], _ib_bar(_T15, 1.7)], has_new_bar=True
        )
    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T15]
    assert buf[-1]["close"] == 1.7


def test_validated_numeric_values_are_stored_not_originals():
    import numpy as np

    bar = SimpleNamespace(date=_T14, open=np.float64(1.0), high=2, low=np.float32(0.5),
                          close=1.5, volume=np.int64(7))
    feed = _feed("GC.v.0", [])
    feed._on_bar_update("GC.v.0", [bar], has_new_bar=False)
    d = feed._bars["GC.v.0"][-1]
    assert all(type(d[k]) is float for k in ("open", "high", "low", "close"))
    assert type(d["volume"]) is int and d["volume"] == 7


def test_legit_broker_timestamp_types_accepted():
    from datetime import date
    from zoneinfo import ZoneInfo

    feed = _feed("GC.v.0", [])
    aware = datetime(2026, 10, 1, 12, 14, tzinfo=ZoneInfo("America/Chicago"))
    feed._on_bar_update("GC.v.0", [_ib_bar(aware, 1.0)], has_new_bar=False)
    assert feed._bars["GC.v.0"][-1]["timestamp"] == _T14
    feed._on_bar_update("GC.v.0", [_ib_bar(pd.Timestamp(_T15), 1.0)], has_new_bar=False)
    assert feed._bars["GC.v.0"][-1]["timestamp"] == _T15
    feed2 = _feed("GC.v.0", [])
    feed2._on_bar_update("GC.v.0", [_ib_bar(date(2026, 10, 2), 1.0)], has_new_bar=False)
    assert feed2._bars["GC.v.0"][-1]["timestamp"] == datetime(2026, 10, 2)


def test_executor_does_not_evaluate_bucket_when_final_bar_rejected(_t578):
    """The removed minute is a gap → #578/#1685 coverage keeps the 16:15
    bucket incomplete; the watermark stays parked on 16:00."""
    shift = _shift()
    fixture = _t578._pl_fixture_1m("2026-06-11 16:29:00", shift=shift)
    feed = _feed_from_fixture(fixture, provisional_close=1671.0)  # would signal
    ex = _executor_over(_t578, feed)
    strategy = _t578._make_strategy()
    wm0 = pd.Timestamp("2026-06-11 16:00:00") + shift
    strategy._last_evaluated_bar_time = wm0.to_pydatetime()
    bar_1629 = fixture.index[-1].to_pydatetime()
    rejected = _ib_bar(bar_1629, float("nan"))
    opened = _ib_bar(bar_1629 + timedelta(minutes=1), 1671.0)
    # Fixture provenance must not paper over the new gap as "known no-trade".
    attrs = dict(fixture.attrs)
    attrs["known_no_trade_intervals"] = [
        iv for iv in attrs.get("known_no_trade_intervals", [])
        if pd.Timestamp(iv[0]) != pd.Timestamp(bar_1629)
    ]
    fixture.attrs = attrs
    with _keep_fixture_attrs(fixture):
        with patch.object(feed, "_record_live_bars"):
            feed._on_bar_update("PL.v.0", [rejected, opened], has_new_bar=True)
        with _clock(bar_1629 + timedelta(seconds=65)):
            assert asyncio.run(ex.generate_signal(strategy)) is None
    assert pd.Timestamp(strategy._last_evaluated_bar_time) == wm0


def test_settings_garbage_grace_falls_back_to_default(monkeypatch):
    from src.config import Settings

    assert Settings(_env_file=None, ralph_ibkr_bar_final_grace_seconds="garbage") \
        .ralph_ibkr_bar_final_grace_seconds == 10.0
    assert Settings(_env_file=None, ralph_ibkr_bar_final_grace_seconds="nan") \
        .ralph_ibkr_bar_final_grace_seconds == 10.0
    assert Settings(_env_file=None, ralph_ibkr_bar_final_grace_seconds="4.5") \
        .ralph_ibkr_bar_final_grace_seconds == 4.5
    monkeypatch.setenv("RALPH_IBKR_BAR_FINAL_GRACE_SECONDS", "not-a-number")
    assert Settings(_env_file=None).ralph_ibkr_bar_final_grace_seconds == 10.0
    monkeypatch.setenv("RALPH_IBKR_BAR_FINAL_GRACE_SECONDS", "7")
    assert Settings(_env_file=None).ralph_ibkr_bar_final_grace_seconds == 7.0


# --------------------------------------------------------------------------
# #2112 security round 3: historical reload path
# --------------------------------------------------------------------------


def test_rejected_reloaded_minute_removes_retained_provisional_copy():
    """Seed 17:14=1.6; reload has 17:14 with NaN OHLC + valid 17:15.
    At 17:15:05 get_bars must not return 1.6 for 17:14."""
    feed = _feed("GC.v.0", [_bar(_T13, 1.0), _bar(_T14, 1.6)])
    nan_bar = SimpleNamespace(date=_T14, open=float("nan"), high=float("nan"),
                              low=float("nan"), close=float("nan"), volume=1)
    with patch.object(feed, "_record_live_bars"):
        feed._process_historical_bars("GC.v.0", [nan_bar, _ib_bar(_T15, 1.7)])
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]] == [_T13, _T15]
    with _clock(datetime(2026, 10, 1, 17, 15, 5)):
        df = feed.get_bars("GC.v.0", limit=10)
    assert pd.Timestamp(_T14) not in df.index
    assert 1.6 not in set(df["Close"])


def test_rejected_reloaded_bar_with_unusable_timestamp_is_just_skipped():
    feed = _feed("GC.v.0", [_bar(_T13, 1.0), _bar(_T14, 1.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._process_historical_bars(
            "GC.v.0", [_BAD_BARS[0][1], _BAD_BARS[3][1], _ib_bar(_T15, 1.7)]
        )
    assert [b["timestamp"] for b in feed._bars["GC.v.0"]] == [_T13, _T14, _T15]


def test_valid_reloaded_copy_of_rejected_minute_still_wins():
    feed = _feed("GC.v.0", [_bar(_T13, 1.0), _bar(_T14, 1.6)])
    with patch.object(feed, "_record_live_bars"):
        feed._process_historical_bars(
            "GC.v.0", [_ib_bar(_T14, float("nan")), _ib_bar(_T14, 1.4), _ib_bar(_T15, 1.7)]
        )
    buf = feed._bars["GC.v.0"]
    assert [b["timestamp"] for b in buf] == [_T13, _T14, _T15]
    assert buf[1]["close"] == 1.4
