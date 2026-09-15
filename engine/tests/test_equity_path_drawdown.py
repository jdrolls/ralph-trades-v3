"""Numerical regressions for exact, chronological equity-path evaluation."""

import numpy as np
import pandas as pd
import pytest

from src.backtest.vectorized import run_backtest_equity_path_numba
from src.core import apex, firm_configs
from src.core.apex import ApexAccountConfig, run_equity_path_eval_batch, run_equity_path_pa_batch
from src.core.firm_configs import TRADEIFY_SELECT_ACCOUNTS, run_eval_sim_firm, run_pa_sim_firm


def run_path_simulation(
    profits,
    path_values,
    path_offsets,
    drawdown_type=0,
    daily_loss_limit=0.0,
    dates=None,
    declared_mae=None,
    transaction_costs=None,
):
    profit_array = np.asarray(profits, dtype=np.float64)
    if dates is None:
        dates = np.arange(738886, 738886 + len(profits), dtype=np.int64)
    else:
        dates = np.asarray(dates, dtype=np.int64)
        if len(dates) != len(profits):
            raise ValueError("dates must align with profits")
    if declared_mae is None:
        declared_mae = np.zeros(len(profits), dtype=np.float64)
    mae = np.asarray(declared_mae, dtype=np.float64)
    start_indices = np.array([0], dtype=np.int64)
    if transaction_costs is None:
        transaction_costs = np.zeros(len(profits), dtype=np.float64)
    costs = np.asarray(transaction_costs, dtype=np.float64)
    return run_equity_path_eval_batch(
        profit_array,
        dates,
        mae,
        start_indices,
        50000.0,
        3000.0,
        2000.0,
        drawdown_type,
        daily_loss_limit,
        costs,
        np.asarray(path_values, dtype=np.float64),
        np.asarray(path_offsets, dtype=np.int64),
    )


def test_exact_threshold_touch_fails_before_later_profit():
    successes, _, total_profits = run_path_simulation(
        [5000.0], [0.0, -2000.0, 5000.0], [0, 3], declared_mae=[2000.0]
    )

    assert successes[0] == 0.0
    assert total_profits[0] == -2000.0


def test_eod_winning_trade_fails_at_intra_trade_boundary():
    successes, _, total_profits = run_path_simulation(
        [3000.0], [0.0, -2500.0, 3000.0], [0, 3], drawdown_type=1,
        declared_mae=[2500.0],
    )

    assert successes[0] == 0.0
    assert total_profits[0] == -2500.0


def test_favorable_peak_before_reversal_is_more_adverse_than_reverse_order():
    safer = run_path_simulation(
        [1000.0], [0.0, -100.0, 5000.0, 1000.0], [0, 4], declared_mae=[100.0]
    )
    riskier = run_path_simulation(
        [1000.0], [0.0, 5000.0, -100.0, 1000.0], [0, 4], declared_mae=[100.0]
    )

    assert safer[0][0] == 0.0
    assert safer[2][0] == 1000.0
    assert riskier[0][0] == 0.0
    assert riskier[2][0] == -100.0


def test_daily_loss_liquidation_stops_before_later_path_or_trade_failure():
    successes, _, total_profits = run_path_simulation(
        [-1200.0, -6000.0], [0.0, -1000.0, -1200.0, 0.0, -6000.0], [0, 3, 5],
        drawdown_type=1,
        daily_loss_limit=1000.0,
        dates=[738886, 738886],
        declared_mae=[1000.0, 6000.0],
    )

    assert successes[0] == 0.0
    assert total_profits[0] == -1000.0


def test_daily_loss_pause_resets_for_an_actual_next_session():
    successes, _, total_profits = run_path_simulation(
        [-1200.0, 3000.0], [0.0, -1000.0, -1200.0, 0.0, 3000.0], [0, 3, 5],
        drawdown_type=1,
        daily_loss_limit=1000.0,
        dates=[738886, 738887],
        declared_mae=[1000.0, 0.0],
    )

    assert successes[0] == 0.0
    assert total_profits[0] == 2000.0


def test_malformed_offsets_and_terminal_profit_fail_closed():
    malformed_offsets = run_path_simulation([1000.0], [1000.0], [-1, 1])
    malformed_terminal = run_path_simulation([1000.0], [999.0], [0, 1])

    assert malformed_offsets[0][0] == 0.0
    assert malformed_offsets[1][0] == 0.0
    assert malformed_terminal[0][0] == 0.0
    assert malformed_terminal[1][0] == 0.0


