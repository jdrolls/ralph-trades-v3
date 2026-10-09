"""#1854: SL-bar-overlap entries must not dispatch a doomed bracket stop, and
async NT SL-leg rejections (CT "Sent" → NT Rejected) must fire the #658
emergency flatten without waiting for the #1337 REST poll.

Incident (2026-09-10): SI seat 1105 + NQ seat 921 shorted into bars that had
already traded through the SL level. The bracket stop leg was rejected by NT
("Buy stop ... below the market") after CrossTrade acknowledged the whole
bracket as Sent — #658 (sync-reject flatten) never fired and the #1337
naked-bracket poll (~3s) did the flattening, mislabelled as
naked_bracket_remediation.

Fix contract (all asserted here):
  - overlap entry STILL PROCEEDS (#313 skip-on-overlap must not return) but is
    dispatched WITHOUT bracket legs (tp=0, sl=0);
  - an #1854 flatten-after-fill task is armed, stamps close_reason
    sl_overlap_flatten (SL-equivalent, not naked_bracket_remediation) and
    market-flattens once the fill lands;
  - a bracketed (non-overlap) send arms the async SL-reject watcher over
    nt_order_events (#752 webhook feed) which fires #658's
    _sl_reject_emergency_flatten directly;
  - _sl_reject_emergency_flatten stamps close_reason sl_reject_flatten;
  - the #1337 naked-bracket poll is suppressed ONLY while the overlap flatten
    is in flight (no bracket was placed), and runs normally otherwise.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

pytest.importorskip("ib_async")

import src.live.executor as executor_mod  # noqa: E402
from src.live.executor import (  # noqa: E402
    _CLOSE_REASON_SL_OVERLAP,
    _CLOSE_REASON_SL_REJECT,
    StrategyExecutor,
)

LOG = logging.getLogger("src.live.executor")

# Mirror of the incident shape: a SHORT whose signal bar already traded
# through the SL level (bar high == entry + sl_dist).
_OVERLAP_BAR = {"Open": 5000.0, "High": 5010.0, "Low": 4995.0, "Close": 5000.0}
_NO_OVERLAP_BAR = {"Open": 5000.0, "High": 5001.0, "Low": 4999.0, "Close": 5000.0}


def _make_strategy(sl_ticks: int = 10, tp_ticks: int = 200) -> SimpleNamespace:
    return SimpleNamespace(
        id=1105,
        winner_name="Hyper Tiger",
        strategy_type_id="donchian",
        instrument_id="SI.v.0",
        live_instrument_id=None,
        broker_account_name="SimRalph-24",
        follower_accounts=[],
        # Keep the production account-shape helpers on the intended sim-only
        # path while exercising the signal dispatch behavior below.
        has_real_prop_account=False,
        real_firm=None,
        real_account_status=None,
        real_apex_trail_type=None,
        tick_size=1.0,
        contract_size=1,
        live_quantity=None,
        parameters={"sl_ticks": sl_ticks, "tp_ticks": tp_ticks},
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        _last_entry_bar_time=None,
        entry_timing_mode="signal_close",
        orphan_quarantined_at=None,
    )


def _make_executor(bar_row: dict) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = []
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._failure_recovery_until = {}
    ex._daily_rejections = {}
    ex._daily_rejection_date = None
    ex._pending_orders = []
    ex._suppressed_today = []
    ex._flatten_pending = set()
    ex._sl_overlap_flatten_pending = set()
    ex._sl_overlap_strict_close_preflight = AsyncMock(return_value=(True, "exact test fixture"))
    ex._sl_overlap_tasks = set()
    ex._async_sl_reject_watchers = set()
    ex._sl_reject_tasks = set()
    bar_df = pd.DataFrame([bar_row])
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=bar_df))
    ex._in_cme_maintenance_halt = MagicMock(return_value=False)
    ex._check_firm_news_lockout = MagicMock(return_value=None)
    ex._quarantine_unconfirmed_entry = MagicMock(return_value=True)
    # #2134: the durable pre-dispatch reservation is a DB write; stub it like the quarantine gate.
    ex._reserve_entry_dispatch = MagicMock(return_value=True)
    ex._dispatcher_lease_fresh = MagicMock(return_value=True)
    ex._resolve_crosstrade_order_format = MagicMock(return_value="atomic")
    ex._shadow_execution_ledger = MagicMock(return_value=None)
    ex._execute_crosstrade = AsyncMock(
        return_value=SimpleNamespace(status="Sent", error=None, order_id=0)
    )
    ex._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=0)
    )
    ex._save_strategy_state = MagicMock(return_value=None)
    ex._record_order = MagicMock(return_value=777)
    ex._fast_poll_after_send = AsyncMock(return_value=None)
    ex._record_news_suppression = MagicMock(return_value=None)
    ex._notify_trade = AsyncMock(return_value=None)
    # #1854 collaborators (overridable per-test; defaults are the happy path).
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    ex._flatten_with_verify = AsyncMock(return_value=True)
    ex._stamp_position_close_reason = MagicMock(return_value=None)
    ex._schedule_follower_reconcile_after_master_flatten = MagicMock(return_value=None)
    ex._handle_naked_bracket = MagicMock(return_value=None)
    ex._report_failed_flatten = AsyncMock(return_value=False)
    ex._notify_naked_bracket = AsyncMock(return_value=None)
    ex._sl_reject_emergency_flatten = AsyncMock(return_value=None)
    ex._sl_overlap_flatten_after_fill = AsyncMock(return_value=None)
    ex._watch_async_sl_reject = AsyncMock(return_value=None)
    ex._notify_sl_reject_flatten = AsyncMock(return_value=None)
    ex.ct_trader = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        get_orders=AsyncMock(return_value=[]),
    )
    return ex


# ---------------------------------------------------------------------------
# Fix 1 — overlap dispatch drops the doomed bracket, arms the flatten
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlap_short_still_trades_but_dispatches_without_bracket(caplog):
    """AC: overlap short does NOT submit a doomed stop; #313 skip must NOT return."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    signal = {"action": "Sell", "reason": "test_overlap_short", "_bar_time": "2026-09-10 14:24:00"}

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, signal)

    # #313 parity: the entry is STILL dispatched.
    assert ex._execute_crosstrade.await_count == 1
    call = ex._execute_crosstrade.await_args
    # positional: (strategy, action, quantity, tp_ticks, sl_ticks, instrument)
    assert call.args[1] == "Sell"
    assert call.args[3] == 0, "TP leg must be dropped on SL-overlap dispatch"
    assert call.args[4] == 0, "SL leg would be rejected stop-through-market — must not be sent"

    assert "sl_bar_overlap_observed" in caplog.text, "#313 observability marker must stay"
    assert "sl_bar_overlap_flatten_planned" in caplog.text
    assert strat.id in ex._sl_overlap_flatten_pending
    # The flatten-after-fill task is armed (mocked here; driven for real below).
    await asyncio.gather(*list(ex._sl_overlap_tasks))
    assert ex._sl_overlap_flatten_after_fill.await_count == 1
    # Operator notify must report the DISPATCHED ticks (no phantom bracket).
    notify_args = ex._notify_trade.await_args.args
    assert notify_args[3] == 0 and notify_args[4] == 0


