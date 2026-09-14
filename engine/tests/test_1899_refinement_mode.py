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