def test_public_eval_and_pa_batches_reject_omitted_declared_mae_path():
    profits = np.array([3000.0], dtype=np.float64)
    dates = np.array([739000], dtype=np.int64)
    declared_mae = np.array([2500.0], dtype=np.float64)
    start_indices = np.array([0], dtype=np.int64)
    transaction_costs = np.array([0.0], dtype=np.float64)
    path_values = np.array([0.0, 3000.0], dtype=np.float64)
    path_offsets = np.array([0, 2], dtype=np.int64)

    eval_result = run_equity_path_eval_batch(
        profits, dates, declared_mae, start_indices, 50000.0, 3000.0, 2000.0,
        1, 0.0, transaction_costs, path_values, path_offsets,
    )
    pa_result = run_equity_path_pa_batch(
        profits, dates, declared_mae, start_indices, 50000.0, 2000.0, 48100.0,
        1.0, 0.5, 0.5, 2, 100.0, 1, 0.0, transaction_costs, path_values,
        path_offsets,
    )

    assert all(np.all(values == 0.0) for values in eval_result)
    assert all(np.all(values == 0.0) for values in pa_result)


def test_dataframe_routes_reject_omitted_declared_mae_path():
    trades = make_verified_trades([3000.0] * 10)
    trades.loc[0, "MAE"] = 2500.0
    account_config = ApexAccountConfig(
        account_size=50000, profit_target=3000.0, trailing_drawdown=2000.0,
        drawdown_type="eod", daily_loss_limit=0.0, eval_max_contracts=6,
        pa_max_contracts=4, pa_scaling_start_contracts=2, safety_net_buffer=100.0,
        consistency_threshold=0.5, payout_qualifying_days=5, payout_min_day_profit=150.0,
    )

    _, _, paths_verified = apex._equity_paths_for_simulation(trades)
    cost_backed_trades = make_verified_trades([3000.0] * 10)
    cost_backed_trades["TransactionCost"] = 100.0
    cost_backed_trades["EquityPath"] = [
        np.asarray([-100.0, profit], dtype=np.float64)
        for profit in cost_backed_trades["Profit"]
    ]
    _, _, cost_backed_paths_verified = apex._equity_paths_for_simulation(cost_backed_trades)

    assert paths_verified is False
    assert cost_backed_paths_verified is True
    assert apex._run_eval_simulation(trades, "NQ.v.0", account_config)["equity_path_verified"] is False
    assert apex._run_pa_simulation(trades, "NQ.v.0", account_config)["equity_path_verified"] is False


def test_missing_entry_cost_is_rejected_and_explicit_cost_path_is_accepted():
    missing_cost_result = run_path_simulation(
        [3000.0], [0.0, 3000.0], [0, 2], drawdown_type=1,
        declared_mae=[0.0], transaction_costs=[100.0],
    )
    explicit_cost_result = run_path_simulation(
        [3000.0], [-100.0, 3000.0], [0, 2], drawdown_type=1,
        declared_mae=[0.0], transaction_costs=[100.0],
    )

    assert all(np.all(values == 0.0) for values in missing_cost_result)
    assert explicit_cost_result[0][0] == 1.0
    assert explicit_cost_result[2][0] == 3000.0


def test_conservative_path_with_more_adverse_risk_than_declared_mae_is_accepted():
    successes, _, total_profits = run_path_simulation(
        [3000.0], [0.0, -2500.0, 3000.0], [0, 3], drawdown_type=1,
        declared_mae=[2000.0],
    )

    assert successes[0] == 0.0
    assert total_profits[0] == -2500.0


def test_scaled_fractional_trade_minimum_allows_float64_roundoff_only():
    required_minimum = -37.040198041900297
    rounded_minimum = -37.04019804190029

    assert apex._path_matches_declared_trade(
        np.asarray([-1.55, rounded_minimum, 125.0], dtype=np.float64),
        profit=125.0,
        mae=35.490198041900297,
        cost=1.55,
    )
    assert not apex._path_matches_declared_trade(
        np.asarray([-1.55, required_minimum + 1e-6, 125.0], dtype=np.float64),
        profit=125.0,
        mae=35.490198041900297,
        cost=1.55,
    )


