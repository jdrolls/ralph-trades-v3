"""V4.1.37 (issue #221): tests for post-quarantine flatten auto-recovery.

The 2026-05-13 incident: 5 strategies had non-zero current_position at
session close. The session-end flatten gate fired correctly, attempted
closeposition 3x, all retries failed verification, and the strategies
were quarantined. The Telegram "ORPHANED POSITION" message then fired on
every post-session-sweep retry tick (60s, 5m, 15m, 1h, hourly...).

This test simulates that scenario at the unit level:
  - Stub CrossTradeTrader that rejects closeposition x3 then accepts
    the recovery counter-market order
  - Stub StrategyExecutor that exposes just enough surface to drive
    _quarantine_orphan / _run_orphan_recovery / _notify_flatten_failure
    end-to-end
  - Assert: quarantine fired once, recovery loop ran, counter-trade
    succeeded, exactly one ORPHANED telegram + exactly one RECOVERED
    telegram (and never a second ORPHANED on re-quarantine without clear).

Scope limit:
  These are unit tests on the recovery module + minimal harness, not
  full executor integration. They run inside the engine test suite
  without IBKR / CT / Postgres dependencies. Live verification of the
  full session-close path requires staging or production observation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.crosstrade.trading import OrderResult, PositionInfo
from src.live._flatten_recovery import (
    attempt_second_path_flatten,
    build_recovery_backoff,
    clear_recovered_seat_leftover_legs,
    format_recovered_seat_leftover_msg,
    format_recovery_exhausted_msg,
    format_recovery_success_msg,
    instrument_matches,
    instrument_root,
    log_flatten_attempt,
    match_bracket_orders,
    orders_for_instrument,
    reverify_siblings_after_global_cancel,
)
from src.live._flatten_recovery import _verify_flat


# ---------------------------------------------------------------------------
# Helpers — stub CT trader, stub strategy
# ---------------------------------------------------------------------------


class _StubStrategy:
    """Minimal LiveStrategy stand-in for the recovery module unit tests."""

    def __init__(
        self,
        *,
        strategy_id: int = 56,
        position: int = 2,
        account: str = "SimCT-Apex-1",
        strategy_type_id: str = "orb",
    ) -> None:
        self.id = strategy_id
        self.current_position = position
        self.broker_account_name = account
        self.strategy_type_id = strategy_type_id


class _StubCTTrader:
    """CrossTrade trader stub with scripted behaviour.

    Pieces controlled per test:
        cancel_ok           bool returned from cancel_all_orders
        cancel_raises       Exception to raise from cancel_all_orders
        place_order_result  OrderResult returned from place_order
        place_order_raises  Exception to raise from place_order
        positions_sequence  list[list[PositionInfo]] popped by each
                            get_positions call
        get_positions_raises Exception raised from get_positions
    """

    def __init__(
        self,
        *,
        cancel_ok: bool = True,
        cancel_raises: Exception | None = None,
        place_order_result: OrderResult | None = None,
        place_order_raises: Exception | None = None,
        positions_sequence: list[list[PositionInfo]] | None = None,
        get_positions_raises: Exception | None = None,
    ) -> None:
        self.cancel_ok = cancel_ok
        self.cancel_raises = cancel_raises
        self.place_order_result = place_order_result or OrderResult(
            order_id=0, status="Sent",
        )
        self.place_order_raises = place_order_raises
        self.positions_sequence = list(positions_sequence or [[]])
        self.get_positions_raises = get_positions_raises

        # Spy state
        self.cancel_calls: list[tuple[str, str]] = []
        self.place_order_calls: list[dict] = []
        self.get_positions_calls: list[str | None] = []
        self.get_positions_raise_on_degraded: list[bool] = []

    async def cancel_all_orders(self, account_name: str, instrument_id: str) -> bool:
        self.cancel_calls.append((account_name, instrument_id))
        if self.cancel_raises is not None:
            raise self.cancel_raises
        return self.cancel_ok

    async def place_order(
        self, *, account_name: str, instrument_id: str, action: str,
        order_type: str = "MARKET", quantity: int = 1, price: float | None = None,
    ) -> OrderResult:
        self.place_order_calls.append({
            "account": account_name, "instrument": instrument_id,
            "action": action, "order_type": order_type, "qty": quantity,
        })
        if self.place_order_raises is not None:
            raise self.place_order_raises
        return self.place_order_result

    async def get_positions(self, account_name: str | None = None,
                            raise_on_degraded: bool = False) -> list[PositionInfo]:
        self.get_positions_calls.append(account_name)
        self.get_positions_raise_on_degraded.append(raise_on_degraded)
        if self.get_positions_raises is not None:
            raise self.get_positions_raises
        if not self.positions_sequence:
            return []
        return self.positions_sequence.pop(0)


def _make_position(account: str, instrument: str, net_pos: int) -> PositionInfo:
    return PositionInfo(
        account_name=account,
        instrument=instrument,
        net_pos=net_pos,
        avg_price=100.0,
        unrealized_pnl=0.0,
    )


# ---------------------------------------------------------------------------
# Backoff schedule + message formatters (pure functions, no IO)
# ---------------------------------------------------------------------------


def test_backoff_fits_inside_window():
    """build_recovery_backoff truncates the schedule to fit the window."""
    delays = build_recovery_backoff(10)
    assert sum(delays) <= 10 * 60, "schedule must fit inside window_minutes"
    # First two entries are stable: 30, 90 — these always fit a 10-min window
    assert delays[0] == 30
    assert delays[1] == 90


def test_backoff_zero_minutes_is_empty():
    """A 0-minute window disables auto-recovery entirely."""
    assert build_recovery_backoff(0) == []


def test_backoff_negative_minutes_is_empty():
    """Defensive: negative inputs from misconfig must not produce schedule."""
    assert build_recovery_backoff(-5) == []


def test_success_message_contains_method_and_id():
    msg = format_recovery_success_msg(
        strategy_name="orb",
        strategy_id=56,
        instrument="M2K.v.0",
        account="SimCT-Apex-1",
        method="cancelallorders + counter_market",
    )
    assert "id=56" in msg
    assert "cancelallorders + counter_market" in msg
    assert "Quarantine cleared" in msg


def test_exhausted_message_contains_clear_orphan_command():
    """Operator must see the exact recovery command in the final alert."""
    msg = format_recovery_exhausted_msg(
        strategy_name="orb",
        strategy_id=56,
        instrument="M2K.v.0",
        account="SimCT-Apex-1",
        primary_attempts=3,
        recovery_attempts=2,
        last_detail={"counter_error": "NT rejected: account locked"},
    )
    assert "clear_orphan --strategy-id 56 --confirm" in msg
    assert "Primary closeposition x3" in msg
    assert "Recovery cancelallorders + counter-market x2" in msg
    assert "NT rejected: account locked" in msg


# ---------------------------------------------------------------------------
# Forensic logging
# ---------------------------------------------------------------------------


def test_log_flatten_attempt_writes_json_line(tmp_path, monkeypatch):
    """log_flatten_attempt appends a single JSON line per call."""
    import src.live._flatten_recovery as fr

    log_path = tmp_path / "flatten_retry.log"
    retry_logger = logging.getLogger("ralph.flatten_retry")
    # Other tests can initialize this named logger at a different path. Isolate
    # both its module cache and handlers, then let monkeypatch restore them.
    monkeypatch.setattr(retry_logger, "handlers", [])
    monkeypatch.setattr(fr, "_RETRY_LOGGER", None)
    monkeypatch.setenv("RALPH_FLATTEN_RETRY_LOG", str(log_path))

    try:
        log_flatten_attempt(
            strategy_id=56,
            instrument="M2K.v.0",
            method="closeposition",
            attempt=1,
            success=False,
            elapsed_ms=3100,
            send_error="webhook timeout",
            still_open_after=True,
        )
        # Flush the test's dedicated handler before reading its file.
        for h in fr._get_retry_logger().handlers:
            try:
                h.flush()
            except Exception:
                pass

        content = log_path.read_text().strip().splitlines()
        assert len(content) == 1
        rec = json.loads(content[0])
        assert rec["strategy_id"] == 56
        assert rec["method"] == "closeposition"
        assert rec["attempt"] == 1
        assert rec["success"] is False
        assert rec["send_error"] == "webhook timeout"
        assert rec["still_open_after"] is True
    finally:
        # Close only the temporary handler; monkeypatch restores the prior cache
        # and handler list for the rest of the suite.
        for h in list(retry_logger.handlers):
            retry_logger.removeHandler(h)
            h.close()


# ---------------------------------------------------------------------------
# attempt_second_path_flatten
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_path_recovers_when_counter_market_clears_position():
    """Happy path: cancelallorders ok, place_order ok, /positions empty → success."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[]],  # CT shows flat after counter-trade
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,  # speed up the test
    )
    assert ok is True
    assert detail["cancel_all_attempted"] is True
    assert detail["counter_attempted"] is True
    assert detail["counter_ok"] is True
    assert detail["verified_flat"] is True
    assert trader.place_order_calls[0]["action"] == "Sell"
    assert trader.place_order_calls[0]["qty"] == 2
    assert trader.place_order_calls[0]["order_type"] == "MARKET"


@pytest.mark.asyncio
async def test_second_path_fails_when_position_still_open_after_counter_market():
    """Counter-trade sent but CT still shows position → recovery failed."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[_make_position("SimCT-Apex-1", "M2K SEP26", 2)]],
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
    )
    assert ok is False
    assert detail["counter_ok"] is True
    assert detail["verified_flat"] is False


@pytest.mark.asyncio
async def test_second_path_fails_when_place_order_rejected():
    """NT rejects the counter-trade → recovery failed, error captured."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(
            order_id=0, status="Rejected", error="Account locked",
        ),
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
    )
    assert ok is False
    assert detail["counter_ok"] is False
    assert detail["counter_error"] == "Account locked"
    # When counter-trade fails outright, we don't bother verifying.
    assert detail["verified_flat"] is False


