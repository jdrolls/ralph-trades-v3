#!/usr/bin/env python3
"""Executor-level regression for #832 (H1): a degraded CrossTrade /positions
read must NOT be treated as "confirmed flat".

Two money-path consumers used to fail OPEN on a silently-degraded /positions
body (204 / empty / {success:false} normalized to [] by client.get_positions):

  1. _check_fills_crosstrade exit-detection: position-absence booked a
     *computed* bracket exit and zeroed current_position while the broker still
     held the position — double-exposure until the 300s reconcile, and the seat
     freed to re-enter at double size.
  2. _flatten_with_verify: a silent [] read counted as "verified flat", so a
     flatten that never happened reported success.

Fix: every consumer whose [] means "confirmed flat" now passes
raise_on_degraded=True (a degraded body RAISES instead of reading flat), and the
exit-detection path additionally requires a two-read confirmation (mirroring the
reconcile path) before booking any bracket exit. A genuinely-flat (valid empty)
read must still work.

These bind the real StrategyExecutor methods to a minimal harness (the pattern
used by test_flatten_recovery.py) so the production code path is exercised
without IBKR / Tradovate / Postgres. Imports httpx via the crosstrade client ->
run on the real engine venv.

Run:  python3 -m pytest engine/tests/test_832_degraded_positions_fail_closed.py
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.crosstrade.client import CrossTradeAPIError
from src.crosstrade.trading import PositionInfo
from src.live import executor as ex_mod
from src.live.executor import _EXIT_KIND_BRACKET

_DEGRADED = "DEGRADED"


class _ScriptedCT:
    """CrossTrade trader stub honoring the real raise_on_degraded contract.

    outcomes is a per-call script: a list[PositionInfo] is returned as-is; the
    sentinel _DEGRADED reproduces a malformed body — it RAISES CrossTradeAPIError
    when the caller passed raise_on_degraded=True (money-path callers), else
    normalizes to [] (legacy default).
    """

    def __init__(self, outcomes, *, flatten_result=True, flatten_error=None):
        self.outcomes = list(outcomes)
        self.calls: list[bool] = []
        self.flatten_calls: list[tuple[str, str]] = []
        self.flatten_result = flatten_result
        self.flatten_error = flatten_error
        self.executions = []
        self.orders = []

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        self.calls.append(raise_on_degraded)
        out = self.outcomes.pop(0) if self.outcomes else []
        if out == _DEGRADED:
            if raise_on_degraded:
                raise CrossTradeAPIError("malformed /positions response (test)")
            return []
        return out

    async def flatten_position(self, account, instrument):
        self.flatten_calls.append((account, instrument))
        if self.flatten_error is not None:
            raise self.flatten_error
        if self.flatten_result:
            self.executions = [{
                "account": account,
                "instrument": "MES SEP26",
                "marketPosition": "Short",
                "isExit": True,
                "quantity": 2,
                "price": 100.0,
                "orderId": "native-close-1",
                "epoch": int(datetime.now(timezone.utc).timestamp() * 1000),
            }]
        return self.flatten_result

    async def get_executions(self, account_name=None, *, raise_on_degraded=False):
        assert raise_on_degraded
        return self.executions

    async def get_orders(self, account_name=None, *, raise_on_degraded=False):
        assert raise_on_degraded
        return self.orders


def _pos(account="SimCT-Apex-1", instrument="MES SEP26", net_pos=2):
    return PositionInfo(
        account_name=account, instrument=instrument, net_pos=net_pos,
        avg_price=100.0, unrealized_pnl=0.0,
    )


class _Strategy:
    def __init__(self, *, strategy_id=56, position=2, account="SimCT-Apex-1",
                 instrument="MES.v.0"):
        self.id = strategy_id
        self.current_position = position
        self.broker_account_name = account
        self.live_instrument_id = instrument
        self.instrument_id = instrument
        self.session = None
        self.follower_accounts = None


class _ExitHarness:
    """Surface for StrategyExecutor._check_fills_crosstrade exit-detection loop."""

    def __init__(self, ct_trader, strategy):
        self.ct_trader = ct_trader
        self.strategies = [strategy]
        self._pending_orders = []
        self._flatten_pending = set()
        self.md_feed = MagicMock()
        empty_bars = MagicMock()
        empty_bars.empty = True
        self.md_feed.get_bars.return_value = empty_bars
        self.close_position_calls: list = []
        self.save_state_calls: list = []
        self._last_mismatch_alert_sent: dict = {}
        self.fake_now = datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc)
        self.closed_market_alerts: list = []
        self.reconcile_alerts: list = []
        self.fake_market_open = True
        self.fake_market_status = "auto"
        self.native_exit_fill_price = 0.0
        self.spans_market_closure = False

    def _compute_bracket_exit_price(self, strategy, ibkr_close):
        return (100.0, "test_bracket")  # positive so the booking path is exercised

    def _close_position(self, strategy, exit_price, exit_kind, verified_exit_fill_price=None):
        self.close_position_calls.append((strategy.id, exit_price, exit_kind))
        strategy.current_position = 0
        return True

    def _save_strategy_state(self, strategy):
        self.save_state_calls.append(strategy.id)

    async def _update_position_prices(self):
        return None

    def _market_safety_now(self):
        return self.fake_now

    def _is_cme_market_open(self, now=None, instrument=None):
        return self.fake_market_open

    def _cme_market_open_status(self, now=None, instrument=None):
        if self.fake_market_status == "auto":
            return self.fake_market_open
        return self.fake_market_status

    async def _notify_flatten_deadline_missed(self, *args):
        self.closed_market_alerts.append(args)

    async def _notify_reconcile_mismatch(self, *args, **_kwargs):
        self.reconcile_alerts.append(args)

    async def _defer_flat_confirmation_when_market_closed(self, *args):
        return await ex_mod.StrategyExecutor._defer_flat_confirmation_when_market_closed(
            self, *args,
        )

    def _open_position_spans_market_closure(self, strategy, instrument, now):
        return self.spans_market_closure

    def _read_oco_double_fill_evidence_bounded(self, strategy_id, account):
        return {}  # #2186: no durable OCO double-fill evidence on this ledger row

    def _lookup_native_exit_fill_for_open_position(self, strategy, instrument):
        return self.native_exit_fill_price

def _bind(method, harness):
    return method.__get__(harness, type(harness))


def _run_exit_check(harness, monkeypatch):
    # Zero the confirmation sleep so the two-read protocol runs instantly.
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    check = _bind(ex_mod.StrategyExecutor._check_fills_crosstrade, harness)
    asyncio.run(check())


# ---------------------------------------------------------------------------
# Exit-detection: the phantom-exit bug
# ---------------------------------------------------------------------------


def test_genuine_flat_still_books_exit(monkeypatch):
    """Two confirming empty reads (real TP/SL fill) → exit booked as before."""
    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[], []])  # first read flat, confirm read flat
    harness = _ExitHarness(ct, strategy)
    harness.native_exit_fill_price = 100.25
    _run_exit_check(harness, monkeypatch)

    assert len(harness.close_position_calls) == 1, "genuine flat must still book the exit"
    assert harness.close_position_calls[0][2] == _EXIT_KIND_BRACKET
    assert strategy.current_position == 0
    # Both reads must have been strict (fail-closed on degraded).
    assert ct.calls == [True, True]


def test_sunday_closed_market_flat_preserves_position_without_exit_fill(monkeypatch):
    """A valid empty snapshot during the Sunday closure is not an exit fill."""
    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ExitHarness(ct, strategy)
    harness.fake_now = datetime(2026, 9, 27, 9, 1, tzinfo=timezone.utc)
    harness.fake_market_open = False
    _run_exit_check(harness, monkeypatch)

    assert ct.calls == [True, True]
    assert harness.close_position_calls == []
    assert strategy.current_position == 1
    assert len(harness.closed_market_alerts) == 1
    assert harness.reconcile_alerts == []


def test_market_open_flat_still_books_exit(monkeypatch):
    """The Monday market-open path books once exact native fill is available."""
    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ExitHarness(ct, strategy)
    harness.fake_now = datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc)
    harness.native_exit_fill_price = 20_510.25
    _run_exit_check(harness, monkeypatch)

    assert len(harness.close_position_calls) == 1
    assert strategy.current_position == 0
    assert harness.closed_market_alerts == []


def test_market_open_partial_empty_snapshots_without_native_fill_preserve_position(monkeypatch):
    """Two valid but potentially partial snapshots cannot book a bar-price close."""
    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ExitHarness(ct, strategy)
    harness.fake_now = datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc)
    _run_exit_check(harness, monkeypatch)

    assert harness.close_position_calls == []
    assert strategy.current_position == 1
    assert harness.closed_market_alerts == []
    assert len(harness.reconcile_alerts) == 1
    assert harness.reconcile_alerts[0][2:] == (1, 0)


def test_market_open_flat_confirmation_retries_until_native_feed_arrives():
    """A healthy but delayed native feed can settle the same broker-flat state later."""
    strategy = _Strategy(position=1, instrument="NQ.v.0")
    harness = _ExitHarness(_ScriptedCT([]), strategy)
    method = _bind(ex_mod.StrategyExecutor._defer_flat_confirmation_when_market_closed, harness)

    assert asyncio.run(method(strategy, "NQ.v.0", "test")) == (True, None)
    harness.fake_now += timedelta(seconds=31)
    harness.native_exit_fill_price = 20_510.25
    assert asyncio.run(method(strategy, "NQ.v.0", "test")) == (False, 20_510.25)


def test_unknown_calendar_alert_does_not_consume_later_closed_market_page():
    """Calendar uncertainty and a real closed-market miss have separate page keys."""
    strategy = _Strategy(position=1, instrument="NQ.v.0")
    harness = _ExitHarness(_ScriptedCT([]), strategy)
    harness.fake_market_status = None
    alerts = []

    async def record_alert(*args, **kwargs):
        alerts.append((args, kwargs))

    harness._notify_flatten_deadline_missed = record_alert
    method = _bind(ex_mod.StrategyExecutor._defer_flat_confirmation_when_market_closed, harness)
    assert asyncio.run(method(strategy, "NQ.v.0", "test")) == (True, None)
    assert alerts[0][1] == {"alert_class": "calendar_unavailable"}
    assert harness._closed_market_flat_alerted_dates[
        (strategy.id, "NQ.v.0", "calendar_unavailable")
    ] == harness.fake_now.date()
    assert not any(key[-1] == "closed_market" for key in harness._closed_market_flat_alerted_dates)

    harness.fake_now += timedelta(seconds=31)
    harness.fake_market_status = False
    assert asyncio.run(method(strategy, "NQ.v.0", "test")) == (True, None)
    assert alerts[1][1] == {}
    assert harness._closed_market_flat_alerted_dates[
        (strategy.id, "NQ.v.0", "closed_market")
    ] == harness.fake_now.date()


def test_calendar_unavailable_and_missed_deadline_use_distinct_durable_alert_keys(monkeypatch):
    from types import SimpleNamespace
    from src.live import _alert_dedup

    recorded_keys = []
    async def has_fired_once(alert_type, subject):
        recorded_keys.append((alert_type, subject))
        return False

    async def record_fired_once(alert_type, subject):
        return None

    monkeypatch.setattr(_alert_dedup, "has_fired_once", has_fired_once)
    monkeypatch.setattr(_alert_dedup, "record_fired_once", record_fired_once)
    monkeypatch.setattr(ex_mod, "record_fire", lambda *args, **kwargs: None)
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    async def send_telegram(_msg):
        return True

    ex._send_telegram = send_telegram
    strategy = SimpleNamespace(id=42, broker_account_name="SimRalph-4")
    notify = _bind(ex_mod.StrategyExecutor._notify_flatten_deadline_missed, ex)

    assert asyncio.run(notify(strategy, "NQ.v.0", "calendar unavailable", alert_class="calendar_unavailable"))
    assert asyncio.run(notify(strategy, "NQ.v.0", "missed actual close"))
    assert [key[0] for key in recorded_keys] == [
        "session_flatten_calendar_unavailable",
        "session_flatten_deadline_safety",
    ]
    assert recorded_keys[0][1] != recorded_keys[1][1]


def test_market_reopen_exact_native_fill_books_fill_price_after_restart(monkeypatch):
    """Monday can settle a Friday close from an anchored exact native fill."""
    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ExitHarness(ct, strategy)
    harness.fake_now = datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc)
    harness.spans_market_closure = True
    harness.native_exit_fill_price = 20_510.25
    _run_exit_check(harness, monkeypatch)

    assert harness.close_position_calls == [(strategy.id, 20_510.25, _EXIT_KIND_BRACKET)]
    assert strategy.current_position == 0


def test_degraded_first_read_books_no_phantom_exit(monkeypatch):
    """A degraded first read raises → position preserved, NO synthetic exit."""
    strategy = _Strategy(position=2)
    ct = _ScriptedCT([_DEGRADED])
    harness = _ExitHarness(ct, strategy)
    _run_exit_check(harness, monkeypatch)

    assert harness.close_position_calls == [], "degraded read must NOT book a phantom exit"
    assert strategy.current_position == 2, "position must be preserved on a degraded read"


def test_degraded_confirm_read_preserves_position(monkeypatch):
    """First read flat but confirm read degraded → do NOT book; preserve."""
    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[], _DEGRADED])
    harness = _ExitHarness(ct, strategy)
    _run_exit_check(harness, monkeypatch)

    assert harness.close_position_calls == []
    assert strategy.current_position == 2


def test_flat_then_reappears_on_confirm_is_retracted(monkeypatch):
    """CT-lag: first read flat, confirm shows the position → exit retracted."""
    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[], [_pos()]])
    harness = _ExitHarness(ct, strategy)
    _run_exit_check(harness, monkeypatch)

    assert harness.close_position_calls == [], "a reappearing position must not book an exit"
    assert strategy.current_position == 2


def test_position_still_open_first_read_no_exit(monkeypatch):
    """Baseline: broker still shows the position → no exit, no second read."""
    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[_pos()]])
    harness = _ExitHarness(ct, strategy)
    _run_exit_check(harness, monkeypatch)

    assert harness.close_position_calls == []
    assert strategy.current_position == 2
    assert ct.calls == [True], "still-open first read should not trigger a confirm read"


# ---------------------------------------------------------------------------
# Flatten-verify: the false-success bug
# ---------------------------------------------------------------------------


class _FlattenHarness:
    def __init__(self, ct_trader):
        self.ct_trader = ct_trader
        self._is_cme_market_open = lambda **_kwargs: True
        self._is_cme_exit_send_safe = lambda **_kwargs: True

        async def _no_deadline_alert(*_args, **_kwargs):
            return None
        self._notify_flatten_deadline_missed = _no_deadline_alert

    async def _session_close_has_native_exit_evidence(self, strategy, base_symbol, attempt_started):
        return 100.0

    def _claim_ambiguous_close_intent(self, strategy, instrument):
        self.close_intent_claimed = True
        return getattr(self, "claim_close_ok", True)

    def _clear_close_intent_if_no_open_ledger(self, strategy):
        self.close_intent_cleared = True
        return True


def _run_flatten_verify(ct, monkeypatch, tmp_path, *, claim_ok=True):
    monkeypatch.setenv("RALPH_FLATTEN_RETRY_LOG", str(tmp_path / "flatten_retry.log"))
    import src.live._flatten_recovery as fr
    fr._RETRY_LOGGER = None

    def _fake_get_db():
        db = MagicMock()

        def _execute(_statement, params):
            execution = next(
                (e for e in ct.executions if e["orderId"] == params.get("order_id")), None,
            )
            events = []
            if execution is not None:
                events.append(SimpleNamespace(
                    order_id=execution["orderId"],
                    order_action="Sell",
                    quantity=execution["quantity"],
                    nt_time=datetime.fromtimestamp(execution["epoch"] / 1000, tz=timezone.utc),
                    instrument=execution["instrument"],
                ))
            result = MagicMock()
            result.fetchall.return_value = events
            return result

        db.execute.side_effect = _execute
        context = MagicMock()
        context.__enter__.return_value = db
        context.__exit__.return_value = False
        return context

    monkeypatch.setattr(ex_mod, "get_db", _fake_get_db)
    harness = _FlattenHarness(ct)
    harness.claim_close_ok = claim_ok
    strategy = _Strategy(position=2)
    method = _bind(ex_mod.StrategyExecutor._flatten_with_verify, harness)
    return asyncio.run(method(strategy, "MES.v.0", retries=1, sleep_s=0))


def test_flatten_verify_genuine_flat_reports_success(monkeypatch, tmp_path):
    ct = _ScriptedCT([[]])  # valid empty → confirmed flat
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is True
    assert ct.calls == [True, True], "both post-fill flat reads must be strict"


def test_flatten_verify_rejects_working_exit_after_native_fill(monkeypatch, tmp_path):
    ct = _ScriptedCT([[]])
    ct.orders = [{
        "account": "SimCT-Apex-1", "instrument": "MES SEP26",
        "orderId": "working-stop", "remainingQuantity": 1,
    }]
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is False
    assert len(ct.flatten_calls) == 1


def test_flatten_verify_degraded_read_is_not_success(monkeypatch, tmp_path):
    """A degraded read must NOT report a flatten that never happened as success."""
    ct = _ScriptedCT([_DEGRADED])
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is False, (
        "degraded /positions must count as a verify FAILURE, not verified-flat"
    )


def test_flatten_verify_still_open_reports_failure(monkeypatch, tmp_path):
    ct = _ScriptedCT([[_pos()]])
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is False


def test_flatten_verify_does_not_treat_flat_snapshot_as_success_after_negative_ack(monkeypatch, tmp_path):
    """A false webhook result is not overridden by a later empty snapshot."""
    ct = _ScriptedCT([[]], flatten_result=False)
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is False
    assert len(ct.flatten_calls) == 1
    assert ct.calls == [], "unacknowledged close must fail closed before flat verification"


def test_flatten_verify_timeout_sends_once_and_never_books_flat_snapshot(monkeypatch, tmp_path):
    ct = _ScriptedCT([[]], flatten_error=TimeoutError("ack timeout"))
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is False
    assert len(ct.flatten_calls) == 1
    assert ct.calls == [], "unknown timeout outcome cannot be converted to a flat close"


def test_flatten_verify_refuses_send_when_intent_claim_is_not_durable(monkeypatch, tmp_path):
    ct = _ScriptedCT([[_pos()]])
    assert _run_flatten_verify(ct, monkeypatch, tmp_path, claim_ok=False) is False
    assert ct.flatten_calls == [], "closeposition must not send before durable intent commits"


def test_flatten_verify_ack_with_still_open_snapshot_never_resends(monkeypatch, tmp_path):
    ct = _ScriptedCT([[_pos()]], flatten_result=True)
    assert _run_flatten_verify(ct, monkeypatch, tmp_path) is False
    assert len(ct.flatten_calls) == 1, "legacy retries must not emit duplicate closeposition signals"
    assert ct.calls == [True]


def test_close_intent_and_quarantine_logs_redact_exception_payload(monkeypatch, caplog):
    secret = "https://broker.invalid/webhook?token=do-not-log"

    @contextmanager
    def failing_db(**_kwargs):
        raise RuntimeError(secret)
        yield  # pragma: no cover

    monkeypatch.setattr(ex_mod, "get_db_bounded", failing_db)
    monkeypatch.setattr(ex_mod, "get_db", failing_db)
    strategy = _Strategy(position=1)
    strategy.orphan_quarantined_at = None
    executor = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    executor._schedule_recovery_suppressed_page = MagicMock()

    assert executor._claim_ambiguous_close_intent(strategy, "NQ.v.0") is False
    executor.broker = "crosstrade"
    executor._quarantine_orphan(strategy, "NQ.v.0", suppress_recovery=True)

    assert secret not in caplog.text
    assert "close_intent_claim_failed" in caplog.text
    assert "orphan_quarantine_persist_failed" in caplog.text
    assert caplog.text.count("error_type=RuntimeError") == 2


# ---------------------------------------------------------------------------
# Reconcile first read: degraded body must preserve the position
# ---------------------------------------------------------------------------


class _ReconcileHarness:
    def __init__(self, ct_trader, strategy):
        self.ct_trader = ct_trader
        self.broker = "crosstrade"
        self.strategies = [strategy]
        self._last_mismatch_alert_sent = {}
        self.md_feed = MagicMock()
        empty_bars = MagicMock()
        empty_bars.empty = True
        self.md_feed.get_bars.return_value = empty_bars
        self.close_position_calls: list = []
        self._last_mismatch_alert_sent: dict = {}
        self.running = True
        self.fake_now = datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc)
        self.closed_market_alerts: list = []
        self.reconcile_alerts: list = []
        self.ambiguous_position_pages: list = []
        self.native_exit_fill_price = 0.0
        self.spans_market_closure = False
        self.fake_market_open = True

    def _had_recent_broker_fill(self, account, base_symbol, db_pos):
        return False

    def _close_position(self, strategy, exit_price, exit_kind, verified_exit_fill_price=None):
        self.close_position_calls.append((strategy.id, exit_price, exit_kind))
        strategy.current_position = 0
        return True

    def _save_strategy_state(self, strategy):
        return None

    async def _check_follower_divergence(self):
        return None

    def _market_safety_now(self):
        return self.fake_now

    def _is_cme_market_open(self, now=None, instrument=None):
        return self.fake_market_open

    def _cme_market_open_status(self, now=None, instrument=None):
        return self.fake_market_open

    async def _notify_flatten_deadline_missed(self, *args):
        self.closed_market_alerts.append(args)

    async def _defer_flat_confirmation_when_market_closed(self, *args):
        return await ex_mod.StrategyExecutor._defer_flat_confirmation_when_market_closed(
            self, *args,
        )

    def _open_position_spans_market_closure(self, strategy, instrument, now):
        return self.spans_market_closure

    def _read_oco_double_fill_evidence_bounded(self, strategy_id, account):
        return {}  # #2186: no durable OCO double-fill evidence on this ledger row

    def _lookup_native_exit_fill_for_open_position(self, strategy, instrument):
        return self.native_exit_fill_price

    async def _notify_reconcile_mismatch(self, *args, **kwargs):
        self.reconcile_alerts.append(args)

    def _schedule_ambiguous_reconcile_positions_page(self, *args):
        self.ambiguous_position_pages.append(args)

    def _save_strategy_state(self, strategy):
        return None


def test_reconcile_degraded_read_preserves_position(monkeypatch):
    """db_pos!=0 and the reconcile read is degraded → warn+continue, no close."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=2)
    ct = _ScriptedCT([_DEGRADED])
    harness = _ReconcileHarness(ct, strategy)
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert harness.close_position_calls == [], "degraded reconcile read must not close the position"
    assert strategy.current_position == 2
    assert ct.calls[0] is True, "reconcile first read must be strict"


