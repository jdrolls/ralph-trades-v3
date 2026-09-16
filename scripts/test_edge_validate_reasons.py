"""#1936 structured edge-verdict receipt contracts."""
import contextlib
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edge_validate as ev  # noqa: E402


class Db:
    def __init__(self): self.calls = []
    def execute(self, sql, params=None): self.calls.append((str(sql), params)); return types.SimpleNamespace(rowcount=1)


def args(**kw):
    base = dict(min_oos_trades=20, ci_confidence=.95, ci_bootstrap=100,
                expectancy_bound_frac=.5, ci_seed=486)
    return types.SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize("values, expected, failed", [
    ((1.0, -0.1, 30, 2.0), "reject_ci_includes_zero", ["ci_includes_zero"]),
    ((1.0, 0.1, 30, -1.0), "reject_nonpositive_insample_expectancy", ["insample_expectancy_nonpositive"]),
    ((1.0, 0.1, 30, 4.0), "reject_expectancy_below_floor", ["expectancy_below_floor"]),
    ((1.0, 0.1, 3, 4.0), "defer_insufficient_oos_trades", ["insufficient_oos_trades"]),
])
def test_reason_receipt_retains_first_decisive_and_independent_failures(values, expected, failed):
    oos, ci, n, ins = values
    status, human, decisive, failed_conditions = ev.decide_edge_verdict_receipt(oos, ci, n, ins, 20, .5)
    result = {"winner_id": "w", "strategy_type": "orb", "instrument": "ES",
              "edge_status": status, "reason": human, "oos_expectancy": oos,
              "oos_ci_low": ci, "oos_trade_count": n, "is_appeal": False,
              "is_rescore": False, "edge_gate_version": "edge_validate/2.1",
              "edge_fill_model": "pessimistic+conservative_tp"}
    ev._receipt_fields(result, args=args(), insample_expectancy=ins,
                       decisive_reason=decisive, failed_conditions=failed_conditions)
    assert result["decisive_reason"] == expected
    assert set(failed).issubset(result["failed_conditions"])
    assert len(result["failed_conditions"]) == len(set(result["failed_conditions"]))


def test_receipt_insert_is_append_only_attempt_with_effective_config(monkeypatch):
    shim = types.ModuleType("sqlalchemy")
    shim.text = lambda x: x
    monkeypatch.setitem(sys.modules, "sqlalchemy", shim)
    db = Db()
    row = {"winner_id": "w", "attempt_kind": "appeal", "edge_status": "edge_rejected",
           "decisive_reason": "defer_appeal_not_ripe", "failed_conditions": ["appeal_not_ripe"],
           "reason": "appeal not ripe", "edge_gate_version": "edge_validate/2.1-appeal",
           "edge_fill_model": "pessimistic+conservative_tp", "scoring_fingerprint": "a" * 64,
           "gate_config": {"min_oos_trades": 20}, "data_context": {},
           "oos_expectancy": 1.0, "oos_ci_low": .1, "oos_trade_count": 30,
           "is_error_defer": False, "prior_verdict": "edge_rejected", "is_appeal": True,
           "appeal_consumed": False}
    # A non-consuming appeal is still a score attempt and must produce a receipt.
    assert ev.persist_result(db, row, dry_run=False) is False
    assert len(db.calls) == 1
    sql, params = db.calls[0]
    assert "INSERT INTO edge_verdict_receipts" in sql
    assert "winner_id" in sql and "failed_conditions" in sql
    assert params["kind"] == "appeal"


def _compute_args(**kw):
    return types.SimpleNamespace(**{
        "min_oos_trades": 20, "ci_confidence": .95, "ci_bootstrap": 100,
        "ci_seed": 486, "expectancy_bound_frac": .5, "tp_optimistic_fill": False,
        "appeal_ci_confidence": .975, **kw,
    })


def _winner(**kw):
    return {"id": "w", "strategy_type_id": "orb", "instrument_id": "ES.v.0",
            "parameters": {}, "discovery_data_end": "2026-01-01", **kw}


