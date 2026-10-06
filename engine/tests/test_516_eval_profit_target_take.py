"""Tests for #516 realtime eval profit-target take decisions.

The executor-side flatten/mark path is broker and DB heavy, so these tests
focus on the pure trigger helper. They mirror the pollution-immune executor
helper pattern used by test_511_faithful_entry_gates.py and
test_live_executor_news_gate.py: build StrategyExecutor with __new__ and set
only the attributes the helper reads.
"""
from __future__ import annotations

import asyncio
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
    exe._eval_pending_sim_accounts = set()
    return exe


def _strat(
    *,
    strategy_id: int = 1,
    sim_account_id: int | None = 7,
    real_balance: float | None = 51500.0,
    unrealized_pnl: float | None = 2000.0,
    real_account_size: float | None = 50000.0,
    real_profit_target: float | None = 3000.0,
    real_balance_updated_at: datetime | None = NOW - timedelta(seconds=10),
) -> SimpleNamespace:
    return SimpleNamespace(
        id=strategy_id,
        sim_account_id=sim_account_id,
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


def test_eval_profit_target_does_not_fire_for_sibling_on_pending_sim_master(
    executor: StrategyExecutor,
) -> None:
    sibling = _strat(strategy_id=43, sim_account_id=7)
    executor._eval_pending_sim_accounts.add(7)
    assert executor._eval_profit_target_reached(
        sibling, now=NOW, buffer=BUFFER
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


def _mock_get_db(*, transition_id: int = 91, execute_error: Exception | None = None):
    db = MagicMock()
    db.pending_transitions = 0

    def _execute(stmt, params=None):
        if execute_error is not None:
            raise execute_error
        sql = str(stmt)
        if "FROM nt_latest_account_snapshots" in sql and "SELECT id" in sql:
            return MagicMock(fetchone=MagicMock(return_value=SimpleNamespace(id=700)))
        if "FROM nt_account_snapshots" in sql and "SELECT id" in sql:
            return MagicMock(fetchone=MagicMock(return_value=SimpleNamespace(id=700)))
        if "INSERT INTO eval_auto_transitions" in sql:
            return MagicMock(
                fetchone=MagicMock(return_value=SimpleNamespace(id=transition_id))
            )
        if "SET state = 'awaiting_settlement'" in sql:
            db.pending_transitions = 1
            return MagicMock(
                rowcount=1,
                fetchone=MagicMock(
                    return_value=SimpleNamespace(flatten_confirmed_at=NOW)
                ),
            )
        if "SET state = 'released_below_target'" in sql:
            db.pending_transitions = 0
        if "SET state = 'flatten_failed'" in sql:
            db.pending_transitions = 0
        if "FROM eval_auto_transitions" in sql and "state IN" in sql:
            remaining = SimpleNamespace(found=True) if db.pending_transitions else None
            return MagicMock(fetchone=MagicMock(return_value=remaining))
        return MagicMock(rowcount=1, fetchone=MagicMock(return_value=None))

    db.execute.side_effect = _execute
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _exe_full(*, broker: str = "tradovate", flatten_ok: bool = True) -> StrategyExecutor:
    exe = StrategyExecutor.__new__(StrategyExecutor)
    exe._eval_pass_pending = set()
    exe._eval_pending_sim_accounts = set()
    exe._eval_settlement_tasks = {}
    exe._pending_next_bar_entries = {}
    exe._flatten_pending = set()
    exe.running = True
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
        real_account_name="APEX2573690000058",
        sim_account_id=7,
        _last_entry_bar_time=None,
    )


@pytest.mark.asyncio
async def test_take_flattens_but_never_graduates_or_db_disables() -> None:
    exe = _exe_full(broker="tradovate")
    strat = _strat_full()
    # The real successful ledger close clears the in-memory position. Keep the
    # mock's side effect so this test can assert the resulting flat state.
    def close_position(closing_strategy, *_args):
        closing_strategy.current_position = 0
        return True

    exe._close_position.side_effect = close_position
    cm, db = _mock_get_db()
    exe._start_eval_settlement_confirmation = MagicMock()
    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=True
    ):
        await exe._take_eval_profit(strat, "GC")
    assert strat.id in exe._eval_pass_pending
    assert strat.sim_account_id in exe._eval_pending_sim_accounts
    exe.risk.disable_strategy.assert_not_called()
    assert exe.trader.flatten_position.await_count == 1
    exe._close_position.assert_called_once()
    assert strat.current_position == 0
    sql = "\n".join(str(call.args[0]) for call in db.execute.call_args_list)
    assert "SET status = 'eval_passed'" not in sql
    assert "UPDATE live_strategies" not in sql
    assert "current_balance" not in sql
    assert "eval_pass_date" not in sql
    assert "awaiting_settlement" in sql
    exe._start_eval_settlement_confirmation.assert_called_once()
    assert "awaiting a newer settled CashValue" in exe._send_telegram.await_args.args[0]
    assert "marked passed" not in exe._send_telegram.await_args.args[0]
    assert strat.id not in exe._flatten_pending


