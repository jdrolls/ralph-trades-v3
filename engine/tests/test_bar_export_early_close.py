"""Issue #911: daily-bar completeness must clamp its expected session end to the
CME equity-index early close (~13:00 ET) on early-close days.

On those ~11 days/yr Globex halts hours before the strategy's nominal 16:00 ET
session end, so bars legitimately stop early. Without the clamp the export
fires a futile ~3h gap-fill against a halted market plus a false 'Bar Export
Short' Telegram. This suite pins the EFFECT end-to-end through the real
``_export_daily_bars_per_instrument``:

- early-close day + bars complete to the early close  → NO short buffered
- early-close day + bars short of the early close     → short IS buffered
                                                          (a real feed drop is
                                                          still detected)
- normal day       + bars complete to 16:00 ET        → NO short buffered
- normal day       + bars short                        → short IS buffered
                                                          (clamp never suppresses
                                                          a real short)
"""

import asyncio
import logging
import sys
from datetime import date, datetime, time as _time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

# --- Pollution immunity (graduated sibling-pollution gotcha) --------------
# A sibling file (test_bar_export_alert.py) stubs pandas/numpy with MagicMock
# at import time and sorts alphabetically BEFORE this file, so under full-suite
# collection pandas COULD be a MagicMock here. We need REAL pandas to build a
# bar-index DataFrame. CRITICAL: only evict modules that are ACTUALLY MagicMock
# stubs — deleting + re-importing an already-real numpy re-inits its C-extension
# and corrupts the dtype registry ("NumPy reloaded" → pmc StringDtype errors in
# sibling tests). In a real venv numpy/pandas are already genuine (the polluter's
# setdefault no-ops), so this block does nothing and `import pandas` returns the
# real module.
def _is_stub(_name):
    _m = sys.modules.get(_name)
    return _m is not None and isinstance(_m, MagicMock)


if _is_stub("pandas") or _is_stub("numpy"):
    for _name in list(sys.modules):
        if (
            _name in ("pandas", "numpy")
            or _name.startswith("pandas.")
            or _name.startswith("numpy.")
        ) and isinstance(sys.modules.get(_name), MagicMock):
            del sys.modules[_name]
import pandas as pd  # noqa: E402  (real: already-real or freshly re-imported)

# Stub the heavy infra modules executor imports at top (DB / IBKR / config) —
# but NOT pandas/numpy (just restored above).
for _mod in [
    "src.database.connection", "src.database.models", "src.live.risk",
    "src.live.session", "src.tradovate.auth", "src.tradovate.client",
    "src.tradovate.contracts", "src.tradovate.data", "src.tradovate.trading",
    "src.tradovate.ibkr_feed", "src.crosstrade.auth", "src.crosstrade.client",
    "src.crosstrade.trading", "src.config", "sqlalchemy",
]:
    sys.modules.setdefault(_mod, MagicMock())
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}
sys.modules["src.config"].get_settings = lambda: SimpleNamespace(
    telegram_bot_token="t", telegram_chat_id="c",
)

from src.live.executor import LiveStrategy, StrategyExecutor  # noqa: E402

_ET = ZoneInfo("America/New_York")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _bars_ending_at_et(d: date, hour: int, minute: int) -> "pd.DataFrame":
    """A tiny 1-min bar frame whose LAST index is ``hour:minute`` ET on ``d``,
    expressed in NAIVE UTC (matching ibkr_feed._bar_to_dict → tzinfo stripped)."""
    end_utc = (
        datetime(d.year, d.month, d.day, hour, minute, tzinfo=_ET)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )
    idx = pd.date_range(end=end_utc, periods=5, freq="1min")
    return pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0,
                         "Volume": 1}, index=idx)


def _make_executor(instrument_id="NQ.v.0"):
    ex = MagicMock(spec=StrategyExecutor)
    strat = MagicMock(spec=LiveStrategy)
    strat.instrument_id = instrument_id
    strat.session = MagicMock()
    strat.session.is_active = MagicMock(return_value=False)
    strat.session.end_time = _time(16, 0)  # nominal RTH 16:00 ET
    strat.current_position = 0
    strat.orphan_quarantined_at = None
    ex.strategies = [strat]
    ex._bars_exported_today = {}
    ex._bar_export_short_pending = {}
    ex._buffer_bar_export_short = MagicMock()
    ex.md_feed = MagicMock()
    ex.md_feed.fetch_gap_bars = AsyncMock()
    ex.md_feed.snapshot_md_feed_to_live_bars = MagicMock()
    return ex


def _drive(ex, test_date, early_close_ret):
    """Run the real export method for ``test_date`` with get_early_close patched
    to ``early_close_ret`` (a tz-aware UTC datetime, or None). ``datetime`` is
    patched so 'now' is well after the nominal 16:00 ET session end."""
    today_iso = test_date.isoformat()
    # utcnow well past the 16:00 ET nominal end so the pre-session guard passes.
    fake_utcnow = datetime(test_date.year, test_date.month, test_date.day, 23, 0)
    fake_now_et = datetime(test_date.year, test_date.month, test_date.day, 18, 0,
                           tzinfo=_ET)

    with patch("src.live.executor.datetime") as mock_dt, \
            patch("src.utils.trading_calendar.get_early_close",
                  return_value=early_close_ret), \
            patch.object(pd.DataFrame, "to_parquet", MagicMock()):
        mock_dt.now = MagicMock(return_value=fake_now_et)
        mock_dt.utcnow = MagicMock(return_value=fake_utcnow)
        mock_dt.combine = datetime.combine
        _run(StrategyExecutor._export_daily_bars_per_instrument(ex, today_iso))