def test_compute_producer_defers_have_explicit_reason_codes(monkeypatch):
    cases = [
        ("boundary", _winner(discovery_data_end=None), None, "defer_discovery_boundary_missing"),
        ("backtest", _winner(), {"error": "missing bars"}, "defer_backtest_error"),
    ]
    for kind, winner, backtest, expected in cases:
        if kind == "backtest": monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: backtest)
        result = ev.compute_winner_verdict(winner, _compute_args(), .10)
        assert result["decisive_reason"] == expected
        assert result["attempt_kind"] == "validation"

    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"trades_df": object()})
    monkeypatch.setattr(ev, "_split_oos_insample_full", lambda *a, **k: (_ for _ in ()).throw(ValueError("split")))
    result = ev.compute_winner_verdict(_winner(), _compute_args(), .10)
    assert result["decisive_reason"] == "defer_split_error"

    monkeypatch.setattr(ev, "_split_oos_insample_full", lambda *a, **k: ([1.0], ["d"], [1.0], True, None, None))
    result = ev.compute_winner_verdict(_winner(), _compute_args(), .10)
    assert result["decisive_reason"] == "defer_bad_trade_mark"

    monkeypatch.setattr(ev, "_split_oos_insample_full", lambda *a, **k: ([1.0] * 20, ["d"] * 20, [1.0] * 20, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ci")))
    result = ev.compute_winner_verdict(_winner(), _compute_args(), .10)
    assert result["decisive_reason"] == "defer_ci_error"


@pytest.mark.parametrize("ci, ins, expected_status, expected_reason", [
    (None, 1.0, "discovered", "defer_oos_metrics_missing"),
    (.1, 1.0, "discovered", "defer_insufficient_oos_trades"),
    (.1, None, "discovered", "defer_insample_expectancy_missing"),
    (-.1, 1.0, "edge_rejected", "reject_ci_includes_zero"),
    (.1, -1.0, "edge_rejected", "reject_nonpositive_insample_expectancy"),
    (.1, 4.0, "edge_rejected", "reject_expectancy_below_floor"),
    (.1, 1.0, "edge_validated", "pass_edge_generalizes"),
])
def test_compute_producer_records_each_gate_reason(monkeypatch, ci, ins, expected_status, expected_reason):
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"trades_df": object(), "daily_regime": None})
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda *a, **k: ([1.0] * 30, ["d"] * 30, ([ins] * 30 if ins is not None else []), False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda *a, **k: (1.0, ci, 30))
    monkeypatch.setattr(ev, "evaluate_regime_anomaly", lambda *a, **k: (False, None, False))
    n = 3 if expected_reason == "defer_insufficient_oos_trades" else 30
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda *a, **k: (1.0, ci, n))
    result = ev.compute_winner_verdict(_winner(), _compute_args(), .10)
    assert result["edge_status"] == expected_status
    assert result["decisive_reason"] == expected_reason


