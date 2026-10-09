"""#2022 executor consumption of retained activation controls."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pandas as pd
import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor
from src.live.risk import RiskLimits, RiskManager


_CAN_TRADE = dict(
    strategy_id=2022,
    current_position=0,
    total_pnl=0.0,
    max_positions=2,
    daily_loss_limit=500.0,
    max_drawdown=1.0,
)


@pytest.mark.parametrize(
    ("daily_pnl", "allowed", "reason"),
    [
        (-500.0, False, "daily_loss_limit"),
        (-500.01, False, "daily_loss_limit"),
        (-499.99, True, ""),
    ],
    ids=["at_dll", "beyond_dll", "just_below_dll"],
)
def test_configured_positive_daily_loss_limit_has_an_exact_boundary(
    daily_pnl: float, allowed: bool, reason: str
) -> None:
    observed_allowed, observed_reason = RiskManager().can_trade(
        daily_pnl=daily_pnl, **_CAN_TRADE
    )

    assert (observed_allowed, observed_reason) == (allowed, reason)


@pytest.mark.parametrize(
    "backtest_faithful", [False, True], ids=["default_live_mode", "faithful_mode"]
)
def test_global_limit_crossings_are_alarm_only_while_per_seat_stops_remain_gates(
    caplog: pytest.LogCaptureFixture, backtest_faithful: bool
) -> None:
    """A fleet observation must not become a seat disable in either mode."""
    with patch(
        "src.config.get_settings",
        return_value=SimpleNamespace(
            ralph_live_backtest_faithful=backtest_faithful
        ),
    ):
        risk = RiskManager(
            global_limits=RiskLimits(
                max_global_positions=1, global_daily_loss_limit=100.0
            )
        )

    assert risk.backtest_faithful is backtest_faithful
    with caplog.at_level(logging.ERROR, logger="src.live.risk"):
        risk.update_global_state(total_positions=1, total_daily_pnl=-100.0)

    # A configured entry survives both crossed global limits in default live mode
    # and in the compatibility faithful mode.
    assert risk.can_trade(daily_pnl=0.0, **_CAN_TRADE) == (True, "")
    assert risk.is_disabled(2022) is False
    assert risk._last_cliff_detail == {}

    # A positive seat DLL remains authoritative even while the same fleet state
    # is crossed, and an explicit operator disable remains independently final.
    assert risk.can_trade(daily_pnl=-500.0, **_CAN_TRADE) == (
        False,
        "daily_loss_limit",
    )
    risk.disable_strategy(2022)
    assert risk.can_trade(daily_pnl=0.0, **_CAN_TRADE) == (
        False,
        "emergency_disabled",
    )

    messages = [record.getMessage() for record in caplog.records]
    assert any("global_position_limit_observed" in message for message in messages)
    assert any("global_daily_loss_limit_observed" in message for message in messages)
    assert not any("global_position_limit_hit" in message for message in messages)
    assert not any("global_daily_loss_limit_hit" in message for message in messages)


def test_configured_per_strategy_position_limit_remains_a_risk_gate() -> None:
    allowed, reason = RiskManager().can_trade(
        daily_pnl=-499.99,
        current_position=2,
        **{key: value for key, value in _CAN_TRADE.items() if key != "current_position"},
    )

    assert (allowed, reason) == (False, "max_positions")


def test_explicit_operator_disable_blocks_until_operator_reenables() -> None:
    risk = RiskManager()
    risk.disable_strategy(2022)

    assert risk.can_trade(daily_pnl=0.0, **_CAN_TRADE) == (
        False,
        "emergency_disabled",
    )

    risk.enable_strategy(2022)

    assert risk.can_trade(daily_pnl=0.0, **_CAN_TRADE) == (True, "")


class _NoopContext:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _EligibilitySnapshotDB:
    """Simulate the DB predicates applied to one candidate live-strategy row."""

    def __init__(self, candidate: SimpleNamespace):
        self.candidate = candidate
        self.sql: list[str] = []

    def execute(self, statement, *_args, **_kwargs):
        sql = str(statement)
        self.sql.append(sql)
        if "FROM live_strategies ls" in sql:
            # This response models the WHERE predicates, rather than treating an
            # arbitrary empty result as evidence for multiple stop reasons.
            assert "ls.is_enabled = TRUE" in sql
            assert "live_strategy_entry_eligible(ls.id)" in sql
            rows = [self.candidate] if (
                self.candidate.is_enabled and self.candidate.entry_eligible
            ) else []
            return SimpleNamespace(fetchall=lambda: rows)
        if "FROM executor_feature_flags" in sql:
            return SimpleNamespace(fetchall=lambda: [])
        raise AssertionError(f"unexpected fake DB query: {sql}")

    def begin_nested(self):
        return _NoopContext()


def _candidate(*, is_enabled: bool, entry_eligible: bool) -> SimpleNamespace:
    """One simulated row with deliberately breached legacy floor/maxDD inputs."""
    return SimpleNamespace(
        is_enabled=is_enabled,
        entry_eligible=entry_eligible,
        id=2022,
        winner_id="test-winner",
        strategy_type_id="test_strategy",
        instrument_id="ES",
        parameters={},
        winner_name="Activation policy test",
        sim_account_id=77,
        tradovate_account_id="0",
        broker_account_name="SimRalph-77",
        contract_size=1.0,
        max_positions=2,
        daily_loss_limit=500.0,
        max_drawdown=1.0,
        session_start=None,
        session_end=None,
        trading_days=None,
        current_position=0,
        daily_pnl=0.0,
        total_pnl=-100_000.0,
        last_signal_time=None,
        last_trade_date=None,
        point_value=50.0,
        tick_value=12.5,
        strategy_name="Test strategy",
        role="live",
        execution_status="active",
        executor_revision="stable",
        authorization_revision=0,
        configuration_fingerprint="test",
        orphan_quarantined_at=None,
        orphan_recovery_suppressed=False,
        entry_timing_mode="signal_close",
        follower_accounts=[],
        follower_firms=[],
        real_balance=47_000.0,
        real_hwm=50_000.0,
        real_account_size=50_000.0,
        real_firm="apex",
        real_drawdown_type="intraday",
        real_account_status="eval",
        real_apex_trail_type="intraday",
        real_account_created_at=None,
        real_balance_updated_at=datetime.utcnow(),
        real_account_name="SIM-77",
        real_profit_target=3_000.0,
        real_eval_account_id=77,
        historical_pnl=-100_000.0,
        has_real_prop_account=True,
    )


def _reload_executor() -> StrategyExecutor:
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.strategies = [SimpleNamespace(id=1, instrument_id="OLD")]
    executor._pending_orders = []
    executor._consecutive_failures = {}
    executor._failure_pause_until = {}
    executor._follower_divergence_streak = {}
    executor._follower_divergence_streak_ts = {}
    executor._copy_leg_halted = {}
    executor._copy_leg_halt_last_divergence = {}
    executor._strategy_names = {}
    executor.md_feed = SimpleNamespace(
        subscribe_instrument=AsyncMock(return_value=True),
        unsubscribe_instrument=Mock(),
    )
    executor.broker = "crosstrade"
    executor._reconcile_positions = AsyncMock()
    # These post-load observability helpers are orthogonal to the eligibility
    # decision exercised below.
    executor._persist_runtime_acknowledgements = Mock()
    executor._compute_exit_attribution_collisions = Mock(return_value={})
    return executor


def test_reload_keeps_eligible_strategy_and_does_not_restore_legacy_floor_gate():
    executor = _reload_executor()
    db = _EligibilitySnapshotDB(_candidate(is_enabled=True, entry_eligible=True))

    # Other executor tests stub the IBKR feed module at collection time; keep
    # this activation/reload test independent of their instrument-map mock.
    with (
        patch("src.live.executor.get_db", return_value=_NoopContextWithDB(db)),
        patch("src.live.executor.canonical_ibkr_instrument_id", return_value="ES.v.0"),
    ):
        asyncio.run(executor._reload_strategies())

    assert [strategy.id for strategy in executor.strategies] == [2022]
    loaded = executor.strategies[0]
    # The fake row carries a maxDD/floor breach. Its loaded configuration still
    # reaches the real RiskManager, which must keep those legacy observations
    # diagnostic-only after startup/reload.
    assert RiskManager().can_trade(
        strategy_id=loaded.id,
        current_position=loaded.current_position,
        daily_pnl=loaded.daily_pnl,
        total_pnl=loaded.total_pnl,
        max_positions=loaded.max_positions,
        daily_loss_limit=loaded.daily_loss_limit,
        max_drawdown=loaded.max_drawdown,
        current_balance=loaded.real_balance,
        high_water_mark=loaded.real_hwm,
        account_size=loaded.real_account_size,
        firm=loaded.real_firm,
        has_real_account=loaded.has_real_prop_account,
    ) == (True, "")
    executor.md_feed.subscribe_instrument.assert_awaited_once_with("ES.v.0")
    executor._reconcile_positions.assert_awaited_once()


def test_reload_excludes_distinct_operator_disabled_row_via_sql_predicates():
    executor = _reload_executor()
    db = _EligibilitySnapshotDB(_candidate(is_enabled=False, entry_eligible=True))

    with patch("src.live.executor.get_db", return_value=_NoopContextWithDB(db)):
        asyncio.run(executor._reload_strategies())

    assert executor.strategies == []
    assert executor.md_feed.unsubscribe_instrument.call_args.args == ("OLD",)
    assert executor._reconcile_positions.await_count == 1
    loader_query = next(sql for sql in db.sql if "FROM live_strategies ls" in sql)
    assert "ls.is_enabled = TRUE" in loader_query
    assert "live_strategy_entry_eligible(ls.id)" in loader_query


def test_eval_graduation_threshold_uses_real_executor_decision_boundary():
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._eval_pass_pending = set()
    executor._eval_pending_sim_accounts = set()
    now = datetime.utcnow()
    strategy = SimpleNamespace(
        id=2022,
        sim_account_id=77,
        real_balance=51_500.0,
        unrealized_pnl=1_550.0,
        real_account_size=50_000.0,
        real_profit_target=3_000.0,
        real_balance_updated_at=now,
    )

    assert executor._eval_profit_target_reached(strategy, now=now, buffer=50.0) is True
    strategy.unrealized_pnl = 1_549.99
    assert executor._eval_profit_target_reached(strategy, now=now, buffer=50.0) is False


def test_pending_deferred_entry_is_discarded_while_eval_settlement_is_pending():
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(id=2022, sim_account_id=77, instrument_id="ES.v.0")
    executor._pending_next_bar_entries = {
        strategy.id: {
            "strategy": strategy,
            "signal": {"action": "Buy"},
            "bar_close_ts": datetime.utcnow(),
            "timeout_at_monotonic": float("inf"),
            "timeout_seconds": 90.0,
        }
    }
    executor._eval_pending_sim_accounts = {77}
    executor.md_feed = SimpleNamespace(get_bars=Mock())
    executor._send_order_now = AsyncMock()

    asyncio.run(executor._process_pending_next_bar_entries())

    assert executor._pending_next_bar_entries == {}
    executor.md_feed.get_bars.assert_not_called()
    executor._send_order_now.assert_not_awaited()


class _NoopContextWithDB:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *_args):
        return False


class _SignalLoopRiskSpy:
    """Risk boundary spy that preserves the configured DLL decision."""

    firm_floor_breaker_enabled = True

    def __init__(self, on_veto=None) -> None:
        self.global_limits = SimpleNamespace(global_daily_loss_limit=5_000.0)
        self.calls: list[dict] = []
        self._on_veto = on_veto

    def update_global_state(self, *_args) -> None:
        pass

    def reset_daily(self) -> None:
        pass

    def can_trade(self, **kwargs):
        self.calls.append(kwargs)
        limit = kwargs["daily_loss_limit"]
        if limit is not None and limit > 0 and kwargs["daily_pnl"] <= -limit:
            if self._on_veto is not None:
                self._on_veto()
            return False, "daily_loss_limit"
        max_positions = kwargs["max_positions"]
        if max_positions is not None and abs(kwargs["current_position"]) >= max_positions:
            if self._on_veto is not None:
                self._on_veto()
            return False, "max_positions"
        return True, ""


def _signal_loop_strategy(
    *,
    daily_pnl: float = 0.0,
    unrealized_pnl: float = 0.0,
    daily_loss_limit: float = 0.0,
):
    now = datetime.utcnow()
    return SimpleNamespace(
        id=2022,
        strategy_type_id="test_strategy",
        instrument_id="ES",
        live_instrument_id="ES.v.0",
        current_position=0,
        daily_pnl=daily_pnl,
        unrealized_pnl=unrealized_pnl,
        total_pnl=-50.0,
        historical_pnl=-75.0,
        max_positions=2,
        daily_loss_limit=daily_loss_limit,
        max_drawdown=1_000.0,
        parameters={"sl_ticks": 10},
        tick_size=0.25,
        point_value=50.0,
        contract_size=2.0,
        real_balance=49_500.0,
        real_hwm=50_000.0,
        real_account_size=50_000.0,
        real_firm="topstep",
        real_drawdown_type="trailing",
        real_balance_updated_at=now - timedelta(days=5),
        real_account_name="REAL-2022",
        real_account_created_at=now,
        has_real_prop_account=True,
        follower_accounts=["REAL-2022"],
        real_account_status="funded",
        real_apex_trail_type=None,
        sim_account_id=77,
        orphan_quarantined_at=None,
        session=None,
    )


async def _run_one_signal_loop_tick(
    strategy,
    snapshot,
    *,
    apex_entry_state=None,
    apex_entry_exception: Exception | None = None,
    risk=None,
):
    """Exercise the real signal-loop risk call and collected dispatch seam."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.running = True
    executor.tick_interval = 0
    executor.broker = "tradovate"
    executor.strategies = [strategy]
    executor._probe_alert_dedup_table = AsyncMock()
    executor.load_strategies = AsyncMock()
    executor._record_containment = Mock()
    executor._copy_episode_halts_enabled = Mock(return_value=False)
    # #2151: fresh completed bar at call time so the stale-mark entry gate
    # passes regardless of wall clock / market hours (it fails closed without
    # get_bars, and run() would then never reach the stop hooks below).
    executor.md_feed = SimpleNamespace(
        set_instruments=Mock(),
        connect=AsyncMock(),
        get_bars=lambda *a, **k: pd.DataFrame(
            {"Close": [100.0]},
            index=pd.DatetimeIndex(
                [pd.Timestamp(datetime.utcnow()).floor("min") - pd.Timedelta(minutes=1)]
            ),
        ),
    )
    executor._hydrate_recovery_tasks_on_startup = Mock()
    executor._hydrate_eval_settlement_tasks_on_startup = Mock()
    executor._hydrate_daily_loss_latches = AsyncMock(return_value=True)
    executor._validate_follower_accounts_against_broker = AsyncMock()
    executor._reconcile_positions = AsyncMock()
    executor._warmup_position_state = AsyncMock()
    executor._strategy_names = {}
    executor._heartbeat_loop = AsyncMock()
    executor._feed_recovery_loop = AsyncMock()
    executor._on_critical_task_done = Mock()
    executor._write_session_events = Mock()
    executor._check_fills = AsyncMock()
    executor._process_pending_next_bar_entries = AsyncMock()
    executor._maybe_record_blowout_event = AsyncMock()
    executor._accumulate_risk_block_events = Mock()
    executor._pre_export_resubscribe_check = AsyncMock()
    executor._export_daily_bars_per_instrument = AsyncMock()
    executor._reload_interval = float("inf")
    executor._last_pipeline_log = float("inf")
    executor._flatten_pending = set()
    executor._eval_pass_pending = set()
    executor._eval_pending_sim_accounts = set()
    executor._failure_pause_until = {}
    executor._failure_recovery_until = {}
    executor._copy_leg_halted = {}
    executor._copy_episode_entry_block_reason = Mock(return_value=None)
    executor._live_only_entry_block = Mock(return_value=None)
    executor._stale_tick_entry_block = Mock(return_value=None)
    executor._timing_begin_pass = Mock()
    executor._timing_finish_pass = Mock()
    executor._timing_start = Mock()
    executor._timing_finish = Mock()
    executor._read_latest_account_snapshot = Mock(return_value=snapshot)
    if apex_entry_exception is not None:
        executor._intraday_apex_entry_state = Mock(side_effect=apex_entry_exception)
    elif apex_entry_state is not None:
        executor._intraday_apex_entry_state = Mock(return_value=apex_entry_state)
    executor.generate_signal = AsyncMock(return_value={"action": "Buy"})
    executor.concurrent_dispatch = False
    executor.risk = risk or _SignalLoopRiskSpy(
        on_veto=lambda: setattr(executor, "running", False)
    )
    executor.trader = SimpleNamespace(flatten_position=AsyncMock())
    fake_broker_orders: list[tuple[object, dict]] = []

    async def fake_broker_send(dispatched_strategy, signal):
        fake_broker_orders.append((dispatched_strategy, signal))
        executor.running = False

    executor.execute_signal = fake_broker_send

    async def no_sleep(_seconds):
        pass

    fake_loop = SimpleNamespace(add_signal_handler=Mock())
    with (
        patch("src.live.executor.asyncio.sleep", no_sleep),
        patch("src.live.executor.asyncio.get_running_loop", return_value=fake_loop),
        patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(
                ralph_eval_pass_buffer=50.0,
                ralph_firm_floor_snapshot_max_age_seconds=30.0,
            ),
        ),
    ):
        await executor.run()

    return getattr(executor.risk, "calls", []), fake_broker_orders, executor


