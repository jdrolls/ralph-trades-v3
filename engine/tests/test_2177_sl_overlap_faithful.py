"""#2177 (#1901 D3): in backtest-faithful mode an SL-overlap entry follows the
backtest's declared fill model — it is dispatched WITH its designed bracket and
held, never stripped and market-flattened on fill.

Why: the #1854 overlap predicate is measured on the SIGNAL bar's range against
the signal close. The backtest enters at the NEXT bar's open with the stop at
``fill ± sl_ticks`` and only exits when the entry bar (or a later bar) reaches
that stop. A signal-bar overlap therefore says nothing about whether the stop is
through the market at entry, and NT places the ATM stop relative to the FILL, so
the stop is through the market only when price moves > sl_ticks between fill and
stop placement. That residual case is a broker rejection, handled by the #658
synchronous / #1854 asynchronous SL-reject flatten and the #1337 poll, which
stay armed (no naked position).

Non-faithful mode keeps the #1854 strip + flatten-on-fill unchanged.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

import src.live.executor as executor_mod  # noqa: E402
from src.live.executor import _sl_overlap_strips_bracket  # noqa: E402
from tests.test_1854_sl_overlap_flatten import (  # noqa: E402
    _NO_OVERLAP_BAR,
    _OVERLAP_BAR,
    _make_executor,
    _make_strategy,
)

# Long mirror of _OVERLAP_BAR: bar low == entry - sl_dist (10 ticks of 1.0).
_OVERLAP_BAR_LONG = {"Open": 5000.0, "High": 5005.0, "Low": 4990.0, "Close": 5000.0}


def _risk(faithful):
    return SimpleNamespace(backtest_faithful=faithful)


# ---------------------------------------------------------------------------
# Pure predicate — the single rule the executor (and any audit) reads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overlaps,faithful,expected",
    [
        (True, False, True),    # #1854 non-faithful: strip + flatten on fill
        (True, True, False),    # #2177 faithful: keep the designed bracket
        (False, False, False),  # no overlap: never strip
        (False, True, False),
    ],
)
def test_strip_predicate_matrix(overlaps, faithful, expected):
    assert _sl_overlap_strips_bracket(overlaps_sl=overlaps, backtest_faithful=faithful) is expected


def test_strip_predicate_requires_literal_true_faithful_flag():
    """A truthy non-bool (e.g. a MagicMock risk attribute) is NOT faithful mode —
    the bypass needs the real boolean flag."""
    assert _sl_overlap_strips_bracket(overlaps_sl=True, backtest_faithful="true") is True
    assert _sl_overlap_strips_bracket(overlaps_sl=True, backtest_faithful=None) is True


# ---------------------------------------------------------------------------
# Faithful mode: overlap entries keep the bracket (long and short)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("action,bar", [("Sell", _OVERLAP_BAR), ("Buy", _OVERLAP_BAR_LONG)])
async def test_faithful_overlap_dispatches_designed_bracket_and_holds(caplog, action, bar):
    ex = _make_executor(bar)
    ex.risk = _risk(True)
    strat = _make_strategy(sl_ticks=10, tp_ticks=200)

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, {"action": action, "reason": "r", "_bar_time": "2026-10-07 14:00:00"})

    assert ex._execute_crosstrade.await_count == 1
    call = ex._execute_crosstrade.await_args
    assert call.args[1] == action
    assert call.args[3] == 200 and call.args[4] == 10, "faithful mode must send the designed bracket"
    # The #313 observation marker stays; the #1854 strip/flatten does not happen.
    assert "sl_bar_overlap_observed" in caplog.text
    assert "sl_bar_overlap_bracket_kept" in caplog.text
    assert "sl_bar_overlap_flatten_planned" not in caplog.text
    assert strat.id not in ex._sl_overlap_flatten_pending
    await asyncio.gather(*list(ex._sl_overlap_tasks), *list(ex._async_sl_reject_watchers))
    assert ex._sl_overlap_flatten_after_fill.await_count == 0, "no unmodeled flatten in faithful mode"
    # Broker-rejection containment: the async NT SL-reject watcher is armed.
    assert ex._watch_async_sl_reject.await_count == 1
    notify_args = ex._notify_trade.await_args.args
    assert notify_args[3] == 200 and notify_args[4] == 10


@pytest.mark.asyncio
async def test_faithful_no_overlap_unchanged(caplog):
    ex = _make_executor(_NO_OVERLAP_BAR)
    ex.risk = _risk(True)
    strat = _make_strategy()

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, {"action": "Sell", "reason": "r", "_bar_time": "t"})

    call = ex._execute_crosstrade.await_args
    assert call.args[3] == 200 and call.args[4] == 10
    assert "sl_bar_overlap_observed" not in caplog.text
    assert "sl_bar_overlap_bracket_kept" not in caplog.text
    await asyncio.gather(*list(ex._async_sl_reject_watchers))
    assert ex._watch_async_sl_reject.await_count == 1


@pytest.mark.asyncio
async def test_faithful_overlap_sync_stop_through_market_reject_still_flattens():
    """SL already through the market at bracket placement (NT rejects it
    synchronously): #658 emergency flatten fires — no naked position."""
    ex = _make_executor(_OVERLAP_BAR)
    ex.risk = _risk(True)
    ex._notify_rejection_alert = AsyncMock(return_value=None)
    err = "Buy stop or buy stop limit orders can't be placed below the market."
    ex._execute_crosstrade = AsyncMock(return_value=SimpleNamespace(status="Rejected", error=err, order_id=0))
    strat = _make_strategy()

    await ex.execute_signal(strat, {"action": "Sell", "reason": "r", "_bar_time": "t"})
    await asyncio.gather(*list(ex._sl_reject_tasks))

    call = ex._execute_crosstrade.await_args
    assert call.args[4] == 10, "the designed stop was sent"
    assert ex._sl_reject_emergency_flatten.await_count == 1
    assert ex._sl_reject_emergency_flatten.await_args.args[2] == err
    assert ex._sl_overlap_flatten_after_fill.await_count == 0