def test_reconcile_broker_read_log_redacts_exception_payload(monkeypatch, caplog):
    secret = "https://broker.invalid/api?token=do-not-log"

    class RaisingBroker:
        async def get_positions(self, **_kwargs):
            raise RuntimeError(secret)

    strategy = _Strategy(position=1)
    harness = _ReconcileHarness(RaisingBroker(), strategy)
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert secret not in caplog.text
    assert "reconcile_unfiltered_positions_read_failed" in caplog.text
    assert "error_type=RuntimeError" in caplog.text


def test_reconcile_degraded_confirm_read_preserves_position(monkeypatch):
    """First read flat but the CONFIRM read is degraded → the two-read protocol
    must NOT book a phantom close; position preserved (the second raise_on_degraded
    this PR adds)."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[], _DEGRADED])  # first read flat, confirm read degraded
    harness = _ReconcileHarness(ct, strategy)
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert harness.close_position_calls == [], "degraded confirm read must not close the position"
    assert strategy.current_position == 2
    assert ct.calls == [True, True], "both reconcile reads must be strict"


def test_reconcile_two_confirmed_flat_reads_close_position(monkeypatch):
    """Positive path: db_pos!=0 and BOTH reads confirm flat → the DB position is
    closed (the genuine-flat reconcile still works after the hardening)."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[], []])  # first read flat, confirm read flat
    harness = _ReconcileHarness(ct, strategy)
    harness.native_exit_fill_price = 100.25
    # give a bar so exit_price > 0 and _close_position fires
    bars = MagicMock()
    bars.empty = False
    bars.iloc.__getitem__.return_value = {"Close": 100.0}
    harness.md_feed.get_bars.return_value = bars
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert len(harness.close_position_calls) == 1, "two confirmed-flat reads must close the DB position"
    assert strategy.current_position == 0


