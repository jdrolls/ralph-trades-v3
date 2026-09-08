"""Focused regression tests for issue #1687 robustness alignment."""
from __future__ import annotations

import types

import pandas as pd
import pytest
from skopt.space import Integer

import src.main as main_mod
from src.main import RalphEngine


ST = {"id": "orb", "parameter_schema": {}}
INST = {"id": "ES"}


def _stub(params_schema=None, run_backtest=None):
    stub = types.SimpleNamespace(
        optimizer=types.SimpleNamespace(parameter_schema=params_schema or {}),
        settings=types.SimpleNamespace(
            ralph_apex_account_size=50_000,
            ralph_apex_drawdown_type="eod",
        ),
    )
    stub._jitter_params = RalphEngine._jitter_params.__get__(stub)
    stub.run_robust_backtest = RalphEngine.run_robust_backtest.__get__(stub)
    if run_backtest is not None:
        stub.run_backtest = run_backtest
    return stub


def _result(sharpe=1.0, profit=100.0, trades=True):
    return {
        "sharpe_ratio": sharpe,
        "net_profit": profit,
        "trades": pd.DataFrame({"Profit": [1.0]}) if trades else pd.DataFrame(),
    }


def test_jitter_clamps_integer_to_schema_max():
    stub = _stub({"period": {"type": "int", "min": 1, "max": 10}})
    up, down, keys = stub._jitter_params({"period": 10}, stub.optimizer.parameter_schema)
    assert keys == ["period"]
    assert up["period"] == 10
    assert down["period"] == 9


def test_jitter_clamps_to_effective_optimizer_bounds(monkeypatch):
    schema = {"tp_ticks": {"type": "int", "min": 4, "max": 200}}
    stub = _stub(schema)
    stub.optimizer.space = [Integer(20, 80, name="tp_ticks")]
    calls = []

    def run(*args, **kwargs):
        calls.append(args[2])
        return _result()

    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", lambda *a, **k: {"v5_score": 1.0})
    stub.run_backtest = run
    stub.run_robust_backtest(ST, INST, {"tp_ticks": 80}, base_result=_result())

    assert calls[0]["tp_ticks"] == 80
    assert calls[1]["tp_ticks"] == 76
    assert all(20 <= call["tp_ticks"] <= 80 for call in calls)


def test_jitter_skips_fixed_categorical_and_non_numeric_values():
    schema = {
        "categorical": {"type": "categorical"},
        "fixed": {"fixed": True},
    }
    stub = _stub(schema)
    up, down, keys = stub._jitter_params(
        {
            "contract_size": 2.0,
            "flag": True,
            "label": "x",
            "categorical": 2,
            "fixed": 3,
            "period": 10,
        },
        schema,
    )
    assert keys == ["period"]
    assert up["contract_size"] == down["contract_size"] == 2.0


def test_jitter_skips_when_both_sides_collapse_at_bound():
    stub = _stub({"period": {"type": "int", "min": 10, "max": 10}})
    _, _, keys = stub._jitter_params({"period": 10}, stub.optimizer.parameter_schema)
    assert keys == []


def test_base_is_reused_and_metrics_remain_separate(monkeypatch):
    calls = []
    base = _result(2.0, 200.0)

    def run(*args, **kwargs):
        calls.append(args[2])
        return _result(1.0, 100.0)

    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", lambda *a, **k: {"v5_score": 10.0})
    result = _stub(run_backtest=run).run_robust_backtest(
        ST, INST, {"period": 10}, base_result=base
    )
    assert len(calls) == 2
    assert result["sharpe_ratio"] == 2.0
    assert result["net_profit"] == 200.0
    assert result["robust"]["sharpe"] == pytest.approx(4 / 3)
    assert result["robust"]["net_profit"] == pytest.approx(400 / 3)


def test_failed_variant_is_excluded(monkeypatch):
    count = 0

    def run(*args, **kwargs):
        nonlocal count
        count += 1
        return None if count == 2 else _result(3.0, 300.0)

    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", lambda *a, **k: {"v5_score": 9.0})
    result = _stub(run_backtest=run).run_robust_backtest(
        ST, INST, {"period": 10}, base_result=_result(3.0, 300.0)
    )
    assert result["robust"]["variants_failed"] == 1
    assert result["robust"]["variants_evaluated"] == 1
    assert "robust_v5_score" in result


def test_all_variants_failed(monkeypatch):
    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", lambda *a, **k: {"v5_score": 9.0})
    result = _stub(run_backtest=lambda *a, **k: None).run_robust_backtest(
        ST, INST, {"period": 10}, base_result=_result()
    )
    assert result["robust"]["variants_evaluated"] == 0
    assert result["robust"]["variants_failed"] == 2
    assert result["robust_v5_score"] is None


def test_zero_trade_variant_contributes_zero_without_failure(monkeypatch):
    def run(*args, **kwargs):
        return _result(trades=False)

    monkeypatch.setattr(main_mod, "evaluate_strategy_v5", lambda *a, **k: {"v5_score": 10.0})
    result = _stub(run_backtest=run).run_robust_backtest(
        ST, INST, {"period": 10}, base_result=_result(trades=True)
    )
    assert result["robust"]["variants_failed"] == 0
    assert result["robust"]["v5_score"] == pytest.approx(10 / 3)


@pytest.mark.parametrize(
    "evaluated,base,robust,expected,has_discount",
    [(2, 100, 20, 20, True), (2, 100, 120, 100, True), (0, 100, 20, 100, False), (2, 0, 20, 100, False)],
)
def test_plateau_discount_policy(evaluated, base, robust, expected, has_discount):
    result = {
        "optimization_score": 100.0,
        "robust": {
            "variants_evaluated": evaluated,
            "base_v5_score": base,
            "v5_score": robust,
        },
    }
    stub = types.SimpleNamespace()
    stub._apply_robustness_discount = RalphEngine._apply_robustness_discount.__get__(stub)
    stub._apply_robustness_discount(result)
    assert result["optimization_score"] == expected
    assert ("robustness_discount_applied" in result) is has_discount