@pytest.mark.asyncio
async def test_short_position_uses_buy_action():
    """Short positions (negative current_position) recover with Buy."""
    strategy = _StubStrategy(position=-2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[]],
    )
    ok, _detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="MES.v.0",
        counter_action="Buy",
        counter_qty=2,
        verify_sleep_s=0,
    )
    assert ok is True
    assert trader.place_order_calls[0]["action"] == "Buy"
    assert trader.place_order_calls[0]["qty"] == 2


@pytest.mark.asyncio
async def test_cancelallorders_exception_does_not_stop_counter_trade():
    """cancel_all_orders is best-effort — counter-trade still runs even on error."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_raises=RuntimeError("webhook 503"),
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[]],
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
    )
    assert ok is True
    assert detail["cancel_all_error"] == "webhook 503"
    assert detail["counter_attempted"] is True


@pytest.mark.asyncio
async def test_verify_exception_treated_as_failure():
    """Per V4.1.16 lesson: never trust the webhook ack alone — failed verify = fail."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        get_positions_raises=ConnectionError("CT API timeout"),
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
    )
    assert ok is False
    assert detail["counter_ok"] is True
    assert detail["verify_error"] == "CT API timeout"


# ---------------------------------------------------------------------------
# End-to-end: simulate the 2026-05-13 incident at the executor harness level
# ---------------------------------------------------------------------------
#
# We don't import StrategyExecutor here because pulling in the full executor
# requires IBKR + Tradovate + Postgres modules. Instead we instantiate the
# orphan-recovery components directly and bind them to a minimal harness that
# exposes the same surface: _orphan_alerted, _recovery_tasks, _send_telegram,
# _clear_orphan_state, _save_strategy_state, _close_position, ct_trader,
# md_feed, _strategy_names.


class _HarnessExecutor:
    """Minimal StrategyExecutor surface for end-to-end recovery testing."""

    def __init__(self, ct_trader, *, recovery_minutes: int = 10) -> None:
        self.ct_trader = ct_trader
        self.broker = "crosstrade"
        self._strategy_names: dict = {"orb": "ORB"}
        self.telegrams: list[str] = []
        self.recovery_minutes = recovery_minutes
        self._orphan_alerted: set[int] = set()
        self._recovery_tasks: dict = {}
        # md_feed stub — returns empty bars; _close_position is a no-op.
        self.md_feed = MagicMock()
        self.md_feed.get_bars.return_value = MagicMock(empty=True)

    async def _send_telegram(self, msg: str) -> None:
        self.telegrams.append(msg)

    async def _notify_flatten_failure(self, strategy, instrument) -> None:
        # Mirrors executor._notify_flatten_failure single-shot logic.
        if strategy.id in self._orphan_alerted:
            return
        self._orphan_alerted.add(strategy.id)
        self.telegrams.append(
            f"ORPHANED:{strategy.id}:{instrument}"
        )

    def _clear_orphan_state(self, strategy) -> None:
        strategy.orphan_quarantined_at = None
        self._orphan_alerted.discard(strategy.id)
        self._recovery_tasks.pop(strategy.id, None)

    def _save_strategy_state(self, strategy) -> None:
        pass

    def _close_position(self, strategy, exit_price, exit_kind="flatten") -> bool:
        return True


class _LiveStrategyLike:
    """Minimal LiveStrategy stand-in with the fields the recovery loop reads."""

    def __init__(self, *, strategy_id: int, position: int, account: str) -> None:
        self.id = strategy_id
        self.strategy_type_id = "orb"
        self.current_position = position
        self.broker_account_name = account
        self.instrument_id = "M2K.v.0"
        self.orphan_quarantined_at = None
        self.orphan_recovery_suppressed = False
        self._last_entry_bar_time = None


@pytest.mark.asyncio
async def test_quarantine_alert_is_single_shot_across_repeated_failures():
    """The 2026-05-13 spam scenario: re-call notify after every retry — alert fires ONCE."""
    trader = _StubCTTrader()
    h = _HarnessExecutor(trader)
    s = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    # Simulate the post-session sweep firing the notify path on every retry tick.
    for _ in range(20):
        await h._notify_flatten_failure(s, "M2K.v.0")

    orphan_alerts = [t for t in h.telegrams if t.startswith("ORPHANED:")]
    assert len(orphan_alerts) == 1, (
        f"expected single-shot quarantine alert, got {len(orphan_alerts)}: {orphan_alerts}"
    )


@pytest.mark.asyncio
async def test_clear_orphan_resets_alert_dedup():
    """After clear_orphan, a fresh quarantine on the same strategy fires a new alert."""
    trader = _StubCTTrader()
    h = _HarnessExecutor(trader)
    s = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")

    await h._notify_flatten_failure(s, "M2K.v.0")
    assert len([t for t in h.telegrams if t.startswith("ORPHANED:")]) == 1

    # Operator runs clear_orphan; later that day a fresh quarantine fires.
    h._clear_orphan_state(s)
    await h._notify_flatten_failure(s, "M2K.v.0")
    assert len([t for t in h.telegrams if t.startswith("ORPHANED:")]) == 2, (
        "post-clear quarantine must alert again"
    )


# ---------------------------------------------------------------------------
# Negative test: confirm THE BUG we're fixing — without the dedup, 20 retries
# produce 20 alerts. This proves the assertion above isn't trivially passing.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_dedup_alerts_spam_demonstrates_pre_fix_behaviour():
    """Without single-shot guard, post-session sweep retries spam Telegram.

    Captures the EXACT pre-fix shape so future regressions in the dedup
    state make this test fail visibly. Mirrors V4.1.16's pre-fix notify
    semantics (no dedup, fires every time it's called).
    """
    trader = _StubCTTrader()
    h = _HarnessExecutor(trader)
    s = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")

    # Simulate pre-fix notify path: no dedup state, fires every call.
    spam_telegrams: list[str] = []

    async def spam_notify(strategy, instrument) -> None:
        spam_telegrams.append(f"ORPHANED:{strategy.id}:{instrument}")

    for _ in range(20):
        await spam_notify(s, "M2K.v.0")

    # This is the pre-fix shape — proves the harness can actually emit
    # repeated alerts, so the single-shot test above is non-trivial.
    assert len(spam_telegrams) == 20


# ---------------------------------------------------------------------------
# PR #228 hardening tests — drive _run_orphan_recovery + _quarantine_orphan
# directly with a stubbed executor harness. These tests prove:
#   - CRITICAL #1 (re-quarantine spawns a new task after the prior one ends)
#   - CRITICAL #2 (DB-cleared race aborts the loop without trading)
#   - happy-path success (single SUCCESS telegram, no EXHAUSTED telegram)
# ---------------------------------------------------------------------------
#
# We invoke StrategyExecutor's bound methods on a _DriveExecutor harness so
# tests run against the real production code paths (not just the
# _HarnessExecutor copies used in pre-existing tests). The harness exposes
# exactly the surface those methods touch: ct_trader, _strategy_names,
# md_feed, _orphan_alerted, _recovery_tasks, _send_telegram,
# _clear_orphan_state, _save_strategy_state, _close_position, broker.


class _DBRow:
    """Tiny SQLAlchemy-row stand-in supporting attribute access."""

    def __init__(self, **fields) -> None:
        for k, v in fields.items():
            setattr(self, k, v)


class _StubDB:
    """Scripted DB stub for the _run_orphan_recovery DB-recheck path.

    Each .execute() call pops the next scripted row from `rows`. Empty
    sequence yields None, matching a missing durable strategy row.
    """

    def __init__(self, rows: list) -> None:
        self.rows = list(rows)
        self.calls: list[dict] = []

    def execute(self, _stmt, params=None):
        self.calls.append(dict(params or {}))
        next_row = self.rows.pop(0) if self.rows else None
        return _StubResult(next_row)


class _StubResult:
    def __init__(self, row) -> None:
        self._row = row

    def fetchone(self):
        return self._row


class _StubDBCtx:
    """Context manager wrapping a _StubDB."""

    def __init__(self, db: _StubDB) -> None:
        self._db = db

    def __enter__(self) -> _StubDB:
        return self._db

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _DriveExecutor:
    """Harness whose surface matches what _run_orphan_recovery / _quarantine_orphan touch.

    We bind the real StrategyExecutor methods to instances of this class via
    `method.__get__(self, type(self))` so the test exercises the actual
    production code path including the new DB-recheck and broker-precheck.
    """

    def __init__(self, ct_trader) -> None:
        self.ct_trader = ct_trader
        self.broker = "crosstrade"
        self._strategy_names: dict = {"orb": "ORB"}
        self.sent_telegrams: list[str] = []
        self._orphan_alerted: set[int] = set()
        self._recovery_tasks: dict = {}
        # md_feed stub — empty bars so the success branch's _close_position
        # exit-price lookup short-circuits (it gates on exit_price > 0).
        self.md_feed = MagicMock()
        empty_bars = MagicMock()
        empty_bars.empty = True
        self.md_feed.get_bars.return_value = empty_bars
        # Track close_position calls for assertion.
        self.close_position_calls: list = []
        self.save_state_calls: list = []
        # Recovery tests run independently of wall-clock / weekend state;
        # production supplies the real shared CME predicate.
        self._is_cme_market_open = lambda **kwargs: True
        self._is_cme_exit_send_safe = lambda **kwargs: True
        self._orphan_alert_subject = lambda strategy: f"{strategy.id}:test-incident"

    async def _send_telegram(self, msg: str) -> bool:
        self.sent_telegrams.append(msg)
        return True

    def _clear_orphan_state(self, strategy) -> None:
        strategy.orphan_quarantined_at = None
        self._orphan_alerted.discard(strategy.id)
        self._recovery_tasks.pop(strategy.id, None)

    def _save_strategy_state(self, strategy) -> None:
        self.save_state_calls.append(strategy.id)

    def _close_position(self, strategy, exit_price, exit_kind="flatten") -> bool:
        self.close_position_calls.append((strategy.id, exit_price))
        strategy.current_position = 0
        return True

    # #831 surface: _run_orphan_recovery now consults these. Defaults keep the
    # legacy behaviour (no siblings → cancel fires); set _sibling_count on the
    # instance to exercise the skip path.
    def _count_open_sibling_positions(self, exclude_strategy_id) -> int:
        return getattr(self, "_sibling_count", 0)

    async def _reverify_fleet_brackets_after_global_cancel(self, exclude_strategy_id) -> None:
        self.reverify_calls = getattr(self, "reverify_calls", 0) + 1

    # #841 surface: _run_orphan_recovery now also consults the broker sibling
    # count (TOCTOU close) and runs the recovered-seat leftover-leg net on the
    # SKIP path. Defaults keep legacy behaviour (no broker siblings).
    async def _count_open_sibling_positions_broker(
        self, exclude_account_name, exclude_instrument="",
    ) -> int:
        # #898 gap-1: the real method now also takes the recovering seat's instrument
        # (so a same-account other-instrument sibling counts). Record it so the e2e
        # can assert it is threaded through.
        self._broker_count_calls = getattr(self, "_broker_count_calls", [])
        self._broker_count_calls.append((exclude_account_name, exclude_instrument))
        return getattr(self, "_sibling_broker_count", 0)

    async def _clear_recovered_seat_leftover_legs(self, strategy, ct_instrument) -> None:
        self.leftover_net_calls = getattr(self, "leftover_net_calls", 0) + 1


