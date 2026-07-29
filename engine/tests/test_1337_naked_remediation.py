"""Regression tests for #1337 naked-position auto-remediation and attribution.

Pollution-immune: these use unbound StrategyExecutor methods with hand-rolled
stubs, following test_575_naked_bracket_flatten.py. They never construct an
executor or contact a real DB, broker, or network.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.test_575_naked_bracket_flatten import (
    _fake_settings as _fake_575_settings,
    _make_strategy as _make_575_strategy,
    _make_stub as _make_575_stub,
)


def _make_strategy(sid=755, instrument="PL.v.0", tp_ticks=70, sl_ticks=14):
    """Reuse #575's strategy factory with the seat-755 replay shape."""
    strategy = _make_575_strategy(sid=sid, tp_ticks=tp_ticks, sl_ticks=sl_ticks)
    strategy.live_instrument_id = instrument
    strategy.instrument_id = instrument.replace(".v.0", "")
    return strategy


def _make_stub(flatten_return=True):
    """Reuse #575's minimal response-path stub and add #1337's stamper."""
    stub = _make_575_stub(flatten_return=flatten_return)
    stub._stamp_position_close_reason = MagicMock()
    return stub


def _fake_settings(auto_flatten=True):
    return _fake_575_settings(auto_flatten=auto_flatten)


@pytest.mark.asyncio
async def test_ac1_default_dispatches_flatten_and_kill_switch_pages_only():
    """AC1 — the shipped default dispatches promptly; the kill switch preserves alert-only."""
    from src.config import Settings
    from src.live.executor import StrategyExecutor

    assert Settings().ralph_auto_flatten_on_naked_bracket is True

    strategy = _make_strategy()
    stub = _make_stub()
    with patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    stub._flatten_with_verify.assert_awaited_once_with(strategy, strategy.live_instrument_id)

    disabled_stub = _make_stub()
    with patch("src.config.get_settings", return_value=_fake_settings(False)):
        await StrategyExecutor._naked_bracket_response(
            disabled_stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    disabled_stub._notify_naked_bracket.assert_awaited_once()
    disabled_stub._flatten_with_verify.assert_not_awaited()
    disabled_stub._stamp_position_close_reason.assert_not_called()


@pytest.mark.asyncio
async def test_ac2_page_precedes_flatten_and_ambiguous_path_never_flattens():
    """AC2 — both branches page first; an ambiguous poll failure cannot flatten."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    order = []
    stub = _make_stub()

    async def notify(*_args):
        order.append("page")

    async def flatten(*_args):
        order.append("flatten")
        return True

    stub._notify_naked_bracket = notify
    stub._flatten_with_verify = flatten
    with patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    assert order == ["page", "flatten"]

    ambiguous_stub = _make_stub()
    with patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._naked_bracket_response(
            ambiguous_stub, strategy, strategy.live_instrument_id, "CT unavailable", False,
        )
    ambiguous_stub._notify_naked_bracket.assert_awaited_once()
    ambiguous_stub._flatten_with_verify.assert_not_awaited()

    failing_stub = _make_stub()
    failing_stub._flatten_with_verify = AsyncMock(side_effect=RuntimeError("CT down"))
    with patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._naked_bracket_response(
            failing_stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    assert failing_stub._notify_naked_bracket.await_count == 2
    assert failing_stub._notify_naked_bracket.await_args_list[0].args[4] == "DISPATCHING"


@pytest.mark.asyncio
async def test_ac3_specific_attribution_precedes_flatten_and_stamp_is_best_effort(caplog):
    """AC3 — naked attribution is first-writer-wins, ordered before dispatch, and nonfatal."""
    from src.live.executor import (
        _CLOSE_REASON_NAKED_BRACKET,
        StrategyExecutor,
    )

    strategy = _make_strategy()
    order = []
    stub = _make_stub()
    stub._stamp_position_close_reason.side_effect = lambda *_args: order.append("stamp")

    async def flatten(*_args):
        order.append("flatten")
        return True

    stub._flatten_with_verify = flatten
    with patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    stub._stamp_position_close_reason.assert_called_once_with(
        strategy, _CLOSE_REASON_NAKED_BRACKET,
    )
    assert order == ["stamp", "flatten"]

    no_flatten_stub = _make_stub()
    with patch("src.config.get_settings", return_value=_fake_settings(False)):
        await StrategyExecutor._naked_bracket_response(
            no_flatten_stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    no_flatten_stub._stamp_position_close_reason.assert_not_called()

    with patch("src.live.executor.get_db", side_effect=RuntimeError("DB unavailable")):
        with caplog.at_level(logging.WARNING, logger="src.live.executor"):
            StrategyExecutor._stamp_position_close_reason(
                _make_stub(), strategy, _CLOSE_REASON_NAKED_BRACKET, pos_id=123,
            )
    assert any("position_close_reason_stamp_failed" in record.message for record in caplog.records)

    close_source = inspect.getsource(StrategyExecutor._close_position)
    critical_update = close_source.split("UPDATE live_positions", 1)[1].split('""")', 1)[0]
    assert "SET closed_at = NOW()" in critical_update
    assert "close_reason" not in critical_update
    assert "self._stamp_position_close_reason(strategy, exit_kind, pos_id=pos.id)" in close_source