def test_regime_appeal_and_worker_paths_keep_explicit_metadata(monkeypatch):
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"trades_df": object(), "daily_regime": None})
    monkeypatch.setattr(ev, "_split_oos_insample_full",
                        lambda *a, **k: ([1.0] * 30, ["d"] * 30, [1.0] * 30, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda *a, **k: (1.0, .1, 30))
    monkeypatch.setattr(ev, "evaluate_regime_anomaly", lambda *a, **k: (True, "anomaly", False))
    result = ev.compute_winner_verdict(_winner(), _compute_args(), .10)
    assert result["decisive_reason"] == "defer_regime_anomalous"

    rejected = _winner(edge_status="edge_rejected", edge_first_oos_n=30)
    monkeypatch.setattr(ev, "evaluate_regime_anomaly", lambda *a, **k: (False, None, False))
    result = ev.compute_winner_verdict(rejected, _compute_args(), .10)
    assert result["attempt_kind"] == "appeal"
    assert result["decisive_reason"] == "defer_appeal_not_ripe"
    assert result["appeal_consumed"] is False

    result = ev.compute_winner_verdict({**rejected, "edge_first_oos_n": 15}, _compute_args(), .10)
    assert result["appeal_consumed"] is True
    assert result["attempt_kind"] == "appeal"

    worker = ev._compute_error_defer(_winner(), RuntimeError("worker"), _compute_args())
    assert worker["decisive_reason"] == "defer_backtest_error"
    assert worker["gate_config"]["min_oos_trades"] == 20
    assert len(worker["scoring_fingerprint"]) == 64


def test_regime_hold_retains_independent_statistical_failures(monkeypatch):
    monkeypatch.setattr(ev, "run_full_backtest", lambda *a, **k: {"trades_df": object()})
    monkeypatch.setattr(ev, "_split_oos_insample_full", lambda *a, **k: ([-1.] * 30, ["d"] * 30, [4.] * 30, False, None, None))
    monkeypatch.setattr(ev, "compute_expectancy_ci", lambda *a, **k: (-1., -2., 30))
    monkeypatch.setattr(ev, "evaluate_regime_anomaly", lambda *a, **k: (True, "hold", False))
    r = ev.compute_winner_verdict(_winner(), _compute_args(), .1)
    assert r["decisive_reason"] == "defer_regime_anomalous"
    assert set(r["failed_conditions"]) == {"regime_anomalous", "ci_includes_zero", "oos_expectancy_nonpositive", "expectancy_below_floor"}


def test_attempt_config_records_actual_appeal_bar_and_slippage():
    winner = _winner(edge_status="edge_rejected", discovery_data_end=None)
    r = ev.compute_winner_verdict(winner, _compute_args(min_oos_trades=1), .17)
    crash = ev._compute_error_defer(winner, RuntimeError("crash"), _compute_args(min_oos_trades=1), .17)
    assert r["gate_config"] == crash["gate_config"]
    assert r["gate_config"]["ci_confidence"] == .975
    assert r["gate_config"]["min_oos_trades"] == ev.HARD_MIN_OOS_TRADES
    assert r["gate_config"]["slippage_eta"] == .17
    assert crash["edge_gate_version"] == ev.EDGE_GATE_VERSION_APPEAL


def test_fingerprint_changes_with_strategy_and_lock_but_not_docs(tmp_path, monkeypatch):
    paths = ["scripts/edge_validate.py", "engine/src/core/apex.py", "engine/src/config.py", "engine/requirements.lock"]
    paths += [f"engine/src/{d}/sample.py" for d in ("backtest", "strategies", "data", "utils")]
    for rel in paths:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("initial")
    monkeypatch.setattr(ev, "__file__", str(tmp_path / paths[0]))
    def fingerprint():
        ev._scoring_source_fingerprint.cache_clear()
        return ev._scoring_source_fingerprint()
    try:
        first = fingerprint()
        (tmp_path / "README.md").write_text("documentation edit")
        assert fingerprint() == first
        (tmp_path / "engine/src/strategies/sample.py").write_text("new strategy semantics")
        second = fingerprint()
        assert second != first
        (tmp_path / "engine/requirements.lock").write_text("new numerical dependency")
        assert fingerprint() != second
        (tmp_path / "engine/src/core/apex.py").unlink()
        with pytest.raises(FileNotFoundError):
            fingerprint()
    finally:
        ev._scoring_source_fingerprint.cache_clear()


def test_weekly_revalidation_is_labeled_rescore_and_retains_oos_window():
    result = {"is_appeal": False, "is_rescore": False, "prior_verdict": "edge_validated",
              "edge_oos_start": "2026-09-01", "edge_oos_end": "2026-09-10", "data_context": {}}
    ev._receipt_fields(result, decisive_reason="pass_edge_generalizes", failed_conditions=[])
    assert result["attempt_kind"] == "rescore"
    assert result["data_context"]["edge_oos_end"] == "2026-09-10"
