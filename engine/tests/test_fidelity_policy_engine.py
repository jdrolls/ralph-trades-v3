"""Exhaustive fail-closed proof for execution-fidelity policy decisions."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fidelity_evaluator as evaluator  # noqa: E402
import fidelity_evaluator_calibrate as calibration  # noqa: E402
import fidelity_policy_engine as policy  # noqa: E402


def _all_green() -> tuple[dict, dict, str]:
    bundle = {
        "category": "F_BUG_EXTRA_TRADES",
        "confidence": "high",
        "evidence_gap_flags": [],
    }
    verdict = {
        "valid": True,
        "actionable": True,
        "boundary": "order_not_sent",
        "root_cause": "bounded fixture cause",
        "cited_evidence": ["expected_vs_observed.observed"],
        "blocking_uncertainties": [],
        "confidence": "high",
    }
    return bundle, verdict, "calibrated"


def _decide(bundle=None, verdict=None, state=None):
    green_bundle, green_verdict, green_state = _all_green()
    return policy.decide(
        bundle=green_bundle if bundle is None else bundle,
        evaluator_verdict=green_verdict if verdict is None else verdict,
        calibration_state=green_state if state is None else state,
    )


def test_all_seven_gates_green_approve():
    decision = _decide()

    assert decision["decision"] == "approve"
    assert decision["reasons"] == []


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda bundle, _verdict: bundle.update(confidence="medium"), "confidence_not_high"),
        (lambda bundle, _verdict: bundle.update(evidence_gap_flags=["missing_order"]), "evidence_gaps_present"),
        (lambda bundle, _verdict: bundle.update(category="I_SUPPRESSION_DIVERGENCE"), "category_not_actionable"),
        (lambda _bundle, verdict: verdict.update(valid=False), "evaluator_not_valid"),
        (lambda _bundle, verdict: verdict.update(actionable=False), "evaluator_not_actionable"),
        (
            lambda _bundle, verdict: verdict.update(blocking_uncertainties=["missing_broker_ack"]),
            "evaluator_blocking_uncertainties",
        ),
        (lambda _bundle, verdict: verdict.update(boundary="expected_gate_block"), "non_defect_boundary"),
    ],
)
def test_each_approval_condition_fails_closed(mutate, reason):
    bundle, verdict, state = _all_green()
    mutate(bundle, verdict)

    decision = policy.decide(
        bundle=bundle,
        evaluator_verdict=verdict,
        calibration_state=state,
    )

    assert decision["decision"] == "block"
    assert reason in decision["reasons"]


def test_uncalibrated_evaluator_blocks_with_specific_reason():
    decision = _decide(state="observe_only")

    assert decision["decision"] == "block"
    assert decision["reasons"] == ["evaluator_not_calibrated"]


@pytest.mark.parametrize(
    ("bundle", "verdict", "state"),
    [
        (None, _all_green()[1], "calibrated"),
        (_all_green()[0], None, "calibrated"),
        (_all_green()[0], _all_green()[1], None),
        ({"confidence": "high", "evidence_gap_flags": []}, _all_green()[1], "calibrated"),
        (_all_green()[0], {"valid": True}, "calibrated"),
        (
            {"category": "F_BUG_EXTRA_TRADES", "confidence": "high", "evidence_gap_flags": None},
            _all_green()[1],
            "calibrated",
        ),
    ],
)
def test_none_missing_and_malformed_inputs_block(bundle, verdict, state):
    decision = policy.decide(
        bundle=bundle,
        evaluator_verdict=verdict,
        calibration_state=state,
    )

    assert decision["decision"] == "block"
    assert decision["reasons"] == ["malformed_input"]
    assert decision["evidence"]["calibration_state"] == "unknown"


def test_unexpected_input_exception_fails_closed():
    class ExplodingBundle(dict):
        def __getitem__(self, _key):
            raise RuntimeError("unexpected bundle access failure")

    decision = policy.decide(
        bundle=ExplodingBundle(_all_green()[0]),
        evaluator_verdict=_all_green()[1],
        calibration_state="calibrated",
    )

    assert decision["decision"] == "block"
    assert decision["reasons"] == ["malformed_input"]


@pytest.mark.parametrize("boundary", ["no_counterfactual_signal", "expected_gate_block", "unknown"])
def test_every_non_defect_boundary_blocks(boundary):
    bundle, verdict, state = _all_green()
    verdict["boundary"] = boundary

    decision = policy.decide(bundle=bundle, evaluator_verdict=verdict, calibration_state=state)

    assert decision["decision"] == "block"
    assert "non_defect_boundary" in decision["reasons"]


def test_informational_and_unknown_categories_block():
    for category in ("I_SUPPRESSION_DIVERGENCE", "F_FUTURE_UNKNOWN"):
        bundle, verdict, state = _all_green()
        bundle["category"] = category
        decision = policy.decide(bundle=bundle, evaluator_verdict=verdict, calibration_state=state)
        assert decision["decision"] == "block"
        assert "category_not_actionable" in decision["reasons"]


def test_absent_calibration_row_normalizes_to_observe_only_and_blocks():
    class Result:
        @staticmethod
        def fetchone():
            return None

    class DB:
        @staticmethod
        def execute(_statement):
            return Result()

    state = policy.latest_calibration_state(DB())
    decision = _decide(state=state)

    assert state == "observe_only"
    assert decision["decision"] == "block"
    assert decision["reasons"] == ["evaluator_not_calibrated"]


def test_no_model_and_no_labels_is_block_end_to_end(monkeypatch):
    for name in ("FIDELITY_EVAL_MODEL", "FIDELITY_EVAL_BASE_URL", "FIDELITY_EVAL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    bundle, _green_verdict, _state = _all_green()

    verdict = evaluator.evaluate_bundle(copy.deepcopy(bundle))
    report = calibration.calibrate_corpus([], min_labels=20)
    decision = policy.decide(
        bundle=bundle,
        evaluator_verdict=verdict,
        calibration_state=report["calibration_state"],
    )

    assert verdict["blocking_uncertainties"] == ["evaluator_unconfigured"]
    assert report["calibration_state"] == "observe_only"
    assert report["reason"] == "insufficient_labels"
    assert decision["decision"] == "block"
    assert "evaluator_not_calibrated" in decision["reasons"]


def test_caller_inputs_are_not_mutated():
    bundle, verdict, state = _all_green()
    original_bundle = copy.deepcopy(bundle)
    original_verdict = copy.deepcopy(verdict)

    policy.decide(bundle=bundle, evaluator_verdict=verdict, calibration_state=state)

    assert bundle == original_bundle
    assert verdict == original_verdict


def test_record_decision_is_content_addressed_and_accepts_fail_closed_receipt():
    class Result:
        rowcount = 1

    class Transaction:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class DB:
        def __init__(self):
            self.params = None

        @staticmethod
        def in_transaction():
            return False

        @staticmethod
        def begin():
            return Transaction()

        def execute(self, _statement, params):
            self.params = params
            return Result()

    bundle_hash = "sha256:" + "a" * 64
    malformed_decision = policy.decide(
        bundle=None,
        evaluator_verdict=_all_green()[1],
        calibration_state="calibrated",
    )
    db = DB()

    decision_hash, inserted = policy.record_decision(db, bundle_hash, malformed_decision)

    expected_hash = policy.content_hash({"bundle_hash": bundle_hash, **malformed_decision})
    assert decision_hash == expected_hash
    assert inserted is True
    assert db.params["decision"] == "block"
    assert db.params["calibration_state"] == "unknown"
