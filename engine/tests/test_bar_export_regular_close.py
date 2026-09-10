"""Issue #1845: ZS (grain) bar-export false positive + export retry storm.

Three production facts pinned here:

1. REGULAR-CLOSE CLAMP: ZS's day session ends 14:20 ET (13:20 CT), but its
   `live_strategies.session_end` is NULL so the executor derived a 16:00 ET
   expectation — complete grain data read as a permanent "101 minutes short"
   and the rollup alert fired every session (7,760x in 2 days). The export
   now clamps its expected end to the product's regular close; a REAL feed
   drop before that close still shorts.

2. ATTEMPTED-ONCE-PER-DAY INVARIANT: the exported-today marker used to sit
   AFTER the parquet write, so any export failure left the instrument
   unmarked and the main loop re-attempted the whole export (gap-fill fetch
   from IBKR + alert ledger write) every ~2s until the overnight reopen
   (158,646 failed exports on 09-09 alone). The marker now lives in a
   `finally` — every failure mode is bounded to ONE attempt per day.

3. LOUD EXPORT-FAILURE ALERT: a failed export lost the day's parquet with
   only a log line. It now fires `bar_export_failed` (Telegram + ledger).
"""

import asyncio
import logging
import sys
from datetime import date, datetime, time as _time, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

# --- Pollution immunity (graduated sibling-pollution gotcha) --------------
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
import pandas as pd  # noqa: E402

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


def _bars_ending_at_et(d: date, hour: int, minute: int) -> pd.DataFrame:
    """Last bar at ``hour:minute`` ET on ``d``, naive UTC (live-feed shape)."""
    end_utc = (
        datetime(d.year, d.month, d.day, hour, minute, tzinfo=_ET)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )
    idx = pd.date_range(end=end_utc, periods=5, freq="1min")
    return pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0,
                         "Volume": 1}, index=idx)


def _make_executor(instrument_id="ZS.v.0"):
    ex = MagicMock(spec=StrategyExecutor)
    strat = MagicMock(spec=LiveStrategy)
    strat.instrument_id = instrument_id
    strat.session = MagicMock()
    strat.session.is_active = MagicMock(return_value=False)
    strat.session.end_time = _time(16, 0)  # NULL session_end → default RTH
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


def _stub_httpx():
    fake = MagicMock()
    client = MagicMock()
    client.post = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    fake.AsyncClient = MagicMock(return_value=client)
    fake.HTTPError = Exception
    fake.TimeoutException = Exception
    return fake


def _drive(ex, test_date, *, early_close_ret=None, to_parquet=None,
           record_fire=None, notify="real"):
    """Run the real export for ``test_date``. ``to_parquet`` optionally
    replaces DataFrame.to_parquet (e.g. to raise). ``record_fire`` optionally
    replaces src.live.executor.record_fire. ``notify`` mocks the failure
    notifier unless "real" (which runs it with a stubbed httpx transport)."""
    today_iso = test_date.isoformat()
    fake_utcnow = datetime(test_date.year, test_date.month, test_date.day, 23, 0)
    fake_now_et = datetime(test_date.year, test_date.month, test_date.day, 18, 0,
                           tzinfo=_ET)
    if to_parquet is None:
        to_parquet = MagicMock()
    ctxs = [
        patch("src.live.executor.datetime"),
        patch("src.utils.trading_calendar.get_early_close", return_value=early_close_ret),
        patch.object(pd.DataFrame, "to_parquet", to_parquet),
        patch.dict(sys.modules, {"httpx": _stub_httpx()}),
    ]
    if record_fire is not None:
        ctxs.append(patch("src.live.executor.record_fire", record_fire))
    if notify != "real":
        ctxs.append(patch.object(StrategyExecutor, "_notify_bar_export_failed", notify))
    entered = [c.__enter__() for c in ctxs]
    mock_dt = entered[0]
    mock_dt.now = MagicMock(return_value=fake_now_et)
    mock_dt.utcnow = MagicMock(return_value=fake_utcnow)
    mock_dt.combine = datetime.combine
    try:
        _run(StrategyExecutor._export_daily_bars_per_instrument(ex, today_iso))
    finally:
        for c in reversed(ctxs):
            c.__exit__(None, None, None)


