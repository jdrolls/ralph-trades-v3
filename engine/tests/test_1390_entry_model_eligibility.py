"""Eligibility decision and entry-model provenance tests for #1390."""

import importlib.util
from pathlib import Path

import pytest

from src.backtest.session_entry_model import (
    ENTRY_MODEL_CALENDAR_DAY,
    ENTRY_MODEL_TRADING_DAY,
    entry_model_to_trading_day_entries,
    resolve_entry_model,
)


_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "trading_day_entry_eligibility.py"
_SPEC = importlib.util.spec_from_file_location("trading_day_entry_eligibility", _SCRIPT_PATH)
eligibility = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(eligibility)


def _cell(**overrides):
    cell = {
        "status": "ok",
        "cell_id": "ES:orb:one",
        "instrument": "ES",
        "strategy": "orb",
        "contract_sizes": [1.0],
        "max_dd_old": 100.0,
        "max_dd_new": 105.0,
        "net_profit_delta_pct": 1.0,
        "new_globex_entry_trades": 1,
        "bench_count": 0,
        "live_sessions": [{
            "trailing_drawdown": 1000.0,
            "globex_reachable": False,
        }],
    }
    cell.update(overrides)
    return cell


def _verdict(*cells, budget=10.0):
    return eligibility.evaluate_cells(list(cells), budget)[0]["verdict"]


def test_gate_a_passes_when_model_reduces_drawdown():
    result = eligibility.evaluate_cell(_cell(max_dd_old=100.0, max_dd_new=50.0), 10.0)
    assert result["dd_increase_usd"] == -50.0
    assert result["failure"] is None


def test_gate_a_rejects_above_budget_and_accepts_exact_budget_boundary():
    # $101 extra drawdown against $1,000 cushion consumes 10.1%.
    assert _verdict(_cell(max_dd_new=201.0)) == "rejected_dd_headroom"
    # $100 extra drawdown consumes exactly 10%, which is allowed.
    assert _verdict(_cell(max_dd_new=200.0)) == "admitted"


def test_gate_b_rejects_negative_profit_and_accepts_zero():
    assert _verdict(_cell(net_profit_delta_pct=-0.01)) == "rejected_profit_regression"
    assert _verdict(_cell(net_profit_delta_pct=0.0)) == "admitted"


def test_missing_cushion_fails_closed_not_admitted():
    cell = _cell(live_sessions=[{"trailing_drawdown": None, "globex_reachable": False}])
    assert _verdict(cell) == "rejected_no_cushion"


def test_bench_only_cell_level_cushion_reaches_drawdown_gate():
    cell = _cell(
        cell_id="NQ:stoch_pop:bench-only",
        instrument="NQ",
        strategy="stoch_pop",
        live_sessions=[],
        bench_count=8,
        cushion_usd=2000.0,
        max_dd_old=0.0,
        max_dd_new=9917.3,
        net_profit_delta_pct=22.6,
    )
    decision = eligibility.evaluate_cell(cell, 10.0)
    assert decision["cushion_usd"] == 2000.0
    assert decision["headroom_consumed_pct"] == pytest.approx(495.865)
    assert _verdict(cell) == "rejected_dd_headroom"


def test_null_cell_level_cushion_fails_closed_when_no_live_tier_exists():
    cell = _cell(live_sessions=[], cushion_usd=None)
    assert _verdict(cell) == "rejected_no_cushion"


def test_cell_level_cushion_overrides_live_session_and_legacy_fallback_remains():
    cell = _cell(
        cushion_usd=2000.0,
        max_dd_old=100.0,
        max_dd_new=150.0,
        live_sessions=[{"trailing_drawdown": 100.0, "globex_reachable": False}],
    )
    assert eligibility.evaluate_cell(cell, 10.0)["cushion_usd"] == 2000.0
    assert _verdict(cell) == "admitted"

    legacy_cell = dict(cell)
    del legacy_cell["cushion_usd"]
    assert eligibility.evaluate_cell(legacy_cell, 10.0)["cushion_usd"] == 100.0
    assert _verdict(legacy_cell) == "rejected_dd_headroom"


def test_verdict_precedence_prefers_missing_cushion_over_dd_failure():
    no_cushion = _cell(live_sessions=[{"trailing_drawdown": None, "globex_reachable": False}])
    dd_failure = _cell(cell_id="ES:orb:two", max_dd_new=300.0)
    assert _verdict(no_cushion, dd_failure) == "rejected_no_cushion"


def test_worst_case_aggregation_does_not_admit_pair_with_one_failure():
    passing = _cell()
    failing = _cell(cell_id="ES:orb:two", net_profit_delta_pct=-1.0)
    assert _verdict(passing, failing) == "rejected_profit_regression"


def test_no_effect_when_every_cell_has_no_new_globex_entries():
    assert _verdict(_cell(new_globex_entry_trades=0), _cell(
        cell_id="ES:orb:two", new_globex_entry_trades=0, net_profit_delta_pct=-2.0
    )) == "no_effect"


def test_zero_input_is_hard_error():
    with pytest.raises(ValueError, match="zero cells"):
        eligibility.evaluate_cells([])


def test_unknown_entry_model_is_rejected():
    with pytest.raises(ValueError, match="unknown entry model"):
        entry_model_to_trading_day_entries("unknown")


def test_resolve_entry_model_only_selects_trading_day_for_admission():
    key = ("ES", "orb")
    assert resolve_entry_model(*key, {key: "admitted"}) == ENTRY_MODEL_TRADING_DAY
    for verdict in (
        "rejected_dd_headroom",
        "rejected_profit_regression",
        "rejected_no_cushion",
        "no_effect",
    ):
        assert resolve_entry_model(*key, {key: verdict}) == ENTRY_MODEL_CALENDAR_DAY
