"""Hermetic contract tests for the attended evaluation publisher."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
from src.core.evaluation_lifecycle import _classify_eval_start
from src.core.pa_lifecycle import TradePath


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("evaluation_publisher", ROOT / "scripts/evaluation_publisher.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["evaluation_publisher"] = MODULE
SPEC.loader.exec_module(MODULE)


def test_context_requires_activation_fee_and_verified_identity():
    with pytest.raises(ValueError, match="activation_fee"):
        MODULE.PurchaseContext.from_mapping({
            "platform": "tradovate", "economic_context": "purchased_untouched",
            "fee_plan": "no_activation_fee", "evaluation_fee": 20,
        })
    context = MODULE.PurchaseContext.from_mapping({
        "platform": "tradovate", "economic_context": "purchased_untouched",
        "fee_plan": "no_activation_fee", "evaluation_fee": 20, "activation_fee": 0,
    })
    assert context.evaluation_fee == 20


def test_context_rejects_unverified_platform_or_fee_inference():
    with pytest.raises(ValueError, match="Tradovate"):
        MODULE.PurchaseContext.from_mapping({
            "platform": "rithmic", "economic_context": "purchased_untouched",
            "fee_plan": "no_activation_fee", "evaluation_fee": 20, "activation_fee": 0,
        })


def test_inventory_is_full_and_exclusions_are_explicit():
    eligible, excluded = MODULE.classify_inventory([
        {"winner_id": "good", "winner_mode": "eval", "optimization_mode": "eval",
         "status": "active", "edge_status": "edge_validated", "edge_validated_at": "t",
         "parameters": {"tp_ticks": 1}, "dataset_hash": "h", "provenance": {"x": 1},
         "instrument_id": "MES", "strategy_type_id": "orb"},
        {"winner_id": "bad", "winner_mode": "eval", "optimization_mode": "pa",
         "status": "archived", "edge_status": None, "edge_validated_at": None,
         "parameters": {}, "dataset_hash": None, "provenance": None,
         "instrument_id": "MES", "strategy_type_id": "orb"},
    ])
    assert [row["winner_id"] for row in eligible] == ["good"]
    assert excluded[0]["winner_id"] == "bad"
    assert set(excluded[0]["reasons"]) >= {
        "archived", "missing_current_edge_validation", "missing_dataset_or_provenance",
        "run_mode_mismatch_or_missing",
    }
    assert "LIMIT" not in MODULE.inventory_query().upper()


def test_real_product_factory_and_cash_adapter_keep_purchased_context():
    evaluation, funded = purchased_apex_50k_contracts(1.0, platform="tradovate")
    paths = (TradePath(1, 3000.0, (-1.0, 3000.0), 1.0),)
    batch = evaluate_fresh_attempt_batch(
        paths, (0,), (True,), evaluation, paths, funded,
        evaluation_fee=20, activation_fee=0,
        evaluation_rule_version="test-rule", evidence=("test",),
        economic_context="purchased_untouched", funded_config=evaluation,
        cash_horizon_days=30, data_end_day=30,
    )
    assert batch.to_dict()["stage"] == "new_eval_attempt"
    assert batch.to_dict()["pass_count"] == 1


@pytest.mark.parametrize(
    ("terminal", "expected"),
    [(3000.0, "evaluation_passed"), (-3000.0, "evaluation_failed"), (100.0, "evaluation_expired")],
)
def test_real_eval_reference_replay_classifies_pass_fail_and_expiry(terminal, expected):
    evaluation, _funded = purchased_apex_50k_contracts(1.0, platform="tradovate")
    reason = _classify_eval_start(
        (TradePath(1, terminal, (-1.0, terminal), 1.0),), evaluation, 0, horizon_days=30
    )[2]
    assert reason == expected


def test_publisher_source_has_no_legacy_score_write_path():
    source = (ROOT / "scripts/evaluation_publisher.py").read_text()
    assert "INSERT INTO winner_firm_scores" not in source
    assert "UPDATE winners" not in source
    assert "UPDATE runs" not in source