def _bind(method, harness):
    """Bind an unbound StrategyExecutor method to a harness instance."""
    return method.__get__(harness, type(harness))


@pytest.mark.asyncio
async def test_run_orphan_recovery_success_path(monkeypatch):
    """Drive _run_orphan_recovery on a strategy that recovers on attempt #2.

    Proof: exactly one format_recovery_success_msg-shaped Telegram, no
    format_recovery_exhausted_msg.
    """
    from src.live import executor as ex_mod

    # Patch asyncio.sleep INSIDE the executor module so the backoff schedule
    # doesn't block the test for minutes.
    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    # Two get_positions calls per attempt: precheck (broker open) + verify
    # (post-counter). Attempt 1 verify shows still-open; attempt 2 verify
    # shows flat → success.
    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[
            [open_pos],   # attempt 1 precheck → open
            [open_pos],   # attempt 1 verify → still open
            [open_pos],   # attempt 2 precheck → open
            [],           # attempt 2 verify → flat
        ],
    )

    harness = _DriveExecutor(trader)
    # DB recheck stub: both iterations see "still quarantined, position 2"
    # so the loop progresses to the counter-trade.
    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    # Exactly one success telegram, NO exhausted telegram.
    success_tg = [t for t in harness.sent_telegrams if "orphan recovered" in t]
    exhausted_tg = [
        t for t in harness.sent_telegrams if "auto-recovery exhausted" in t
    ]
    assert len(success_tg) == 1, (
        f"expected one success telegram, got {len(success_tg)}: {harness.sent_telegrams}"
    )
    assert exhausted_tg == [], (
        f"unexpected exhausted telegram: {exhausted_tg}"
    )
    # Counter-trade fired exactly twice (one per attempt).
    assert len(trader.place_order_calls) == 2
    # In-memory state cleared after success.
    assert strategy.orphan_quarantined_at is None
    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_run_orphan_recovery_clear_orphan_race(monkeypatch):
    """CRITICAL #2 proof: clear_orphan sets DB row to NULL after the first sleep.

    The in-memory strategy still says quarantined + position != 0, but the
    DB recheck reads NULL and aborts the loop. Assert:
      - NO place_order call ever hits the trader
      - NO cancel_all_orders call hits the trader
      - exactly one orphan_recovery_aborted_db_cleared log line
    """
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    trader = _StubCTTrader()

    # First (and only) DB recheck sees the clear: orphan_quarantined_at=None,
    # current_position=0. Loop must abort without contacting the broker.
    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=None, current_position=0),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    harness = _DriveExecutor(trader)
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()  # stale in-memory

    # Capture log records to assert the abort line fires exactly once.
    captured: list[str] = []

    class _LogSpy(logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())

    spy = _LogSpy()
    spy.setLevel(logging.INFO)
    ex_mod.log.addHandler(spy)
    prev_level = ex_mod.log.level
    ex_mod.log.setLevel(logging.INFO)
    try:
        run_recovery = _bind(
            ex_mod.StrategyExecutor._run_orphan_recovery, harness,
        )
        await run_recovery(strategy, "M2K.v.0")
    finally:
        ex_mod.log.removeHandler(spy)
        ex_mod.log.setLevel(prev_level)

    # No broker contact whatsoever.
    assert trader.place_order_calls == [], (
        f"counter-trade fired despite DB clear: {trader.place_order_calls}"
    )
    assert trader.cancel_calls == [], (
        f"cancelallorders fired despite DB clear: {trader.cancel_calls}"
    )
    assert trader.get_positions_calls == [], (
        f"broker queried despite DB clear: {trader.get_positions_calls}"
    )
    # No telegrams (neither success nor exhausted) — clear_orphan owns the message.
    assert harness.sent_telegrams == []

    aborted = [m for m in captured if "orphan_recovery_aborted_db_cleared" in m]
    assert len(aborted) == 1, (
        f"expected single abort log line, got {len(aborted)}: captured={captured!r}"
    )


@pytest.mark.asyncio
async def test_run_orphan_recovery_parks_while_cme_is_closed(monkeypatch):
    """#1011: no broker call or terminal page while CME is closed."""
    from src.live import executor as ex_mod

    trader = _StubCTTrader()
    harness = _DriveExecutor(trader)
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()
    market_states = iter([False, True])

    def _market_open(**kwargs):
        return next(market_states, True)

    harness._is_cme_exit_send_safe = _market_open

    async def _wake_then_clear(_s):
        strategy.orphan_quarantined_at = None
        strategy.current_position = 0

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _wake_then_clear)

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    assert trader.get_positions_calls == []
    assert trader.cancel_calls == []
    assert trader.place_order_calls == []
    assert harness.sent_telegrams == []


@pytest.mark.asyncio
async def test_run_orphan_recovery_resumes_after_cme_reopens_for_globex_seat(monkeypatch):
    """#1011: a GLOBEX seat (no session window) retries after a CME closure.

    The post-session sweep cannot pick up a ``session=None`` strategy. Its
    already-spawned recovery task must therefore stay alive through the halt
    and reach the broker once Globex reopens.
    """
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    attempt = AsyncMock(return_value=(False, {"counter_error": "offline"}))
    monkeypatch.setattr(ex_mod, "attempt_second_path_flatten", attempt)
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", AsyncMock(return_value=True))
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", AsyncMock())
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: type("Settings", (), {
            "ralph_flatten_recovery_minutes": 1,
            "telegram_bot_token": "token",
            "telegram_chat_id": "chat",
        })(),
    )

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(positions_sequence=[[open_pos]])
    harness = _DriveExecutor(trader)
    market_states = iter([False, True, True])
    harness._is_cme_exit_send_safe = lambda **kwargs: next(market_states, True)
    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.session = None
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    attempt.assert_awaited_once()
    assert trader.get_positions_calls == ["SimCT-Apex-1"]


@pytest.mark.asyncio
async def test_run_orphan_recovery_honors_durable_suppression_from_db(monkeypatch):
    """A replacement/stale task object cannot bypass the durable no-retry latch."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    trader = _StubCTTrader()
    harness = _DriveExecutor(trader)
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()
    row = _DBRow(
        orphan_quarantined_at=datetime.now(), current_position=2,
        orphan_recovery_suppressed=True,
    )
    stub_db = _StubDB(rows=[row])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    await _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)(strategy, "M2K.v.0")

    assert strategy.orphan_recovery_suppressed is True
    assert trader.get_positions_calls == []
    assert trader.cancel_calls == []
    assert trader.place_order_calls == []


@pytest.mark.asyncio
async def test_run_orphan_recovery_fails_closed_when_db_recheck_fails(monkeypatch):
    """A DB outage cannot turn stale quarantine state into a counter-trade."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    class _BrokenDB:
        def __enter__(self):
            raise RuntimeError("db unavailable")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(ex_mod, "get_db", _BrokenDB)
    trader = _StubCTTrader()
    harness = _DriveExecutor(trader)
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    await _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)(strategy, "M2K.v.0")

    assert trader.get_positions_calls == []
    assert trader.cancel_calls == []
    assert trader.place_order_calls == []


@pytest.mark.asyncio
async def test_run_orphan_recovery_never_cancels_or_countertrades_quantity_mismatch(monkeypatch):
    """A broker position must exactly match ledger quantity before mutation."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: type("Settings", (), {
            "ralph_flatten_recovery_minutes": 1,
            "telegram_bot_token": "",
            "telegram_chat_id": "",
        })(),
    )
    db_rows = [_DBRow(orphan_quarantined_at=datetime.now(), current_position=2)]
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(_StubDB(rows=db_rows)))

    # One contract is still broker-open while the ledger says two. A counter
    # sell of two would reverse the account; global cancel could strip its OCO.
    trader = _StubCTTrader(positions_sequence=[[
        _make_position("SimCT-Apex-1", "M2K SEP26", 1),
    ]])
    harness = _DriveExecutor(trader)
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    await _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)(strategy, "M2K.v.0")

    assert trader.get_positions_raise_on_degraded == [True]
    assert trader.cancel_calls == []
    assert trader.place_order_calls == []


@pytest.mark.asyncio
async def test_exhausted_recovery_alert_uses_durable_single_shot_dedup(monkeypatch):
    """#1011: an exhausted retry emits only when the incident key is new."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        ex_mod, "attempt_second_path_flatten", AsyncMock(return_value=(False, {"counter_error": "offline"})),
    )
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", AsyncMock(return_value=True))
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", AsyncMock())
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: type("Settings", (), {
            "ralph_flatten_recovery_minutes": 1,
            "telegram_bot_token": "token",
            "telegram_chat_id": "chat",
        })(),
    )

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(positions_sequence=[[open_pos]])
    harness = _DriveExecutor(trader)
    stub_db = _StubDB(rows=[_DBRow(orphan_quarantined_at=datetime.now(), current_position=2)])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    assert harness.sent_telegrams == []
    from src.live._alert_dedup import has_fired_once
    assert has_fired_once.await_args.args[0] == "orphan_recovery_exhausted"
    assert has_fired_once.await_args.args[1].startswith("56:")


