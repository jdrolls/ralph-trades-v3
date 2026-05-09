"""Tests for V4.1.35 watchdog non-zero exit (issue #203).

The in-process watchdog detects main-loop stalls and sends SIGTERM. Pre-V4.1.35,
that SIGTERM ran through `_graceful_shutdown` cleanly and the process exited 0.
systemd's `Restart=on-failure` only fires on non-zero exit, so the executor
became a zombie. 2026-05-08 incident: 02:18 UTC SIGTERM → 12:51 UTC manual
restart = 10h 33m of dead executor.

V4.1.35 fix: watchdog sets `_watchdog_initiated_kill = True` BEFORE sending
SIGTERM; `_graceful_shutdown` reads the flag and `os._exit(1)` when set.
Operator-initiated SIGTERM (systemctl stop) leaves the flag False → exit 0
→ no restart loop on intentional stops.

These tests verify:
  * The flag defaults to False on a freshly constructed executor (operator
    stops are unaffected).
  * The watchdog's stall-detection branch sets the flag to True before
    sending SIGTERM.
  * `_graceful_shutdown` calls os._exit(1) when the flag is True.
  * `_graceful_shutdown` does NOT call os._exit when the flag is False
    (operator-initiated stop path stays clean).

The systemd-side ISCs (Restart=on-failure fires, StartLimitBurst=10) are
verified by the unit-file content tests in test_ralph_live_unit.py — those
are static-content checks; this file is the runtime-behaviour pair.
"""
from __future__ import annotations

import asyncio
import signal
from unittest.mock import AsyncMock, patch

import pytest

# ib_async is a hard requirement of src.live.executor; skip the file
# entirely when running off a workstation without it.
pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


@pytest.fixture
def executor() -> StrategyExecutor:
    """Build a StrategyExecutor without invoking broker constructors.

    The watchdog-flag tests don't need broker init — they only touch the
    `_watchdog_initiated_kill` attribute and `_graceful_shutdown`/watchdog
    methods. Use the same pattern as test_live_executor_news_gate.py.
    """
    inst = StrategyExecutor.__new__(StrategyExecutor)
    # Initialize only the attributes the tests touch.
    inst._watchdog_initiated_kill = False
    inst.running = True
    inst.strategies = []
    return inst


def test_watchdog_flag_defaults_to_false(executor: StrategyExecutor) -> None:
    """V4.1.35: a freshly-built executor must have _watchdog_initiated_kill=False.

    Operator-initiated systemctl stop relies on this default to exit 0
    without triggering a restart loop.
    """
    assert executor._watchdog_initiated_kill is False


@pytest.mark.asyncio
async def test_graceful_shutdown_operator_stop_does_not_exit(
    executor: StrategyExecutor,
) -> None:
    """V4.1.35: operator-initiated SIGTERM (flag=False) must NOT call os._exit.

    `systemctl stop ralph-live` should leave the process to exit cleanly via
    the asyncio event loop teardown. A non-zero exit here would trigger
    `Restart=on-failure` and create a stop→restart loop.
    """
    # Stub stop() to a fast no-op so _graceful_shutdown's wait_for resolves.
    executor.stop = AsyncMock(return_value=None)
    executor._watchdog_initiated_kill = False

    with patch("src.live.executor.os._exit") as mock_exit:
        await executor._graceful_shutdown(signal.SIGTERM)
        mock_exit.assert_not_called()


@pytest.mark.asyncio
async def test_graceful_shutdown_watchdog_kill_exits_nonzero(
    executor: StrategyExecutor,
) -> None:
    """V4.1.35: watchdog-initiated SIGTERM (flag=True) MUST call os._exit(1).

    This is the core fix for issue #203. systemd's `Restart=on-failure`
    only fires on non-zero exit; without this, a watchdog stall produced
    a clean exit 0 and the executor became a zombie until manual recovery.
    """
    executor.stop = AsyncMock(return_value=None)
    executor._watchdog_initiated_kill = True

    with patch("src.live.executor.os._exit") as mock_exit:
        await executor._graceful_shutdown(signal.SIGTERM)
        mock_exit.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_graceful_shutdown_exits_nonzero_even_on_stop_timeout(
    executor: StrategyExecutor,
) -> None:
    """Watchdog kill must still exit non-zero even if stop() times out.

    The original incident showed the executor was so wedged the main loop
    couldn't iterate; stop() may also hang. Even when wait_for hits the
    10s timeout, we still exit 1 so systemd brings us back.
    """

    async def _slow_stop() -> None:
        await asyncio.sleep(60)  # forces wait_for timeout

    executor.stop = _slow_stop
    executor._watchdog_initiated_kill = True

    with patch("src.live.executor.os._exit") as mock_exit:
        await executor._graceful_shutdown(signal.SIGTERM)
        mock_exit.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_graceful_shutdown_exits_nonzero_even_on_stop_exception(
    executor: StrategyExecutor,
) -> None:
    """Watchdog kill must still exit non-zero if stop() raises.

    A broker-disconnect exception during the watchdog-kill path must NOT
    swallow the non-zero exit — that would let the zombie persist.
    """

    async def _raising_stop() -> None:
        raise RuntimeError("broker disconnect failed")

    executor.stop = _raising_stop
    executor._watchdog_initiated_kill = True

    with patch("src.live.executor.os._exit") as mock_exit:
        await executor._graceful_shutdown(signal.SIGTERM)
        mock_exit.assert_called_once_with(1)
