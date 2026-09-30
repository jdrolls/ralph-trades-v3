"""RiskManager #2022 activation policy and retained telemetry coverage."""

import asyncio
import dataclasses
import importlib.util
import logging
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.modules.setdefault(
    "src.config",
    SimpleNamespace(
        get_settings=lambda: SimpleNamespace(
            ralph_live_backtest_faithful=False,
            ralph_firm_floor_snapshot_breaker_enabled=False,
            telegram_bot_token="",
            telegram_chat_id="",
        )
    ),
)
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}
for _mod in [
    "src.database.connection", "src.database.models", "src.tradovate.auth",
    "src.tradovate.client", "src.tradovate.contracts", "src.tradovate.data",
    "src.tradovate.trading", "src.tradovate.ibkr_feed", "src.crosstrade.auth",
    "src.crosstrade.client", "src.crosstrade.trading", "sqlalchemy",
]:
    sys.modules.setdefault(_mod, MagicMock())
for _poisoned in ("src.live.executor", "src.live.risk"):
    if isinstance(sys.modules.get(_poisoned), MagicMock):
        del sys.modules[_poisoned]

from src.live.executor import (  # noqa: E402
    StrategyExecutor,
    _compute_real_balance_stale,
    _derive_has_real_account,
    _unrealized_dll_breached,
)
from src.live.risk import RiskManager, RiskLimits  # noqa: E402
from src.live.session import get_session_config  # noqa: E402


def _call(rm: RiskManager, **overrides):
    args = dict(
        strategy_id=2022, current_position=0, daily_pnl=0.0, total_pnl=0.0,
        max_positions=None, daily_loss_limit=0.0, max_drawdown=2000.0,
    )
    args.update(overrides)
    return rm.can_trade(**args)


def _firm_config(trailing_drawdown=2500.0):
    module = ModuleType("src.core.firm_configs")
    module.get_firm_config = lambda firm, size: SimpleNamespace(
        trailing_drawdown=trailing_drawdown, lock_drawdown_after=0.0,
    )
    return module


def test_firm_floor_snapshot_settings_keep_compatibility_defaults(monkeypatch, tmp_path):
    monkeypatch.delenv("RALPH_FIRM_FLOOR_SNAPSHOT_MAX_AGE_SECONDS", raising=False)
    monkeypatch.chdir(tmp_path)
    path = Path(__file__).resolve().parents[1] / "src" / "config.py"
    spec = importlib.util.spec_from_file_location("real_config_for_risk", path)
    assert spec and spec.loader
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    config.get_settings.cache_clear()
    try:
        settings = config.get_settings()
        assert settings.ralph_firm_floor_snapshot_max_age_seconds == pytest.approx(900.0)
        assert settings.ralph_firm_floor_snapshot_breaker_enabled is False
    finally:
        config.get_settings.cache_clear()


