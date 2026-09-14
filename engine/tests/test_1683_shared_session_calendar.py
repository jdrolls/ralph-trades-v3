"""Regression coverage for the shared versioned simulation session contract."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src.core.apex import (
    APEX_V4_ACCOUNTS,
    run_eval_sim_batch,
)
from src.core import apex
from src.core.firm_configs import TRADEIFY_SELECT_ACCOUNTS, firm_simulation_contract
from src.backtest.vectorized import apex_session_dates, get_session_close_time
from src.utils.trading_calendar import (
    APEX_EARLY_CLOSES_VERSION,
    APEX_ENTRY_WINDOW_VERSION,
    DEFAULT_TRADING_SESSION_CALENDAR_ID,
    TRADING_SESSION_CALENDARS,
    TRADING_SESSION_CALENDAR_VERSION,
    TradingSessionCalendar,
    get_trading_session_calendar,
    is_trading_day,
    trading_session_contract,
    apex_entry_window_contract,
    trading_session_date,
    trading_session_dates,
    trading_session_ordinals,
)


def test_session_ids_are_shared_with_vectorized_backtest_and_dst_aware():
    timestamps = pd.to_datetime([
        "2026-03-08T21:59:00Z",  # 17:59 EDT, before the reopen
        "2026-03-08T22:00:00Z",  # 18:00 EDT, next session
        "2026-11-01T21:59:00Z",  # 17:59 EST, before the reopen
        "2026-11-01T23:00:00Z",  # 18:00 EST, next session
    ], utc=True)

    shared = trading_session_dates(timestamps)

    pd.testing.assert_index_equal(shared, apex_session_dates(timestamps))
    assert [value.date() for value in shared] == [
        date(2026, 3, 8), date(2026, 3, 9),
        date(2026, 11, 1), date(2026, 11, 2),
    ]


def test_session_ids_cover_utc_midnight_and_year_rollover_without_date_drift():
    timestamps = pd.to_datetime([
        "2025-12-31T23:30:00Z",  # 18:30 ET: 2026 session
        "2026-01-01T00:30:00Z",  # 19:30 ET: same 2026 session
        "2026-01-01T23:30:00Z",  # 18:30 ET: next 2026 session
    ], utc=True)

    assert trading_session_ordinals(timestamps).tolist() == [
        date(2026, 1, 1).toordinal(),
        date(2026, 1, 1).toordinal(),
        date(2026, 1, 2).toordinal(),
    ]


def test_eod_simulation_keeps_daily_loss_state_across_utc_midnight():
    timestamps = pd.to_datetime([
        "2026-01-05T23:30:00Z",  # 18:30 ET, session ending Jan 6
        "2026-01-06T00:30:00Z",  # 19:30 ET, still session ending Jan 6
        "2026-01-07T00:30:00Z",  # 19:30 ET, session ending Jan 7
    ], utc=True)
    dates = trading_session_ordinals(timestamps)

    successes, _, total_profits = run_eval_sim_batch(
        np.array([-1000.0, -1000.0, 2000.0]),
        dates,
        np.zeros(3, dtype=np.float64),
        np.array([0], dtype=np.int64),
        50000.0,
        1000.0,
        2000.0,
        1,
        1000.0,
        np.zeros(3, dtype=np.float64),
        30,
    )

    # The second loss is blocked by the same-session DLL. The next session can
    # trade again and reaches the target with +$1,000 net.
    assert successes.tolist() == [1.0]
    assert total_profits.tolist() == [1000.0]


def test_eval_wrapper_passes_shared_session_ids_to_equity_path_kernel(monkeypatch):
    timestamps = pd.to_datetime([
        "2026-01-05T23:30:00Z", "2026-01-06T00:30:00Z",
        "2026-01-06T23:30:00Z", "2026-01-07T00:30:00Z",
        "2026-01-07T23:30:00Z", "2026-01-08T00:30:00Z",
        "2026-01-08T23:30:00Z", "2026-01-09T00:30:00Z",
        "2026-01-09T23:30:00Z", "2026-01-10T00:30:00Z",
        "2026-01-10T23:30:00Z", "2026-01-11T00:30:00Z",
    ], utc=True)
    trades = pd.DataFrame({
        "CloseTime": timestamps,
        "Profit": np.ones(len(timestamps), dtype=float),
        "MAE": np.zeros(len(timestamps), dtype=float),
        "EquityPath": [np.array([0.0, 1.0], dtype=np.float64)] * len(timestamps),
        "EquityPathVersion": np.ones(len(timestamps), dtype=np.int64),
        "EquityPathAmbiguous": np.zeros(len(timestamps), dtype=bool),
        "TransactionCost": np.zeros(len(timestamps), dtype=np.float64),
    })
    captured = {}

    def fake_path_eval_batch(
        profits, dates, mae, start_indices, start_balance, target_profit,
        trailing_dist, drawdown_type, daily_loss_limit, transaction_costs,
        path_values, path_offsets,
    ):
        captured["dates"] = dates.copy()
        count = len(start_indices)
        return np.zeros(count), np.zeros(count), np.zeros(count)

    monkeypatch.setattr(apex, "run_equity_path_eval_batch", fake_path_eval_batch)
    result = apex._run_eval_simulation(
        trades, "NQ.v.0", APEX_V4_ACCOUNTS[50000], lookback_days=90
    )

    assert result["equity_path_verified"] is True
    np.testing.assert_array_equal(captured["dates"], trading_session_ordinals(timestamps))
    assert captured["dates"][0] == captured["dates"][1]


def test_calendar_contract_is_explicit_and_unknown_ids_fail_closed():
    contract = trading_session_contract()
    assert contract["calendar_id"] == DEFAULT_TRADING_SESSION_CALENDAR_ID
    assert contract["version"] == TRADING_SESSION_CALENDAR_VERSION
    assert contract["session_id_semantics"] == "local_date_after_reopen"
    assert APEX_V4_ACCOUNTS[50000].session_calendar_id == DEFAULT_TRADING_SESSION_CALENDAR_ID

    with pytest.raises(ValueError, match="unsupported trading session calendar"):
        get_trading_session_calendar("utc-calendar")


def test_v5_result_contract_versions_session_and_rule_boundaries():
    result = apex.evaluate_strategy_v5(pd.DataFrame(), "NQ.v.0", account_size=50000)
    contract = result["simulation_contract"]

    assert contract["simulation_contract_version"] == "apex-simulation-v3-declared-equity-path"
    assert contract["session_calendar"]["version"] == TRADING_SESSION_CALENDAR_VERSION
    assert contract["entry_window"]["version"] == "apex-entry-window-v1"
    assert contract["evaluation_expiry"] == {
        "version": "apex-eval-expiry-v1",
        "days": 30,
        "counting": "calendar_days_inclusive",
    }
    assert contract["payout_qualifying_rule"]["identity"] == "trading_session_id"


def test_firm_score_contract_keeps_rule_dimensions_versioned_and_distinct():
    contract = firm_simulation_contract(TRADEIFY_SELECT_ACCOUNTS[50000])

    assert contract["simulation_contract_version"] == "firm-simulation-v3-declared-equity-path"
    assert contract["session_calendar"]["version"] == TRADING_SESSION_CALENDAR_VERSION
    assert contract["entry_window"]["version"] == APEX_ENTRY_WINDOW_VERSION
    assert contract["entry_window"]["early_closes_version"] == APEX_EARLY_CLOSES_VERSION
    assert contract["evaluation_expiry"]["version"] == "apex-eval-expiry-v1"
    assert contract["evaluation_expiry"]["days"] == 30
    assert contract["payout_qualifying_rule"]["version"] == "apex-pa-qualifying-day-v1"
    assert contract["payout_qualifying_rule"]["days"] == 5


def test_selected_calendar_is_forwarded_to_v5_market_edge(monkeypatch):
    calendar_id = "test-product-calendar"
    monkeypatch.setitem(
        TRADING_SESSION_CALENDARS,
        calendar_id,
        TradingSessionCalendar(calendar_id, "test-product-v1", "UTC", 18),
    )
    captured = {}

    def fake_market_edge(*args, **kwargs):
        captured["calendar_id"] = kwargs["session_calendar_id"]
        return {"sharpe": 0.0, "sortino": 0.0, "profit_factor": 0.0}

    monkeypatch.setattr(apex, "calculate_market_edge", fake_market_edge)
    result = apex.evaluate_strategy_v5(
        pd.DataFrame(), "NQ.v.0", account_size=50000,
        session_calendar_id=calendar_id,
    )

    assert captured["calendar_id"] == calendar_id
    assert result["simulation_contract"]["session_calendar"]["calendar_id"] == calendar_id


def test_full_cme_closure_remains_distinct_from_session_id_assignment():
    # Session identity is timestamp ownership; market availability is a
    # separate calendar-day concept. Christmas is closed, while its surrounding
    # weekdays still receive ordinary session IDs.
    assert is_trading_day(date(2026, 12, 25)) is False
    assert is_trading_day(date(2026, 12, 24)) is True
    assert trading_session_dates(["2026-12-24T22:00:00Z"])[0].date() == date(2026, 12, 24)


def test_early_close_is_entry_window_rule_not_a_session_boundary():
    assert get_session_close_time("2026-07-02") == (13, 0)
    entry_contract = apex_entry_window_contract()
    assert entry_contract["version"] == APEX_ENTRY_WINDOW_VERSION
    assert entry_contract["early_closes_version"] == APEX_EARLY_CLOSES_VERSION
    before_close = trading_session_date("2026-07-02T16:59:00Z")
    after_close = trading_session_date("2026-07-02T18:00:00Z")
    assert before_close == after_close == pd.Timestamp("2026-07-02")