@pytest.mark.asyncio
async def test_overlap_dispatch_does_not_arm_async_reject_watcher():
    """No bracket leg was sent — there is no SL for NT to reject."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()

    await ex.execute_signal(
        strat, {"action": "Sell", "reason": "r", "_bar_time": "t"}
    )

    assert ex._watch_async_sl_reject.await_count == 0


@pytest.mark.asyncio
async def test_tradovate_overlap_keeps_designed_bracket():
    """#1854 review round-2 MED: the flatten-after-fill and nt_order_events
    watcher are CrossTrade/NT-addon specific — the Tradovate fallback keeps its
    designed bracket rather than going unbracketed with no flatten owner."""
    ex = _make_executor(_OVERLAP_BAR)
    ex.broker = "tradovate"
    strat = _make_strategy()
    signal = {"action": "Sell", "reason": "r", "_bar_time": "t"}

    await ex.execute_signal(strat, signal)

    assert ex._execute_tradovate.await_count == 1
    call = ex._execute_tradovate.await_args
    # positional: (strategy, action, quantity, tp_ticks, sl_ticks)
    assert call.args[3] == 200 and call.args[4] == 10, (
        "Tradovate fallback must NOT be stripped of its bracket"
    )
    assert ex._sl_overlap_flatten_after_fill.await_count == 0
    assert ex._watch_async_sl_reject.await_count == 0


@pytest.mark.asyncio
async def test_no_overlap_keeps_designed_bracket_and_arms_watcher(caplog):
    """Non-overlap sends are unchanged: full bracket dispatched, watcher armed."""
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    signal = {"action": "Sell", "reason": "test_clean_short", "_bar_time": "2026-09-10 14:30:00"}

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, signal)

    assert ex._execute_crosstrade.await_count == 1
    call = ex._execute_crosstrade.await_args
    assert call.args[3] == 200, "designed TP ticks must be dispatched unchanged"
    assert call.args[4] == 10, "designed SL ticks must be dispatched unchanged"
    assert "sl_bar_overlap_flatten_planned" not in caplog.text
    assert strat.id not in ex._sl_overlap_flatten_pending
    await asyncio.gather(*list(ex._async_sl_reject_watchers))
    assert ex._watch_async_sl_reject.await_count == 1, (
        "bracketed sends arm the #1854 async SL-reject watcher"
    )
    notify_args = ex._notify_trade.await_args.args
    assert notify_args[3] == 200 and notify_args[4] == 10, (
        "bracketed sends report the designed ticks"
    )


# ---------------------------------------------------------------------------
# Fix 1 — flatten-after-fill behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlap_flatten_after_fill_stamps_sl_reason_then_flattens():
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1  # exact entry booker has committed the submitted short
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=65.22)
    ex._flatten_booking_price = MagicMock(return_value=(64.25, 64.25))
    ex._close_position = MagicMock(return_value=True)
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})

    manager = MagicMock()
    manager.attach_mock(ex._stamp_position_close_reason, "stamp")
    manager.attach_mock(ex._flatten_with_verify, "flatten")

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    stamp_call = [c for c in manager.mock_calls if c[0] == "stamp"]
    flatten_call = [c for c in manager.mock_calls if c[0] == "flatten"]
    assert stamp_call and flatten_call
    assert stamp_call[0].args == (strat, _CLOSE_REASON_SL_OVERLAP)
    assert manager.mock_calls.index(stamp_call[0]) < manager.mock_calls.index(flatten_call[0]), (
        "close_reason must be stamped (first-writer-wins) BEFORE the flatten"
    )
    ex._close_position.assert_called_once_with(
        strat, 64.25, executor_mod._EXIT_KIND_FLATTEN,
        verified_exit_fill_price=64.25,
    )
    ex._flatten_with_verify.assert_awaited_once_with(
        strat, "SI.v.0", allow_unconfirmed_entry_quarantine=True,
    )
    ex._schedule_follower_reconcile_after_master_flatten.assert_called_once_with(
        strat, "SI.v.0", "sl_overlap"
    )
    assert strat.id not in ex._sl_overlap_flatten_pending


@pytest.mark.asyncio
async def test_overlap_flatten_timeout_no_fill_exits_without_flattening(caplog, monkeypatch):
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.3)
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)
    # _lookup_broker_fill_price_since_root stub already returns 0.0; CT REST shows flat.

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow()
        )

    ex._flatten_with_verify.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()
    assert "sl_overlap_flatten_timeout_no_fill" in caplog.text
    assert strat.id not in ex._sl_overlap_flatten_pending


@pytest.mark.asyncio
async def test_overlap_flatten_timeout_with_unbooked_broker_position_pages_only(caplog, monkeypatch):
    """A broker snapshot without exact ledger quantity must not be guessed closed."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.3)
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex.ct_trader.get_positions = AsyncMock(
        return_value=[SimpleNamespace(instrument="SI DEC26", net_pos=-1)]
    )

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow()
        )

    ex._flatten_with_verify.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()
    assert "sl_overlap_flatten_timeout_position_found" in caplog.text
    assert "sl_overlap_flatten_waiting_for_exact_entry_booking" in caplog.text
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True
    ex.ct_trader.get_positions.assert_awaited_with(
        "SimRalph-24", raise_on_degraded=True
    )
    assert ex.ct_trader.get_positions.await_count == 2