@pytest.mark.parametrize(
    ("snapshot", "expected_balance"),
    [
        (None, None),
        ((49_400.0, datetime.utcnow() - timedelta(minutes=2)), 49_400.0),
    ],
    ids=["missing", "stale"],
)
def test_signal_loop_preserves_unavailable_snapshot_telemetry_without_veto(
    snapshot, expected_balance
):
    calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(_signal_loop_strategy(), snapshot)
    )

    assert len(calls) == 1
    observed = calls[0]
    assert observed["historical_pnl"] == -75.0
    assert observed["current_balance"] == 49_500.0
    assert observed["high_water_mark"] == 50_000.0
    assert observed["real_balance_stale"] is True
    assert observed["contract_worst_case_loss"] == 250.0
    assert observed["has_real_account"] is True
    assert observed["snapshot_balance"] == expected_balance
    assert observed["snapshot_stale"] is True
    assert len(fake_broker_orders) == 1
    assert fake_broker_orders[0][1] == {"action": "Buy"}


@pytest.mark.parametrize(
    ("apex_entry_state", "expected_reason"),
    [
        (((50_250.0, 50_500.0), None), None),
        (
            ((47_999.0, 50_000.0), "intraday_apex_floor_breached"),
            "intraday_apex_floor_breached",
        ),
        (
            (None, "intraday_apex_equity_unavailable"),
            "intraday_apex_equity_unavailable",
        ),
    ],
    ids=[
        "healthy-measured-equity-retains-stored-risk-inputs",
        "measured-floor-breach-retains-stored-risk-inputs",
        "unavailable-retains-stored-risk-inputs",
    ],
)
def test_signal_loop_apex_telemetry_preserves_authoritative_risk_inputs_without_veto(
    apex_entry_state,
    expected_reason,
    caplog: pytest.LogCaptureFixture,
):
    strategy = _signal_loop_strategy()
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(
            strategy, None, apex_entry_state=apex_entry_state
        )
    )

    observed = calls[0]
    # Measured Apex equity, including a floor breach, is diagnostic-only. The
    # real RiskManager receives the persisted cash state and its actual staleness.
    assert observed["current_balance"] == 49_500.0
    assert observed["high_water_mark"] == 50_000.0
    assert observed["real_balance_stale"] is True
    assert observed["snapshot_stale"] is True
    assert len(fake_broker_orders) == 1
    if expected_reason:
        assert expected_reason in caplog.text
    if apex_entry_state[0] is not None and expected_reason:
        assert "source=signal" in caplog.text
        assert "diagnostic-only; stored risk inputs retained" in caplog.text
        assert "used for observation" not in caplog.text


