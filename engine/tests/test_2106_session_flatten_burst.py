"""#2106: the session-close pass must not burst CrossTrade into HTTP 429.

Covers: copy-master-first bounded dispatch with a start stagger, the one batched
strict positions read per pass (confirm-only, bounded age, per-account
fallback), jittered exponential backoff for unverified preflights, bounded
verify re-reads that never resend a close, and copy-master orphan escalation.
Fixtures are reused from the #2026 deadline suite so the production flow runs.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

from src.crosstrade.client import CrossTradeAPIError
from src.live import executor as ex_mod
from src.live.session import ET
from tests.test_2026_session_flatten_deadline import (
    FakeClock, StrictBroker, _executor, _session, _stub_nt_filled_order_events,
)


def _seat(strategy_id: int, *, followers=None, real=False) -> SimpleNamespace:
    return SimpleNamespace(
        id=strategy_id, current_position=1, session=_session(),
        broker_account_name=f"SimRalph-{strategy_id}",
        live_instrument_id="NQ.v.0", instrument_id="NQ.v.0",
        orphan_quarantined_at=None, orphan_recovery_suppressed=False,
        follower_accounts=list(followers or []), has_real_prop_account=real,
    )


def _open_row(account: str = "SimRalph-4", net_pos: int = 1) -> SimpleNamespace:
    return SimpleNamespace(account_name=account, instrument="NQ DEC26", net_pos=net_pos, avg_price=21000.0)


async def _no_sleep(_seconds: float) -> None:
    return None


_native_sleep = asyncio.sleep


class BatchBroker(StrictBroker):
    """StrictBroker that also serves the strict global (strict_rows) read."""

    async def get_positions(self, account_name=None, raise_on_degraded=False, strict_rows=False):
        if account_name is None:
            assert strict_rows, "the batched session read must request strict row validation"
        return await StrictBroker.get_positions(self, account_name, raise_on_degraded)


# 1 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_copy_masters_dispatch_first_and_concurrency_is_capped(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 0, tzinfo=ET))
    executor, _ = _executor(clock, StrictBroker(clock, fill_on_send=False))
    sims = [_seat(i) for i in range(1, 15)]
    masters = [_seat(50, followers=["APEX-1"]), _seat(51, real=True)]
    executor.strategies = sims[:3] + [masters[0]] + sims[3:] + [masters[1]]
    executor._take_session_flatten_batch_snapshot = AsyncMock(return_value=None)
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: 0.02)

    in_flight = 0
    max_in_flight = 0
    starts: list[tuple[int, float]] = []

    async def fake_flatten(strategy, batch_snapshot=None, send_slot=None):
        nonlocal in_flight, max_in_flight
        await send_slot.acquire()
        try:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            starts.append((strategy.id, _time.monotonic()))
            await asyncio.sleep(0.4)  # longer than cap x stagger, so the cap binds
            in_flight -= 1
        finally:
            send_slot.release()

    executor._flatten_session_strategy = fake_flatten
    await executor._flatten_session_snapshot({s.id for s in executor.strategies})

    order = [sid for sid, _ in starts]
    assert order[:2] == [50, 51], "copy-master / real-follower seats start first"
    assert order[2:] == [s.id for s in sims], "fleet order is stable within the sim group"
    assert max_in_flight == ex_mod._SESSION_FLATTEN_CONCURRENCY, "cap reached, never exceeded"
    gaps = [b - a for (_, a), (_, b) in zip(starts, starts[1:])]
    assert all(gap >= 0.018 for gap in gaps), gaps


@pytest.mark.asyncio
async def test_already_claimed_seats_take_no_batch_read_or_stagger() -> None:
    """The 250ms monitor must not re-read positions for already-claimed seats."""
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 0, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    executor._session_flatten_attempted_dates[strategy.id] = clock.now.date()
    executor._take_session_flatten_batch_snapshot = AsyncMock(return_value=None)
    executor._flatten_session_strategy = AsyncMock()

    await executor._flatten_session_snapshot({strategy.id})

    executor._take_session_flatten_batch_snapshot.assert_not_awaited()
    executor._flatten_session_strategy.assert_not_awaited()


# 2 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_batch_snapshot_confirms_open_seat_without_per_account_read(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = BatchBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)

    result = await executor._strict_session_position_preflight(
        strategy, "NQ.v.0", batch_snapshot=(_time.monotonic(), [_open_row(), _open_row("SimRalph-other")]),
    )
    assert result[0] is True
    assert broker.reads == [], "batch confirmation must not issue a per-account read"

    # Full pass: exactly one global strict read; per-account reads are only the
    # two post-send verification reads.
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    await executor._flatten_session_snapshot({strategy.id})
    assert len(broker.send_times) == 1
    assert strategy.current_position == 0
    assert broker.reads[0] == (None, True)
    assert broker.reads.count((None, True)) == 1
    assert broker.reads.count(("SimRalph-4", True)) == 2


# 3 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "batch_rows",
    [
        [],
        [_open_row("SimRalph-other")],
        [_open_row(net_pos=2)],  # quantity mismatch in the batch
        [_open_row(), _open_row()],  # duplicate rows in the batch
        [SimpleNamespace(account_name="", instrument="NQ DEC26", net_pos=1)],  # unattributable
    ],
    ids=["empty", "other-account", "qty-mismatch", "duplicate", "blank-account"],
)
async def test_seat_not_confirmed_by_batch_falls_back_and_never_reads_flat_from_batch(batch_rows) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)

    # Broker per-account read says OPEN: the batch's absence must not win.
    open_result = await executor._strict_session_position_preflight(
        strategy, "NQ.v.0", batch_snapshot=(_time.monotonic(), batch_rows),
    )
    assert open_result[0] is True
    assert broker.reads == [("SimRalph-4", True)]

    # Broker per-account read says FLAT: "flat" comes only from that strict read.
    broker.open = False
    broker.reads.clear()
    flat_result = await executor._strict_session_position_preflight(
        strategy, "NQ.v.0", batch_snapshot=(_time.monotonic(), batch_rows),
    )
    assert flat_result[0] is False
    assert broker.reads == [("SimRalph-4", True)]


# 4 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raises", "times_out"])
async def test_batch_snapshot_failure_falls_back_to_per_account_for_all_seats(monkeypatch, failure) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.open = False  # every seat is broker-flat: no send, preflight only
    executor, first = _executor(clock, broker)
    second = _seat(77)
    executor.strategies = [first, second]
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: 0.0)
    monkeypatch.setattr(ex_mod, "_SESSION_FLATTEN_BATCH_SNAPSHOT_TIMEOUT_SECONDS", 0.01)
    per_account: list[str] = []

    async def positions(account_name=None, raise_on_degraded=False, strict_rows=False):
        assert raise_on_degraded
        if account_name is None:
            assert strict_rows
            if failure == "raises":
                raise CrossTradeAPIError("429 retries exhausted")
            await asyncio.Event().wait()
        per_account.append(account_name)
        return []

    broker.get_positions = positions
    assert await executor._take_session_flatten_batch_snapshot() is None

    await executor._flatten_session_snapshot({first.id, second.id})
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))
    assert sorted(per_account) == ["SimRalph-4", "SimRalph-77"]
    assert broker.send_times == []


# 5 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_stale_batch_snapshot_is_not_used() -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    broker.open = False
    executor, strategy = _executor(clock, broker)
    stale = _time.monotonic() - ex_mod._SESSION_FLATTEN_BATCH_SNAPSHOT_MAX_AGE_SECONDS - 1

    result = await executor._strict_session_position_preflight(
        strategy, "NQ.v.0", batch_snapshot=(stale, [_open_row()]),
    )

    # A stale row saying "open" must not authorize a send; the fresh strict
    # per-account read (flat) is authoritative.
    assert result[0] is False
    assert broker.reads == [("SimRalph-4", True)]


# 6 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_unverified_preflight_backoff_grows_with_jitter_and_resets(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 56, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    jitter_calls: list[tuple[float, float]] = []

    def jitter(low, high):
        jitter_calls.append((low, high))
        return high  # deterministic: the top of each full-jitter window

    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", jitter)
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    real_positions = broker.get_positions
    degraded = {"on": True}

    async def positions(account_name=None, raise_on_degraded=False):
        if degraded["on"]:
            raise asyncio.TimeoutError()
        return await real_positions(account_name, raise_on_degraded)

    broker.get_positions = positions
    delays = []
    for _ in range(4):
        await executor._flatten_session_strategy(strategy)
        retry_at = executor._session_flatten_calendar_retry_at[strategy.id]
        delays.append((retry_at - clock.now).total_seconds())
        # Not yet due: the claim gate refuses an early retry.
        assert executor._session_flatten_attempt_claimable(strategy) is False
        clock.advance(delays[-1])

    assert jitter_calls == [(5.0, 10.0), (5.0, 20.0), (5.0, 30.0), (5.0, 30.0)]
    assert delays == [10.0, 20.0, 30.0, 30.0]
    assert broker.send_times == []
    assert executor._session_flatten_preflight_retry_counts[strategy.id][1] == 4

    # A jittered draw is honoured inside the window (not a fixed step).
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: 7.25)
    other = _seat(91)
    assert executor._defer_session_flatten_for_preflight_retry(other, clock.now) == 7.25

    # A successful preflight + send resets the strategy's counter.
    degraded["on"] = False
    await executor._flatten_session_strategy(strategy)
    assert len(broker.send_times) == 1
    assert strategy.id not in executor._session_flatten_preflight_retry_counts

    # A new session date resets (and prunes) prior-day counters.
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: high)
    next_day = clock.now + timedelta(days=1)
    assert executor._defer_session_flatten_for_preflight_retry(_seat(92), next_day) == 10.0
    assert other.id not in executor._session_flatten_preflight_retry_counts
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))


# 7 / 8 ─────────────────────────────────────────────────────────────────────
def _verify_read_failures(broker: StrictBroker, fail_reads: int) -> None:
    """Fail the first ``fail_reads`` post-send position reads with 429 exhaustion."""
    real_positions = broker.get_positions
    remaining = {"n": fail_reads}

    async def positions(account_name=None, raise_on_degraded=False):
        if broker.send_times and remaining["n"] > 0:
            remaining["n"] -= 1
            raise CrossTradeAPIError("Request failed after 3 retries")
        return await real_positions(account_name, raise_on_degraded)

    broker.get_positions = positions


@pytest.mark.asyncio
async def test_transient_verify_read_failure_is_reread_not_orphaned(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    executor._quarantine_failed_flatten = MagicMock()
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", record_sleep)
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: (low + high) / 2)
    _verify_read_failures(broker, 1)
    caplog.set_level(logging.WARNING)

    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1, "the close is never resent"
    assert strategy.current_position == 0
    executor._quarantine_failed_flatten.assert_not_called()
    executor._notify_flatten_failure.assert_not_awaited()
    assert "ORPHANED" not in caplog.text
    assert "flatten_verify_read_retry:" in caplog.text
    assert 2.0 in sleeps


@pytest.mark.asyncio
async def test_verify_reads_failing_every_time_still_orphan_with_one_send(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    _stub_nt_filled_order_events(monkeypatch, broker)
    executor, strategy = _executor(clock, broker)
    executor._quarantine_failed_flatten = MagicMock()
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", record_sleep)
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: high)
    _verify_read_failures(broker, 10_000)
    caplog.set_level(logging.WARNING)

    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1, "exhausted verify reads must not resend the close"
    assert strategy.current_position == 1
    assert caplog.text.count("flatten_verify_read_retry:") == 3
    assert "session_flatten_failed_after_retries" in caplog.text and "ORPHANED" in caplog.text
    executor._quarantine_failed_flatten.assert_called_once()
    executor._notify_flatten_failure.assert_awaited_once_with(
        strategy, "NQ.v.0", force_safety_page=True,
    )
    # Bounded: the verify re-read budget stays within ~20s (3s settle excluded).
    assert sum(sleeps) - 3.0 <= 20.0


@pytest.mark.asyncio
async def test_completed_still_open_verify_is_not_retried(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)  # ACK, no fill: still open
    executor, strategy = _executor(clock, broker)
    executor._quarantine_failed_flatten = MagicMock()
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    caplog.set_level(logging.WARNING)

    await executor._flatten_session_strategy(strategy)

    assert len(broker.send_times) == 1
    assert "flatten_verify_read_retry:" not in caplog.text
    assert "flatten_verify_failed:" in caplog.text
    executor._quarantine_failed_flatten.assert_called_once()


# 9 ─────────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_copy_master_orphan_logs_and_pages_followers(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=False)
    executor, strategy = _executor(clock, broker)
    strategy.follower_accounts = ["APEX-123", "TPT-9"]
    strategy.has_real_prop_account = False
    strategy.strategy_type_id = 3
    executor._strategy_names = {3: "orb"}
    executor._quarantine_failed_flatten = MagicMock()
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    caplog.set_level(logging.WARNING)

    await executor._flatten_session_strategy(strategy)

    assert "ORPHANED" in caplog.text
    assert (
        "session_flatten_copy_master_orphaned: strategy_id=841 account=SimRalph-4 "
        "followers=APEX-123,TPT-9"
    ) in caplog.text
    assert any(
        r.levelno == logging.CRITICAL and "session_flatten_copy_master_orphaned" in r.getMessage()
        for r in caplog.records
    )

    # The existing safety page (no new send path) carries the follower context.
    import src.config as config_mod
    import src.live._alert_dedup as dedup_mod

    fired: list[str] = []
    monkeypatch.setattr(dedup_mod, "has_fired_once", AsyncMock(return_value=False))
    monkeypatch.setattr(dedup_mod, "record_fired_once", AsyncMock())
    monkeypatch.setattr(
        config_mod, "get_settings",
        lambda: SimpleNamespace(telegram_bot_token="", telegram_chat_id=""),
    )
    monkeypatch.setattr(
        ex_mod, "record_fire", lambda *_a, message=None, **_k: fired.append(message),
    )
    await executor._deliver_session_close_safety_page_once(strategy, "NQ.v.0", 1)
    assert fired and "COPY MASTER" in fired[0]
    assert "APEX-123, TPT-9" in fired[0]

    # A sim-only seat's page is unchanged.
    sim = _seat(5)
    sim.strategy_type_id = 3
    fired.clear()
    await executor._deliver_session_close_safety_page_once(sim, "NQ.v.0", 1)
    assert fired and "COPY MASTER" not in fired[0]


# Review fix 1 ─────────────────────────────────────────────────────────────
_SOL_ROW = {"account": "SimRalph-4", "instrument": "NQ DEC26", "quantity": True, "marketPosition": "UNKNOWN"}


class _RawClient:
    """Fake CrossTradeClient serving raw /positions rows to the REAL trader."""

    def __init__(self, global_rows, account_rows):
        self.global_rows = global_rows
        self.account_rows = account_rows
        self.calls: list[str | None] = []

    async def get_positions(self, account=None, raise_on_degraded=False):
        assert raise_on_degraded
        self.calls.append(account)
        return list(self.global_rows if account is None else self.account_rows)


@pytest.mark.asyncio
async def test_strict_global_read_validates_every_row_like_the_account_read() -> None:
    from src.crosstrade.trading import CrossTradeTrader

    trader = CrossTradeTrader(_RawClient([_SOL_ROW], [_SOL_ROW]))
    # Reproduction: the legacy global read normalizes the bad row into an open long.
    legacy = await trader.get_positions(raise_on_degraded=True)
    assert len(legacy) == 1 and legacy[0].net_pos == 1
    with pytest.raises(CrossTradeAPIError):
        await trader.get_positions(raise_on_degraded=True, strict_rows=True)
    with pytest.raises(CrossTradeAPIError):
        await trader.get_positions("SimRalph-4", raise_on_degraded=True)

    good = [
        {"account": "SimRalph-4", "instrument": "NQ DEC26", "quantity": 1, "marketPosition": "Long"},
        {"account": "SimRalph-9", "instrument": "ES DEC26", "quantity": 2, "marketPosition": "Short"},
    ]
    rows = await CrossTradeTrader(_RawClient(good, [])).get_positions(
        raise_on_degraded=True, strict_rows=True,
    )
    assert [(r.account_name, r.net_pos) for r in rows] == [("SimRalph-4", 1), ("SimRalph-9", -2)]
    # One malformed row anywhere makes the whole global snapshot unusable.
    with pytest.raises(CrossTradeAPIError):
        await CrossTradeTrader(_RawClient(good + [_SOL_ROW | {"account": "SimRalph-77"}], [])).get_positions(
            raise_on_degraded=True, strict_rows=True,
        )


@pytest.mark.asyncio
async def test_sol_malformed_row_disables_batch_and_per_account_read_rejects(monkeypatch, caplog) -> None:
    from src.crosstrade.trading import CrossTradeTrader

    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    executor, strategy = _executor(clock, StrictBroker(clock, fill_on_send=False))
    client = _RawClient([_SOL_ROW], [_SOL_ROW])
    trader = CrossTradeTrader(client)
    trader._instrument_for_nt = lambda _instrument: "NQ 12-26"
    trader.flatten_position = AsyncMock(return_value=True)
    executor.ct_trader = trader
    caplog.set_level(logging.INFO)

    assert await executor._take_session_flatten_batch_snapshot() is None
    await executor._flatten_session_snapshot({strategy.id})
    await asyncio.gather(*tuple(executor._session_preflight_refusal_tasks))

    assert client.calls.count(None) == 2  # direct probe + the pass's batch read
    assert client.calls.count("SimRalph-4") == 1, "fell back to the strict per-account read"
    assert "session_flatten_batch_snapshot_unavailable" in caplog.text
    assert "session_flatten_preflight_batch_confirmed" not in caplog.text
    assert "session_flatten_broker_preflight_unverified_no_send" in caplog.text
    trader.flatten_position.assert_not_awaited()
    assert strategy.current_position == 1


# Review fix 2 ─────────────────────────────────────────────────────────────
class _MultiBroker:
    """Per-account open seats whose post-send verify reads hang."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.hung_reads = 0
        self.release = asyncio.Event()

    def _instrument_for_nt(self, _instrument: str) -> str:
        return "NQ 12-26"

    async def flatten_position(self, account_name: str, _instrument: str) -> bool:
        self.sent.append(account_name)
        return True

    async def get_positions(self, account_name=None, raise_on_degraded=False, strict_rows=False):
        assert raise_on_degraded
        if account_name is None:
            raise CrossTradeAPIError("batch unavailable")
        if account_name in self.sent:
            self.hung_reads += 1
            await self.release.wait()  # verify read stuck behind the rate limiter
            return []
        return [_open_row(account_name)]


