"""Unit tests for the daily-bar-export Telegram alert formatter.

Covers issue #159: the formatter must render the journal's `gap_minutes`
verbatim — never recompute against `datetime.utcnow()` or any other clock
source. The "1681m" report on 2026-05-01 (vs journal's `gap_minutes=300`)
is the regression we're pinning against.
"""

import asyncio
import logging
import sys
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Mirror test_live_risk.py: stub heavy infrastructure modules before importing
# executor so the import doesn't require a live DB / IBKR connection.
# We also stub pandas/numpy because executor.py imports them at module top —
# `_notify_bar_export_short` itself touches neither, so a MagicMock module is
# safe here.
for _mod in [
    "pandas",
    "numpy",
    "src.database.connection",
    "src.database.models",
    "src.live.risk",
    "src.live.session",
    "src.tradovate.auth",
    "src.tradovate.client",
    "src.tradovate.contracts",
    "src.tradovate.data",
    "src.tradovate.trading",
    "src.tradovate.ibkr_feed",
    "src.crosstrade.auth",
    "src.crosstrade.client",
    "src.crosstrade.trading",
    "src.config",
    "sqlalchemy",
]:
    sys.modules.setdefault(_mod, MagicMock())

# `src.config.MINI_INSTRUMENT_MAP` and `get_settings` need real-shaped values.
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}


def _settings_stub() -> SimpleNamespace:
    return SimpleNamespace(
        telegram_bot_token="test-token",
        telegram_chat_id="test-chat-id",
    )


sys.modules["src.config"].get_settings = lambda: _settings_stub()

from src.live.executor import LiveStrategy, StrategyExecutor  # noqa: E402


def _run(coro):
    """Tiny pytest-asyncio replacement so this test runs even if pytest-asyncio
    discovery is misconfigured for the repo. `asyncio.run` would also work
    but creates/closes a fresh loop per call which is the safest for Py 3.12+."""
    return asyncio.run(coro)


class TestBarExportShortAlert:
    """`_notify_bar_export_short` must render the `gap_minutes` parameter
    verbatim and never recompute the gap from any clock source inside the
    formatter — that recomputation is the suspected root of the 2026-05-01
    "1681m" report (vs journal's `gap_minutes=300`)."""

    def _capture_post_payload(self) -> dict:
        """Build a mock httpx.AsyncClient that captures the JSON body of the
        first POST and returns it inside an asyncio-friendly context manager."""
        captured: dict = {}

        async def _post(url, json=None, **kw):  # noqa: A002 — mirrors httpx kw name
            captured["url"] = url
            captured["json"] = json
            return MagicMock(status_code=200)

        client = MagicMock()
        client.post = _post

        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)

        ac_factory = MagicMock(return_value=cm)
        return captured, ac_factory

    def test_gap_minutes_rendered_verbatim(self):
        """Pass gap_minutes=300, expect the rendered message to contain
        'Gap: 300m of session data missing' verbatim."""
        captured, ac_factory = self._capture_post_payload()
        last_bar = datetime(2026, 5, 1, 14, 59)

        with patch("httpx.AsyncClient", ac_factory), \
             patch.object(
                 sys.modules["src.config"], "get_settings", _settings_stub,
             ):
            _run(StrategyExecutor._notify_bar_export_short(
                MagicMock(), "NQ.v.0", last_bar, 300,
            ))

        assert captured.get("json"), "expected POST body to be captured"
        text = captured["json"]["text"]
        assert "Gap: 300m of session data missing" in text, text

    def test_does_not_render_recomputed_minutes(self):
        """Regression guard for the 2026-05-01 '1681m' report — the substring
        '1681' must never appear in the message body when gap_minutes=300."""
        captured, ac_factory = self._capture_post_payload()
        last_bar = datetime(2026, 5, 1, 14, 59)

        with patch("httpx.AsyncClient", ac_factory), \
             patch.object(
                 sys.modules["src.config"], "get_settings", _settings_stub,
             ):
            _run(StrategyExecutor._notify_bar_export_short(
                MagicMock(), "NQ.v.0", last_bar, 300,
            ))

        text = captured["json"]["text"]
        assert "1681" not in text, (
            f"formatter recomputed gap_minutes — expected literal 300, got: {text!r}"
        )

    def test_instrument_root_in_header(self):
        """Header strips the .v.0 suffix and uses the symbol root."""
        captured, ac_factory = self._capture_post_payload()
        last_bar = datetime(2026, 5, 1, 14, 59)

        with patch("httpx.AsyncClient", ac_factory), \
             patch.object(
                 sys.modules["src.config"], "get_settings", _settings_stub,
             ):
            _run(StrategyExecutor._notify_bar_export_short(
                MagicMock(), "ES.v.0", last_bar, 301,
            ))

        text = captured["json"]["text"]
        assert "Ralph Bar Export Short: ES" in text, text
        assert "Gap: 301m of session data missing" in text, text


