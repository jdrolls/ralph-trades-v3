"""Regression tests for issue #405 consistency-aware PA scoring."""

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from src.core.apex import score_for_pa
from src.core.firm_configs import ALL_FIRM_CONFIGS, run_pa_sim_firm


def _synthetic_winning_trades(daily_profit: float, huge_day_profit: float = 0.0):
    """Build 120 calendar sessions with two all-winning trades per session."""
    dates = pd.date_range("2025-01-06", periods=120, freq="D", tz="UTC")
    rows = []
    for index, date in enumerate(dates):
        profit = huge_day_profit if index == 30 else daily_profit
        for hour in (10, 14):
            rows.append(
                {
                    "CloseTime": date + pd.Timedelta(hours=hour),
                    "Profit": profit / 2.0,
                    "MAE": 0.0,
                    "TransactionCost": 1.77,
                    "EquityPath": np.asarray([-1.77, profit / 2.0], dtype=np.float64),
                    "EquityPathVersion": 1,
                    "EquityPathAmbiguous": False,
                }
            )
    return pd.DataFrame(rows)


def _score_input(pa_result: dict) -> dict:
    return {
        "survival_rate_90d": pa_result["survival_rate"],
        "avg_total_extracted": pa_result["avg_total_extracted"],
        "avg_payout_cycles": pa_result["avg_payout_cycles"],
        "consistency_violation_rate": pa_result["consistency_violation_rate"],
    }


def test_steady_beats_concentrated_under_new_score():
    concentrated = {
        "survival_rate_90d": 0.8,
        "avg_total_extracted": 5000.0,
        "avg_payout_cycles": 0.5,
        "consistency_violation_rate": 0.6,
    }
    steady = {
        "survival_rate_90d": 0.8,
        "avg_total_extracted": 3000.0,
        "avg_payout_cycles": 2.0,
        "consistency_violation_rate": 0.0,
    }

    concentrated_old = (
        concentrated["survival_rate_90d"] * concentrated["avg_total_extracted"]
    )
    steady_old = steady["survival_rate_90d"] * steady["avg_total_extracted"]
    assert concentrated_old == 4000.0
    assert steady_old == 2400.0
    assert concentrated_old > steady_old

    concentrated_score = score_for_pa(concentrated)
    steady_score = score_for_pa(steady)
    assert steady_score > concentrated_score
    assert concentrated_score == pytest.approx(0.8 * 5000.0 * 0.16 * (0.5 / 1.5))
    assert steady_score == pytest.approx(0.8 * 3000.0 * (2.0 / 3.0))


def test_strict_keys_fail_loudly():
    with pytest.raises(KeyError):
        score_for_pa({"survival_rate_90d": 0.8, "avg_total_extracted": 5000.0})


def test_firm_threshold_parameterizes_score():
    df = _synthetic_winning_trades(daily_profit=120.0, huge_day_profit=4000.0)
    bulenox_cfg = next(
        cfg
        for cfg in ALL_FIRM_CONFIGS["bulenox"].values()
        if cfg.pa_consistency_threshold == 0.40
    )
    no_rule_cfg = replace(bulenox_cfg, pa_consistency_threshold=0.0)

    bulenox_result = run_pa_sim_firm(df, "SI", bulenox_cfg, strategy_contracts=1.0)
    no_rule_result = run_pa_sim_firm(df, "SI", no_rule_cfg, strategy_contracts=1.0)

    assert bulenox_result["consistency_violation_rate"] > 0
    assert no_rule_result["consistency_violation_rate"] == 0
    assert score_for_pa(_score_input(bulenox_result)) < score_for_pa(
        _score_input(no_rule_result)
    )
    path_missing_result = run_pa_sim_firm(
        df.drop(columns=["EquityPath"]), "SI", bulenox_cfg, strategy_contracts=1.0
    )
    assert path_missing_result["equity_path_verified"] is False


def test_qualifying_day_gate():
    df = _synthetic_winning_trades(daily_profit=50.0)
    bulenox_cfg = next(
        cfg
        for cfg in ALL_FIRM_CONFIGS["bulenox"].values()
        if cfg.pa_consistency_threshold == 0.40
    )

    result = run_pa_sim_firm(df, "SI", bulenox_cfg, strategy_contracts=1.0)

    assert result["avg_payout_cycles"] == 0
    assert result["avg_total_extracted"] == 0
    assert score_for_pa(_score_input(result)) == 0
