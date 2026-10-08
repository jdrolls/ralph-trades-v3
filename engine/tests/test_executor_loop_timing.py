"""Executor timing regressions, including real await-boundary integration seams."""
from __future__ import annotations

import asyncio
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live._loop_timing import LoopTiming
from src.live.executor import StrategyExecutor


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_slow_pass_is_monotonic_bounded_and_keeps_nested_read_context() -> None:
    clock = FakeClock()
    timing = LoopTiming(clock=clock, slow_pass_seconds=100, max_slow_passes=2)

    timing.begin_pass()
    timing.start("reconciliation")
    clock.advance(101)
    timing.start("reconciliation.source_position_read", context=41)
    clock.advance(20)
    timing.finish_active()
    timing.finish_active()
    result = timing.finish_pass()

    assert result["elapsed_seconds"] == 121
    assert result["outcome"] == "success"
    assert timing.summary()["slow_passes"] == (result,)
    assert timing.summary()["slowest_by_context"]["reconciliation.source_position_read"] == {
        "context": "41", "elapsed_seconds": 20, "outcome": "success",
    }
    # Nested readings overlap their parent; no exclusive-wall-time total is claimed.
    assert timing.summary()["phases"]["reconciliation"]["seconds"] == 121
    assert timing.summary()["phases"]["reconciliation.source_position_read"]["seconds"] == 20


def test_active_age_uses_monotonic_not_wall_clock_and_partial_cancellation_is_retained() -> None:
    clock = FakeClock()
    timing = LoopTiming(clock=clock, slow_pass_seconds=1, max_slow_passes=1)
    timing.begin_pass()
    timing.start("fills")
    clock.advance(140)

    assert timing.heartbeat_fields()["active_phase"] == "fills"
    assert timing.heartbeat_fields()["active_phase_age_seconds"] == 140
    cancelled = timing.finish_pass("cancelled")
    assert cancelled["phases"][0]["outcome"] == "cancelled"

    # A backward/wall-clock-like jump cannot make a duration or heartbeat age negative.
    timing.begin_pass()
    timing.start("reload")
    clock.advance(-50)
    assert timing.heartbeat_fields()["active_phase_age_seconds"] == 0
    timing.finish_pass("error")
    assert len(timing.summary()["slow_passes"]) == 1


def _executor_with_timing(clock: FakeClock) -> StrategyExecutor:
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    executor.running = True
    executor._loop_timing = LoopTiming(clock=clock, slow_pass_seconds=100, max_slow_passes=2)
    return executor


@pytest.mark.asyncio
async def test_actual_follower_reads_keep_broker_call_order_arguments_and_slow_phase():
    """Timing surrounds the existing settled CT reads; it cannot change them."""
    clock = FakeClock()
    executor = _executor_with_timing(clock)
    strategy = SimpleNamespace(
        id=41, broker_account_name="SimCT-A", follower_accounts=["FOLLOWER-A"],
        live_instrument_id="NQ.v.0", instrument_id="NQ",
    )
    calls = []

    async def get_positions(*args, **kwargs):
        calls.append((args, kwargs))
        clock.advance(65)
        return [
            SimpleNamespace(instrument="NQ SEP26", account_name="SimCT-A", net_pos=1),
            SimpleNamespace(instrument="NQ SEP26", account_name="FOLLOWER-A", net_pos=0),
        ]

    async def settle_delay(seconds):
        assert seconds == 3.0
        clock.advance(1)

    executor.ct_trader = SimpleNamespace(get_positions=get_positions)
    executor._timing_begin_pass()
    executor._timing_start("reconciliation")
    executor._timing_start("reconciliation.follower_sweep")
    executor._timing_reconcile_follower_task = asyncio.current_task()
    with patch("src.live.executor.asyncio.sleep", settle_delay):
        assert await executor._check_follower_divergence(strategy) == [("FOLLOWER-A", 1, 0)]
    executor._timing_finish()
    executor._timing_finish()
    executor._timing_finish_pass("success")

    assert calls == [
        ((), {"raise_on_degraded": True}),
        ((), {"raise_on_degraded": True}),
    ]
    summary = executor._loop_timing.summary()
    assert summary["slow_passes"][0]["elapsed_seconds"] == 131
    assert summary["phases"]["reconciliation.follower_position_read"]["count"] == 2
    assert summary["slowest_by_context"]["reconciliation.follower_position_read"]["context"] == "41"