@pytest.mark.asyncio
async def test_overlap_flatten_catches_booking_during_final_sleep(caplog, monkeypatch):
    """#1854 review round-2 HIGH-2: booking landing during the loop's last
    sleep must still flatten — the post-loop re-sample, not the loop top, owns
    that race."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.3)
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(
        side_effect=lambda _pending: {"matched": strat.current_position == -1}
    )

    def _lookup_then_book(account, base, act, since):
        # First lookups miss; the LAST one books the position (simulates the
        # fast-poll CT-REST fallback booking while we were sleeping).
        if ex._lookup_broker_fill_price_since_root.call_count >= 2:
            strat.current_position = -1
        return 0.0

    ex._lookup_broker_fill_price_since_root = MagicMock(side_effect=_lookup_then_book)

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
        )

    ex._flatten_with_verify.assert_awaited_once_with(
        strat, "SI.v.0", allow_unconfirmed_entry_quarantine=True,
    )
    ex._stamp_position_close_reason.assert_called_with(strat, _CLOSE_REASON_SL_OVERLAP)
    assert "sl_overlap_flatten_triggered" in caplog.text
    assert "booked=True" in caplog.text


@pytest.mark.asyncio
async def test_overlap_flatten_task_crash_escalates_to_naked(caplog, monkeypatch):
    """An entry lookup error before booking may page but cannot auto-close."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 1.0)
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(
        side_effect=RuntimeError("db pool exploded")
    )

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow()
        )

    ex._flatten_with_verify.assert_not_awaited()
    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True
    assert "sl_overlap_flatten_watcher_error" in caplog.text
    assert strat.id not in ex._sl_overlap_flatten_pending


@pytest.mark.asyncio
async def test_overlap_flatten_catches_booking_during_ct_rest_call(caplog, monkeypatch):
    """#1854 review round-3 HIGH: booking can land DURING the awaited CT REST
    check (that booker then skips #1337 because the flag is still set) — the
    post-REST re-sample must catch it instead of declaring the seat unfilled."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.3)
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(
        side_effect=lambda _pending: {"matched": strat.current_position == -1}
    )
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)

    async def _rest_then_book(account, raise_on_degraded):
        # Simulate the concurrent booker landing while this REST call runs.
        strat.current_position = -1
        return []  # CT REST index lag: shows flat

    ex.ct_trader.get_positions = AsyncMock(side_effect=_rest_then_book)

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
        )

    ex._flatten_with_verify.assert_awaited_once_with(
        strat, "SI.v.0", allow_unconfirmed_entry_quarantine=True,
    )
    assert "sl_overlap_flatten_booked_during_rest_check" in caplog.text
    assert "sl_overlap_flatten_triggered" in caplog.text


def test_root_matched_fill_lookup_uses_split_part_root(monkeypatch):
    """#1854 review round-3 MED: the fill trigger must be root-equality —
    LIKE 'SI%' would let an SIL fill trigger an SI seat's flatten."""
    db = _FakeDB(row=SimpleNamespace(price=65.22))
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = _make_executor(_OVERLAP_BAR)

    price = StrategyExecutor._lookup_broker_fill_price_since_root(
        ex, "SimRalph-24", "SI", "Sell", datetime.utcnow()
    )

    assert price == 65.22
    assert "split_part(instrument, ' ', 1) = :root" in db.last_sql
    assert "LIKE" not in db.last_sql.upper().replace("SPLIT_PART", "")
    assert db.last_params["root"] == "SI"
    assert db.last_params["side"] == "Short"


def test_root_matched_fill_lookup_returns_zero_on_error(monkeypatch):
    db = _FakeDB(row=None)
    db.execute = MagicMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = _make_executor(_OVERLAP_BAR)

    price = StrategyExecutor._lookup_broker_fill_price_since_root(
        ex, "SimRalph-24", "SI", "Sell", datetime.utcnow()
    )

    assert price == 0.0


@pytest.mark.asyncio
async def test_overlap_flatten_failure_escalates_to_naked_remediation(caplog):
    """Flatten failed and the position has NO stop by design — page + re-flatten."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=65.22)
    ex._flatten_with_verify = AsyncMock(return_value=False)
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
        )

    ex._handle_naked_bracket.assert_called_once()
    assert ex._handle_naked_bracket.call_args.kwargs.get("confirmed_naked") is True
    assert "sl_overlap_flatten_failed" in caplog.text


@pytest.mark.asyncio
async def test_overlap_flatten_exception_escalates_to_naked_remediation(caplog):
    """#1854 review HARDEN-2: a raised flatten must fail LOUD — the seat is
    unbracketed and #1337 was suppressed for this send."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=65.22)
    ex._flatten_with_verify = AsyncMock(side_effect=RuntimeError("ct webhook down"))
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
        )

    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert pending in ex._pending_orders
    assert "sl_overlap_flatten_exception" in caplog.text


