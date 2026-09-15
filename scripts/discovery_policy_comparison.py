#!/usr/bin/env python3
"""Compare discovery selection policies without leaking future outcomes.

Input JSON has ``calibration`` and ``holdout`` arrays. Each row contains:
``id``, ``decision_at``, ``features_known_at_decision`` and ``outcome``.
Only the feature object is read during selection; outcomes are evaluated after
selection and are used for calibration threshold choice only.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

GRID = {
    "min_trades": (10, 20),
    "max_failure_upper_bound": (0.25, 0.5),
    "max_drawdown": (1000.0, 1500.0),
    "min_blocks": (1, 2),
}
FEATURE_KEYS = {
    "prior_pass5_probability", "total_pass_rate", "failure_upper_bound",
    "recent_net", "trades", "max_drawdown", "nonoverlap_blocks",
}


def _time(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _rows(rows: Iterable[dict[str, Any]], label: str) -> list[dict[str, Any]]:
    result = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            raise ValueError(f"{label} row requires id")
        ident = str(row["id"])
        if ident in seen:
            raise ValueError(f"duplicate {label} id: {ident}")
        seen.add(ident)
        features = row.get("features_known_at_decision")
        outcome = row.get("outcome")
        if not isinstance(features, dict) or not FEATURE_KEYS.issubset(features):
            raise ValueError(f"{ident} lacks required decision-time features")
        if not isinstance(outcome, dict):
            raise ValueError(f"{ident} lacks separate outcome")
        decision_at = _time(row.get("decision_at"), f"{ident}.decision_at")
        outcome_end = _time(outcome.get("outcome_end"), f"{ident}.outcome_end")
        if outcome_end < decision_at:
            raise ValueError(f"{ident} outcome ends before decision")
        try:
            numeric = [float(features[key]) for key in FEATURE_KEYS]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{ident} has nonnumeric feature") from exc
        if any(value != value or value in (float("inf"), float("-inf")) for value in numeric):
            raise ValueError(f"{ident} has nonfinite feature")
        result.append({"id": ident, "decision_at": decision_at, "features": features,
                       "outcome": outcome, "outcome_end": outcome_end})
    return result


def _qualifies(row: dict[str, Any], thresholds: dict[str, float]) -> bool:
    f = row["features"]
    return (float(f["trades"]) >= thresholds["min_trades"]
            and float(f["failure_upper_bound"]) <= thresholds["max_failure_upper_bound"]
            and float(f["max_drawdown"]) <= thresholds["max_drawdown"]
            and float(f["nonoverlap_blocks"]) >= thresholds["min_blocks"])


def _select(rows: list[dict[str, Any]], thresholds: dict[str, float]) -> list[dict[str, Any]]:
    eligible = [row for row in rows if _qualifies(row, thresholds)]
    # Fast passing preference, then recent strength, lower risk, and reliability.
    return sorted(eligible, key=lambda row: (
        -float(row["features"]["prior_pass5_probability"]),
        -float(row["features"]["recent_net"]),
        float(row["features"]["max_drawdown"]),
        -float(row["features"]["total_pass_rate"]),
        row["id"],
    ))


def _metrics(selected: list[dict[str, Any]]) -> dict[str, Any]:
    outcomes = [row["outcome"] for row in selected]
    def count(key: str) -> int:
        return sum(bool(outcome.get(key, False)) for outcome in outcomes)
    drawdowns = [float(outcome["max_drawdown"]) for outcome in outcomes if outcome.get("max_drawdown") is not None]
    return {
        "n": len(selected),
        "pass5": count("pass5"), "failure": count("failure"), "expired": count("expired"),
        "pass5_probability": count("pass5") / len(selected) if selected else None,
        "failure_probability": count("failure") / len(selected) if selected else None,
        "expiry_probability": count("expired") / len(selected) if selected else None,
        "max_drawdown": max(drawdowns) if drawdowns else None,
        "outcomes": [{"id": row["id"], **row["outcome"]} for row in selected],
    }


def _thresholds() -> Iterable[dict[str, float]]:
    for trades in GRID["min_trades"]:
        for failure in GRID["max_failure_upper_bound"]:
            for drawdown in GRID["max_drawdown"]:
                for blocks in GRID["min_blocks"]:
                    yield {"min_trades": trades, "max_failure_upper_bound": failure,
                           "max_drawdown": drawdown, "min_blocks": blocks}


def compare(calibration: list[dict[str, Any]], holdout: list[dict[str, Any]]) -> dict[str, Any]:
    calibration = _rows(calibration, "calibration")
    holdout = _rows(holdout, "holdout")
    if calibration and holdout:
        embargo_end = max(row["outcome_end"] for row in calibration) + timedelta(days=30)
        first_holdout = min(row["decision_at"] for row in holdout)
        if first_holdout <= embargo_end:
            raise ValueError("holdout decision occurs before calibration outcome plus 30-day embargo")
    tuned = []
    for threshold in _thresholds():
        selected = _select(calibration, threshold)
        metric = _metrics(selected)
        utility = (metric["pass5"] - metric["failure"]) / metric["n"] if metric["n"] else None
        tuned.append((utility if utility is not None else float("-inf"), -metric["n"], threshold, selected))
    _, _, chosen, calibration_selected = max(tuned, key=lambda item: (item[0], item[1], str(item[2])))
    selected_holdout = _select(holdout, chosen)
    default = {"min_trades": 10, "max_failure_upper_bound": 0.5,
               "max_drawdown": 1500.0, "min_blocks": 1}
    default_holdout = _select(holdout, default)
    return {
        "schema": "discovery-policy-comparison/v1",
        "calibration": {"thresholds": chosen, "selected_ids": [r["id"] for r in calibration_selected],
                        "metrics": _metrics(calibration_selected)},
        "holdout": {"selected_ids": [r["id"] for r in selected_holdout],
                     "metrics": _metrics(selected_holdout)},
        "default_fast_holdout": {"thresholds": default,
                                  "selected_ids": [r["id"] for r in default_holdout],
                                  "metrics": _metrics(default_holdout)},
        "selection_stability": {
            "tuned_vs_default_ids": sorted(set(r["id"] for r in selected_holdout)
                                             ^ set(r["id"] for r in default_holdout)),
            "tuned_count": len(selected_holdout), "default_count": len(default_holdout),
        },
        "no_qualifying_cases": not bool(selected_holdout),
        "embargo": "calibration outcome_end + 30 days < first holdout decision_at",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    payload = json.loads(args.input.read_text())
    result = compare(payload.get("calibration", []), payload.get("holdout", []))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True, default=str) + "\n")
    print(json.dumps({"output": str(args.output), "holdout_selected": len(result["holdout"]["selected_ids"]),
                      "no_qualifying_cases": result["no_qualifying_cases"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