@pytest.mark.asyncio
async def test_hung_verifies_do_not_hold_send_slots_for_later_seats(monkeypatch) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 59, 0, tzinfo=ET))
    executor, _ = _executor(clock, StrictBroker(clock, fill_on_send=False))
    broker = _MultiBroker()
    executor.ct_trader = broker
    seats = [_seat(i) for i in range(1, 6)] + [_seat(60, followers=["APEX-60"])]
    executor.strategies = seats
    # A cap below the seat count proves verification does not hold slots.
    monkeypatch.setattr(ex_mod, "_SESSION_FLATTEN_CONCURRENCY", 3)
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: 0.0)
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)

    task = asyncio.create_task(executor._flatten_session_snapshot({s.id for s in seats}))
    for _ in range(500):
        if len(broker.sent) == len(seats) and broker.hung_reads == len(seats):
            break
        await _native_sleep(0.002)

    assert broker.sent[0] == "SimRalph-60", "copy master sends first"
    assert sorted(broker.sent) == sorted(s.broker_account_name for s in seats), (
        "every seat sends although the earlier verifies are still hung"
    )
    assert len(broker.sent) == len(set(broker.sent)) == 6, "exactly one send per seat"
    assert broker.hung_reads == 6 and not task.done(), "verifies are still pending"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_session_verify_phase_respects_overall_deadline_on_a_hung_read(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    executor, strategy = _executor(clock, broker)
    executor._quarantine_failed_flatten = MagicMock()
    real_positions = broker.get_positions

    async def positions(account_name=None, raise_on_degraded=False):
        if broker.send_times:
            await asyncio.Event().wait()
        return await real_positions(account_name, raise_on_degraded)

    broker.get_positions = positions
    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(ex_mod, "_FLATTEN_VERIFY_SESSION_DEADLINE_SECONDS", 0.05)
    caplog.set_level(logging.WARNING)

    started = _time.monotonic()
    await asyncio.wait_for(executor._flatten_session_strategy(strategy), timeout=2.0)

    assert _time.monotonic() - started < 1.0
    assert len(broker.send_times) == 1, "deadline expiry never resends the close"
    assert "flatten_verify_deadline_exceeded:" in caplog.text
    assert "ORPHANED" in caplog.text
    executor._quarantine_failed_flatten.assert_called_once()
    assert strategy.current_position == 1


@pytest.mark.asyncio
async def test_session_verify_rereads_stop_at_overall_deadline(monkeypatch, caplog) -> None:
    clock = FakeClock(datetime(2026, 9, 25, 16, 58, 0, tzinfo=ET))
    broker = StrictBroker(clock, fill_on_send=True)
    executor, strategy = _executor(clock, broker)
    executor._quarantine_failed_flatten = MagicMock()
    _verify_read_failures(broker, 10_000)

    async def short_sleep(seconds: float) -> None:
        await _native_sleep(min(seconds, 0.1))

    monkeypatch.setattr(ex_mod.asyncio, "sleep", short_sleep)
    monkeypatch.setattr(ex_mod, "_session_flatten_jitter", lambda low, high: high)
    monkeypatch.setattr(ex_mod, "_FLATTEN_VERIFY_SESSION_DEADLINE_SECONDS", 0.15)
    caplog.set_level(logging.WARNING)

    started = _time.monotonic()
    await executor._flatten_session_strategy(strategy)

    assert _time.monotonic() - started < 1.0
    assert len(broker.send_times) == 1
    assert "flatten_verify_deadline_exceeded:" in caplog.text
    assert caplog.text.count("flatten_verify_read_retry:") < 3, "budget cut the re-reads short"
    assert "ORPHANED" in caplog.text
    executor._quarantine_failed_flatten.assert_called_once()


# Review round 2 ───────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_fifty_seats_with_slow_acks_all_send_before_cutoff(monkeypatch) -> None:
    """Sol's timing harness, time-scaled 10x: production cap and stagger, 3s ACKs.

    Dispatch at 16:59:00 ET; the exit-send cutoff is 16:59:40. Every seat must
    send well inside it, copy masters in the first wave.
    """
    scale = 0.1  # 1 virtual second = 0.1 real seconds
    origin = datetime(2026, 9, 25, 16, 59, tzinfo=ET)
    started = _time.monotonic()

    class ScaledClock:
        @property
        def now(self) -> datetime:
            return origin + timedelta(seconds=(_time.monotonic() - started) / scale)

    clock = ScaledClock()
    seats = [_seat(i) for i in range(1, 49)] + [
        _seat(49, followers=["APEX-49"]), _seat(50, real=True),
    ]
    sent: list[tuple[str, float]] = []

    class Broker:
        def _instrument_for_nt(self, _instrument):
            return "NQ 12-26"

        async def get_positions(self, account_name=None, raise_on_degraded=False, strict_rows=False):
            assert raise_on_degraded
            if account_name is None:
                assert strict_rows
                return [_open_row(s.broker_account_name) for s in seats]
            return [] if any(a == account_name for a, _ in sent) else [_open_row(account_name)]

        async def flatten_position(self, account_name, _instrument):
            sent.append((account_name, (clock.now - origin).total_seconds()))
            await _native_sleep(3 * scale)  # 3s webhook ACK latency
            return True

        async def get_executions(self, *_a, **_k):
            return []

        async def get_orders(self, *_a, **_k):
            return []

    executor, _ = _executor(clock, Broker())
    executor.strategies = seats
    executor._quarantine_failed_flatten = MagicMock()

    async def scaled_sleep(seconds: float) -> None:
        await _native_sleep(max(0.0, seconds) * scale)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", scaled_sleep)
    await executor._flatten_session_snapshot({s.id for s in seats})

    assert len(sent) == 50 and len({a for a, _ in sent}) == 50
    assert executor._notify_flatten_deadline_missed.await_count == 0, "no cutoff refusals"
    assert max(t for _, t in sent) <= 20.0, sent[-1]
    first_wave = [a for a, _ in sent[: ex_mod._SESSION_FLATTEN_CONCURRENCY]]
    assert first_wave[:2] == ["SimRalph-49", "SimRalph-50"], "copy masters send first"


@pytest.mark.asyncio
async def test_cancelled_during_stagger_returns_the_send_slot() -> None:
    semaphore = asyncio.Semaphore(1)
    pacing = asyncio.Event()

    async def hung_pace() -> None:
        pacing.set()
        await asyncio.Event().wait()

    slot = ex_mod._SessionFlattenSendSlot(semaphore, hung_pace)
    executor = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    task = asyncio.create_task(executor._flatten_session_strategy(object(), send_slot=slot))
    await pacing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert slot._held is False
    await asyncio.wait_for(semaphore.acquire(), timeout=0.5)  # permit not leaked


def test_verify_deadline_exceeds_fleet_rate_limited_verify_queue() -> None:
    """2026-10-08 regression: a 25s verify budget expired on all 16 seats while
    their verify reads were merely queued behind the 1 req/s client limiter,
    falsely quarantining every filled close. The budget must cover a 50-seat
    fleet doing ~5 verify reads each through that limiter."""
    from src.crosstrade.client import MAX_REQUESTS_PER_MINUTE

    seats, reads_per_seat = 50, 5
    queued_s = seats * reads_per_seat * (60.0 / MAX_REQUESTS_PER_MINUTE)
    assert ex_mod._FLATTEN_VERIFY_SESSION_DEADLINE_SECONDS > queued_s
