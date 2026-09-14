"""Transaction-cost/fill contract regressions for issue #1900."""

from __future__ import annotations

import math

import pytest
from src.backtest.execution_profile import (
    BASELINE_FILL_MODEL_VERSION,
    CORRECTED_COST_MODEL_VERSION,
    LEGACY_COST_MODEL_VERSION,
    build_instrument_backtest_config,
    execution_assumptions,
    resolve_execution_assumptions,
    resolve_fill_model,
    resolve_transaction_cost,
)


def test_per_side_and_round_trip_units_normalize_exactly_once():
    per_side = resolve_transaction_cost({"symbol": "ES", "fee": 1.55})
    round_trip = resolve_transaction_cost(
        {
            "symbol": "ES",
            "fee": 4.0,
            "fee_basis": "round_trip",
            "fee_rate_kind": "all_in",
        }
    )
    assert per_side.round_trip_per_contract == pytest.approx(3.10)
    assert round_trip.round_trip_per_contract == pytest.approx(4.0)


def test_component_adds_per_side_but_all_in_cannot_double_count_it():
    component_rate = resolve_transaction_cost(
        {"symbol": "ES", "fee": 1.55, "fee_exchange_nfa_per_side": 0.25}
    )
    assert component_rate.round_trip_per_contract == pytest.approx(3.60)
    with pytest.raises(ValueError, match="all_in rates cannot add"):
        resolve_transaction_cost(
            {
                "symbol": "ES",
                "fee": 4.0,
                "fee_basis": "round_trip",
                "fee_rate_kind": "all_in",
                "fee_exchange_nfa_per_side": 0.25,
            }
        )


@pytest.mark.parametrize("value", [-1.0, math.inf, -math.inf, math.nan, "ambiguous"])
def test_invalid_fee_amounts_fail_loud(value):
    expected = (TypeError, ValueError)
    with pytest.raises(expected):
        resolve_transaction_cost({"symbol": "ES", "fee": value})


def test_ambiguous_or_mixed_units_fail_loud():
    with pytest.raises(ValueError, match="fee_basis"):
        resolve_transaction_cost({"symbol": "ES", "fee": 1.55, "fee_basis": "trade"})
    with pytest.raises(ValueError, match="cannot be mixed"):
        resolve_transaction_cost(
            {"symbol": "ES", "fee": 1.55, "normalized_round_trip_fee": 3.10}
        )


def test_fill_profile_changes_never_change_normalized_cost():
    costs = set()
    fill_versions = set()
    for profile in ("baseline", "stress", "historical"):
        cost, fill = resolve_execution_assumptions(
            {"symbol": "ES", "fee": 1.55, "fill_profile": profile}
        )
        costs.add(cost.round_trip_per_contract)
        fill_versions.add(fill.version)
    assert costs == {3.10}
    assert len(fill_versions) == 3


def test_fill_compatibility_overrides_require_strict_booleans_and_new_identity():
    historical = resolve_fill_model({"fill_profile": "historical"})
    overridden = resolve_fill_model(
        {"fill_profile": "historical", "conservative_tp_fill": True}
    )
    assert overridden.version != historical.version
    assert overridden.identity_hash != historical.identity_hash
    with pytest.raises(TypeError, match="conservative_tp_fill must be boolean"):
        resolve_fill_model(
            {"fill_profile": "historical", "conservative_tp_fill": "false"}
        )


def test_profile_hash_covers_cost_and_fill_identity():
    baseline_cost, baseline_fill = resolve_execution_assumptions(
        {"symbol": "ES", "fee": 1.55, "fill_profile": "baseline"}
    )
    stress_fill = resolve_fill_model({"fill_profile": "stress"})
    mechanics = {
        "tick_size": 0.25,
        "point_value": 50.0,
        "slippage_eta": 0.1,
        "time_of_day_contract": {
            "enabled": False,
            "version": None,
            "bands": [],
        },
    }
    baseline = execution_assumptions(baseline_cost, baseline_fill, **mechanics)
    stress = execution_assumptions(baseline_cost, stress_fill, **mechanics)
    assert baseline["identity_hash"] != stress["identity_hash"]
    assert baseline_cost.version == CORRECTED_COST_MODEL_VERSION
    assert baseline_fill.version == BASELINE_FILL_MODEL_VERSION


