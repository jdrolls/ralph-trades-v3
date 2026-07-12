"""Regression tests for issue #975 post-close follower divergence checks."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor


def _executor() -> StrategyExecutor:
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._post_close_follower_check_tasks = set()
    return executor


def _strategy(*, followers: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=975,
        broker_account_name="SimCT-Apex-1",
        instrument_id="RTY.v.0",
        parameters={"tp_ticks": 10, "sl_ticks": 10},
        tick_size=0.1,
        point_value=5.0,
        daily_pnl=0.0,
        total_pnl=0.0,
        follower_accounts=followers or [],
    )


def _closed_position_db() -> MagicMock:
    pos = SimpleNamespace(
        id=1,
        quantity=-2,
        avg_entry_price=2200.0,
        opened_at=None,
        entry_v0_mark=None,
    )
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = 1
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm


def _close_successfully(executor: StrategyExecutor, strategy: SimpleNamespace) -> None:
    with patch("src.live.executor.get_db", return_value=_closed_position_db()), \
         patch.object(executor, "_resolve_exit_fill_price", return_value=(2199.0, "broker")), \
         patch.object(executor, "_save_strategy_state"):
        executor._close_position(strategy, 2199.0)


@pytest.mark.asyncio
async def test_successful_close_with_followers_schedules_post_close_check() -> None:
    executor = _executor()
    strategy = _strategy(followers=["APEX2573690000057"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def post_close_check(_: SimpleNamespace) -> None:
        started.set()
        await release.wait()

    executor._post_close_follower_check = post_close_check

    _close_successfully(executor, strategy)
    await started.wait()

    assert len(executor._post_close_follower_check_tasks) == 1
    task = next(iter(executor._post_close_follower_check_tasks))
    assert not task.done()

    release.set()
    await task
    await asyncio.sleep(0)

    assert executor._post_close_follower_check_tasks == set()


@pytest.mark.asyncio
async def test_successful_close_without_followers_does_not_schedule_check() -> None:
    executor = _executor()
    strategy = _strategy()
    executor._post_close_follower_check = AsyncMock()

    _close_successfully(executor, strategy)
    await asyncio.sleep(0)

    executor._post_close_follower_check.assert_not_called()


@pytest.mark.asyncio
async def test_successful_close_without_follower_accounts_does_not_schedule_check() -> None:
    executor = _executor()
    strategy = _strategy()
    del strategy.follower_accounts
    executor._post_close_follower_check = AsyncMock()

    _close_successfully(executor, strategy)
    await asyncio.sleep(0)

    executor._post_close_follower_check.assert_not_called()


def test_close_without_running_loop_does_not_raise_or_create_coroutine(caplog) -> None:
    executor = _executor()
    strategy = _strategy(followers=["APEX2573690000057"])
    executor._post_close_follower_check = AsyncMock()

    caplog.set_level(logging.DEBUG, logger="src.live.executor")
    _close_successfully(executor, strategy)

    executor._post_close_follower_check.assert_not_called()
    assert "reason=no_running_event_loop" in caplog.text


@pytest.mark.asyncio
async def test_post_close_helper_checks_twice_with_absolute_delays_and_swallows_errors() -> None:
    executor = _executor()
    strategy = _strategy(followers=["APEX2573690000057"])
    executor._check_and_track_follower_divergences = AsyncMock(
        side_effect=[RuntimeError("transient broker failure"), None]
    )
    sleep = AsyncMock()

    with patch("src.live.executor.asyncio.sleep", sleep):
        await executor._post_close_follower_check(strategy)

    assert sleep.await_args_list == [call(5.0), call(10.0)]
    assert executor._check_and_track_follower_divergences.await_count == 2
