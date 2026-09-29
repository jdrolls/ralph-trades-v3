"""Async acceptance coverage for #2026 session-close deadline ownership.

These tests execute the production deadline monitor, bounded dispatcher and strict
send+verify flow. They intentionally do not inspect source or call a copied helper:
a slow reconciliation and the monitor run concurrently against one fake clock.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

from src.live import executor as ex_mod
from src.live.executor import StrategyExecutor
from src.live.session import (
    ET, SessionConfig, cme_exit_market_open, cme_exit_market_status,
    cme_exit_send_status, cme_globex_open,
)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class StrictBroker:
    """A strict full-snapshot broker whose fill changes the actual position."""

    def __init__(self, clock: FakeClock, *, fill_on_send: bool) -> None:
        self.clock = clock
        self.fill_on_send = fill_on_send
        self.open = True
        self.hide_positions = False
        self.hide_after_send = False
        self.close_on_send = False
        self.net_pos = 1
        self.reopen_after_first_empty = False
        self.send_times: list[datetime] = []
        self.reads: list[tuple[str | None, bool]] = []
        self.position_reads = 0
        self.executions: list[dict[str, object]] = []
        self.orders: list[dict[str, object]] = []

    def _instrument_for_nt(self, instrument: str) -> str:
        assert instrument == "NQ.v.0"
        return "NQ 12-26"

    async def flatten_position(self, account_name: str, instrument: str) -> bool:
        self.send_times.append(self.clock.now)
        if self.fill_on_send or self.close_on_send:
            self.open = False
        if self.hide_after_send:
            self.hide_positions = True
        if self.fill_on_send:
            self.executions.append({
                "account": account_name,
                "instrument": "NQ DEC26",
                "marketPosition": "Short",
                "isExit": True,
                "quantity": 1,
                "price": 21004.25,
                "orderId": "close-order-1",
                "epoch": int(self.clock.now.astimezone(timezone.utc).timestamp() * 1000),
            })
        return True  # webhook ACK; verification below remains authoritative

    async def get_positions(
        self, account_name: str | None = None, raise_on_degraded: bool = False,
    ) -> list[SimpleNamespace]:
        self.reads.append((account_name, raise_on_degraded))
        self.position_reads += 1
        assert raise_on_degraded, "all flatten verification reads must be strict"
        if self.reopen_after_first_empty and self.position_reads > 1:
            return [SimpleNamespace(
                account_name="SimRalph-4", instrument="NQ DEC26", net_pos=self.net_pos,
                avg_price=21000.0,
            )]
        if not self.open or self.hide_positions:
            return []
        return [SimpleNamespace(
                account_name="SimRalph-4", instrument="NQ DEC26", net_pos=self.net_pos,
            avg_price=21000.0,
        )]

    async def get_executions(
        self, account_name: str | None = None, *, raise_on_degraded: bool = False,
    ) -> list[dict[str, object]]:
        assert raise_on_degraded
        if account_name:
            return [e for e in self.executions if e.get("account", account_name) == account_name]
        return list(self.executions)

    async def get_orders(
        self, account_name: str | None = None, *, raise_on_degraded: bool = False,
    ) -> list[dict[str, object]]:
        assert raise_on_degraded
        if account_name:
            return [o for o in self.orders if o.get("account") == account_name]
        return list(self.orders)


def _session() -> SessionConfig:
    # The incident's Friday 16:59–17:00 ET / 14:59–15:00 MDT window.
    return SessionConfig(
        start_time=time(9, 30), end_time=time(17),
        trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
        flatten_minutes_before_close=1,
    )


def _executor(clock: FakeClock, broker: StrictBroker) -> tuple[StrategyExecutor, SimpleNamespace]:
    strategy = SimpleNamespace(
        id=841,
        current_position=1,
        session=_session(),
        broker_account_name="SimRalph-4",
        live_instrument_id="NQ.v.0",
        instrument_id="NQ.v.0",
        orphan_quarantined_at=None,
        orphan_recovery_suppressed=False,
    )
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.running = True
    executor.broker = "crosstrade"
    executor.strategies = [strategy]
    executor.ct_trader = broker
    executor._flatten_pending = set()
    executor._session_flatten_attempted_dates = {}
    executor._session_flatten_missed_dates = {}
    executor._session_flatten_calendar_retry_at = {}
    executor._session_flatten_now = lambda _session: clock.now
    # Drive the real exit-hours policy with the deterministic session clock;
    # do not make the test pass with an unconditional open market stub.
    executor._is_cme_market_open = lambda **_kwargs: cme_exit_market_open(clock.now)
    executor._is_cme_exit_send_safe = lambda **_kwargs: True
    executor._cme_market_open_status = lambda **_kwargs: cme_exit_market_status(
        clock.now, "NQ.v.0",
    )
    executor._cme_exit_send_status = lambda **_kwargs: cme_exit_send_status(
        "NQ.v.0", clock.now,
    )
    executor._flatten_cross_close_risk = lambda *_args: False

    def close_position(strategy: SimpleNamespace, *_args: object) -> bool:
        strategy.current_position = 0
        strategy.orphan_quarantined_at = None
        strategy.orphan_recovery_suppressed = False
        return True

    executor._close_position = MagicMock(side_effect=close_position)
    def claim_close_intent(strategy, _instrument):
        if strategy.orphan_recovery_suppressed:
            return False
        strategy.orphan_quarantined_at = clock.now
        strategy.orphan_recovery_suppressed = True
        return True
    executor._claim_ambiguous_close_intent = claim_close_intent
    executor._clear_close_intent_if_no_open_ledger = lambda _strategy: True
    executor.md_feed = MagicMock()
    bars = MagicMock()
    bars.empty = True
    executor.md_feed.get_bars.return_value = bars
    executor._quarantine_orphan = MagicMock()
    executor._notify_flatten_failure = AsyncMock()
    executor._notify_flatten_cross_close_blocked = AsyncMock()
    executor._notify_flatten_deadline_missed = AsyncMock()
    return executor, strategy


def _stub_nt_filled_order_events(monkeypatch, broker: StrictBroker) -> None:
    """Model the persisted NT lifecycle row associated with the fake execution."""
    def get_db():
        db = MagicMock()

        def execute(_statement, params):
            order_id = params["order_id"]
            matches = [e for e in broker.executions if str(e.get("orderId")) == order_id]
            events = []
            if matches:
                stamp = datetime.fromtimestamp(
                    float(matches[0]["epoch"]) / 1000.0, tz=timezone.utc,
                )
                events.append(SimpleNamespace(
                    order_id=order_id,
                    order_action="Sell",
                    quantity=sum(int(e["quantity"]) for e in matches),
                    nt_time=stamp,
                    instrument=matches[0]["instrument"],
                ))
            result = MagicMock()
            result.fetchall.return_value = events
            return result

        db.execute.side_effect = execute
        context = MagicMock()
        context.__enter__.return_value = db
        context.__exit__.return_value = False
        return context

    monkeypatch.setattr(ex_mod, "get_db", get_db)


def test_friday_1659_session_flatten_uses_actual_exit_hours_without_a_market_gate_mock() -> None:
    """#841's 07:00–17:00 seat may send its final Friday exit at 16:59 ET.

    This couples the real SessionConfig window to the real executor exit-hours
    seam. cme_globex_open intentionally remains false here for entry/feed work.
    """
    friday = datetime(2026, 9, 25, 16, 59, tzinfo=ET)
    session = _session()
    executor = StrategyExecutor.__new__(StrategyExecutor)

    assert session.is_active(friday)
    assert session.should_flatten(friday)
    assert cme_globex_open(friday) is False
    assert executor._is_cme_market_open(friday, "NQ.v.0") is True


@pytest.mark.asyncio
async def test_session_flatten_refuses_cross_trade_send_inside_closeposition_timeout_buffer() -> None:
    """A 15-second webhook ACK window must not cancel an OCO into Friday close."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 45, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    executor, strategy = _executor(clock, broker)

    await executor._flatten_session_strategy(strategy)

    assert broker.send_times == []
    assert strategy.current_position == 1
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    reason = executor._notify_flatten_deadline_missed.await_args.args[2]
    assert "exit-send cutoff" in reason