def test_signal_loop_telemetry_read_exception_is_diagnostic_only_and_allows_trade(
    caplog: pytest.LogCaptureFixture,
):
    strategy = _signal_loop_strategy()
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"

    calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(
            strategy,
            None,
            apex_entry_exception=RuntimeError("telemetry read failed"),
        )
    )

    assert calls[0]["current_balance"] == 49_500.0
    assert calls[0]["high_water_mark"] == 50_000.0
    assert calls[0]["real_balance_stale"] is True
    assert "source=signal" in caplog.text
    assert "diagnostic-only; stored risk inputs retained" in caplog.text
    assert len(fake_broker_orders) == 1


def test_measured_apex_breach_keeps_genuinely_stale_cash_risk_inputs_nonblocking(
    caplog: pytest.LogCaptureFixture,
):
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"

    calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(
            strategy,
            None,
            apex_entry_state=(
                (47_999.0, 50_000.0),
                "intraday_apex_floor_breached",
            ),
            risk=RiskManager(),
        )
    )

    assert calls == []
    assert "real_account_stale_balance_no_intraday_floor" in caplog.text
    assert len(fake_broker_orders) == 1


@pytest.mark.parametrize(
    "apex_entry_state",
    [
        ((47_999.0, 50_000.0), "intraday_apex_floor_breached"),
        (None, "intraday_apex_equity_unavailable"),
    ],
    ids=["fresh_breach", "missing_snapshot"],
)
def test_open_apex_position_samples_diagnostics_without_flatten_or_order(
    apex_entry_state, caplog: pytest.LogCaptureFixture
):
    """The real run-loop seam observes a held source position before entry gates."""
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.current_position = 1
    strategy.max_positions = 1
    strategy.real_profit_target = None
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"

    calls, fake_broker_orders, executor = asyncio.run(
        _run_one_signal_loop_tick(
            strategy, None, apex_entry_state=apex_entry_state
        )
    )

    assert executor._intraday_apex_entry_state.call_count == 1
    assert "source=open_position" in caplog.text
    assert apex_entry_state[1] in caplog.text
    assert calls[0]["current_position"] == 1
    assert fake_broker_orders == []
    executor.trader.flatten_position.assert_not_awaited()
    assert strategy.current_position == 1
    # Fill checking remains the configured position-management seam and runs
    # before the observation; telemetry cannot skip or replace it.
    executor._check_fills.assert_awaited_once()