@pytest.mark.asyncio
async def test_overlap_preclose_error_resumes_same_exact_owner_watcher(monkeypatch):
    """A transient error before any close attempt retains the exact retry owner."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})
    ex._stamp_position_close_reason.side_effect = RuntimeError("temporary ledger read error")
    created = []

    class _FakeTask:
        def add_done_callback(self, _callback):
            return None

    def hold_task(coro):
        created.append(coro)
        coro.close()
        return _FakeTask()

    monkeypatch.setattr(executor_mod.asyncio, "create_task", hold_task)
    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    assert len(created) == 1
    assert pending["_sl_overlap_watcher_retry_count"] == 1
    assert pending in ex._pending_orders
    ex._flatten_with_verify.assert_not_awaited()
    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["snapshot_timeout", "source_read_error"])
async def test_overlap_preflight_transient_read_retries_same_owner_then_closes_once(monkeypatch, failure):
    """A transient preflight read failure resumes only the exact owned entry."""
    ex = _make_real_overlap_flatten_executor()
    ex._sl_overlap_flatten_after_fill = StrategyExecutor._sl_overlap_flatten_after_fill.__get__(
        ex, type(ex),
    )
    ex._sl_overlap_strict_close_preflight = StrategyExecutor._sl_overlap_strict_close_preflight.__get__(
        ex, type(ex),
    )
    ex._flatten_with_verify = AsyncMock(return_value=True)
    strat = _make_strategy()
    strat.current_position = -1
    entry_time = datetime(2026, 9, 30, 14, 50, 29)
    strat.orphan_quarantined_at = entry_time
    strat.orphan_recovery_suppressed = False
    proof = {
        "matched": True, "native_instrument": "SI DEC26",
        "effective_account": strat.broker_account_name,
        "position_quantity": -1, "native_quantity": 1,
        "position_price": 65.22, "native_price": 65.22,
        "opened_at": entry_time, "native_time": entry_time,
    }
    pending = {
        "order_db_id": 777, "strategy": strat, "action": "Sell", "quantity": 1,
        "instrument": "SI.v.0", "placed_at": entry_time,
    }
    ex._pending_orders = [pending]
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._flatten_cross_close_risk = MagicMock(return_value=False)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    if failure == "source_read_error":
        ex._pending_entry_open_position_match = MagicMock(side_effect=[
            proof, {"status": "read_error"}, {"status": "read_error"}, proof, proof, proof,
        ])
    else:
        ex._pending_entry_open_position_match = MagicMock(return_value=proof)
    ex._book_verified_flatten = MagicMock(return_value=True)
    positions = [SimpleNamespace(
        account_name=strat.broker_account_name, instrument="SI DEC26",
        net_pos=-1, avg_price=65.22,
    )]
    ex.ct_trader.get_positions = (
        AsyncMock(return_value=positions)
        if failure == "source_read_error"
        else AsyncMock(side_effect=[TimeoutError("transient"), positions])
    )
    ex.ct_trader.get_orders = AsyncMock(return_value=[])
    scheduled = []

    class _Task:
        def add_done_callback(self, _callback):
            return None

    def capture_task(coro):
        scheduled.append(coro)
        return _Task()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(executor_mod.asyncio, "create_task", capture_task)
    monkeypatch.setattr(executor_mod.asyncio, "sleep", no_sleep)
    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", entry_time, pending_order=pending,
    )

    assert len(scheduled) == 1
    assert pending in ex._pending_orders
    assert strat.orphan_recovery_suppressed is False
    ex.ct_trader.flatten_position_with_status.assert_not_awaited()
    assert pending.get("_sl_overlap_watcher_retry_count") == 1

    await scheduled.pop()  # Retry is tied to the same source receipt and ownership.
    ex._flatten_with_verify.assert_awaited_once_with(
        strat, "SI.v.0", allow_unconfirmed_entry_quarantine=True,
    )
    ex._book_verified_flatten.assert_called_once_with(strat, "SI.v.0", 0.0)
    assert ex.ct_trader.get_positions.await_count == (1 if failure == "source_read_error" else 2)


@pytest.mark.asyncio
async def test_overlap_preflight_permanent_extra_order_pages_without_retry_or_send(monkeypatch):
    """A valid source with an account-level working order remains page-only."""
    ex = _make_real_overlap_flatten_executor()
    ex._flatten_with_verify = AsyncMock(return_value=True)
    ex._sl_overlap_strict_close_preflight = StrategyExecutor._sl_overlap_strict_close_preflight.__get__(
        ex, type(ex),
    )
    strat = _make_strategy()
    strat.current_position = -1
    entry_time = datetime(2026, 9, 30, 14, 50, 29)
    proof = {
        "matched": True, "native_instrument": "SI DEC26",
        "effective_account": strat.broker_account_name,
        "position_quantity": -1, "native_quantity": 1,
        "position_price": 65.22, "native_price": 65.22,
        "opened_at": entry_time, "native_time": entry_time,
    }
    pending = {
        "order_db_id": 777, "strategy": strat, "action": "Sell", "quantity": 1,
        "instrument": "SI.v.0", "placed_at": entry_time,
    }
    ex._pending_orders = [pending]
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._pending_entry_open_position_match = MagicMock(return_value=proof)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    ex._flatten_cross_close_risk = MagicMock(return_value=False)
    ex.ct_trader.get_positions = AsyncMock(return_value=[SimpleNamespace(
        account_name=strat.broker_account_name, instrument="SI DEC26",
        net_pos=-1, avg_price=65.22,
    )])
    ex.ct_trader.get_orders = AsyncMock(return_value=[SimpleNamespace(
        account_name=strat.broker_account_name, instrument="NQ DEC26", status="Working",
    )])
    scheduled = []

    def capture_task(coro):
        scheduled.append(coro)
        coro.close()
        return SimpleNamespace(add_done_callback=lambda _callback: None)

    monkeypatch.setattr(executor_mod.asyncio, "create_task", capture_task)
    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", entry_time, pending_order=pending,
    )

    assert pending in ex._pending_orders
    assert scheduled == []
    ex._flatten_with_verify.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True


@pytest.mark.asyncio
async def test_overlap_flatten_timeout_ct_rest_error_pages_without_close_attempt(caplog, monkeypatch):
    """#1854 review HARDEN-1: a FAILED CT REST query must never be read as
    'never filled' — that silently abandons a possibly-open unbracketed seat."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.3)
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex.ct_trader.get_positions = AsyncMock(side_effect=RuntimeError("ct degraded"))

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow()
        )

    ex._flatten_with_verify.assert_not_awaited()
    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True
    assert "sl_overlap_flatten_timeout_positions_error" in caplog.text