@pytest.mark.asyncio
async def test_broker_flat_ledger_candidate_never_sends_or_closes_ledger() -> None:
    """Stale DB-open seats must not consume a closeposition send/verify cycle."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.open = False
    executor, strategy = _executor(clock, broker)

    await executor._flatten_session_strategy(strategy)
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))

    assert broker.send_times == []
    assert broker.position_reads == 1
    assert strategy.current_position == 1
    assert strategy.orphan_recovery_suppressed is False
    executor._close_position.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    alert_args = executor._notify_flatten_deadline_missed.await_args
    assert alert_args.kwargs["alert_class"] == "pre_send_refusal"
    assert "no target instrument position" in alert_args.args[2]
    assert "ledger remains open" in alert_args.args[2]


@pytest.mark.asyncio
async def test_broker_preflight_degraded_read_defers_without_sending_or_quarantining() -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)

    async def degraded_positions(*_args, **_kwargs):
        broker.position_reads += 1
        raise RuntimeError("strict broker read unavailable")

    broker.get_positions = degraded_positions
    executor, strategy = _executor(clock, broker)

    await executor._flatten_session_strategy(strategy)
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))

    assert broker.send_times == []
    assert strategy.current_position == 1
    assert strategy.orphan_recovery_suppressed is False
    assert strategy.id in executor._session_flatten_calendar_retry_at
    executor._close_position.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert executor._notify_flatten_deadline_missed.await_args.kwargs["alert_class"] == "pre_send_refusal"


@pytest.mark.asyncio
async def test_broker_preflight_timeout_is_bounded_and_never_sends(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)

    async def stalled_positions(*_args, **_kwargs):
        await asyncio.Event().wait()

    broker.get_positions = stalled_positions
    executor, strategy = _executor(clock, broker)
    monkeypatch.setattr(ex_mod, "_SESSION_FLATTEN_POSITION_PREFLIGHT_TIMEOUT_SECONDS", 0.001)

    await asyncio.wait_for(executor._flatten_session_strategy(strategy), timeout=1.0)

    assert broker.send_times == []
    assert strategy.current_position == 1
    assert strategy.orphan_recovery_suppressed is False
    assert strategy.id in executor._session_flatten_calendar_retry_at
    executor._close_position.assert_not_called()


@pytest.mark.asyncio
async def test_preflight_rejects_old_contract_expiry_before_current_front_month_send() -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)

    async def stale_month_positions(account_name, raise_on_degraded=False):
        assert raise_on_degraded
        return [SimpleNamespace(
            account_name=account_name, instrument="NQ SEP26", net_pos=1,
            avg_price=21000.0,
        )]

    broker.get_positions = stale_month_positions
    executor, strategy = _executor(clock, broker)

    await executor._flatten_session_strategy(strategy)
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))

    assert broker.send_times == []
    assert strategy.current_position == 1
    assert strategy.orphan_recovery_suppressed is False
    executor._close_position.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert "contract expiry does not match" in executor._notify_flatten_deadline_missed.await_args.args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "positions,reason",
    [
        ([SimpleNamespace(account_name="SimRalph-4", instrument="NQ DEC26", net_pos=-1)],
         "does not match ledger quantity"),
        ([SimpleNamespace(account_name="SimRalph-4", instrument="NQ DEC26", net_pos=1)] * 2,
         "2 target instrument rows"),
        ([SimpleNamespace(account_name="SimRalph-other", instrument="NQ DEC26", net_pos=1)],
         "contradictory account identity"),
        ([SimpleNamespace(account_name="SimRalph-4", instrument="ES DEC26", net_pos=1)],
         "no target instrument position"),
    ],
    ids=["wrong-signed-qty", "duplicate-root-rows", "contradictory-account", "wrong-root"],
)
async def test_preflight_identity_or_quantity_ambiguity_never_sends_or_claims(positions, reason) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)

    async def rows(_account_name, raise_on_degraded=False):
        assert raise_on_degraded
        return positions

    broker.get_positions = rows
    executor, strategy = _executor(clock, broker)

    await executor._flatten_session_strategy(strategy)
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))

    assert broker.send_times == []
    assert strategy.current_position == 1
    assert strategy.orphan_recovery_suppressed is False
    executor._close_position.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert reason in executor._notify_flatten_deadline_missed.await_args.args[2]


@pytest.mark.asyncio
async def test_many_broker_flat_seats_do_not_consume_real_close_send_budget() -> None:
    """The bounded dispatcher skips 42 stale rows and still reaches a live seat."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, first = _executor(clock, broker)
    strategies = [first]
    for strategy_id in range(2, 43):
        strategies.append(SimpleNamespace(
            id=strategy_id, current_position=1, session=_session(),
            broker_account_name=f"SimRalph-{strategy_id}",
            live_instrument_id="NQ.v.0", instrument_id="NQ.v.0",
            orphan_quarantined_at=None, orphan_recovery_suppressed=False,
        ))
    live = SimpleNamespace(
        id=999, current_position=1, session=_session(),
        broker_account_name="SimRalph-live", live_instrument_id="NQ.v.0",
        instrument_id="NQ.v.0", orphan_quarantined_at=None,
        orphan_recovery_suppressed=False,
    )
    strategies.append(live)
    executor.strategies = strategies
    page_started = asyncio.Event()
    page_release = asyncio.Event()

    async def stalled_page(*_args, **_kwargs):
        page_started.set()
        await page_release.wait()
        return False

    executor._notify_flatten_deadline_missed = stalled_page
    open_ids = []
    send_times = []

    async def positions(account_name, raise_on_degraded=False):
        assert raise_on_degraded
        clock.advance(0.25)
        await asyncio.sleep(0)
        if account_name == live.broker_account_name:
            return [SimpleNamespace(
                account_name=account_name, instrument="NQ DEC26", net_pos=1,
                avg_price=21000.0,
            )]
        return []

    executor.ct_trader.get_positions = positions

    async def verified_flatten(strategy, instrument, **_kwargs):
        assert strategy is live
        assert executor._claim_ambiguous_close_intent(strategy, instrument)
        open_ids.append(strategy.id)
        send_times.append(clock.now)
        strategy._session_close_verified_exit_price = 21004.25
        return True

    executor._flatten_with_verify = verified_flatten
    await executor._flatten_session_snapshot({strategy.id for strategy in strategies})

    assert open_ids == [live.id]
    assert len(send_times) == 1
    assert send_times[0] < datetime(2026, 9, 25, 17, 0, tzinfo=ET)
    assert all(strategy.current_position == 1 for strategy in strategies[:-1])
    assert live.current_position == 0
    # Telegram remains stalled for every stale seat, but detached tracked tasks
    # cannot occupy the ten dispatcher slots or delay the genuine broker-open send.
    await asyncio.wait_for(page_started.wait(), timeout=1.0)
    assert len(executor._session_preflight_refusal_tasks) == 42
    page_release.set()
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))


