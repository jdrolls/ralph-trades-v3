"""Tests for issue #1475: copy-aware follower auto-flatten settle gate."""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live._flatten_recovery import working_orders_with_remaining_qty  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402
from src.live.session import ET, instrument_market_open  # noqa: E402


FOLLOWER = "APEX2573690000054"
INSTRUMENT = "SI.v.0"
OPEN_MARKET_TIME = datetime(2026, 9, 25, 12, 0, tzinfo=ET)


class StrictFollowerBroker:
    """A closeposition ACK is distinct from the modeled broker fill state."""

    def __init__(self) -> None:
        self.open_positions = {(FOLLOWER, INSTRUMENT)}
        self.flatten_position = AsyncMock(side_effect=self._send_closeposition)
        self.get_orders = AsyncMock(return_value=[])

    async def _send_closeposition(self, account: str, instrument: str) -> bool:
        position = (account, instrument)
        if position not in self.open_positions:
            raise AssertionError(f"closeposition requested for non-open position: {position!r}")
        # Model a broker fill separately from the ACK returned below. The test
        # only regards this fake as flat after this modeled fill transition.
        self.open_positions.remove(position)
        return True

    def is_flat(self, account: str, instrument: str) -> bool:
        return (account, instrument) not in self.open_positions


def _use_open_market_seam(ex: StrategyExecutor) -> None:
    """Use real exit-hours policy at a deterministic Friday-open instant."""
    ex._is_cme_market_open = lambda _now=None, instrument=None: instrument_market_open(
        instrument, OPEN_MARKET_TIME,
    )


def _strategy() -> SimpleNamespace:
    return SimpleNamespace(
        id=1475,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=[FOLLOWER],
        live_instrument_id=INSTRUMENT,
        instrument_id=INSTRUMENT,
    )


def _executor() -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex._follower_divergence_streak = {}
    ex._copy_leg_halted = {}
    ex._last_follower_check_ok = False
    ex._record_rejection_event = MagicMock()
    ex._notify_copy_leg_halt = AsyncMock()
    ex._notify_follower_divergence = AsyncMock()
    ex._notify_auto_flatten = AsyncMock()
    ex.ct_trader = MagicMock(
        flatten_position=AsyncMock(return_value=True),
        get_orders=AsyncMock(return_value=[]),
    )
    return ex


def _set_reconfirm(ex: StrategyExecutor, divergences, *, check_ok: bool) -> None:
    async def check(_strategy):
        ex._last_follower_check_ok = check_ok
        return divergences

    ex._check_follower_divergence = AsyncMock(side_effect=check)


async def _handle_and_drain(
    ex: StrategyExecutor,
    strategy: SimpleNamespace,
    *,
    enabled: bool = True,
) -> None:
    settings = SimpleNamespace(
        ralph_auto_flatten_follower_divergence=enabled,
        ralph_follower_divergence_halt_streak=3,
        ralph_copy_aware_flatten_settle_s=0.0,
    )
    with (
        patch("src.config.get_settings", return_value=settings),
        patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)),
    ):
        await ex._handle_follower_divergences(strategy, [(FOLLOWER, 0, 1)])
        tasks = getattr(ex, "_auto_flatten_tasks", set())
        if tasks:
            await asyncio.gather(*tasks)
        await asyncio.sleep(0)


def _auto_flatten_actions(ex: StrategyExecutor) -> list[str]:
    return [
        call.kwargs["action_taken"]
        for call in ex._record_rejection_event.call_args_list
        if call.kwargs.get("event_type") == "auto_flatten_attempt"
    ]


@pytest.mark.asyncio
async def test_resolves_during_settle_does_not_flatten():
    ex = _executor()
    _set_reconfirm(ex, [], check_ok=True)

    await _handle_and_drain(ex, _strategy())

    assert ex.ct_trader.flatten_position.await_count == 0
    assert _auto_flatten_actions(ex) == ["resolved_during_settle"]


@pytest.mark.asyncio
async def test_still_naked_after_settle_defers_without_native_fill_proof():
    ex = _executor()
    ex.ct_trader = StrictFollowerBroker()
    _use_open_market_seam(ex)
    _set_reconfirm(ex, [(FOLLOWER, 0, 1)], check_ok=True)

    await _handle_and_drain(ex, _strategy())

    ex.ct_trader.flatten_position.assert_not_awaited()
    assert not ex.ct_trader.is_flat(FOLLOWER, INSTRUMENT)
    assert _auto_flatten_actions(ex) == ["follower_close_deferred_native_proof_unavailable"]
    row = next(
        call.kwargs
        for call in ex._record_rejection_event.call_args_list
        if call.kwargs.get("event_type") == "auto_flatten_attempt"
    )
    assert row["follower_account"] == FOLLOWER
    assert row["instrument"] == INSTRUMENT
    assert row["action_taken"] == "follower_close_deferred_native_proof_unavailable"
    assert row["follower_pos"] == 1
    ex._notify_auto_flatten.assert_awaited_once_with(
        _strategy(), FOLLOWER, 1, "follower_close_deferred_native_proof_unavailable",
    )