# ---------------------------------------------------------------------------
# Non-faithful mode: #1854 behaviour unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("risk", [_risk(False), None])
@pytest.mark.parametrize("action,bar", [("Sell", _OVERLAP_BAR), ("Buy", _OVERLAP_BAR_LONG)])
async def test_non_faithful_overlap_keeps_1854_strip_and_flatten(caplog, risk, action, bar):
    ex = _make_executor(bar)
    if risk is not None:
        ex.risk = risk
    strat = _make_strategy()

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, {"action": action, "reason": "r", "_bar_time": "t"})

    call = ex._execute_crosstrade.await_args
    assert call.args[3] == 0 and call.args[4] == 0
    assert "sl_bar_overlap_flatten_planned" in caplog.text
    assert "sl_bar_overlap_bracket_kept" not in caplog.text
    assert strat.id in ex._sl_overlap_flatten_pending
    await asyncio.gather(*list(ex._sl_overlap_tasks))
    assert ex._sl_overlap_flatten_after_fill.await_count == 1
    assert ex._watch_async_sl_reject.await_count == 0


# ---------------------------------------------------------------------------
# Sol r1-r3 HIGH: an unclassified synchronous rejection of a bracketed entry
# fails closed. The CT reply is one error string with zeroed leg ids, and
# ORDER_MATCH_SQL excludes Rejected rows, so:
#   - exclusive seat (no sibling on account+instrument, flat at send): keep the
#     Rejected outcome; any position that appears is this send's → #658 flatten;
#   - sibling present / pre-send state not flat or unknown: UNKNOWN outcome
#     (#1379) — recorded 'Unknown', pending fill reconciliation, quarantine
#     held, post-send watchers armed, paged; never an account-wide close.
# ---------------------------------------------------------------------------

from src.live.executor import StrategyExecutor, _sl_reject_exclusive_owner  # noqa: E402

_UNCLASSIFIED = "Protective stop rejected: invalid stop price"
_SHORT_POS = SimpleNamespace(instrument="SI DEC26", net_pos=-1, account="SimRalph-24")


_GATE_TS = datetime(2026, 10, 10, 14, 0, 0)