def test_nonfinite_and_float64_overflowing_path_inputs_fail_closed():
    nonfinite_result = run_path_simulation(
        [3000.0], [0.0, np.inf], [0, 2], declared_mae=[0.0]
    )

    assert all(np.all(values == 0.0) for values in nonfinite_result)

    if np.finfo(np.longdouble).max > np.finfo(np.float64).max:
        oversized_value = np.finfo(np.longdouble).max
        overflowing_result = run_equity_path_eval_batch(
            np.array([oversized_value], dtype=np.longdouble),
            np.array([739000], dtype=np.int64),
            np.array([0.0], dtype=np.longdouble),
            np.array([0], dtype=np.int64),
            50000.0,
            3000.0,
            2000.0,
            1,
            0.0,
            np.array([0.0], dtype=np.longdouble),
            np.array([0.0, oversized_value], dtype=np.longdouble),
            np.array([0, 2], dtype=np.int64),
        )
        assert all(np.all(values == 0.0) for values in overflowing_result)


def test_accumulated_mae_keeps_prior_bar_excursion_and_data_end_path():
    opens = np.array([100.0, 100.0, 100.0, 100.0])
    highs = np.array([100.0, 101.0, 101.0, 100.0])
    lows = np.array([100.0, 90.0, 99.0, 100.0])
    closes = np.array([100.0, 100.0, 100.0, 100.0])
    entry_long = np.array([True, False, False, False])
    entry_short = np.zeros(4, dtype=np.bool_)
    session_close = np.zeros(4, dtype=np.bool_)
    volatility = np.zeros(4, dtype=np.float64)
    signal_indices = np.array([0], dtype=np.int64)
    eta_multiplier = np.ones(4, dtype=np.float64)
    arguments = (
        opens, highs, lows, closes, entry_long, entry_short, session_close,
        session_close, volatility, signal_indices, 100.0, 100.0, 1.0, 0.0,
        0.0, eta_multiplier, False, False,
    )

    compiled = run_backtest_equity_path_numba(*arguments)
    fallback = run_backtest_equity_path_numba.py_func(*arguments)

    assert compiled[8] == fallback[8] == 1
    assert compiled[7][0] == fallback[7][0] == 10.0
    assert compiled[5][0] == fallback[5][0] == 4
    np.testing.assert_allclose(compiled[9], fallback[9])
    np.testing.assert_array_equal(compiled[10], fallback[10])


def make_verified_trades(profits):
    dates = pd.date_range("2025-01-01", periods=len(profits), freq="D", tz="UTC")
    return pd.DataFrame({
        "CloseTime": dates,
        "Profit": np.asarray(profits, dtype=np.float64),
        "MAE": np.zeros(len(profits), dtype=np.float64),
        "TransactionCost": np.zeros(len(profits), dtype=np.float64),
        "EquityPath": [np.asarray([0.0, profit], dtype=np.float64) for profit in profits],
        "EquityPathVersion": np.ones(len(profits), dtype=np.int64),
        "EquityPathAmbiguous": np.zeros(len(profits), dtype=bool),
    })


def make_declared_v2_trades(profits):
    trades = make_verified_trades(profits)
    fill_hash = "f" * 64
    execution_hash = "e" * 64
    trades["TransactionCost"] = 3.0
    trades["MAE"] = 1.0
    trades["EquityPath"] = [
        np.asarray([-4.0, profit], dtype=np.float64) for profit in profits
    ]
    trades["EquityPathVersion"] = 2
    trades["EquityPathAmbiguous"] = True
    trades["EquityPathAmbiguityPolicy"] = "stop_first"
    trades["FillModelVersion"] = "test-fill/v2"
    trades["FillModelHash"] = fill_hash
    trades["ExecutionAssumptionsHash"] = execution_hash
    expected = {
        "ambiguity_policy": "stop_first",
        "fill_model_version": "test-fill/v2",
        "fill_model_hash": fill_hash,
        "execution_assumptions_hash": execution_hash,
    }
    return trades, expected


def test_v2_ambiguous_paths_require_and_match_independent_producer_contract():
    trades, expected = make_declared_v2_trades([500.0] * 12)

    _, _, without_expected = apex._equity_paths_for_simulation(trades)
    _, _, verified = apex._equity_paths_for_simulation(trades, expected)

    assert without_expected is False
    assert verified is True


