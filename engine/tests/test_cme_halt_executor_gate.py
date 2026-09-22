"""Executor-level CME maintenance-halt entry suppression (#644, EPIC #595 P3-D).

`SessionConfig.can_enter` suppresses windowed sessions, but two entry paths reach the broker
WITHOUT a can_enter halt check: (a) the next_bar_open deferred dispatch
(_process_pending_next_bar_entries fires AFTER can_enter passed on the prior bar) and (b)
GLOBEX / None-session seats (the executor guards `if strategy.session and not can_enter()`, so
session=None never calls can_enter). Both converge on `_send_order_now`, the single entry
broker-dispatch chokepoint — so a session-INDEPENDENT halt guard there closes both bypasses.

These tests exercise the pure decision seam `_in_cme_maintenance_halt` (DST-correct, ET-anchored)
and prove `_send_order_now` short-circuits (no broker dispatch) when the seam says halt.

Skipped off the production VPS — `src.live.executor` imports `ib_async` (not in the dev install);
dora CI runs them.

Collection-order note: like the existing executor tests (test_live_executor_news_gate,
test_511_faithful_entry_gates), this file imports `src.live.executor`, so it is sensitive to a
sibling that stubs executor's deps (e.g. test_bar_export_alert stubbing src.live.session as a
MagicMock) earlier in the SAME process. Run it isolated (how dora CI runs the executor tests);
the pollution-IMMUNE coverage of the core halt logic lives in test_cme_halt_suppression.py. We
deliberately do NOT drop+re-import executor here — that breaks the polluter's own tests (it
depends on the dropped module).
"""
from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402

ET = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

EDT_DAY = (2026, 7, 15)  # Wed, EDT
EST_DAY = (2026, 1, 14)  # Wed, EST


@pytest.fixture
def executor() -> StrategyExecutor:
    """Build a StrategyExecutor without invoking broker constructors (news-gate pattern)."""
    return StrategyExecutor.__new__(StrategyExecutor)


def _et(y, mo, d, h, mi, s=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=ET)


# --------------------------------------------------------------------------------------
# Pure seam: _in_cme_maintenance_halt
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize("day", [EDT_DAY, EST_DAY])
def test_seam_boundaries(executor, day):
    y, mo, d = day
    assert executor._in_cme_maintenance_halt(_et(y, mo, d, 16, 54, 59)) is False
    assert executor._in_cme_maintenance_halt(_et(y, mo, d, 16, 55, 0)) is True
    assert executor._in_cme_maintenance_halt(_et(y, mo, d, 17, 30, 0)) is True
    assert executor._in_cme_maintenance_halt(_et(y, mo, d, 18, 4, 59)) is True
    assert executor._in_cme_maintenance_halt(_et(y, mo, d, 18, 5, 0)) is False


def test_seam_accepts_utc_aware_instant(executor):
    # 17:30 ET == 21:30Z (EDT). A tz-aware non-ET instant is converted, not mis-read.
    aware_utc = _et(*EDT_DAY, 17, 30).astimezone(UTC)
    assert executor._in_cme_maintenance_halt(aware_utc) is True


def test_seam_naive_treated_as_et(executor):
    naive = datetime(*EDT_DAY, 17, 30)
    assert executor._in_cme_maintenance_halt(naive) is True


# --------------------------------------------------------------------------------------
# _send_order_now short-circuits during the halt (no broker dispatch) — covers the
# next_bar_open deferred path and GLOBEX/None-session seats.
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["signal_close", "next_bar_open"])
async def test_send_order_now_suppressed_in_halt(executor, monkeypatch, caplog, mode):
    # Force the seam True; the guard is the FIRST statement in _send_order_now, so it must
    # return before touching any broker attribute (none are set on this bare executor).
    monkeypatch.setattr(executor, "_in_cme_maintenance_halt", lambda now=None: True)
    # A sentinel that explodes if dispatch proceeds past the guard.
    def _boom(*a, **k):  # pragma: no cover - must never be called in the halt
        raise AssertionError("dispatch proceeded past the halt guard")
    monkeypatch.setattr(executor, "_record_order", _boom, raising=False)

    strategy = SimpleNamespace(id=243, live_quantity=1, contract_size=1)
    caplog.set_level(logging.INFO)
    result = await executor._send_order_now(
        strategy, {"action": "buy", "reason": "test"}, mode=mode
    )
    assert result is None
    assert "cme_maintenance_halt_entry_suppressed" in caplog.text
    assert f"mode={mode}" in caplog.text


@pytest.mark.parametrize('mode', ['signal_close', 'next_bar_open'])
async def test_grain_dispatch_cutoff_covers_none_session(executor, monkeypatch, caplog, mode):
    from src.live import executor as ex_mod
    from src.live.session import grain_can_enter as real_grain_can_enter

    monkeypatch.setattr(executor, '_in_cme_maintenance_halt', lambda: False)
    # Exercise the real product calendar at the incident's late-close time.
    monkeypatch.setattr(ex_mod, 'grain_can_enter', lambda instrument, now: real_grain_can_enter(
        instrument, datetime(2026, 9, 22, 15, 59, tzinfo=ET),
    ))
    strategy = SimpleNamespace(id=1311, instrument_id='ZS.v.0', live_instrument_id=None, session=None)
    caplog.set_level(logging.INFO)
    # A bare executor has no trader: any attempt to dispatch fails the test.
    await executor._send_order_now(strategy, {'action': 'Sell'}, mode)
    assert 'grain_session_entry_suppressed' in caplog.text


def test_grain_recovery_uses_product_reopen(executor):
    assert not executor._is_cme_market_open(_et(2026, 9, 22, 18, 30), instrument='ZS.v.0')
    assert executor._is_cme_market_open(_et(2026, 9, 22, 20, 0), instrument='ZS.v.0')
    assert executor._is_cme_market_open(_et(2026, 9, 22, 18, 30), instrument='NQ.v.0')
