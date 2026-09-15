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
    "strength_score", "net_drawdown", "recent_net", "trades", "max_drawdown", "nonoverlap_blocks",
}
OUTCOME_KEYS = {"pass5", "failure", "expired", "max_drawdown", "outcome_end"}


def _time(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _rows(rows: Iterable[dict[str, Any]], label: str) -> list[dict[str, Any]]:
    result = []
    seen: set[tuple[str, datetime]] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            raise ValueError(f"{label} row requires id")
        ident = str(row["id"])
        decision_at = _time(row.get("decision_at"), f"{ident}.decision_at")
        identity = (ident, decision_at)
        if identity in seen:
            raise ValueError(f"duplicate {label} id: {ident}")
        seen.add(identity)
        features = row.get("features_known_at_decision")
        outcome = row.get("outcome")
        if not isinstance(features, dict) or not FEATURE_KEYS.issubset(features):
            raise ValueError(f"{ident} lacks required decision-time features")
        if not isinstance(outcome, dict):
            raise ValueError(f"{ident} lacks separate outcome")
        if not OUTCOME_KEYS.issubset(outcome):
            raise ValueError(f"{ident} outcome lacks required fields")
        outcome_end = _time(outcome.get("outcome_end"), f"{ident}.outcome_end")
        if outcome_end < decision_at:
            raise ValueError(f"{ident} outcome ends before decision")
        numeric_keys = FEATURE_KEYS - ({'strength_score'} if features['strength_score'] is None else set())
        if any(isinstance(features[key], (bool, str)) or not isinstance(features[key], (int, float))
               for key in numeric_keys):
            raise ValueError(f"{ident} has nonnumeric feature")
        numeric = [float(features[key]) for key in numeric_keys]
        if any(value != value or value in (float("inf"), float("-inf")) for value in numeric):
            raise ValueError(f"{ident} has nonfinite feature")
        for key in ("prior_pass5_probability", "total_pass_rate", "failure_upper_bound"):
            if not 0 <= float(features[key]) <= 1:
                raise ValueError(f"{ident} {key} outside [0,1]")
        for key in ("trades", "nonoverlap_blocks"):
            value = features[key]
            if isinstance(value, bool) or int(value) != value or value < 0:
                raise ValueError(f"{ident} {key} must be a nonnegative integer")
        for key in ("pass5", "failure", "expired"):
            if outcome[key] is not None and not isinstance(outcome[key], bool):
                raise ValueError(f"{ident} outcome {key} must be boolean or null")
        result.append({"id": ident, "decision_at": decision_at, "features": features,
                       "diversity_key": row.get("diversity_key", ident),
                       "legacy_cash": row.get("legacy_cash", {}),
                       "outcome": outcome, "outcome_end": outcome_end})
    return result


def _qualifies(row: dict[str, Any], thresholds: dict[str, float]) -> bool:
    f = row["features"]
    return (f['strength_score'] is not None
            and float(f['total_pass_rate']) > 0
            and float(f["trades"]) >= thresholds["min_trades"]
            and float(f["failure_upper_bound"]) <= thresholds["max_failure_upper_bound"]
            and float(f["max_drawdown"]) <= thresholds["max_drawdown"]
            and float(f["nonoverlap_blocks"]) >= thresholds["min_blocks"]
            and float(f["recent_net"]) > 0)


def _select(rows: list[dict[str, Any]], thresholds: dict[str, float], policy: str = "fast") -> list[dict[str, Any]]:
    eligible = [row for row in rows if _qualifies(row, thresholds)]
    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        f = row["features"]
        if policy == "reliability":
            return (-float(f["total_pass_rate"]), float(f["failure_upper_bound"]), row["id"])
        if policy == "risk":
            return (float(f["max_drawdown"]), -float(f["net_drawdown"]), row["id"])
        return (-float(f["prior_pass5_probability"]), -float(f["strength_score"]),
                float(f["max_drawdown"]), -float(f["total_pass_rate"]), row["id"])
    # At most five candidates are selected for each independent decision date.
    grouped: dict[datetime, list[dict[str, Any]]] = {}
    for row in eligible:
        grouped.setdefault(row["decision_at"], []).append(row)
    result = []
    for decision in sorted(grouped):
        ordered, seen = [], set()
        for row in sorted(grouped[decision], key=key):
            if row['diversity_key'] not in seen:
                seen.add(row['diversity_key'])
                ordered.append(row)
        # Mirror the backend default: fastest, remaining most reliable,
        # remaining lowest drawdown, then the remaining speed order.
        if policy == 'fast' and ordered:
            chosen = [ordered.pop(0)]
            for feature, ascending in [('total_pass_rate', False), ('max_drawdown', True)]:
                if ordered:
                    alternative = min(ordered, key=lambda row: (
                        (1 if ascending else -1) * row['features'][feature], row['id']))
                    chosen.append(alternative)
                    ordered.remove(alternative)
            ordered = chosen + ordered
        result.extend(ordered[:5])
    return result


def _metrics(selected: list[dict[str, Any]]) -> dict[str, Any]:
    outcomes = [row["outcome"] for row in selected]
    def count(key: str) -> int:
        return sum(outcome[key] is True for outcome in outcomes)
    def unknown(key: str) -> int:
        return sum(outcome[key] is None for outcome in outcomes)
    drawdowns = [float(outcome["max_drawdown"]) for outcome in outcomes if outcome.get("max_drawdown") is not None]
    return {
        "n": len(selected),
        "pass5": count("pass5"), "pass5_unknown": unknown("pass5"),
        "failure": count("failure"), "failure_unknown": unknown("failure"),
        "expired": count("expired"), "expired_unknown": unknown("expired"),
        "pass5_probability_lower": count("pass5") / len(selected) if selected else None,
        "pass5_probability_upper": (count("pass5") + unknown("pass5")) / len(selected) if selected else None,
        "failure_probability_lower": count("failure") / len(selected) if selected else None,
        "failure_probability_upper": (count("failure") + unknown("failure")) / len(selected) if selected else None,
        "max_drawdown": max(drawdowns) if drawdowns else None,
        "outcomes": [{"id": row["id"], **row["outcome"]} for row in selected],
    }


def _legacy_select(rows):
    """Compare prior cash ordering, without inventing historical certificates."""
    selected = {}
    for row in rows:
        cash = row['legacy_cash']
        value = cash.get('mean_net_cash')
        if cash.get('status') != 'observed' or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not float('-inf') < value < float('inf'):
            continue
        key = (-value, row['id'])
        previous = selected.get(row['decision_at'])
        if previous is None or key < previous[0]:
            selected[row['decision_at']] = (key, row)
    return [selected[day][1] for day in sorted(selected)]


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
    if not calibration or not holdout:
        raise ValueError("calibration and holdout must both contain cases; no tuning is possible")
    if calibration and holdout:
        embargo_end = max(row["outcome_end"] for row in calibration) + timedelta(days=30)
        first_holdout = min(row["decision_at"] for row in holdout)
        if first_holdout <= embargo_end:
            raise ValueError("holdout decision occurs before calibration outcome plus 30-day embargo")
    tuned = []
    for threshold in _thresholds():
        selected = _select(calibration, threshold, "fast")
        metric = _metrics(selected)
        # Failed, expired and unresolved attempts stay in the denominator.
        # Optimize the declared speed objective, then risk; do not reward a
        # rare success by dropping the other attempts from calibration.
        objective = (metric["pass5_probability_lower"] if metric["n"] else float("-inf"),
                     -metric["failure_probability_upper"] if metric["n"] else float("-inf"),
                     -metric["max_drawdown"] if metric["max_drawdown"] is not None else float("-inf"),
                     metric["n"])
        tuned.append((objective, threshold, selected))
    _, chosen, calibration_selected = max(tuned, key=lambda item: (item[0], str(item[1])))
    selected_holdout = _select(holdout, chosen, "fast")
    legacy = _legacy_select(holdout)
    top_picks = list({row['decision_at']: next(item for item in selected_holdout
        if item['decision_at'] == row['decision_at']) for row in selected_holdout}.values())
    default = {"min_trades": 10, "max_failure_upper_bound": 0.5,
               "max_drawdown": 1500.0, "min_blocks": 1}
    default_holdout = _select(holdout, default, "fast")
    perspectives = {
        policy: {"selected_ids": [r["id"] for r in _select(holdout, chosen, policy)],
                 "metrics": _metrics(_select(holdout, chosen, policy))}
        for policy in ("fast", "reliability", "risk")
    }
    return {
        "schema": "discovery-policy-comparison/v1",
        "calibration_status": "selected_on_calibration" if calibration_selected else "no_qualifying_calibration_cases",
        "calibration": {"thresholds": chosen, "selected_ids": [r["id"] for r in calibration_selected],
                        "metrics": _metrics(calibration_selected)},
        "holdout": {"selected_ids": [r["id"] for r in selected_holdout],
                     "metrics": _metrics(selected_holdout)},
        "proposed_top_pick_holdout": {"selected_ids": [row['id'] for row in top_picks], 'metrics': _metrics(top_picks)},
        "legacy_cash_holdout": {"selected_ids": [row['id'] for row in legacy], 'metrics': _metrics(legacy),
            'scope': 'prior_cash_ordering_before_execution_certificate_gate',
            'historical_certificate_state': 'unavailable_not_assumed',
            'fee_scenario': 'modeled_evaluation_59_activation_0_not_historical_quote'},
        "default_fast_holdout": {"thresholds": default,
                                  "selected_ids": [r["id"] for r in default_holdout],
                                  "metrics": _metrics(default_holdout)},
        "perspectives": perspectives,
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