def _install_gate_stubs(ex):
    """Model the #2134 entry gate in memory: the pre-send claim latches
    orphan_quarantined_at and bumps the gate generation; the offloaded clear
    drops it. Lets tests observe whether the gate is held or released."""
    def _claim(strategy, instrument, qty):
        StrategyExecutor._bump_orphan_gate_generation(strategy)
        if getattr(strategy, "orphan_quarantined_at", None) is None:
            strategy.orphan_quarantined_at = _GATE_TS
        return True

    async def _clear(strategy, **kw):
        ctx = kw.get("ctx")
        if ctx is not None:
            ctx["clear_attempted"] = True
        strategy.orphan_quarantined_at = None
        return True

    ex._quarantine_unconfirmed_entry = MagicMock(side_effect=_claim)
    ex._clear_orphan_state_offloaded = AsyncMock(side_effect=_clear)


def _rejecting_executor(error, *, faithful=True, bar=_NO_OVERLAP_BAR, nt_fill=0.0, positions=None):
    ex = _make_executor(bar)
    ex.risk = _risk(faithful)
    ex._notify_rejection_alert = AsyncMock(return_value=None)
    ex._notify_naked_bracket = AsyncMock(return_value=None)
    ex._record_rejection_event = MagicMock(return_value=None)
    ex._clear_orphan_state = MagicMock(return_value=None)
    _install_gate_stubs(ex)
    ex._copy_entry_reject_watchers = set()
    ex._watch_async_copy_entry_reject = AsyncMock(return_value=None)
    ex._spawn_copy_follower_watchers = MagicMock(return_value=None)
    ex._execute_crosstrade = AsyncMock(
        return_value=SimpleNamespace(status="Rejected", error=error, order_id=0))
    ex._lookup_broker_fill_price_since_root = MagicMock(return_value=nt_fill)
    ex.ct_trader.get_positions = AsyncMock(return_value=list(positions or []))
    return ex


def _sibling(strategy_id=1106):
    return SimpleNamespace(id=strategy_id, broker_account_name="SimRalph-24",
                           instrument_id="SI.v.0", live_instrument_id=None)


@pytest.fixture
def fast_window(monkeypatch):
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.05)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_POLL_INTERVAL_S", 0.01)


async def _send_and_drain(ex, strat):
    await ex.execute_signal(strat, {"action": "Sell", "reason": "r", "_bar_time": "t"})
    await asyncio.gather(*list(ex._sl_reject_tasks), *list(ex._async_sl_reject_watchers))


def _assert_routed_to_pending_reconciliation(ex, strat):
    """No account-wide close; recorded as Unknown, pending + watchers, quarantine held, paged."""
    assert ex._sl_reject_emergency_flatten.await_count == 0
    ex._flatten_with_verify.assert_not_awaited()
    recorded = ex._record_order.call_args.args[2]
    assert recorded.status == "Unknown", "Rejected rows are invisible to ORDER_MATCH_SQL"
    assert _UNCLASSIFIED in recorded.error
    pending = [p for p in ex._pending_orders if p["strategy"] is strat]
    assert len(pending) == 1 and pending[0]["_send_outcome_unknown"] is True
    assert pending[0]["order_db_id"] == 777
    assert pending[0]["_unconfirmed_entry_quarantined"] is True
    ex._clear_orphan_state.assert_not_called()
    ex._fast_poll_after_send.assert_awaited()
    assert ex._watch_async_sl_reject.await_count == 1
    assert ex._notify_naked_bracket.await_count == 1
    assert ex._notify_naked_bracket.await_args.kwargs.get("force_safety_page") is True


@pytest.mark.parametrize(
    "pre_send_flat,cross_close_risk,expected",
    [(True, False, True), (True, True, False), (False, False, False), (None, False, False)],
)
def test_exclusive_owner_predicate(pre_send_flat, cross_close_risk, expected):
    assert _sl_reject_exclusive_owner(
        pre_send_flat=pre_send_flat, cross_close_risk=cross_close_risk) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("faithful", [True, False])
async def test_sol_r3_probe_exclusive_overlap_entry_with_broker_position_flattens(fast_window, faithful):
    """Sol r3 probe: faithful overlap entry, bracket (200,10), unclassified
    reject, broker net_pos=-1, no sibling, flat at send → #658 flatten fires."""
    ex = _rejecting_executor(_UNCLASSIFIED, faithful=faithful, bar=_OVERLAP_BAR if faithful else _NO_OVERLAP_BAR,
                             positions=[_SHORT_POS])
    strat = _make_strategy()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._execute_crosstrade.await_args.args[3:5] == (200, 10)
    assert ex._sl_reject_emergency_flatten.await_count == 1
    assert ex._sl_reject_emergency_flatten.await_args.args[2] == _UNCLASSIFIED
    assert ex._notify_naked_bracket.await_count == 0


