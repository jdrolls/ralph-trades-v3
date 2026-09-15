#!/usr/bin/env python3
"""Read-only sensitivity summaries for a completed historical experiment.

This consumes an immutable experiment report and never replays bars or tunes a
policy. Cash variants are rank-only perturbations of the prior cash baseline;
all reported outcomes are joined after selection. Date-window sensitivity is
explicitly reported as unavailable because changing the window requires a
fresh causal replay.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
from pathlib import Path
from typing import Any



def _numbers(row: dict[str, Any]) -> list[float]:
    values = row.get("legacy_cash", {}).get("net_cash_distribution")
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{row.get('id')}: invalid cash sample")
        result.append(float(value))
    return result


def _cash_value(row: dict[str, Any], method: str) -> float | None:
    values = _numbers(row)
    if not values:
        return None
    if method == "mean":
        return statistics.fmean(values)
    if method == "median":
        return statistics.median(values)
    if method == "leave_largest_out":
        return statistics.fmean(values) if len(values) == 1 else statistics.fmean(values[:values.index(max(values))] + values[values.index(max(values)) + 1:])
    raise ValueError(f"unknown cash sensitivity: {method}")


def _select(rows: list[dict[str, Any]], method: str) -> list[dict[str, Any]]:
    ranked = []
    for row in rows:
        if row.get("legacy_cash", {}).get("status") != "observed":
            continue
        value = _cash_value(row, method)
        if value is not None:
            ranked.append((value, str(row["id"]), row))
    # Match the existing cash baseline's fixed ordering and diversity rule.
    ranked.sort(key=lambda item: (-item[0], item[1]))
    result, seen = [], set()
    for _, _, row in ranked:
        key = row.get("diversity_key", row["id"])
        if key in seen:
            continue
        seen.add(key)
        result.append(row)
        if len(result) == 5:
            break
    return result


def _outcome_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    outcomes = [row.get("outcome", {}) for row in rows]
    def count(key: str, value: Any) -> int:
        return sum(item.get(key) is value for item in outcomes)
    return {
        "n": len(rows),
        "ids": [str(row["id"]) for row in rows],
        "pass5": count("pass5", True),
        "failure": count("failure", True),
        "expired": count("expired", True),
        "unknown": sum(item.get("pass5") is None for item in outcomes),
    }


def _parameter_signature(value: Any) -> tuple[tuple[str, Any], ...] | None:
    if not isinstance(value, dict):
        return None
    return tuple(sorted((str(k), v) for k, v in value.items() if isinstance(v, (str, int, float, bool))))


def _near_parameter_summary(rows: list[dict[str, Any]], cohort: dict[str, Any] | None) -> dict[str, Any]:
    if not cohort or not isinstance(cohort.get("winners"), list):
        return {"status": "unidentifiable", "reason": "original cohort manifest not supplied"}
    identities = {str(item.get("run_id")): item for item in cohort["winners"] if isinstance(item, dict)}
    analyzed = [row for row in rows if str(row.get("id")) in identities]
    if not analyzed:
        return {"status": "unidentifiable", "reason": "no analyzed rows join to original cohort run_id"}
    neighbors = 0
    for row in analyzed:
        item = identities[str(row["id"])]
        params = _parameter_signature(item.get("run_parameters", item.get("winner_parameters")))
        strategy = item.get("run_strategy", item.get("winner_strategy"))
        instrument = item.get("run_instrument", item.get("winner_instrument"))
        found = False
        for other in analyzed:
            if other is row:
                continue
            other_item = identities[str(other["id"])]
            if (other_item.get("run_strategy", other_item.get("winner_strategy")) != strategy or
                    other_item.get("run_instrument", other_item.get("winner_instrument")) != instrument):
                continue
            other_params = _parameter_signature(other_item.get("run_parameters", other_item.get("winner_parameters")))
            if params is None or other_params is None:
                continue
            differences = sum(a != b for a, b in zip(params, other_params))
            if len(params) == len(other_params) and differences <= 1:
                found = True
                break
        neighbors += found
    return {"status": "observed", "analyzed_candidates": len(analyzed),
            "candidates_with_one_parameter_neighbor": neighbors,
            "neighbor_fraction": neighbors / len(analyzed)}



def _fixed_fast_select(rows: list[dict[str, Any]], thresholds: dict[str, Any]) -> list[dict[str, Any]]:
    eligible = []
    for row in rows:
        f = row["features"]
        if (f.get("strength_score") is not None and float(f.get("total_pass_rate", 0)) > 0
                and float(f.get("trades", 0)) >= float(thresholds["min_trades"])
                and float(f.get("failure_upper_bound", 1)) <= float(thresholds["max_failure_upper_bound"])
                and float(f.get("max_drawdown", float("inf"))) <= float(thresholds["max_drawdown"])
                and float(f.get("nonoverlap_blocks", 0)) >= float(thresholds["min_blocks"])
                and float(f.get("recent_net", 0)) > 0):
            eligible.append(row)
    eligible.sort(key=lambda row: (-float(row["features"].get("prior_pass5_probability", 0)),
                                   -float(row["features"].get("strength_score", 0)),
                                   float(row["features"].get("max_drawdown", float("inf"))), str(row["id"])))
    result, seen = [], set()
    for row in eligible:
        key = row.get("diversity_key", row["id"])
        if key in seen:
            continue
        seen.add(key)
        result.append(row)
        if len(result) == 5:
            break
    return result


def _window_policy_sensitivity(report: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    thresholds = report.get("calibration", {}).get("thresholds")
    if not isinstance(thresholds, dict):
        return {"status": "not_computed", "reason": "calibrated thresholds absent"}
    result = {}
    for window in ("21", "45"):
        transformed, missing = [], 0
        for row in rows:
            features = row.get("features_known_at_decision", {})
            snapshot = features.get("recent_window_sensitivity", {}).get(window)
            if not isinstance(snapshot, dict):
                missing += 1
                continue
            candidate = dict(row)
            candidate["features"] = {**features, **snapshot}
            transformed.append(candidate)
        if not transformed:
            result[window] = {"status": "not_computed", "reason": "feature snapshot absent", "missing_rows": missing}
            continue
        selected = _fixed_fast_select(transformed, thresholds)
        result[window] = {"status": "observed", "missing_rows": missing, **_outcome_summary(selected)}
    return result


def analyze(report: dict[str, Any], cohort: dict[str, Any] | None = None, source_report_hash: str | None = None) -> dict[str, Any]:
    rows = [row for row in report.get("rows", []) if isinstance(row, dict)]
    holdout = [row for row in rows if row.get("block") == "holdout"]
    cash = {}
    for method in ("mean", "median", "leave_largest_out"):
        selected = _select(holdout, method)
        cash[method] = _outcome_summary(selected)
    return {
        "schema": "discovery-historical-sensitivity/v1",
        "source_report_contract": report.get("contract_version"),
        "source_report_hash": source_report_hash or report.get("artifact_hash", report.get("manifest_hash")),
        "selection_policy": "fixed prior-cash rank; no threshold tuning or outcome-based selection",
        "cash_outlier_sensitivity": cash,
        "near_parameter_sensitivity": _near_parameter_summary(holdout, cohort),
        "fixed_policy_window_sensitivity": _window_policy_sensitivity(report, holdout),
        "date_window_sensitivity": {"status": "not_computed", "reason": "requires fresh causal replay of each window"},
        "limitations": ["Cash distributions are prior-only modeled counterfactuals.",
                        "Outcome counts are descriptive and do not validate policy calibration."],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--cohort", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report_bytes = args.report.read_bytes()
    report = json.loads(report_bytes)
    cohort = json.loads(args.cohort.read_text()) if args.cohort else None
    report_hash = hashlib.sha256(report_bytes).hexdigest()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(analyze(report, cohort, report_hash), indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
