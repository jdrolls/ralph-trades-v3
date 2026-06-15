"""PR #623: tests for the heartbeat / feed-recovery decouple.

The 2026-06-15 incident: a hung IB-Gateway resubscribe await inside the single
combined `_watchdog_loop` froze the coroutine, the `executor_heartbeat` log
stopped, and the issue #203 external watchdog SIGTERM-looped the executor. The
fix splits liveness (`_heartbeat_loop`) from recovery (`_feed_recovery_loop`)
into two independent tasks. These tests lock that contract so a future refactor
re-coupling a recovery await into the heartbeat path ships red, not green.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

# ib_async is a hard requirement of src.live.executor; skip off a bare box.
pytest.importorskip("ib_async")

import src.live.executor as ex_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


def _bare_executor() -> StrategyExecutor:
    """A StrategyExecutor with only the attributes the decouple touches."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.running = True
    ex.strategies = []
    ex._ibkr_alert_sent = False
    return ex


@pytest.mark.asyncio
async def test_heartbeat_emits_while_recovery_hangs(monkeypatch, caplog):
    """CORE invariant: a wedged _feed_recovery_loop must NOT stop the heartbeat.

    Models the 2026-06-15 freeze by hanging the recovery loop forever inside an
    awaited recovery call, then asserts _heartbeat_loop keeps logging.
    """
    real_sleep = asyncio.sleep

    async def fast_sleep(_):
        await real_sleep(0)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(ex_mod.os, "kill", MagicMock())

    ex = _bare_executor()
    now = ex_mod._time_mod.monotonic()
    ex._last_loop_iteration = now            # stall_seconds ~0
    ex._last_recovery_iteration = now        # recovery age ~0 -> no stall alert
    ex._recovery_stall_last_alert = 0.0
    ex._watchdog_stall_limit = 10 ** 9       # never trip the stall watchdog
    ex._dark_watch_last_check = -1e9         # force the dark pass to run now
    ex.md_feed = SimpleNamespace(
        get_bars=MagicMock(return_value=[]),
        get_stale_instruments=MagicMock(return_value=[]),
        seconds_since_last_connect=MagicMock(return_value=None),
        consecutive_connect_failures=MagicMock(return_value=0),
    )

    hang_started = asyncio.Event()

    async def _hang():
        hang_started.set()
        await asyncio.Event().wait()  # never returns — models a wedged DB/IB await

    ex._check_dark_instruments = _hang

    caplog.set_level(logging.INFO)
    hb = asyncio.create_task(ex._heartbeat_loop())
    rec = asyncio.create_task(ex._feed_recovery_loop())

    for _ in range(30):
        await real_sleep(0.005)

    # Recovery is genuinely stuck...
    assert hang_started.is_set()
    assert not rec.done()
    # ...yet the heartbeat kept beating.
    hb_beats = sum(
        1 for r in caplog.records if "executor_heartbeat" in r.getMessage()
    )

    ex.running = False
    # Both loops swallow CancelledError (except ...: break) and return cleanly.
    hb.cancel()
    rec.cancel()
    await hb
    await rec

    assert hb_beats >= 2, f"heartbeat starved by hung recovery (beats={hb_beats})"


@pytest.mark.asyncio
async def test_recover_stale_escalates_after_threshold(monkeypatch):
    """Stale-resubscribe escalation fires _notify_stale_recovery_failing only
    after _DARK_RECOVERY_ESCALATE_AFTER consecutive failures."""
    monkeypatch.setattr(ex_mod, "_DARK_RECOVERY_ESCALATE_AFTER", 2)
    ex = _bare_executor()
    ex.md_feed = SimpleNamespace(resubscribe_instrument=AsyncMock(return_value=False))
    ex._notify_stale_recovery_failing = AsyncMock()

    assert await ex._recover_stale_instrument("MNQ.v.0") is False
    assert ex._stale_resubscribe_failures["MNQ.v.0"] == 1
    ex._notify_stale_recovery_failing.assert_not_awaited()

    assert await ex._recover_stale_instrument("MNQ.v.0") is False
    assert ex._stale_resubscribe_failures["MNQ.v.0"] == 2
    ex._notify_stale_recovery_failing.assert_awaited_once_with("MNQ.v.0", 2)