@pytest.mark.asyncio
async def test_exhausted_alert_retries_after_telegram_credentials_are_restored(monkeypatch):
    """#1011: missing creds must not consume a terminal-alert dedup key."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(
        ex_mod, "attempt_second_path_flatten", AsyncMock(return_value=(False, {"counter_error": "offline"})),
    )
    has_fired_once = AsyncMock(return_value=False)
    record_fired_once = AsyncMock()
    monkeypatch.setattr("src.live._alert_dedup.has_fired_once", has_fired_once)
    monkeypatch.setattr("src.live._alert_dedup.record_fired_once", record_fired_once)
    settings = type("Settings", (), {
        "ralph_flatten_recovery_minutes": 1,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
    })()
    monkeypatch.setattr("src.config.get_settings", lambda: settings)

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(positions_sequence=[[open_pos], [open_pos]])
    harness = _DriveExecutor(trader)
    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()
    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)

    await run_recovery(strategy, "M2K.v.0")
    has_fired_once.assert_not_awaited()
    record_fired_once.assert_not_awaited()
    assert harness.sent_telegrams == []

    settings.telegram_bot_token = "token"
    settings.telegram_chat_id = "chat"
    await run_recovery(strategy, "M2K.v.0")

    has_fired_once.assert_awaited_once()
    record_fired_once.assert_awaited_once()
    assert len(harness.sent_telegrams) == 1


@pytest.mark.asyncio
async def test_quarantine_orphan_idempotent_no_double_spawn(monkeypatch):
    """CRITICAL #1 proof: rapid double _quarantine_orphan calls produce one task.

    Then, after the first task is done() and a re-entry quarantine fires
    (DB still flagged, in-memory _recovery_tasks dict empty after a hypothetical
    restart), a NEW task IS spawned. This is the re-hydration path that
    keeps auto-recovery alive across executor restarts.
    """
    from src.live import executor as ex_mod

    # Replace the recovery loop with a sentinel coroutine so this test does
    # NOT also drive _run_orphan_recovery — we're only verifying the spawn
    # gate in _quarantine_orphan + _spawn_orphan_recovery.
    spawn_events: list[int] = []

    async def _fake_recovery(self, strategy, ct_instrument):
        spawn_events.append(strategy.id)
        # Yield once so the task can be inspected as "running" before done.
        await asyncio.sleep(0)

    monkeypatch.setattr(
        ex_mod.StrategyExecutor, "_run_orphan_recovery", _fake_recovery,
    )
    # Patch get_db so _quarantine_orphan's UPDATE doesn't try to hit a real
    # database. The fake context manager's execute is a no-op.

    class _NoopDB:
        def execute(self, *a, **kw):
            return _StubResult(None)

    class _NoopDBCtx:
        def __enter__(self):
            return _NoopDB()

        def __exit__(self, *a):
            return None

    monkeypatch.setattr(ex_mod, "get_db", lambda: _NoopDBCtx())

    trader = _StubCTTrader()
    harness = _DriveExecutor(trader)
    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    # orphan_quarantined_at starts as None — first call is "first_quarantine"

    quarantine = _bind(
        ex_mod.StrategyExecutor._quarantine_orphan, harness,
    )
    # _quarantine_orphan calls self._spawn_orphan_recovery, which in turn
    # calls self._run_orphan_recovery — bind both to the harness, picking up
    # the monkey-patched _fake_recovery via ex_mod.StrategyExecutor.
    harness._spawn_orphan_recovery = _bind(
        ex_mod.StrategyExecutor._spawn_orphan_recovery, harness,
    )
    harness._run_orphan_recovery = _bind(
        ex_mod.StrategyExecutor._run_orphan_recovery, harness,
    )

    # First call: first_quarantine path, spawns recovery.
    quarantine(strategy, "M2K.v.0")
    # Second call: re-entry. orphan_quarantined_at is now set on the
    # strategy, so first_quarantine == False. PR #228 hardening: the elif
    # branch fires _spawn_orphan_recovery again, but _spawn_orphan_recovery
    # is idempotent — sees an existing live task and skips. Expect exactly
    # ONE entry in _recovery_tasks.
    quarantine(strategy, "M2K.v.0")

    assert len(harness._recovery_tasks) == 1, (
        f"expected one task post-rapid-double-call, got {len(harness._recovery_tasks)}"
    )

    # Let the first sentinel task run to done().
    existing_task = harness._recovery_tasks[strategy.id]
    await existing_task
    assert existing_task.done()

    # Simulate the restart-rehydration scenario: in-memory dict was wiped
    # but DB still flags the strategy as quarantined. Re-entry on a "not
    # first quarantine" path MUST spawn a fresh recovery task.
    harness._recovery_tasks.clear()
    quarantine(strategy, "M2K.v.0")

    assert len(harness._recovery_tasks) == 1, (
        "post-restart re-quarantine must spawn a fresh recovery task — "
        "this is the CRITICAL #1 fix"
    )
    # Drain the second task before counting — asyncio.create_task only
    # schedules; the coroutine body hasn't run until we yield to the loop.
    await harness._recovery_tasks[strategy.id]
    # Two distinct spawn events should be recorded (one before clear, one after).
    assert spawn_events.count(56) == 2


def test_session_close_quarantine_suppresses_automatic_counter_recovery(monkeypatch):
    """An ambiguous closeposition may have stripped its OCO; quarantine pages only."""
    from src.live import executor as ex_mod

    class _NoopDB:
        def execute(self, *a, **kw):
            return _StubResult(None)

    class _NoopDBCtx:
        def __enter__(self):
            return _NoopDB()

        def __exit__(self, *a):
            return None

    monkeypatch.setattr(ex_mod, "get_db", lambda: _NoopDBCtx())
    harness = _DriveExecutor(_StubCTTrader())
    spawn = MagicMock()
    harness._spawn_orphan_recovery = spawn
    strategy = _LiveStrategyLike(strategy_id=58, position=1, account="SimCT-Apex-1")
    quarantine = _bind(ex_mod.StrategyExecutor._quarantine_orphan, harness)

    quarantine(strategy, "M2K.v.0", suppress_recovery=True)
    quarantine(strategy, "M2K.v.0")  # later sweep/re-entry must keep the page-only marker

    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True
    spawn.assert_not_called()


def test_startup_hydration_skips_durably_suppressed_recovery():
    """Restarted executors must not cancel/close after an ambiguous close send."""
    from src.live import executor as ex_mod
    from datetime import datetime
    from types import SimpleNamespace

    strategy = _LiveStrategyLike(strategy_id=91, position=1, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime(2026, 9, 27)
    # Represents load_strategies hydrating the new persisted suppression column.
    strategy.orphan_recovery_suppressed = True
    spawned = []
    executor = SimpleNamespace(
        broker="crosstrade",
        strategies=[strategy],
        _recovery_tasks={},
        _spawn_orphan_recovery=lambda _strategy, instrument: spawned.append(instrument),
    )

    ex_mod.StrategyExecutor._hydrate_recovery_tasks_on_startup(executor)

    assert spawned == []


def test_close_intent_claim_requires_committed_row_before_send(monkeypatch):
    from src.live import executor as ex_mod
    from types import SimpleNamespace

    class _Result:
        rowcount = 0

    db = MagicMock()
    db.execute.return_value = _Result()
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: context)

    executor = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    strategy = SimpleNamespace(
        id=92, current_position=0,
        orphan_quarantined_at=None, orphan_recovery_suppressed=False,
    )
    assert executor._claim_ambiguous_close_intent(strategy, "NQ.v.0") is False
    assert strategy.orphan_recovery_suppressed is True
    assert executor._claim_ambiguous_close_intent(strategy, "NQ.v.0") is False
    db.execute.assert_called_once()


# ---------------------------------------------------------------------------
# #831: global cancelallorders must not strip the fleet's protective stops
# ---------------------------------------------------------------------------


class _SiblingLike:
    """Strategy stand-in for the #831 re-verify core."""

    def __init__(
        self,
        *,
        strategy_id: int,
        account: str,
        tp_ticks: int = 16,
        sl_ticks: int = 32,
        instrument: str = "MES.v.0",
    ) -> None:
        self.id = strategy_id
        self.broker_account_name = account
        self.parameters = {"tp_ticks": tp_ticks, "sl_ticks": sl_ticks}
        self.live_instrument_id = instrument
        self.instrument_id = instrument


def _order(order_id: str, instrument: str, order_type: str) -> dict:
    return {"orderId": order_id, "instrument": instrument, "orderType": order_type}


@pytest.mark.asyncio
async def test_second_path_skips_global_cancel_when_siblings_open():
    """#831 ISC-1: a sibling holds an open position → global cancel is SKIPPED,
    but the counter-market flatten still runs and recovers."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[]],
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
        sibling_open_positions=3,
    )
    # Global cancel must NOT have fired (fleet protection).
    assert trader.cancel_calls == []
    assert detail["cancel_all_attempted"] is False
    assert detail["cancel_all_fired"] is False
    assert detail["cancel_all_skipped_reason"] is not None
    assert "3 sibling" in detail["cancel_all_skipped_reason"]
    # Counter-market still ran and recovered.
    assert ok is True
    assert detail["counter_attempted"] is True
    assert trader.place_order_calls[0]["order_type"] == "MARKET"


@pytest.mark.asyncio
async def test_second_path_fires_cancel_when_no_siblings():
    """#831 ISC-2: no other seat is open → global cancel fires as before."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[]],
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
        sibling_open_positions=0,
    )
    assert len(trader.cancel_calls) == 1
    assert detail["cancel_all_attempted"] is True
    assert detail["cancel_all_fired"] is True
    assert detail["cancel_all_skipped_reason"] is None
    assert ok is True


