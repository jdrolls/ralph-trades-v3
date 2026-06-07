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
from unittest.mock import AsyncMock, MagicMock, patch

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


def test_staleness_compute_failure_fails_safe(executor: StrategyExecutor) -> None:
    """If _compute_real_balance_stale raises, the helper must NOT fire (fail-safe)."""
    strategy = _strat()
    with patch(
        "src.live.executor._compute_real_balance_stale",
        side_effect=Exception("boom"),
    ):
        assert executor._eval_profit_target_reached(
            strategy, now=NOW, buffer=BUFFER
        ) is False


# ---------------------------------------------------------------------------
# _take_eval_profit — the real-money flatten/mark/disable side-effect path.
# StrategyExecutor.__new__ + mocked broker/DB collaborators; get_db is module
# level so we patch src.live.executor.get_db (the test_mark_eval_passed pattern).
# ---------------------------------------------------------------------------
class _FakeBars:
    """Minimal md_feed.get_bars(...) return: supports .empty and .iloc[-1]['Close']."""

    def __init__(self, close: float | None = None):
        self.empty = close is None
        self._close = close

    @property
    def iloc(self):
        outer = self

        class _IL:
            def __getitem__(self, _idx):
                return {"Close": outer._close}

        return _IL()


def _mock_get_db(*, rowcount: int = 1, execute_error: Exception | None = None):
    db = MagicMock()
    if execute_error is not None:
        db.execute.side_effect = execute_error
    else:
        db.execute.return_value = MagicMock(rowcount=rowcount)
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _exe_full(*, broker: str = "tradovate", flatten_ok: bool = True) -> StrategyExecutor:
    exe = StrategyExecutor.__new__(StrategyExecutor)
    exe._eval_pass_pending = set()
    exe._flatten_pending = set()
    exe.broker = broker
    exe.risk = MagicMock()
    exe.trader = SimpleNamespace(flatten_position=AsyncMock())
    exe._flatten_with_verify = AsyncMock(return_value=flatten_ok)
    exe.md_feed = MagicMock()
    exe.md_feed.get_bars.return_value = _FakeBars(close=4500.0)
    exe._close_position = MagicMock()
    exe._save_strategy_state = MagicMock()
    exe._quarantine_orphan = MagicMock()
    exe._notify_flatten_failure = AsyncMock()
    exe._send_telegram = AsyncMock()
    return exe


def _strat_full() -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        winner_name="Test Strat",
        broker_account_name="SimCT-Apex-1",
        tradovate_account_id="123",
        contract_id=1,
        instrument_id="GC.v.0",
        live_instrument_id="GC",
        current_position=1,
        real_balance=51500.0,
        unrealized_pnl=2000.0,
        real_account_size=50000.0,
        real_profit_target=3000.0,
        real_eval_account_id=70,
        _last_entry_bar_time=None,
    )


@pytest.mark.asyncio
async def test_take_happy_path_flattens_marks_and_disables() -> None:
    exe = _exe_full(broker="tradovate")
    strat = _strat_full()
    cm, db = _mock_get_db(rowcount=1)
    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=True
    ):
        await exe._take_eval_profit(strat, "GC")
    assert strat.id in exe._eval_pass_pending
    exe.risk.disable_strategy.assert_called_once_with(1)
    assert exe.trader.flatten_position.await_count == 1
    exe._close_position.assert_called_once()
    assert strat.current_position == 0
    assert db.execute.call_count == 2  # mark eval_passed + disable strategy
    exe._send_telegram.assert_awaited()  # success alert
    assert strat.id not in exe._flatten_pending  # discarded in finally


@pytest.mark.asyncio
async def test_take_flatten_failure_quarantines_and_never_marks() -> None:
    exe = _exe_full(broker="crosstrade", flatten_ok=False)
    strat = _strat_full()
    cm, db = _mock_get_db(rowcount=1)
    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=True
    ):
        await exe._take_eval_profit(strat, "GC")
    exe._quarantine_orphan.assert_called_once()
    exe._notify_flatten_failure.assert_awaited_once()
    db.execute.assert_not_called()  # eval_passed NEVER marked on failed flatten
    exe.risk.disable_strategy.assert_called_once_with(1)  # disabled before flatten


@pytest.mark.asyncio
async def test_take_rowcount_mismatch_alerts_and_skips_disable() -> None:
    exe = _exe_full(broker="tradovate")
    strat = _strat_full()
    cm, db = _mock_get_db(rowcount=0)  # status no longer 'eval' (race) → 0 rows
    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=True
    ):
        await exe._take_eval_profit(strat, "GC")
    assert db.execute.call_count == 1  # only the mark; disable skipped after mismatch
    exe._send_telegram.assert_awaited()  # mismatch alert


@pytest.mark.asyncio
async def test_take_db_error_alerts_and_returns_after_flatten() -> None:
    from sqlalchemy.exc import SQLAlchemyError

    exe = _exe_full(broker="tradovate")
    strat = _strat_full()
    cm, db = _mock_get_db(execute_error=SQLAlchemyError("boom"))
    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=True
    ):
        await exe._take_eval_profit(strat, "GC")
    exe._send_telegram.assert_awaited()  # DB-failure alert fired
    assert strat.current_position == 0  # flatten still happened before the DB step
