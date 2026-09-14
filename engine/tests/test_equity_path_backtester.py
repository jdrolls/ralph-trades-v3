"""Backtester equity-path ABI and chronology regressions."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.backtest.vectorized import (
    EXIT_DATA_END,
    EXIT_SL,
    EXIT_TP,
    VectorizedBacktester,
    VectorizedBacktesterLegacy,
    run_backtest_equity_path_numba,
    run_backtest_numba,
)
from src.core.apex import evaluate_strategy_v5


def _arrays(
    opens,
    highs,
    lows,
    closes,
    long_signal=True,
    tp_distance=5.0,
    sl_distance=5.0,
):
    size = len(opens)
    entry_long = np.zeros(size, dtype=np.bool_)
    entry_short = np.zeros(size, dtype=np.bool_)
    if long_signal:
        entry_long[0] = True
    else:
        entry_short[0] = True
    return (
        np.asarray(opens, dtype=np.float64),
        np.asarray(highs, dtype=np.float64),
        np.asarray(lows, dtype=np.float64),
        np.asarray(closes, dtype=np.float64),
        entry_long,
        entry_short,
        np.zeros(size, dtype=np.bool_),
        np.zeros(size, dtype=np.bool_),
        np.zeros(size, dtype=np.float64),
        np.array([0], dtype=np.int64),
        tp_distance,
        sl_distance,
        1.0,
        2.0,
        0.0,
        np.ones(size, dtype=np.float64),
        False,
        False,
    )


def _path(result, trade_index=0):
    return result[9][result[10][trade_index]:result[10][trade_index + 1]]


def _signals(index, long_signal=True):
    size = len(index)
    return pd.DataFrame(
        {
            "entry_long": [long_signal] + [False] * (size - 1),
            "entry_short": [not long_signal] + [False] * (size - 1),
            "exit_long": [False] * size,
            "exit_short": [False] * size,
        },
        index=index,
    )


def _frame(opens, highs, lows, closes):
    index = pd.date_range("2025-06-02 14:00", periods=len(opens), freq="min", tz="UTC")
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes}, index=index
    )


def test_public_kernel_keeps_nine_item_abi_and_path_kernel_is_additive():
    arguments = _arrays(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 106.0, 100.0],
        [100.0, 100.0, 94.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
    )
    public_result = run_backtest_numba(*arguments)
    path_result = run_backtest_equity_path_numba(*arguments)

    assert len(public_result) == 9
    assert len(path_result) == 12
    for public_item, path_item in zip(public_result, path_result[:9]):
        if isinstance(public_item, np.ndarray):
            np.testing.assert_array_equal(public_item, path_item)
        else:
            assert public_item == path_item


def test_path_kernel_numba_and_python_fallback_agree():
    arguments = _arrays(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 101.0, 104.0, 100.0],
        [100.0, 90.0, 94.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
    )
    compiled = run_backtest_equity_path_numba(*arguments)
    fallback = run_backtest_equity_path_numba.py_func(*arguments)

    assert compiled[8] == fallback[8]
    for compiled_item, fallback_item in zip(compiled, fallback):
        if isinstance(compiled_item, np.ndarray):
            np.testing.assert_array_equal(compiled_item, fallback_item)
        else:
            assert compiled_item == fallback_item


@pytest.mark.parametrize("long_signal", [True, False])
def test_dual_touch_is_ambiguous_without_an_impossible_favorable_path(long_signal):
    arguments = _arrays(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 106.0, 100.0],
        [100.0, 100.0, 94.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
        long_signal=long_signal,
    )
    result = run_backtest_equity_path_numba.py_func(*arguments)
    path = _path(result)

    assert result[5][0] == EXIT_SL
    assert result[11][0]
    assert path[-1] == pytest.approx(result[6][0])
    assert np.max(path) <= 0.0


def test_stop_and_target_paths_exclude_post_exit_extrema():
    stop_arguments = _arrays(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 104.0, 100.0],
        [100.0, 100.0, 50.0, 100.0],
        [100.0, 100.0, 80.0, 100.0],
    )
    target_arguments = _arrays(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 105.0, 100.0],
        [100.0, 100.0, 96.0, 100.0],
        [100.0, 100.0, 50.0, 100.0],
    )
    stop_result = run_backtest_equity_path_numba.py_func(*stop_arguments)
    target_result = run_backtest_equity_path_numba.py_func(*target_arguments)
    stop_path = _path(stop_result)
    target_path = _path(target_result)

    assert stop_result[5][0] == EXIT_SL
    assert stop_result[7][0] == pytest.approx(5.0)
    assert np.min(stop_path) == pytest.approx(stop_result[6][0])
    assert target_result[5][0] == EXIT_TP
    assert target_result[7][0] == pytest.approx(4.0)
    assert np.min(target_path) == pytest.approx(-6.0)
    assert target_path[-1] == pytest.approx(target_result[6][0])


@pytest.mark.parametrize("long_signal", [True, False])
def test_accumulated_mae_data_end_and_terminal_net_cost_are_exact(long_signal):
    highs = [100.0, 101.0, 101.0, 106.0] if long_signal else [100.0, 110.0, 101.0, 96.0]
    lows = [100.0, 90.0, 99.0, 104.0] if long_signal else [100.0, 99.0, 99.0, 94.0]
    closes = [100.0, 100.0, 100.0, 105.0] if long_signal else [100.0, 100.0, 100.0, 95.0]
    arguments = _arrays(
        [100.0, 100.0, 100.0, 105.0],
        highs,
        lows,
        closes,
        long_signal=long_signal,
        tp_distance=100.0,
        sl_distance=100.0,
    )
    result = run_backtest_equity_path_numba.py_func(*arguments)
    path = _path(result)

    assert result[8] == 1
    assert result[5][0] == EXIT_DATA_END
    assert result[7][0] == pytest.approx(10.0)
    assert result[6][0] == pytest.approx(3.0)
    assert path[-1] == pytest.approx(3.0)
    assert len(path) == 12


def test_primary_and_legacy_share_utc_gap_path_contract():
    data = _frame(
        [100.0, 100.0, 90.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 50.0, 100.0],
        [100.0, 100.0, 80.0, 100.0],
    )
    config = {
        "tick_size": 1.0,
        "point_value": 1.0,
        "fee": 1.0,
        "slippage_eta": 0.0,
        "realistic_fill": True,
        "conservative_tp_fill": False,
        "tod_slippage": False,
    }
    primary = VectorizedBacktester(config).run(data, _signals(data.index), 5, 5)
    legacy = VectorizedBacktesterLegacy(config).run(data, _signals(data.index), 5, 5)

    assert len(primary) == len(legacy) == 1
    assert primary.iloc[0]["EntryTime"].tz is not None
    assert legacy.iloc[0]["EntryTime"].tz is not None
    for column in ("EntryPrice", "ExitPrice", "Profit", "MAE", "TransactionCost"):
        assert primary.iloc[0][column] == pytest.approx(legacy.iloc[0][column])
    np.testing.assert_allclose(primary.iloc[0]["EquityPath"], legacy.iloc[0]["EquityPath"])
    assert primary.iloc[0]["EquityPath"][-1] == pytest.approx(primary.iloc[0]["Profit"])
    assert primary.iloc[0]["EquityPathVersion"] == legacy.iloc[0]["EquityPathVersion"] == 2
    assert primary.iloc[0]["EquityPathAmbiguityPolicy"] == "stop_first"
    assert legacy.iloc[0]["EquityPathAmbiguityPolicy"] == "stop_first"
    assert not primary.iloc[0]["EquityPathAmbiguous"]


def test_primary_dataframe_declares_conservative_dual_touch_policy():
    data = _frame(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 106.0, 100.0],
        [100.0, 100.0, 94.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
    )
    backtester = VectorizedBacktester({
        "symbol": "NQ",
        "tick_size": 1.0,
        "point_value": 1.0,
        "fee": 1.0,
        "slippage_eta": 0.0,
    })

    trades = backtester.run(data, _signals(data.index), 5, 5)

    assert len(trades) == 1
    assert bool(trades.iloc[0]["EquityPathAmbiguous"])
    assert trades.iloc[0]["EquityPathAmbiguityPolicy"] == "stop_first"
    assert trades.iloc[0]["EquityPathVersion"] == 2
    assert trades.iloc[0]["FillModelVersion"] == backtester.fill_model.version
    assert trades.iloc[0]["FillModelHash"] == backtester.fill_model.identity_hash
    assert np.max(trades.iloc[0]["EquityPath"]) <= 0.0


def test_dual_touch_artifact_flows_through_v5_evaluation_as_stop_first():
    config = {
        "symbol": "NQ",
        "tick_size": 1.0,
        "point_value": 1000.0,
        "fee": 1.0,
        "slippage_eta": 0.0,
    }
    backtester = VectorizedBacktester(config)
    losing_data = _frame(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 106.0, 100.0],
        [100.0, 100.0, 94.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
    )
    winning_data = _frame(
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 106.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
        [100.0, 100.0, 100.0, 100.0],
    )
    losing = backtester.run(losing_data, _signals(losing_data.index), 5, 5)
    winning = backtester.run(winning_data, _signals(winning_data.index), 5, 5)
    rows = [losing.copy()] + [winning.copy() for _ in range(69)]
    trades = pd.concat(rows, ignore_index=True)
    trades["CloseTime"] = pd.date_range(
        "2025-01-01 21:00", periods=len(trades), freq="D", tz="UTC"
    )
    trades["ExitTime"] = trades["CloseTime"]

    result = evaluate_strategy_v5(
        trades,
        "NQ.v.0",
        account_size=50000,
        expected_equity_path_contract=backtester.equity_path_contract,
    )

    assert bool(trades.iloc[0]["EquityPathAmbiguous"])
    assert trades.iloc[0]["Profit"] < 0.0
    assert result["equity_path_verified"] is True
    assert result["eval"]["pass_rate_90d"] > 0.0