@pytest.mark.asyncio
async def test_overlap_flatten_booked_position_flattens_immediately(caplog, monkeypatch):
    """#1854 review HARDEN-3: a fill already BOOKED by the fast-poll CT-REST
    fallback must flatten at once — no 20s nt_executions-only naked window."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1  # booked by fast-poll; webhook lagged
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
        )

    ex._flatten_with_verify.assert_awaited_once_with(
        strat, "SI.v.0", allow_unconfirmed_entry_quarantine=True,
    )
    ex._stamp_position_close_reason.assert_called_with(strat, _CLOSE_REASON_SL_OVERLAP)
    assert "sl_overlap_flatten_triggered" in caplog.text
    assert "booked=True" in caplog.text


@pytest.mark.asyncio
async def test_overlap_runtime_quantity_without_pending_source_never_flattens(monkeypatch):
    """A nonzero runtime position without the source row cannot authorize closeposition."""
    ex = _make_executor(_OVERLAP_BAR)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.1)
    strat = _make_strategy()
    strat.current_position = -1
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=65.22)

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(),
    )

    ex._flatten_with_verify.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()
    ex._handle_naked_bracket.assert_not_called()
    assert strat.id not in ex._sl_overlap_flatten_pending


@pytest.mark.asyncio
async def test_verified_overlap_close_schedules_followers_even_if_ledger_close_fails():
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._flatten_with_verify = AsyncMock(return_value=True)
    ex._book_verified_flatten = MagicMock(return_value=False)

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    ex._book_verified_flatten.assert_called_once_with(strat, "SI.v.0", 0.0)
    ex._schedule_follower_reconcile_after_master_flatten.assert_called_once_with(
        strat, "SI.v.0", "sl_overlap",
    )
    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()


@pytest.mark.asyncio
async def test_overlap_caller_transfers_entry_quarantine_through_real_close_chokepoint(monkeypatch):
    """The real SL-overlap caller transfers only its unsuppressed entry latch.

    This runs the actual `_claim_ambiguous_close_intent` and
    `_flatten_with_verify`; the native exit adapter is stubbed at its evidence
    boundary so the test covers caller/claim/transport ordering without DB fill
    fixture duplication.
    """
    ex = _make_real_overlap_flatten_executor()
    strat = _make_strategy()
    strat.current_position = -1  # exact submitted order has been durably booked
    entry_quarantine = datetime(2026, 9, 30, 14, 50, 29)
    strat.orphan_quarantined_at = entry_quarantine
    strat.orphan_recovery_suppressed = False
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    claim_db = _ClaimDB(rowcount=1)
    ex._quarantine_failed_flatten = MagicMock()
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})
    monkeypatch.setattr(executor_mod, "get_db_bounded", lambda **_kwargs: claim_db)
    monkeypatch.setattr(executor_mod, "log_flatten_attempt", MagicMock())
    monkeypatch.setattr(executor_mod.asyncio, "sleep", AsyncMock())

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    assert len(claim_db.calls) == 1
    claim_sql, claim_params = claim_db.calls[0]
    assert "orphan_quarantined_at = :expected_quarantined_at" in claim_sql
    assert claim_params["expected_quarantined_at"] == entry_quarantine
    assert claim_params["expected_position"] == -1
    assert strat._close_intent_claimed_at == entry_quarantine
    assert strat.orphan_quarantined_at == entry_quarantine
    assert strat.orphan_recovery_suppressed is True
    ex.ct_trader.flatten_position_with_status.assert_awaited_once_with(
        strat.broker_account_name, "SI.v.0",
    )
    ex._session_close_has_native_exit_evidence.assert_awaited_once()
    ex._close_position.assert_called_once_with(
        strat, 65.22, executor_mod._EXIT_KIND_FLATTEN,
        verified_exit_fill_price=65.22,
    )


@pytest.mark.asyncio
async def test_overlap_caller_never_transfers_suppressed_prior_close_latch(monkeypatch):
    ex = _make_real_overlap_flatten_executor()
    strat = _make_strategy()
    strat.current_position = -1
    old_claim = datetime(2026, 9, 30, 14, 50, 20)
    strat.orphan_quarantined_at = old_claim
    strat.orphan_recovery_suppressed = True
    strat._session_close_recovery_suppressed = True
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    claim_db = _ClaimDB(rowcount=1)
    ex._quarantine_failed_flatten = MagicMock()
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})
    monkeypatch.setattr(executor_mod, "get_db_bounded", lambda **_kwargs: claim_db)

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    assert claim_db.calls == []
    ex.ct_trader.flatten_position_with_status.assert_not_awaited()
    assert strat.orphan_quarantined_at == old_claim
    assert strat.orphan_recovery_suppressed is True
    assert strat._session_close_recovery_suppressed is True
    ex._quarantine_failed_flatten.assert_not_called()
    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True
    assert ex._notify_naked_bracket.await_args.args[2] == (
        "SL-overlap position has a prior suppressed close claim; no closeposition was resent"
    )


@pytest.mark.asyncio
async def test_overlap_unbooked_fill_pages_without_sending_or_transferring_latch(caplog, monkeypatch):
    """An observed fill plus broker exposure cannot substitute for exact booking."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.3)
    ex = _make_real_overlap_flatten_executor()
    strat = _make_strategy()
    entry_quarantine = datetime(2026, 9, 30, 14, 50, 29)
    strat.orphan_quarantined_at = entry_quarantine
    strat.orphan_recovery_suppressed = False
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=65.22)
    ex.ct_trader.get_positions = AsyncMock(return_value=[
        SimpleNamespace(instrument="SI DEC26", net_pos=-1),
    ])
    claim_db = _ClaimDB(rowcount=1)
    monkeypatch.setattr(executor_mod, "get_db_bounded", lambda **_kwargs: claim_db)

    with caplog.at_level(logging.CRITICAL, logger="src.live.executor"):
        await StrategyExecutor._sl_overlap_flatten_after_fill(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow(),
        )

    assert "sl_overlap_flatten_waiting_for_exact_entry_booking" in caplog.text
    assert claim_db.calls == []
    ex.ct_trader.flatten_position_with_status.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True
    assert strat.current_position == 0
    assert strat.orphan_quarantined_at == entry_quarantine
    assert strat.orphan_recovery_suppressed is False