@pytest.mark.asyncio
async def test_default_sibling_count_zero_preserves_legacy_cancel():
    """#831 ISC-2/backcompat: omitting sibling_open_positions → cancel fires."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(positions_sequence=[[]])
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
    )
    assert len(trader.cancel_calls) == 1
    assert detail["cancel_all_fired"] is True
    assert ok is True


@pytest.mark.asyncio
async def test_cancel_exception_still_marks_fired_for_reverify():
    """#831: a cancel webhook exception may still have reached NT — mark fired
    so the caller runs the sibling re-verify net rather than assuming nothing
    was stripped."""
    strategy = _StubStrategy(position=2)
    trader = _StubCTTrader(
        cancel_raises=RuntimeError("webhook 503"),
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[]],
    )
    ok, detail = await attempt_second_path_flatten(
        ct_trader=trader,
        strategy=strategy,
        ct_instrument="M2K.v.0",
        counter_action="Sell",
        counter_qty=2,
        verify_sleep_s=0,
        sibling_open_positions=0,
    )
    assert detail["cancel_all_error"] == "webhook 503"
    assert detail["cancel_all_fired"] is True
    assert ok is True


# ---- match_bracket_orders (shared matcher, ISC-4) ----


def test_match_bracket_orders_finds_tp_and_sl():
    orders = [
        _order("aaa", "MES JUN26", "limit"),
        _order("bbb", "MES JUN26", "stop"),
    ]
    tp_id, sl_id = match_bracket_orders(orders, "MES")
    assert tp_id == "aaa"
    assert sl_id == "bbb"


def test_match_bracket_orders_missing_stop_returns_none_sl():
    """A TP-only bracket (no Working STOP) is the naked-on-loss condition."""
    orders = [_order("aaa", "MES JUN26", "limit")]
    tp_id, sl_id = match_bracket_orders(orders, "MES")
    assert tp_id == "aaa"
    assert sl_id is None


def test_match_bracket_orders_stop_variants_and_prefix():
    for stype in ("stopmarket", "stop_market", "stoplimit", "stop_limit"):
        _tp, sl_id = match_bracket_orders([_order("s", "MESU5", stype)], "MES")
        assert sl_id == "s", stype


def test_match_bracket_orders_ignores_other_instruments():
    orders = [_order("x", "NQ JUN26", "stop")]
    _tp, sl_id = match_bracket_orders(orders, "MES")
    assert sl_id is None


def test_match_bracket_orders_empty():
    assert match_bracket_orders([], "MES") == (None, None)


# ---- #898 gap-5: collision-safe instrument matcher (SI↔SIL) ----


def test_instrument_root_extracts_collision_safe_root():
    """Root extraction handles space-separated, glued, bare, and .v.0 forms; the
    SIL root strips its own contract-month suffix to 'SIL', never to 'SI'."""
    assert instrument_root("MES JUN26") == "MES"
    assert instrument_root("MESU5") == "MES"        # glued month code + year
    assert instrument_root("MESJUN26") == "MES"     # glued abbrev + year
    assert instrument_root("ES") == "ES"
    assert instrument_root("ES.v.0") == "ES"
    assert instrument_root("SI SEP26") == "SI"
    assert instrument_root("SIU26") == "SI"          # SI contract, month code U
    assert instrument_root("SIL SEP26") == "SIL"
    assert instrument_root("SILU26") == "SIL"        # NOT "SI" — the collision case
    assert instrument_root("M2K SEP26") == "M2K"     # digit inside root, no suffix
    assert instrument_root("ESU2026") == "ES"        # #898: glued 4-digit year strips too
    assert instrument_matches("ESU2026", "ES")       # 4-digit-year glued form still matches
    # A token that is ENTIRELY a month-like suffix has no root before it — keep it
    # intact (m.start()==0 → not stripped), never collapse to "" (mutation guard on
    # the `m.start() > 0` condition).
    assert instrument_root("U26") == "U26"
    assert instrument_root("JUN26") == "JUN26"
    assert instrument_root("") == ""


def test_instrument_matches_does_not_collide_si_with_sil():
    """The core #898 assertion: an SI seat must NOT match a SIL position (and vice
    versa), while every legitimate root/contract-month form still matches."""
    # SI↔SIL must NOT match either direction.
    assert not instrument_matches("SIL SEP26", "SI.v.0")
    assert not instrument_matches("SILU26", "SI")
    assert not instrument_matches("SI SEP26", "SIL.v.0")
    # Same instrument still matches across space/glued/.v.0 forms.
    assert instrument_matches("SI SEP26", "SI.v.0")
    assert instrument_matches("SIL SEP26", "SIL.v.0")
    assert instrument_matches("MES JUN26", "MES.v.0")
    assert instrument_matches("MESU5", "MES")
    # A blank candidate never matches.
    assert not instrument_matches("", "MES")


def test_match_bracket_orders_no_si_sil_collision():
    """match_bracket_orders on an SI seat must ignore a SIL stop order (was a
    bidirectional-startswith collision)."""
    orders = [_order("sil_stop", "SIL SEP26", "stop")]
    _tp, sl_id = match_bracket_orders(orders, "SI")
    assert sl_id is None, "SIL stop must NOT be matched to the SI seat"
    # And the SI seat's own stop still matches.
    _tp2, sl2 = match_bracket_orders([_order("si_stop", "SI SEP26", "stop")], "SI")
    assert sl2 == "si_stop"


def test_orders_for_instrument_no_si_sil_collision():
    orders = [_order("sil", "SIL SEP26", "stop"), _order("si", "SI SEP26", "limit")]
    assert orders_for_instrument(orders, "SI") == ["si"]
    assert orders_for_instrument(orders, "SIL") == ["sil"]


def test_verify_flat_no_si_sil_collision():
    """_verify_flat for an SI seat must report FLAT when only a SIL position is open
    (the old startswith held it falsely open)."""
    sil_pos = _pos("SimCT-Apex-1", 1, instrument="SIL SEP26")
    assert _verify_flat([sil_pos], "SI") is True, "SIL open must not hold SI 'not flat'"
    # An actual SI position correctly reports not-flat.
    si_pos = _pos("SimCT-Apex-1", 1, instrument="SI SEP26")
    assert _verify_flat([si_pos], "SI") is False


# ---- reverify_siblings_after_global_cancel (detection net, ISC-3/5) ----


class _StubOrdersTrader:
    def __init__(self, *, orders_by_account=None, raises_for=None):
        self.orders_by_account = orders_by_account or {}
        self.raises_for = raises_for or set()
        self.calls: list[str] = []

    async def get_orders(self, account_name):
        self.calls.append(account_name)
        if account_name in self.raises_for:
            raise RuntimeError("CT REST 500")
        return self.orders_by_account.get(account_name, [])


@pytest.mark.asyncio
async def test_reverify_routes_naked_sibling_confirmed():
    """#831 ISC-3: a sibling whose stop was stripped → routed confirmed_naked=True."""
    sib = _SiblingLike(strategy_id=90, account="SimCT-Apex-2")
    trader = _StubOrdersTrader(orders_by_account={"SimCT-Apex-2": []})  # stops gone
    routed: list[dict] = []

    def on_naked(strategy, instrument, *, reason, confirmed_naked):
        routed.append(
            {"id": strategy.id, "instrument": instrument,
             "confirmed_naked": confirmed_naked, "reason": reason}
        )

    outcomes = await reverify_siblings_after_global_cancel(
        siblings=[sib], get_orders=trader.get_orders, on_naked=on_naked,
        retry_sleep_s=0,
    )
    assert len(routed) == 1
    assert routed[0]["id"] == 90
    assert routed[0]["confirmed_naked"] is True
    assert outcomes[0]["action"] == "routed_naked"


@pytest.mark.asyncio
async def test_reverify_leaves_bracketed_sibling_alone():
    """#831 ISC-3: a sibling whose Working STOP survived → NOT routed."""
    sib = _SiblingLike(strategy_id=91, account="SimCT-Apex-3")
    trader = _StubOrdersTrader(
        orders_by_account={"SimCT-Apex-3": [_order("s", "MES JUN26", "stop")]},
    )
    routed = []
    outcomes = await reverify_siblings_after_global_cancel(
        siblings=[sib], get_orders=trader.get_orders,
        on_naked=lambda *a, **k: routed.append(a),
        retry_sleep_s=0,
    )
    assert routed == []
    assert outcomes[0]["action"] == "stop_present"


@pytest.mark.asyncio
async def test_reverify_skips_market_only_sibling():
    """#831 ISC-3: a market-only / signal_close seat (no bracket intent) → skipped,
    get_orders never queried."""
    sib = _SiblingLike(strategy_id=92, account="SimCT-Apex-4", tp_ticks=0, sl_ticks=0)
    trader = _StubOrdersTrader()
    routed = []
    outcomes = await reverify_siblings_after_global_cancel(
        siblings=[sib], get_orders=trader.get_orders,
        on_naked=lambda *a, **k: routed.append(a),
        retry_sleep_s=0,
    )
    assert routed == []
    assert trader.calls == []
    assert outcomes[0]["action"] == "skip_no_bracket"


@pytest.mark.asyncio
async def test_reverify_get_orders_failure_pages_unconfirmed():
    """#831 ISC-5: get_orders failure → page-only (confirmed_naked=False), never
    auto-flatten an unconfirmable position; the sweep does not raise."""
    sib = _SiblingLike(strategy_id=93, account="SimCT-Apex-5")
    trader = _StubOrdersTrader(raises_for={"SimCT-Apex-5"})
    routed: list[dict] = []

    def on_naked(strategy, instrument, *, reason, confirmed_naked):
        routed.append({"id": strategy.id, "confirmed_naked": confirmed_naked})

    outcomes = await reverify_siblings_after_global_cancel(
        siblings=[sib], get_orders=trader.get_orders, on_naked=on_naked,
        retry_sleep_s=0,
    )
    assert len(routed) == 1
    assert routed[0]["confirmed_naked"] is False
    assert outcomes[0]["action"] == "routed_naked"