def test_reconcile_sunday_closed_market_flat_preserves_position(monkeypatch):
    """The bulk reconcile snapshot and strict recheck cannot close during closure."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ReconcileHarness(ct, strategy)
    harness.fake_now = datetime(2026, 9, 27, 9, 1, tzinfo=timezone.utc)
    harness.fake_market_open = False
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert ct.calls == [True, True]
    assert harness.close_position_calls == []
    assert strategy.current_position == 1
    assert len(harness.closed_market_alerts) == 1
    assert len(harness.reconcile_alerts) == 1


def test_reconcile_market_open_flat_still_closes_position(monkeypatch):
    """Open-session reconciliation settles from the exact native fill."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ReconcileHarness(ct, strategy)
    harness.native_exit_fill_price = 20_510.25
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert len(harness.close_position_calls) == 1
    assert strategy.current_position == 0
    assert harness.closed_market_alerts == []


def test_reconcile_unknown_market_state_does_not_claim_missed_deadline(monkeypatch):
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ReconcileHarness(ct, strategy)
    harness.fake_market_open = None
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert harness.close_position_calls == []
    assert strategy.current_position == 1
    assert harness.closed_market_alerts == []
    assert len(harness.reconcile_alerts) == 1


def test_reconcile_partial_empty_snapshots_without_native_fill_preserve_open_row(monkeypatch):
    """A partial full-account snapshot cannot close a ledger row at bar price."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ReconcileHarness(ct, strategy)
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert harness.close_position_calls == []
    assert strategy.current_position == 1
    assert harness.closed_market_alerts == []
    assert len(harness.reconcile_alerts) == 1


def test_reconcile_matches_normalized_account_identity(monkeypatch):
    """Whitespace/case variation in the strict full snapshot must not read as flat."""
    strategy = _Strategy(position=2, account="SimCT-Apex-1")
    ct = _ScriptedCT([[_pos(account="  simct-apex-1 ", net_pos=2)]])
    harness = _ReconcileHarness(ct, strategy)
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert ct.calls == [True]
    assert harness.close_position_calls == []
    assert strategy.current_position == 2


def test_reconcile_defers_duplicate_account_root_rows(monkeypatch):
    """Multiple same-root rows cannot be resolved by taking whichever arrived first."""
    strategy = _Strategy(position=2)
    ct = _ScriptedCT([[
        _pos(net_pos=1),
        _pos(instrument="MES DEC26", net_pos=1),
    ]])
    harness = _ReconcileHarness(ct, strategy)
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert ct.calls == [True]
    assert harness.close_position_calls == []
    assert strategy.current_position == 2
    assert harness.ambiguous_position_pages == [(strategy, "MES.v.0", "full_snapshot", 2)]


def test_market_reopen_after_restart_requires_durable_native_fill(monkeypatch):
    """A durable open-row closure crossing blocks stale Sunday-reopen fallback."""
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    strategy = _Strategy(position=1, instrument="NQ.v.0")
    ct = _ScriptedCT([[], []])
    harness = _ReconcileHarness(ct, strategy)
    harness.spans_market_closure = True
    method = _bind(ex_mod.StrategyExecutor._reconcile_positions, harness)
    asyncio.run(method())

    assert harness.close_position_calls == []
    assert strategy.current_position == 1
    assert harness.closed_market_alerts == []
    assert len(harness.reconcile_alerts) == 1


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
