#!/usr/bin/env python3
"""Executor flatten-path hardening regression for #906 (follow-ups to #846/#841).

Two money-path gaps in the CrossTrade safety-flatten paths:

  P1 (MED) — `flatten_position` return ignored on the post-session flatten path.
     `_check_fills_crosstrade`'s post-session branch called
     `await self.ct_trader.flatten_position(...)` and then `resolved.append(pending)`
     REGARDLESS of the bool return. `flatten_position` returns False on a failed
     flatten, so a flatten that FAILED still resolved/discarded the pending order —
     the position could stay open outside RTH with the order silently dropped.
     #846 made the flatten DECISION fail-closed; this is the EXECUTION half.
     Fix: gate the resolve on verified broker outcome. On False/raise, retain
     the pending order and quarantine the seat for manual resolution.

  P2 (MED) — `closeposition`/`flatten_position` scoped by (account, instrument),
     not strategy. A broker `closeposition` closes the whole netted account+
     instrument position, so if ≥2 loaded seats share it an account-wide safety
     flatten would cross-close a sibling's live position. Diversification doctrine
     forbids that config, but nothing structurally guarded it. Fix: a
     `_flatten_cross_close_risk` guard on the post-session AND reconcile-orphan
     flatten sites — on a collision, PAGE + skip the ambiguous flatten (and keep the
     order pending on the post-session path) rather than cross-close a sibling.

Binds the real StrategyExecutor methods to a minimal harness (the pattern used by
test_846_positions_consumers_fail_closed.py) so the production code path is
exercised without IBKR / Tradovate / Postgres. Imports httpx via the crosstrade
client -> run on the real engine venv.

Run:  python3 -m pytest engine/tests/test_906_flatten_path_hardening.py
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from src.live import executor as ex_mod


# Pollution-immune stand-ins (graduated sibling-pollution gotcha): a sibling test
# (test_bar_export_alert) does sys.modules.setdefault("src.crosstrade.{trading,
# client}", MagicMock()) at import, so importing PositionInfo from those modules
# binds to MagicMock attributes under polluter-first collection. These local plain
# objects expose exactly the attrs the executor reads (.instrument / .avg_price /
# .net_pos), so the test is order-independent.
class _Pos:
    __slots__ = ("account_name", "instrument", "net_pos", "avg_price", "unrealized_pnl")

    def __init__(self, instrument="MES SEP26", net_pos=2, avg_price=100.0):
        self.account_name = "SimCT-Apex-1"
        self.instrument = instrument
        self.net_pos = net_pos
        self.avg_price = avg_price
        self.unrealized_pnl = 0.0


class _ScriptedCT:
    """CrossTrade trader stub. get_positions returns the scripted per-call outcome;
    flatten_position records its (account, instrument) and returns flatten_result
    (True on success mirrors the real bool contract), or raises if flatten_raises.
    """

    def __init__(self, outcomes, flatten_result=True, flatten_raises=False, repeat=False,
                 global_orders=None, account_orders=None):
        self.outcomes = list(outcomes)
        self.flatten_result = flatten_result
        self.flatten_raises = flatten_raises
        # repeat=True re-serves the last broker state once exhausted (multi-tick tests).
        self.repeat = repeat
        self._last_out = [] if not outcomes else outcomes[-1]
        self.flatten_calls: list[tuple[str, str]] = []
        self.global_orders = [] if global_orders is None else global_orders
        self.account_orders = [] if account_orders is None else account_orders
        self.order_reads: list[str | None] = []

    async def get_positions(self, account=None, raise_on_degraded=False):
        assert raise_on_degraded, "flatten verification must use a strict position read"
        if self.outcomes:
            self._last_out = self.outcomes.pop(0)
        return self._last_out

    async def flatten_position(self, account, instrument):
        self.flatten_calls.append((account, instrument))
        if self.flatten_raises:
            raise RuntimeError("flatten webhook failed (test)")
        if self.flatten_result:
            # A webhook ACK is not itself a fill. This fake only becomes flat on
            # the modeled successful broker fill, which the strict verify reads.
            self._last_out = []
        return self.flatten_result

    async def get_orders(self, account_name=None, *, raise_on_degraded=False):
        assert raise_on_degraded
        self.order_reads.append(account_name)
        return self.global_orders if account_name is None else self.account_orders


class _Session:
    def __init__(self, active):
        self._active = active

    def is_active(self):
        return self._active


class _Strategy:
    def __init__(self, *, strategy_id=56, account="SimCT-Apex-1",
                 instrument="MES.v.0", session=None, current_position=0):
        self.id = strategy_id
        self.current_position = current_position
        self.broker_account_name = account
        self.live_instrument_id = instrument
        self.instrument_id = instrument
        self.session = session
        self.follower_accounts = None
        self.orphan_quarantined_at = None
        self.orphan_recovery_suppressed = False


async def _noop_async(*_args, **_kwargs):
    return None


class _PendingHarness:
    """Surface for StrategyExecutor._check_fills_crosstrade pending-order loop.

    `strategies` defaults to a single-owner list (the pending's own seat), so the
    collision guard sees exactly one owner and does NOT fire — set it to ≥2 seats
    sharing account+instrument to exercise the cross-close guard. All seats carry
    current_position=0 so the post-loop exit-detection loop is a no-op.
    """

    def __init__(self, ct_trader, pending, strategies=None):
        self.ct_trader = ct_trader
        self.strategies = strategies if strategies is not None else [pending["strategy"]]
        self._pending_orders = [pending]
        self._flatten_pending = set()
        self._consecutive_failures = {}
        self._post_session_flatten_failures: dict[int, int] = {}
        self.discarded_ids: list = []
        self.cross_close_pages: list[tuple[int, str, str]] = []
        self.stuck_pages: list[tuple[int, str, int]] = []
        self.quarantines: list[tuple[int, str, bool]] = []
        self.unconfirmed_entry_quarantines: list[tuple[int, str, int]] = []
        self.deadline_pages: list[tuple[int, str, str]] = []
        self.verified_close_bookings: list[tuple[int, float, float | None]] = []
        self.close_ledger_success = True
        # Bind the REAL guard (it reads only self.strategies) so the production
        # collision logic is under test, not a reimplementation.
        self._flatten_cross_close_risk = ex_mod.StrategyExecutor._flatten_cross_close_risk.__get__(
            self, type(self)
        )
        # #2178: the post-session gate reads the forced-exit session seam.
        self._exit_session = ex_mod.StrategyExecutor._exit_session.__get__(self, type(self))
        # The post-session path uses the production strict send+verify chokepoint.
        self._flatten_with_verify = ex_mod.StrategyExecutor._flatten_with_verify.__get__(self, type(self))
        self._book_verified_flatten = ex_mod.StrategyExecutor._book_verified_flatten.__get__(
            self, type(self),
        )
        self._clear_verified_close_intent_if_no_open_ledger = (
            ex_mod.StrategyExecutor._clear_verified_close_intent_if_no_open_ledger.__get__(
                self, type(self),
            )
        )
        self._quarantine_failed_flatten = ex_mod.StrategyExecutor._quarantine_failed_flatten.__get__(
            self, type(self),
        )
        self._quarantine_unconfirmed_entry = self._record_unconfirmed_entry_quarantine
        self._is_cme_market_open = lambda **_kwargs: True
        # Workflow integration adds the stronger pre-close send-safety guard.
        # Keep this harness permissive so these tests isolate retry semantics.
        self._is_cme_exit_send_safe = lambda **_kwargs: True
        self._notify_flatten_deadline_missed = self._record_deadline_page
        self.broker = "crosstrade"
        async def _defer_closed(_strategy, _instrument, _source):
            return True, None
        self._defer_flat_confirmation_when_market_closed = _defer_closed

    def _flatten_booking_price(self, strategy, fallback):
        # Successful CrossTrade verification supplies this exact price in the
        # production executor; the harness records that the caller consumes it.
        return 100.0, 100.0

    def _close_position(self, strategy, exit_price, _exit_kind, *, verified_exit_fill_price=None):
        self.verified_close_bookings.append((strategy.id, exit_price, verified_exit_fill_price))
        if not self.close_ledger_success:
            return False
        strategy.current_position = 0
        return True

    async def _session_close_has_native_exit_evidence(self, strategy, base_symbol, attempt_started):
        return 100.0

    def _try_nt_execution_recovery(self, pending):
        return False

    def _try_nt_entry_only_recovery(self, pending):
        return False

    async def _release_native_rejected_entry(self, pending):
        # #2113: no durable native rejection in these fixtures.
        return False

    def _pending_entry_open_position_match(self, pending):
        # `_book_exact_entry` stands in for a successful exact source/native
        # booker, so only its deliberately attributed fixture can authorize the
        # newly required post-recovery open-row ownership check.
        strategy = pending.get("strategy")
        matched = bool(
            getattr(self, "entry_recovery_calls", 0)
            and strategy is not None
            and int(getattr(strategy, "current_position", 0) or 0) != 0
        )
        return {"matched": matched, "status": "matched" if matched else "unmatched"}

    def _mark_order_discarded(self, order_db_id):
        self.discarded_ids.append(order_db_id)

    def _record_unconfirmed_entry_quarantine(self, strategy, instrument, order_db_id):
        if strategy.orphan_quarantined_at is None:
            strategy.orphan_quarantined_at = datetime.utcnow()
        self.unconfirmed_entry_quarantines.append((strategy.id, instrument, order_db_id))
        return True

    async def _update_position_prices(self):
        return None

    async def _notify_flatten_cross_close_blocked(self, strategy, ct_instrument, source):
        # Record the page attempt; do not touch real settings/telegram in the test.
        self.cross_close_pages.append((strategy.id, ct_instrument, source))

    async def _record_deadline_page(self, strategy, ct_instrument, reason, **_kwargs):
        self.deadline_pages.append((strategy.id, ct_instrument, reason))

    async def _notify_post_session_flatten_stuck(self, strategy, ct_instrument, consecutive_failures):
        self.stuck_pages.append((strategy.id, ct_instrument, consecutive_failures))

    def _quarantine_orphan(self, strategy, ct_instrument, *, suppress_recovery=False):
        strategy.orphan_quarantined_at = datetime.utcnow()
        if suppress_recovery:
            strategy.orphan_recovery_suppressed = True
        self.quarantines.append((strategy.id, ct_instrument, suppress_recovery))

    def _claim_ambiguous_close_intent(
        self, strategy, instrument, *, allow_unconfirmed_entry_quarantine=False,
    ):
        if strategy.orphan_recovery_suppressed or (
            strategy.orphan_quarantined_at is not None
            and not allow_unconfirmed_entry_quarantine
        ):
            return False
        strategy.orphan_recovery_suppressed = True
        strategy._session_close_recovery_suppressed = True
        if strategy.orphan_quarantined_at is None:
            strategy.orphan_quarantined_at = datetime.utcnow()
        strategy._close_intent_claimed_at = strategy.orphan_quarantined_at
        return True


def _run_check(harness, monkeypatch):
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        ex_mod, "get_db_bounded", lambda **_kwargs: _ScriptedDB(rowcount=1),
    )
    check = ex_mod.StrategyExecutor._check_fills_crosstrade.__get__(harness, type(harness))
    asyncio.run(check())


def _pending(strategy, *, order_db_id=777, instrument="MES.v.0"):
    return {
        "strategy": strategy,
        "instrument": instrument,
        "order_db_id": order_db_id,
        "quantity": 1,
        "action": "buy",
        "placed_at": datetime.utcnow() - timedelta(seconds=1),
    }


def _book_exact_entry(harness, strategy):
    """Model successful exact native attribution before a post-session close."""
    harness.entry_recovery_calls = 0
    def recover(_pending):
        harness.entry_recovery_calls += 1
        strategy.current_position = 2
        return True
    harness._try_nt_entry_only_recovery = recover


# ---------------------------------------------------------------------------
# P1 — post-session flatten return value is now load-bearing
# ---------------------------------------------------------------------------


def test_post_session_verified_flatten_resolves_exactly_attributed_entry(monkeypatch):
    """Exact entry identity is booked before the verified flatten is resolved."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _book_exact_entry(harness, strategy)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [("SimCT-Apex-1", "MES.v.0")]
    assert pending not in harness._pending_orders
    assert harness.verified_close_bookings == [(56, 100.0, 100.0)]


def test_verified_close_with_failed_ledger_booking_stays_pending_without_resend(monkeypatch):
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=True, repeat=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _book_exact_entry(harness, strategy)
    harness.close_ledger_success = False

    _run_check(harness, monkeypatch)
    assert pending in harness._pending_orders
    assert pending["_verified_flatten_ledger_close_failed"] is True
    assert strategy.orphan_recovery_suppressed is True
    assert harness.verified_close_bookings == [(56, 100.0, 100.0)]
    assert len(ct.flatten_calls) == 1

    ct._last_out = []
    _run_check(harness, monkeypatch)
    assert pending in harness._pending_orders
    assert len(ct.flatten_calls) == 1


def test_post_session_flatten_false_keeps_pending(monkeypatch):
    """A false/unknown close result stays PENDING without a duplicate send."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=False, repeat=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _book_exact_entry(harness, strategy)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [("SimCT-Apex-1", "MES.v.0")], "one unknown close attempt is permitted"
    assert pending in harness._pending_orders, (
        "a FAILED flatten (False) must keep the order pending, not resolve/discard it"
    )
    assert harness.discarded_ids == [], "no discard on a failed flatten"
    assert harness.quarantines == [(56, "MES.v.0", True)]


def test_post_session_flatten_raises_keeps_pending(monkeypatch):
    """flatten_position raises → treated as failure → order stays pending."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_raises=True, repeat=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _book_exact_entry(harness, strategy)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [("SimCT-Apex-1", "MES.v.0")]
    assert pending in harness._pending_orders, (
        "a raising flatten must keep the order pending, not resolve/discard it"
    )


def test_post_session_unknown_flatten_sends_once_then_escalates(monkeypatch):
    """Unknown close outcome stays pending without a duplicate webhook."""
    n = ex_mod._POST_SESSION_FLATTEN_ALERT_AFTER
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=False, repeat=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _book_exact_entry(harness, strategy)

    # Run n-1 failing ticks: pending stays, no page yet.
    for _ in range(n - 1):
        _run_check(harness, monkeypatch)
        assert pending in harness._pending_orders
        assert harness.stuck_pages == [], "must not page before the threshold"

    # nth failing tick: threshold reached → page fires with the failure count.
    _run_check(harness, monkeypatch)
    assert harness.stuck_pages == [(56, "MES.v.0", n)], "page after N consecutive failures"
    assert pending in harness._pending_orders
    assert harness._post_session_flatten_failures.get(56) == n
    assert len(ct.flatten_calls) == 1, "later ticks must not resend an unknown closeposition"

    # A broker-flat read cannot erase the durable close suppression while the
    # strategy ledger remains open; only exact native close proof may do so.
    ct._last_out = []
    _run_check(harness, monkeypatch)
    assert pending in harness._pending_orders, "flatness alone cannot resolve the open ledger"
    assert harness.unconfirmed_entry_quarantines == []
    assert harness._post_session_flatten_failures.get(56) == n
    assert len(ct.flatten_calls) == 1
    assert harness.entry_recovery_calls == 1, "unknown-close retries must not replay durable entry booking"
    assert strategy.orphan_recovery_suppressed is True


def test_post_session_pre_send_veto_pages_without_quarantine_or_orphan_retry(monkeypatch):
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=True, repeat=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _book_exact_entry(harness, strategy)
    harness._is_cme_exit_send_safe = lambda **_kwargs: False

    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == []
    assert pending in harness._pending_orders
    assert harness.quarantines == []
    assert harness._post_session_flatten_failures == {}
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert harness.deadline_pages
    assert all("retryable" in page[2] or "unsafe" in page[2] or "window" in page[2]
               for page in harness.deadline_pages)


def test_post_session_restart_quarantine_blocks_second_close(monkeypatch):
    """A reloaded quarantine outlives the volatile per-tick send latch."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=False, repeat=True)
    pending = _pending(strategy)
    first = _PendingHarness(ct, pending)
    _book_exact_entry(first, strategy)
    _run_check(first, monkeypatch)
    assert len(ct.flatten_calls) == 1
    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is True

    restarted = _PendingHarness(ct, pending)
    _run_check(restarted, monkeypatch)
    assert len(ct.flatten_calls) == 1
    assert pending in restarted._pending_orders


def test_post_session_no_position_without_entry_identity_stays_quarantined(monkeypatch):
    """A clean CT-flat snapshot cannot resolve the accepted webhook identity."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[]])  # valid-empty → post_session_ct_pos False
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [], "no position → no flatten"
    assert pending in harness._pending_orders
    assert harness.unconfirmed_entry_quarantines == [(56, "MES.v.0", 777)]
    assert strategy.orphan_quarantined_at is not None


def test_late_post_session_exposure_can_be_safely_flattened_after_entry_quarantine(monkeypatch):
    """Entry quarantine transfers only after exact native entry booking."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[], [_Pos()]], flatten_result=True, repeat=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)

    # The initial clean-flat snapshot cannot prove whether the accepted entry
    # exists. It stays pending under entry-attribution quarantine.
    _run_check(harness, monkeypatch)
    assert ct.flatten_calls == []
    assert pending in harness._pending_orders
    assert pending["_unconfirmed_entry_quarantined"] is True
    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is False

    # If exposure appears later, the attribution quarantine can transfer into
    # a close-intent latch only after the native source-order proof books qty.
    _book_exact_entry(harness, strategy)
    _run_check(harness, monkeypatch)
    assert ct.flatten_calls == [("SimCT-Apex-1", "MES.v.0")]
    assert pending not in harness._pending_orders
    assert harness.verified_close_bookings == [(56, 100.0, 100.0)]


def test_post_session_visible_exposure_without_exact_entry_never_sends_close(monkeypatch):
    """Broker exposure with ledger qty zero cannot create an unprovable close."""
    strategy = _Strategy(session=_Session(active=False), current_position=0)
    ct = _ScriptedCT([[_Pos()]], flatten_result=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending)

    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == []
    assert strategy.current_position == 0
    assert pending in harness._pending_orders
    assert harness.unconfirmed_entry_quarantines == [(56, "MES.v.0", 777)]
    assert harness.deadline_pages
    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is False



def test_close_intent_can_atomically_transfer_entry_quarantine(monkeypatch):
    strategy = _Strategy(current_position=0)
    strategy.orphan_quarantined_at = datetime.utcnow()
    db = _ScriptedDB(rowcount=1)
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: db)
    executor = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)

    assert executor._claim_ambiguous_close_intent(
        strategy, "MES.v.0", allow_unconfirmed_entry_quarantine=True,
    ) is True
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._close_intent_claimed_at == strategy.orphan_quarantined_at
    assert db.params["id"] == strategy.id
    assert db.params["expected_quarantined_at"] == strategy.orphan_quarantined_at
    assert db.params["expected_position"] == 0
    assert "orphan_quarantined_at = :expected_quarantined_at" in db.sql
    assert "orphan_recovery_suppressed = FALSE" in db.sql


class _ScriptedDB:
    def __init__(self, rowcount):
        self.rowcount = rowcount
        self.sql = ""
        self.params = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, statement, params):
        self.sql = str(statement)
        self.params = params
        return type("Result", (), {"rowcount": self.rowcount})()


def test_verified_zero_ledger_close_releases_only_matching_claim(monkeypatch):
    strategy = _Strategy(current_position=0)
    claim = datetime.utcnow()
    strategy.orphan_quarantined_at = claim
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim
    strategy._close_intent_verified_claimed_at = claim
    strategy._session_close_verified_exit_price = 104.25
    db = _ScriptedDB(rowcount=1)
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: db)
    executor = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)

    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is True
    assert db.params == {"id": strategy.id, "claimed_at": claim}
    assert "orphan_quarantined_at = :claimed_at" in db.sql
    assert "orphan_recovery_suppressed = TRUE" in db.sql
    assert "ls.current_position = 0" in db.sql
    assert "NOT EXISTS" in db.sql and "lp.closed_at IS NULL" in db.sql
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert not hasattr(strategy, "_session_close_recovery_suppressed")
    assert not hasattr(strategy, "_close_intent_claimed_at")
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None


def test_verified_zero_ledger_close_cas_miss_consumes_proof_and_keeps_latch(monkeypatch):
    strategy = _Strategy(current_position=0)
    claim = datetime.utcnow()
    strategy.orphan_quarantined_at = claim
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim
    strategy._close_intent_verified_claimed_at = claim
    strategy._session_close_verified_exit_price = 104.25
    db = _ScriptedDB(rowcount=0)
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: db)
    executor = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)

    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is False
    assert strategy.orphan_quarantined_at == claim
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None
    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is False
    assert db.params == {"id": strategy.id, "claimed_at": claim}


# ---------------------------------------------------------------------------
# P2 — cross-close collision guard
# ---------------------------------------------------------------------------


def test_post_session_collision_skips_flatten_and_keeps_pending(monkeypatch):
    """≥2 seats share account+instrument → account-wide flatten would cross-close a
    sibling → skip the flatten, PAGE, and keep the order pending. #906 P2 fix."""
    strategy = _Strategy(strategy_id=56, session=_Session(active=False))
    sibling = _Strategy(strategy_id=99, session=_Session(active=True))  # shares acct+inst
    ct = _ScriptedCT([[_Pos()]], flatten_result=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending, strategies=[strategy, sibling])
    _book_exact_entry(harness, strategy)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [], (
        "a shared-account flatten must be REFUSED (would cross-close the sibling)"
    )
    assert harness.cross_close_pages == [(56, "MES.v.0", "post_session")], "must page"
    assert pending in harness._pending_orders, "blocked flatten keeps the order pending, not resolved"


def test_single_owner_does_not_trip_collision_guard(monkeypatch):
    """Exactly one seat owns account+instrument → guard does NOT fire → flatten
    proceeds normally (no false positive)."""
    strategy = _Strategy(session=_Session(active=False))
    ct = _ScriptedCT([[_Pos()]], flatten_result=True)
    pending = _pending(strategy)
    harness = _PendingHarness(ct, pending, strategies=[strategy])
    _book_exact_entry(harness, strategy)
    _run_check(harness, monkeypatch)

    assert ct.flatten_calls == [("SimCT-Apex-1", "MES.v.0")], "single owner flattens normally"
    assert harness.cross_close_pages == [], "no page for a single-owner flatten"
    assert pending not in harness._pending_orders


# ---------------------------------------------------------------------------
# P2 — _flatten_cross_close_risk unit behaviour (normalisation mirrors #708)
# ---------------------------------------------------------------------------


class _RiskProbe:
    def __init__(self, strategies):
        self.strategies = strategies
        self._flatten_cross_close_risk = ex_mod.StrategyExecutor._flatten_cross_close_risk.__get__(
            self, type(self)
        )
        # #2178: the post-session gate reads the forced-exit session seam.
        self._exit_session = ex_mod.StrategyExecutor._exit_session.__get__(self, type(self))


def test_flatten_cross_close_risk_normalisation():
    # Strategies carry .v.0-form live_instrument_id (never month-form); normalisation
    # mirrors #708 exactly: strip .v.0/spaces, first token, lower-cased account.
    a = _Strategy(strategy_id=1, account="SimCT-Apex-1", instrument="MES.v.0")
    b = _Strategy(strategy_id=2, account="simct-apex-1", instrument="MES.v.0")   # case-diff account
    c = _Strategy(strategy_id=3, account="SimCT-Apex-1", instrument="MNQ.v.0")   # different base
    d = _Strategy(strategy_id=4, account="SimCT-Apex-2", instrument="MES.v.0")   # different account

    # a alone → no collision
    assert _RiskProbe([a])._flatten_cross_close_risk("SimCT-Apex-1", "MES.v.0") is False
    # a + b (same acct case-insensitively, same base) → collision
    assert _RiskProbe([a, b])._flatten_cross_close_risk("SimCT-Apex-1", "MES.v.0") is True
    # query normalisation is symmetric — a mixed-case/spaced query still trips it
    assert _RiskProbe([a, b])._flatten_cross_close_risk("simct-apex-1", " MES.v.0 ") is True
    # a + c (different base) → no collision on MES
    assert _RiskProbe([a, c])._flatten_cross_close_risk("SimCT-Apex-1", "MES.v.0") is False
    # a + d (different account) → no collision
    assert _RiskProbe([a, d])._flatten_cross_close_risk("SimCT-Apex-1", "MES.v.0") is False
    # empty / missing inputs → safe False (never guard on garbage)
    assert _RiskProbe([a, b])._flatten_cross_close_risk("", "MES.v.0") is False
    assert _RiskProbe([a, b])._flatten_cross_close_risk("SimCT-Apex-1", "") is False


def test_unsafe_flatten_refusal_does_not_claim_or_quarantine(monkeypatch):
    strategy = _Strategy(current_position=1)
    ct = _ScriptedCT([])
    harness = _PendingHarness(ct, _pending(strategy))
    safe = {"value": False}
    harness._is_cme_exit_send_safe = lambda **_kwargs: safe["value"]
    harness._notify_flatten_deadline_missed = _noop_async
    quarantine_calls = []
    harness._quarantine_orphan = lambda *args, **kwargs: quarantine_calls.append((args, kwargs))

    result = asyncio.run(ex_mod.StrategyExecutor._flatten_with_verify.__get__(
        harness, type(harness),
    )(strategy, "MES.v.0"))
    assert result is False
    assert strategy._last_flatten_refused_before_send is True
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert ct.flatten_calls == []
    # The subsequent caller's generic failure handling must remain harmless.
    assert harness._quarantine_failed_flatten(
        strategy, "MES.v.0", suppress_recovery=True,
    ) is False
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert strategy._last_flatten_refused_before_send is False
    assert quarantine_calls == []

    # A later safe tick remains eligible and performs one verified send.
    safe["value"] = True
    result = asyncio.run(ex_mod.StrategyExecutor._flatten_with_verify.__get__(
        harness, type(harness),
    )(strategy, "MES.v.0"))
    assert result is True
    assert strategy._last_flatten_refused_before_send is False
    assert strategy._session_close_verified_exit_price == 100.0
    assert ct.flatten_calls == [("SimCT-Apex-1", "MES.v.0")]


def test_flatten_verification_exception_does_not_log_response_body(monkeypatch, caplog):
    """CT API exceptions can embed response text; retry logs must stay secret-safe."""
    import logging

    secret = "Bearer fake-response-secret-do-not-log"

    class _LeakyCT(_ScriptedCT):
        async def get_positions(self, account=None, raise_on_degraded=False):
            raise RuntimeError(f"upstream response echoed {secret}")

    strategy = _Strategy(current_position=1)
    ct = _LeakyCT([])
    harness = _PendingHarness(ct, _pending(strategy))
    harness._claim_ambiguous_close_intent = lambda *_args: True
    forensic = []
    monkeypatch.setattr(ex_mod, "log_flatten_attempt", lambda **kw: forensic.append(kw))
    caplog.set_level(logging.WARNING, logger="src.live.executor")

    result = asyncio.run(ex_mod.StrategyExecutor._flatten_with_verify.__get__(
        harness, type(harness),
    )(strategy, "MES.v.0", sleep_s=0))

    assert result is False
    assert secret not in caplog.text
    assert forensic and forensic[0]["verify_error"] == "RuntimeError"
    assert secret not in str(forensic)


def test_flatten_requires_both_global_and_exact_account_orders_to_be_empty(monkeypatch):
    """A global omission cannot hide an active order on the exact account route."""
    strategy = _Strategy(current_position=1)
    ct = _ScriptedCT(
        [], global_orders=[],
        account_orders=[{
            "account": "SimCT-Apex-1", "instrument": "MES SEP26",
            "orderId": "working-bracket-1", "remainingQuantity": 1,
        }],
    )
    harness = _PendingHarness(ct, _pending(strategy))

    result = asyncio.run(ex_mod.StrategyExecutor._flatten_with_verify.__get__(
        harness, type(harness),
    )(strategy, "MES.v.0", retries=1, sleep_s=0))

    assert result is False
    assert ct.order_reads == [None, "SimCT-Apex-1"]
    assert strategy._session_close_verified_exit_price is None


def test_cross_trade_flatten_booking_uses_verified_native_price():
    strategy = _Strategy()
    strategy._session_close_verified_exit_price = 101.75
    harness = type("PriceProbe", (), {"broker": "crosstrade"})()
    price_fn = ex_mod.StrategyExecutor._flatten_booking_price.__get__(harness, type(harness))
    assert price_fn(strategy, 99.0) == (101.75, 101.75)


def test_flatten_booking_price_keeps_tradovate_bar_fallback():
    strategy = _Strategy()
    harness = type("PriceProbe", (), {"broker": "tradovate"})()
    price_fn = ex_mod.StrategyExecutor._flatten_booking_price.__get__(harness, type(harness))
    assert price_fn(strategy, 99.0) == (99.0, None)


def test_pre_send_refusal_marker_is_consumed_and_cannot_skip_later_quarantine():
    strategy = _Strategy()
    strategy._last_flatten_refused_before_send = True
    harness = type("QuarantineProbe", (), {"broker": "crosstrade"})()
    later_quarantine = []
    harness._quarantine_orphan = lambda *args, **kwargs: later_quarantine.append((args, kwargs))
    quarantine_fn = ex_mod.StrategyExecutor._quarantine_failed_flatten.__get__(
        harness, type(harness),
    )

    assert quarantine_fn(strategy, "MES.v.0", suppress_recovery=True) is False
    assert strategy._last_flatten_refused_before_send is False
    assert later_quarantine == []
    # A later, independent orphan finding must still persist quarantine.
    harness._quarantine_orphan(strategy, "MES.v.0", suppress_recovery=True)
    assert len(later_quarantine) == 1


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