class TestConfiguredActivationControls:
    def test_positive_daily_loss_limit_blocks_at_boundary(self):
        assert _call(RiskManager(), daily_loss_limit=500.0, daily_pnl=-500.0) == (
            False, "daily_loss_limit"
        )

    @pytest.mark.parametrize("limit", [None, 0.0])
    def test_unconfigured_daily_loss_limit_does_not_block(self, limit):
        assert _call(RiskManager(), daily_loss_limit=limit, daily_pnl=-999999.0)[0] is True

    def test_position_capacity_blocks(self):
        assert _call(RiskManager(), max_positions=2, current_position=-2) == (
            False, "max_positions"
        )

    @pytest.mark.parametrize(
        ("gate_kwargs", "expected"),
        [
            (
                {"daily_loss_limit": 500.0, "daily_pnl": -500.0},
                (False, "daily_loss_limit"),
            ),
            (
                {"max_positions": 1, "current_position": 1},
                (False, "max_positions"),
            ),
        ],
    )
    def test_positive_gates_keep_real_balance_diagnostics(
        self, caplog, gate_kwargs, expected
    ):
        """Configured stops retain their return while real-seat evidence is observed."""
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        rm._firm_floor_breaker_enabled = True
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_000.0)}):
            assert _call(
                rm,
                current_balance=47_000.0,
                high_water_mark=50_000.0,
                max_drawdown=2_000.0,
                has_real_account=True,
                firm="tradeify",
                account_size=50_000.0,
                snapshot_balance=53_000.0,
                snapshot_stale=False,
                **gate_kwargs,
            ) == expected
        assert "max_drawdown_hit_observed_real" in caplog.text
        assert "firm_floor_telemetry_" not in caplog.text

    @pytest.mark.parametrize(
        ("gate_kwargs", "expected", "expects_snapshot_unloaded_telemetry"),
        [
            (
                {"daily_loss_limit": 500.0, "daily_pnl": -500.0},
                (False, "daily_loss_limit"),
                False,
            ),
            (
                {"max_positions": 1, "current_position": 1},
                (False, "max_positions"),
                True,
            ),
        ],
    )
    def test_positive_gates_observe_unloaded_real_balance_without_config_alarm(
        self, caplog, gate_kwargs, expected, expects_snapshot_unloaded_telemetry
    ):
        """A missing real measurement is not converted into invented equity or config state."""
        caplog.set_level(logging.WARNING)
        rm = RiskManager()
        rm._firm_floor_breaker_enabled = True
        assert _call(
            rm,
            current_balance=None,
            high_water_mark=None,
            has_real_account=True,
            firm=None,
            account_size=None,
            snapshot_balance=None,
            snapshot_stale=True,
            **gate_kwargs,
        ) == expected
        assert "real_balance_telemetry_missing" in caplog.text
        assert "max_drawdown_hit_observed_real" not in caplog.text
        assert "firm_floor_telemetry_config_error" not in caplog.text
        assert "firm_floor_telemetry_missing:" not in caplog.text
        assert (
            "firm_floor_telemetry_high_water_mark_missing" in caplog.text
        ) is expects_snapshot_unloaded_telemetry

    def test_malformed_balance_telemetry_keeps_valid_signal_allowed(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()

        assert _call(
            rm, current_balance="not-a-balance", high_water_mark=50_000.0,
            has_real_account=True,
        ) == (True, "")
        assert "real_balance_telemetry_invalid" in caplog.text

    def test_malformed_balance_telemetry_cannot_override_positive_dll(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()

        assert _call(
            rm, daily_loss_limit=500.0, daily_pnl=-500.0,
            current_balance="not-a-balance", high_water_mark=50_000.0,
            has_real_account=True,
        ) == (False, "daily_loss_limit")
        assert "real_balance_telemetry_invalid" in caplog.text

    def test_malformed_firm_config_or_snapshot_never_suppresses_entry(self, caplog):
        caplog.set_level(logging.WARNING)
        rm = RiskManager()
        rm._firm_floor_breaker_enabled = True
        malformed_config = ModuleType("src.core.firm_configs")
        malformed_config.get_firm_config = lambda _firm, _size: SimpleNamespace(
            trailing_drawdown=object(), lock_drawdown_after=0.0,
        )

        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config()}):
            assert _call(
                rm, current_balance=50_000.0, high_water_mark=50_000.0,
                account_size=50_000.0, firm="apex", has_real_account=True,
                snapshot_balance="not-a-balance", snapshot_stale=False,
            ) == (True, "")
        with patch.dict(sys.modules, {"src.core.firm_configs": malformed_config}):
            assert _call(
                rm, current_balance=50_000.0, high_water_mark=50_000.0,
                account_size=50_000.0, firm="apex", has_real_account=True,
                snapshot_balance=50_000.0, snapshot_stale=False,
            ) == (True, "")

        assert "firm_floor_telemetry_invalid" in caplog.text
        assert "firm_floor_telemetry_config_error" in caplog.text

    def test_observation_failure_warning_is_throttled_per_strategy_and_condition(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.WARNING)
        rm = RiskManager()
        malformed_balance = dict(
            current_balance="not-a-balance", high_water_mark=50_000.0,
            has_real_account=True,
        )

        for _ in range(3):
            assert _call(rm, **malformed_balance) == (True, "")
        assert caplog.text.count("real_balance_telemetry_invalid") == 1

        clock["now"] += 300.0
        assert _call(rm, **malformed_balance) == (True, "")
        assert caplog.text.count("real_balance_telemetry_invalid") == 2

        rm._firm_floor_breaker_enabled = True
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config()}):
            for _ in range(3):
                assert _call(
                    rm, current_balance=50_000.0, high_water_mark=50_000.0,
                    account_size=50_000.0, firm="apex", has_real_account=True,
                    snapshot_balance="not-a-balance", snapshot_stale=False,
                ) == (True, "")
        assert caplog.text.count("firm_floor_telemetry_invalid") == 1

    def test_explicit_operator_disable_is_the_only_disable_path(self):
        rm = RiskManager()
        rm.disable_strategy(2022)
        assert _call(rm) == (False, "emergency_disabled")
        rm.enable_strategy(2022)
        assert _call(rm) == (True, "")

    def test_global_limits_remain_observed_without_vetoes_outside_faithful_mode(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager(RiskLimits(max_global_positions=1, global_daily_loss_limit=100.0))
        rm._backtest_faithful = False
        rm.update_global_state(1, 0.0)
        assert _call(rm) == (True, "")
        rm.update_global_state(0, -100.0)
        assert _call(rm) == (True, "")
        assert "global_position_limit_observed" in caplog.text
        assert "global_daily_loss_limit_observed" in caplog.text


class TestDiagnosticOnlyAccountSignals:
    def test_measured_real_maxdd_allows_and_records_no_cliff(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        assert _call(rm, current_balance=47000.0, high_water_mark=50000.0,
                     max_drawdown=2000.0, has_real_account=True) == (True, "")
        assert "max_drawdown_hit_observed_real" in caplog.text
        assert rm.is_disabled(2022) is False
        assert rm._last_cliff_detail == {}

    def test_in_memory_maxdd_is_diagnostic_not_a_historical_cliff(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        assert _call(rm, total_pnl=-2500.0, max_drawdown=2000.0) == (True, "")
        assert "max_drawdown_hit_observed" in caplog.text
        assert rm._last_cliff_detail == {}

    def test_unloaded_balance_allows_while_retaining_one_shot_alarm(self, monkeypatch, caplog):
        caplog.set_level(logging.ERROR)
        pages = []
        monkeypatch.setattr("src.live.risk._send_unloaded_persistent_telegram",
                            lambda strategy_id, duration: pages.append((strategy_id, duration)))
        rm = RiskManager()
        rm._unloaded_balance_escalate_seconds = 0.0
        for _ in range(3):
            assert _call(rm, total_pnl=-999999.0, current_balance=None,
                         high_water_mark=None, has_real_account=True) == (True, "")
        assert caplog.text.count("real_balance_telemetry_missing_persistent") == 1
        assert "max_drawdown_real_balance_unloaded" not in caplog.text
        assert len(pages) == 1
        assert 2022 in rm._unloaded_balance_escalated
        assert rm.is_disabled(2022) is False

    def test_loaded_balance_rearms_unloaded_alarm_tracking(self):
        rm = RiskManager()
        _call(rm, current_balance=None, high_water_mark=None, has_real_account=True)
        assert 2022 in rm._first_unloaded_balance_seen
        assert _call(rm, current_balance=49900.0, high_water_mark=50000.0,
                     has_real_account=True) == (True, "")
        assert 2022 not in rm._first_unloaded_balance_seen

    def test_none_max_drawdown_real_loaded_allows_and_warns_once(self, caplog):
        """NULL/zero max drawdown is a one-shot real-seat diagnostic, never a veto."""
        caplog.set_level(logging.ERROR)
        for strategy_id, max_drawdown in ((2022, None), (2023, 0.0)):
            caplog.clear()
            rm = RiskManager()
            kwargs = dict(
                strategy_id=strategy_id, max_drawdown=max_drawdown,
                current_balance=49000.0, high_water_mark=50000.0,
                has_real_account=True,
            )
            for _ in range(3):
                assert _call(rm, **kwargs) == (True, "")
            assert caplog.text.count("real_account_max_drawdown_disabled") == 1
            assert rm.is_disabled(strategy_id) is False

    def test_none_max_drawdown_real_unloaded_still_alarms_once(self, caplog):
        """An unloaded NULL/zero-MDD real seat retains its one-shot diagnostic."""
        caplog.set_level(logging.ERROR)
        for strategy_id, max_drawdown in ((2022, None), (2023, 0.0)):
            caplog.clear()
            rm = RiskManager()
            for _ in range(3):
                assert _call(
                    rm, strategy_id=strategy_id, max_drawdown=max_drawdown,
                    current_balance=None, high_water_mark=None, has_real_account=True,
                ) == (True, "")
            assert caplog.text.count("real_account_max_drawdown_disabled") == 1
            assert rm.is_disabled(strategy_id) is False

    def test_stale_real_balance_without_dll_alarms_once_and_rearms(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        kwargs = dict(current_balance=49000.0, high_water_mark=50000.0,
                      has_real_account=True, daily_loss_limit=0.0)
        assert _call(rm, real_balance_stale=True, **kwargs) == (True, "")
        assert _call(rm, real_balance_stale=True, **kwargs) == (True, "")
        assert caplog.text.count("real_account_stale_balance_no_intraday_floor") == 1
        assert _call(rm, real_balance_stale=False, **kwargs) == (True, "")
        assert _call(rm, real_balance_stale=True, **kwargs) == (True, "")
        assert caplog.text.count("real_account_stale_balance_no_intraday_floor") == 2

    def test_near_floor_is_observed_not_vetoed(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config()}):
            assert _call(rm, current_balance=47600.0, high_water_mark=50000.0,
                         account_size=50000.0, firm="Apex",
                         contract_worst_case_loss=500.0) == (True, "")
        assert "real_account_near_drawdown_floor_observed" in caplog.text


class TestBalanceTelemetryValidity:
    @pytest.mark.parametrize(
        ("current_balance", "high_water_mark"),
        [
            (float("nan"), 50_000.0),
            (50_000.0, float("inf")),
            ("not-a-balance", 50_000.0),
            (50_000.0, "not-a-high-water-mark"),
        ],
        ids=["nan", "infinity", "unparseable_balance", "unparseable_hwm"],
    )
    def test_invalid_balance_telemetry_is_unmeasurable_and_non_vetoing(
        self, caplog, current_balance, high_water_mark
    ):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()

        assert _call(
            rm, current_balance=current_balance, high_water_mark=high_water_mark,
            has_real_account=True,
        ) == (True, "")
        assert 2022 in rm._first_unloaded_balance_seen
        assert "real_balance_telemetry_invalid" in caplog.text
        assert "real_balance_telemetry_missing:" not in caplog.text

    def test_zero_balance_and_hwm_are_valid_loaded_telemetry(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        assert _call(
            rm, current_balance=None, high_water_mark=None, has_real_account=True,
        ) == (True, "")
        assert 2022 in rm._first_unloaded_balance_seen

        assert _call(
            rm, current_balance=0.0, high_water_mark=0.0, has_real_account=True,
        ) == (True, "")
        assert 2022 not in rm._first_unloaded_balance_seen
        assert "real_balance_telemetry_invalid" not in caplog.text

    def test_corrupt_samples_preserve_escalation_timer_until_finite_recovery(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        send = MagicMock()
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        monkeypatch.setattr("src.live.risk._send_unloaded_persistent_telegram", send)
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        corrupt = dict(
            current_balance=float("nan"), high_water_mark=50_000.0,
            has_real_account=True,
        )

        assert _call(rm, **corrupt) == (True, "")
        assert rm._first_unloaded_balance_seen[2022] == 1_000.0
        assert _call(rm, **corrupt) == (True, "")
        assert caplog.text.count("real_balance_telemetry_invalid") == 1

        clock["now"] = 1_900.0
        assert _call(rm, **corrupt) == (True, "")
        send.assert_called_once_with(2022, 900.0)
        assert 2022 in rm._unloaded_balance_escalated
        assert rm._first_unloaded_balance_seen[2022] == 1_000.0

        clock["now"] = 1_901.0
        assert _call(
            rm, current_balance=50_000.0, high_water_mark=50_000.0,
            has_real_account=True,
        ) == (True, "")
        assert 2022 not in rm._first_unloaded_balance_seen
        assert 2022 not in rm._unloaded_balance_escalated

        clock["now"] = 2_000.0
        assert _call(
            rm, current_balance=None, high_water_mark=None, has_real_account=True,
        ) == (True, "")
        assert rm._first_unloaded_balance_seen[2022] == 2_000.0


class TestUnloadedBalanceAlarmLifecycle:
    def test_pre_escalation_warning_does_not_page(self, monkeypatch, caplog):
        """The 900-second persistent-alarm threshold does not page early."""
        caplog.set_level(logging.WARNING)
        clock = {"now": 1_000.0}
        send = MagicMock()
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        monkeypatch.setattr("src.live.risk._send_unloaded_persistent_telegram", send)
        rm = RiskManager()

        assert _call(
            rm, max_drawdown=None, current_balance=None, high_water_mark=None,
            has_real_account=True,
        ) == (True, "")
        clock["now"] += 899.0
        assert _call(
            rm, max_drawdown=None, current_balance=None, high_water_mark=None,
            has_real_account=True,
        ) == (True, "")

        send.assert_not_called()
        assert "real_balance_telemetry_missing" in caplog.text
        assert "real_balance_telemetry_missing_persistent" not in caplog.text

    def test_wrapper_executes_post_on_thread(self, monkeypatch):
        """The Telegram chokepoint runs off-loop without making a network request."""
        import threading

        done = threading.Event()
        worker_ids = []
        caller_thread_id = threading.get_ident()

        def post_chokepoint(strategy_id, unmeasurable_for, loop):
            assert (strategy_id, unmeasurable_for, loop) == (2022, 900.0, None)
            worker_ids.append(threading.get_ident())
            done.set()

        monkeypatch.setattr("src.live.risk._post_unloaded_persistent_telegram", post_chokepoint)
        from src.live.risk import _send_unloaded_persistent_telegram
        _send_unloaded_persistent_telegram(2022, 900.0)

        assert done.wait(timeout=1), "unloaded-balance post chokepoint was not invoked"
        assert len(worker_ids) == 1
        assert worker_ids[0] != caller_thread_id

    def test_load_clears_unloaded_tracking(self, monkeypatch):
        """A loaded balance re-arms the one-shot alarm for a later 900s outage."""
        clock = {"now": 1_000.0}
        send = MagicMock()
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        monkeypatch.setattr("src.live.risk._send_unloaded_persistent_telegram", send)
        rm = RiskManager()

        unloaded = dict(
            max_drawdown=None, current_balance=None, high_water_mark=None,
            has_real_account=True,
        )
        assert _call(rm, **unloaded) == (True, "")
        clock["now"] = 1_899.0
        assert _call(rm, **unloaded) == (True, "")
        send.assert_not_called()
        clock["now"] = 1_900.0
        assert _call(rm, **unloaded) == (True, "")
        send.assert_called_once_with(2022, 900.0)

        assert _call(
            rm, max_drawdown=None, current_balance=50000.0, high_water_mark=50000.0,
            has_real_account=True,
        ) == (True, "")
        assert 2022 not in rm._first_unloaded_balance_seen
        assert 2022 not in rm._unloaded_balance_escalated

        clock["now"] = 2_000.0
        assert _call(rm, **unloaded) == (True, "")
        clock["now"] = 2_900.0
        assert _call(rm, **unloaded) == (True, "")
        assert send.call_args_list == [
            ((2022, 900.0), {}),
            ((2022, 900.0), {}),
        ]


class TestStaleNoDllFloorAlarm:
    def _stale_call(self, rm, **overrides):
        kwargs = dict(
            max_drawdown=None, current_balance=49000.0, high_water_mark=50000.0,
            has_real_account=True, real_balance_stale=True,
        )
        kwargs.update(overrides)
        return _call(rm, **kwargs)

    def test_stale_real_none_dll_also_fires(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        assert self._stale_call(rm, daily_loss_limit=None) == (True, "")
        assert "real_account_stale_balance_no_intraday_floor" in caplog.text
        assert rm.is_disabled(2022) is False

    def test_stale_real_with_dll_floor_no_alarm(self, caplog):
        caplog.set_level(logging.ERROR)
        assert self._stale_call(RiskManager(), daily_loss_limit=500.0) == (True, "")
        assert "real_account_stale_balance_no_intraday_floor" not in caplog.text

    def test_fresh_real_no_alarm(self, caplog):
        caplog.set_level(logging.ERROR)
        assert self._stale_call(RiskManager(), real_balance_stale=False) == (True, "")
        assert "real_account_stale_balance_no_intraday_floor" not in caplog.text

    def test_non_real_seat_no_alarm(self, caplog):
        caplog.set_level(logging.ERROR)
        assert self._stale_call(RiskManager(), has_real_account=False) == (True, "")
        assert "real_account_stale_balance_no_intraday_floor" not in caplog.text


class TestSnapshotObservationCompatibility:
    def _rm(self):
        rm = RiskManager()
        rm._firm_floor_breaker_enabled = True
        return rm

    @pytest.mark.parametrize("snapshot_balance,snapshot_stale,expected", [
        (None, True, "firm_floor_no_snapshot"),
        (53000.0, True, "firm_floor_stale_snapshot"),
        (49000.0, False, "firm_floor_snapshot_breaker"),
    ])
    def test_snapshot_decision_retains_would_block_evidence(self, snapshot_balance, snapshot_stale, expected):
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2000.0)}):
            assert self._rm()._firm_floor_snapshot_decision(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=snapshot_balance,
                snapshot_stale=snapshot_stale, high_water_mark=52000.0, firm="tradeify",
                account_size=50000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0) == expected

    def test_stale_and_missing_snapshot_can_never_veto_can_trade(self):
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2000.0)}):
            assert _call(self._rm(), has_real_account=True, current_balance=52000.0,
                         high_water_mark=52000.0, firm="tradeify", account_size=50000.0,
                         snapshot_balance=None, snapshot_stale=True) == (True, "")

    def test_fresh_safe_snapshot_has_no_would_block_reason(self):
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2000.0)}):
            assert self._rm()._firm_floor_snapshot_decision(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=53000.0,
                snapshot_stale=False, high_water_mark=52000.0, firm="tradeify",
                account_size=50000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0) == ""

    def test_snapshot_transition_from_stale_to_breach_logs_each_condition(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_000.0)}):
            assert rm._firm_floor_snapshot_decision(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=53_000.0,
                snapshot_stale=True, high_water_mark=52_000.0, firm="tradeify",
                account_size=50_000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0,
            ) == "firm_floor_stale_snapshot"
            assert rm._firm_floor_snapshot_decision(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=49_000.0,
                snapshot_stale=False, high_water_mark=52_000.0, firm="tradeify",
                account_size=50_000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0,
            ) == "firm_floor_snapshot_breaker"
        assert caplog.text.count("firm_floor_telemetry_stale") == 1
        assert caplog.text.count("firm_floor_distance_observed") == 1

    def test_alternating_snapshot_reasons_keep_each_throttle_timestamp(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_000.0)}):
            stale = dict(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=53_000.0,
                snapshot_stale=True, high_water_mark=52_000.0, firm="tradeify",
                account_size=50_000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0,
            )
            breach = {**stale, "snapshot_balance": 49_000.0, "snapshot_stale": False}
            safe = {**stale, "snapshot_stale": False}

            for decision in (stale, breach, stale, breach):
                assert rm._firm_floor_snapshot_decision(**decision)
                clock["now"] += 1.0
            assert caplog.text.count("firm_floor_telemetry_stale") == 1
            assert caplog.text.count("firm_floor_distance_observed") == 1

            # A continuously healthy snapshot expires both recorded conditions.
            assert rm._firm_floor_snapshot_decision(**safe) == ""
            clock["now"] += 300.0
            assert rm._firm_floor_snapshot_decision(**safe) == ""
            assert rm._firm_floor_snapshot_decision(**stale) == "firm_floor_stale_snapshot"
            assert rm._firm_floor_snapshot_decision(**breach) == "firm_floor_snapshot_breaker"
        assert caplog.text.count("firm_floor_telemetry_stale") == 2
        assert caplog.text.count("firm_floor_distance_observed") == 2

    def test_healthy_snapshot_rearms_a_later_breach(self, monkeypatch, caplog):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_000.0)}):
            breach = dict(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=49_000.0,
                snapshot_stale=False, high_water_mark=52_000.0, firm="tradeify",
                account_size=50_000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0,
            )
            safe = {**breach, "snapshot_balance": 53_000.0}
            assert rm._firm_floor_snapshot_decision(**breach) == "firm_floor_snapshot_breaker"
            assert rm._firm_floor_snapshot_decision(**safe) == ""
            # A one-tick healthy result cannot create a fresh error episode.
            assert rm._firm_floor_snapshot_decision(**breach) == "firm_floor_snapshot_breaker"
            assert caplog.text.count("firm_floor_distance_observed") == 1

            assert rm._firm_floor_snapshot_decision(**safe) == ""
            clock["now"] += 300.0
            assert rm._firm_floor_snapshot_decision(**safe) == ""
            assert rm._firm_floor_snapshot_decision(**breach) == "firm_floor_snapshot_breaker"
        assert caplog.text.count("firm_floor_distance_observed") == 2

    def test_unloaded_high_water_mark_is_not_a_configuration_error(self, caplog):
        caplog.set_level(logging.ERROR)
        reason = self._rm()._firm_floor_snapshot_decision(
            strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=53_000.0,
            snapshot_stale=False, high_water_mark=None, firm="tradeify",
            account_size=50_000.0, contract_worst_case_loss=500.0,
            real_balance_safety_buffer=2.0,
        )
        assert reason == "firm_floor_high_water_mark_missing"
        assert "firm_floor_telemetry_high_water_mark_missing" in caplog.text
        assert "firm_floor_telemetry_config_error" not in caplog.text
        assert "firm_floor_telemetry_missing:" not in caplog.text

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("snapshot_balance", float("nan")),
            ("snapshot_balance", float("inf")),
            ("snapshot_balance", float("-inf")),
            ("high_water_mark", float("nan")),
            ("high_water_mark", float("inf")),
            ("high_water_mark", float("-inf")),
            ("snapshot_balance", "not-a-number"),
            ("high_water_mark", "not-a-number"),
        ],
    )
    def test_fresh_invalid_snapshot_is_unmeasurable(self, field, value, caplog):
        caplog.set_level(logging.ERROR)
        inputs = dict(
            strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=53_000.0,
            snapshot_stale=False, high_water_mark=52_000.0, firm="tradeify",
            account_size=50_000.0, contract_worst_case_loss=500.0,
            real_balance_safety_buffer=2.0,
        )
        inputs[field] = value

        assert self._rm()._firm_floor_snapshot_decision(**inputs) == (
            "firm_floor_snapshot_invalid"
        )
        assert "firm_floor_telemetry_invalid" in caplog.text
        assert "firm_floor_distance_observed" not in caplog.text

    def test_finite_zero_snapshot_and_high_water_mark_are_measurable(self):
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_000.0)}):
            assert self._rm()._firm_floor_snapshot_decision(
                strategy_id=2022, daily_loss_limit=0.0, snapshot_balance=0.0,
                snapshot_stale=False, high_water_mark=0.0, firm="tradeify",
                account_size=50_000.0, contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0,
            ) == ""

    @pytest.mark.parametrize(
        ("prior_snapshot_balance", "prior_stale", "prior_reason"),
        [
            (49_000.0, False, "firm_floor_snapshot_breaker"),
            (53_000.0, True, "firm_floor_stale_snapshot"),
        ],
    )
    def test_invalid_samples_do_not_complete_latched_alarm_recovery(
        self, monkeypatch, prior_snapshot_balance, prior_stale, prior_reason
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        rm = self._rm()
        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_000.0)}):
            prior = dict(
                strategy_id=2022, daily_loss_limit=0.0,
                snapshot_balance=prior_snapshot_balance, snapshot_stale=prior_stale,
                high_water_mark=52_000.0, firm="tradeify", account_size=50_000.0,
                contract_worst_case_loss=500.0, real_balance_safety_buffer=2.0,
            )
            healthy = {**prior, "snapshot_balance": 53_000.0, "snapshot_stale": False}
            invalid = {**healthy, "snapshot_balance": float("nan")}
            assert rm._firm_floor_snapshot_decision(**prior) == prior_reason
            clock["now"] += 1.0
            assert rm._firm_floor_snapshot_decision(**healthy) == ""
            clock["now"] += 1.0
            assert rm._firm_floor_snapshot_decision(**invalid) == "firm_floor_snapshot_invalid"
            clock["now"] += 301.0
            assert rm._firm_floor_snapshot_decision(**invalid) == "firm_floor_snapshot_invalid"

            prior_key = (2022, prior_reason)
            assert prior_key in rm._last_firm_floor_log
            assert rm._last_firm_floor_log[prior_key].healthy_since is None

            # Only sustained finite health clears both the invalid reading and
            # the pre-existing alarm, after which the historical condition re-arms.
            assert rm._firm_floor_snapshot_decision(**healthy) == ""
            clock["now"] += 300.0
            assert rm._firm_floor_snapshot_decision(**healthy) == ""
            assert prior_key not in rm._last_firm_floor_log
            assert rm._firm_floor_snapshot_decision(**prior) == prior_reason

    def test_invalid_snapshot_never_vetoes_unconfigured_entry(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        assert _call(
            rm, has_real_account=True, current_balance=53_000.0,
            high_water_mark=52_000.0, firm="tradeify", account_size=50_000.0,
            snapshot_balance="not-a-number", snapshot_stale=False,
        ) == (True, "")
        assert "firm_floor_telemetry_invalid" in caplog.text

    def test_positive_dll_still_blocks_with_invalid_snapshot(self):
        assert _call(
            self._rm(), has_real_account=True, current_balance=53_000.0,
            high_water_mark=52_000.0, firm="tradeify", account_size=50_000.0,
            snapshot_balance=float("nan"), snapshot_stale=False,
            daily_loss_limit=500.0, daily_pnl=-500.0,
        ) == (False, "daily_loss_limit")


class TestDailyLossLimitAndUnrealizedBoundaries:
    """Configured DLL remains an active entry gate; its force-flatten helper is pure."""

    @pytest.mark.parametrize(
        ("daily_pnl", "expected"),
        [(-499.99, (True, "")), (-500.0, (False, "daily_loss_limit")), (-501.0, (False, "daily_loss_limit"))],
    )
    def test_configured_dll_boundary(self, daily_pnl, expected):
        assert _call(RiskManager(), daily_loss_limit=500.0, daily_pnl=daily_pnl) == expected

    @pytest.mark.parametrize(
        ("daily_pnl", "unrealized_pnl", "limit", "expected"),
        [
            (-250.0, -249.99, 500.0, False),
            (-250.0, -250.0, 500.0, True),
            (-250.0, -251.0, 500.0, True),
            (-250.0, 100.0, 500.0, False),
            (-999.0, -1.0, None, False),
            (-999.0, -1.0, 0.0, False),
        ],
    )
    def test_unrealized_dll_boundaries(self, daily_pnl, unrealized_pnl, limit, expected):
        assert _unrealized_dll_breached(daily_pnl, unrealized_pnl, limit) is expected


class TestComputeRealBalanceStale:
    """Freshness normalization remains independently covered, even though it is diagnostic."""

    NOW = datetime(2026, 6, 5, 13, 30, 0)

    def test_fresh_balance_is_not_stale(self):
        assert _compute_real_balance_stale(self.NOW - timedelta(days=3), self.NOW) is False

    def test_old_balance_is_stale(self):
        assert _compute_real_balance_stale(self.NOW - timedelta(days=5), self.NOW) is True

    def test_exact_boundary_is_not_stale(self):
        assert _compute_real_balance_stale(
            self.NOW - timedelta(seconds=4.5 * 24 * 3600), self.NOW
        ) is False

    def test_missing_timestamp_fails_stale(self):
        assert _compute_real_balance_stale(None, self.NOW) is True

    def test_aware_timestamp_is_normalized_to_utc(self):
        aware = (self.NOW - timedelta(days=1)).replace(tzinfo=timezone.utc)
        assert _compute_real_balance_stale(aware, self.NOW) is False


# The row fixture mirrors executor.py's current 14-element hot-reload tuple.
def _make_strategy(
    sid=1, daily_loss_limit=5000.0, max_drawdown=2000.0, contract_size=1.0,
    max_positions=None, session_start=None, session_end=None, trading_days=None,
    orphan_quarantined_at=None, orphan_recovery_suppressed=False,
    entry_timing_mode="signal_close", role="bench",
    executor_revision="stable", authorization_revision=0, configuration_fingerprint="",
):
    strategy = MagicMock()
    strategy.id = sid
    strategy.daily_loss_limit = daily_loss_limit
    strategy.max_drawdown = max_drawdown
    strategy.contract_size = contract_size
    strategy.max_positions = max_positions
    strategy.session = get_session_config(
        session_start=session_start, session_end=session_end, trading_days=trading_days
    )
    strategy.orphan_quarantined_at = orphan_quarantined_at
    strategy.orphan_recovery_suppressed = orphan_recovery_suppressed
    strategy.entry_timing_mode = entry_timing_mode
    strategy.role = role
    strategy.executor_revision = executor_revision
    strategy.authorization_revision = authorization_revision
    strategy.configuration_fingerprint = configuration_fingerprint
    return strategy


def _make_db_row(**overrides):
    values = dict(
        id=1, daily_loss_limit=5000.0, max_drawdown=2000.0, contract_size=1.0,
        max_positions=None, session_start=None, session_end=None,
        trading_days=None, orphan_quarantined_at=None,
        orphan_recovery_suppressed=False,
        entry_timing_mode="signal_close", role="bench", executor_revision="stable",
        authorization_revision=0, configuration_fingerprint="",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _db_fingerprint(row):
    return (
        float(row.daily_loss_limit) if row.daily_loss_limit is not None else None,
        float(row.max_drawdown) if row.max_drawdown is not None else None,
        float(row.contract_size or 1.0), row.max_positions,
        row.session_start or time(9, 30), row.session_end or time(16, 0),
        row.trading_days or "Mon,Tue,Wed,Thu,Fri", row.orphan_quarantined_at is not None,
        bool(row.orphan_recovery_suppressed),
        row.entry_timing_mode or "signal_close",
        row.role if row.role in ("live", "bench", "test") else "",
        row.executor_revision if row.executor_revision in ("stable", "canary") else "stable",
        int(row.authorization_revision or 0), row.configuration_fingerprint or "",
    )


class TestHotReloadFingerprint:
    def test_current_fixture_matches_current_field_count(self):
        row = _make_db_row(configuration_fingerprint="a", authorization_revision=3)
        assert len(_db_fingerprint(row)) == 14
        assert _db_fingerprint(row) == StrategyExecutor._strategy_field_fingerprint(
            _make_strategy(configuration_fingerprint="a", authorization_revision=3)
        )

    @pytest.mark.parametrize(
        ("field", "old", "new"),
        [
            ("daily_loss_limit", 0.0, 5000.0),
            ("max_drawdown", 1000.0, 3000.0),
            ("contract_size", 0.5, 1.0),
            ("max_positions", 1, 3),
            ("entry_timing_mode", "signal_close", "next_bar"),
            ("role", "bench", "live"),
            ("executor_revision", "stable", "canary"),
            ("authorization_revision", 0, 1),
            ("configuration_fingerprint", "before", "after"),
        ],
    )
    def test_detects_each_mutable_fingerprint_field(self, field, old, new):
        assert _db_fingerprint(_make_db_row(**{field: new})) != (
            StrategyExecutor._strategy_field_fingerprint(_make_strategy(**{field: old}))
        )

    @pytest.mark.parametrize(
        ("field", "old", "new"),
        [
            ("session_start", time(9, 30), time(10, 0)),
            ("session_end", time(16, 0), time(15, 0)),
            ("trading_days", "Mon,Tue,Wed,Thu,Fri", "Mon,Wed,Fri"),
        ],
    )
    def test_detects_each_session_fingerprint_field(self, field, old, new):
        assert _db_fingerprint(_make_db_row(**{field: new})) != (
            StrategyExecutor._strategy_field_fingerprint(_make_strategy(**{field: old}))
        )

    @pytest.mark.parametrize("memory_value,row_value", [(None, datetime(2026, 5, 14)), (datetime(2026, 5, 14), None)])
    def test_detects_orphan_quarantine_set_changes(self, memory_value, row_value):
        assert _db_fingerprint(_make_db_row(orphan_quarantined_at=row_value)) != (
            StrategyExecutor._strategy_field_fingerprint(
                _make_strategy(orphan_quarantined_at=memory_value)
            )
        )

    def test_detects_orphan_recovery_suppression_changes(self):
        assert _db_fingerprint(_make_db_row(orphan_recovery_suppressed=True)) != (
            StrategyExecutor._strategy_field_fingerprint(_make_strategy())
        )


class TestFeatureRouterSnapshotLoad:
    def test_loads_known_feature_phase_inside_savepoint(self):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [
            SimpleNamespace(feature_name="canary_selfcheck", phase="canary")
        ]
        router = StrategyExecutor._feature_router_from_db(db)
        db.begin_nested.assert_called_once_with()
        assert router.enabled("canary_selfcheck", role="bench", executor_revision="canary") is True
        assert router.enabled("canary_selfcheck", role="live", executor_revision="canary") is False

    def test_load_error_returns_empty_router(self):
        db = MagicMock()
        db.execute.side_effect = RuntimeError("feature table unavailable")
        router = StrategyExecutor._feature_router_from_db(db)
        db.begin_nested.assert_called_once_with()
        assert router.enabled("canary_selfcheck", role="bench", executor_revision="canary") is False


class TestHotReloadDispatch:
    def _executor(self, strategies):
        executor = StrategyExecutor.__new__(StrategyExecutor)
        executor.strategies = strategies
        executor.feature_router = MagicMock()
        executor._reload_strategies = AsyncMock()
        executor._ensure_strategy_subscriptions = AsyncMock()
        executor._maybe_refresh_follower_accounts = AsyncMock()
        executor._persist_runtime_acknowledgements = MagicMock()
        return executor

    def _db_context(self, rows):
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = rows
        db.begin_nested.return_value.__enter__.return_value = db
        context = MagicMock()
        context.__enter__.return_value = db
        context.__exit__.return_value = False
        return db, context

    def _run_reload(self, executor, rows):
        db, context = self._db_context(rows)
        with patch("src.live.executor.get_db", return_value=context), patch.object(
            StrategyExecutor, "_feature_router_from_db", return_value=MagicMock()
        ):
            asyncio.run(executor._maybe_reload_strategies())
        return db

    def test_field_change_dispatches_reload(self):
        executor = self._executor([_make_strategy(daily_loss_limit=0.0)])
        self._run_reload(executor, [_make_db_row(daily_loss_limit=5000.0)])
        executor._reload_strategies.assert_awaited_once()

    def test_matching_fields_do_not_dispatch_reload(self):
        executor = self._executor([_make_strategy()])
        self._run_reload(executor, [_make_db_row()])
        executor._reload_strategies.assert_not_awaited()
        executor._ensure_strategy_subscriptions.assert_awaited_once()

    def test_id_set_change_dispatches_reload(self):
        executor = self._executor([_make_strategy(sid=1)])
        self._run_reload(executor, [_make_db_row(id=1), _make_db_row(id=2)])
        executor._reload_strategies.assert_awaited_once()
        executor._ensure_strategy_subscriptions.assert_awaited_once()

    def test_orphan_quarantine_clear_dispatches_reload(self):
        executor = self._executor([_make_strategy(orphan_quarantined_at=datetime(2026, 5, 14))])
        self._run_reload(executor, [_make_db_row(orphan_quarantined_at=None)])
        executor._reload_strategies.assert_awaited_once()


class TestHasRealAccountWiring:
    def test_live_strategy_defaults_are_safe_and_list_backed(self):
        from src.live.executor import LiveStrategy
        fields = {field.name: field for field in dataclasses.fields(LiveStrategy)}
        assert fields["follower_accounts"].default_factory is list
        assert fields["has_real_prop_account"].default is False

    @pytest.mark.parametrize(
        ("prop_account", "followers", "expected"),
        [(False, [], False), (True, [], True), (False, ["APEX1"], True), (True, ["APEX1"], True)],
    )
    def test_union_discriminant_is_the_production_helper(self, prop_account, followers, expected):
        assert _derive_has_real_account(prop_account, followers) is expected

    def test_executor_wires_the_union_helper_for_real_account_classification(self):
        import inspect
        source = inspect.getsource(sys.modules[StrategyExecutor.__module__])
        # One occurrence defines the helper; a second must consume it with both signals.
        assert source.count("_derive_has_real_account(") >= 2
        assert "strategy.has_real_prop_account, strategy.follower_accounts" in source

    def test_real_account_sql_flag_is_loaded_with_nonterminal_status_parity(self):
        import inspect
        source = inspect.getsource(sys.modules[StrategyExecutor.__module__])
        assert "has_real_prop_account=bool(row.has_real_prop_account)" in source
        assert "pfa_real.status IN" in source
        for status in ("'eval'", "'eval_passed'", "'pa_pending'", "'pa_active'", "'funded'", "'payout_received'"):
            assert source.count(status) >= 3


class TestUnloadedPersistentTelemetryTransport:
    def _settings(self, token="TOKEN", chat_id="CHAT"):
        return SimpleNamespace(telegram_bot_token=token, telegram_chat_id=chat_id)

    def test_post_success_uses_mocked_requests_and_records_delivery(self):
        response = SimpleNamespace(status_code=200, text="ok")
        with patch("requests.post", return_value=response) as post, patch(
            "src.live.risk.record_fire"
        ) as record_fire, patch("src.config.get_settings", return_value=self._settings()):
            from src.live.risk import _post_unloaded_persistent_telegram
            _post_unloaded_persistent_telegram(278, 900.0)
        post.assert_called_once()
        assert "TOKEN" in post.call_args.args[0]
        assert post.call_args.kwargs["json"]["chat_id"] == "CHAT"
        assert "real_balance_telemetry_missing_persistent" in post.call_args.kwargs["json"]["text"]
        assert post.call_args.kwargs["timeout"] == 10
        assert record_fire.call_args.kwargs["delivered"] is True

    def test_post_non_200_records_undelivered_without_network(self, caplog):
        caplog.set_level(logging.ERROR)
        with patch("requests.post", return_value=SimpleNamespace(status_code=500, text="down")) as post, patch(
            "src.live.risk.record_fire"
        ) as record_fire, patch("src.config.get_settings", return_value=self._settings()):
            from src.live.risk import _post_unloaded_persistent_telegram
            _post_unloaded_persistent_telegram(278, 900.0)
        post.assert_called_once()
        assert "telegram_send_non_200" in caplog.text
        assert record_fire.call_args.kwargs["delivered"] is False

    def test_unconfigured_transport_drops_and_records_without_post(self):
        with patch("requests.post") as post, patch("src.live.risk.record_fire") as record_fire, patch(
            "src.config.get_settings", return_value=self._settings("", "")
        ):
            from src.live.risk import _post_unloaded_persistent_telegram
            _post_unloaded_persistent_telegram(278, 900.0)
        post.assert_not_called()
        assert record_fire.call_args.kwargs["delivered"] is False

    def test_post_exception_is_contained_and_audited(self, caplog):
        caplog.set_level(logging.ERROR)
        with patch("requests.post", side_effect=RuntimeError("network disabled")) as post, patch(
            "src.live.risk.record_fire"
        ) as record_fire, patch("src.config.get_settings", return_value=self._settings()):
            from src.live.risk import _post_unloaded_persistent_telegram
            _post_unloaded_persistent_telegram(278, 900.0)
        post.assert_called_once()
        assert "telegram_send_exception" in caplog.text
        assert record_fire.call_args.kwargs["delivered"] is False


class TestAccountRiskObservationThrottling:
    @pytest.mark.parametrize(
        ("message", "stale_kwargs", "expected_data"),
        [
            (
                "real_balance_stale_real_account_trusting_real_dd",
                {"has_real_account": True, "total_pnl": 0.0},
                "real_dd=-1000.00 effective_total=0.00",
            ),
            (
                "real_balance_stale_using_strict_fallback",
                {"has_real_account": False, "total_pnl": -1_500.0},
                "real_dd=-1000.00 effective_total=-1500.00",
            ),
        ],
    )
    def test_stale_balance_observations_throttle_and_rearm_after_fresh_recovery(
        self, monkeypatch, caplog, message, stale_kwargs, expected_data
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.WARNING)
        rm = RiskManager()
        balance_kwargs = dict(
            current_balance=49_000.0, high_water_mark=50_000.0,
            max_drawdown=2_000.0, **stale_kwargs,
        )

        for _ in range(3):
            assert _call(rm, real_balance_stale=True, **balance_kwargs) == (True, "")
        assert caplog.text.count(message) == 1
        assert expected_data in caplog.text

        clock["now"] += 299.0
        assert _call(rm, real_balance_stale=True, **balance_kwargs) == (True, "")
        assert caplog.text.count(message) == 1

        clock["now"] += 1.0
        assert _call(rm, real_balance_stale=True, **balance_kwargs) == (True, "")
        assert caplog.text.count(message) == 2

        # A brief fresh tick cannot clear the prior emission timestamp.
        assert _call(rm, real_balance_stale=False, **balance_kwargs) == (True, "")
        assert _call(rm, real_balance_stale=True, **balance_kwargs) == (True, "")
        assert caplog.text.count(message) == 2

        # Continuously healthy telemetry for a full throttle window re-arms a
        # later stale episode.
        assert _call(rm, real_balance_stale=False, **balance_kwargs) == (True, "")
        clock["now"] += 300.0
        assert _call(rm, real_balance_stale=False, **balance_kwargs) == (True, "")
        assert _call(rm, real_balance_stale=True, **balance_kwargs) == (True, "")
        assert caplog.text.count(message) == 3

    def test_real_max_drawdown_observation_throttles_and_rearms_after_recovery(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        breached = dict(
            current_balance=47_000.0, high_water_mark=50_000.0,
            max_drawdown=2_000.0, has_real_account=True,
        )

        for _ in range(3):
            assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_real") == 1

        clock["now"] += 300.0
        assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_real") == 2

        # A one-tick recovery cannot reset the drawdown diagnostic throttle.
        recovered = dict(
            current_balance=49_000.0, high_water_mark=50_000.0,
            max_drawdown=2_000.0, has_real_account=True,
        )
        assert _call(rm, **recovered) == (True, "")
        assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_real") == 2

        assert _call(rm, **recovered) == (True, "")
        clock["now"] += 300.0
        assert _call(rm, **recovered) == (True, "")
        assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_real") == 3

    def test_in_memory_max_drawdown_observation_throttles_per_condition(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        breached = dict(
            total_pnl=-2_001.0, max_drawdown=2_000.0,
            current_balance=None, high_water_mark=None,
        )

        for _ in range(3):
            assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed:") == 1

        clock["now"] += 300.0
        assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed:") == 2

    def test_near_floor_observation_throttles_and_rearms_after_recovery(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        breached = dict(
            max_drawdown=None, current_balance=47_600.0, high_water_mark=50_000.0,
            account_size=50_000.0, firm="apex", contract_worst_case_loss=500.0,
        )

        with patch.dict(sys.modules, {"src.core.firm_configs": _firm_config(2_500.0)}):
            for _ in range(3):
                assert _call(rm, **breached) == (True, "")
            assert caplog.text.count("real_account_near_drawdown_floor_observed") == 1

            clock["now"] += 300.0
            assert _call(rm, **breached) == (True, "")
            assert caplog.text.count("real_account_near_drawdown_floor_observed") == 2

            recovered = dict(
                max_drawdown=None, current_balance=49_000.0,
                high_water_mark=50_000.0, account_size=50_000.0, firm="apex",
                contract_worst_case_loss=500.0,
            )
            assert _call(rm, **recovered) == (True, "")
            assert _call(rm, **breached) == (True, "")
            assert caplog.text.count("real_account_near_drawdown_floor_observed") == 2

            assert _call(rm, **recovered) == (True, "")
            clock["now"] += 300.0
            assert _call(rm, **recovered) == (True, "")
            assert _call(rm, **breached) == (True, "")
        assert caplog.text.count("real_account_near_drawdown_floor_observed") == 3

    @pytest.mark.parametrize(
        ("has_real_account", "backtest_faithful", "expects_effective_total_observation"),
        [(False, False, True), (True, True, False)],
        ids=["loaded_bench", "backtest_faithful_real_seat"],
    )
    def test_loaded_carried_loss_observes_effective_total_and_rearms(
        self,
        monkeypatch,
        caplog,
        has_real_account,
        backtest_faithful,
        expects_effective_total_observation,
    ):
        """Only loaded bench seats emit carried-loss max-drawdown diagnostics."""
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        rm._backtest_faithful = backtest_faithful
        carried_loss = dict(
            total_pnl=-1_500.0, historical_pnl=-501.0,
            current_balance=49_000.0, high_water_mark=50_000.0,
            max_drawdown=2_000.0, has_real_account=has_real_account,
        )

        for _ in range(3):
            assert _call(rm, **carried_loss) == (True, "")
        expected_count = int(expects_effective_total_observation)
        assert caplog.text.count("max_drawdown_hit_observed_effective_total") == expected_count
        if expects_effective_total_observation:
            assert "effective_total=-2001.0 real_dd=-1000.00" in caplog.text

        clock["now"] += 299.0
        assert _call(rm, **carried_loss) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_effective_total") == expected_count

        assert _call(rm, **{**carried_loss, "historical_pnl": -499.0}) == (True, "")
        assert _call(rm, **carried_loss) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_effective_total") == expected_count

        assert _call(rm, **{**carried_loss, "historical_pnl": -499.0}) == (True, "")
        clock["now"] += 300.0
        assert _call(rm, **{**carried_loss, "historical_pnl": -499.0}) == (True, "")
        assert _call(rm, **carried_loss) == (True, "")
        assert caplog.text.count("max_drawdown_hit_observed_effective_total") == (
            expected_count * 2
        )

    def test_loaded_real_drawdown_does_not_duplicate_effective_total_observation(
        self, caplog
    ):
        caplog.set_level(logging.ERROR)
        rm = RiskManager()
        assert _call(
            rm, total_pnl=-1_500.0, historical_pnl=-501.0,
            current_balance=47_000.0, high_water_mark=50_000.0,
            max_drawdown=2_000.0, has_real_account=False,
        ) == (True, "")
        assert "max_drawdown_hit_observed_real" in caplog.text
        assert "max_drawdown_hit_observed_effective_total" not in caplog.text

    def test_near_floor_config_error_throttles_and_rearms_after_lookup_recovery(
        self, monkeypatch, caplog
    ):
        clock = {"now": 1_000.0}
        monkeypatch.setattr("src.live.risk.time.time", lambda: clock["now"])
        caplog.set_level(logging.WARNING)
        rm = RiskManager()
        failing = {"value": True}
        module = ModuleType("src.core.firm_configs")

        def get_firm_config(_firm, _size):
            if failing["value"]:
                raise RuntimeError("firm configuration unavailable")
            return SimpleNamespace(trailing_drawdown=2_500.0, lock_drawdown_after=0.0)

        module.get_firm_config = get_firm_config
        lookup = dict(
            current_balance=49_000.0, high_water_mark=50_000.0,
            account_size=50_000.0, firm="apex", max_drawdown=None,
        )
        with patch.dict(sys.modules, {"src.core.firm_configs": module}):
            for _ in range(3):
                assert _call(rm, **lookup) == (True, "")
            assert caplog.text.count("real_balance_gate_error") == 1

            clock["now"] += 300.0
            assert _call(rm, **lookup) == (True, "")
            assert caplog.text.count("real_balance_gate_error") == 2

            failing["value"] = False
            assert _call(rm, **lookup) == (True, "")
            failing["value"] = True
            assert _call(rm, **lookup) == (True, "")
            assert caplog.text.count("real_balance_gate_error") == 2

            failing["value"] = False
            assert _call(rm, **lookup) == (True, "")
            clock["now"] += 300.0
            assert _call(rm, **lookup) == (True, "")
            failing["value"] = True
            assert _call(rm, **lookup) == (True, "")
        assert caplog.text.count("real_balance_gate_error") == 3
