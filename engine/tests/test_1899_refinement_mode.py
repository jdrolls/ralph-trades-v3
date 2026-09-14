"""Regression coverage for #1899 mixed-mode refinement publication."""

import inspect

import pytest

from src.main import RalphEngine


def test_refinement_mode_binding_updates_mode_and_objective_together(monkeypatch):
    engine = RalphEngine.__new__(RalphEngine)
    engine.mode = "eval"
    engine._research_objective_identity = "eval-objective"
    monkeypatch.setattr(
        engine,
        "_objective_identity_for_mode",
        lambda mode: f"objective:{mode}",
    )

    engine._bind_refinement_mode("pa")

    assert engine.mode == "pa"
    assert engine._research_objective_identity == "objective:pa"


def test_refinement_claim_is_mode_typed_and_bound_before_backtesting():
    source = inspect.getsource(RalphEngine.run_refinement_loop)

    assert "w.winner_mode IN ('eval', 'pa')" in source
    assert "r.optimization_mode = w.winner_mode" in source
    bind = source.index('self._bind_refinement_mode(winner["winner_mode"])')
    backtest = source.index("self.run_backtest(")
    assert bind < backtest


def test_unknown_refinement_mode_is_rejected():
    engine = RalphEngine.__new__(RalphEngine)
    engine._research_metric_version = "metric-v1"
    with pytest.raises(ValueError, match="unsupported refinement mode"):
        engine._objective_identity_for_mode("legacy")


def test_pa_refinement_never_falls_back_to_sharpe_without_trades():
    source = inspect.getsource(RalphEngine.run_refinement_loop)

    no_trades = source.index('if self.mode == "pa":', source.index("else:"))
    fallback = source.index('score = result.get("sharpe_ratio", 0)', no_trades)
    assert source.index("continue", no_trades) < fallback


def test_pa_refinement_without_economic_result_is_not_completed():
    source = inspect.getsource(RalphEngine.run_refinement_loop)

    guard = source.index(
        'if self.mode == "pa" and (not results or best_params is None):'
    )
    skipped = source.index('{"refinement_status": "skipped"}', guard)
    analysis = source.index("optimizer.analyze_results", guard)
    assert guard < skipped < analysis