@pytest.mark.asyncio
async def test_take_keeps_gate_when_local_bookkeeping_fails_after_broker_flatten() -> None:
    exe = _exe_full(broker="crosstrade", flatten_ok=True)
    strat = _strat_full()
    cm, db = _mock_get_db()
    exe.md_feed.get_bars.side_effect = RuntimeError("market data unavailable")
    exe._start_eval_settlement_confirmation = MagicMock()

    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=False
    ):
        await exe._take_eval_profit(strat, "GC")

    assert strat.id in exe._eval_pass_pending
    assert strat.sim_account_id in exe._eval_pending_sim_accounts
    exe._start_eval_settlement_confirmation.assert_called_once()
    sql = "\n".join(str(call.args[0]) for call in db.execute.call_args_list)
    assert "awaiting_settlement" in sql
    assert "flatten_failed" not in sql


@pytest.mark.asyncio
async def test_take_flatten_failure_quarantines_and_releases_eval_gate() -> None:
    exe = _exe_full(broker="crosstrade", flatten_ok=False)
    strat = _strat_full()
    cm, db = _mock_get_db()
    with patch("src.live.executor.get_db", return_value=cm), patch(
        "src.live.executor._should_alert_for_strategy", return_value=True
    ):
        await exe._take_eval_profit(strat, "GC")
    exe._quarantine_orphan.assert_called_once()
    exe._notify_flatten_failure.assert_awaited_once()
    exe.risk.disable_strategy.assert_not_called()
    assert strat.id not in exe._eval_pass_pending
    assert strat.sim_account_id not in exe._eval_pending_sim_accounts
    sql = "\n".join(str(call.args[0]) for call in db.execute.call_args_list)
    assert "flatten_failed" in sql
    assert "eval_passed" not in sql


@pytest.mark.asyncio
async def test_incident_below_target_settlement_releases_without_pass() -> None:
    exe = _exe_full()
    strat = _strat_full()
    strat.real_balance = 52186.60
    strat.unrealized_pnl = 1170.00  # transient trigger net-liq 53356.60
    exe._eval_pass_pending.add(strat.id)
    exe.running = True
    exe._read_eval_settlement_snapshot = MagicMock(
        return_value=(701, 52808.50, NOW)
    )
    exe._eval_pending_sim_accounts.add(strat.sim_account_id)
    cm, db = _mock_get_db()
    with patch("src.live.executor.get_db", return_value=cm):
        await exe._confirm_eval_settlement(
            strat, 91, 700, NOW - timedelta(seconds=60), 53000.00
        )
    assert strat.id not in exe._eval_pass_pending
    assert strat.sim_account_id not in exe._eval_pending_sim_accounts
    sql = "\n".join(str(call.args[0]) for call in db.execute.call_args_list)
    assert "released_below_target" in sql
    assert "eval_passed" not in sql
    assert "UPDATE live_strategies" not in sql