@pytest.mark.asyncio
async def test_actual_reconciliation_source_read_is_slow_and_background_follower_read_is_not_attributed():
    clock = FakeClock()
    executor = _executor_with_timing(clock)
    strategy = SimpleNamespace(
        id=42, broker_account_name="SimCT-B", follower_accounts=[], current_position=1,
        live_instrument_id="NQ.v.0", instrument_id="NQ",
    )
    executor.strategies = [strategy]
    executor._last_mismatch_alert_sent = {}

    async def source_read(*args, **kwargs):
        # #2026 reconciles from one strict account-aware unfiltered snapshot,
        # rather than one broken ?account= read per loaded strategy.
        assert args == ()
        assert kwargs == {"account_name": None, "raise_on_degraded": True}
        clock.advance(120)
        return [SimpleNamespace(
            account_name="SimCT-B", instrument="NQ SEP26", net_pos=1, avg_price=0.0,
        )]

    executor.ct_trader = SimpleNamespace(get_positions=source_read)
    executor._timing_begin_pass()
    executor._timing_start("reconciliation")
    await executor._reconcile_positions()
    executor._timing_finish()
    executor._timing_finish_pass("success")
    assert executor._loop_timing.summary()["phases"]["reconciliation.source_position_read"] == {
        "count": 1, "seconds": 120.0, "max_seconds": 120.0,
    }

    # The same CT helper may run in a separately scheduled task. It must not
    # inherit reconciliation attribution merely because a pass is active.
    other = SimpleNamespace(
        id=43, broker_account_name="SimCT-C", follower_accounts=["FOLLOWER-C"],
        live_instrument_id="NQ SEP26", instrument_id="NQ SEP26",
    )
    executor._timing_begin_pass()
    executor._timing_start("reconciliation")
    executor._timing_reconcile_follower_task = asyncio.current_task()
    executor.ct_trader = SimpleNamespace(get_positions=AsyncMock(return_value=[]))
    await asyncio.create_task(executor._check_follower_divergence(other))
    executor._timing_finish()
    executor._timing_finish_pass("success")
    assert "reconciliation.follower_position_read" not in executor._loop_timing.summary()["phases"]


def test_executor_timing_adapters_keep_slow_passes_bounded_and_externally_observable():
    """Long heterogeneous fleets retain aggregate names, not unbounded contexts."""
    clock = FakeClock()
    executor = _executor_with_timing(clock)
    for strategy_id in range(500):
        executor._timing_begin_pass()
        executor._timing_start("strategy_evaluation.signal", context=strategy_id)
        clock.advance(101)
        executor._timing_finish()
        executor._timing_finish_pass("success")

    summary = executor._loop_timing.summary()
    assert len(summary["slow_passes"]) == 2
    assert set(summary["phases"]) == {"strategy_evaluation.signal"}
    assert summary["phases"]["strategy_evaluation.signal"]["count"] == 500
    assert summary["slowest_by_context"]["strategy_evaluation.signal"]["context"] == "499"
    assert executor._loop_timing.heartbeat_fields()["slow_passes_retained"] == 2