@pytest.mark.asyncio
async def test_session_flatten_does_not_resend_an_ack_with_unknown_broker_outcome(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1
    assert broker.open is True
    executor._notify_flatten_failure.assert_awaited_once_with(
        strategy, "NQ.v.0", force_safety_page=True,
    )


@pytest.mark.asyncio
async def test_session_flatten_alert_exception_does_not_log_tokenized_url(monkeypatch, caplog) -> None:
    """A failed Telegram alert may include its bot-token URL in exception text."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)
    secret_url = "https://api.telegram.org/bot123456:SECRET/sendMessage"
    executor._notify_flatten_failure = AsyncMock(
        side_effect=RuntimeError(f"request failed: {secret_url}"),
    )

    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1
    assert strategy.current_position == 1
    assert "SECRET" not in caplog.text
    assert secret_url not in caplog.text
    assert "session_flatten_exception:" in caplog.text
    assert "session_flatten_exception_alert_failed:" in caplog.text
    assert "error_type=RuntimeError" in caplog.text


def test_deadline_monitor_logs_only_exception_type(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, tzinfo=ET))
    executor, _strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    secret = "https://broker.invalid/monitor?token=do-not-log"
    executor._snapshot_session_flatten_candidates = MagicMock(
        side_effect=RuntimeError(secret),
    )

    async def stop_after_one_pass(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_one_pass)
    asyncio.run(executor._session_flatten_deadline_monitor())

    assert secret not in caplog.text
    assert "session_flatten_deadline_monitor_error: error_type=RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_session_cross_close_block_pages_once_and_rechecks_without_starving_later_close(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    executor, strategy = _executor(clock, broker)
    collision = {"active": True}
    executor._flatten_cross_close_risk = lambda *_args: collision["active"]
    _stub_nt_filled_order_events(monkeypatch, broker)
    native_sleep = asyncio.sleep

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)

    await executor._flatten_session_strategy(strategy)
    await native_sleep(0)
    assert broker.send_times == []
    assert executor._notify_flatten_cross_close_blocked.await_count == 1

    # The 250ms deadline monitor cadence cannot reclaim the blocked attempt or
    # repeatedly await a paging integration while other seats need dispatch.
    await executor._flatten_session_strategy(strategy)
    await native_sleep(0)
    assert executor._notify_flatten_cross_close_blocked.await_count == 1
    clock.advance(5)
    await executor._flatten_session_strategy(strategy)
    await native_sleep(0)
    assert executor._notify_flatten_cross_close_blocked.await_count == 1
    assert broker.send_times == []

    # Once the sibling collision resolves, a bounded recheck can still send the
    # genuine close during the remaining safe window.
    collision["active"] = False
    clock.advance(5)
    await executor._flatten_session_strategy(strategy)
    assert len(broker.send_times) == 1
    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_session_cross_close_alert_task_is_retained_and_failed_delivery_can_retry() -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=True))
    session_date = clock.now.date()
    executor._session_flatten_cross_close_alerted_dates = {strategy.id: session_date}
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def notify(*_args):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return False
        return True

    executor._notify_flatten_cross_close_blocked = notify
    executor._schedule_session_cross_close_alert(strategy, "NQ.v.0", session_date)
    await started.wait()
    assert len(executor._session_cross_close_alert_tasks) == 1

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)  # let done callback discard the strong reference
    assert executor._session_cross_close_alert_tasks == set()
    assert strategy.id not in executor._session_flatten_cross_close_alerted_dates

    # The failed page released its per-day claim; the next collision check can
    # schedule a retry, whose successful delivery retains the dedupe date.
    executor._session_flatten_cross_close_alerted_dates[strategy.id] = session_date
    executor._schedule_session_cross_close_alert(strategy, "NQ.v.0", session_date)
    await asyncio.gather(*tuple(executor._session_cross_close_alert_tasks))
    await asyncio.sleep(0)
    assert calls == 2
    assert executor._session_flatten_cross_close_alerted_dates[strategy.id] == session_date
    assert executor._session_cross_close_alert_tasks == set()


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        (datetime(2026, 9, 25, 0, 0, tzinfo=ET), True),   # Friday midnight
        (datetime(2026, 9, 25, 16, 59, tzinfo=ET), True), # final tradable minute
        (datetime(2026, 9, 25, 17, 0, tzinfo=ET), False), # Friday weekly close
        (datetime(2026, 9, 26, 12, 0, tzinfo=ET), False), # Saturday
        (datetime(2026, 9, 27, 17, 59, tzinfo=ET), False),# Sunday pre-open
        (datetime(2026, 9, 27, 18, 0, tzinfo=ET), True),  # Sunday reopen
    ],
)
def test_exit_market_weekly_boundaries(instant: datetime, expected: bool) -> None:
    assert cme_exit_market_open(instant) is expected


@pytest.mark.asyncio
async def test_overnight_deadline_uses_the_completed_friday_session_once(monkeypatch) -> None:
    """An active Monday start is never a false miss; its prior close is Saturday."""
    clock = FakeClock(datetime(2026, 9, 28, 19, 0, tzinfo=ET))  # Monday
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)
    strategy.session = SessionConfig(
        start_time=time(18), end_time=time(9, 30),
        trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
    )

    # The old same-day >= end check paged this legitimate active position.
    assert strategy.session.is_active(clock.now) is True
    assert executor._session_flatten_deadline_passed(strategy) is False

    async def stop_after_one_pass(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_one_pass)
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_not_awaited()

    # Monday morning is the intersession gap after Friday's session really
    # closed Saturday at 09:30, not a synthetic Monday close.
    clock.now = datetime(2026, 9, 28, 10, 0, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == datetime(
        2026, 9, 26, 9, 30, tzinfo=ET,
    )

    executor.running = True
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert executor._session_flatten_missed_dates[strategy.id] == datetime(
        2026, 9, 26, 13, 30, tzinfo=timezone.utc,
    )

    # The same Friday/Saturday closure cannot page again later in the gap.
    executor.running = True
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_awaited_once()


def test_day_session_missed_close_uses_latest_completed_trading_date() -> None:
    """A Friday day-session close remains the owned deadline over the weekend."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    friday_close = datetime(2026, 9, 25, 17, 0, tzinfo=ET)

    assert strategy.session.is_active(clock.now) is True
    assert executor._session_flatten_missed_close(strategy) is None

    clock.now = datetime(2026, 9, 25, 17, 1, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == friday_close

    clock.now = datetime(2026, 9, 26, 12, 0, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == friday_close

    clock.now = datetime(2026, 9, 27, 17, 59, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == friday_close

    strategy.current_position = 0
    assert executor._session_flatten_missed_close(strategy) is None

    # A legitimate new Monday position belongs to its active session, not the
    # prior Friday deadline.
    strategy.current_position = 1
    clock.now = datetime(2026, 9, 28, 10, 0, tzinfo=ET)
    assert strategy.session.is_active(clock.now) is True
    assert executor._session_flatten_missed_close(strategy) is None


def test_calendar_failure_alert_is_deduped_separately_from_actual_missed_close(monkeypatch) -> None:
    """Unknown deadline pages once but leaves the eventual real-close alert free."""
    clock = FakeClock(datetime(2026, 11, 27, 12, 59, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    close = datetime(2026, 11, 27, 13, 0, tzinfo=ET)
    calendar_available = False

    def transient_then_known(_strategy, _now):
        if not calendar_available:
            raise RuntimeError("calendar provider temporarily unavailable")
        return close.astimezone(timezone.utc)

    monkeypatch.setattr(executor, "_session_product_early_close", transient_then_known)

    async def stop_after_one_pass(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_one_pass)
    awaitable = executor._session_flatten_deadline_monitor()
    asyncio.run(awaitable)
    assert executor._session_flatten_missed_dates == {}
    assert executor._session_flatten_calendar_alerted_dates[strategy.id] == clock.now.date()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert "product calendar unavailable" in executor._notify_flatten_deadline_missed.await_args.args[2]
    assert executor._notify_flatten_deadline_missed.await_args.kwargs == {
        "alert_class": "calendar_unavailable",
    }

    # Repeated provider failure on the same monitor date is deduped, while the
    # separate actual-close key remains available after calendar recovery.
    executor.running = True
    asyncio.run(executor._session_flatten_deadline_monitor())
    executor._notify_flatten_deadline_missed.assert_awaited_once()

    calendar_available = True
    clock.now = datetime(2026, 11, 27, 13, 1, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == close
    executor.running = True
    asyncio.run(executor._session_flatten_deadline_monitor())
    assert executor._notify_flatten_deadline_missed.await_count == 2
    assert executor._session_flatten_missed_dates[strategy.id] == close.astimezone(
        timezone.utc,
    )


def test_active_overnight_session_on_nontrading_day_is_not_a_missed_close() -> None:
    """A Sunday evening reopen can belong to Monday's session, not a stale miss."""
    clock = FakeClock(datetime(2026, 9, 27, 19, 0, tzinfo=ET))  # Sunday
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    strategy.session = SessionConfig(
        start_time=time(18), end_time=time(9, 30),
        # SessionConfig is a wall-clock entry filter and can be configured to
        # include a weekday that the CME calendar says is closed. The monitor
        # must not reinterpret its active result as an already-missed close.
        trading_days=["Sun", "Mon", "Tue", "Wed", "Thu", "Fri"],
    )

    assert strategy.session.is_active(clock.now) is True
    assert executor._session_flatten_missed_close(strategy) is None


@pytest.mark.asyncio
async def test_day_session_weekend_miss_pages_once_from_a_saturday_restart(monkeypatch) -> None:
    """A restarted weekend monitor pages Friday's open risk once, never sends."""
    clock = FakeClock(datetime(2026, 9, 26, 12, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)

    async def stop_after_one_pass(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_one_pass)

    # This executor starts Saturday with no in-memory dedup state, modeling a
    # restart after Friday's deadline. It must page against Friday's close and
    # must not send a market-closed closeposition.
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert executor._session_flatten_missed_dates[strategy.id] == datetime(
        2026, 9, 25, 17, 0, tzinfo=ET,
    ).astimezone(timezone.utc)
    assert broker.send_times == []

    # The same completed close remains deduplicated through Sunday pre-open.
    clock.now = datetime(2026, 9, 27, 17, 59, tzinfo=ET)
    executor.running = True
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_awaited_once()

    # A genuinely flat position stops the stale alert rather than paging forever,
    # including after volatile in-memory dedup state has been lost.
    strategy.current_position = 0
    executor._session_flatten_missed_dates.clear()
    executor.running = True
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_awaited_once()

    # A new Monday position in an active session cannot inherit Friday's alert,
    # even with no retained prior-close dedup entry.
    strategy.current_position = 1
    clock.now = datetime(2026, 9, 28, 10, 0, tzinfo=ET)
    executor.running = True
    await executor._session_flatten_deadline_monitor()
    executor._notify_flatten_deadline_missed.assert_awaited_once()


@pytest.mark.asyncio
async def test_deadline_monitor_beats_112_878_second_await_bound_reconcile(monkeypatch) -> None:
    """The real monitor sends+strictly verifies before Friday close while a real
    await-bound reconciliation consumes 112.878 seconds across the deadline."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 35, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    native_sleep = asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        clock.advance(seconds)
        await native_sleep(0)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", fake_sleep)

    async def slow_reconciliation() -> None:
        # This is deliberately real async work, not a direct scheduler helper.
        deadline = clock.now + timedelta(seconds=112.878)
        while clock.now < deadline:
            await ex_mod.asyncio.sleep(0.25)

    monitor = asyncio.create_task(executor._session_flatten_deadline_monitor())
    await slow_reconciliation()
    executor.running = False
    await monitor

    assert broker.send_times, "monitor must attempt close before reconciliation returns"
    assert all(sent < datetime(2026, 9, 25, 17, 0, tzinfo=ET) for sent in broker.send_times)
    assert len(broker.send_times) == 1, "per-seat claim prevents duplicate close webhooks"
    assert broker.open is False, "ACK alone is insufficient: fake broker only became flat on fill"
    assert strategy.current_position == 0
    assert broker.reads.count(("SimRalph-4", True)) == 3, "preflight and both verification snapshots are strict"
    executor._notify_flatten_deadline_missed.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_run_startup_reconcile_cannot_starve_deadline_monitor(monkeypatch) -> None:
    """The production ``run()`` starts the monitor before an await-bound startup
    reconciliation; a slow strict snapshot must not consume Friday 16:59."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 35, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    native_sleep = asyncio.sleep
    first_full_snapshot = True

    async def slow_positions(account_name=None, raise_on_degraded=False):
        nonlocal first_full_snapshot
        if first_full_snapshot:
            first_full_snapshot = False
            assert account_name is None and raise_on_degraded
            deadline = clock.now + timedelta(seconds=112.878)
            while clock.now < deadline:
                await ex_mod.asyncio.sleep(0.25)
            executor.running = False
        return await StrictBroker.get_positions(
            broker, account_name, raise_on_degraded,
        )

    async def fake_sleep(seconds: float) -> None:
        clock.advance(seconds)
        await native_sleep(0)

    broker.get_positions = slow_positions
    executor._probe_alert_dedup_table = AsyncMock()
    executor.load_strategies = AsyncMock()
    executor._record_containment = lambda *_args, **_kwargs: None
    executor._copy_episode_halts_enabled = lambda _strategy: False
    executor._hydrate_recovery_tasks_on_startup = lambda: None
    executor._hydrate_eval_settlement_tasks_on_startup = lambda: None
    executor._validate_follower_accounts_against_broker = AsyncMock()
    executor.md_feed.set_instruments = MagicMock()
    executor.md_feed.connect = AsyncMock()
    executor.tick_interval = 0
    executor._on_critical_task_done = MagicMock()

    monkeypatch.setattr(ex_mod.asyncio, "sleep", fake_sleep)
    await executor.run()
    await executor._session_flatten_deadline_task

    assert len(broker.send_times) == 1
    assert datetime(2026, 9, 25, 16, 59, tzinfo=ET) <= broker.send_times[0] < datetime(
        2026, 9, 25, 17, 0, tzinfo=ET,
    )
    assert broker.open is False
    assert strategy.current_position == 0
    assert broker.reads.count(("SimRalph-4", True)) == 3
    assert broker.reads.count((None, True)) == 1


@pytest.mark.asyncio
async def test_deadline_monitor_pages_once_after_a_verified_open_position_misses_close(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 55, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)
    native_sleep = asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        clock.advance(seconds)
        await native_sleep(0)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", fake_sleep)
    monitor = asyncio.create_task(executor._session_flatten_deadline_monitor())
    while clock.now < datetime(2026, 9, 25, 17, 0, 15, tzinfo=ET):
        await native_sleep(0)
    executor.running = False
    await monitor

    # The 20-second send cutoff correctly owns this case: no webhook may cancel
    # the live OCO five seconds before the known Friday close. The broker and
    # in-memory ledger both remain open; no phantom close is fabricated.
    assert broker.send_times == []
    assert broker.open is True
    assert strategy.current_position == 1
    executor._close_position.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert strategy.id in executor._session_flatten_missed_dates


@pytest.mark.asyncio
async def test_ack_without_fill_sends_once_then_pages_without_a_retry_after_cutoff(monkeypatch) -> None:
    """An ACK without a fill stays open, alerts, and is never blindly resent."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)

    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1
    assert broker.open is True
    assert strategy.current_position == 1
    assert broker.reads == [("SimRalph-4", True), ("SimRalph-4", True)]
    executor._notify_flatten_failure.assert_awaited_once_with(
        strategy, "NQ.v.0", force_safety_page=True,
    )

    # The per-seat claim owns the unknown result on every later in-window pass.
    await executor._flatten_session_strategy(strategy)
    assert len(broker.send_times) == 1

    # After the cutoff/close, the deadline monitor pages the unresolved risk but
    # still never emits a second closeposition webhook.
    clock.advance(75)

    async def stop_monitor(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_monitor)
    await executor._session_flatten_deadline_monitor()
    assert len(broker.send_times) == 1
    assert broker.open is True
    assert strategy.current_position == 1
    executor._close_position.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [True, False])
async def test_saturday_ack_or_reject_never_sends_or_claims_oco_preserved(ack: bool) -> None:
    """A closed-market ACK/reject path never reaches the broker webhook."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(id=841, broker_account_name="SimRalph-4")
    executor._is_cme_exit_send_safe = lambda **_kwargs: False
    executor._notify_flatten_deadline_missed = AsyncMock()
    executor.ct_trader = SimpleNamespace(flatten_position=AsyncMock(return_value=ack))

    assert await executor._flatten_with_verify(strategy, "NQ.v.0", retries=1, sleep_s=0) is False
    executor.ct_trader.flatten_position.assert_not_awaited()
    reason = executor._notify_flatten_deadline_missed.await_args.args[2]
    assert reason == (
        "exit window closed or within halt buffer; no additional cancel attempted; "
        "verify broker order state independently"
    )


@pytest.mark.asyncio
async def test_bench_deadline_miss_delivers_safety_alert(monkeypatch) -> None:
    """Deadline misses bypass bench suppression and record actual delivery."""
    from src.live import _alert_dedup

    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._send_telegram = AsyncMock(return_value=True)
    strategy = SimpleNamespace(id=841, broker_account_name="SimRalph-4", role="bench")
    recorded: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(_alert_dedup, "has_fired_once", AsyncMock(return_value=False))
    monkeypatch.setattr(_alert_dedup, "record_fired_once", AsyncMock())
    monkeypatch.setattr(ex_mod, "record_fire", lambda *args, **kwargs: recorded.append((args, kwargs)))

    await executor._notify_flatten_deadline_missed(strategy, "NQ.v.0", "verified position remained open")

    executor._send_telegram.assert_awaited_once()
    assert recorded and recorded[0][1]["delivered"] is True


@pytest.mark.asyncio
async def test_deadline_monitor_retries_after_failed_page_before_marking_missed(monkeypatch) -> None:
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(
        id=841, broker_account_name="SimRalph-4", current_position=1,
        live_instrument_id="NQ.v.0", instrument_id="NQ.v.0",
    )
    close = datetime(2026, 9, 28, 20, 0, tzinfo=timezone.utc)
    executor.running = True
    executor.strategies = [strategy]
    executor._snapshot_session_flatten_candidates = lambda: set()
    executor._session_flatten_missed_close = lambda _strategy: close
    executor._session_flatten_missed_dates = {}
    executor._notify_flatten_deadline_missed = AsyncMock(side_effect=[False, True])
    passes = 0

    async def stop_after_retry(_seconds: float) -> None:
        nonlocal passes
        passes += 1
        if passes == 2:
            executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_retry)
    await executor._session_flatten_deadline_monitor()

    assert executor._notify_flatten_deadline_missed.await_count == 2
    assert executor._session_flatten_missed_dates[strategy.id] == close


@pytest.mark.asyncio
async def test_sunday_reopen_allows_one_strictly_verified_close(monkeypatch) -> None:
    clock = FakeClock(datetime.now(ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(id=841, broker_account_name="SimRalph-4", current_position=1)
    executor.ct_trader = broker
    executor._is_cme_market_open = lambda **_kwargs: True
    executor._is_cme_exit_send_safe = lambda **_kwargs: True
    executor._notify_flatten_deadline_missed = AsyncMock()
    executor._claim_ambiguous_close_intent = lambda *_args: True
    executor._clear_close_intent_if_no_open_ledger = lambda *_args: True

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    assert await executor._flatten_with_verify(strategy, "NQ.v.0", retries=1, sleep_s=0) is True
    assert len(broker.send_times) == 1
    assert broker.open is False
    assert broker.reads == [("SimRalph-4", True), ("SimRalph-4", True)]


@pytest.mark.asyncio
async def test_session_close_empty_snapshot_and_ack_without_native_fill_keeps_ledger_open(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.hide_after_send = True  # valid-looking transient empty verification snapshot
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1
    assert strategy.current_position == 1
    executor._close_position.assert_not_called()
    executor._quarantine_orphan.assert_called_once_with(
        strategy, "NQ.v.0", suppress_recovery=True,
    )
    executor._notify_flatten_failure.assert_awaited_once_with(
        strategy, "NQ.v.0", force_safety_page=True,
    )


def test_early_close_moves_flatten_deadline_and_reconcile_guard_forward(monkeypatch) -> None:
    from src.utils import trading_calendar

    early_close_utc = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)  # 13:00 ET
    monkeypatch.setattr(
        trading_calendar, "get_early_close",
        lambda day, root, **_kwargs: early_close_utc
        if day == early_close_utc.date() and root == "NQ" else None,
    )
    clock = FakeClock(datetime(2026, 11, 27, 12, 58, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)

    assert executor._session_flatten_due(strategy) is False
    assert executor._reconcile_deferred_for_session_flatten() is False

    clock.now = datetime(2026, 11, 27, 12, 59, tzinfo=ET)
    assert executor._session_flatten_due(strategy) is True
    assert executor._reconcile_deferred_for_session_flatten() is True

    # The configured session remains active after this product-specific halt,
    # but the monitor owns/pages the missed 13:00 ET product deadline.
    clock.now = datetime(2026, 11, 27, 13, 1, tzinfo=ET)
    assert executor._session_flatten_due(strategy) is False
    # Once the product halt has passed, its negative minutes-to-close value
    # must not keep reconciliation deferred until the configured 17:00 close.
    assert strategy.session.is_active(clock.now) is True
    assert executor._reconcile_deferred_for_session_flatten() is False
    assert executor._session_flatten_missed_close(strategy) == datetime(
        2026, 11, 27, 13, 0, tzinfo=ET,
    )


def test_product_calendar_failure_does_not_stall_reconcile_far_from_close(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 28, 12, 0, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))

    def calendar_failure(*_args, **_kwargs):
        raise RuntimeError("calendar unavailable")

    monkeypatch.setattr(executor, "_session_product_early_close", calendar_failure)

    # The mapped-product calendar is unavailable, but the known configured
    # close is hours away; do not globally starve reconciliation.
    assert executor._reconcile_deferred_for_session_flatten() is False

    # The configured close remains an authoritative fallback guard.
    clock.now = datetime(2026, 9, 28, 16, 59, tzinfo=ET)
    assert executor._reconcile_deferred_for_session_flatten() is True


def test_regular_flatten_deadline_is_unchanged_without_product_early_close(monkeypatch) -> None:
    from src.utils import trading_calendar

    monkeypatch.setattr(trading_calendar, "get_early_close", lambda *_args, **_kwargs: None)
    clock = FakeClock(datetime(2026, 9, 28, 16, 58, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))

    assert executor._session_flatten_due(strategy) is False
    clock.now = datetime(2026, 9, 28, 16, 59, tzinfo=ET)
    assert executor._session_flatten_due(strategy) is True


def test_position_opened_after_early_close_keeps_configured_missed_deadline(monkeypatch) -> None:
    """A late entry cannot consume the early-close alert key for the real end."""
    from src.utils import trading_calendar

    early_close_utc = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)  # 13:00 ET
    monkeypatch.setattr(
        trading_calendar, "get_early_close",
        lambda day, root, **_kwargs: early_close_utc
        if day == early_close_utc.date() and root == "NQ" else None,
    )
    opened_at = datetime(2026, 11, 27, 18, 0, 30, tzinfo=timezone.utc)
    clock = FakeClock(datetime(2026, 11, 27, 13, 1, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    strategy.last_signal_time = opened_at
    db = MagicMock()
    db.__enter__.return_value = db
    db.__exit__.return_value = None
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=opened_at,
    )
    monkeypatch.setattr(ex_mod, "get_db", lambda: db)

    assert strategy.session.is_active(clock.now) is True
    assert executor._session_flatten_missed_close(strategy) is None

    async def stop_after_one_pass(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_one_pass)
    asyncio.run(executor._session_flatten_deadline_monitor())
    assert executor._session_flatten_missed_dates == {}
    executor._notify_flatten_deadline_missed.assert_not_awaited()

    # At the configured 17:00 ET end, the same still-open ledger position has
    # now actually missed its session deadline. It must receive its own alert.
    clock.now = datetime(2026, 11, 27, 17, 1, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == datetime(
        2026, 11, 27, 17, 0, tzinfo=ET,
    )
    executor.running = True
    asyncio.run(executor._session_flatten_deadline_monitor())
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert executor._session_flatten_missed_dates[strategy.id] == datetime(
        2026, 11, 27, 22, 0, tzinfo=timezone.utc,
    )


def test_early_close_alert_does_not_dedupe_later_configured_close_after_reopen(monkeypatch) -> None:
    from src.utils import trading_calendar

    early_close = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)  # 13:00 ET
    monkeypatch.setattr(
        trading_calendar, "get_early_close",
        lambda day, root, **_kwargs: early_close
        if day == early_close.date() and root == "NQ" else None,
    )
    clock = FakeClock(datetime(2026, 11, 27, 13, 1, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    strategy.last_signal_time = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    db = MagicMock()
    db.__enter__.return_value = db
    db.__exit__.return_value = None
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(ex_mod, "get_db", lambda: db)

    async def stop_after_one_pass(_seconds: float) -> None:
        executor.running = False

    monkeypatch.setattr(ex_mod.asyncio, "sleep", stop_after_one_pass)
    asyncio.run(executor._session_flatten_deadline_monitor())
    assert executor._notify_flatten_deadline_missed.await_count == 1
    assert executor._session_flatten_missed_dates[strategy.id] == early_close

    # Model an external same-quantity reopen with unchanged in-memory signal
    # time after the early close. Its actual configured-session miss is a
    # distinct deadline and therefore gets a distinct alert key.
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=datetime(2026, 11, 27, 18, 0, 30, tzinfo=timezone.utc),
    )
    cache = executor._session_position_opened_at_cache[strategy.id]
    executor._session_position_opened_at_cache[strategy.id] = (
        cache[0], ex_mod._time_mod.monotonic() - 1.0, cache[2],
    )
    clock.now = datetime(2026, 11, 27, 17, 1, tzinfo=ET)
    assert executor._session_flatten_missed_close(strategy) == datetime(
        2026, 11, 27, 17, 0, tzinfo=ET,
    )
    executor.running = True
    asyncio.run(executor._session_flatten_deadline_monitor())
    assert executor._notify_flatten_deadline_missed.await_count == 2
    assert executor._session_flatten_missed_dates[strategy.id] == datetime(
        2026, 11, 27, 22, 0, tzinfo=timezone.utc,
    )


def test_session_position_open_time_cache_expires_for_external_reopen(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 11, 27, 13, 1, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    strategy.last_signal_time = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    first_open = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)
    reopened_at = datetime(2026, 11, 27, 18, 0, 30, tzinfo=timezone.utc)
    db = MagicMock()
    db.__enter__.return_value = db
    db.__exit__.return_value = None
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=first_open,
    )
    monkeypatch.setattr(ex_mod, "get_db", lambda: db)

    assert executor._session_position_opened_at(strategy) == first_open.astimezone(ET)
    cache = executor._session_position_opened_at_cache[strategy.id]
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=reopened_at,
    )
    # Simulate a close/reopen in the ledger while quantity and signal time stay
    # unchanged. Expiry forces a fresh exact ledger identity read.
    executor._session_position_opened_at_cache[strategy.id] = (
        cache[0], ex_mod._time_mod.monotonic() - 1.0, cache[2],
    )

    assert executor._session_position_opened_at(strategy) == reopened_at.astimezone(ET)
    assert db.execute.call_count == 2


@pytest.mark.asyncio
async def test_session_close_requires_matching_native_exit_and_no_working_orders(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert len(broker.executions) == 1
    assert strategy.current_position == 0
    executor._close_position.assert_called_once()
    assert executor._close_position.call_args.args[1:] == (21004.25, "flatten", 21004.25)


@pytest.mark.asyncio
async def test_session_close_requires_native_filled_order_event(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    executor, strategy = _executor(clock, broker)
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = []
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(ex_mod, "get_db", lambda: context)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert len(broker.executions) == 1
    assert strategy.current_position == 1
    executor._close_position.assert_not_called()
    executor._quarantine_orphan.assert_called_once_with(
        strategy, "NQ.v.0", suppress_recovery=True,
    )


@pytest.mark.asyncio
async def test_session_close_accepts_path_scoped_fill_without_repeated_account(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    original_flatten = broker.flatten_position

    async def flatten_without_row_account(account_name, instrument):
        result = await original_flatten(account_name, instrument)
        broker.executions[-1].pop("account")
        return result

    broker.flatten_position = flatten_without_row_account

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 0
    executor._close_position.assert_called_once()
    executor._close_position.assert_called_once()


@pytest.mark.asyncio
async def test_session_close_pages_unknown_calendar_and_retries_before_cutoff(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    from src.utils import trading_calendar

    calendar = {"available": False}

    def early_close(_day, _root, *, fail_closed):
        assert fail_closed is True
        if not calendar["available"]:
            raise RuntimeError("transient product calendar outage")
        return None

    monkeypatch.setattr(trading_calendar, "get_early_close", early_close)
    executor._cme_market_open_status = lambda **_kwargs: cme_exit_market_status(
        clock.now, "NQ.v.0",
    )
    await executor._flatten_session_strategy(strategy)

    assert broker.send_times == []
    assert strategy.current_position == 1
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert executor._notify_flatten_deadline_missed.await_args.kwargs == {
        "alert_class": "calendar_unavailable",
    }
    executor._close_position.assert_not_called()
    assert strategy.id not in executor._session_flatten_attempted_dates
    assert strategy.id not in executor._session_flatten_missed_dates
    assert executor._session_flatten_calendar_retry_at[strategy.id] == clock.now + timedelta(seconds=5)

    calendar["available"] = True
    await executor._flatten_session_strategy(strategy)
    assert broker.send_times == []  # bounded backoff prevents a hot retry loop
    clock.advance(5)
    await executor._flatten_session_strategy(strategy)
    assert len(broker.send_times) == 1
    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_session_close_send_calendar_unknown_retries_before_cutoff(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    from src.utils import trading_calendar

    calendar = {"available": False}

    def early_close(_day, _root, *, fail_closed):
        assert fail_closed is True
        if not calendar["available"]:
            raise RuntimeError("transient product calendar outage")
        return None

    monkeypatch.setattr(trading_calendar, "get_early_close", early_close)
    # The initial open-market read already succeeded; only the final send-safe
    # calendar refresh is unknown on the first pass.
    executor._cme_market_open_status = lambda **_kwargs: True
    executor._cme_exit_send_status = lambda **_kwargs: cme_exit_send_status(
        "NQ.v.0", clock.now,
    )

    await executor._flatten_session_strategy(strategy)

    assert broker.send_times == []
    assert strategy.current_position == 1
    assert strategy.id not in executor._session_flatten_attempted_dates
    assert strategy.id not in executor._session_flatten_missed_dates
    executor._notify_flatten_deadline_missed.assert_awaited_once()
    assert executor._notify_flatten_deadline_missed.await_args.kwargs == {
        "alert_class": "calendar_unavailable",
    }

    # Calendar data recovers with time remaining before the actual close/cutoff.
    calendar["available"] = True
    await executor._flatten_session_strategy(strategy)
    assert broker.send_times == []  # retry is paced at 5s, not every monitor tick
    clock.advance(5)
    await executor._flatten_session_strategy(strategy)
    assert len(broker.send_times) == 1
    assert broker.send_times[0] == clock.now
    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_tradovate_session_close_false_result_preserves_ledger() -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)
    executor.broker = "tradovate"
    executor.trader = SimpleNamespace(flatten_position=AsyncMock(return_value=False))
    strategy.tradovate_account_id = 5
    strategy.contract_id = 123

    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 1
    executor._close_position.assert_not_called()
    executor._quarantine_orphan.assert_called_once_with(
        strategy, "NQ.v.0", suppress_recovery=False,
    )


@pytest.mark.asyncio
async def test_session_close_uses_exact_native_partial_fill_vwap(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.close_on_send = True
    stamp = int(clock.now.astimezone(timezone.utc).timestamp() * 1000)
    broker.executions = [
        {"account": "SimRalph-4", "instrument": "NQ DEC26", "marketPosition": "Short",
         "isExit": True, "quantity": 1, "price": price, "orderId": "close-order-1",
         "epoch": stamp}
        for price in (21004.0, 21004.5)
    ]
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    strategy.current_position = 2
    broker.net_pos = 2

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert executor._close_position.call_args.args[1:] == (21004.25, "flatten", 21004.25)
    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_session_close_quarantines_when_broker_fill_cannot_be_committed(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    executor, strategy = _executor(clock, broker)
    executor._close_position.side_effect = None
    executor._close_position.return_value = False

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 1
    executor._quarantine_orphan.assert_called_once_with(
        strategy, "NQ.v.0", suppress_recovery=True,
    )
    executor._notify_flatten_failure.assert_awaited_once_with(
        strategy, "NQ.v.0", force_safety_page=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"account": "SimRalph-5"},
        {"account": "  "},
        {"instrument": "SIL SEP26"},
        {"marketPosition": "Long"},
        {"quantity": 2},
        {"price": "nan"},
    ],
)
async def test_session_close_rejects_nonmatching_native_exit_evidence(monkeypatch, override) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.close_on_send = True
    broker.executions = [{
        "account": "SimRalph-4",
        "instrument": "NQ DEC26",
        "marketPosition": "Short",
        "isExit": True,
        "quantity": 1,
        "price": 21004.25,
        "orderId": "close-order-1",
        "epoch": int(clock.now.astimezone(timezone.utc).timestamp() * 1000),
        **override,
    }]
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 1
    executor._close_position.assert_not_called()


@pytest.mark.asyncio
async def test_session_close_rejects_future_dated_native_execution(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.close_on_send = True
    future_epoch = int((clock.now + timedelta(seconds=31)).astimezone(timezone.utc).timestamp() * 1000)
    broker.executions = [{
        "account": "SimRalph-4", "instrument": "NQ DEC26", "marketPosition": "Short",
        "isExit": True, "quantity": 1, "price": 21004.25,
        "orderId": "future-order", "epoch": future_epoch,
    }]
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 1
    executor._close_position.assert_not_called()


@pytest.mark.asyncio
async def test_session_close_keeps_ledger_open_while_matching_working_order_remains(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    broker.orders = [{
        "account": "SimRalph-4",
        "instrument": "NQ DEC26",
        "orderId": "protective-stop",
        "quantity": 1,
    }]
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 1
    executor._close_position.assert_not_called()


@pytest.mark.asyncio
async def test_session_close_ignores_explicit_zero_remaining_order(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    broker.orders = [{
        "account": "SimRalph-4", "instrument": "NQ DEC26",
        "orderId": "already-filled", "remainingQuantity": 0,
    }]
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 0


@pytest.mark.asyncio
async def test_session_close_fails_closed_on_unknown_account_order_row(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    broker.orders = [{
        "account": "  ", "instrument": "NQ DEC26",
        "orderId": "unknown-account-working-order", "quantity": 1,
    }]
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert strategy.current_position == 1
    executor._close_position.assert_not_called()


@pytest.mark.asyncio
async def test_session_close_rechecks_flat_after_fill_and_order_evidence(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 27, 18, 1, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    broker.reopen_after_first_empty = True
    executor, strategy = _executor(clock, broker)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    await executor._flatten_session_strategy(strategy)

    assert broker.position_reads == 2
    assert strategy.current_position == 1
    executor._close_position.assert_not_called()
