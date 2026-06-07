"""Tests for #511 — folding the three LIVE-ONLY pre-entry gates behind
RALPH_LIVE_BACKTEST_FAITHFUL.

Two surfaces:
  1. RiskManager.backtest_faithful — the public accessor the executor gates on.
  2. StrategyExecutor._live_only_entry_block — the pure helper that returns the
     block-reason for the trade-cooldown / max-entries-per-day / close-window
     gates, or None to proceed; ALL skipped in faithful mode.

Plus a regression guard that the signal-bar dedup (and the other faithful-
MATCHING gates) in generate_signal were NOT accidentally folded behind the flag.

Pattern mirrors tests/test_live_executor_news_gate.py: build the executor with
`StrategyExecutor.__new__` to get a bound method without invoking broker
constructors. `src.live.executor` imports `ib_async` (IBKR feed), absent on dev
workstations — so the executor-helper tests importorskip it; CI on dora runs
them. The RiskManager property tests have no such dependency and always run.
"""
from __future__ import annotations

import inspect
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.live.risk import RiskManager  # no heavy deps — always importable

UTC = ZoneInfo("UTC")
ET = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# 1. RiskManager.backtest_faithful property
# ---------------------------------------------------------------------------
# The property is a pure accessor for the _backtest_faithful flag (read once in
# __init__ from settings — pre-existing, separately tested behavior). We test the
# accessor contract by setting the flag directly, mirroring the established
# pollution-immune pattern in test_live_risk.py::TestMaxDrawdownRealAccount._rm
# (RiskManager(); rm._backtest_faithful = faithful). This avoids depending on a
# sibling test that mocks src.config as a MagicMock at import time, AND on dora's
# live .env which sets RALPH_LIVE_BACKTEST_FAITHFUL=true.

def _rm(faithful: bool) -> RiskManager:
    rm = RiskManager()
    rm._backtest_faithful = faithful
    return rm


class TestBacktestFaithfulProperty:
    def test_property_true_when_flag_set(self):
        assert _rm(True).backtest_faithful is True

    def test_property_false_when_flag_unset(self):
        assert _rm(False).backtest_faithful is False


# ---------------------------------------------------------------------------
# 2. StrategyExecutor._live_only_entry_block
# ---------------------------------------------------------------------------
pytest.importorskip("ib_async")  # executor imports ib_async; skip off-VPS.
from src.live.executor import StrategyExecutor  # noqa: E402


class _Sess:
    """Minimal session proxy: is_active(dt) + end_time, matching SessionConfig."""

    def __init__(self, active: bool, end_time: time = time(16, 0)):
        self._active = active
        self.end_time = end_time

    def is_active(self, dt=None) -> bool:
        return self._active


def _executor(faithful: bool) -> StrategyExecutor:
    exe = StrategyExecutor.__new__(StrategyExecutor)
    exe.risk = SimpleNamespace(backtest_faithful=faithful)
    return exe


def _strat(
    *,
    last_signal_time=None,
    entries_today: int = 0,
    max_entries_per_day: int = 10,
    session=None,
    current_position: int = 0,
    base_timeframe: str = "1m",
) -> SimpleNamespace:
    return SimpleNamespace(
        last_signal_time=last_signal_time,
        entries_today=entries_today,
        max_entries_per_day=max_entries_per_day,
        session=session,
        current_position=current_position,
        parameters={"base_timeframe": base_timeframe},
    )


# Fixed reference instants. now_et chosen mid-session so the close-window gate
# does NOT fire unless a test deliberately moves it near close.
NOW_UTC = datetime(2026, 6, 8, 16, 0, 0, tzinfo=UTC)          # 12:00 ET, Monday
NOW_ET_MIDSESSION = datetime(2026, 6, 8, 12, 0, tzinfo=ET)
NOW_ET_NEAR_CLOSE = datetime(2026, 6, 8, 15, 45, tzinfo=ET)   # 15 min to 16:00


class TestLiveOnlyEntryGatesFaithfulOff:
    """Flag OFF → each gate blocks under its trigger; clean strategy proceeds."""

    def test_cooldown_blocks_on_recent_signal(self):
        exe = _executor(False)
        strat = _strat(last_signal_time=NOW_UTC - timedelta(seconds=10))  # 1m=60s cd
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) == "cooldown"

    def test_cooldown_clears_after_bar_duration(self):
        exe = _executor(False)
        strat = _strat(last_signal_time=NOW_UTC - timedelta(seconds=120))  # > 60s
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) is None

    def test_max_entries_blocks_at_cap(self):
        exe = _executor(False)
        strat = _strat(entries_today=10, max_entries_per_day=10)
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) == "max_entries_per_day"

    def test_close_window_blocks_near_session_end(self):
        exe = _executor(False)
        strat = _strat(session=_Sess(active=True), current_position=0)
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_NEAR_CLOSE
        ) == "close_window"

    def test_close_window_does_not_block_when_in_position(self):
        # current_position != 0 → the close-window gate does not fire (matches
        # the original `and strategy.current_position == 0` condition).
        exe = _executor(False)
        strat = _strat(session=_Sess(active=True), current_position=1)
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_NEAR_CLOSE
        ) is None

    def test_clean_strategy_returns_none(self):
        exe = _executor(False)
        strat = _strat(session=_Sess(active=True), current_position=0)
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) is None

    def test_cooldown_precedence_over_max_entries(self):
        # When both would block, cooldown is checked first (original order).
        exe = _executor(False)
        strat = _strat(
            last_signal_time=NOW_UTC - timedelta(seconds=10),
            entries_today=99,
            max_entries_per_day=10,
        )
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) == "cooldown"


class TestLiveOnlyEntryGatesFaithfulOn:
    """Flag ON → none of the three gates block, even under every trigger."""

    def test_faithful_skips_cooldown(self):
        exe = _executor(True)
        strat = _strat(last_signal_time=NOW_UTC - timedelta(seconds=1))
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) is None

    def test_faithful_skips_max_entries(self):
        exe = _executor(True)
        strat = _strat(entries_today=999, max_entries_per_day=10)
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_MIDSESSION
        ) is None

    def test_faithful_skips_close_window(self):
        exe = _executor(True)
        strat = _strat(session=_Sess(active=True), current_position=0)
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_NEAR_CLOSE
        ) is None

    def test_faithful_skips_all_simultaneous_triggers(self):
        exe = _executor(True)
        strat = _strat(
            last_signal_time=NOW_UTC - timedelta(seconds=1),
            entries_today=999,
            max_entries_per_day=10,
            session=_Sess(active=True),
            current_position=0,
        )
        assert exe._live_only_entry_block(
            strat, now_utc=NOW_UTC, now_et=NOW_ET_NEAR_CLOSE
        ) is None


class TestFaithfulMatchingGatesStayUnconditional:
    """Regression guard: the gates that MATCH the backtest (signal-bar dedup,
    flat-position, watermark phantom-prevention) live in generate_signal and must
    NOT be folded behind the faithful flag — only _live_only_entry_block is."""

    def test_dedup_present_and_not_faithful_gated_in_generate_signal(self):
        src = inspect.getsource(StrategyExecutor.generate_signal)
        # dedup mechanism is still there...
        assert "signal_bar_dedup_skip" in src
        assert "_last_entry_bar_time" in src
        # ...and the faithful flag was NOT wired into generate_signal.
        assert "backtest_faithful" not in src

    def test_faithful_flag_is_referenced_only_in_the_live_only_helper(self):
        src = inspect.getsource(StrategyExecutor._live_only_entry_block)
        assert "self.risk.backtest_faithful" in src