@pytest.mark.asyncio
async def test_exclusive_native_fill_flattens_without_waiting_for_rest(fast_window):
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=5001.0)
    strat = _make_strategy()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 1
    ex.ct_trader.get_positions.assert_not_awaited()


@pytest.mark.asyncio
async def test_exclusive_positions_read_error_fails_toward_flatten(fast_window):
    ex = _rejecting_executor(_UNCLASSIFIED)
    ex.ct_trader.get_positions = AsyncMock(side_effect=RuntimeError("degraded"))
    strat = _make_strategy()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 1


@pytest.mark.asyncio
async def test_entry_rejected_control_exclusive_flat_broker_does_nothing(fast_window):
    """Control: the ENTRY was rejected (no fill, broker flat) → no close, no page,
    seat released exactly like any synchronous rejection."""
    ex = _rejecting_executor("Account is disabled")
    strat = _make_strategy()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 0
    assert ex._notify_naked_bracket.await_count == 0
    # Sol r5: released by the containment (gate-locked clear), never at the reject.
    ex._clear_orphan_state.assert_not_called()
    ex._clear_orphan_state_offloaded.assert_awaited_once()
    assert strat.orphan_quarantined_at is None
    assert ex._record_order.call_args.args[2].status == "Rejected"
    assert ex.ct_trader.get_positions.await_args.kwargs == {"raise_on_degraded": True}


@pytest.mark.asyncio
async def test_siblings_present_never_close_and_route_to_pending_reconciliation(fast_window):
    """Sol r2 shape: sibling seat 1106 shares SimRalph-24/SI and the account holds
    a short. No close('SimRalph-24','SI.v.0'); the send is tracked as UNKNOWN."""
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=5001.0, positions=[_SHORT_POS])
    strat = _make_strategy()
    ex.strategies = [strat, _sibling()]

    await _send_and_drain(ex, strat)

    _assert_routed_to_pending_reconciliation(ex, strat)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["position_open", "entry_pending", "unreadable"])
async def test_pre_send_state_not_flat_or_unknown_routes_to_pending_reconciliation(fast_window, state):
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=5001.0, positions=[_SHORT_POS])
    strat = _make_strategy()
    ex.strategies = [strat]
    if state == "position_open":
        strat.current_position = -1
    elif state == "entry_pending":
        ex._pending_orders.append({"strategy": strat, "order_db_id": 1})
    else:
        strat.current_position = "garbage"

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 0
    ex._flatten_with_verify.assert_not_awaited()
    assert ex._record_order.call_args.args[2].status == "Unknown"
    assert ex._notify_naked_bracket.await_count == 1


@pytest.mark.asyncio
async def test_sibling_appearing_during_window_pages_without_close(fast_window):
    ex = _rejecting_executor(_UNCLASSIFIED, positions=[_SHORT_POS])
    strat = _make_strategy()
    ex.strategies = [strat]
    sibling = _sibling()

    async def _positions(*a, **k):
        ex.strategies.append(sibling)
        return [_SHORT_POS]

    ex.ct_trader.get_positions = AsyncMock(side_effect=_positions)

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 0
    assert ex._notify_naked_bracket.await_count == 1


@pytest.mark.asyncio
async def test_known_stop_through_pattern_keeps_direct_658_path(fast_window):
    err = "Buy stop or buy stop limit orders can't be placed below the market."
    ex = _rejecting_executor(err)
    strat = _make_strategy()
    ex.strategies = [strat, _sibling()]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 1
    ex._lookup_broker_fill_price_since_root.assert_not_called()
    assert ex._record_order.call_args.args[2].status == "Rejected"