@pytest.mark.asyncio
async def test_overlap_watcher_keeps_exact_pending_order_armed_until_late_booking(monkeypatch):
    """A delayed exact booking resumes the same watcher and closes once."""
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.1)
    ex = _make_real_overlap_flatten_executor()
    strat = _make_strategy()
    strat.orphan_quarantined_at = datetime(2026, 9, 30, 14, 50, 29)
    strat.orphan_recovery_suppressed = False
    pending = {
        "order_db_id": 777, "strategy": strat, "action": "Sell", "quantity": 1,
        "instrument": "SI.v.0",
    }
    ex._pending_orders = [pending]
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=65.22)
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": False})
    ex.ct_trader.get_positions = AsyncMock(side_effect=[
        [SimpleNamespace(instrument="SI DEC26", net_pos=-1)],
        [], [],
    ])
    claim_db = _ClaimDB(rowcount=1)
    monkeypatch.setattr(executor_mod, "get_db_bounded", lambda **_kwargs: claim_db)
    monkeypatch.setattr(executor_mod, "log_flatten_attempt", MagicMock())

    async def _after_page_sleep(_seconds):
        if ex._notify_naked_bracket.await_count:
                # Simulate the normal exact-source booking path publishing the
                # signed position and removing this pending row.
                strat.current_position = -1
                if pending in ex._pending_orders:
                    ex._pending_orders.remove(pending)
                ex._pending_entry_open_position_match.return_value = {"matched": True}

    monkeypatch.setattr(executor_mod.asyncio, "sleep", _after_page_sleep)
    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    assert ex._notify_naked_bracket.await_count == 1
    assert len(claim_db.calls) == 1
    assert claim_db.calls[0][1]["expected_position"] == -1
    ex.ct_trader.flatten_position_with_status.assert_awaited_once_with(
        strat.broker_account_name, "SI.v.0",
    )
    assert strat.id not in ex._sl_overlap_flatten_pending


@pytest.mark.asyncio
async def test_overlap_flatten_refuses_shared_account_root_before_close():
    """An exact entry still cannot authorize account-wide close across seats."""
    ex = _make_real_overlap_flatten_executor()
    strat = _make_strategy()
    sibling = _make_strategy()
    sibling.id = 1106
    pending = {
        "order_db_id": 777, "strategy": strat, "action": "Sell", "quantity": 1,
        "instrument": "SI.v.0",
    }
    ex.strategies = [strat, sibling]
    ex._pending_orders = [pending]
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})
    ex._notify_flatten_cross_close_blocked = AsyncMock(return_value=True)

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    ex.ct_trader.flatten_position_with_status.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()
    ex._notify_flatten_cross_close_blocked.assert_awaited_once_with(
        strat, "SI.v.0", "sl_overlap",
    )
    assert any(candidate is pending for candidate in ex._pending_orders)
    assert strat.id not in ex._sl_overlap_flatten_pending


@pytest.mark.asyncio
async def test_overlap_shared_root_refusal_retains_exact_pending_owner():
    """A shared-root refusal must keep the exact receipt visible for later review."""
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1
    pending = {
        "order_db_id": 777, "strategy": strat, "action": "Sell", "quantity": 1,
        "instrument": "SI.v.0",
    }
    ex._pending_orders = []  # the fast booker may already have removed it
    ex._sl_overlap_flatten_pending.add(strat.id)
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})
    ex._flatten_cross_close_risk = MagicMock(return_value=True)

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    assert len(ex._pending_orders) == 1
    assert ex._pending_orders[0] is pending
    ex._flatten_with_verify.assert_not_awaited()
    ex._stamp_position_close_reason.assert_not_called()


# ---------------------------------------------------------------------------
# #1337 suppression scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bracket_ids_poll_skipped_while_overlap_flatten_in_flight(caplog):
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    ex._sl_overlap_flatten_pending.add(strat.id)

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await StrategyExecutor._try_save_bracket_order_ids(ex, strat, "SimRalph-24")

    ex.ct_trader.get_orders.assert_not_awaited()
    assert "bracket_ids_skip_overlap_flatten" in caplog.text
    ex._handle_naked_bracket.assert_not_called()


@pytest.mark.asyncio
async def test_bracket_ids_poll_runs_normally_once_overlap_flatten_done(caplog):
    """AC: #1337 still flattens when neither overlap nor OrderUpdate fires."""
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    assert strat.id not in ex._sl_overlap_flatten_pending

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await StrategyExecutor._try_save_bracket_order_ids(ex, strat, "SimRalph-24")

    ex.ct_trader.get_orders.assert_awaited()
    # get_orders returned [] → no Working STOP → confirmed-naked remediation path.
    ex._handle_naked_bracket.assert_called_once()
    assert ex._handle_naked_bracket.call_args.kwargs.get("confirmed_naked") is True


# ---------------------------------------------------------------------------
# Fix 2 — async SL-reject watcher over nt_order_events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_watcher_fires_658_flatten_on_rejected_stop_event(caplog, monkeypatch):
    monkeypatch.setattr(executor_mod, "_ASYNC_SL_REJECT_WINDOW_S", 0.3)
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1  # entry booked — a stop reject now matters
    event = {
        "order_id": "nt-1",
        "order_action": "BuyToCover",
        "order_type": "StopMarket",
        "stop_price": 65.27,
        "nt_time": datetime.utcnow(),
        "native_reason": None,
    }
    ex._lookup_rejected_stop_event = MagicMock(return_value=event)

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._watch_async_sl_reject(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow()
        )
    # The flatten is spawned as a task — drain it before asserting.
    await asyncio.gather(*list(ex._sl_reject_tasks))

    ex._sl_reject_emergency_flatten.assert_awaited_once()
    flat_args = ex._sl_reject_emergency_flatten.await_args.args
    assert flat_args[0] is strat
    assert flat_args[1] == "SI.v.0"
    assert "BuyToCover" in flat_args[2]
    assert "async_sl_reject_detected" in caplog.text