def test_run_keeps_fills_before_watchdog_and_excludes_deliberate_cadence_sleep():
    """Pin the two observable scheduling invariants without a giant loop snapshot."""
    import inspect

    source = inspect.getsource(StrategyExecutor.run)
    fills = source.index('self._timing_start("fills")')
    watchdog = source.index("self._last_loop_iteration = _time_mod.monotonic()", fills)
    pass_finish = source.index("self._timing_finish_pass(_loop_timing_outcome)")
    cadence_sleep = source.index("await asyncio.sleep(self.tick_interval)", pass_finish)
    assert fills < watchdog < pass_finish < cadence_sleep


def _one_tick_executor(check_fills, *, clock=None) -> StrategyExecutor:
    """Run the real loop through fills, then stop before strategy evaluation."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.running = True
    executor.tick_interval = 0
    executor.broker = "tradovate"
    executor._loop_timing = LoopTiming(clock=clock or monotonic, slow_pass_seconds=0)
    executor.strategies = [SimpleNamespace(instrument_id="NQ", daily_pnl=0.0)]
    executor._probe_alert_dedup_table = AsyncMock()
    executor.load_strategies = AsyncMock()
    executor.md_feed = SimpleNamespace(set_instruments=MagicMock(), connect=AsyncMock())
    executor._hydrate_recovery_tasks_on_startup = MagicMock()
    executor._hydrate_eval_settlement_tasks_on_startup = MagicMock()
    executor._hydrate_daily_loss_latches = AsyncMock(return_value=True)
    executor._validate_follower_accounts_against_broker = AsyncMock()
    executor._reconcile_positions = AsyncMock()

    async def warmup_then_remove_strategies():
        executor.strategies = []

    executor._warmup_position_state = warmup_then_remove_strategies
    executor._heartbeat_loop = AsyncMock()
    executor._feed_recovery_loop = AsyncMock()
    executor._on_critical_task_done = MagicMock()
    executor._write_session_events = MagicMock()
    executor.risk = SimpleNamespace(
        global_limits=SimpleNamespace(global_daily_loss_limit=5000.0),
        update_global_state=MagicMock(), reset_daily=MagicMock(),
    )
    executor._check_fills = check_fills
    executor._last_pipeline_log = float("inf")
    executor._flatten_pending = set()
    executor._flatten_intraday_apex_breaches = AsyncMock()
    executor._process_pending_next_bar_entries = AsyncMock()
    executor._dispatch_collected = AsyncMock()
    executor._accumulate_risk_block_events = MagicMock()
    executor._reload_interval = 10_000.0
    executor._pre_export_resubscribe_check = AsyncMock()
    executor._export_daily_bars_per_instrument = AsyncMock()
    return executor


@pytest.mark.asyncio
async def test_real_loop_marks_fills_and_pass_error_when_fills_raises():
    clock = FakeClock()

    async def failed_fills():
        clock.advance(140)
        executor.running = False
        raise RuntimeError("fill adapter failed")

    executor = _one_tick_executor(failed_fills, clock=clock)

    async def no_sleep(_seconds):
        return None

    with patch("src.live.executor.asyncio.sleep", no_sleep):
        await executor.run()

    result = executor._loop_timing.summary()["slow_passes"][-1]
    assert result["outcome"] == "error"
    assert result["elapsed_seconds"] == 140
    assert result["phases"][0]["name"] == "fills"
    assert result["phases"][0]["outcome"] == "error"


@pytest.mark.asyncio
async def test_real_loop_marks_fills_and_pass_cancelled_when_fills_cancelled():
    clock = FakeClock()

    async def cancelled_fills():
        clock.advance(100)
        executor.running = False
        raise asyncio.CancelledError()

    executor = _one_tick_executor(cancelled_fills, clock=clock)

    async def no_sleep(_seconds):
        return None

    with patch("src.live.executor.asyncio.sleep", no_sleep), pytest.raises(asyncio.CancelledError):
        await executor.run()

    result = executor._loop_timing.summary()["slow_passes"][-1]
    assert result["outcome"] == "cancelled"
    assert result["elapsed_seconds"] == 100
    assert result["phases"][0]["name"] == "fills"
    assert result["phases"][0]["outcome"] == "cancelled"


def test_timing_caps_per_pass_samples_phase_cardinality_and_active_depth():
    clock = FakeClock()
    timing = LoopTiming(
        clock=clock, slow_pass_seconds=0, max_samples=2, max_phases=2, max_active_depth=2,
    )
    timing.begin_pass()
    timing.start("one", context="strategy-1")
    timing.start("two", context="strategy-2")
    timing.start("three", context="strategy-3")  # depth cap: intentionally unrecorded
    clock.advance(1)
    timing.finish_active()
    timing.finish_active()
    timing.finish_active()
    # A third distinct phase cannot create an unbounded aggregate registry.
    timing.start("three", context="strategy-3")
    clock.advance(1)
    timing.finish_active()
    result = timing.finish_pass()

    assert len(result["phases"]) == 2
    assert set(timing.summary()["phases"]) == {"one", "two"}
    assert timing.summary()["overflow"] == {"samples": 1, "phases": 1, "active_depth": 1}
    assert timing.heartbeat_fields()["slowest_strategy"] == "strategy-3"


def test_active_depth_uses_scalar_overflow_and_drains_before_retained_frames():
    clock = FakeClock()
    timing = LoopTiming(clock=clock, max_active_depth=2)
    timing.begin_pass()
    timing.start("parent")
    clock.advance(1)
    for _ in range(10_000):
        timing.start("nested")

    assert len(timing._active) == 2
    assert timing._active_overflow_depth == 9_999
    clock.advance(1)
    assert timing.heartbeat_fields()["active_phase"] == "nested"
    assert timing.heartbeat_fields()["active_phase_age_seconds"] == 1

    for _ in range(9_999):
        timing.finish_active()
    assert len(timing._active) == 2
    assert timing._active_overflow_depth == 0
    timing.finish_active()
    assert timing.active_name == "parent"
    timing.finish_active()
    result = timing.finish_pass()

    assert result["phases"] == (
        {"name": "nested", "elapsed_seconds": 1, "outcome": "success", "context": None},
        {"name": "parent", "elapsed_seconds": 2, "outcome": "success", "context": None},
    )
    assert timing.heartbeat_fields()["timing_overflow"]["active_depth"] == 9_999


def test_position_read_fields_include_each_real_reconciliation_phase_name():
    clock = FakeClock()
    timing = LoopTiming(clock=clock)
    for phase_name in (
        "reconciliation.source_position_read",
        "reconciliation.follower_position_read",
        "reconciliation.source_position_reconfirm",
    ):
        timing.begin_pass()
        timing.start(phase_name)
        clock.advance(1)
        timing.finish_active()
        result = timing.finish_pass()
        assert result["position_read_count"] == 1
        assert result["position_read_seconds"] == 1


def test_slow_pass_fields_are_reset_per_pass_and_keep_slowest_strategy_context():
    clock = FakeClock()
    timing = LoopTiming(clock=clock, slow_pass_seconds=0)

    timing.begin_pass()
    timing.start("reconciliation")
    timing.start("reconciliation.follower_position_read", context="strategy-7")
    clock.advance(5)
    timing.finish_active()
    clock.advance(1)
    timing.finish_active()
    first = timing.finish_pass()

    timing.begin_pass()
    timing.start("fills")
    clock.advance(1)
    timing.finish_active()
    second = timing.finish_pass()

    assert first["slowest_phase"] == "reconciliation"
    assert first["slowest_phase_seconds"] == 6
    assert first["slowest_strategy"] == "strategy-7"
    assert first["slowest_strategy_phase"] == "reconciliation.follower_position_read"
    assert first["position_read_count"] == 1
    assert first["position_read_seconds"] == 5
    assert second["slowest_phase"] == "fills"
    assert second["slowest_phase_seconds"] == 1
    assert second["slowest_strategy"] is None
    assert second["position_read_count"] == 0
    assert second["position_read_seconds"] == 0