@pytest.mark.asyncio
async def test_unbracketed_send_reject_arms_no_sl_containment(fast_window):
    """A non-faithful overlap entry carries no stop leg, so its rejection cannot
    be a stop-leg rejection; #1854's own handling is unchanged."""
    ex = _rejecting_executor(_UNCLASSIFIED, faithful=False, bar=_OVERLAP_BAR, nt_fill=5001.0)
    strat = _make_strategy()

    await _send_and_drain(ex, strat)

    assert ex._execute_crosstrade.await_args.args[3:5] == (0, 0)
    assert ex._sl_reject_emergency_flatten.await_count == 0
    assert ex._record_order.call_args.args[2].status == "Rejected"


# ---------------------------------------------------------------------------
# Sol r4 HIGH: containment keys on the DISPATCHED instrument. An NQ seat
# translated to MNQ (fractional contract_size → micro) sends MNQ.v.0; the
# native lookup, CT position match, cross-close guard and #658 flatten target
# must all be MNQ, never the NQ base.
# ---------------------------------------------------------------------------

_MNQ_SHORT = SimpleNamespace(instrument="MNQ DEC26", net_pos=-1, account="SimRalph-24")
_NQ_SHORT = SimpleNamespace(instrument="NQ DEC26", net_pos=-1, account="SimRalph-24")


def _micro_seat():
    strat = _make_strategy()
    strat.instrument_id = "NQ.v.0"
    strat.live_instrument_id = "MNQ.v.0"
    return strat


@pytest.mark.asyncio
async def test_sol_r4_probe_micro_translated_seat_flattens_on_mnq_position(fast_window):
    ex = _rejecting_executor(_UNCLASSIFIED, positions=[_MNQ_SHORT])
    strat = _micro_seat()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._execute_crosstrade.await_args.args[5] == "MNQ.v.0", "dispatched instrument"
    assert ex._lookup_broker_fill_price_since_root.call_args.args[1] == "MNQ.v.0"
    assert ex._sl_reject_emergency_flatten.await_count == 1
    assert ex._sl_reject_emergency_flatten.await_args.args[1] == "MNQ.v.0", "#658 flatten target"


@pytest.mark.asyncio
async def test_micro_translated_seat_flattens_on_native_mnq_fill(fast_window):
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=21000.25)
    strat = _micro_seat()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._lookup_broker_fill_price_since_root.call_args.args[1] == "MNQ.v.0"
    assert ex._sl_reject_emergency_flatten.await_args.args[1] == "MNQ.v.0"


@pytest.mark.asyncio
async def test_micro_translated_seat_ignores_base_nq_position(fast_window):
    """An NQ position is not this MNQ send's entry: entry rejection, no close."""
    ex = _rejecting_executor(_UNCLASSIFIED, positions=[_NQ_SHORT])
    strat = _micro_seat()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 0


@pytest.mark.asyncio
async def test_micro_translated_seat_with_mnq_sibling_routes_to_pending(fast_window):
    """Shared variant: a sibling seat also trades MNQ on the account → the
    cross-close guard (on the dispatched MNQ) routes to pending reconciliation."""
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=21000.25, positions=[_MNQ_SHORT])
    strat = _micro_seat()
    sibling = SimpleNamespace(id=1106, broker_account_name="SimRalph-24",
                              instrument_id="NQ.v.0", live_instrument_id="MNQ.v.0")
    ex.strategies = [strat, sibling]

    await _send_and_drain(ex, strat)

    _assert_routed_to_pending_reconciliation(ex, strat)
    assert ex._notify_naked_bracket.await_args.args[1] == "MNQ.v.0"


@pytest.mark.asyncio
async def test_micro_translated_seat_with_only_base_nq_sibling_is_exclusive(fast_window):
    """A sibling on the NQ base is not a cross-close risk for the MNQ close."""
    ex = _rejecting_executor(_UNCLASSIFIED, positions=[_MNQ_SHORT])
    strat = _micro_seat()
    ex.strategies = [strat, _sibling_nq()]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 1


def _sibling_nq():
    return SimpleNamespace(id=1107, broker_account_name="SimRalph-24",
                           instrument_id="NQ.v.0", live_instrument_id=None)