def test_legacy_v1_ambiguous_path_remains_rejected():
    trades = make_verified_trades([500.0] * 12)
    trades.loc[trades.index[0], "EquityPathAmbiguous"] = True

    _, _, verified = apex._equity_paths_for_simulation(trades)

    assert verified is False


@pytest.mark.parametrize(
    "column,bad_value",
    [
        ("EquityPathAmbiguityPolicy", "target_first"),
        ("FillModelVersion", "different-fill/v1"),
        ("FillModelHash", "a" * 64),
        ("ExecutionAssumptionsHash", "b" * 64),
    ],
)
def test_v2_paths_reject_forged_or_mismatched_provenance(column, bad_value):
    trades, expected = make_declared_v2_trades([500.0] * 12)
    trades.loc[trades.index[0], column] = bad_value

    _, _, verified = apex._equity_paths_for_simulation(trades, expected)

    assert verified is False


def test_scaled_v2_paths_preserve_source_execution_identity_for_verification():
    trades, expected = make_declared_v2_trades([500.0] * 12)
    scaled = apex.scale_trades_for_contract_size(trades, 2.0, "NQ.v.0")

    assert set(scaled["SourceExecutionAssumptionsHash"]) == {
        expected["execution_assumptions_hash"]
    }
    assert set(scaled["ExecutionAssumptionsHash"]) != {
        expected["execution_assumptions_hash"]
    }
    _, _, verified = apex._equity_paths_for_simulation(scaled, expected)
    assert verified is True

    rescaled = apex.scale_trades_for_contract_size(
        scaled, 3.0, "NQ.v.0", base_contract_size=2.0
    )
    assert set(rescaled["SourceExecutionAssumptionsHash"]) == {
        expected["execution_assumptions_hash"]
    }
    _, _, rescaled_verified = apex._equity_paths_for_simulation(rescaled, expected)
    assert rescaled_verified is True


def test_v2_paths_reject_mixed_versions_and_incomplete_expected_contract():
    trades, expected = make_declared_v2_trades([500.0] * 12)
    mixed = trades.copy(deep=True)
    mixed.loc[mixed.index[0], "EquityPathVersion"] = 1

    _, _, mixed_verified = apex._equity_paths_for_simulation(mixed, expected)
    incomplete = dict(expected)
    incomplete.pop("fill_model_hash")
    _, _, incomplete_verified = apex._equity_paths_for_simulation(trades, incomplete)

    assert mixed_verified is False
    assert incomplete_verified is False


def test_v2_path_rejects_entry_mark_beyond_declared_adverse_excursion():
    trades, expected = make_declared_v2_trades([500.0] * 12)
    trades.at[trades.index[0], "EquityPath"] = np.asarray(
        [-5.0, 500.0], dtype=np.float64
    )

    _, _, verified = apex._equity_paths_for_simulation(trades, expected)

    assert verified is False


@pytest.mark.parametrize("column,value", [
    ("EquityPathVersion", 1.5),
    ("EquityPathVersion", "1"),
    ("EquityPathAmbiguous", 1),
    ("EquityPathAmbiguous", True),
])
def test_simulation_wrappers_reject_unverified_path_metadata(column, value):
    trades = make_verified_trades([500.0] * 12)
    trades[column] = pd.Series([value] + [False if column == "EquityPathAmbiguous" else 1] * 11, dtype=object)
    config = ApexAccountConfig(
        account_size=50000, profit_target=3000.0, trailing_drawdown=2000.0,
        drawdown_type="intraday", daily_loss_limit=0.0, eval_max_contracts=6,
        pa_max_contracts=4, pa_scaling_start_contracts=2, safety_net_buffer=100.0,
        consistency_threshold=0.5, payout_qualifying_days=5, payout_min_day_profit=150.0,
    )

    assert apex._run_eval_simulation(trades, "NQ.v.0", config)["equity_path_verified"] is False
    assert apex._run_pa_simulation(trades, "NQ.v.0", config)["equity_path_verified"] is False
    assert run_eval_sim_firm(trades, "NQ.v.0", TRADEIFY_SELECT_ACCOUNTS[50000])["equity_path_verified"] is False
    assert run_pa_sim_firm(trades, "NQ.v.0", TRADEIFY_SELECT_ACCOUNTS[50000])["equity_path_verified"] is False


