#!/usr/bin/env python3
"""Read-only census for the winner edge-validation funnel (issue #1933).

The command emits a machine-readable snapshot with one classification per winner and
aggregate breakdowns.  It never calls the scorer and starts its database transaction in
READ ONLY mode, so running it cannot consume an appeal or change a verdict.

Run from a checkout whose engine environment can reach the Ralph database::

    cd engine
    .venv/bin/python3 ../scripts/audit_winner_edge_inventory.py --output /tmp/census.json
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))

CURRENT_GATE = "edge_validate/2.1"
CURRENT_APPEAL_GATE = "edge_validate/2.1-appeal"
MIN_OOS_TRADES = 20


INVENTORY_SQL = """
SELECT w.id::text AS winner_id, w.run_id::text AS run_id,
       w.created_at, w.status, w.winner_mode, w.strategy_type_id,
       w.instrument_id, w.base_timeframe, w.parameters,
       w.edge_status, w.edge_validated_at, w.edge_scored_at,
       w.edge_gate_version, w.edge_fill_model, w.edge_oos_start, w.edge_oos_end,
       w.oos_trade_count, w.oos_expectancy, w.oos_ci_low,
       w.edge_appeal_count, w.edge_appeal_at, w.edge_appeal_outcome,
       w.edge_first_verdict, w.edge_first_verdict_at,
       w.edge_rescore_batch, w.edge_rescore_at, w.edge_prior_verdict,
       r.id IS NOT NULL AS mode_matched_run,
       r.optimization_mode, r.run_timestamp, r.backtest_start, r.backtest_end,
       r.dataset_hash IS NOT NULL AS has_dataset_hash,
       r.dataset_manifest IS NOT NULL AS has_dataset_manifest,
       r.provenance IS NOT NULL AS has_run_provenance,
       r.code_revision IS NOT NULL AS has_code_revision,
       r.fill_model_version IS NOT NULL AS has_run_fill_model,
       r.rule_version IS NOT NULL AS has_run_rule_version
  FROM winners w
  LEFT JOIN runs r ON r.id = w.run_id
                  AND r.optimization_mode = w.winner_mode
 ORDER BY w.id