# ---------------------------------------------------------------------------
# Sol r5 HIGH: the exclusive path holds the entry gate for the whole
# containment window and refuses any close once a newer dispatch exists, so a
# healthy follow-up entry is never closed by the old reject's containment.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sol_r5_probe_second_entry_blocked_and_forced_one_never_closed(monkeypatch):
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.5)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_POLL_INTERVAL_S", 0.01)
    ex = _rejecting_executor(_UNCLASSIFIED)
    ex._execute_crosstrade = AsyncMock(side_effect=[
        SimpleNamespace(status="Rejected", error=_UNCLASSIFIED, order_id=0),
        SimpleNamespace(status="Sent", error=None, order_id=0),
    ])
    # The healthy SECOND entry's fill: visible on the account only after it is sent.
    ex._lookup_broker_fill_price_since_root = MagicMock(
        side_effect=lambda *a, **k: 5001.0 if ex._execute_crosstrade.await_count >= 2 else 0.0)
    strat = _make_strategy()
    ex.strategies = [strat]

    await ex.execute_signal(strat, {"action": "Sell", "reason": "r1", "_bar_time": "t1"})
    # Blocked: the run loop's orphan-quarantine gate refuses entries while this is set.
    assert strat.orphan_quarantined_at is not None, "entry gate must be held during containment"
    assert ex._sl_reject_tasks, "containment still running"

    # Forced through anyway (bypassing the run-loop gate): a healthy bracketed entry.
    await ex.execute_signal(strat, {"action": "Sell", "reason": "r2", "_bar_time": "t2"})
    await asyncio.gather(*list(ex._sl_reject_tasks), *list(ex._async_sl_reject_watchers))

    assert ex._execute_crosstrade.await_count == 2
    assert ex._sl_reject_emergency_flatten.await_count == 0, "healthy second trade must not be closed"
    ex._flatten_with_verify.assert_not_awaited()
    assert ex._notify_naked_bracket.await_count == 1
    assert strat.orphan_quarantined_at is not None


@pytest.mark.asyncio
async def test_gate_held_through_window_then_released_on_entry_rejected(monkeypatch):
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.2)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_POLL_INTERVAL_S", 0.01)
    ex = _rejecting_executor("Account is disabled")
    strat = _make_strategy()
    ex.strategies = [strat]

    await ex.execute_signal(strat, {"action": "Sell", "reason": "r", "_bar_time": "t"})
    assert strat.orphan_quarantined_at is not None
    await asyncio.sleep(0.05)
    assert strat.orphan_quarantined_at is not None, "never released before containment concludes"
    await asyncio.gather(*list(ex._sl_reject_tasks))

    assert strat.orphan_quarantined_at is None
    ex._clear_orphan_state_offloaded.assert_awaited_once()
    assert ex._sl_reject_emergency_flatten.await_count == 0


@pytest.mark.asyncio
async def test_gate_stays_held_after_contained_fill(fast_window):
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=5001.0)
    strat = _make_strategy()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    assert ex._sl_reject_emergency_flatten.await_count == 1
    assert strat.orphan_quarantined_at is not None
    ex._clear_orphan_state_offloaded.assert_not_awaited()


@pytest.mark.asyncio
async def test_release_refused_after_gate_disturbance(fast_window):
    """A requarantine/generation bump during the window keeps the gate held."""
    ex = _rejecting_executor("Account is disabled")
    strat = _make_strategy()
    ex.strategies = [strat]

    async def _positions(*a, **k):
        StrategyExecutor._bump_orphan_gate_generation(strat)
        return []

    ex.ct_trader.get_positions = AsyncMock(side_effect=_positions)

    await _send_and_drain(ex, strat)

    ex._clear_orphan_state_offloaded.assert_not_awaited()
    assert strat.orphan_quarantined_at is not None


# ---------------------------------------------------------------------------
# Sol r6 HIGH: the containment HOLDS the entry gate, so its #658 flatten must
# TRANSFER that gate into the close intent (allow_unconfirmed_entry_quarantine)
# or the real close chokepoint refuses as "close intent already claimed" and
# sends nothing. Runs the REAL _sl_reject_emergency_flatten + _flatten_with_verify
# + _claim_ambiguous_close_intent, stubbed only at the DB / broker transport.
# ---------------------------------------------------------------------------

from tests.test_1854_sl_overlap_flatten import _ClaimDB  # noqa: E402


