"""Tests for the heartbeat-safety strategy + its executor time-exit.

Two surfaces, both pure / isolation-friendly (no live broker, no live DB):

  1. HeartbeatSafetyStrategy.generate_signals — deterministic one-long-per-ET-day
     clock entry, robust to tz-aware AND tz-naive 1m indices. No heavy deps, so
     these always run.

  2. StrategyExecutor._is_heartbeat_time_exit_due — the pure gate that decides
     whether an open heartbeat position has been held >= max_hold_minutes. Gated
     to heartbeat seats only (strategy-type name == "heartbeat_safety" AND a
     positive max_hold_minutes), proving ZERO blast radius onto other strategies.

Pattern mirrors tests/test_511_faithful_entry_gates.py: build the executor with
`StrategyExecutor.__new__` to get a bound method without invoking broker
constructors, and `importorskip("ib_async")` for the executor-helper tests
(src.live.executor imports ib_async, absent on dev workstations; dora CI runs
them). The strategy tests have no such dependency.

The gate reads the open position's `opened_at` from `live_positions` via
`get_db()`; the executor-helper tests monkeypatch `src.live.executor.get_db`
with an in-process fake so no real database is touched.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

UTC = timezone.utc
ET = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# 1. HeartbeatSafetyStrategy.generate_signals  (no heavy deps — always runs)
# ---------------------------------------------------------------------------
from src.strategies.heartbeat_safety import HeartbeatSafetyStrategy  # noqa: E402
from src.strategies import get_strategy  # noqa: E402


def _one_day_1m_index(et_date: str, *, tz: str | None) -> pd.DatetimeIndex:
    """A full ET trading day of 1m bars 00:00->23:59, returned in the requested tz.

    `tz=None` -> a tz-NAIVE UTC index (the live feed's worst case: the executor
    treats a naive index as UTC, then converts to ET — the #590/#629 pattern the
    strategy must handle). `tz="America/New_York"` -> a tz-AWARE ET index.
    """
    et_midnight = pd.Timestamp(f"{et_date} 00:00", tz=ET)
    et_idx = pd.date_range(et_midnight, periods=24 * 60, freq="1min")
    if tz is None:
        # naive-UTC: convert to UTC wall-clock, then drop the tzinfo.
        return et_idx.tz_convert("UTC").tz_localize(None)
    return et_idx.tz_convert(tz)


def _df_for(index: pd.DatetimeIndex) -> pd.DataFrame:
    # OHLC values are irrelevant — the strategy has no edge logic — but present
    # so the frame looks like a real bar frame.
    return pd.DataFrame(
        {"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1.0},
        index=index,
    )


@pytest.mark.parametrize("tz", [None, "America/New_York"])
def test_one_long_signal_per_day_at_entry_time(tz):
    """Exactly ONE entry_long==True, on the 09:35 ET bar; entry_short all False."""
    strat = HeartbeatSafetyStrategy()
    df = _df_for(_one_day_1m_index("2026-06-08", tz=tz))
    sig = strat.generate_signals(df, {"entry_time_et": "09:35"})

    assert list(sig.columns) == ["entry_long", "entry_short"]
    assert sig.index.equals(df.index)  # aligned to the input bars
    assert sig["entry_long"].sum() == 1
    assert not sig["entry_short"].any()

    fired_at = sig.index[sig["entry_long"].values][0]
    # Re-derive the ET wall-clock of the fired bar and assert it is 09:35.
    ts = pd.Timestamp(fired_at)
    aware = ts.tz_localize("UTC") if ts.tz is None else ts
    et = aware.tz_convert(ET)
    assert (et.hour, et.minute) == (9, 35)


def test_two_days_yields_one_signal_each_day():
    strat = HeartbeatSafetyStrategy()
    idx = _one_day_1m_index("2026-06-08", tz="America/New_York").append(
        _one_day_1m_index("2026-06-09", tz="America/New_York")
    )
    sig = strat.generate_signals(_df_for(idx), {"entry_time_et": "10:00"})

    assert sig["entry_long"].sum() == 2
    assert not sig["entry_short"].any()
    # One on each distinct ET calendar day.
    fired = sig.index[sig["entry_long"].values]
    et_days = {pd.Timestamp(t).tz_convert(ET).date() for t in fired}
    assert len(et_days) == 2


def test_empty_frame_returns_empty_signals_no_raise():
    strat = HeartbeatSafetyStrategy()
    empty = pd.DataFrame(
        columns=["Open", "High", "Low", "Close", "Volume"],
        index=pd.DatetimeIndex([], tz=ET),
    )
    sig = strat.generate_signals(empty, {"entry_time_et": "09:35"})
    assert len(sig) == 0
    assert list(sig.columns) == ["entry_long", "entry_short"]


def test_malformed_entry_time_falls_back_to_default_0935():
    """A garbage entry_time_et must not raise and must default to 09:35 ET."""
    strat = HeartbeatSafetyStrategy()
    df = _df_for(_one_day_1m_index("2026-06-08", tz="America/New_York"))
    sig = strat.generate_signals(df, {"entry_time_et": "not-a-time"})
    assert sig["entry_long"].sum() == 1
    fired = sig.index[sig["entry_long"].values][0]
    et = pd.Timestamp(fired).tz_convert(ET)
    assert (et.hour, et.minute) == (9, 35)


def test_registry_resolves_heartbeat_safety():
    s = get_strategy("heartbeat_safety")
    assert s.name == "heartbeat_safety"
    assert s.category == "monitoring"
    assert s.required_timeframes == ["1m"]


# ---------------------------------------------------------------------------
# 2. StrategyExecutor._is_heartbeat_time_exit_due  (executor import — gated)
# ---------------------------------------------------------------------------
pytest.importorskip("ib_async")  # executor imports ib_async; skip off-VPS.
from src.live import executor as executor_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


HEARTBEAT_TYPE_ID = "stype-heartbeat"
OTHER_TYPE_ID = "stype-orb"
NOW_UTC = datetime(2026, 6, 8, 14, 0, 0, tzinfo=UTC)  # fixed reference instant


def _exe_with_db(monkeypatch, opened_at):
    """Build a constructor-free executor whose get_db() yields `opened_at`.

    `opened_at` is the value `live_positions.opened_at` would return (tz-naive
    UTC by schema). Pass `_NO_ROW` to simulate no open DB row (forces the
    in-memory fallback path).
    """
    exe = StrategyExecutor.__new__(StrategyExecutor)
    exe._strategy_names = {
        HEARTBEAT_TYPE_ID: "heartbeat_safety",
        OTHER_TYPE_ID: "orb",
    }

    class _FakeResult:
        def fetchone(self):
            if opened_at is _NO_ROW:
                return None
            return SimpleNamespace(opened_at=opened_at)

    class _FakeSession:
        def execute(self, *_a, **_k):
            return _FakeResult()

    @contextmanager
    def _fake_get_db():
        yield _FakeSession()

    monkeypatch.setattr(executor_mod, "get_db", _fake_get_db)
    return exe


_NO_ROW = object()  # sentinel: get_db returns no open position row


def _hb_strat(*, type_id=HEARTBEAT_TYPE_ID, max_hold_minutes=10,
              current_position=1, last_signal_time=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=243,
        strategy_type_id=type_id,
        parameters={"max_hold_minutes": max_hold_minutes},
        current_position=current_position,
        last_signal_time=last_signal_time,
    )


class TestHeartbeatTimeExitGate:
    def test_fires_when_held_past_threshold(self, monkeypatch):
        # Opened 11 min before now (naive-UTC, as the DB stores it) > 10 min hold.
        opened = (NOW_UTC - timedelta(minutes=11)).replace(tzinfo=None)
        exe = _exe_with_db(monkeypatch, opened)
        assert exe._is_heartbeat_time_exit_due(
            _hb_strat(max_hold_minutes=10), now_utc=NOW_UTC
        ) is True

    def test_fires_exactly_at_threshold(self, monkeypatch):
        opened = (NOW_UTC - timedelta(minutes=10)).replace(tzinfo=None)
        exe = _exe_with_db(monkeypatch, opened)
        assert exe._is_heartbeat_time_exit_due(
            _hb_strat(max_hold_minutes=10), now_utc=NOW_UTC
        ) is True

    def test_does_not_fire_below_threshold(self, monkeypatch):
        opened = (NOW_UTC - timedelta(minutes=9)).replace(tzinfo=None)
        exe = _exe_with_db(monkeypatch, opened)
        assert exe._is_heartbeat_time_exit_due(
            _hb_strat(max_hold_minutes=10), now_utc=NOW_UTC
        ) is False

    def test_tz_aware_opened_at_does_not_raise(self, monkeypatch):
        # Aware-UTC opened_at must be handled identically (the naive/aware trap).
        opened = NOW_UTC - timedelta(minutes=11)
        exe = _exe_with_db(monkeypatch, opened)
        assert exe._is_heartbeat_time_exit_due(
            _hb_strat(max_hold_minutes=10), now_utc=NOW_UTC
        ) is True

    def test_in_memory_fallback_when_no_db_row(self, monkeypatch):
        # No live_positions row -> fall back to last_signal_time.
        exe = _exe_with_db(monkeypatch, _NO_ROW)
        strat = _hb_strat(
            max_hold_minutes=10,
            last_signal_time=(NOW_UTC - timedelta(minutes=12)).replace(tzinfo=None),
        )
        assert exe._is_heartbeat_time_exit_due(strat, now_utc=NOW_UTC) is True

    def test_no_open_time_anywhere_does_not_fire(self, monkeypatch):
        exe = _exe_with_db(monkeypatch, _NO_ROW)
        strat = _hb_strat(max_hold_minutes=10, last_signal_time=None)
        assert exe._is_heartbeat_time_exit_due(strat, now_utc=NOW_UTC) is False


class TestHeartbeatTimeExitZeroBlastRadius:
    """The gate must NEVER fire for a non-heartbeat seat — proven explicitly."""

    def test_non_heartbeat_type_never_fires(self, monkeypatch):
        # A long-held position on a non-heartbeat (orb) seat is NOT touched.
        opened = (NOW_UTC - timedelta(hours=4)).replace(tzinfo=None)
        exe = _exe_with_db(monkeypatch, opened)
        strat = _hb_strat(type_id=OTHER_TYPE_ID, max_hold_minutes=10)
        assert exe._is_heartbeat_time_exit_due(strat, now_utc=NOW_UTC) is False

    def test_heartbeat_type_but_no_max_hold_never_fires(self, monkeypatch):
        # Even a heartbeat-named seat without a positive max_hold_minutes is inert.
        opened = (NOW_UTC - timedelta(hours=4)).replace(tzinfo=None)
        exe = _exe_with_db(monkeypatch, opened)
        strat = _hb_strat(max_hold_minutes=0)
        assert exe._is_heartbeat_time_exit_due(strat, now_utc=NOW_UTC) is False

    def test_flat_position_never_fires(self, monkeypatch):
        opened = (NOW_UTC - timedelta(hours=4)).replace(tzinfo=None)
        exe = _exe_with_db(monkeypatch, opened)
        strat = _hb_strat(max_hold_minutes=10, current_position=0)
        assert exe._is_heartbeat_time_exit_due(strat, now_utc=NOW_UTC) is False
