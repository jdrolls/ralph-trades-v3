#!/usr/bin/env python3
"""Calibrate the advisory fidelity evaluator against an operator-labeled corpus."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import create_engine, text


_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from execution_fidelity_evidence import canonical_json, content_hash  # noqa: E402
from fidelity_evaluator import EvalConfig, evaluate_bundle  # noqa: E402


SCHEMA_VERSION = "fidelity-evaluator-calibration/v1"
GROUND_TRUTH_LABELS = (
    "valid_actionable",
    "invalid",
    "valid_not_actionable",
)
DEFAULT_CORPUS = _SCRIPT_DIR / "fixtures" / "fidelity_eval_labeled_corpus.json"
DEFAULT_REPORT = _SCRIPT_DIR / "fixtures" / "fidelity_eval_calibration_report.json"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    value = default if raw in (None, "") else float(raw)
    if not 0 <= value <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    value = default if raw in (None, "") else int(raw)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def load_corpus(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as corpus_file:
        corpus = json.load(corpus_file)
    if not isinstance(corpus, list):
        raise ValueError("labeled corpus must be a JSON array")
    for index, item in enumerate(corpus):
        if not isinstance(item, dict) or not isinstance(item.get("bundle"), dict):
            raise ValueError(f"corpus item {index} must contain a bundle object")
        if item.get("ground_truth") not in GROUND_TRUTH_LABELS:
            raise ValueError(f"corpus item {index} has an unknown ground_truth label")
    return corpus


def _prediction(verdict: Any) -> str:
    if not isinstance(verdict, dict) or type(verdict.get("valid")) is not bool:
        return "invalid"
    if type(verdict.get("actionable")) is not bool:
        return "invalid"
    if verdict["valid"] is not True:
        return "invalid"
    return "valid_actionable" if verdict["actionable"] is True else "valid_not_actionable"


def calibrate_corpus(
    corpus: list[dict[str, Any]],
    *,
    evaluator: Callable[[dict], dict] = evaluate_bundle,
    max_fp: float | None = None,
    max_fn: float | None = None,
    min_labels: int | None = None,
    model_id: str | None = None,
) -> dict[str, Any]:
    """Return a calibration report; no labels means observe-only without metrics."""
    if not isinstance(corpus, list):
        raise ValueError("corpus must be a list")
    for index, item in enumerate(corpus):
        if not isinstance(item, dict) or not isinstance(item.get("bundle"), dict):
            raise ValueError(f"corpus item {index} must contain a bundle object")
        if item.get("ground_truth") not in GROUND_TRUTH_LABELS:
            raise ValueError(f"corpus item {index} has an unknown ground_truth label")

    resolved_max_fp = _env_float("FIDELITY_EVAL_MAX_FP", 0.05) if max_fp is None else max_fp
    resolved_max_fn = _env_float("FIDELITY_EVAL_MAX_FN", 0.10) if max_fn is None else max_fn
    resolved_min_labels = _env_int("FIDELITY_EVAL_MIN_LABELS", 20) if min_labels is None else min_labels
    if not 0 <= resolved_max_fp <= 1 or not 0 <= resolved_max_fn <= 1:
        raise ValueError("SLO rates must be between 0 and 1")
    if resolved_min_labels <= 0:
        raise ValueError("minimum label count must be positive")

    resolved_model_id = EvalConfig.from_env().model_id if model_id is None else model_id
    base_report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "calibration_state": "observe_only",
        "reason": "insufficient_labels",
        "labeled_count": len(corpus),
        "confusion_matrix": None,
        "precision": None,
        "recall": None,
        "false_positive_rate": None,
        "false_negative_rate": None,
        "slo": {
            "max_false_positive_rate": resolved_max_fp,
            "max_false_negative_rate": resolved_max_fn,
            "minimum_labeled_count": resolved_min_labels,
        },
        "model_id": resolved_model_id or None,
    }
    if len(corpus) < resolved_min_labels:
        return base_report

    matrix = {
        truth: {prediction: 0 for prediction in GROUND_TRUTH_LABELS}
        for truth in GROUND_TRUTH_LABELS
    }
    for item in corpus:
        prediction = _prediction(evaluator(copy.deepcopy(item["bundle"])))
        matrix[item["ground_truth"]][prediction] += 1

    positive_count = sum(matrix["valid_actionable"].values())
    negative_count = len(corpus) - positive_count
    if positive_count == 0 or negative_count == 0:
        base_report["reason"] = "insufficient_class_coverage"
        base_report["confusion_matrix"] = matrix
        return base_report

    true_positive = matrix["valid_actionable"]["valid_actionable"]
    false_negative = positive_count - true_positive
    false_positive_invalid = matrix["invalid"]["valid_actionable"]
    false_positive_not_actionable = matrix["valid_not_actionable"]["valid_actionable"]
    false_positive = false_positive_invalid + false_positive_not_actionable
    predicted_positive = true_positive + false_positive

    precision = true_positive / predicted_positive if predicted_positive else 0.0
    recall = true_positive / positive_count
    false_positive_rate = false_positive / negative_count
    false_negative_rate = false_negative / positive_count
    reason = "within_slo"
    state = "calibrated"
    if false_positive_rate > resolved_max_fp or false_negative_rate > resolved_max_fn:
        reason = "slo_exceeded"
        state = "observe_only"

    return {
        **base_report,
        "calibration_state": state,
        "reason": reason,
        "confusion_matrix": matrix,
        "precision": precision,
        "recall": recall,
        "false_positive_rate": false_positive_rate,
        "false_negative_rate": false_negative_rate,
        "counts": {
            "true_positive": true_positive,
            "false_positive": false_positive,
            "false_positive_invalid": false_positive_invalid,
            "false_positive_valid_not_actionable": false_positive_not_actionable,
            "false_negative": false_negative,
            "true_negative": negative_count - false_positive,
        },
    }


def write_report(path: str | os.PathLike[str], report: dict[str, Any]) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def persist_calibration(db, report: dict[str, Any]) -> tuple[str, bool]:
    """Append one content-addressed calibration receipt in one transaction."""
    required = {
        "calibration_state",
        "labeled_count",
        "false_positive_rate",
        "false_negative_rate",
        "slo",
        "reason",
        "model_id",
    }
    if not isinstance(report, dict) or not required.issubset(report):
        raise ValueError("calibration report is malformed")
    if report["calibration_state"] not in {"calibrated", "observe_only"}:
        raise ValueError("unknown calibration state")

    calibration_hash = content_hash(report)
    params = {
        "calibration_hash": calibration_hash,
        "calibration_state": report["calibration_state"],
        "labeled_count": report["labeled_count"],
        "false_positive_rate": report["false_positive_rate"],
        "false_negative_rate": report["false_negative_rate"],
        "slo": canonical_json(report["slo"]),
        "reason": report["reason"],
        "report": canonical_json(report),
        "model_id": report["model_id"],
    }
    statement = text("""
        INSERT INTO fidelity_evaluator_calibrations (
            calibration_hash, calibration_state, labeled_count,
            false_positive_rate, false_negative_rate, slo, reason, report, model_id
        ) VALUES (
            :calibration_hash, :calibration_state, :labeled_count,
            :false_positive_rate, :false_negative_rate, CAST(:slo AS jsonb),
            :reason, CAST(:report AS jsonb), :model_id
        ) ON CONFLICT (calibration_hash) DO NOTHING
    """)
    if db.in_transaction():
        result = db.execute(statement, params)
    else:
        with db.begin():
            result = db.execute(statement, params)
    return calibration_hash, bool(result.rowcount)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report = calibrate_corpus(load_corpus(args.corpus))
    write_report(args.report, report)

    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        print(json.dumps(report, sort_keys=True))
        print("calibration report was not persisted: DATABASE_URL is unset", file=sys.stderr)
        return 2
    engine = create_engine(database_url, pool_pre_ping=True)
    with engine.connect() as db:
        persist_calibration(db, report)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "calibrate_corpus",
    "load_corpus",
    "persist_calibration",
    "write_report",
]
