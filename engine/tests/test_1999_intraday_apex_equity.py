"""#1999: an Apex intraday trail includes unrealized equity peaks."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pandas as pd
import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor, _is_apex_intraday_eval

ACCOUNT = "APEX2573690000065"
CREATED = datetime(2026, 9, 17, 13, 8, 48)


def _strategy():
    return SimpleNamespace(
        id=1303,
        real_account_name=ACCOUNT,
        real_account_created_at=CREATED,
        real_account_size=50000,
        real_hwm=50000,
    )


def _executor():
    return StrategyExecutor.__new__(StrategyExecutor)


def test_eval_product_match_normalizes_firm_status_and_trail_type():
    strategy = _strategy()
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = " Apex "
    strategy.real_account_status = " EVAL "
    strategy.real_apex_trail_type = " Intraday "
    assert _is_apex_intraday_eval(strategy)


def test_incident_equity_peak_is_reported_as_diagnostic():
    executor = _executor()
    now = datetime.utcnow()
    # Cash HWM was $50k; this broker equity peak lifted the firm floor to
    # $49,985.84. The latest equity breached it before the next copied order.
    executor._read_intraday_apex_equity = lambda *args: (49735.84, 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert state == (49735.84, 51985.84)
    assert reason == "intraday_apex_floor_breached"


def test_healthy_equity_uses_observed_peak_over_cash_hwm():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (51385.84, 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert reason is None
    assert state == (51385.84, 51985.84)


def test_current_equity_new_high_immediately_ratchets_floor():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (52500.0, 52000.0, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert reason is None
    assert state == (52500.0, 52500.0)


@pytest.mark.parametrize("stored_hwm", [None, 0])
def test_uninitialized_stored_hwm_uses_account_size(stored_hwm):
    executor = _executor()
    now = datetime.utcnow()
    strategy = _strategy()
    strategy.real_hwm = stored_hwm
    executor._read_intraday_apex_equity = lambda *args: (49735.84, 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(strategy, now)
    assert state == (49735.84, 51985.84)
    assert reason == "intraday_apex_floor_breached"


def test_150k_eval_peak_above_10k_remains_measurable():
    executor = _executor()
    now = datetime.utcnow()
    strategy = _strategy()
    strategy.real_account_size = 150000
    strategy.real_hwm = 150000
    executor._read_intraday_apex_equity = lambda *args: (161000.0, 161000.0, now)
    state, reason = executor._intraday_apex_entry_state(strategy, now)
    assert reason is None
    assert state == (161000.0, 161000.0)


def test_50k_eval_peak_beyond_target_scaled_bound_is_rejected():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (50000.0, 57000.0, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert state is None
    assert reason == "intraday_apex_equity_implausible"


def test_150k_eval_downward_outlier_cannot_trigger_flatten():
    executor = _executor()
    now = datetime.utcnow()
    strategy = _strategy()
    strategy.real_account_size = 150000
    strategy.real_hwm = 150000
    executor._read_intraday_apex_equity = lambda *args: (139000.0, 150000.0, now)
    state, reason = executor._intraday_apex_entry_state(strategy, now)
    assert state is None
    assert reason == "intraday_apex_equity_implausible"


@pytest.mark.parametrize("snapshot", [None, (49735.84, 51985.84, datetime(2026, 9, 22))])
def test_missing_or_stale_equity_returns_distinct_diagnostic(snapshot):
    executor = _executor()
    executor._read_intraday_apex_equity = lambda *args: snapshot
    state, reason = executor._intraday_apex_entry_state(_strategy(), datetime.utcnow())
    assert state is None
    assert reason == "intraday_apex_equity_unavailable"


def test_intraday_telemetry_uses_configured_snapshot_freshness():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (
        50000.0, 50000.0, now - timedelta(seconds=60)
    )

    with patch(
        "src.config.get_settings",
        return_value=SimpleNamespace(ralph_firm_floor_snapshot_max_age_seconds=30.0),
    ):
        state, reason = executor._intraday_apex_entry_state(_strategy(), now)

    assert state is None
    assert reason == "intraday_apex_equity_unavailable"


def test_nonfinite_equity_cannot_pass_entry_floor():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (float("nan"), 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert state is None
    assert reason == "intraday_apex_floor_unavailable"


def test_implausible_peak_blocks_entry_without_market_flatten():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (50000.0, 65000.0, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert state is None
    assert reason == "intraday_apex_equity_implausible"


def test_bad_snapshot_timestamp_blocks_only_this_entry():
    executor = _executor()
    executor._read_intraday_apex_equity = lambda *args: (50000.0, 52000.0, "bad")
    state, reason = executor._intraday_apex_entry_state(_strategy(), datetime.utcnow())
    assert state is None
    assert reason == "intraday_apex_equity_unavailable"


def test_intraday_snapshot_read_requires_lifetime_peak_and_current_equity():
    executor = _executor()
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        net_liquidation=49735.84,
        peak_equity=51985.84,
        observed_at=now,
        received_at=now,
    )
    observed = {}

    class DB:
        def execute(self, query, params):
            observed["sql"] = getattr(query, "_sql", str(query))
            observed["params"] = params
            return SimpleNamespace(fetchone=lambda: row)

    class Context:
        def __enter__(self):
            return DB()

        def __exit__(self, *_):
            return False

    with patch("src.live.executor.get_db", return_value=Context()):
        result = executor._read_intraday_apex_equity(ACCOUNT, CREATED)
    assert result == (49735.84, 51985.84, now)
    assert "nt_account_snapshots_all" in observed["sql"]
    assert "MAX(history.net_liquidation)" in observed["sql"]
    assert observed["params"] == {"acct": ACCOUNT, "since": CREATED}


def test_intraday_equity_read_observes_new_snapshot_without_healthy_cache():
    executor = _executor()
    now = datetime.now(timezone.utc)
    rows = iter([
        SimpleNamespace(net_liquidation=50385.84, peak_equity=51985.84,
                        observed_at=now, received_at=now),
        SimpleNamespace(net_liquidation=49735.84, peak_equity=51985.84,
                        observed_at=now, received_at=now),
    ])

    class DB:
        def execute(self, *_args, **_kwargs):
            return SimpleNamespace(fetchone=lambda: next(rows))

    class Context:
        def __enter__(self):
            return DB()

        def __exit__(self, *_):
            return False

    with patch("src.live.executor.get_db", return_value=Context()):
        assert executor._read_intraday_apex_equity(ACCOUNT, CREATED)[0] == 50385.84
        assert executor._read_intraday_apex_equity(ACCOUNT, CREATED)[0] == 49735.84


def test_intraday_snapshot_read_fails_closed_without_peak():
    executor = _executor()
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        net_liquidation=49735.84,
        peak_equity=None,
        observed_at=now,
        received_at=now,
    )

    class DB:
        def execute(self, *_args, **_kwargs):
            return SimpleNamespace(fetchone=lambda: row)

    class Context:
        def __enter__(self):
            return DB()

        def __exit__(self, *_):
            return False

    with patch("src.live.executor.get_db", return_value=Context()):
        assert executor._read_intraday_apex_equity(ACCOUNT, CREATED) is None


def test_intraday_snapshot_read_rejects_nonfinite_broker_values():
    executor = _executor()
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        net_liquidation=float("nan"), peak_equity=51985.84,
        observed_at=now, received_at=now,
    )

    class DB:
        def execute(self, *_args, **_kwargs):
            return SimpleNamespace(fetchone=lambda: row)

    class Context:
        def __enter__(self):
            return DB()

        def __exit__(self, *_):
            return False

    with patch("src.live.executor.get_db", return_value=Context()):
        assert executor._read_intraday_apex_equity(ACCOUNT, CREATED) is None


def _dispatch_fixture():
    executor = _executor()
    strategy = _strategy()
    strategy.id = 1315
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    strategy.parameters = {"tp_ticks": 20, "sl_ticks": 106}
    strategy.tick_size = 0.001
    strategy.point_value = 10000
    strategy.contract_size = 1
    strategy.live_quantity = 1
    strategy.live_instrument_id = "NG DEC26"
    strategy.instrument_id = "NG"
    strategy.entries_today = 0
    strategy.authorization_revision = 0
    strategy.last_signal_time = None
    strategy.last_trade_date = None
    executor.broker = "tradovate"
    executor._pending_orders = []
    executor._in_cme_maintenance_halt = Mock(return_value=False)
    executor._check_firm_news_lockout = Mock(return_value=None)
    executor._entry_authorization_required = Mock(return_value=False)
    executor.md_feed = SimpleNamespace(get_bars=Mock(return_value=SimpleNamespace(empty=True)))
    # #2151: these tests cover DLL/Apex dispatch rules, not IBKR mark freshness
    # (covered by test_2151_dll_mark_staleness.py); keep them wall-clock independent.
    executor._dll_mark_stale_blocks_entry = Mock(return_value=False)
    executor._save_strategy_state = Mock()
    executor._record_order = Mock(return_value=1)
    executor._notify_trade = AsyncMock()
    broker_send = AsyncMock(return_value=SimpleNamespace(status="Sent", order_id=42))
    executor._execute_tradovate = broker_send
    return executor, strategy, broker_send


@pytest.mark.parametrize("mode", ["signal_close", "next_bar_open"])
def test_1315_dispatch_preserves_bracket_through_former_apex_buffer(mode):
    """#2022: telemetry cannot veto a $1,060 NG bracket near the $48k floor."""
    executor, strategy, broker_send = _dispatch_fixture()
    received_at = datetime.utcnow()
    # Apex $50k evaluation: observed peak/current equity yields a $48k floor.
    # The former dispatch-only cushion was 2 × (106 × .001 × $10,000) = $2,120,
    # which would have vetoed this configured one-contract bracket.
    equity_read = Mock(return_value=(50000.0, 50000.0, received_at))
    executor._read_intraday_apex_equity = equity_read

    with patch("src.live.executor.grain_can_enter", return_value=True):
        asyncio.run(
            executor._send_order_now(
                strategy,
                {"action": "Sell", "reason": "configured_signal"},
                mode=mode,
            )
        )

    equity_read.assert_called_once_with(ACCOUNT, CREATED)
    broker_send.assert_awaited_once_with(strategy, "Sell", 1, 20, 106)
    assert executor._pending_orders[0]["quantity"] == 1
    assert executor._pending_orders[0]["broker"] == "tradovate"