def test_missing_apex_snapshot_does_not_fabricate_stale_cash_balance_alarm(
    caplog: pytest.LogCaptureFixture,
):
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    strategy.real_balance_updated_at = datetime.utcnow()
    risk = RiskManager()

    _calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(
            strategy,
            None,
            apex_entry_state=(None, "intraday_apex_equity_unavailable"),
            risk=risk,
        )
    )

    assert "intraday_apex_equity_unavailable" in caplog.text
    assert "real_account_stale_balance_no_intraday_floor" not in caplog.text
    assert len(fake_broker_orders) == 1


def test_missing_apex_snapshot_preserves_genuinely_stale_cash_balance_alarm(
    caplog: pytest.LogCaptureFixture,
):
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    # The fixture's stored balance is intentionally older than the 4.5-day
    # freshness threshold, independent of the unavailable equity sample.
    risk = RiskManager()

    _calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(
            strategy,
            None,
            apex_entry_state=(None, "intraday_apex_equity_unavailable"),
            risk=risk,
        )
    )

    assert "real_account_stale_balance_no_intraday_floor" in caplog.text
    assert len(fake_broker_orders) == 1


def test_open_position_apex_diagnostics_throttle_rearm_and_log_reason_transitions(
    caplog: pytest.LogCaptureFixture,
):
    """Open-position sampling stays loud for changes, not every executor tick."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.current_position = 1
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    executor.strategies = [strategy]
    executor._intraday_apex_entry_state = Mock(
        side_effect=[
            ((47_999.0, 50_000.0), "intraday_apex_floor_breached"),
            ((47_999.0, 50_000.0), "intraday_apex_floor_breached"),
            (None, "intraday_apex_equity_unavailable"),
            (None, "intraday_apex_equity_unavailable"),
            ((50_100.0, 50_100.0), None),
            ((47_999.0, 50_000.0), "intraday_apex_floor_breached"),
        ]
    )

    # Hold monotonic time inside the cooldown: only transitions and recovery
    # rearming, rather than elapsed time, can produce further diagnostics.
    with patch("src.live.executor._time_mod.monotonic", return_value=100.0):
        for _ in range(6):
            executor._observe_open_intraday_apex_positions(datetime.utcnow())

    diagnostics = [
        record.getMessage()
        for record in caplog.records
        if "intraday_apex_telemetry_diagnostic" in record.getMessage()
    ]
    assert len(diagnostics) == 3
    assert "reason=intraday_apex_floor_breached" in diagnostics[0]
    assert "reason=intraday_apex_equity_unavailable" in diagnostics[1]
    assert "reason=intraday_apex_floor_breached" in diagnostics[2]
    assert all("source=open_position" in message for message in diagnostics)


def test_open_position_reporter_error_does_not_suppress_entry_state_failure(
    caplog: pytest.LogCaptureFixture,
):
    """Observer failures and entry-state failures keep separate cooldown channels."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.current_position = 1
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    executor.strategies = [strategy]
    executor.trader = SimpleNamespace(flatten_position=AsyncMock())
    executor.execute_signal = AsyncMock()
    reports = 0

    def one_off_report(observed_strategy, observed_now, *, source):
        nonlocal reports
        reports += 1
        if reports == 1:
            raise RuntimeError("reporter failure")
        return StrategyExecutor._report_intraday_apex_telemetry(
            executor, observed_strategy, observed_now, source=source
        )

    executor._report_intraday_apex_telemetry = one_off_report
    executor._read_intraday_apex_equity = Mock(
        side_effect=RuntimeError("entry failure")
    )
    now = datetime.utcnow()

    with (
        patch("src.live.executor._time_mod.monotonic", return_value=100.0),
        patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(
                ralph_firm_floor_snapshot_max_age_seconds=30.0,
            ),
        ),
    ):
        executor._observe_open_intraday_apex_positions(now)
        executor._observe_open_intraday_apex_positions(now)

    messages = [record.getMessage() for record in caplog.records]
    observer_failures = sum(
        "intraday_apex_open_position_telemetry_failed" in message
        for message in messages
    )
    entry_state_failures = sum(
        message.startswith("intraday_apex_equity_unavailable:")
        for message in messages
    )
    assert observer_failures == 1
    assert entry_state_failures == 1
    assert sum(
        "intraday_apex_telemetry_diagnostic" in message
        and "source=open_position" in message
        and "reason=intraday_apex_equity_unavailable" in message
        for message in messages
    ) == 1
    executor.trader.flatten_position.assert_not_awaited()
    executor.execute_signal.assert_not_awaited()