# Early-close close instant: 13:00 ET on the test date, as tz-aware UTC.
def _early_close_utc(d: date):
    return datetime(d.year, d.month, d.day, 13, 0, tzinfo=_ET).astimezone(timezone.utc)


class TestEarlyCloseCompletenessClamp:
    EARLY = date(2025, 11, 28)   # Black Friday — CME equity early close 13:00 ET
    NORMAL = date(2025, 11, 26)  # ordinary Wednesday

    def test_early_close_complete_bars_no_short(self):
        """Early-close day, bars complete to the 13:00 ET halt → NO false short."""
        ex = _make_executor()
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.EARLY, 13, 0))
        _drive(ex, self.EARLY, _early_close_utc(self.EARLY))
        ex._buffer_bar_export_short.assert_not_called()
        ex.md_feed.fetch_gap_bars.assert_not_awaited()

    def test_early_close_real_drop_still_shorts(self):
        """Early-close day but a REAL feed drop (bars stop 11:00 ET, before the
        13:00 halt) → short IS buffered. The clamp must not blind real drops."""
        ex = _make_executor()
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.EARLY, 11, 0))
        _drive(ex, self.EARLY, _early_close_utc(self.EARLY))
        ex._buffer_bar_export_short.assert_called_once()

    def test_normal_day_complete_bars_no_short(self):
        """Normal day, bars complete to 16:00 ET, no early close → NO short."""
        ex = _make_executor()
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.NORMAL, 16, 0))
        _drive(ex, self.NORMAL, None)
        ex._buffer_bar_export_short.assert_not_called()

    def test_normal_day_short_bars_still_shorts(self):
        """Normal day, bars short to 13:00 ET → short IS buffered (clamp is None
        on a normal day, so nominal 16:00 ET threshold stands)."""
        ex = _make_executor()
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.NORMAL, 13, 0))
        _drive(ex, self.NORMAL, None)
        ex._buffer_bar_export_short.assert_called_once()


def _drive_real(ex, test_date):
    """Run the real export for ``test_date`` with NO get_early_close patch —
    exercises the real per-product pmc clamp end-to-end. datetime patched so
    'now' is well past 16:00 ET."""
    today_iso = test_date.isoformat()
    fake_utcnow = datetime(test_date.year, test_date.month, test_date.day, 23, 0)
    fake_now_et = datetime(test_date.year, test_date.month, test_date.day, 18, 0,
                           tzinfo=_ET)
    with patch("src.live.executor.datetime") as mock_dt, \
            patch.object(pd.DataFrame, "to_parquet", MagicMock()):
        mock_dt.now = MagicMock(return_value=fake_now_et)
        mock_dt.utcnow = MagicMock(return_value=fake_utcnow)
        mock_dt.combine = datetime.combine
        _run(StrategyExecutor._export_daily_bars_per_instrument(ex, today_iso))


class TestEarlyCloseEndToEndRealPmc:
    """End-to-end through the REAL get_early_close + real pandas_market_calendars
    (no patch of the calendar) — proves the whole PER-PRODUCT chain, not just the
    wiring. Requires pmc installed (skips otherwise)."""

    def setup_method(self):
        try:
            import pandas_market_calendars  # noqa: F401
        except ImportError:
            pytest.skip("pandas_market_calendars not installed")

    def test_equity_black_friday_complete_no_short(self):
        """NQ on Black Friday, bars complete to the real 13:00 ET halt → no short."""
        from src.utils.trading_calendar import get_early_close, is_trading_day
        d = date(2025, 11, 28)
        assert is_trading_day(d) is True
        assert get_early_close(d, "NQ") is not None
        ex = _make_executor("NQ.v.0")
        ex.md_feed.get_bars = MagicMock(return_value=_bars_ending_at_et(d, 13, 0))
        _drive_real(ex, d)
        ex._buffer_bar_export_short.assert_not_called()

    def test_gold_memorial_day_complete_no_short(self):
        """GC on Memorial Day, bars complete to the real 14:30 ET gold halt →
        no short. A naive 13:00 equity clamp would (wrongly) also pass here, so
        this alone is not the regression pin — the next test is."""
        d = date(2025, 5, 26)  # Memorial Day — gold halts 14:30 ET
        ex = _make_executor("GC.v.0")
        ex.md_feed.get_bars = MagicMock(return_value=_bars_ending_at_et(d, 14, 30))
        _drive_real(ex, d)
        ex._buffer_bar_export_short.assert_not_called()

    def test_gold_memorial_day_real_drop_still_shorts(self):
        """PR #920 HIGH regression pin: GC on Memorial Day with a REAL feed drop
        at 14:00 ET (before the 14:30 gold halt) MUST still buffer a short. A
        naive 13:00 equity clamp would set the threshold to 12:55 and silently
        SWALLOW this genuine multi-hour outage — the exact bug Forge caught."""
        d = date(2025, 5, 26)
        ex = _make_executor("GC.v.0")
        ex.md_feed.get_bars = MagicMock(return_value=_bars_ending_at_et(d, 14, 0))
        _drive_real(ex, d)
        ex._buffer_bar_export_short.assert_called_once()

    def test_gold_full_session_day_real_drop_shorts(self):
        """GC on 2025-07-03 (a FULL session for gold, though equity closes
        early): get_early_close returns None → no clamp → nominal 16:00 ET
        threshold stands, so a real drop at 15:00 ET still shorts."""
        d = date(2025, 7, 3)
        from src.utils.trading_calendar import get_early_close
        assert get_early_close(d, "GC") is None  # full session for gold
        ex = _make_executor("GC.v.0")
        ex.md_feed.get_bars = MagicMock(return_value=_bars_ending_at_et(d, 15, 0))
        _drive_real(ex, d)
        ex._buffer_bar_export_short.assert_called_once()