@pytest.mark.asyncio
async def test_recover_stale_clears_on_success(monkeypatch):
    """A successful resubscribe clears the failure streak and never escalates."""
    ex = _bare_executor()
    ex.md_feed = SimpleNamespace(resubscribe_instrument=AsyncMock(return_value=True))
    ex._notify_stale_recovery_failing = AsyncMock()
    ex._stale_resubscribe_failures = {"MNQ.v.0": 5}

    assert await ex._recover_stale_instrument("MNQ.v.0") is True
    assert "MNQ.v.0" not in ex._stale_resubscribe_failures
    ex._notify_stale_recovery_failing.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_stale_timeout_counts_as_failure(monkeypatch):
    """A bounded-await TimeoutError counts as a failure and escalates."""
    monkeypatch.setattr(ex_mod, "_DARK_RECOVERY_ESCALATE_AFTER", 1)

    async def _fast_wait_for(coro, timeout):
        coro.close()  # avoid 'coroutine was never awaited' warning
        raise asyncio.TimeoutError

    monkeypatch.setattr(ex_mod.asyncio, "wait_for", _fast_wait_for)
    ex = _bare_executor()
    ex.md_feed = SimpleNamespace(resubscribe_instrument=AsyncMock())
    ex._notify_stale_recovery_failing = AsyncMock()

    assert await ex._recover_stale_instrument("MNQ.v.0") is False
    assert ex._stale_resubscribe_failures["MNQ.v.0"] == 1
    ex._notify_stale_recovery_failing.assert_awaited_once_with("MNQ.v.0", 1)


@pytest.mark.asyncio
async def test_recovery_loop_stalled_detection(monkeypatch, caplog):
    """A stale _last_recovery_iteration makes the heartbeat log + page
    recovery_loop_stalled — detection only, never an os.kill."""
    real_sleep = asyncio.sleep

    async def fast_sleep(_):
        await real_sleep(0)

    monkeypatch.setattr(ex_mod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(ex_mod.os, "kill", MagicMock())

    ex = _bare_executor()
    now = ex_mod._time_mod.monotonic()
    ex._last_loop_iteration = now
    ex._last_recovery_iteration = now - (ex_mod._RECOVERY_STALL_WARN_SECONDS + 100)
    ex._recovery_stall_last_alert = 0.0
    ex._watchdog_stall_limit = 10 ** 9
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=[]))
    ex._notify_recovery_loop_stalled = AsyncMock()

    caplog.set_level(logging.ERROR)
    hb = asyncio.create_task(ex._heartbeat_loop())
    for _ in range(10):
        await real_sleep(0.005)
    ex.running = False
    hb.cancel()  # loop swallows CancelledError and returns cleanly
    await hb

    assert any("recovery_loop_stalled" in r.getMessage() for r in caplog.records)
    ex._notify_recovery_loop_stalled.assert_awaited()
    ex_mod.os.kill.assert_not_called()  # detection only, never fatal


@pytest.mark.asyncio
async def test_critical_task_done_pages_on_crash_only():
    """_on_critical_task_done pages on a real crash but NOT on cancel (stop())
    or clean return (running=False) — it is the sole alarm for a dead safety
    loop, so a false page or a missed crash both matter."""
    ex = _bare_executor()
    ex._notify_critical_task_down = AsyncMock()

    # 1. crashed task -> page
    async def _boom():
        raise RuntimeError("kaboom")

    t = asyncio.create_task(_boom())
    with pytest.raises(RuntimeError):
        await t
    ex._on_critical_task_done("feed_recovery", t)
    await asyncio.sleep(0)  # let the ensure_future'd page run
    ex._notify_critical_task_down.assert_awaited_once()

    # 2. cancelled task (stop()) -> no page
    ex._notify_critical_task_down.reset_mock()

    async def _idle():
        await asyncio.Event().wait()

    t2 = asyncio.create_task(_idle())
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    ex._on_critical_task_done("heartbeat", t2)
    await asyncio.sleep(0)
    ex._notify_critical_task_down.assert_not_awaited()

    # 3. clean return (running=False) -> no page
    async def _clean():
        return None

    t3 = asyncio.create_task(_clean())
    await t3
    ex._on_critical_task_done("heartbeat", t3)
    await asyncio.sleep(0)
    ex._notify_critical_task_down.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_cancels_both_tasks():
    """stop() must cancel BOTH the heartbeat and feed-recovery tasks (a
    half-rename leaving one un-cancelled would orphan a loop on shutdown)."""
    ex = _bare_executor()
    ex.md_feed = SimpleNamespace(stop=AsyncMock())
    ex.ct_client = None
    ex.client = SimpleNamespace(close=AsyncMock())
    ex._md_feed_task = None

    async def _idle():
        await asyncio.Event().wait()

    ex._heartbeat_task = asyncio.create_task(_idle())
    ex._feed_recovery_task = asyncio.create_task(_idle())

    await ex.stop()

    for t in (ex._heartbeat_task, ex._feed_recovery_task):
        with pytest.raises(asyncio.CancelledError):
            await t
        assert t.cancelled()