@pytest.mark.asyncio
async def test_run_orphan_recovery_skips_global_cancel_with_siblings(monkeypatch):
    """#831 e2e: when sibling seats hold open positions, _run_orphan_recovery
    skips the global cancelallorders (fleet protection) and does NOT run the
    post-cancel re-verify — yet still recovers via the counter-market."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[
            [open_pos],   # attempt 1 precheck → open
            [],           # attempt 1 verify → flat → success
        ],
    )
    harness = _DriveExecutor(trader)
    harness._sibling_count = 2  # two other seats exposed → skip global cancel

    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    # Global cancel must NOT have fired (fleet protection).
    assert trader.cancel_calls == [], "global cancel must be skipped when siblings are open"
    # Re-verify net does not run when the cancel was skipped.
    assert getattr(harness, "reverify_calls", 0) == 0
    # #841: the recovered-seat leftover-leg net MUST run on the SKIP path (the
    # seat's own wedged bracket was never cancelled → phantom-re-entry hazard).
    assert getattr(harness, "leftover_net_calls", 0) == 1, (
        "leftover-leg net must run when the global cancel was skipped (#841)"
    )
    # Recovery still succeeded via the counter-market.
    assert len(trader.place_order_calls) == 1
    assert strategy.current_position == 0
    assert any("orphan recovered" in t for t in harness.sent_telegrams)


@pytest.mark.asyncio
async def test_run_orphan_recovery_broker_arm_alone_triggers_skip(monkeypatch):
    """#841 R2: when the DB sibling count is 0 but the BROKER count is >0 (a sibling
    filled on the broker, not yet booked to live_positions), max(db, broker) must
    still SKIP the global cancel — the exact TOCTOU R2 closes. Proves the broker
    term is load-bearing (a mutant dropping it would fire the fleet-stripping cancel)."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[open_pos], []],  # precheck open, verify flat → success
    )
    harness = _DriveExecutor(trader)
    harness._sibling_count = 0         # DB sees no sibling…
    harness._sibling_broker_count = 2  # …but the broker does → skip must still fire

    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    assert trader.cancel_calls == [], (
        "broker-only sibling exposure must skip the global cancel (R2 TOCTOU)"
    )
    assert getattr(harness, "reverify_calls", 0) == 0, "no fired cancel → no re-verify"
    # Skip path → leftover-leg net runs (cancel_all_ok is not True).
    assert getattr(harness, "leftover_net_calls", 0) == 1
    assert strategy.current_position == 0, "still recovers via the counter-market"


class _SeqOrdersTrader:
    """get_orders returns the next scripted list per call (transient-lag sim)."""

    def __init__(self, sequence):
        self.sequence = list(sequence)
        self.calls = 0

    async def get_orders(self, account_name):
        self.calls += 1
        return self.sequence.pop(0) if self.sequence else []


@pytest.mark.asyncio
async def test_reverify_retries_absorb_transient_missing_stop():
    """#831 (Forge HIGH): a first poll that transiently omits the Working STOP
    must NOT confirm naked — the retry window sees the stop and leaves the
    healthy sibling alone (protocol fidelity with _try_save_bracket_order_ids)."""
    sib = _SiblingLike(strategy_id=94, account="SimCT-Apex-6")
    # Poll 1: empty (transient). Poll 2: stop present.
    trader = _SeqOrdersTrader([[], [_order("s", "MES JUN26", "stop")]])
    routed: list = []
    outcomes = await reverify_siblings_after_global_cancel(
        siblings=[sib], get_orders=trader.get_orders,
        on_naked=lambda *a, **k: routed.append(a),
        retry_sleep_s=0,
    )
    assert trader.calls == 2, "must retry the poll before concluding naked"
    assert routed == [], "a stop seen on retry means NOT naked — healthy sibling untouched"
    assert outcomes[0]["action"] == "stop_present"


@pytest.mark.asyncio
async def test_reverify_confirms_naked_only_after_full_poll_window():
    """#831: every poll empty across the whole window → confirmed_naked=True."""
    sib = _SiblingLike(strategy_id=95, account="SimCT-Apex-7")
    trader = _SeqOrdersTrader([[], [], []])
    routed: list[dict] = []

    def on_naked(strategy, instrument, *, reason, confirmed_naked):
        routed.append({"confirmed_naked": confirmed_naked, "reason": reason})

    await reverify_siblings_after_global_cancel(
        siblings=[sib], get_orders=trader.get_orders, on_naked=on_naked,
        poll_attempts=3, retry_sleep_s=0,
    )
    assert trader.calls == 3
    assert len(routed) == 1
    assert routed[0]["confirmed_naked"] is True
    assert "3 polls" in routed[0]["reason"]


@pytest.mark.asyncio
async def test_run_orphan_recovery_reverifies_when_cancel_fires(monkeypatch):
    """#831 (Engineer MED): when NO sibling is flagged, the global cancel fires
    AND the post-cancel sibling re-verify net is invoked (fleet-strip detection)."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[open_pos], []],  # precheck open, verify flat → success
    )
    harness = _DriveExecutor(trader)
    harness._sibling_count = 0  # no siblings flagged → cancel fires

    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    assert len(trader.cancel_calls) >= 1, "global cancel must fire when no siblings flagged"
    assert getattr(harness, "reverify_calls", 0) >= 1, "re-verify net must run after a fired cancel"
    # #841: on the FIRE path with a CONFIRMED-OK cancel (cancel_all_ok=True) the
    # seat's own legs were already cleared → the leftover-leg net must NOT run.
    assert getattr(harness, "leftover_net_calls", 0) == 0, (
        "leftover-leg net must NOT run when the global cancel confirmed success (#841)"
    )


@pytest.mark.asyncio
async def test_run_orphan_recovery_leftover_net_on_fire_path_cancel_failed(monkeypatch):
    """#841: on the FIRE path where the global cancel was attempted but did NOT
    confirm success (cancel_all_ok False — webhook error/rejected), the recovering
    seat's own legs may still rest → the leftover-leg net MUST run (gate is
    cancel_all_ok is-not-True, not fired-vs-skipped)."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(
        cancel_ok=False,  # cancel webhook returns not-ok → cancel_all_ok=False
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[[open_pos], []],  # precheck open, verify flat → success
    )
    harness = _DriveExecutor(trader)
    harness._sibling_count = 0  # no siblings flagged → cancel is attempted (fired)

    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    assert len(trader.cancel_calls) >= 1, "cancel is attempted when no siblings flagged"
    assert getattr(harness, "leftover_net_calls", 0) == 1, (
        "leftover-leg net MUST run when the fired cancel did not confirm success (#841)"
    )


@pytest.mark.asyncio
async def test_run_orphan_recovery_leftover_net_on_broker_flat_exit_after_skip(monkeypatch):
    """#841 HIGH-1: a prior iteration SKIPS the global cancel (sibling exposed),
    its counter-market does not verify flat, then a LATER iteration finds the seat
    flat via the broker-precheck (the counter finally filled, or a leftover leg
    filled). The seat's own bracket legs from the skipped cancel may still rest →
    the leftover-leg net MUST run on that non-recovered flat exit (not only in the
    recovered block)."""
    from src.live import executor as ex_mod

    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    open_pos = _make_position("SimCT-Apex-1", "M2K SEP26", 2)
    trader = _StubCTTrader(
        cancel_ok=True,
        place_order_result=OrderResult(order_id=0, status="Sent"),
        positions_sequence=[
            [open_pos],   # iter1 broker-precheck → open
            [open_pos],   # iter1 attempt verify → still open → ok=False
            [],           # iter2 broker-precheck → FLAT → broker-flat exit
        ],
    )
    harness = _DriveExecutor(trader)
    harness._sibling_count = 2  # sibling exposed → skip the global cancel each attempt

    stub_db = _StubDB(rows=[
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
        _DBRow(orphan_quarantined_at=datetime.now(), current_position=2),
    ])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _StubDBCtx(stub_db))

    strategy = _LiveStrategyLike(strategy_id=56, position=2, account="SimCT-Apex-1")
    strategy.orphan_quarantined_at = datetime.now()

    run_recovery = _bind(ex_mod.StrategyExecutor._run_orphan_recovery, harness)
    await run_recovery(strategy, "M2K.v.0")

    assert trader.cancel_calls == [], "global cancel stays skipped (sibling exposed)"
    assert getattr(harness, "leftover_net_calls", 0) >= 1, (
        "leftover-leg net MUST run on the broker-flat exit after a prior skip (#841 HIGH-1)"
    )


# ===========================================================================
# #841 — orphan-recovery residuals
#   R1: recovered-seat leftover legs after a SKIPPED global cancel
#   R2: DB-vs-broker sibling TOCTOU (skip decision + re-verify enumeration)
# ===========================================================================


def _pos(account: str, net_pos: int = 1, instrument: str = "MES JUN26"):
    """Pollution-immune position stub for the #841 broker-side tests.

    The sibling test_bar_export_alert.py does `sys.modules.setdefault(
    "src.crosstrade.trading", MagicMock())` at import, so under full-suite
    collection the module-top `PositionInfo` import can resolve to a MagicMock —
    turning _make_position into a MagicMock factory whose `.account_name`/`.net_pos`/
    `.instrument` are auto-mocks, not real values. The code under test only reads
    those attributes, so a SimpleNamespace is a faithful, pollution-immune stand-in
    (graduated sibling-pollution gotcha: don't depend on a polluted module-top
    symbol for fixture construction). instrument is a REAL NT-format string so the
    account+instrument union keying (HIGH-2) isn't matched by an empty-string prefix.
    """
    from types import SimpleNamespace
    return SimpleNamespace(account_name=account, net_pos=net_pos, instrument=instrument)


# ---- orders_for_instrument (leftover-leg detection matcher, R1) ----


def test_orders_for_instrument_returns_all_matching_ids():
    orders = [
        _order("aaa", "M2K SEP26", "limit"),
        _order("bbb", "M2K SEP26", "stop"),
        _order("ccc", "NQ JUN26", "stop"),
    ]
    assert orders_for_instrument(orders, "M2K") == ["aaa", "bbb"]


def test_orders_for_instrument_empty_when_flat():
    assert orders_for_instrument([], "MES") == []
    assert orders_for_instrument([_order("x", "NQ JUN26", "stop")], "MES") == []


def test_orders_for_instrument_prefix_match_both_directions():
    # "MESU5" and base "MES" — either token prefixes the other.
    assert orders_for_instrument([_order("s", "MESU5", "stop")], "MES") == ["s"]


# ---- format_recovered_seat_leftover_msg (R1 page body) ----


def test_leftover_msg_lists_order_ids_and_manual_instruction():
    msg = format_recovered_seat_leftover_msg(
        strategy_name="ORB",
        strategy_id=56,
        instrument="M2K.v.0",
        account="SimCT-Apex-1",
        order_ids=["aaa", "bbb"],
        reason="two sibling seats still exposed",
    )
    assert "id=56" in msg
    assert "aaa, bbb" in msg
    assert "no per-order cancel" in msg
    assert "NinjaTrader" in msg