class TestExportDailyBarsTradingDayGate:
    """Issue #279: `_export_daily_bars_per_instrument` must early-return on
    closed-market days (weekends + CME holidays). Without this gate the export
    tick fires at "today 16:00 ET" on Saturday/Sunday/holiday, finds no new
    bars since the prior session close, and emits a junk Ralph Bar Export
    Short Telegram for every active instrument plus writes a stale parquet
    under today's date."""

    @pytest.mark.parametrize(
        "test_date,is_trading_day_expected,label",
        [
            (date(2026, 5, 16), False, "Saturday"),
            (date(2026, 5, 17), False, "Sunday"),
            (date(2026, 12, 25), False, "Christmas (full CME closure)"),
            (date(2026, 5, 25), True, "Memorial Day (CME early-close = trading day, #886)"),
            (date(2026, 7, 3), True, "2026-07-03 federal observed holiday — CME OPEN (issue #886)"),
            (date(2026, 5, 19), True, "Tuesday (trading day)"),
        ],
    )
    def test_gate_blocks_non_trading_days(
        self, test_date, is_trading_day_expected, label, caplog,
    ):
        """On Saturday/Sunday/CME holiday: gate fires, md_feed never probed.
        On a weekday trading day: gate does NOT fire and the post-gate loop
        body actually executes — proven by observing that
        `_bars_exported_today.get(instrument_id)` was consulted for the
        seeded strategy's instrument. Issue #288: without a populated
        `strategies` list the loop was a no-op, so an inverted gate
        (`if is_trading_day(today_et): return`) would have silently
        passed this test.
        """
        executor = MagicMock(spec=StrategyExecutor)

        # Issue #288: seed at least one strategy so `by_instr` is non-empty
        # and the loop body in `_export_daily_bars_per_instrument` is
        # exercised on the positive (trading-day) case. Without this the
        # loop is a no-op and an inverted gate would still pass.
        strat = MagicMock(spec=LiveStrategy)
        strat.instrument_id = "NQ.v.0"
        executor.strategies = [strat]

        # Use a MagicMock for `_bars_exported_today` so we can assert the
        # loop body fired (`.get` was called) on the trading-day case.
        # Configure `.get` to return today's iso so the `continue` on
        # executor.py:5560 fires and short-circuits the rest of the loop
        # body (avoids needing to mock the deeper session / md_feed path).
        today_iso = test_date.isoformat()
        executor._bars_exported_today = MagicMock()
        executor._bars_exported_today.get = MagicMock(return_value=today_iso)
        executor.md_feed = MagicMock()
        executor._bar_export_short_pending = {}

        caplog.set_level(logging.DEBUG, logger="src.live.executor")

        with patch("src.live.executor.datetime") as mock_dt:
            fake_dt = datetime.combine(test_date, datetime.min.time())
            mock_dt.now = MagicMock(return_value=fake_dt)
            mock_dt.utcnow = MagicMock(return_value=fake_dt)
            mock_dt.combine = datetime.combine
            mock_dt.min = datetime.min
            _run(StrategyExecutor._export_daily_bars_per_instrument(
                executor, today_iso,
            ))

        gate_msg = "daily_bar_export_skipped_non_trading_day"
        if is_trading_day_expected:
            assert gate_msg not in caplog.text, (
                f"{label}: gate should NOT have fired on a trading day, "
                f"but skip log was present: {caplog.text!r}"
            )
            # Issue #288: prove the post-gate loop body actually executed.
            # If the gate were inverted (`if is_trading_day: return`) the
            # function would early-return BEFORE this `.get` and this
            # assertion would fail — which is exactly the coverage gap
            # this strengthening closes.
            executor._bars_exported_today.get.assert_called_with("NQ.v.0")
        else:
            assert gate_msg in caplog.text, (
                f"{label}: expected gate to fire and emit "
                f"{gate_msg!r}, got: {caplog.text!r}"
            )
            executor.md_feed.get_bars.assert_not_called()
            # Strengthen negative cases too: the gate must early-return
            # BEFORE the loop body, so `_bars_exported_today.get` must
            # never be consulted either.
            executor._bars_exported_today.get.assert_not_called()