def test_apex_entry_state_throttles_critical_and_error_diagnostics_then_rearms(
    caplog: pytest.LogCaptureFixture,
):
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    now = datetime.utcnow()
    observations = iter(
        [
            (47_999.0, 50_000.0, now),  # first measured breach: loud
            (47_999.0, 50_000.0, now),  # unchanged breach: suppressed
            (50_000.0, 57_000.0, now),  # distinct implausible transition: loud
            (50_000.0, 57_000.0, now),  # unchanged implausible: suppressed
            (50_100.0, 50_100.0, now),  # healthy: rearm
            (47_999.0, 50_000.0, now),  # re-breach: loud immediately
        ]
    )
    executor._read_intraday_apex_equity = Mock(side_effect=lambda *_args: next(observations))

    with (
        patch("src.live.executor._time_mod.monotonic", return_value=100.0),
        patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(
                ralph_firm_floor_snapshot_max_age_seconds=30.0,
            ),
        ),
    ):
        for _ in range(6):
            executor._intraday_apex_entry_state(strategy, now)

    messages = [record.getMessage() for record in caplog.records]
    assert sum("intraday_apex_floor_breached" in message for message in messages) == 2
    assert sum("intraday_apex_equity_implausible" in message for message in messages) == 1


@pytest.mark.parametrize("unavailable_kind", ["missing", "stale"])
def test_apex_entry_state_rearms_measured_breach_after_unavailable_observation(
    unavailable_kind: str, caplog: pytest.LogCaptureFixture
):
    """A missing/stale sample cannot suppress the next measured floor breach."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    now = datetime.utcnow()
    unavailable_equity = (
        None
        if unavailable_kind == "missing"
        else (47_999.0, 50_000.0, now - timedelta(seconds=31))
    )
    executor._read_intraday_apex_equity = Mock(
        side_effect=[
            (47_999.0, 50_000.0, now),  # measured breach: loud
            unavailable_equity,  # unavailable state: rearm measured breach
            (47_999.0, 50_000.0, now),  # measured re-breach: loud immediately
            (47_999.0, 50_000.0, now),  # identical repeat: throttled
        ]
    )

    with (
        patch("src.live.executor._time_mod.monotonic", return_value=100.0),
        patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(
                ralph_firm_floor_snapshot_max_age_seconds=30.0,
            ),
        ),
    ):
        for _ in range(4):
            executor._report_intraday_apex_telemetry(
                strategy, now, source="activation_recovery"
            )

    critical_breaches = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.CRITICAL
        and record.getMessage().startswith("intraday_apex_floor_breached:")
    ]
    assert len(critical_breaches) == 2
    assert all("equity=47999.00 peak=50000.00 floor=48000.00" in message
               for message in critical_breaches)
    # The actual reporter path also recognizes the unavailable transition, so
    # it logs the two distinct measured breach transitions but not the repeat.
    reporter_breaches = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "intraday_apex_telemetry_diagnostic" in record.getMessage()
        and "source=activation_recovery" in record.getMessage()
        and "reason=intraday_apex_floor_breached" in record.getMessage()
    ]
    assert len(reporter_breaches) == 2


def test_apex_entry_and_telemetry_channels_each_log_transitions_and_relapse(
    caplog: pytest.LogCaptureFixture,
):
    """Entry diagnostics must not consume the source-tagged telemetry transition."""
    executor = StrategyExecutor.__new__(StrategyExecutor)
    strategy = _signal_loop_strategy(daily_loss_limit=0.0)
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    now = datetime.utcnow()
    observations = iter(
        [
            (47_999.0, 50_000.0, now),  # breach
            (50_000.0, 50_000.0, "invalid timestamp"),  # unavailable
            (50_100.0, 50_100.0, now),  # healthy: rearm both channels
            (47_999.0, 50_000.0, now),  # relapse
        ]
    )
    executor._read_intraday_apex_equity = Mock(
        side_effect=lambda *_args: next(observations)
    )

    with (
        patch("src.live.executor._time_mod.monotonic", return_value=100.0),
        patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(
                ralph_firm_floor_snapshot_max_age_seconds=30.0,
            ),
        ),
    ):
        for _ in range(4):
            executor._report_intraday_apex_telemetry(
                strategy, now, source="activation_test"
            )

    entry_diagnostics = [
        record
        for record in caplog.records
        if record.getMessage().startswith(
            (
                "intraday_apex_floor_breached:",
                "intraday_apex_freshness_error:",
            )
        )
    ]
    source_warnings = [
        record
        for record in caplog.records
        if "intraday_apex_telemetry_diagnostic" in record.getMessage()
        and "source=activation_test" in record.getMessage()
    ]

    assert [record.levelno for record in entry_diagnostics] == [
        logging.CRITICAL,
        logging.ERROR,
        logging.CRITICAL,
    ]
    assert [record.levelno for record in source_warnings] == [logging.WARNING] * 3
    assert "reason=intraday_apex_floor_breached" in source_warnings[0].getMessage()
    assert "reason=intraday_apex_equity_unavailable" in source_warnings[1].getMessage()
    assert "reason=intraday_apex_floor_breached" in source_warnings[2].getMessage()


def test_signal_loop_keeps_positive_dll_as_the_only_telemetry_independent_veto():
    strategy = _signal_loop_strategy(
        daily_pnl=-490.0, unrealized_pnl=-10.0, daily_loss_limit=500.0
    )
    calls, fake_broker_orders, _executor = asyncio.run(
        _run_one_signal_loop_tick(strategy, None)
    )

    assert calls[0]["daily_pnl"] == -500.0
    # Positive DLL seats retain their existing DLL gate and do not need the
    # deprecated inert-DLL snapshot observation path.
    assert calls[0]["snapshot_stale"] is None
    assert fake_broker_orders == []
