"""Tests for issue #848 (C2 follow-up): the refinement loop must apply the same
Walk-Forward Validation (OOS holdout) gate the discovery loop does.

Before #848 the refinement loop (``run_refinement_loop``):
  * called ``run_backtest`` WITHOUT ``holdout_boundary`` -> refined params were
    re-optimized over the FULL window, including the WFV holdout; and
  * wrote ``status='validated'`` / ``refined_run_id`` WITHOUT ever running
    ``walk_forward_validate`` -> refinement could not fail WFV.

Net: a refined winner could get its params selected on the holdout with no OOS
re-validation — the same leakage class #828 fixed for the discovery path, on the
secondary refinement path.

These tests pin the fixed contract:
  1. ``_refinement_wfv_gate`` is fail-closed and mirrors the discovery gate:
       - WFV disabled                 -> promote  (legacy, unconditional)
       - no valid refined result      -> DO NOT promote (nothing to validate)
       - WFV enabled + best params    -> promote iff walk_forward_validate passes
  2. The gate calls ``walk_forward_validate`` with the actual refined BEST params.
  3. STRUCTURAL: the refinement loop threads ``holdout_boundary`` into its
     ``run_backtest`` call and gates ``status='validated'`` / ``refined_run_id``
     on the gate verdict (guards against a refactor silently dropping either).

Pollution-immune: no DB, no network. The engine instance is built via
``RalphEngine.__new__`` (skips __init__/DB) with fake settings, exactly like
``test_828_wfv_fail_closed.py``.
"""
from __future__ import annotations

import inspect
import types

import src.main as main_mod
from src.main import RalphEngine


ST = {"id": "st-1", "name": "trend_mtf", "parameter_schema": {}}
INST = {"id": "inst-1", "symbol": "MES"}
BEST_PARAMS = {"base_timeframe": "15m", "ema_fast": 9, "ema_slow": 21}


def _fake_settings(**overrides):
    s = types.SimpleNamespace(
        ralph_wfv_enabled=True,
        ralph_wfv_exclude_holdout_from_selection=True,
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _engine(**settings_overrides):
    eng = RalphEngine.__new__(RalphEngine)
    eng.settings = _fake_settings(**settings_overrides)
    return eng


# ---------------------------------------------------------------------------
# 1. Gate verdict matrix
# ---------------------------------------------------------------------------
def test_gate_wfv_disabled_promotes_unconditionally():
    """Legacy behavior: WFV off -> promote, and WFV must NOT be invoked."""
    eng = _engine(ralph_wfv_enabled=False)
    called = {"n": 0}

    def _wfv(*a, **k):
        called["n"] += 1
        return False, {"reason": "should_not_run"}

    eng.walk_forward_validate = _wfv
    promote, info = eng._refinement_wfv_gate(ST, INST, BEST_PARAMS)
    assert promote is True
    assert info["reason"] == "wfv_disabled"
    assert called["n"] == 0  # gate short-circuits before running WFV


def test_gate_no_refined_result_fails_closed():
    """best_params is None (no grid point produced a valid backtest) -> do NOT
    promote, even though WFV would 'pass' — there is nothing to validate."""
    eng = _engine()
    eng.walk_forward_validate = lambda *a, **k: (True, {"reason": "would_pass"})
    promote, info = eng._refinement_wfv_gate(ST, INST, None)
    assert promote is False
    assert info["reason"] == "no_refined_result"


def test_gate_no_refined_result_fails_closed_even_when_wfv_disabled():
    """The no-refined-result guard is unconditional: with WFV DISABLED and no
    valid grid backtest, still do NOT mint 'validated' — nothing was refined.
    Pins the check ordering (None-check precedes the wfv_disabled short-circuit)."""
    eng = _engine(ralph_wfv_enabled=False)
    promote, info = eng._refinement_wfv_gate(ST, INST, None)
    assert promote is False
    assert info["reason"] == "no_refined_result"


def test_gate_wfv_pass_promotes():
    eng = _engine()
    eng.walk_forward_validate = lambda *a, **k: (True, {"reason": "ok", "oos_pf": 1.4})
    promote, info = eng._refinement_wfv_gate(ST, INST, BEST_PARAMS)
    assert promote is True
    assert info["oos_pf"] == 1.4


def test_gate_wfv_fail_blocks_promotion():
    eng = _engine()
    eng.walk_forward_validate = lambda *a, **k: (
        False,
        {"reason": "too_few_oos_trades", "oos_trades": 2},
    )
    promote, info = eng._refinement_wfv_gate(ST, INST, BEST_PARAMS)
    assert promote is False
    assert info["reason"] == "too_few_oos_trades"


# ---------------------------------------------------------------------------
# 2. The gate forwards the REFINED best params (not something else)
# ---------------------------------------------------------------------------
def test_gate_passes_refined_best_params_to_wfv():
    eng = _engine()
    seen = {}

    def _wfv(strategy_type, instrument, params):
        seen["strategy_type"] = strategy_type
        seen["instrument"] = instrument
        seen["params"] = params
        return True, {}

    eng.walk_forward_validate = _wfv
    eng._refinement_wfv_gate(ST, INST, BEST_PARAMS)
    assert seen["params"] is BEST_PARAMS  # exact refined winner, not the grid seed
    assert seen["strategy_type"] is ST
    assert seen["instrument"] is INST


# ---------------------------------------------------------------------------
# 3. Structural pins on run_refinement_loop (reachability of the fix)
# ---------------------------------------------------------------------------
def test_refinement_loop_threads_holdout_boundary_into_run_backtest():
    """The refinement run_backtest call must pass holdout_boundary, computed once
    per winner and gated on the same two flags the discovery loop uses. Guards a
    refactor from silently reverting to full-window (leaky) refinement scoring."""
    src = inspect.getsource(RalphEngine.run_refinement_loop)
    # boundary computed once per winner, gated on both flags
    assert "self.settings.ralph_wfv_enabled" in src
    assert "ralph_wfv_exclude_holdout_from_selection" in src
    assert "self._compute_holdout_boundary(" in src
    # threaded into the grid backtest
    assert "holdout_boundary=holdout_boundary" in src


def test_refinement_loop_gates_promotion_on_wfv():
    """status='validated' and refined_run_id must be written only via the gate
    verdict — not unconditionally as before #848."""
    src = inspect.getsource(RalphEngine.run_refinement_loop)
    assert "_refinement_wfv_gate(" in src
    assert "if refined_promote:" in src
    # 'validated' promotion + refined_run_id must live UNDER the gate branch, not
    # in the unconditional update_data literal as before #848.
    assert 'update_data["status"] = "validated"' in src
    assert 'update_data["refined_run_id"] = best_run_id' in src
    gate_idx = src.index("if refined_promote:")
    validated_idx = src.index('update_data["status"] = "validated"')
    assert gate_idx < validated_idx, "status='validated' must be gated by refined_promote"
    # and the OLD unconditional dict-literal promotion must be gone
    assert '"status": "validated"' not in src, "promotion must not be unconditional"