@pytest.mark.parametrize("mode", ["signal_close", "next_bar_open"])
def test_1315_dispatch_rechecks_configured_daily_loss_at_broker_boundary(mode, caplog):
    executor, strategy, broker_send = _dispatch_fixture()
    strategy.daily_loss_limit = 500.0
    strategy.daily_pnl = -490.0
    strategy.unrealized_pnl = -10.0
    executor._read_intraday_apex_equity = Mock(
        return_value=(50000.0, 50000.0, datetime.utcnow())
    )

    with patch("src.live.executor.grain_can_enter", return_value=True):
        asyncio.run(
            executor._send_order_now(
                strategy, {"action": "Sell", "reason": "configured_signal"}, mode=mode
            )
        )

    broker_send.assert_not_awaited()
    assert executor._pending_orders == []
    assert "daily_loss_limit_hit" in caplog.text
    assert f"source=dispatch:{mode}" in caplog.text


def test_pending_1315_signal_cannot_dispatch_after_daily_loss_crosses(caplog):
    executor, strategy, broker_send = _dispatch_fixture()
    strategy.daily_loss_limit = 500.0
    strategy.daily_pnl = -499.0
    strategy.unrealized_pnl = 0.0
    bar_close = pd.Timestamp("2026-09-24 14:00:00")
    executor._pending_next_bar_entries = {
        strategy.id: {
            "strategy": strategy,
            "signal": {"action": "Sell", "reason": "configured_signal"},
            "bar_close_ts": bar_close,
            "timeout_at_monotonic": float("inf"),
            "timeout_seconds": 90.0,
        }
    }
    executor._eval_pending_sim_accounts = set()
    executor.md_feed.get_bars.return_value = pd.DataFrame(
        {"close": [3.0]}, index=[bar_close + pd.Timedelta(minutes=1)]
    )
    # The pending signal was admitted at -499; its configured DLL is crossed
    # while waiting for the next bar.
    strategy.daily_pnl = -500.0
    with patch("src.live.executor.grain_can_enter", return_value=True):
        asyncio.run(executor._process_pending_next_bar_entries())

    broker_send.assert_not_awaited()
    assert executor._pending_next_bar_entries == {}
    assert "daily_loss_limit_hit" in caplog.text