class TestGrainRegularCloseClamp:
    """The alert's underlying condition (#1845): a complete ZS day must not
    read as 'short'. Wed 2026-09-09 — real burst date."""

    D = date(2026, 9, 9)

    def test_zs_complete_day_no_short(self):
        """ZS bars complete to the real 14:19 ET last bar (13:19 CT) →
        NO short buffered. This is the exact data from the incident."""
        ex = _make_executor("ZS.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 14, 19))
        _drive(ex, self.D)  # real get_regular_close — no patch
        ex._buffer_bar_export_short.assert_not_called()
        ex.md_feed.fetch_gap_bars.assert_not_awaited()

    def test_zs_real_feed_drop_still_shorts(self):
        """ZS bars stopping 13:00 ET (1h20m before the grain close) → short
        IS buffered. The clamp must not blind genuine drops."""
        ex = _make_executor("ZS.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 13, 0))
        _drive(ex, self.D)
        ex._buffer_bar_export_short.assert_called_once()

    def test_zc_complete_day_no_short(self):
        """ZC shares the CBOT grain close — same protection."""
        ex = _make_executor("ZC.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 14, 19))
        _drive(ex, self.D)
        ex._buffer_bar_export_short.assert_not_called()

    def test_unmapped_root_normal_day_still_shorts_at_16(self):
        """Equity root (unmapped → no regular clamp): bars stopping 15:00 ET
        still short against the nominal 16:00 ET threshold."""
        ex = _make_executor("ES.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 15, 0))
        _drive(ex, self.D)
        ex._buffer_bar_export_short.assert_called_once()

    def test_shorter_strategy_session_wins(self):
        """A strategy whose own session ends BEFORE the grain close keeps the
        earlier threshold (min semantics) — bars to 10:00 ET still short."""
        ex = _make_executor("ZS.v.0")
        ex.strategies[0].session.end_time = _time(11, 30)
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 10, 0))
        _drive(ex, self.D)
        ex._buffer_bar_export_short.assert_called_once()


class TestExportFailureInvariant:
    """The 7,760x multiplier (#1845): a failed export must not re-arm."""

    D = date(2026, 9, 9)
    PROD_ERROR = TypeError("Object of type Timestamp is not JSON serializable")

    def test_failed_parquet_write_marks_attempted(self):
        """to_parquet raising the production error → instrument IS marked
        exported-today (the finally), so the main loop cannot re-attempt."""
        ex = _make_executor("ZS.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 16, 0))
        notify = AsyncMock()
        ex._notify_bar_export_failed = notify
        _drive(ex, self.D, to_parquet=MagicMock(side_effect=self.PROD_ERROR),
               notify=notify)
        assert ex._bars_exported_today.get("ZS.v.0") == self.D.isoformat()
        notify.assert_awaited_once()

    def test_failed_parquet_write_fires_loud_alert(self):
        """The export failure fires ONE bar_export_failed ledger entry
        through the REAL notifier (httpx stubbed, stub creds present)."""
        ex = _make_executor("ZS.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 16, 0))
        fires = []
        ex._notify_bar_export_failed = lambda instr, err: (
            StrategyExecutor._notify_bar_export_failed(ex, instr, err))
        _drive(ex, self.D,
               to_parquet=MagicMock(side_effect=self.PROD_ERROR),
               record_fire=lambda *a, **k: fires.append((a, k)))
        assert len(fires) == 1
        args, kwargs = fires[0]
        assert args[0] == "bar_export_failed"
        assert args[1] == "ZS"
        assert kwargs.get("delivered") is True
        assert not ex._bar_export_short_pending  # no short was buffered

    def test_success_still_marks_attempted(self):
        ex = _make_executor("ZS.v.0")
        ex.md_feed.get_bars = MagicMock(
            return_value=_bars_ending_at_et(self.D, 14, 19))
        _drive(ex, self.D)
        assert ex._bars_exported_today.get("ZS.v.0") == self.D.isoformat()

    def test_no_bars_still_marks_attempted(self):
        ex = _make_executor("ZS.v.0")
        ex.md_feed.get_bars = MagicMock(return_value=pd.DataFrame())
        _drive(ex, self.D)
        assert ex._bars_exported_today.get("ZS.v.0") == self.D.isoformat()


class TestNotifyBarExportFailed:
    """The new notifier: creds-missing → DROP ledger row, no network;
    creds-present → Telegram + IMMEDIATE ledger row."""

    def _drive_notify(self, ex_error, token, chat_id, record_fire):
        ex = MagicMock(spec=StrategyExecutor)
        loop = asyncio.new_event_loop()
        try:
            fake_httpx = MagicMock()
            fake_client = MagicMock()
            fake_client.post = AsyncMock()
            fake_client.__aenter__ = AsyncMock(return_value=fake_client)
            fake_client.__aexit__ = AsyncMock(return_value=False)
            fake_httpx.AsyncClient = MagicMock(return_value=fake_client)
            fake_httpx.HTTPError = Exception
            fake_httpx.TimeoutException = Exception
            with patch.dict(sys.modules, {"httpx": fake_httpx}), \
                    patch("src.live.executor.record_fire", record_fire):
                loop.run_until_complete(
                    StrategyExecutor._notify_bar_export_failed(
                        ex, "ZS.v.0", ex_error))
        finally:
            loop.close()

    def test_creds_missing_records_drop_without_sending(self):
        fires = []
        with patch("src.config.get_settings",
                   return_value=SimpleNamespace(telegram_bot_token=None,
                                                telegram_chat_id=None)):
            self._drive_notify(RuntimeError("boom"), None, None,
                               lambda *a, **k: fires.append((a, k)))
        assert len(fires) == 1
        assert fires[0][0][0] == "bar_export_failed"

    def test_creds_present_sends_and_records(self):
        fires = []
        with patch("src.config.get_settings",
                   return_value=SimpleNamespace(telegram_bot_token="t",
                                                telegram_chat_id="c")):
            self._drive_notify(RuntimeError("boom"), "t", "c",
                               lambda *a, **k: fires.append((a, k)))
        assert len(fires) == 1
        args, kwargs = fires[0]
        assert args[0] == "bar_export_failed"
        assert args[1] == "ZS"
        assert kwargs.get("delivered") is True