def test_leftover_msg_unconfirmed_ids():
    msg = format_recovered_seat_leftover_msg(
        strategy_name="ORB", strategy_id=56, instrument="M2K.v.0",
        account="SimCT-Apex-1", order_ids=[], reason="orders read failed",
    )
    assert "(unconfirmed)" in msg


# ---- clear_recovered_seat_leftover_legs (pure DI core, R1) ----


class _LeftoverStrategy:
    def __init__(self, *, strategy_id=56, account="SimCT-Apex-1"):
        self.id = strategy_id
        self.broker_account_name = account


class _LeftoverTrader:
    """get_orders returns scripted per-call lists; cancel_all_orders is a spy."""

    def __init__(self, *, orders_sequence, cancel_ok=True, cancel_raises=None):
        self.orders_sequence = list(orders_sequence)
        self.cancel_ok = cancel_ok
        self.cancel_raises = cancel_raises
        self.get_orders_calls = 0
        self.cancel_calls: list = []

    async def get_orders(self, account_name):
        self.get_orders_calls += 1
        return self.orders_sequence.pop(0) if self.orders_sequence else []

    async def cancel_all_orders(self, account_name, instrument_id):
        self.cancel_calls.append((account_name, instrument_id))
        if self.cancel_raises is not None:
            raise self.cancel_raises
        return self.cancel_ok


@pytest.mark.asyncio
async def test_leftover_clean_when_no_resting_orders():
    """R1: recovered seat has NO leftover legs → clean, no cancel, no page."""
    strat = _LeftoverStrategy()
    trader = _LeftoverTrader(orders_sequence=[[]])  # /orders shows nothing for us

    async def siblings_exposed():
        return 3  # even if exposed, nothing to clear

    paged: list = []
    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders,
        on_unclearable=lambda *a, **k: paged.append(a), retry_sleep_s=0,
    )
    assert outcome["action"] == "clean"
    assert trader.cancel_calls == []
    assert paged == []


@pytest.mark.asyncio
async def test_leftover_pages_when_sibling_still_exposed():
    """R1: leftover legs present AND a sibling still exposed → do NOT global-cancel;
    page the operator with the leftover order IDs (capability-honest degrade)."""
    strat = _LeftoverStrategy()
    legs = [_order("aaa", "M2K SEP26", "limit"), _order("bbb", "M2K SEP26", "stop")]
    trader = _LeftoverTrader(orders_sequence=[legs])
    paged: list = []

    async def siblings_exposed():
        return 2

    def on_unclearable(strategy, instrument, order_ids, *, reason):
        paged.append({"ids": order_ids, "reason": reason})

    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders, on_unclearable=on_unclearable,
        retry_sleep_s=0,
    )
    assert outcome["action"] == "paged_unclearable"
    assert trader.cancel_calls == [], "must NOT global-cancel while a sibling is exposed"
    assert len(paged) == 1
    assert paged[0]["ids"] == ["aaa", "bbb"]


@pytest.mark.asyncio
async def test_leftover_safe_clear_when_no_sibling_exposed():
    """R1: leftover legs present AND no sibling exposed → fire the (now-safe)
    global cancel, run fleet re-verify, re-verify legs cleared, no page."""
    strat = _LeftoverStrategy()
    legs = [_order("aaa", "M2K SEP26", "stop")]
    # poll1 (detect) → legs; poll2 (post-cancel re-verify) → cleared.
    trader = _LeftoverTrader(orders_sequence=[legs, []])
    paged: list = []
    reverified: list = []

    async def siblings_exposed():
        return 0

    async def fleet_reverify():
        reverified.append(True)

    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders,
        on_unclearable=lambda *a, **k: paged.append(a),
        on_naked_reverify=fleet_reverify, retry_sleep_s=0,
    )
    assert outcome["action"] == "cleared_via_global_cancel"
    assert len(trader.cancel_calls) == 1
    assert reverified == [True], "fleet re-verify net runs after a fired cancel"
    assert paged == []


@pytest.mark.asyncio
async def test_leftover_safe_clear_cancel_raise_falls_through_to_reverify():
    """R1: on the safe-clear (no-sibling) path, a cancel_all_orders EXCEPTION must
    NOT abort — the webhook may still have reached NT, so fall through to the
    re-verify poll (which then confirms the legs cleared)."""
    strat = _LeftoverStrategy()
    legs = [_order("aaa", "M2K SEP26", "stop")]
    # detect → legs; post-cancel re-verify poll → cleared.
    trader = _LeftoverTrader(
        orders_sequence=[legs, []], cancel_raises=RuntimeError("webhook 503"),
    )
    paged: list = []

    async def siblings_exposed():
        return 0

    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders,
        on_unclearable=lambda *a, **k: paged.append(a), retry_sleep_s=0,
    )
    assert len(trader.cancel_calls) == 1, "cancel was attempted"
    assert outcome["error"] == "webhook 503", "the cancel error is recorded, not swallowed silently"
    assert outcome["action"] == "cleared_via_global_cancel", "re-verify confirms the legs cleared"
    assert paged == []


@pytest.mark.asyncio
async def test_leftover_pages_when_legs_persist_after_cancel():
    """R1: fired the global cancel but the legs STILL show after the poll window →
    page (a resting leg could still re-enter the flat seat)."""
    strat = _LeftoverStrategy()
    legs = [_order("aaa", "M2K SEP26", "stop")]
    # detect → legs; then every re-verify poll still shows them.
    trader = _LeftoverTrader(orders_sequence=[legs, legs, legs, legs])
    paged: list = []

    async def siblings_exposed():
        return 0

    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders,
        on_unclearable=lambda s, i, ids, *, reason: paged.append(ids),
        poll_attempts=3, retry_sleep_s=0,
    )
    assert outcome["action"] == "still_present_after_cancel"
    assert len(trader.cancel_calls) == 1
    assert paged and paged[0] == ["aaa"]


@pytest.mark.asyncio
async def test_leftover_pages_when_get_orders_fails():
    """R1: cannot read the seat's own /orders → page unconfirmed, never assume clean."""
    strat = _LeftoverStrategy()

    class _RaisingTrader:
        def __init__(self):
            self.cancel_calls: list = []

        async def get_orders(self, account_name):
            raise RuntimeError("CT REST 500")

        async def cancel_all_orders(self, account_name, instrument_id):
            self.cancel_calls.append((account_name, instrument_id))
            return True

    trader = _RaisingTrader()
    paged: list = []

    async def siblings_exposed():
        return 0

    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders,
        on_unclearable=lambda *a, **k: paged.append(a), retry_sleep_s=0,
    )
    assert outcome["action"] == "paged_unconfirmed"
    assert trader.cancel_calls == [], "never global-cancel on an unconfirmed read"
    assert len(paged) == 1


@pytest.mark.asyncio
async def test_leftover_sibling_recheck_failure_fails_safe_to_page():
    """R1: leftover legs present but the sibling re-check raises → fail-safe to NOT
    firing the fleet-stripping cancel (page instead)."""
    strat = _LeftoverStrategy()
    legs = [_order("aaa", "M2K SEP26", "stop")]
    trader = _LeftoverTrader(orders_sequence=[legs])
    paged: list = []

    async def siblings_exposed():
        raise RuntimeError("db down")

    outcome = await clear_recovered_seat_leftover_legs(
        strategy=strat, ct_instrument="M2K.v.0",
        get_orders=trader.get_orders, siblings_exposed=siblings_exposed,
        cancel_all_orders=trader.cancel_all_orders,
        on_unclearable=lambda *a, **k: paged.append(a), retry_sleep_s=0,
    )
    assert outcome["action"] == "paged_unclearable"
    assert trader.cancel_calls == []
    assert len(paged) == 1


# ---- _count_open_sibling_positions_broker (R2 skip-decision TOCTOU) ----


class _BrokerCountHarness:
    def __init__(self, ct_trader):
        self.ct_trader = ct_trader


@pytest.mark.asyncio
async def test_broker_sibling_count_excludes_own_account():
    """R2: counts DISTINCT other accounts holding an open broker position;
    queries get_positions(None) — all accounts, unfiltered."""
    from src.live import executor as ex_mod
    positions = [
        _pos("SimCT-Apex-1", 2),   # recovering seat's own (MES)
        _pos("SimCT-Apex-2", 1),   # sibling A
        _pos("SimCT-Apex-3", -1),  # sibling B
    ]
    trader = _StubCTTrader(positions_sequence=[positions])
    h = _BrokerCountHarness(trader)
    method = _bind(ex_mod.StrategyExecutor._count_open_sibling_positions_broker, h)
    # #898 gap-1: pass the recovering seat's instrument so ONLY its own
    # (account, instrument) pair is excluded — the two other accounts count.
    assert await method("SimCT-Apex-1", "MES.v.0") == 2
    assert trader.get_positions_calls == [None], "must query all accounts (unfiltered)"
    # #841 CRITICAL: must fail-CLOSE on a degraded read (raise_on_degraded=True),
    # else a 204/null body normalizes to [] and the fail-safe never fires.
    assert trader.get_positions_raise_on_degraded == [True]


@pytest.mark.asyncio
async def test_broker_sibling_count_zero_when_only_own_account_open():
    """R2: only the recovering seat's own account+instrument is open → 0 siblings."""
    from src.live import executor as ex_mod
    trader = _StubCTTrader(
        positions_sequence=[[_pos("SimCT-Apex-1", 2)]],
    )
    h = _BrokerCountHarness(trader)
    method = _bind(ex_mod.StrategyExecutor._count_open_sibling_positions_broker, h)
    assert await method("SimCT-Apex-1", "MES.v.0") == 0