def test_execution_hash_covers_numeric_slippage_and_price_units():
    cost, fill = resolve_execution_assumptions(
        {"symbol": "ES", "fee": 1.55, "fill_profile": "baseline"}
    )
    shared = {
        "tick_size": 0.25,
        "point_value": 50.0,
        "time_of_day_contract": {
            "enabled": False,
            "version": None,
            "bands": [],
        },
    }
    standard = execution_assumptions(cost, fill, slippage_eta=0.05, **shared)
    pessimistic = execution_assumptions(cost, fill, slippage_eta=0.10, **shared)
    other_tick = execution_assumptions(
        cost,
        fill,
        slippage_eta=0.05,
        tick_size=0.5,
        point_value=50.0,
        time_of_day_contract=shared["time_of_day_contract"],
    )
    assert standard["identity_hash"] != pessimistic["identity_hash"]
    assert standard["identity_hash"] != other_tick["identity_hash"]


def test_common_instrument_builder_is_corrected_and_unknown_fails_closed():
    apex_es = {"tick_value": 12.5, "point_value": 50.0, "fee": 1.55}
    first = build_instrument_backtest_config("ES.v.0", apex_es, slippage_eta=0.1)
    second = build_instrument_backtest_config("ES", apex_es, slippage_eta=0.1)
    first_cost, first_fill = resolve_execution_assumptions(first)
    second_cost, second_fill = resolve_execution_assumptions(second)
    assert first_cost.assumptions() == second_cost.assumptions()
    assert first_fill.assumptions() == second_fill.assumptions()
    assert first_cost.round_trip_per_contract == pytest.approx(3.10)
    with pytest.raises(ValueError, match="No economically declared instrument config"):
        build_instrument_backtest_config("UNKNOWN", {}, slippage_eta=0.1)


def test_historical_replay_is_explicit_and_unverified():
    config = build_instrument_backtest_config(
        "ES",
        {"tick_value": 12.5, "point_value": 50.0, "fee": 1.55},
        slippage_eta=0.1,
        historical_replay=True,
    )
    cost, fill = resolve_execution_assumptions(config)
    assert cost.round_trip_per_contract == pytest.approx(1.55)
    assert cost.version == LEGACY_COST_MODEL_VERSION
    assert cost.economically_verified is False
    assert fill.name == "historical"


def test_active_swiss_franc_contract_has_declared_economics():
    from src.core.apex import ApexPhaseSimulator

    config = build_instrument_backtest_config(
        "6S",
        ApexPhaseSimulator.INSTRUMENT_CONFIG["6S"],
        slippage_eta=0.1,
        historical_replay=True,
    )
    historical_cost, _ = resolve_execution_assumptions(config)
    corrected = build_instrument_backtest_config(
        "6S",
        ApexPhaseSimulator.INSTRUMENT_CONFIG["6S"],
        slippage_eta=0.1,
    )
    corrected_cost, _ = resolve_execution_assumptions(corrected)

    assert config["tick_size"] == pytest.approx(0.0001)
    assert config["point_value"] == pytest.approx(125000.0)
    assert historical_cost.round_trip_per_contract == pytest.approx(2.5)
    assert corrected_cost.round_trip_per_contract == pytest.approx(5.0)


def test_deploy_active_instrument_snapshot_has_cost_contracts():
    """The 32 active roots observed while deploying #1900 must resolve."""
    from src.core.apex import ApexPhaseSimulator

    active_roots = {
        "6A", "6B", "6C", "6J", "6S", "CL", "ES", "GC", "HG", "M2K",
        "M6A", "M6E", "MCL", "MES", "MGC", "MNG", "MNQ", "MYM", "NG",
        "NQ", "PL", "QM", "RTY", "SI", "UB", "YM", "ZB", "ZC", "ZF",
        "ZN", "ZS", "ZT",
    }

    assert active_roots <= set(ApexPhaseSimulator.INSTRUMENT_CONFIG)
