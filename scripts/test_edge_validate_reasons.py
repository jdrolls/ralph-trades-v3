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