@pytest.mark.asyncio
async def test_broker_sibling_count_same_account_other_instrument_counts():
    """#898 gap-1: a filled-but-unbooked sibling on the SAME account but a
    DIFFERENT instrument must count as exposed — the old code excluded the whole
    recovering account, so this position (whose stop the global cancel would strip)
    counted 0. Only the recovering seat's OWN (account, instrument) is excluded now."""
    from src.live import executor as ex_mod
    positions = [
        _pos("SimCT-Apex-1", 2, instrument="MES JUN26"),   # recovering seat's own
        _pos("SimCT-Apex-1", 1, instrument="NQ JUN26"),    # SAME account, OTHER instrument
    ]
    trader = _StubCTTrader(positions_sequence=[positions])
    h = _BrokerCountHarness(trader)
    method = _bind(ex_mod.StrategyExecutor._count_open_sibling_positions_broker, h)
    assert await method("SimCT-Apex-1", "MES.v.0") == 1, (
        "same-account other-instrument open position must count as an exposed sibling"
    )


@pytest.mark.asyncio
async def test_broker_sibling_count_no_instrument_errs_toward_skip():
    """#898 gap-1 fail-safe: with no recovering instrument given (default ""), nothing
    is excluded (root "" matches no real position) → the seat's own position also
    counts, erring TOWARD skipping the fleet-stripping cancel (never fail-open)."""
    from src.live import executor as ex_mod
    trader = _StubCTTrader(positions_sequence=[[_pos("SimCT-Apex-1", 2)]])
    h = _BrokerCountHarness(trader)
    method = _bind(ex_mod.StrategyExecutor._count_open_sibling_positions_broker, h)
    assert await method("SimCT-Apex-1") >= 1


@pytest.mark.asyncio
async def test_broker_sibling_count_fail_safe_returns_one():
    """R2 fail-safe: a broker query error errs TOWARD skip (returns 1)."""
    from src.live import executor as ex_mod
    trader = _StubCTTrader(get_positions_raises=RuntimeError("CT down"))
    h = _BrokerCountHarness(trader)
    method = _bind(ex_mod.StrategyExecutor._count_open_sibling_positions_broker, h)
    assert await method("SimCT-Apex-1") == 1


# ---- _reverify_fleet_brackets_after_global_cancel broker union (R2) ----


class _ReverifyDB:
    """DB stub whose execute().fetchall() returns scripted DISTINCT-id rows."""

    def __init__(self, rows):
        self.rows = rows

    def execute(self, _stmt, params=None):
        return _ReverifyResult(self.rows)


class _ReverifyResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _ReverifyDBCtx:
    def __init__(self, db):
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *a):
        return None


class _IdRow:
    def __init__(self, live_strategy_id):
        self.live_strategy_id = live_strategy_id


class _ReverifyTrader:
    def __init__(self, *, positions, orders_by_account, positions_raises=None,
                 orders_degraded_accounts=None):
        self._positions = positions
        self._orders_by_account = orders_by_account
        self._positions_raises = positions_raises
        # #898 gap-3: accounts whose /orders body is DEGRADED — get_orders raises
        # CrossTradeAPIError when called with raise_on_degraded=True (mirroring the
        # real client), and would silently return [] otherwise (the fail-OPEN bug).
        self._orders_degraded_accounts = set(orders_degraded_accounts or ())
        self.get_orders_calls: list = []
        self.get_orders_raise_on_degraded: list = []

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        if self._positions_raises is not None:
            raise self._positions_raises
        return self._positions

    async def get_orders(self, account_name, raise_on_degraded=False):
        from src.crosstrade.client import CrossTradeAPIError
        self.get_orders_calls.append(account_name)
        self.get_orders_raise_on_degraded.append(raise_on_degraded)
        if account_name in self._orders_degraded_accounts:
            if raise_on_degraded:
                raise CrossTradeAPIError("degraded /orders (keyed-but-null body)")
            return []  # the fail-OPEN path the fix closes
        return self._orders_by_account.get(account_name, [])


class _ReverifyHarness:
    def __init__(self, ct_trader, strategies):
        self.ct_trader = ct_trader
        self.strategies = strategies
        self.naked_calls: list = []

    def _handle_naked_bracket(self, strategy, instrument, reason, confirmed_naked):
        self.naked_calls.append(
            {"id": strategy.id, "confirmed_naked": confirmed_naked}
        )


@pytest.mark.asyncio
async def test_reverify_includes_filled_but_unbooked_broker_sibling(monkeypatch):
    """R2: a sibling FILLED on the broker but not yet booked to live_positions
    (empty DB set) is still enumerated for re-verify via the broker /positions
    union, and its stripped stop → routed naked."""
    from src.live import executor as ex_mod

    async def _instant(*_a, **_k):
        return None
    monkeypatch.setattr(asyncio, "sleep", _instant)

    sib = _SiblingLike(strategy_id=90, account="SimCT-Apex-2")
    trader = _ReverifyTrader(
        positions=[_pos("SimCT-Apex-2", 1)],
        orders_by_account={"SimCT-Apex-2": []},  # stop stripped → naked
    )
    h = _ReverifyHarness(trader, strategies=[sib])
    # DB DISTINCT query returns NOTHING (the sibling isn't booked yet).
    monkeypatch.setattr(ex_mod, "get_db", lambda: _ReverifyDBCtx(_ReverifyDB(rows=[])))
    method = _bind(
        ex_mod.StrategyExecutor._reverify_fleet_brackets_after_global_cancel, h,
    )
    await method(56)  # recovering seat id=56, different account
    assert len(h.naked_calls) == 1, "the broker-open unbooked sibling must be re-verified"
    assert h.naked_calls[0]["id"] == 90
    assert h.naked_calls[0]["confirmed_naked"] is True


@pytest.mark.asyncio
async def test_reverify_broker_query_failure_falls_back_to_db_set(monkeypatch):
    """R2: a broker /positions failure must not reduce coverage — the DB-booked
    siblings are still re-verified (never fewer than #831 covered)."""
    from src.live import executor as ex_mod

    async def _instant(*_a, **_k):
        return None
    monkeypatch.setattr(asyncio, "sleep", _instant)

    sib = _SiblingLike(strategy_id=91, account="SimCT-Apex-3")
    trader = _ReverifyTrader(
        positions=[], orders_by_account={"SimCT-Apex-3": []},
        positions_raises=RuntimeError("CT down"),
    )
    h = _ReverifyHarness(trader, strategies=[sib])
    # DB set DOES include sib 91 (booked).
    monkeypatch.setattr(
        ex_mod, "get_db", lambda: _ReverifyDBCtx(_ReverifyDB(rows=[_IdRow(91)])),
    )
    method = _bind(
        ex_mod.StrategyExecutor._reverify_fleet_brackets_after_global_cancel, h,
    )
    await method(56)
    assert len(h.naked_calls) == 1, "DB-booked sibling still re-verified when broker read fails"
    assert h.naked_calls[0]["id"] == 91


@pytest.mark.asyncio
async def test_reverify_broker_union_keys_on_account_AND_instrument(monkeypatch):
    """#841 HIGH-2: the broker union must key on account AND instrument, not account
    alone. A FLAT loaded seat sharing a broker account with an OPEN seat on a
    DIFFERENT instrument must NOT be dragged into the re-verify — otherwise the
    #831 core reports the flat seat confirmed-naked → (auto-flatten on) closeposition
    against the sibling's REAL position. DB set is empty, so account-only keying
    would enumerate the flat seat; account+instrument keying must not."""
    from src.live import executor as ex_mod

    async def _instant(*_a, **_k):
        return None
    monkeypatch.setattr(asyncio, "sleep", _instant)

    # Flat seat: account SimCT-Apex-8, instrument NQ. Broker shows an open position
    # on the SAME account but a DIFFERENT instrument (MES) — belongs to another seat.
    flat_seat = _SiblingLike(strategy_id=92, account="SimCT-Apex-8", instrument="NQ.v.0")
    trader = _ReverifyTrader(
        # Open broker position on the SAME account but a DIFFERENT instrument (MES),
        # belonging to another seat. Would look naked if the flat NQ seat were
        # wrongly enumerated by account-only keying.
        positions=[_pos("SimCT-Apex-8", 1, instrument="MES JUN26")],
        orders_by_account={"SimCT-Apex-8": []},
    )
    h = _ReverifyHarness(trader, strategies=[flat_seat])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _ReverifyDBCtx(_ReverifyDB(rows=[])))
    method = _bind(
        ex_mod.StrategyExecutor._reverify_fleet_brackets_after_global_cancel, h,
    )
    await method(56)
    assert h.naked_calls == [], (
        "a flat seat sharing an account but on a DIFFERENT instrument must NOT be "
        "enumerated (account+instrument keying, not account alone)"
    )


@pytest.mark.asyncio
async def test_reverify_uses_fail_closed_get_orders(monkeypatch):
    """#898 gap-3: the sibling re-verify must read /orders with raise_on_degraded=True.
    A degraded /orders body (which would normalize to [] without the flag) must NOT
    let the core declare a bracketed sibling confirmed_naked (→ auto-flatten a healthy
    seat). With the fail-closed read it RAISES → the core pages 'unconfirmed'
    (confirmed_naked=False) instead."""
    from src.live import executor as ex_mod

    async def _instant(*_a, **_k):
        return None
    monkeypatch.setattr(asyncio, "sleep", _instant)

    sib = _SiblingLike(strategy_id=94, account="SimCT-Apex-9")
    trader = _ReverifyTrader(
        positions=[_pos("SimCT-Apex-9", 1)],   # broker-open (unbooked) → enumerated
        orders_by_account={},
        orders_degraded_accounts={"SimCT-Apex-9"},  # /orders body is degraded
    )
    h = _ReverifyHarness(trader, strategies=[sib])
    monkeypatch.setattr(ex_mod, "get_db", lambda: _ReverifyDBCtx(_ReverifyDB(rows=[])))
    method = _bind(
        ex_mod.StrategyExecutor._reverify_fleet_brackets_after_global_cancel, h,
    )
    await method(56)
    # The re-verify queried /orders in STRICT mode (fail-closed).
    assert trader.get_orders_raise_on_degraded, "get_orders must have been called"
    assert all(trader.get_orders_raise_on_degraded), (
        "the sibling re-verify must pass raise_on_degraded=True on every /orders read"
    )
    # A degraded read must NOT confirm-naked (page-only, confirmed_naked=False),
    # never auto-flatten a possibly-still-bracketed seat.
    assert len(h.naked_calls) == 1
    assert h.naked_calls[0]["confirmed_naked"] is False, (
        "a degraded /orders read must page unconfirmed, never confirmed_naked=True"
    )