def test_settlement_snapshot_uses_exact_account_and_post_flatten_watermark() -> None:
    exe = _exe_full()
    cm, db = _mock_get_db()
    db.execute.side_effect = None
    db.execute.return_value = MagicMock(
        fetchone=MagicMock(
            return_value=SimpleNamespace(
                id=702,
                cash_value=53000.0,
                observed_at=NOW,
                received_at=NOW,
            )
        )
    )
    flatten_confirmed_at = NOW - timedelta(seconds=60)
    with patch("src.live.executor.get_db", return_value=cm):
        result = exe._read_eval_settlement_snapshot(
            "APEX2573690000058",
            after_snapshot_id=700,
            flatten_confirmed_at=flatten_confirmed_at,
        )
    assert result == (702, 53000.0, NOW)
    sql = str(db.execute.call_args.args[0])
    params = db.execute.call_args.args[1]
    assert "observed_at > :flatten_confirmed_at" in sql
    assert "received_at > :flatten_confirmed_at" in sql
    assert params["account_name"] == "APEX2573690000058"
    assert params["after_snapshot_id"] == 700
    assert params["flatten_confirmed_at"] == flatten_confirmed_at


def test_setting_eval_gate_drops_deferred_entries_for_every_sibling() -> None:
    exe = _exe_full()
    triggering = _strat_full()
    sibling = SimpleNamespace(id=2, sim_account_id=triggering.sim_account_id)
    unrelated = SimpleNamespace(id=3, sim_account_id=99)
    exe._pending_next_bar_entries = {
        triggering.id: {"strategy": triggering},
        sibling.id: {"strategy": sibling},
        unrelated.id: {"strategy": unrelated},
    }

    exe._set_eval_pending_gate(triggering)

    assert exe._eval_pass_pending == {triggering.id}
    assert exe._eval_pending_sim_accounts == {triggering.sim_account_id}
    assert triggering.id not in exe._pending_next_bar_entries
    assert sibling.id not in exe._pending_next_bar_entries
    assert unrelated.id in exe._pending_next_bar_entries


@pytest.mark.asyncio
async def test_pending_next_bar_entry_is_dropped_while_sim_master_is_gated() -> None:
    exe = _exe_full()
    triggering = _strat_full()
    sibling = SimpleNamespace(
        id=2,
        sim_account_id=triggering.sim_account_id,
        instrument_id="NQ.v.0",
    )
    exe._pending_next_bar_entries = {
        sibling.id: {
            "strategy": sibling,
            "signal": {"action": "Buy"},
            "bar_close_ts": "2026-08-12 14:30:00",
            "timeout_at_monotonic": float("inf"),
            "timeout_seconds": 90.0,
        }
    }
    exe._eval_pending_sim_accounts.add(triggering.sim_account_id)
    exe._send_order_now = AsyncMock()

    await exe._process_pending_next_bar_entries()

    assert exe._pending_next_bar_entries == {}
    exe._send_order_now.assert_not_awaited()


@pytest.mark.asyncio
async def test_settlement_task_crash_uses_critical_task_alarm() -> None:
    exe = _exe_full()
    strat = _strat_full()
    exe._on_critical_task_done = MagicMock()
    exe._confirm_eval_settlement = AsyncMock(side_effect=RuntimeError("observer died"))

    exe._start_eval_settlement_confirmation(
        strat, 91, 700, NOW, 53000.00
    )
    task = exe._eval_settlement_tasks[strat.id]
    with pytest.raises(RuntimeError, match="observer died"):
        await task
    await asyncio.sleep(0)

    assert strat.id not in exe._eval_settlement_tasks
    exe._on_critical_task_done.assert_called_once_with("eval_settlement:91", task)