@pytest.mark.asyncio
async def test_degraded_read_during_settle_does_not_flatten():
    ex = _executor()
    _set_reconfirm(ex, [], check_ok=False)

    await _handle_and_drain(ex, _strategy())

    assert ex.ct_trader.flatten_position.await_count == 0
    assert _auto_flatten_actions(ex) == ["settle_reconfirm_read_degraded"]
    ex._notify_auto_flatten.assert_not_awaited()


@pytest.mark.asyncio
async def test_working_bracket_blocks_flatten():
    ex = _executor()
    ex.ct_trader.get_orders.return_value = [{"orderId": "stop-1", "instrument": "SI", "quantity": 1}]
    _set_reconfirm(ex, [(FOLLOWER, 0, 1)], check_ok=True)

    await _handle_and_drain(ex, _strategy())

    assert ex.ct_trader.flatten_position.await_count == 0
    assert _auto_flatten_actions(ex)[0].startswith("working_order_present:")


@pytest.mark.asyncio
async def test_unreadable_orders_blocks_flatten():
    ex = _executor()
    ex.ct_trader.get_orders.side_effect = RuntimeError("CT unavailable")
    _set_reconfirm(ex, [(FOLLOWER, 0, 1)], check_ok=True)

    await _handle_and_drain(ex, _strategy())

    assert ex.ct_trader.flatten_position.await_count == 0
    assert _auto_flatten_actions(ex)[0].startswith("working_order_check_failed:")


@pytest.mark.asyncio
async def test_critical_page_fires_before_settle():
    """The CRITICAL naked-follower page must not wait on the settle window.

    Uses a REAL (non-zero) settle so "fired immediately" is a live assertion rather
    than a tautology: the page must be observable while the gate task is still
    pending inside its sleep.
    """
    ex = _executor()
    _set_reconfirm(ex, [(FOLLOWER, 0, 1)], check_ok=True)
    strategy = _strategy()
    settings = SimpleNamespace(
        ralph_auto_flatten_follower_divergence=True,
        ralph_follower_divergence_halt_streak=3,
        ralph_copy_aware_flatten_settle_s=30.0,
    )
    with (
        patch("src.config.get_settings", return_value=settings),
        patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)),
    ):
        await ex._handle_follower_divergences(strategy, [(FOLLOWER, 0, 1)])
        # Let the page coroutine (ensure_future) and the gate task both start.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        tasks = getattr(ex, "_auto_flatten_tasks", set())
        assert len(tasks) == 1
        gate_task = next(iter(tasks))
        # Page already delivered while the flatten decision is still settling.
        ex._notify_follower_divergence.assert_awaited_once()
        assert not gate_task.done()
        assert ex.ct_trader.flatten_position.await_count == 0
        assert _auto_flatten_actions(ex) == []

        gate_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gate_task


@pytest.mark.asyncio
async def test_audit_row_carries_post_settle_positions():
    """The recorded row reflects the RECONFIRMED state, not the pre-settle snapshot."""
    ex = _executor()
    ex.ct_trader = StrictFollowerBroker()
    _use_open_market_seam(ex)
    # Pre-settle the caller saw follower_pos=1; the reconfirm sees it grown to 2.
    _set_reconfirm(ex, [(FOLLOWER, 0, 2)], check_ok=True)

    await _handle_and_drain(ex, _strategy())

    ex.ct_trader.flatten_position.assert_not_awaited()
    assert not ex.ct_trader.is_flat(FOLLOWER, INSTRUMENT)
    row = next(
        call.kwargs
        for call in ex._record_rejection_event.call_args_list
        if call.kwargs.get("event_type") == "auto_flatten_attempt"
    )
    assert row["follower_account"] == FOLLOWER
    assert row["instrument"] == INSTRUMENT
    assert row["sim_pos"] == 0
    assert row["follower_pos"] == 2
    assert row["reason"] == "sim_flat_follower_open"
    assert row["action_taken"] == "follower_close_deferred_native_proof_unavailable"
    ex._notify_follower_divergence.assert_awaited_once()


@pytest.mark.asyncio
async def test_flag_off_schedules_nothing():
    ex = _executor()
    _set_reconfirm(ex, [(FOLLOWER, 0, 1)], check_ok=True)

    await _handle_and_drain(ex, _strategy(), enabled=False)

    assert not getattr(ex, "_auto_flatten_tasks", set())
    assert ex.ct_trader.flatten_position.await_count == 0


@pytest.mark.parametrize(
    ("orders", "base_symbol", "expected"),
    [
        ([{"orderId": "no-qty", "instrument": "SI"}], "SI", ["no-qty"]),
        ([{"orderId": "done", "instrument": "SI", "remainingQuantity": 0}], "SI", []),
        ([{"orderId": "open", "instrument": "SI", "quantity": 2}], "SI", ["open"]),
        ([{"orderId": "sil", "instrument": "SIL", "quantity": 1}], "SI", []),
        ([{"orderId": "unknown", "instrument": "SI", "quantity": "not-a-number"}], "SI", ["unknown"]),
    ],
)
def test_working_orders_with_remaining_qty(orders, base_symbol, expected):
    assert working_orders_with_remaining_qty(orders, base_symbol) == expected
