"""#1999: an Apex intraday trail includes unrealized equity peaks."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor, _is_apex_intraday_eval
from src.live.risk import RiskManager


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


def test_incident_equity_peak_blocks_next_source_entry():
    executor = _executor()
    now = datetime.utcnow()
    # Cash HWM was $50k; this broker equity peak lifted the firm floor to
    # $49,985.84. The latest equity breached it before the next copied order.
    executor._read_intraday_apex_equity = lambda *args: (49735.84, 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert state is None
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
    assert state is None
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
def test_missing_or_stale_equity_blocks_entry(snapshot):
    executor = _executor()
    executor._read_intraday_apex_equity = lambda *args: snapshot
    state, reason = executor._intraday_apex_entry_state(_strategy(), datetime.utcnow())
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


def test_deferred_dispatch_rechecks_intraday_floor_before_broker_order():
    executor = _executor()
    strategy = _strategy()
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    calls = []
    executor._intraday_apex_entry_state = lambda *_args: (
        calls.append("floor_checked") or (None, "intraday_apex_floor_breached")
    )
    asyncio.run(executor._send_order_now(strategy, {"action": "SELL"}, mode="next_bar_open"))
    assert calls == ["floor_checked"]


def test_deferred_dispatch_blocks_inside_worst_case_loss_buffer():
    executor = _executor()
    strategy = _strategy()
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    strategy.parameters = {"sl_ticks": 5}
    strategy.tick_size = 0.005
    strategy.point_value = 5000
    strategy.contract_size = 2
    executor.risk = RiskManager.__new__(RiskManager)
    executor.risk._last_firm_floor_log = {}
    # $50,250 equity is ABOVE the $49,985.84 floor, but just $264.16
    # away: less than 2x the $250 worst-case loss for this entry.
    executor._intraday_apex_entry_state = lambda *_args: ((50250.0, 51985.84), None)
    asyncio.run(executor._send_order_now(strategy, {"action": "SELL"}, mode="next_bar_open"))
    assert strategy.id in executor.risk._last_firm_floor_log


def test_open_source_is_flattened_when_follower_equity_crosses_floor():
    executor = _executor()
    strategy = _strategy()
    strategy.current_position = -2
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    strategy.live_instrument_id = "SI DEC26"
    strategy.instrument_id = "SI"
    strategy._last_entry_bar_time = datetime.utcnow()
    executor.strategies = [strategy]
    executor._flatten_pending = set()
    executor.broker = "crosstrade"
    executor._intraday_apex_entry_state = lambda *_args: (
        None, "intraday_apex_floor_breached"
    )
    executor._flatten_with_verify = AsyncMock(return_value=True)
    executor.md_feed = SimpleNamespace(get_bars=Mock(return_value=SimpleNamespace(empty=True)))
    executor._close_position = Mock(return_value=True)

    asyncio.run(executor._flatten_intraday_apex_breaches())

    executor._flatten_with_verify.assert_awaited_once_with(strategy, "SI DEC26")
    executor._close_position.assert_called_once()
    assert strategy._last_entry_bar_time is None
    assert executor._flatten_pending == set()


def test_missing_equity_does_not_force_flatten_open_source():
    executor = _executor()
    strategy = _strategy()
    strategy.current_position = -2
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = "apex"
    strategy.real_account_status = "eval"
    strategy.real_apex_trail_type = "intraday"
    executor.strategies = [strategy]
    executor._flatten_pending = set()
    executor._intraday_apex_entry_state = lambda *_args: (
        None, "intraday_apex_equity_unavailable"
    )
    executor._flatten_with_verify = AsyncMock()

    asyncio.run(executor._flatten_intraday_apex_breaches())

    executor._flatten_with_verify.assert_not_awaited()


def test_apex_intraday_pa_above_locked_floor_is_not_flattened():
    executor = _executor()
    strategy = _strategy()
    strategy.current_position = -2
    strategy.has_real_prop_account = True
    strategy.follower_accounts = [ACCOUNT]
    strategy.real_firm = "apex"
    strategy.real_account_status = "pa_active"
    strategy.real_apex_trail_type = "intraday"
    executor.strategies = [strategy]
    executor._flatten_pending = set()
    executor._intraday_apex_entry_state = Mock(side_effect=AssertionError("eval floor used for PA"))
    executor._flatten_with_verify = AsyncMock()

    asyncio.run(executor._flatten_intraday_apex_breaches())

    executor._intraday_apex_entry_state.assert_not_called()
    executor._flatten_with_verify.assert_not_awaited()