def test_ac3_close_reason_stamper_targets_closed_or_open_position_as_needed():
    """AC3 — closed rows use explicit IDs; naked remediation retains open-row lookup."""
    from src.live.executor import _CLOSE_REASON_NAKED_BRACKET, StrategyExecutor

    executed = []

    class FakeDb:
        def execute(self, statement, params):
            executed.append((str(statement), params))
            return MagicMock(rowcount=1)

    class FakeDbContext:
        def __enter__(self):
            return FakeDb()

        def __exit__(self, *_args):
            return False

    strategy = MagicMock(id=755)
    with patch("src.live.executor.get_db", return_value=FakeDbContext()):
        StrategyExecutor._stamp_position_close_reason(
            MagicMock(), strategy, _CLOSE_REASON_NAKED_BRACKET, pos_id=123,
        )
        StrategyExecutor._stamp_position_close_reason(
            MagicMock(), strategy, _CLOSE_REASON_NAKED_BRACKET,
        )

    closed_sql, closed_params = executed[0]
    assert "WHERE id = :pos_id" in closed_sql
    assert "AND close_reason IS NULL" in closed_sql
    assert "closed_at IS NULL" not in closed_sql
    assert closed_params == {"reason": _CLOSE_REASON_NAKED_BRACKET, "pos_id": 123}

    open_sql, open_params = executed[1]
    assert "WHERE id = (" in open_sql
    assert "WHERE live_strategy_id = :sid AND closed_at IS NULL" in open_sql
    assert "AND close_reason IS NULL" in open_sql
    assert open_params == {"reason": _CLOSE_REASON_NAKED_BRACKET, "sid": 755}


def test_ac3_close_reason_stamper_swallows_explicit_position_id_db_failure(caplog):
    """AC3 — explicit closed-row attribution is nonfatal before the migration exists."""
    from src.live.executor import _CLOSE_REASON_NAKED_BRACKET, StrategyExecutor

    with patch("src.live.executor.get_db", side_effect=RuntimeError("DB unavailable")):
        with caplog.at_level(logging.WARNING, logger="src.live.executor"):
            StrategyExecutor._stamp_position_close_reason(
                MagicMock(), MagicMock(id=755), _CLOSE_REASON_NAKED_BRACKET, pos_id=123,
            )

    assert any("position_close_reason_stamp_failed" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_ac4_naked_path_never_issues_global_cancel():
    """AC4 — naked remediation uses only the sibling-safe flatten primitive."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()
    stub.ct_trader.cancel_all_orders.side_effect = AssertionError("global cancel is forbidden")
    with patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, strategy.live_instrument_id, "no Working STOP", True,
        )
    stub.ct_trader.cancel_all_orders.assert_not_called()

    response_source = inspect.getsource(StrategyExecutor._naked_bracket_response)
    flatten_source = inspect.getsource(StrategyExecutor._flatten_with_verify)
    for forbidden in ("cancel_all_orders", "cancelallorders"):
        assert forbidden not in response_source
        assert forbidden not in flatten_source


@pytest.mark.asyncio
async def test_ac5_seat_755_replay_reaches_flatten_within_retry_window():
    """AC5 — PL seat-755 no-STOP replay remediates in seconds, not DLL-guard minutes."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy(755, "PL.v.0", tp_ticks=70, sl_ticks=14)
    stub = _make_stub()
    stub.ct_trader.get_orders = AsyncMock(return_value=[])
    handled = []

    def handle_naked(s, instrument, reason, confirmed_naked):
        handled.append((s, instrument, reason, confirmed_naked))
        task = asyncio.create_task(
            StrategyExecutor._naked_bracket_response(
                stub, s, instrument, reason, confirmed_naked,
            )
        )
        stub._naked_bracket_tasks.add(task)
        task.add_done_callback(stub._naked_bracket_tasks.discard)

    stub._handle_naked_bracket = handle_naked
    sleep_durations = []

    async def fake_sleep(duration):
        sleep_durations.append(duration)

    with patch("asyncio.sleep", new=fake_sleep), \
         patch("src.config.get_settings", return_value=_fake_settings(True)):
        await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "APEX-PL-755")
        await asyncio.gather(*list(stub._naked_bracket_tasks))

    assert stub.ct_trader.get_orders.await_count == 3
    assert len(handled) == 1
    assert handled[0][0] is strategy
    assert handled[0][3] is True
    stub._flatten_with_verify.assert_awaited_once_with(strategy, "PL.v.0")
    assert sum(sleep_durations) <= 2.0


@pytest.mark.asyncio
async def test_ac5_market_only_guard_still_short_circuits():
    """AC5 — no-bracket strategies never poll, page, stamp, or flatten."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy(tp_ticks=0, sl_ticks=0)
    stub = _make_stub()
    stub.ct_trader.get_orders = AsyncMock(return_value=[])
    stub._handle_naked_bracket = MagicMock()

    await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "APEX-PL-755")

    stub.ct_trader.get_orders.assert_not_awaited()
    stub._handle_naked_bracket.assert_not_called()
    stub._notify_naked_bracket.assert_not_awaited()
    stub._stamp_position_close_reason.assert_not_called()
    stub._flatten_with_verify.assert_not_awaited()