"""


def _jsonable(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def digest(value: Any) -> str:
    encoded = json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def source_revision() -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                            capture_output=True, text=True, timeout=10)
    return result.stdout.strip()


def _mapping(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value)


def inventory_flags(row: Mapping[str, Any]) -> list[str]:
    """Mirror evaluation_publisher.classify_inventory without importing heavy code."""
    flags: list[str] = []
    mode = row.get("winner_mode")
    if row.get("status") == "archived":
        flags.append("archived")
    if mode not in {"eval", "pa"}:
        flags.append("missing_or_invalid_winner_mode")
    # This deliberately mirrors the canonical Python comparison.  For a legacy NULL
    # winner mode the LEFT JOIN also returns NULL optimization_mode, and None == None;
    # that row is invalid-mode, not additionally mislabeled as a missing mode-matched run.
    if row.get("optimization_mode") != mode:
        flags.append("run_mode_mismatch_or_missing")
    if row.get("edge_status") != "edge_validated" or not row.get("edge_validated_at"):
        flags.append("missing_current_edge_validation")
    if not _mapping(row.get("parameters")):
        flags.append("missing_or_invalid_winner_parameters")
    if not row.get("instrument_id") or not row.get("strategy_type_id"):
        flags.append("missing_strategy_or_instrument")
    return flags


def evidence_class(row: Mapping[str, Any]) -> str:
    """Classify what the persisted row establishes, without inventing a reason log."""
    status = row.get("edge_status")
    exp = row.get("oos_expectancy")
    ci = row.get("oos_ci_low")
    n = row.get("oos_trade_count")
    scored = row.get("edge_scored_at") is not None

    if status in {"edge_rejected", "edge_rejected_final"}:
        if exp is None or ci is None or n is None:
            return "rejected_missing_persisted_metrics"
        if not all(math.isfinite(float(v)) for v in (exp, ci)):
            return "rejected_nonfinite_persisted_metrics"
        if float(exp) <= 0:
            return "rejected_nonpositive_oos_expectancy"
        if float(ci) <= 0:
            return "rejected_positive_expectancy_ci_includes_zero"
        # The decision order means this reached the baseline/retention portion, but the
        # decisive reason itself was not persisted.  Do not guess which branch fired.
        return "rejected_positive_ci_baseline_or_retention_unrecoverable"

    if status == "edge_validated":
        return "validated"
    if status == "discovered":
        if not scored:
            return "deferred_never_scored"
        if n is not None and int(n) < MIN_OOS_TRADES:
            return "deferred_insufficient_oos_trades"
        if exp is None or ci is None or n is None:
            return "deferred_uncomputable_metrics_or_processing_error"
        return "deferred_reason_unrecoverable_from_persisted_columns"
    return "unknown_edge_status"


def age_bucket(scored_at: Any, captured_at: datetime) -> str:
    if scored_at is None:
        return "unknown"
    if scored_at.tzinfo is None:
        scored_at = scored_at.replace(tzinfo=timezone.utc)
    days = (captured_at - scored_at.astimezone(timezone.utc)).total_seconds() / 86400
    if days <= 1:
        return "0_1d"
    if days <= 7:
        return "1_7d"
    if days <= 30:
        return "8_30d"
    if days <= 90:
        return "31_90d"
    return "over_90d"


def _period(value: Any) -> str:
    return value.strftime("%Y-%m") if value is not None else "<null>"


def _counter_rows(counter: Counter) -> list[dict[str, Any]]:
    return [{"key": key, "count": count} for key, count in
            sorted(counter.items(), key=lambda item: (-item[1], str(item[0])))]


def build_report(rows: list[dict[str, Any]], captured_at: datetime) -> dict[str, Any]:
    classifications = []
    flag_counts: Counter = Counter()
    exact_outcomes: Counter = Counter()
    evidence_counts: Counter = Counter()
    identity_evidence_counts: Counter = Counter()
    age_counts: Counter = Counter()
    gate_counts: Counter = Counter()
    cohort_counters: dict[str, Counter] = defaultdict(Counter)
    family_counts: Counter = Counter()
    provenance_population: Counter = Counter()

    for row in rows:
        flags = inventory_flags(row)
        for flag in flags:
            flag_counts[flag] += 1
        outcome = "passed_inventory_checks" if not flags else " + ".join(flags)
        exact_outcomes[outcome] += 1
        evidence = evidence_class(row)
        evidence_counts[evidence] += 1
        age = age_bucket(row.get("edge_scored_at"), captured_at)
        gate_key = (row.get("edge_status") or "<null>",
                    row.get("edge_gate_version") or "<null>",
                    row.get("edge_fill_model") or "<null>")
        gate_counts[gate_key] += 1

        identity_ok = (row.get("status") != "archived"
                       and row.get("winner_mode") in {"eval", "pa"}
                       and row.get("optimization_mode") == row.get("winner_mode"))
        if identity_ok:
            identity_evidence_counts[evidence] += 1
            provenance_population["population"] += 1
            for key in ("has_dataset_hash", "has_dataset_manifest", "has_run_provenance",
                        "has_code_revision", "has_run_fill_model", "has_run_rule_version"):
                if row.get(key):
                    provenance_population[key] += 1
            for key in ("edge_scored_at", "edge_gate_version", "edge_fill_model",
                        "edge_oos_start", "edge_oos_end"):
                if row.get(key) is not None:
                    provenance_population[key] += 1
            dimensions = {
                "mode": row.get("winner_mode") or "<null>",
                "strategy": row.get("strategy_type_id") or "<null>",
                "instrument": row.get("instrument_id") or "<null>",
                "timeframe": row.get("base_timeframe") or "<null>",
                "discovery_period": _period(row.get("created_at")),
                "scoring_period": _period(row.get("edge_scored_at")),
                "gate_version": row.get("edge_gate_version") or "<null>",
            }
            for dimension, value in dimensions.items():
                cohort_counters[dimension][(value, evidence)] += 1

        family_hash = digest({
            "mode": row.get("winner_mode"),
            "strategy": row.get("strategy_type_id"),
            "instrument": row.get("instrument_id"),
            "timeframe": row.get("base_timeframe"),
            "parameters": row.get("parameters"),
        })
        family_counts[family_hash] += 1
        classifications.append({
            "winner_id": row.get("winner_id"),
            "inventory_outcome": outcome,
            "inventory_flags": flags,
            "evidence_class": evidence,
            "edge_status": row.get("edge_status"),
            "winner_status": row.get("status"),
            "winner_mode": row.get("winner_mode"),
            "mode_matched_run": bool(row.get("mode_matched_run")),
            "optimization_mode": row.get("optimization_mode"),
            "strategy": row.get("strategy_type_id"),
            "instrument": row.get("instrument_id"),
            "timeframe": row.get("base_timeframe"),
            "discovered_at": row.get("created_at"),
            "edge_scored_at": row.get("edge_scored_at"),
            "verdict_age_bucket": age,
            "edge_gate_version": row.get("edge_gate_version"),
            "edge_fill_model": row.get("edge_fill_model"),
            "oos_trade_count": row.get("oos_trade_count"),
            "oos_expectancy": row.get("oos_expectancy"),
            "oos_ci_low": row.get("oos_ci_low"),
            "edge_appeal_count": row.get("edge_appeal_count"),
            "edge_appeal_outcome": row.get("edge_appeal_outcome"),
            "parameter_family_hash": family_hash,
        })
        age_counts[(row.get("edge_status") or "<null>", age)] += 1

    cohort_breakdowns = {}
    for dimension, counter in cohort_counters.items():
        cohort_breakdowns[dimension] = [
            {dimension: key[0], "evidence_class": key[1], "count": count}
            for key, count in sorted(counter.items(),
                key=lambda item: (str(item[0][0]), str(item[0][1])))
        ]

    duplicate_sizes = Counter(family_counts.values())
    return {
        "contract_version": "winner-edge-inventory-audit/v1",
        "issue": 1933,
        "captured_at": captured_at,
        "source_revision": source_revision(),
        "read_only": True,
        "definitions": {
            "current_gate_version": CURRENT_GATE,
            "current_appeal_gate_version": CURRENT_APPEAL_GATE,
            "minimum_oos_trades": MIN_OOS_TRADES,
            "important_limit": (
                "The database does not persist the scorer's reason string. Evidence classes "
                "use only persisted fields and explicitly label unrecoverable branches."
            ),
        },
        "inventory_count": len(rows),
        "inventory_outcomes": _counter_rows(exact_outcomes),
        "overlapping_inventory_flags": _counter_rows(flag_counts),
        "evidence_classes": _counter_rows(evidence_counts),
        "nonarchived_mode_matched_evidence_classes": _counter_rows(identity_evidence_counts),
        "verdict_age_buckets": [
            {"edge_status": key[0], "age_bucket": key[1], "count": count}
            for key, count in sorted(age_counts.items())
        ],
        "gate_and_fill_versions": [
            {"edge_status": key[0], "edge_gate_version": key[1],
             "edge_fill_model": key[2], "count": count}
            for key, count in sorted(gate_counts.items())
        ],
        "duplicate_parameter_families": {
            "unique_families": len(family_counts),
            "families_with_duplicates": sum(n for size, n in duplicate_sizes.items() if size > 1),
            "rows_in_duplicate_families": sum(size * n for size, n in duplicate_sizes.items()
                                              if size > 1),
            "family_size_distribution": [
                {"family_size": size, "family_count": count}
                for size, count in sorted(duplicate_sizes.items())
            ],
        },
        "provenance_population": dict(sorted(provenance_population.items())),
        "cohort_breakdowns": cohort_breakdowns,
        "row_classifications": classifications,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    from sqlalchemy import text
    from src.database.connection import get_db

    captured_at = datetime.now(timezone.utc)
    with get_db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        rows = [dict(row._mapping) for row in db.execute(text(INVENTORY_SQL))]
    report = build_report(rows, captured_at)
    report["inventory_hash"] = digest(report["row_classifications"])
    report["artifact_hash"] = digest(report)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(_jsonable(report), indent=2, sort_keys=True,
                                    allow_nan=False) + "\n")
    temporary.replace(output)
    print(json.dumps({"output": str(output), "inventory_count": len(rows),
                      "inventory_hash": report["inventory_hash"],
                      "artifact_hash": report["artifact_hash"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