@pytest.mark.parametrize(
    "snapshot",
    [None, (50000.0, 50000.0, datetime(2000, 1, 1))],
    ids=["missing", "stale"],
)
def test_missing_or_stale_telemetry_logs_diagnostic_but_dispatches(snapshot, caplog):
    executor, strategy, broker_send = _dispatch_fixture()
    executor._read_intraday_apex_equity = Mock(return_value=snapshot)

    with patch("src.live.executor.grain_can_enter", return_value=True):
        asyncio.run(
            executor._send_order_now(
                strategy,
                {"action": "Sell", "reason": "configured_signal"},
            )
        )

    assert "intraday_apex_telemetry_diagnostic" in caplog.text
    assert "intraday_apex_equity_unavailable" in caplog.text
    assert "configured execution continues" in caplog.text
    broker_send.assert_awaited_once_with(strategy, "Sell", 1, 20, 106)


def test_measured_floor_breach_is_visible_without_flatten_or_disable(caplog):
    executor = _executor()
    strategy = _strategy()
    strategy.id = 1315
    executor.risk = SimpleNamespace(_disabled_strategies=set())
    executor._execute_tradovate = AsyncMock()
    executor._read_intraday_apex_equity = Mock(
        return_value=(47999.0, 50000.0, datetime.utcnow())
    )

    executor._report_intraday_apex_telemetry(strategy, datetime.utcnow(), source="signal")

    assert "intraday_apex_floor_breached" in caplog.text
    assert "equity=47999.00" in caplog.text
    assert "peak=50000.00" in caplog.text
    assert "floor=48000.00" in caplog.text
    assert "measured telemetry diagnostic only" in caplog.text
    executor._execute_tradovate.assert_not_awaited()
    assert strategy.id not in executor.risk._disabled_strategies


def test_missing_or_stale_telemetry_is_a_visible_diagnostic_not_a_veto(caplog):
    executor = _executor()
    strategy = _strategy()
    strategy.id = 1315
    executor._intraday_apex_entry_state = Mock(
        return_value=(None, "intraday_apex_equity_unavailable")
    )

    executor._report_intraday_apex_telemetry(
        strategy, datetime.utcnow(), source="signal"
    )

    executor._intraday_apex_entry_state.assert_called_once()
    assert "intraday_apex_telemetry_diagnostic" in caplog.text
    assert "configured execution continues" in caplog.text
