"""Regression tests for issue #405 consistency-aware PA scoring."""

from dataclasses import replace
import json

import numpy as np
import pandas as pd
import pytest

from src.core.apex import score_for_pa
from src.core.firm_configs import (
    APEX_ACCOUNTS,
    ALL_FIRM_CONFIGS,
    CURRENT_SCORE_VERSION,
    FIRM_SIMULATION_CONTRACT_VERSION,
    canonical_pa_lifecycle_contract_for_firm,
    UNSUPPORTED_CANONICAL_LIFECYCLE_IDENTITIES,
    firm_simulation_contract,
    pa_lifecycle_contract_for_firm,
    run_pa_sim_firm,
)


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

    bulenox_result = run_pa_sim_firm(
        df, "SI", bulenox_cfg, strategy_contracts=1.0,
    )
    no_rule_result = run_pa_sim_firm(df, "SI", no_rule_cfg, strategy_contracts=1.0)

    assert bulenox_result["consistency_violation_rate"] > 0
    assert bulenox_result["cash_lifecycle"]["supported"] is False
    assert bulenox_result["pa_economic_score"] is None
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


def test_cash_contract_requires_identity_and_serializes_without_guessing():
    bulenox_cfg = ALL_FIRM_CONFIGS["bulenox"][50000]
    unknown, error = pa_lifecycle_contract_for_firm(bulenox_cfg)
    assert unknown is None
    assert "firm name plus account size is ambiguous" in error

    unsupported, reason = pa_lifecycle_contract_for_firm(
        bulenox_cfg, product="master", plan="legacy-eod",
        rules_effective_date="2026-09-14",
    )
    assert unsupported is None
    assert "unsupported lifecycle rules" in reason

    tradeify_cfg = ALL_FIRM_CONFIGS["tradeify"][50000]
    lifecycle_contract, error = pa_lifecycle_contract_for_firm(
        tradeify_cfg, product="select", plan="flex-5-day-post-2026-09-01",
        rules_effective_date="2026-09-01",
    )
    assert error is None
    assert lifecycle_contract is not None
    assert lifecycle_contract.payout.reserve_balance == pytest.approx(50_100.0)
    assert lifecycle_contract.locked_floor_balance == pytest.approx(50_100.0)
    assert lifecycle_contract.scaling_tiers_sticky is True
    assert [tier.minimum_balance for tier in lifecycle_contract.scaling_tiers] == [
        50_000.0, 51_500.0, 52_000.0,
    ]

    payload = firm_simulation_contract(
        tradeify_cfg, lifecycle_contract=lifecycle_contract
    )
    restored = json.loads(json.dumps(payload))
    assert restored["cash_lifecycle"]["supported"] is True
    assert restored["cash_lifecycle"]["payout"]["denied_ordinals"] == []
    # #1899 cut over the producer while keeping the bounded legacy pa_score in
    # its original unit; corrected cash is published in the immutable ledger.
    assert CURRENT_SCORE_VERSION == 11
    assert restored["simulation_contract_version"] == FIRM_SIMULATION_CONTRACT_VERSION
    assert FIRM_SIMULATION_CONTRACT_VERSION == "firm-simulation-v3-declared-equity-path"
    assert restored["score_epoch"] == "firm-score-corrected-economics-v2"


def test_canonical_apex_worker_contract_selects_current_eod_product():
    contract, error = canonical_pa_lifecycle_contract_for_firm(
        APEX_ACCOUNTS[100000], 3.0
    )
    assert error is None
    assert contract is not None
    persisted = firm_simulation_contract(
        APEX_ACCOUNTS[100000],
        strategy_contracts=3.0,
        lifecycle_contract=contract,
    )
    assert persisted["cash_lifecycle"]["supported"] is True
    assert contract.plan == "100k-eod-trailing"
    assert contract.drawdown_mode == "eod"
    assert contract.scaling_tiers[0].daily_loss_limit == pytest.approx(1750.0)


def test_apex_cash_contract_rejects_tampering_sizing_and_unknown_size():
    apex_config = APEX_ACCOUNTS[100000]
    contract, error = canonical_pa_lifecycle_contract_for_firm(apex_config, 3.0)
    assert error is None
    assert contract is not None

    tampered = replace(
        contract,
        payout=replace(contract.payout, consistency_threshold=0.40),
    )
    tampered_payload = firm_simulation_contract(
        apex_config, strategy_contracts=3.0, lifecycle_contract=tampered
    )
    wrong_sizing_payload = firm_simulation_contract(
        apex_config, strategy_contracts=6.0, lifecycle_contract=contract
    )
    unknown_contract, unknown_error = canonical_pa_lifecycle_contract_for_firm(
        replace(apex_config, account_size=75000), 3.0
    )

    assert tampered_payload["cash_lifecycle"]["supported"] is False
    assert wrong_sizing_payload["cash_lifecycle"]["supported"] is False
    assert unknown_contract is None
    assert "no confirmed Apex EOD daily-loss limit" in unknown_error


def test_bulenox_canonical_lifecycle_is_explicitly_unsupported():
    contract, reason = canonical_pa_lifecycle_contract_for_firm(
        ALL_FIRM_CONFIGS["bulenox"][50000], 1.0
    )
    assert contract is None
    assert reason == UNSUPPORTED_CANONICAL_LIFECYCLE_IDENTITIES["bulenox"]
    assert "complete current Master" in reason


def test_cash_contract_fails_closed_for_wrong_firm_or_account_bundle():
    bulenox_cfg = ALL_FIRM_CONFIGS["bulenox"][50000]
    tradeify_cfg = ALL_FIRM_CONFIGS["tradeify"][50000]
    lifecycle_contract, error = pa_lifecycle_contract_for_firm(
        tradeify_cfg,
        product="select",
        plan="flex-5-day-post-2026-09-01",
        rules_effective_date="2026-09-01",
    )
    assert error is None
    assert lifecycle_contract is not None

    payload = firm_simulation_contract(
        bulenox_cfg, lifecycle_contract=lifecycle_contract
    )
    assert payload["cash_lifecycle"]["supported"] is False
    assert "unsupported lifecycle rules" in payload["cash_lifecycle"]["unsupported_reason"]

    result = run_pa_sim_firm(
        _synthetic_winning_trades(120.0),
        "SI",
        bulenox_cfg,
        lifecycle_contract=lifecycle_contract,
        lifecycle_strategy_identity="synthetic-winner-v1",
    )
    assert result["cash_lifecycle"]["supported"] is False
    assert result["pa_economic_score"] is None