def test_firm_wrappers_apply_complete_follow_up_horizons(monkeypatch):
    trades = make_verified_trades([500.0] * 120)
    captured = {}

    def fake_eval_kernel(*args):
        captured["eval_follow_up_days"] = args[-1]
        count = len(args[3])
        return np.ones(count), np.ones(count), np.zeros(count)

    def fake_pa_kernel(*args):
        captured["pa_follow_up_days"] = args[-1]
        count = len(args[3])
        return (
            np.ones(count), np.ones(count), np.ones(count), np.zeros(count)
        )

    monkeypatch.setattr(firm_configs, "run_equity_path_eval_batch", fake_eval_kernel)
    monkeypatch.setattr(firm_configs, "run_equity_path_pa_batch", fake_pa_kernel)

    eval_result = run_eval_sim_firm(
        trades, "NQ.v.0", TRADEIFY_SELECT_ACCOUNTS[50000], lookback_days=90
    )
    pa_result = run_pa_sim_firm(
        trades, "NQ.v.0", TRADEIFY_SELECT_ACCOUNTS[50000], lookback_days=90
    )

    assert captured == {"eval_follow_up_days": 30, "pa_follow_up_days": 90}
    assert eval_result["complete_count"] > 0
    assert eval_result["censored_count"] > 0
    assert eval_result["pass_rate"] == 1.0
    assert pa_result["complete_count"] > 0
    assert pa_result["censored_count"] > 0
    assert pa_result["survival_rate"] == 1.0


def test_path_array_boundary_rejects_unsigned_wraparound_and_bad_shapes():
    profits = np.array([100.0, 100.0], dtype=np.float64)
    mae = np.zeros(2, dtype=np.float64)
    costs = np.zeros(2, dtype=np.float64)
    path_values = np.array([100.0, 100.0], dtype=np.float64)
    start_indices = np.array([0], dtype=np.uint64)
    cases = [
        (np.array([9, 8], dtype=np.uint64), np.array([0, 1, 2], dtype=np.uint64)),
        (np.array([8, 9], dtype=np.uint64), np.array([0, 1, 2 ** 63], dtype=np.uint64)),
    ]

    for dates, offsets in cases:
        results = run_equity_path_eval_batch(
            profits, dates, mae, start_indices, 50000.0, 3000.0, 2000.0, 0,
            0.0, costs, path_values, offsets,
        )
        assert all(np.all(values == 0.0) for values in results)

    object_results = run_equity_path_eval_batch(
        np.array([100.0], dtype=object), np.array([8], dtype=np.int64),
        np.zeros(1, dtype=np.float64), np.array([0], dtype=np.int64), 50000.0,
        3000.0, 2000.0, 0, 0.0, np.zeros(1, dtype=np.float64),
        np.array([100.0], dtype=np.float64), np.array([0, 1], dtype=np.int64),
    )
    assert all(np.all(values == 0.0) for values in object_results)


def test_path_kernels_match_their_real_numba_python_fallbacks():
    profits = np.array([1000.0, -500.0, 1200.0], dtype=np.float64)
    dates = np.array([10, 10, 11], dtype=np.int64)
    mae = np.array([0.0, 500.0, 0.0], dtype=np.float64)
    starts = np.array([0], dtype=np.int64)
    costs = np.array([100.0, 0.0, 0.0], dtype=np.float64)
    values = np.array([-100.0, 1000.0, 0.0, -500.0, 0.0, 1200.0], dtype=np.float64)
    offsets = np.array([0, 2, 4, 6], dtype=np.int64)
    eval_arguments = (profits, dates, mae, starts, 50000.0, 3000.0, 2000.0, 0, 0.0, costs, values, offsets)
    pa_arguments = (profits, dates, mae, starts, 50000.0, 2000.0, 48100.0, 1.0, 0.5, 0.5, 2, 100.0, 0, 0.0, costs, values, offsets)

    for compiled, fallback in (
        (apex._run_equity_path_eval_kernel(*eval_arguments), apex._run_equity_path_eval_kernel.py_func(*eval_arguments)),
        (apex._run_equity_path_pa_kernel(*pa_arguments), apex._run_equity_path_pa_kernel.py_func(*pa_arguments)),
    ):
        for compiled_values, fallback_values in zip(compiled, fallback):
            np.testing.assert_allclose(compiled_values, fallback_values)