def _real_close_executor(monkeypatch, *, nt_fill=5001.0):
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=nt_fill)
    ex._sl_reject_emergency_flatten = StrategyExecutor._sl_reject_emergency_flatten.__get__(ex, type(ex))
    ex._flatten_with_verify = StrategyExecutor._flatten_with_verify.__get__(ex, type(ex))
    ex._flatten_booking_price = MagicMock(return_value=(5001.0, 5001.0))
    ex._close_position = MagicMock(return_value=True)
    ex._is_cme_exit_send_safe = MagicMock(return_value=True)
    ex._session_close_has_native_exit_evidence = AsyncMock(return_value=5001.0)
    ex._clear_verified_close_intent_if_no_open_ledger = MagicMock(return_value=False)
    ex._quarantine_failed_flatten = MagicMock()
    ex.ct_trader.flatten_position_with_status = AsyncMock(return_value=(True, False))
    ex.ct_trader.get_positions = AsyncMock(return_value=[])
    ex.ct_trader.get_orders = AsyncMock(return_value=[])
    claim_db = _ClaimDB(rowcount=1)
    monkeypatch.setattr(executor_mod, "get_db_bounded", lambda **_kw: claim_db)
    monkeypatch.setattr(executor_mod, "log_flatten_attempt", MagicMock())
    return ex, claim_db


@pytest.mark.asyncio
async def test_sol_r6_probe_held_gate_transfers_into_real_close(fast_window, monkeypatch):
    ex, claim_db = _real_close_executor(monkeypatch)
    strat = _make_strategy()
    ex.strategies = [strat]

    await _send_and_drain(ex, strat)

    # Exactly one account-wide close went out, under the transferred entry gate.
    ex.ct_trader.flatten_position_with_status.assert_awaited_once_with("SimRalph-24", "SI.v.0")
    assert len(claim_db.calls) == 1
    claim_sql, claim_params = claim_db.calls[0]
    assert "orphan_quarantined_at = :expected_quarantined_at" in claim_sql, "transfer CAS, not a fresh latch"
    assert claim_params["expected_quarantined_at"] == _GATE_TS
    assert strat._close_intent_claimed_at == _GATE_TS
    # The seat stays held (gate never dropped; recovery suppressed by the close intent).
    assert strat.orphan_quarantined_at == _GATE_TS
    assert strat.orphan_recovery_suppressed is True
    ex._clear_orphan_state_offloaded.assert_not_awaited()
    ex._quarantine_failed_flatten.assert_not_called()


@pytest.mark.asyncio
async def test_r5_newer_dispatch_guard_still_blocks_real_close(monkeypatch):
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.5)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_POLL_INTERVAL_S", 0.01)
    ex, claim_db = _real_close_executor(monkeypatch)
    ex._execute_crosstrade = AsyncMock(side_effect=[
        SimpleNamespace(status="Rejected", error=_UNCLASSIFIED, order_id=0),
        SimpleNamespace(status="Sent", error=None, order_id=0),
    ])
    ex._lookup_broker_fill_price_since_root = MagicMock(
        side_effect=lambda *a, **k: 5001.0 if ex._execute_crosstrade.await_count >= 2 else 0.0)
    strat = _make_strategy()
    ex.strategies = [strat]

    await ex.execute_signal(strat, {"action": "Sell", "reason": "r1", "_bar_time": "t1"})
    await ex.execute_signal(strat, {"action": "Sell", "reason": "r2", "_bar_time": "t2"})
    await asyncio.gather(*list(ex._sl_reject_tasks), *list(ex._async_sl_reject_watchers))

    ex.ct_trader.flatten_position_with_status.assert_not_awaited()
    assert claim_db.calls == []
    assert ex._notify_naked_bracket.await_count == 1


@pytest.mark.asyncio
async def test_unevaluable_exclusivity_fails_closed_to_pending_reconciliation(fast_window):
    """If the sibling guard cannot be evaluated, the seat is never treated as
    exclusive: no account-wide close, the send is tracked as UNKNOWN."""
    ex = _rejecting_executor(_UNCLASSIFIED, nt_fill=5001.0, positions=[_SHORT_POS])
    strat = _make_strategy()
    ex._flatten_cross_close_risk = MagicMock(side_effect=RuntimeError("seat registry unavailable"))

    await _send_and_drain(ex, strat)

    _assert_routed_to_pending_reconciliation(ex, strat)
