"""Regression tests for bounded early-entry gate telemetry."""

from types import SimpleNamespace
from unittest.mock import patch

import src.live.executor as executor_module
from src.live.executor import StrategyExecutor


def _strategy(*, sid=407, timeframe="1m"):
    return SimpleNamespace(
        id=sid,
        parameters={"base_timeframe": timeframe},
    )


def test_entry_gate_blocked_is_once_per_strategy_reason_bucket():
    executor = object.__new__(StrategyExecutor)
    strategy = _strategy()

    with patch.object(executor_module.log, "info") as info:
        executor._log_entry_gate_blocked(strategy, "orphan_quarantined")
        executor._log_entry_gate_blocked(strategy, "orphan_quarantined")

    info.assert_called_once_with(
        "entry_gate_blocked: strategy_id=%d reason=%s",
        407,
        "orphan_quarantined",
    )


def test_entry_gate_blocked_preserves_copy_halt_reason():
    executor = object.__new__(StrategyExecutor)
    strategy = _strategy(sid=1264, timeframe="5m")

    with patch.object(executor_module.log, "info") as info:
        executor._log_entry_gate_blocked(
            strategy, "copy_episode_route_halted"
        )

    info.assert_called_once_with(
        "entry_gate_blocked: strategy_id=%d reason=%s",
        1264,
        "copy_episode_route_halted",
    )


def test_entry_gate_blocked_reasons_have_independent_buckets():
    executor = object.__new__(StrategyExecutor)
    strategy = _strategy()

    with patch.object(executor_module.log, "info") as info:
        executor._log_entry_gate_blocked(strategy, "warmup_position")
        executor._log_entry_gate_blocked(strategy, "orphan_quarantined")

    assert info.call_count == 2
    assert info.call_args_list[0].args[-1] == "warmup_position"
    assert info.call_args_list[1].args[-1] == "orphan_quarantined"