def test_firm_scoring_uses_actual_calendar_and_account_denominator(monkeypatch):
    bar_index = pd.date_range("2025-01-01 20:00", periods=13, freq="D", tz="UTC")
    evaluated_bars = pd.DataFrame(
        {
            "Open": np.full(13, 100.0),
            "High": np.full(13, 101.0),
            "Low": np.full(13, 99.0),
            "Close": np.full(13, 100.0),
        },
        index=bar_index,
    )
    verified_trades = make_verified_trades([250.0] * 12)
    verified_trades["CloseTime"] = bar_index[:12]
    market_edge_calls = []

    class DeterministicLoader:
        def get_data(self, base_symbol):
            return evaluated_bars

        def get_dataset_provenance(self, base_symbol, frame=None, timeframes=None):
            return {"dataset_hash": "d" * 64, "rows": len(frame)}

    class DeterministicStrategy:
        required_timeframes = ["1m"]

        def generate_signals(self, data, parameters):
            return pd.DataFrame(index=data.index)

    class DeterministicBacktester:
        def __init__(self, instrument_config):
            self.instrument_config = instrument_config
            self.execution_assumptions = {
                "identity_hash": "e" * 64,
                "cost": {"version": "test-cost-v1"},
                "fill": {"version": "test-fill-v1"},
            }
            self.equity_path_contract = {
                "ambiguity_policy": "stop_first",
                "fill_model_version": "test-fill-v1",
                "fill_model_hash": "f" * 64,
                "execution_assumptions_hash": "e" * 64,
            }

        def run(self, data, signals, tp_ticks, sl_ticks, entry_offset_bars):
            return verified_trades.copy()

    class QueryResult:
        def fetchone(self):
            return ("orb", "NQ.v.0", {}, 1.0, "eval")

    class DatabaseSession:
        def execute(self, statement, parameters):
            return QueryResult()

    def fake_market_edge(
        trades,
        evaluated_bars=None,
        capital_denominator=50000.0,
        session_metrics=None,
        *,
        evaluated_session_labels=None,
        session_calendar_id=None,
    ):
        market_edge_calls.append((evaluated_bars, capital_denominator, session_calendar_id))
        return {
            "sharpe": 2.0,
            "sortino": 2.0,
            "max_drawdown": 0.0,
            "max_drawdown_pct": 0.0,
            "profit_factor": 2.0,
            "trades_per_day": 1.0,
        }

    def fake_eval_simulation(trades, instrument_id, firm_config, lookback_days, **kwargs):
        return {"pass_rate": 0.75, "avg_days_to_pass": 3.0, "equity_path_verified": True}

    def fake_pa_simulation(
        trades, instrument_id, firm_config, strategy_contracts, lookback_days, **kwargs
    ):
        return {
            "survival_rate": 0.8,
            "avg_payout_cycles": 1.0,
            "avg_total_extracted": 500.0,
            "consistency_violation_rate": 0.0,
            "equity_path_verified": firm_config.account_size == 50000,
        }

    monkeypatch.setattr("src.data.loader.DataLoader", DeterministicLoader)
    monkeypatch.setattr("src.strategies.get_strategy", lambda strategy_type: DeterministicStrategy())
    monkeypatch.setattr("src.backtest.vectorized.VectorizedBacktester", DeterministicBacktester)
    monkeypatch.setattr(
        firm_configs,
        "align_signals_to_1m",
        lambda signals, bar_times, base_timeframe: (signals, 0),
    )
    monkeypatch.setattr(firm_configs, "calculate_market_edge", fake_market_edge)
    monkeypatch.setattr(firm_configs, "run_eval_sim_firm", fake_eval_simulation)
    monkeypatch.setattr(firm_configs, "run_pa_sim_firm", fake_pa_simulation)

    single_result = firm_configs.score_winner_for_firm(
        "winner-id", "tradeify", 50000, DatabaseSession()
    )
    batched_result = firm_configs.score_winner_all_firms_batched(
        "winner-id",
        [("tradeify", 50000), ("tradeify", 100000)],
        ("orb", "NQ.v.0", {}, 1.0, "eval"),
    )

    assert single_result["error"] is None
    assert batched_result[("tradeify", 50000)]["error"] is None
    assert batched_result[("tradeify", 100000)]["error"] == "Ineligible equity-path data"
    assert [denominator for _, denominator, _ in market_edge_calls] == [50000.0, 50000.0, 100000.0]
    assert all(calendar is evaluated_bars for calendar, _, _ in market_edge_calls)
    assert all(calendar_id == "cme-globex" for _, _, calendar_id in market_edge_calls)