@pytest.mark.asyncio
async def test_async_watcher_ignores_event_until_entry_booked(monkeypatch):
    """#1854 review HARDEN-5: a rejected stop can only matter once the entry
    filled. Unbooked → keep polling, never fire (kills the unrelated-reject
    false-positive class)."""
    monkeypatch.setattr(executor_mod, "_ASYNC_SL_REJECT_WINDOW_S", 0.3)
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()  # current_position stays 0 — never booked
    event = {
        "order_id": "nt-1",
        "order_action": "BuyToCover",
        "order_type": "StopMarket",
        "stop_price": 65.27,
        "nt_time": datetime.utcnow(),
        "native_reason": None,
    }
    ex._lookup_rejected_stop_event = MagicMock(return_value=event)

    await StrategyExecutor._watch_async_sl_reject(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow()
    )

    ex._sl_reject_emergency_flatten.assert_not_awaited()
    assert ex._lookup_rejected_stop_event.call_count >= 2, (
        "watcher must keep polling so a later booking still triggers the flatten"
    )


@pytest.mark.asyncio
async def test_async_watcher_lookup_error_warns_once_then_continues(caplog, monkeypatch):
    """#1854 review HARDEN-9: a dead nt_order_events feed is visible (one
    warning), never crashes the watcher, and never looks like a clean watch."""
    monkeypatch.setattr(executor_mod, "_ASYNC_SL_REJECT_WINDOW_S", 0.3)
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    ex._lookup_rejected_stop_event = MagicMock(side_effect=RuntimeError("db down"))

    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        await StrategyExecutor._watch_async_sl_reject(
            ex, strat, "SI.v.0", "Sell", datetime.utcnow()
        )

    warnings = [r for r in caplog.records if "async_sl_reject_lookup_error" in r.getMessage()]
    assert len(warnings) == 1, "warn exactly once per watcher window"
    assert ex._lookup_rejected_stop_event.call_count >= 2, "keeps polling"
    ex._sl_reject_emergency_flatten.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_watcher_window_timeout_is_silent(monkeypatch):
    """No rejection → hand the seat back to #1337 + reconcile without noise."""
    monkeypatch.setattr(executor_mod, "_ASYNC_SL_REJECT_WINDOW_S", 0.3)
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    ex._lookup_rejected_stop_event = MagicMock(return_value=None)

    await StrategyExecutor._watch_async_sl_reject(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow()
    )

    ex._sl_reject_emergency_flatten.assert_not_awaited()
    assert ex._lookup_rejected_stop_event.call_count >= 2


@pytest.mark.asyncio
async def test_async_watcher_exits_when_flatten_already_pending():
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    ex._flatten_pending.add(strat.id)
    ex._lookup_rejected_stop_event = MagicMock(return_value=None)

    await StrategyExecutor._watch_async_sl_reject(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow()
    )

    ex._lookup_rejected_stop_event.assert_not_called()
    ex._sl_reject_emergency_flatten.assert_not_awaited()


# ---------------------------------------------------------------------------
# Rejected-stop event matcher
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self, row=None):
        self.row = row
        self.last_params = None
        self.last_sql = ""

    def execute(self, sql, params):
        self.last_sql = str(sql)
        self.last_params = dict(params)
        return _FakeResult(self.row)


@contextmanager
def _fake_get_db(db):
    yield db


class _ClaimDB:
    def __init__(self, rowcount=1):
        self.rowcount = rowcount
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.calls.append((str(sql), dict(params)))
        return SimpleNamespace(rowcount=self.rowcount)


def _make_real_overlap_flatten_executor():
    ex = _make_executor(_OVERLAP_BAR)
    ex._flatten_with_verify = StrategyExecutor._flatten_with_verify.__get__(ex, type(ex))
    ex._flatten_booking_price = MagicMock(return_value=(65.22, 65.22))
    ex._close_position = MagicMock(return_value=True)
    ex._is_cme_exit_send_safe = MagicMock(return_value=True)
    ex._session_close_has_native_exit_evidence = AsyncMock(return_value=65.22)
    ex._clear_verified_close_intent_if_no_open_ledger = MagicMock(return_value=False)
    ex.ct_trader.flatten_position_with_status = AsyncMock(return_value=(True, False))
    ex.ct_trader.get_positions = AsyncMock(return_value=[])
    ex.ct_trader.get_orders = AsyncMock(return_value=[])
    return ex


def test_lookup_rejected_stop_event_short_sl_side_params(monkeypatch):
    db = _FakeDB(row=None)
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = _make_executor(_NO_OVERLAP_BAR)

    result = StrategyExecutor._lookup_rejected_stop_event(
        ex, "SimRalph-24", "SI.v.0", "Sell", datetime.utcnow()
    )

    assert result is None
    # #1854 review HARDEN-4: wide protective-side action match (BuyToCover|Buy
    # for shorts), Reject-state variants, forward-only window.
    assert db.last_params["action"] == "Sell"
    assert "'BuyToCover', 'Buy'" in db.last_sql
    assert "'Rejected', 'Reject'" in db.last_sql
    assert "'StopMarket', 'StopLimit', 'Stop'" in db.last_sql
    # #898: instrument identity is split_part root EQUALITY, never LIKE prefix
    # (LIKE 'SI%' would match a SIL position on the same account).
    assert "split_part(instrument, ' ', 1) = :base_root" in db.last_sql
    assert "LIKE" not in db.last_sql.upper().replace("SPLIT_PART", "")
    assert db.last_params["base_root"] == "SI"
    assert db.last_params["account"] == "SimRalph-24"


def test_lookup_rejected_stop_event_maps_long_sl_side(monkeypatch):
    db = _FakeDB(row=None)
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = _make_executor(_NO_OVERLAP_BAR)

    StrategyExecutor._lookup_rejected_stop_event(
        ex, "SimRalph-24", "NQ.v.0", "Buy", datetime.utcnow()
    )

    assert db.last_params["action"] == "Buy", "long SL leg is a Sell/SellShort stop"
    assert "'Sell', 'SellShort'" in db.last_sql
    assert db.last_params["base_root"] == "NQ"


