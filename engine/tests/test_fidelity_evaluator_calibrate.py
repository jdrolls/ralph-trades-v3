"""Calibration-state tests for the fidelity evaluator harness."""
from __future__ import annotations

import json
import sys
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fidelity_evaluator_calibrate as calibration  # noqa: E402


def _item(index: int, ground_truth: str) -> dict:
    return {
        "bundle": {
            "fixture_id": index,
            "fixture_truth": ground_truth,
            "category": "F_BUG_EXTRA_TRADES",
            "confidence": "high",
            "evidence_gap_flags": [],
        },
        "ground_truth": ground_truth,
    }


def _verdict(valid: bool, actionable: bool) -> dict:
    return {
        "valid": valid,
        "actionable": actionable,
        "boundary": "order_not_sent" if valid else "unknown",
        "root_cause": "fixture" if valid else "",
        "cited_evidence": [],
        "blocking_uncertainties": [],
        "confidence": "high" if valid else "none",
    }


def _perfect_evaluator(bundle: dict) -> dict:
    truth = bundle["fixture_truth"]
    if truth == "valid_actionable":
        return _verdict(True, True)
    if truth == "valid_not_actionable":
        return _verdict(True, False)
    return _verdict(False, False)


def test_empty_and_small_corpus_are_observe_only_without_fabricated_metrics():
    def must_not_run(_bundle):
        raise AssertionError("small corpora must not be evaluated")

    for corpus in ([], [_item(index, "invalid") for index in range(5)]):
        report = calibration.calibrate_corpus(
            corpus,
            evaluator=must_not_run,
            min_labels=20,
            model_id=None,
        )
        assert report["calibration_state"] == "observe_only"
        assert report["reason"] == "insufficient_labels"
        assert report["false_positive_rate"] is None
        assert report["false_negative_rate"] is None
        assert report["confusion_matrix"] is None


def test_twenty_labels_with_perfect_evaluator_calibrate():
    corpus = (
        [_item(index, "valid_actionable") for index in range(10)]
        + [_item(index + 10, "invalid") for index in range(5)]
        + [_item(index + 15, "valid_not_actionable") for index in range(5)]
    )

    report = calibration.calibrate_corpus(
        corpus,
        evaluator=_perfect_evaluator,
        min_labels=20,
        max_fp=0.05,
        max_fn=0.10,
        model_id="fixture-evaluator",
    )

    assert report["calibration_state"] == "calibrated"
    assert report["reason"] == "within_slo"
    assert report["labeled_count"] == 20
    assert report["precision"] == 1.0
    assert report["recall"] == 1.0
    assert report["false_positive_rate"] == 0.0
    assert report["false_negative_rate"] == 0.0


def test_false_positives_above_slo_remain_observe_only():
    corpus = (
        [_item(index, "valid_actionable") for index in range(10)]
        + [_item(index + 10, "invalid") for index in range(10)]
    )

    def positive_for_everything(_bundle):
        return _verdict(True, True)

    report = calibration.calibrate_corpus(
        corpus,
        evaluator=positive_for_everything,
        min_labels=20,
        max_fp=0.05,
        max_fn=0.10,
    )

    assert report["calibration_state"] == "observe_only"
    assert report["reason"] == "slo_exceeded"
    assert report["false_positive_rate"] == 1.0
    assert report["false_negative_rate"] == 0.0


def test_false_negatives_above_slo_remain_observe_only():
    corpus = (
        [_item(index, "valid_actionable") for index in range(10)]
        + [_item(index + 10, "invalid") for index in range(10)]
    )

    report = calibration.calibrate_corpus(
        corpus,
        evaluator=lambda _bundle: _verdict(False, False),
        min_labels=20,
        max_fp=0.05,
        max_fn=0.10,
    )

    assert report["calibration_state"] == "observe_only"
    assert report["reason"] == "slo_exceeded"
    assert report["false_positive_rate"] == 0.0
    assert report["false_negative_rate"] == 1.0


def test_load_corpus_and_write_report_round_trip(tmp_path):
    corpus_path = tmp_path / "corpus.json"
    report_path = tmp_path / "report.json"
    corpus_path.write_text(json.dumps([_item(1, "invalid")]), encoding="utf-8")

    corpus = calibration.load_corpus(corpus_path)
    report = calibration.calibrate_corpus(corpus, min_labels=20)
    calibration.write_report(report_path, report)

    assert json.loads(report_path.read_text(encoding="utf-8")) == report


def test_persist_calibration_is_content_addressed_append_only():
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

    report = calibration.calibrate_corpus([], min_labels=20, model_id=None)
    db = DB()

    calibration_hash, inserted = calibration.persist_calibration(db, report)

    assert calibration_hash == calibration.content_hash(report)
    assert inserted is True
    assert db.params["calibration_state"] == "observe_only"
    assert db.params["false_positive_rate"] is None
