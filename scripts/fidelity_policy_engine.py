#!/usr/bin/env python3
"""Deterministic, default-block execution-fidelity policy engine."""
from __future__ import annotations

import copy
import re
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import text


_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from execution_fidelity_evidence import canonical_json, content_hash  # noqa: E402


ACTIONABLE_CATEGORIES = frozenset({
    "F_COPY_TRADE_PNL_DIVERGENCE",
    "F_BUG_PHANTOM_TRADES",
    "F_BUG_DIRECTION_MISMATCH",
    "F_BUG_EXTRA_TRADES",
    "F_BUG_PHANTOM_DB_FILL",
    "F_BUG_RACE_FILL_MISS",
    "F_BUG_ACCOUNT_COLLISION",
})
ALL_BOUNDARIES = frozenset({
    "no_counterfactual_signal",
    "signal_not_emitted",
    "expected_gate_block",
    "order_not_sent",
    "broker_not_filled",
    "fill_not_reconciled",
    "fidelity_failed",
    "unknown",
})
NON_DEFECT_BOUNDARIES = frozenset({
    "no_counterfactual_signal",
    "expected_gate_block",
    "unknown",
})
VERDICT_CONFIDENCE = frozenset({"high", "medium", "low", "none"})
VERDICT_KEYS = frozenset({
    "valid",
    "actionable",
    "boundary",
    "root_cause",
    "cited_evidence",
    "blocking_uncertainties",
    "confidence",
})


def _well_formed(
    bundle: Any,
    evaluator_verdict: Any,
    calibration_state: Any,
    actionable_categories: Any,
) -> bool:
    if not isinstance(bundle, dict):
        return False
    if not {"confidence", "evidence_gap_flags", "category"}.issubset(bundle):
        return False
    if not isinstance(bundle["confidence"], str) or not isinstance(bundle["category"], str):
        return False
    gaps = bundle["evidence_gap_flags"]
    if not isinstance(gaps, list) or any(not isinstance(flag, str) for flag in gaps):
        return False
    if not isinstance(evaluator_verdict, dict) or set(evaluator_verdict) != VERDICT_KEYS:
        return False
    if type(evaluator_verdict["valid"]) is not bool or type(evaluator_verdict["actionable"]) is not bool:
        return False
    if evaluator_verdict["boundary"] not in ALL_BOUNDARIES:
        return False
    if not isinstance(evaluator_verdict["root_cause"], str):
        return False
    for key in ("cited_evidence", "blocking_uncertainties"):
        value = evaluator_verdict[key]
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            return False
    if evaluator_verdict["confidence"] not in VERDICT_CONFIDENCE:
        return False
    if not isinstance(calibration_state, str):
        return False
    if not isinstance(actionable_categories, frozenset):
        return False
    return all(isinstance(category, str) for category in actionable_categories)


def _blocked_malformed() -> dict[str, Any]:
    return {
        "decision": "block",
        "reasons": ["malformed_input"],
        "evidence": {
            "bundle": {},
            "evaluator_verdict": {},
            "calibration_state": "unknown",
            "actionable_categories": [],
        },
    }


def decide(
    *,
    bundle: dict,
    evaluator_verdict: dict,
    calibration_state: str,
    actionable_categories: frozenset[str] | None = None,
) -> dict:
    """Approve only when every independent gate is explicitly green."""
    categories = ACTIONABLE_CATEGORIES if actionable_categories is None else actionable_categories
    try:
        if not _well_formed(bundle, evaluator_verdict, calibration_state, categories):
            return _blocked_malformed()

        reasons: list[str] = []
        if bundle["confidence"] != "high":
            reasons.append("confidence_not_high")
        if bundle["evidence_gap_flags"] != []:
            reasons.append("evidence_gaps_present")
        if bundle["category"] not in categories:
            reasons.append("category_not_actionable")
        if evaluator_verdict["valid"] is not True:
            reasons.append("evaluator_not_valid")
        if evaluator_verdict["actionable"] is not True:
            reasons.append("evaluator_not_actionable")
        if evaluator_verdict["blocking_uncertainties"] != []:
            reasons.append("evaluator_blocking_uncertainties")
        if evaluator_verdict["boundary"] in NON_DEFECT_BOUNDARIES:
            reasons.append("non_defect_boundary")
        if calibration_state != "calibrated":
            reasons.append("evaluator_not_calibrated")

        evidence = {
            "bundle": {
                "category": bundle["category"],
                "confidence": bundle["confidence"],
                "evidence_gap_flags": copy.deepcopy(bundle["evidence_gap_flags"]),
            },
            "evaluator_verdict": copy.deepcopy(evaluator_verdict),
            "calibration_state": calibration_state,
            "actionable_categories": sorted(categories),
        }
        return {
            "decision": "approve" if not reasons else "block",
            "reasons": reasons,
            "evidence": evidence,
        }
    except Exception:
        return _blocked_malformed()


def record_decision(db, bundle_hash: str, decision_dict: dict) -> tuple[str, bool]:
    """Append one content-addressed policy receipt in one transaction."""
    if not isinstance(bundle_hash, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", bundle_hash) is None:
        raise ValueError("bundle_hash must be a sha256 content address")
    if not isinstance(decision_dict, dict):
        raise ValueError("decision must be an object")
    if decision_dict.get("decision") not in {"approve", "block"}:
        raise ValueError("unknown decision")
    reasons = decision_dict.get("reasons")
    evidence = decision_dict.get("evidence")
    if not isinstance(reasons, list) or any(not isinstance(reason, str) for reason in reasons):
        raise ValueError("decision reasons must be an array of strings")
    if not isinstance(evidence, dict):
        raise ValueError("decision evidence must be an object")
    evaluator_verdict = evidence.get("evaluator_verdict")
    calibration_state = evidence.get("calibration_state")
    if not isinstance(evaluator_verdict, dict) or not isinstance(calibration_state, str):
        raise ValueError("decision evidence lacks evaluator verdict or calibration state")

    receipt = {"bundle_hash": bundle_hash, **copy.deepcopy(decision_dict)}
    decision_hash = content_hash(receipt)
    params = {
        "decision_hash": decision_hash,
        "bundle_hash": bundle_hash,
        "decision": receipt["decision"],
        "reasons": canonical_json(receipt["reasons"]),
        "evaluator_verdict": canonical_json(evaluator_verdict),
        "calibration_state": calibration_state,
        "evidence": canonical_json(receipt["evidence"]),
    }
    statement = text("""
        INSERT INTO fidelity_policy_decisions (
            decision_hash, bundle_hash, decision, reasons, evaluator_verdict,
            calibration_state, evidence
        ) VALUES (
            :decision_hash, :bundle_hash, :decision, CAST(:reasons AS jsonb),
            CAST(:evaluator_verdict AS jsonb), :calibration_state, CAST(:evidence AS jsonb)
        ) ON CONFLICT (decision_hash) DO NOTHING
    """)
    if db.in_transaction():
        result = db.execute(statement, params)
    else:
        with db.begin():
            result = db.execute(statement, params)
    return decision_hash, bool(result.rowcount)


def latest_calibration_state(db) -> str:
    """Return the latest state; absence or an unknown stored value is observe-only."""
    row = db.execute(text("""
        SELECT calibration_state
        FROM fidelity_evaluator_calibrations
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    """)).fetchone()
    if row is None or row[0] not in {"calibrated", "observe_only"}:
        return "observe_only"
    return row[0]


__all__ = [
    "ACTIONABLE_CATEGORIES",
    "decide",
    "latest_calibration_state",
    "record_decision",
]
