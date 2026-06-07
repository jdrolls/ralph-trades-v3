"""Tests for #516 realtime eval profit-target take decisions.

The executor-side flatten/mark path is broker and DB heavy, so these tests
focus on the pure trigger helper. They mirror the pollution-immune executor
helper pattern used by test_511_faithful_entry_gates.py and
test_live_executor_news_gate.py: build StrategyExecutor with __new__ and set
only the attributes the helper reads.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


NOW = datetime(2026, 6, 8, 16, 0, 0)
BUFFER = 50.0


@pytest.fixture
def executor() -> StrategyExecutor:
    exe = StrategyExecutor.__new__(StrategyExecutor)
    exe._eval_pass_pending = set()
    return exe


def _strat(
    *,
    strategy_id: int = 1,
    real_balance: float | None = 51500.0,
    unrealized_pnl: float | None = 2000.0,
    real_account_size: float | None = 50000.0,
    real_profit_target: float | None = 3000.0,
    real_balance_updated_at: datetime | None = NOW - timedelta(seconds=10),
) -> SimpleNamespace:
    return SimpleNamespace(
        id=strategy_id,
        real_balance=real_balance,
        unrealized_pnl=unrealized_pnl,
        real_account_size=real_account_size,
        real_profit_target=real_profit_target,
        real_balance_updated_at=real_balance_updated_at,
    )


def test_eval_profit_target_fires_when_net_liq_above_target_and_fresh(
    executor: StrategyExecutor,
) -> None:
    strategy = _strat()
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is True


def test_eval_profit_target_does_not_fire_just_below_target(
    executor: StrategyExecutor,
) -> None:
    strategy = _strat(unrealized_pnl=1549.99)
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is False


def test_eval_profit_target_does_not_fire_for_non_eval_account(
    executor: StrategyExecutor,
) -> None:
    strategy = _strat(real_profit_target=None, unrealized_pnl=100000.0)
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is False


def test_eval_profit_target_does_not_fire_when_balance_stale(
    executor: StrategyExecutor,
) -> None:
    strategy = _strat(real_balance_updated_at=NOW - timedelta(days=10))
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is False


def test_eval_profit_target_does_not_double_fire_when_pending(
    executor: StrategyExecutor,
) -> None:
    strategy = _strat(strategy_id=42)
    executor._eval_pass_pending.add(42)
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is False


@pytest.mark.parametrize(
    "field_name",
    [
        "real_balance",
        "unrealized_pnl",
        "real_account_size",
        "real_profit_target",
    ],
)
def test_eval_profit_target_does_not_fire_when_operand_missing(
    executor: StrategyExecutor,
    field_name: str,
) -> None:
    kwargs = {field_name: None}
    strategy = _strat(**kwargs)
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is False


def test_eval_profit_target_fires_at_exact_boundary(
    executor: StrategyExecutor,
) -> None:
    strategy = _strat(unrealized_pnl=1550.0)
    assert executor._eval_profit_target_reached(
        strategy, now=NOW, buffer=BUFFER
    ) is True
