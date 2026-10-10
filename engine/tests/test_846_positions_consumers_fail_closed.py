#!/usr/bin/env python3
"""Executor-level regression for #846: the remaining `[]`-means-flat CrossTrade
/positions consumers in `_check_fills_crosstrade`'s pending-order loop must fail
CLOSED on a silently-degraded read (post-#832 residuals).

Two pending-order consumers used to fail OPEN on a degraded /positions body
(204 / empty / {success:false} normalized to [] by client.get_positions):

  1. Post-session pending-order gate: a degraded read → post_session_ct_pos=False
     → the pending order was DISCARDED without flattening. A position that opened
     at the session boundary during the degraded read was left un-flattened
     outside RTH, and (no DB position) invisible to the db_pos!=0 reconcile path.
     Fix: raise_on_degraded=True, and the except now treats "cannot confirm flat"
     as "position may exist" → FLATTEN (fail-closed).
  2. Entry-fill >60s recheck: a degraded read → [] → no late_pos → the order was
     discarded as a never-executed phantom, which could drop a genuinely-filled
     order. Fix: raise_on_degraded=True → a degraded read RAISES → the except
     leaves the order pending another tick (defer, fail-safe); the 300s reconcile
     orphan-flatten branch backstops a real untracked fill.

Site 2 from the issue (orphan-recovery broker precheck) was already hardened by
#841 (raise_on_degraded=True present) — no change here.

These bind the real StrategyExecutor._check_fills_crosstrade to a minimal harness
(the pattern used by test_832_degraded_positions_fail_closed.py) so the production
code path is exercised without IBKR / Tradovate / Postgres. Imports httpx via the
crosstrade client -> run on the real engine venv.

Run:  python3 -m pytest engine/tests/test_846_positions_consumers_fail_closed.py
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from src.live import executor as ex_mod

_DEGRADED = "DEGRADED"


# Pollution-immune stand-ins (graduated sibling-pollution gotcha): a sibling test
# (test_bar_export_alert) does sys.modules.setdefault("src.crosstrade.{trading,
# client}", MagicMock()) at import, so importing PositionInfo / CrossTradeAPIError
# from those modules binds to MagicMock attributes under polluter-first collection —
# a MagicMock's .avg_price then breaks the numeric `> 0` check. These local plain
# objects expose exactly the attrs the executor pending loop reads (.instrument /
# .avg_price / .net_pos) and a real Exception, so the test is order-independent.
class _DegradedError(Exception):
    """Local stand-in for CrossTradeAPIError (executor catches `Exception`)."""


class _Pos:
    __slots__ = ("account_name", "instrument", "net_pos", "avg_price", "unrealized_pnl")

    def __init__(self, account_name, instrument, net_pos, avg_price, unrealized_pnl):
        self.account_name = account_name
        self.instrument = instrument
        self.net_pos = net_pos
        self.avg_price = avg_price
        self.unrealized_pnl = unrealized_pnl


class _ScriptedCT:
    """CrossTrade trader stub honoring the real raise_on_degraded contract.

    outcomes is a per-call script: a list[PositionInfo] is returned as-is; the
    sentinel _DEGRADED reproduces a malformed body — it RAISES CrossTradeAPIError
    when the caller passed raise_on_degraded=True (money-path callers), else
    normalizes to [] (legacy default).
    """

    def __init__(self, outcomes, flatten_result=True):
        self.outcomes = list(outcomes)
        self.calls: list[bool] = []
        self.flatten_calls: list[tuple[str, str]] = []
        # Real CrossTradeTrader.flatten_position returns True on success / False on
        # failure (#906). Default True mirrors the success path the executor's
        # bool-gated post-session resolve now depends on.
        self.flatten_result = flatten_result

    async def get_positions(self, account=None, raise_on_degraded=False):
        self.calls.append(raise_on_degraded)
        out = self.outcomes.pop(0) if self.outcomes else []
        if out == _DEGRADED:
            if raise_on_degraded:
                raise _DegradedError("malformed /positions response (test)")
            return []
        return out

    async def flatten_position(self, account, instrument):
        self.flatten_calls.append((account, instrument))
        return self.flatten_result


def _pos(account="SimCT-Apex-1", instrument="MES SEP26", net_pos=2):
    return _Pos(
        account_name=account, instrument=instrument, net_pos=net_pos,
        avg_price=100.0, unrealized_pnl=0.0,
    )


class _Session:
    def __init__(self, active):
        self._active = active

    def is_active(self):
        return self._active


class _Strategy:
    def __init__(self, *, strategy_id=56, account="SimCT-Apex-1",
                 instrument="MES.v.0", session=None):
        self.id = strategy_id
        self.current_position = 0
        self.broker_account_name = account
        self.live_instrument_id = instrument
        self.instrument_id = instrument
        self.session = session
        self.follower_accounts = None
        self.orphan_quarantined_at = None


class _PendingHarness:
    """Surface for StrategyExecutor._check_fills_crosstrade pending-order loop.

    strategies is EMPTY so the exit-detection loop after the pending loop is a
    no-op — this harness exercises ONLY the pending-order consumers (#846).
    """

    def __init__(self, ct_trader, pending):
        self.ct_trader = ct_trader
        self.strategies = []
        self._pending_orders = [pending]
        self._flatten_pending = set()
        self._consecutive_failures = {}
        self._post_session_flatten_failures: dict[int, int] = {}
        self.discarded_ids: list = []
        self.quarantined_ids: list = []
        self.deadline_pages: list = []
        # recovery hooks — return False so a genuinely-flat late recheck
        # falls through to the real discard (exercised by the positive test).
        self._entry_only_calls = 0
        # #906: post-session flatten now consults _flatten_cross_close_risk. With
        # strategies=[] the guard sees zero owners → False → flatten proceeds, so the
        # #846 fail-closed assertions are unchanged. Bind the REAL guard so it runs.
        self._flatten_cross_close_risk = ex_mod.StrategyExecutor._flatten_cross_close_risk.__get__(
            self, type(self)
        )
        # #2178: the post-session gate reads the forced-exit session seam.
        self._exit_session = ex_mod.StrategyExecutor._exit_session.__get__(self, type(self))

    def _try_nt_execution_recovery(self, pending):
        return False

    def _try_nt_entry_only_recovery(self, pending):
        self._entry_only_calls += 1
        return False

    async def _release_native_rejected_entry(self, pending):
        # #2113: no durable native rejection in these fixtures.
        return False

    def _mark_order_discarded(self, order_db_id):
        self.discarded_ids.append(order_db_id)

    async def _flatten_with_verify(self, strategy, instrument, *args, **kwargs):
        # This test pins the #846 degraded-read decision. Model a verified
        # flatten at the executor seam without exercising native exit proofs.
        return await self.ct_trader.flatten_position(
            strategy.broker_account_name, instrument,
        )

    def _quarantine_unconfirmed_entry(self, strategy, instrument, order_db_id):
        self.quarantined_ids.append(order_db_id)
        strategy.orphan_quarantined_at = datetime.utcnow()
        return True

    async def _update_position_prices(self):
        return None

    async def _notify_flatten_deadline_missed(self, strategy, instrument, reason, **_kwargs):
        self.deadline_pages.append((strategy.id, instrument, reason))


def _bind(method, harness):
    return method.__get__(harness, type(harness))


def _pending(strategy, *, placed_seconds_ago=1, order_db_id=777, instrument="MES.v.0"):
    return {
        "strategy": strategy,
        "instrument": instrument,
        "order_db_id": order_db_id,
        "quantity": 1,
        "action": "Buy",
        "placed_at": datetime.utcnow() - timedelta(seconds=placed_seconds_ago),
    }


def _run_check(harness, monkeypatch):
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    check = _bind(ex_mod.StrategyExecutor._check_fills_crosstrade, harness)
    asyncio.run(check())


# ---------------------------------------------------------------------------
# Site 1 — post-session pending-order gate: no close without exact entry booking
# ---------------------------------------------------------------------------


def test_post_session_degraded_read_keeps_unbooked_entry_pending(monkeypatch):
    """Degraded broker data cannot authorize a close with no signed entry qty."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([_DEGRADED])
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [], "unbooked quantity cannot be flattened"
    assert ct.calls == [True], "post-session read must be strict (raise_on_degraded)"
    assert pending in harness._pending_orders
    assert harness.quarantined_ids == [777]
    assert pending["_unconfirmed_entry_quarantined"] is True
    assert harness.deadline_pages


def test_post_session_real_position_waits_for_exact_entry_booking(monkeypatch):
    """An account-wide position alone cannot authorize an unknown-size close."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_pos()]])
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == []
    assert pending in harness._pending_orders
    assert harness.quarantined_ids == [777]
    assert pending["_unconfirmed_entry_quarantined"] is True
    assert harness.deadline_pages


def test_post_session_genuine_flat_without_native_identity_stays_quarantined(monkeypatch):
    """A clean CT-flat read must not discard an accepted, unattributed order."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[]])  # valid empty body → confirmed flat
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [], "a genuinely-flat post-session account must not be flattened"
    assert ct.calls == [True]
    assert pending in harness._pending_orders
    assert harness.quarantined_ids == [777]
    assert pending["_unconfirmed_entry_quarantined"] is True


# ---------------------------------------------------------------------------
# Site 3 — entry-fill >60s recheck (LOW): degraded must DEFER (leave pending)
# ---------------------------------------------------------------------------


def test_entry_recheck_degraded_leaves_pending(monkeypatch):
    """>60s elapsed, first read empty, recheck DEGRADED → leave the order pending
    (defer), NOT discard it as a phantom. This is the #846 site-3 fix."""
    strategy = _Strategy(session=None)
    # 1st read (regular fill check, non-strict) → [] (no position yet)
    # 2nd read (the >60s recheck, strict) → degraded → raises → continue
    ct = _ScriptedCT([[], _DEGRADED])
    pending = _pending(strategy, placed_seconds_ago=120)
    harness = _PendingHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert pending in harness._pending_orders, (
        "a degraded recheck must leave the order pending (defer), not discard it"
    )
    assert harness.discarded_ids == [], "no phantom discard on a degraded recheck"
    assert harness._entry_only_calls == 0, "recovery/discard path must not be reached"
    assert ct.calls == [False, True], "regular read non-strict; the >60s recheck strict"


def test_entry_recheck_genuine_flat_quarantines_unresolved_webhook(monkeypatch):
    """>60s elapsed with no recoverable fill must quarantine, not declare finality.

    Valid-but-eventually-consistent REST snapshots cannot prove the accepted webhook
    will never fill. The pending record remains the entry gate until an operator
    confirms terminal broker state or a late fill is reconciled.
    """
    strategy = _Strategy(session=None)
    ct = _ScriptedCT([[], []])
    pending = _pending(strategy, placed_seconds_ago=120, order_db_id=999)
    harness = _PendingHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert harness.discarded_ids == []
    assert harness.quarantined_ids == [999]
    assert pending in harness._pending_orders
    assert pending["_unconfirmed_entry_quarantined"] is True
    assert ct.calls == [False, True]


def test_entry_recheck_late_position_without_native_identity_stays_pending(monkeypatch):
    """A late CT position without exact NT order identity remains pending.

    CT account/instrument aggregates cannot establish which submitted trip owns
    the fill. The pending pre-send quarantine remains the entry gate until the
    reconciler provides complete native evidence.
    """
    strategy = _Strategy(session=None)
    ct = _ScriptedCT([[], [_pos()]])  # recheck confirms a real open position

    booked = []

    class _BookHarness(_PendingHarness):
        def _resolve_entry_fill_price(
            self, strategy, price, instrument, account, action, placed_at,
            order_db_id=None, expected_quantity=None,
        ):
            return (0.0, "native_identity_unresolved")

        def _lookup_broker_fill_time(self, *a, **k):
            return None

        def _update_order_fill(self, *a, **k):
            return None

        def _record_fill(self, *a, **k):
            return None

        def _create_position(self, strategy, pending, book_price, fill_timestamp=None):
            booked.append((strategy.id, book_price))

        async def _try_save_bracket_order_ids(self, *a, **k):
            return None

    pending = _pending(strategy, placed_seconds_ago=120)
    harness = _BookHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert booked == [], "CT data alone must never book an unattributed entry"
    assert harness.discarded_ids == []
    assert pending in harness._pending_orders
    assert ct.calls == [False, True]


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