def test_ct_position_match_rejects_prefix_collision():
    """#898: an SI seat must never match a SIL position (or the reverse)."""
    si = SimpleNamespace(instrument="SI DEC26", net_pos=-1)
    sil = SimpleNamespace(instrument="SIL DEC26", net_pos=-1)
    assert executor_mod._ct_position_matches_symbol(si, "SI") is True
    assert executor_mod._ct_position_matches_symbol(sil, "SI") is False
    assert executor_mod._ct_position_matches_symbol(si, "SIL") is False
    empty = SimpleNamespace(instrument="", net_pos=-1)
    assert executor_mod._ct_position_matches_symbol(empty, "SI") is False


def test_lookup_rejected_stop_event_rejects_unknown_action():
    ex = _make_executor(_NO_OVERLAP_BAR)
    assert (
        StrategyExecutor._lookup_rejected_stop_event(
            ex, "acct", "SI", "SellShort", datetime.utcnow()
        )
        is None
    )


def test_lookup_rejected_stop_event_returns_event_dict(monkeypatch):
    nt_time = datetime.utcnow()
    db = _FakeDB(
        row=("nt-9", "BuyToCover", "StopMarket", 65.27, nt_time, None)
    )
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = _make_executor(_NO_OVERLAP_BAR)

    event = StrategyExecutor._lookup_rejected_stop_event(
        ex, "SimRalph-24", "SI", "Sell", datetime.utcnow()
    )

    assert event == {
        "order_id": "nt-9",
        "order_action": "BuyToCover",
        "order_type": "StopMarket",
        "stop_price": 65.27,
        "nt_time": nt_time,
        "native_reason": None,
    }


# ---------------------------------------------------------------------------
# #658 flatten attribution (both sync and async paths funnel through here)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sl_reject_flatten_stamps_sl_reject_reason_before_flatten():
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()

    manager = MagicMock()
    manager.attach_mock(ex._stamp_position_close_reason, "stamp")
    manager.attach_mock(ex._flatten_with_verify, "flatten")

    await StrategyExecutor._sl_reject_emergency_flatten(
        ex, strat, "SI.v.0", "Buy stop ... below the market"
    )

    stamp_call = [c for c in manager.mock_calls if c[0] == "stamp"]
    flatten_call = [c for c in manager.mock_calls if c[0] == "flatten"]
    assert stamp_call and flatten_call
    assert all(c.args == (strat, _CLOSE_REASON_SL_REJECT) for c in stamp_call)
    assert manager.mock_calls.index(stamp_call[0]) < manager.mock_calls.index(flatten_call[0])
    ex._schedule_follower_reconcile_after_master_flatten.assert_called_once_with(
        strat, "SI.v.0", "sl_reject"
    )


@pytest.mark.asyncio
async def test_sl_reject_flatten_failure_escalates_to_naked(caplog):
    """#1854 review round-3 MED: #658 is now the PRIMARY async-reject handler —
    a failed flatten must page the #575 naked path, not logs-and-hopes."""
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()
    ex._flatten_with_verify = AsyncMock(return_value=False)

    with caplog.at_level(logging.ERROR, logger="src.live.executor"):
        await StrategyExecutor._sl_reject_emergency_flatten(
            ex, strat, "SI.v.0", "Buy stop ... below the market"
        )

    ex._handle_naked_bracket.assert_called_once()
    assert ex._handle_naked_bracket.call_args.kwargs.get("confirmed_naked") is True
    assert "sl_reject_flatten_failed" in caplog.text


@pytest.mark.asyncio
async def test_sl_reject_pre_send_refusal_pages_and_reconciles_without_second_close():
    ex = _make_executor(_NO_OVERLAP_BAR)
    strat = _make_strategy()

    async def refused_before_send(*_args, **_kwargs):
        strat._last_flatten_refused_before_send = True
        return False

    ex._flatten_with_verify = AsyncMock(side_effect=refused_before_send)

    await StrategyExecutor._sl_reject_emergency_flatten(
        ex, strat, "SI.v.0", "Buy stop rejected below market"
    )

    ex._report_failed_flatten.assert_awaited_once_with(
        strat, "SI.v.0", suppress_recovery=True,
    )
    ex._handle_naked_bracket.assert_not_called()
    ex._schedule_follower_reconcile_after_master_flatten.assert_called_once_with(
        strat, "SI.v.0", "sl_reject",
    )
    ex._notify_sl_reject_flatten.assert_awaited_once()
    assert ex._notify_sl_reject_flatten.await_args.kwargs["pre_send_refused"] is True


@pytest.mark.asyncio
async def test_overlap_pre_send_refusal_pages_and_reconciles_without_second_close():
    ex = _make_executor(_OVERLAP_BAR)
    strat = _make_strategy()
    strat.current_position = -1  # already booked: flatten path runs immediately
    ex._sl_overlap_flatten_pending.add(strat.id)

    async def refused_before_send(*_args, **_kwargs):
        strat._last_flatten_refused_before_send = True
        return False

    ex._flatten_with_verify = AsyncMock(side_effect=refused_before_send)
    pending = {"strategy": strat, "order_db_id": 777, "action": "Sell", "quantity": 1}
    ex._pending_orders = [pending]
    ex._pending_entry_open_position_match = MagicMock(return_value={"matched": True})

    await StrategyExecutor._sl_overlap_flatten_after_fill(
        ex, strat, "SI.v.0", "Sell", datetime.utcnow(), pending_order=pending,
    )

    ex._report_failed_flatten.assert_awaited_once_with(
        strat, "SI.v.0", suppress_recovery=True,
    )
    ex._handle_naked_bracket.assert_not_called()
    ex._notify_naked_bracket.assert_awaited_once()
    assert ex._notify_naked_bracket.await_args.kwargs["force_safety_page"] is True
    assert "no closeposition was sent" in ex._notify_naked_bracket.await_args.args[2]
    ex._schedule_follower_reconcile_after_master_flatten.assert_not_called()
