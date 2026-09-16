#!/usr/bin/env python3
"""Unit checks for audit_winner_edge_inventory.py (no database required)."""
import ast
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_winner_edge_inventory as audit


def row(**overrides):
    value = {
        "winner_id": "w1", "run_id": "r1", "created_at": None,
        "status": "validated", "winner_mode": "eval", "strategy_type_id": "trend",
        "instrument_id": "NQ", "base_timeframe": "1m", "parameters": {"p": 1},
        "edge_status": "edge_validated", "edge_validated_at": datetime(2026, 9, 1),
        "edge_scored_at": datetime(2026, 9, 1, tzinfo=timezone.utc),
        "edge_gate_version": audit.CURRENT_GATE, "edge_fill_model": "model",
        "oos_trade_count": 100, "oos_expectancy": 5.0, "oos_ci_low": 1.0,
        "edge_appeal_count": 0, "edge_appeal_outcome": None,
        "mode_matched_run": True, "optimization_mode": "eval",
    }
    value.update(overrides)
    return value


def test_inventory_flags_match_canonical_checks():
    assert audit.inventory_flags(row()) == []
    flags = audit.inventory_flags(row(status="archived", winner_mode=None,
                                      mode_matched_run=False, optimization_mode=None, parameters={},
                                      instrument_id=None, edge_status="discovered",
                                      edge_validated_at=None))
    assert flags == [
        "archived", "missing_or_invalid_winner_mode", "missing_current_edge_validation",
        "missing_or_invalid_winner_parameters", "missing_strategy_or_instrument",
    ]
    assert "run_mode_mismatch_or_missing" in audit.inventory_flags(
        row(optimization_mode="pa")
    )


def test_inventory_flags_stay_in_parity_with_canonical_classifier():
    """Execute the canonical pure helpers without importing engine dependencies."""
    source = (Path(__file__).parent / "evaluation_publisher.py").read_text()
    tree = ast.parse(source)
    wanted = {"_mapping", "classify_inventory"}
    functions = [node for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name in wanted]
    namespace = {"Mapping": __import__("typing").Mapping,
                 "Sequence": __import__("typing").Sequence,
                 "Any": __import__("typing").Any}
    module = ast.Module(body=functions, type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "evaluation_publisher.py", "exec"), namespace)
    rows = [
        row(),
        row(winner_id="w2", status="archived", winner_mode=None,
            optimization_mode=None, mode_matched_run=False, parameters={},
            instrument_id=None, edge_status="discovered", edge_validated_at=None),
        row(winner_id="w3", optimization_mode="pa"),
    ]
    _, canonical_excluded = namespace["classify_inventory"](rows)
    canonical = {item["winner_id"]: item["reasons"] for item in canonical_excluded}
    mirrored = {item["winner_id"]: audit.inventory_flags(item) for item in rows
                if audit.inventory_flags(item)}
    assert mirrored == canonical


def test_evidence_class_does_not_invent_missing_reason():
    assert audit.evidence_class(row(edge_status="edge_rejected", oos_expectancy=-1,
                                    oos_ci_low=-2)) == "rejected_nonpositive_oos_expectancy"
    assert audit.evidence_class(row(edge_status="edge_rejected", oos_expectancy=2,
                                    oos_ci_low=-1)) == "rejected_positive_expectancy_ci_includes_zero"
    assert audit.evidence_class(row(edge_status="edge_rejected", oos_expectancy=2,
                                    oos_ci_low=1)) == \
        "rejected_positive_ci_baseline_or_retention_unrecoverable"
    assert audit.evidence_class(row(edge_status="discovered", oos_trade_count=12)) == \
        "deferred_insufficient_oos_trades"
    assert audit.evidence_class(row(edge_status="discovered", oos_trade_count=25)) == \
        "deferred_reason_unrecoverable_from_persisted_columns"


def test_report_reconciles_every_row_once():
    rows = [row(), row(winner_id="w2", edge_status="edge_rejected",
                       edge_validated_at=None, oos_expectancy=-1, oos_ci_low=-2)]
    report = audit.build_report(rows, datetime(2026, 9, 15, tzinfo=timezone.utc))
    assert report["inventory_count"] == 2
    assert sum(item["count"] for item in report["inventory_outcomes"]) == 2
    assert sum(item["count"] for item in report["evidence_classes"]) == 2
    assert len(report["row_classifications"]) == 2


if __name__ == "__main__":
    test_inventory_flags_match_canonical_checks()
    test_inventory_flags_stay_in_parity_with_canonical_classifier()
    test_evidence_class_does_not_invent_missing_reason()
    test_report_reconciles_every_row_once()
    print("PASS: audit_winner_edge_inventory")
