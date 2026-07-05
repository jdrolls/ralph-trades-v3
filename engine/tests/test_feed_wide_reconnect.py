"""Tests for the feed-wide-blackout → forced-reconnect escalation (issue #888).

Covers the recovery the 2026-07-03 5.5-hour feed-wide IBKR blackout lacked: when
per-instrument resubscribe logs success (reqHistoricalData returns the stale
historical snapshot) but keepUpToDate never resumes, and EVERY in-session instrument
is dark at once, the executor forces a full IB reconnect — the in-process equivalent
of a ralph-live restart.

Two units:
  - IBKRFeed.force_reconnect — drops the live connection (data-only feed) so connect()'s
    keep-alive loop re-runs qualify+subscribe; no-op + swallow-error paths.
  - StrategyExecutor._check_feed_wide_blackout — the gated escalation state machine.

Uses the StrategyExecutor.__new__() / IBKRFeed.__new__() bypass so no broker/IB
constructor runs, and the pollution-immune `import src.config as cfg_mod;
monkeypatch.setattr(cfg_mod, "get_settings", ...)` settings patch (a sibling test,
test_bar_export_alert.py, replaces sys.modules["src.config"] with a MagicMock at import,
which breaks the "src.config.get_settings" string-path resolve under polluter-first
collection — see test_ensure_strategy_subscriptions.py:97).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

from src.live import executor as ex_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# IBKRFeed.force_reconnect
# ---------------------------------------------------------------------------


def _real_ibkr_feed_cls():
    """Return the REAL IBKRFeed class even under sibling pollution.

    test_bar_export_alert.py does `sys.modules.setdefault("src.tradovate.ibkr_feed",
    MagicMock())` at import, so a module-top `from src.tradovate.ibkr_feed import
    IBKRFeed` binds to a MagicMock under polluter-first collection (and `.__new__`
    on a MagicMock raises TypeError). Drop ONLY that exact mocked entry (per the
    "drop only the modules your test imports, by exact name" rule) and import the
    real module fresh — force_reconnect never touches pandas, so the mocked `pandas`
    the real module binds at `import pandas as pd` is harmless and left alone.
    """
    import importlib
    import sys
    if isinstance(sys.modules.get("src.tradovate.ibkr_feed"), MagicMock):
        del sys.modules["src.tradovate.ibkr_feed"]
    return importlib.import_module("src.tradovate.ibkr_feed").IBKRFeed


def _feed_obj(connected: bool, disconnect_raises: Exception | None = None):
    cls = _real_ibkr_feed_cls()
    feed = cls.__new__(cls)
    ib = MagicMock()
    ib.isConnected.return_value = connected
    if disconnect_raises is not None:
        ib.disconnect.side_effect = disconnect_raises
    feed._ib = ib
    return feed


def test_force_reconnect_drops_when_connected():
    feed = _feed_obj(connected=True)
    assert feed.force_reconnect(reason="feed_wide_blackout") is True
    feed._ib.disconnect.assert_called_once()


def test_force_reconnect_noop_when_disconnected():
    feed = _feed_obj(connected=False)
    # Not connected → connect() is already reconnecting; nothing to drop.
    assert feed.force_reconnect() is False
    feed._ib.disconnect.assert_not_called()


def test_force_reconnect_swallows_disconnect_error():
    feed = _feed_obj(connected=True, disconnect_raises=RuntimeError("boom"))
    # A disconnect() that raises must not propagate into the recovery loop.
    assert feed.force_reconnect() is False


# ---------------------------------------------------------------------------
# StrategyExecutor._check_feed_wide_blackout
# ---------------------------------------------------------------------------


def _sess(active: bool) -> SimpleNamespace:
    return SimpleNamespace(is_active=lambda now_et: active)


def _strat(instrument_id: str, *, active: bool = True, acct: str = "apex-1",
           live_instrument_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        instrument_id=instrument_id,
        live_instrument_id=live_instrument_id or instrument_id,
        broker_account_name=acct,
        session=_sess(active),
    )


def _settings(after=180, cooldown=600, min_instr=2, stale_thr=300) -> SimpleNamespace:
    return SimpleNamespace(
        ralph_feed_wide_reconnect_after_seconds=after,
        ralph_feed_wide_reconnect_cooldown_seconds=cooldown,
        ralph_feed_wide_reconnect_min_instruments=min_instr,
        ralph_feed_wide_stale_threshold_seconds=stale_thr,
    )


def _md_feed(stale, *, force_result: bool = True,
             stale_raises: Exception | None = None) -> MagicMock:
    feed = MagicMock()

    def _get_stale(max_age_seconds=300):
        if stale_raises is not None:
            raise stale_raises
        return list(stale)

    feed.get_stale_instruments = MagicMock(side_effect=_get_stale)
    feed.force_reconnect = MagicMock(return_value=force_result)
    return feed


def _prep(monkeypatch, feed, *, globex_open=True, now=5000.0,
          after=180, cooldown=600, min_instr=2, stale_thr=300) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    import src.config as cfg_mod  # binds to sys.modules["src.config"] (real or polluter mock)
    monkeypatch.setattr(
        cfg_mod, "get_settings",
        lambda: _settings(after, cooldown, min_instr, stale_thr), raising=False,
    )
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: now)
    monkeypatch.setattr(ex_mod, "cme_globex_open", lambda et: globex_open)
    ex.md_feed = feed
    ex._notify_feed_wide_reconnect = AsyncMock()
    ex._feed_wide_dark_since = None
    ex._feed_wide_reconnect_last_at = 0.0
    return ex


def test_globex_closed_never_reconnects_and_resets_clock(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"])
    ex = _prep(monkeypatch, feed, globex_open=False)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    ex._feed_wide_dark_since = 4000.0  # pretend a prior open-market episode was armed
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()
    ex._notify_feed_wide_reconnect.assert_not_awaited()
    assert ex._feed_wide_dark_since is None  # cleared on close


def test_too_few_active_instruments_no_reconnect(monkeypatch):
    feed = _md_feed(["CL"])
    ex = _prep(monkeypatch, feed, min_instr=2)
    ex.strategies = [_strat("CL")]  # only one active instrument, dark
    ex._feed_wide_dark_since = 4000.0
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()
    assert ex._feed_wide_dark_since is None


def test_bench_seats_excluded_from_expected_set(monkeypatch):
    feed = _md_feed(["CL", "ES"])
    ex = _prep(monkeypatch, feed, min_instr=2)
    # One real seat + one bench seat (simralph prefix). Bench must NOT count, so the
    # expected-live set is size 1 < min_instruments → no reconnect.
    ex.strategies = [_strat("CL"), _strat("ES", acct="simralph-bench-1")]
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()


def test_off_session_instruments_excluded(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"])
    ex = _prep(monkeypatch, feed, min_instr=2)
    # Only CL + ES have active sessions; MGC is off-session (bars may legitimately lag).
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC", active=False)]
    # CL + ES both dark → feed-wide over the 2 in-session instruments → arms the clock.
    _run(ex._check_feed_wide_blackout())
    assert ex._feed_wide_dark_since == 5000.0
    feed.force_reconnect.assert_not_called()


def test_partial_darkness_resets_clock(monkeypatch):
    feed = _md_feed(["CL", "ES"])  # MGC is live
    ex = _prep(monkeypatch, feed, min_instr=2)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    ex._feed_wide_dark_since = 4000.0  # previously armed
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()
    assert ex._feed_wide_dark_since is None  # not feed-wide → disarm


def test_first_feed_wide_cycle_arms_clock_no_reconnect(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"])
    ex = _prep(monkeypatch, feed, now=5000.0)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    _run(ex._check_feed_wide_blackout())
    assert ex._feed_wide_dark_since == 5000.0
    feed.force_reconnect.assert_not_called()
    ex._notify_feed_wide_reconnect.assert_not_awaited()


def test_within_confirmation_window_no_reconnect(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"])
    ex = _prep(monkeypatch, feed, now=5000.0, after=180)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    ex._feed_wide_dark_since = 5000.0 - 100  # only 100s < after=180
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()
    assert ex._feed_wide_dark_since == 4900.0  # clock unchanged


def test_persisted_blackout_forces_reconnect_and_pages(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"], force_result=True)
    ex = _prep(monkeypatch, feed, now=5000.0, after=180)
    ex.strategies = [_strat("MGC"), _strat("CL"), _strat("ES")]
    ex._feed_wide_dark_since = 5000.0 - 200  # 200s >= after=180
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_called_once_with(reason="feed_wide_blackout")
    ex._notify_feed_wide_reconnect.assert_awaited_once_with(
        ["CL", "ES", "MGC"], 200, True,
    )
    assert ex._feed_wide_reconnect_last_at == 5000.0
    assert ex._feed_wide_dark_since is None  # reset after firing


def test_cooldown_blocks_repeat_reconnect(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"])
    ex = _prep(monkeypatch, feed, now=5000.0, after=180, cooldown=600)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    ex._feed_wide_dark_since = 5000.0 - 300  # dark long enough to fire
    ex._feed_wide_reconnect_last_at = 5000.0 - 100  # but reconnected 100s ago < cooldown=600
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()
    assert ex._feed_wide_dark_since == 4700.0  # clock left intact under cooldown


def test_reconnect_after_cooldown_expires(monkeypatch):
    feed = _md_feed(["CL", "ES", "MGC"])
    ex = _prep(monkeypatch, feed, now=5000.0, after=180, cooldown=600)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    ex._feed_wide_dark_since = 5000.0 - 300
    ex._feed_wide_reconnect_last_at = 5000.0 - 700  # last reconnect 700s ago > cooldown=600
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_called_once()


def test_dropped_false_still_pages(monkeypatch):
    # force_reconnect returns False (feed already disconnected) — the attempt still
    # happened; the operator page must still fire with dropped=False.
    feed = _md_feed(["CL", "ES", "MGC"], force_result=False)
    ex = _prep(monkeypatch, feed, now=5000.0, after=180)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    ex._feed_wide_dark_since = 5000.0 - 200
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_called_once()
    ex._notify_feed_wide_reconnect.assert_awaited_once_with(["CL", "ES", "MGC"], 200, False)


def test_stale_check_error_is_guarded(monkeypatch):
    feed = _md_feed([], stale_raises=RuntimeError("md down"))
    ex = _prep(monkeypatch, feed)
    ex.strategies = [_strat("CL"), _strat("ES"), _strat("MGC")]
    # Must not raise; no reconnect on a stale-read failure.
    _run(ex._check_feed_wide_blackout())
    feed.force_reconnect.assert_not_called()


def test_live_instrument_id_used_over_base(monkeypatch):
    # A seat with a distinct live_instrument_id must be keyed on live id (the feed's
    # subscription id), matching get_stale_instruments' keys.
    feed = _md_feed(["MGC.v.0", "CL.v.0"])
    ex = _prep(monkeypatch, feed, min_instr=2, now=5000.0)
    ex.strategies = [
        _strat("MGC", live_instrument_id="MGC.v.0"),
        _strat("CL", live_instrument_id="CL.v.0"),
    ]
    _run(ex._check_feed_wide_blackout())
    assert ex._feed_wide_dark_since == 5000.0  # armed → keyed on live ids correctly
