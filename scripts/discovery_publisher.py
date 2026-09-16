#!/usr/bin/env python3
"""Build an attended, immutable fee-independent discovery publication.

This command only maps a reviewed ``discovery-capture/v2`` JSON artifact to a
publication JSON artifact. It never opens a database connection or writes
production tables. Historical edge and calibration fields are retained as
diagnostics while the published ranking uses current replay profitability.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
from src.core.performance_evidence import proxy_score
from datetime import date

CONTRACT = "discovery-evidence/v1"
POLICY = "account-fit-profitability/v1"
CAPTURE = "discovery-capture/v2"
DIAGNOSTIC_THRESHOLDS = {"min_recent_trades": 10, "max_source_age_days": 7,
                         "max_failure_probability": 0.5, "max_drawdown": 1000,
                         "min_blocks": 1}


def finite(value, name: str) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    import math
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return float(value)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def required_mapping(value, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def compact_quality(value: dict) -> dict:
    """Keep publication evidence aggregates; full start rows stay in capture."""
    return {key: item for key, item in value.items() if key != "starts"}


def validate_population_identities(candidates: list, excluded: list) -> None:
    """Fail closed when the capture's winner universe is not a partition.

    ``discovery_capture`` classifies the same inventory domain on both sides of
    the partition and records ``winner_id`` in each entry.  A duplicate or an
    overlap would make the published denominator and exclusion reasons
    ambiguous, even when the aggregate counts happen to add up.
    """
    def ids(rows: list, label: str) -> set[str]:
        result: set[str] = set()
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or not isinstance(row.get("winner_id"), str) or not row["winner_id"]:
                raise ValueError(f"{label}[{index}] winner_id is required")
            winner_id = row["winner_id"]
            if winner_id in result:
                raise ValueError(f"duplicate {label} winner_id: {winner_id}")
            result.add(winner_id)
        return result

    candidate_ids = ids(candidates, "candidate")
    excluded_ids = ids(excluded, "excluded")
    overlap = candidate_ids & excluded_ids
    if overlap:
        raise ValueError(f"candidate/excluded winner_id overlap: {sorted(overlap)[0]}")


def validate_population_scope(scope: object, *, inventory_count: int,
                              inventory_hash: str) -> dict | None:
    """Accept historical attended scope and the versioned daily full scope."""
    if scope is None:
        return None
    if not isinstance(scope, dict):
        raise ValueError("capture population_scope is invalid")
    if scope.get("kind") == "prior_latest_discovery_publication_winners":
        expected = {"kind", "source_publication_id", "winner_count", "purpose"}
        if (set(scope) != expected
                or not isinstance(scope.get("source_publication_id"), str)
                or not scope["source_publication_id"]
                or scope.get("winner_count") != inventory_count
                or scope.get("purpose") != "issue-1947-live-multi-firm-refresh"):
            raise ValueError("capture population_scope is invalid")
        return scope
    if scope.get("kind") == "full_inventory":
        if (scope.get("contract_version") != "discovery-population-scope/v1"
                or scope.get("purpose") != "daily_full_universe_discovery"
                or scope.get("inventory_count") != inventory_count
                or scope.get("inventory_hash") != inventory_hash
                or scope.get("completed_count") != inventory_count
                or not isinstance(scope.get("eligible_count"), int)
                or scope.get("eligible_count") < 0
                or scope.get("attempted_count") != scope.get("eligible_count")
                or not isinstance(scope.get("coverage"), dict)
                or not isinstance(scope.get("counts"), dict)
                or not isinstance(scope.get("dataset_identities"), list)
                or not isinstance(scope.get("source_cutoffs"), list)):
            raise ValueError("capture population_scope is invalid")
        return scope
    raise ValueError("capture population_scope is invalid")


def map_candidate(raw: dict, captured_at: str, *, thresholds: dict, validated: bool = False) -> dict:
    """Map one technically replayable row.

    ``validated`` remains in the signature for callers of the old publisher,
    but historical validation is deliberately diagnostic only. The only
    publication eligibility signal here is the positive evaluation pass
    probability objective; recent profitability, sample, freshness, confidence,
    drawdown and legacy edge state are included so a reviewer can judge it.
    """
    winner_id = raw.get("winner_id")
    if not isinstance(winner_id, str) or not winner_id:
        raise ValueError("candidate winner_id is required")
    strategy = {"type": raw.get("strategy_type"), "instrument": str(raw.get("instrument") or "").split(".")[0], "source_instrument": raw.get("instrument"),
                "session": raw.get("session"), "sizing": raw.get("sizing"),
                "parameters": raw.get("parameters"), "parameter_hash": raw.get("parameter_hash")}
    if not all(isinstance(strategy[key], str) and strategy[key] for key in ("type", "instrument", "session")):
        raise ValueError(f"candidate {winner_id} has incomplete strategy identity")
    source = required_mapping(raw.get("source"), "candidate source")
    if not re.fullmatch(r"[a-f0-9]{64}", str(source.get("dataset_hash", ""))):
        raise ValueError("candidate source requires a dataset SHA256")
    if raw.get("parameter_hash") != digest(raw.get("parameters")):
        raise ValueError("candidate parameter hash mismatch")
    cutoff = datetime.fromisoformat(str(raw.get("data_end")).replace("Z", "+00:00"))
    captured = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    if cutoff.tzinfo is None or captured.tzinfo is None or cutoff > captured:
        raise ValueError("candidate source cutoff must be known by capture time")
    source_age = (captured - cutoff).total_seconds() / 86400
    recent = required_mapping(raw.get("recent"), f"candidate {winner_id} recent")
    historical_quality = raw.get("quality") if isinstance(raw.get("quality"), dict) else {}
    post_discovery = dict(raw.get("post_discovery") or {})
    has_forward = post_discovery.get("status") == "measured"
    quality = post_discovery.get("quality") if has_forward and isinstance(post_discovery.get("quality"), dict) else historical_quality
    deadlines = quality.get("deadlines") if isinstance(quality.get("deadlines"), list) else []
    five = next((entry for entry in deadlines if isinstance(entry, dict) and entry.get("deadline_trading_sessions") == 5), None)
    pass_probability = finite(five.get("lower_bound"), f"candidate {winner_id} pass probability") if five else None
    if pass_probability is not None and not 0 <= pass_probability <= 1:
        raise ValueError(f"candidate {winner_id} pass probability must be within [0,1]")
    failure = finite(quality.get("failure_count"), f"candidate {winner_id} failure count")
    complete = finite(quality.get("complete_count"), f"candidate {winner_id} complete count")
    censored = finite(quality.get("censored_count"), f"candidate {winner_id} censored count")
    failure_probability = None if failure is None or complete is None or censored is None or complete + censored <= 0 else min(1.0, (failure + censored) / (complete + censored))

    def ordinal_iso(value):
        return date.fromordinal(int(value)).isoformat() if isinstance(value, int) and value > 0 else None

    recent_net = finite(recent.get("net_profit"), f"candidate {winner_id} recent net_profit")
    recent_drawdown = finite(recent.get("max_drawdown"), f"candidate {winner_id} recent max_drawdown")
    recent_trades = finite(recent.get("trades"), f"candidate {winner_id} recent trades")
    profitability_status = "positive" if recent_net is not None and recent_net > 0 else "nonpositive" if recent_net is not None else "unknown"
    diagnostic_reasons = [reason for reason, present in (
        ("forward_evidence_unavailable", not has_forward),
        ("forward_quality_not_measured", has_forward and quality.get("status", "measured") in {"unavailable", "insufficient"}),
        ("no_observed_forward_pass", has_forward and not (finite(quality.get("pass_count"), "pass count") or 0) > 0),
        ("recent_evidence_not_positive", recent_net is None or recent_net <= 0),
        ("recent_sample_below_threshold", recent_trades is None or recent_trades < float(thresholds["min_recent_trades"])),
        ("source_too_old", source_age > float(thresholds["max_source_age_days"])),
        ("failure_risk_above_threshold", failure_probability is not None and failure_probability > float(thresholds["max_failure_probability"])),
        ("failure_risk_unavailable", failure_probability is None),
        ("drawdown_above_threshold", recent_drawdown is not None and recent_drawdown > float(thresholds["max_drawdown"])),
        ("drawdown_unavailable", recent_drawdown is None),
        ("insufficient_nonoverlapping_blocks", finite(quality.get("nonoverlapping_block_count"), "block count") is None or finite(quality.get("nonoverlapping_block_count"), "block count") < float(thresholds["min_blocks"])),
    ) if present]
    # The evaluation account objective is the ranking gate. Historical
    # validation, sample floors, confidence, freshness and edge status are
    # review diagnostics and cannot veto publication.
    qualifies = pass_probability is not None and pass_probability > 0
    strength = (proxy_score(recent_net, recent_drawdown, recent_trades)
                if recent_net is not None and recent_drawdown is not None and recent_trades is not None
                else None)
    product = required_mapping(raw.get("product"), f"candidate {winner_id} product")
    required_product_fields = ("firm", "product", "plan", "account_size", "platform", "drawdown_type", "rule_version")
    if any(product.get(field) in (None, "") for field in required_product_fields):
        raise ValueError(f"candidate {winner_id} has incomplete product identity")
    candidate_id = ":".join((winner_id, str(product["firm"]), str(product["account_size"]), str(product["plan"])))
    return {"candidate_id": candidate_id, "winner_id": winner_id, "winner_name": raw.get("winner_name"),
        "strategy": strategy, "diversity_key": f"{strategy['type']}:{strategy['instrument']}:{strategy['session']}",
        "objective": {"name": "eval_pass_probability", "value": pass_probability, "positive": qualifies, "source": "corrected_account_replay"},
        "research": {"recommendation_eligible": qualifies, "status": "rankable",
            "quality_tier": "positive_eval_objective" if qualifies else "nonpositive_or_unavailable_eval_objective", "profitability_status": profitability_status,
            "selection_status": "rankable", "source_age_days": source_age, "computed_at": captured_at,
            "recent": {"status": recent.get("status"), "window_start": ordinal_iso(recent.get("start_day")),
                "window_end": ordinal_iso(recent.get("end_day")), "window_calendar_days": recent.get("window_calendar_days"),
                "net_profit": recent_net,
                "max_drawdown": recent_drawdown,
                "trades": recent.get("trades"), "strength": strength},
            "objective": {"name": "eval_pass_probability", "value": pass_probability, "positive": qualifies, "source": "corrected_account_replay"},
            "forward": {"status": "measured" if has_forward else "unavailable", "evidence_scope": post_discovery.get("scope") if has_forward else "historical_replay_not_forward_oos", "pass_probability_5_sessions": pass_probability if has_forward else None,
                "failure_probability": failure_probability if has_forward else None, "failure_probability_lower": failure / (complete + censored) if has_forward and failure is not None and complete is not None and censored is not None and complete + censored > 0 else None, "pass_probability_5_sessions_upper": five.get("upper_bound") if has_forward and five else None, "total_starts": complete + censored if has_forward and complete is not None and censored is not None else None, "censored_starts": censored if has_forward else None, "total_pass_probability": (finite(quality.get("pass_count"), "pass count") / (complete + censored)) if has_forward and finite(quality.get("pass_count"), "pass count") is not None and complete is not None and censored is not None and complete + censored > 0 else None,
                "sample_count": quality.get("complete_count") if has_forward else None, "effective_sample_size": quality.get("nonoverlapping_block_count") if has_forward else None,
                "blocks": quality.get("nonoverlapping_block_count") if has_forward else None, "deadlines": deadlines if has_forward else [],
                "probability_definition": "lower_bound=passed_count/total_starts; upper_bound adds right-censored starts"},
            "provenance": {"dataset": raw.get("source"), "execution_contract": raw.get("execution_contract"),
                "historical_run_provenance_available": raw.get("historical_run_provenance_available"), "candidate_availability": raw.get("candidate_availability"),
                "instrument_availability": raw.get("instrument_availability"),
                "post_discovery": {**post_discovery,
                    **({"quality": compact_quality(post_discovery["quality"])}
                       if isinstance(post_discovery.get("quality"), dict) else {})},
                "historical_quality": compact_quality(historical_quality)}},
        "product": product,
        "execution": {"status": "research_only", "certificate_status": None, "certificate_id": None},
        "economic": {"status": "unknown", "costs": None}, "legacy_selection": raw.get("legacy_selection"),
        "reasons": diagnostic_reasons or ["current_profitability_available"],
        "diagnostic_reasons": diagnostic_reasons, "rejection_reasons": diagnostic_reasons,
        "weakness": "; ".join(diagnostic_reasons) if diagnostic_reasons else None}


def _diagnostic_thresholds(thresholds: dict, report: dict | None) -> tuple[dict, str | None]:
    """Return display thresholds and an optional review receipt hash.

    A supplied report is content addressed for provenance only. Its status,
    calibration sample, instrument list and threshold values never veto a
    current-model publication.
    """
    if not isinstance(thresholds, dict):
        raise ValueError("diagnostic thresholds must be an object")
    if report is not None and not isinstance(report, dict):
        raise ValueError("validation report must be an object")
    return dict(thresholds), digest(report) if report is not None else None


def build_publication(capture: dict, thresholds: dict, validation_report: dict | None = None) -> dict:
    if capture.get("contract_version") != CAPTURE:
        raise ValueError("input is not discovery-capture/v2")
    candidates = capture.get("candidates")
    excluded = capture.get("excluded")
    if not isinstance(candidates, list) or not isinstance(excluded, list):
        raise ValueError("capture candidates and excluded arrays are required")
    inventory_count = capture.get("inventory_count")
    if not isinstance(inventory_count, int) or inventory_count < 0 or len(candidates) + len(excluded) != inventory_count:
        raise ValueError("capture inventory reconciliation failed")
    validate_population_identities(candidates, excluded)
    source_revision = capture.get("source_revision")
    captured_at = capture.get("captured_at")
    inventory_hash = capture.get("inventory_hash")
    artifact_hash = capture.get("artifact_hash")
    if not isinstance(source_revision, str) or not source_revision or not isinstance(captured_at, str):
        raise ValueError("capture source identity is incomplete")
    if not isinstance(inventory_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", inventory_hash):
        raise ValueError("capture inventory_hash must be sha256")
    population_scope = validate_population_scope(
        capture.get("population_scope"), inventory_count=inventory_count,
        inventory_hash=inventory_hash,
    )
    if not isinstance(artifact_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", artifact_hash):
        raise ValueError("capture artifact_hash must be sha256")
    unsigned_capture = {key: value for key, value in capture.items() if key != "artifact_hash"}
    if digest(unsigned_capture) != artifact_hash:
        raise ValueError("capture artifact_hash does not match content")
    effective_thresholds, report_hash = _diagnostic_thresholds(thresholds, validation_report)
    product_catalog = capture.get("product_catalog")
    if not isinstance(product_catalog, list) or not product_catalog:
        raise ValueError("capture product_catalog is required")
    catalog_by_identity = {}
    for entry in product_catalog:
        product = required_mapping(entry, "product catalog entry")
        identity = (product.get("firm"), product.get("account_size"), product.get("plan"))
        if any(value in (None, "") for value in identity) or identity in catalog_by_identity:
            raise ValueError("product catalog identity is incomplete or duplicated")
        catalog_by_identity[identity] = product
    items = []
    scenario_exclusions = []
    for item in candidates:
        candidate = required_mapping(item, "candidate")
        scenarios = candidate.get("scenarios")
        if not isinstance(scenarios, list) or not scenarios:
            raise ValueError(f"candidate {candidate.get('winner_id')} scenarios are required")
        represented_identities = set()
        for scenario in scenarios:
            scenario = required_mapping(scenario, "candidate scenario")
            scenario_product = required_mapping(scenario.get("product"), "candidate scenario product")
            identity = (scenario_product.get("firm"), scenario_product.get("account_size"), scenario_product.get("plan"))
            if scenario_product != catalog_by_identity.get(identity):
                raise ValueError(f"candidate scenario product is not in the capture catalog: {identity}")
            if identity in represented_identities:
                raise ValueError(f"duplicate candidate product scenario: {identity}")
            represented_identities.add(identity)
            items.append(map_candidate(
                {**candidate, **scenario}, captured_at, thresholds=effective_thresholds,
            ))
        for exclusion in candidate.get("scenario_exclusions", []):
            exclusion = required_mapping(exclusion, "scenario exclusion")
            exclusion_product = required_mapping(exclusion.get("product"), "scenario exclusion product")
            identity = (exclusion_product.get("firm"), exclusion_product.get("account_size"), exclusion_product.get("plan"))
            if exclusion_product != catalog_by_identity.get(identity):
                raise ValueError(f"scenario exclusion product is not in the capture catalog: {identity}")
            if identity in represented_identities:
                raise ValueError(f"duplicate candidate product outcome: {identity}")
            represented_identities.add(identity)
            scenario_exclusions.append({"winner_id": candidate.get("winner_id"), **exclusion})
        if represented_identities != set(catalog_by_identity):
            raise ValueError(
                f"candidate {candidate.get('winner_id')} does not reconcile every catalog product"
            )
    product_availability = []
    for identity, product in catalog_by_identity.items():
        count = sum(item["product"] == product for item in items)
        exclusions_for_product = [entry for entry in scenario_exclusions
            if (entry.get("product") or {}).get("firm") == identity[0]
            and (entry.get("product") or {}).get("account_size") == identity[1]
            and (entry.get("product") or {}).get("plan") == identity[2]]
        product_availability.append({
            "product": product,
            "status": "available" if count else "unavailable",
            "candidate_count": count,
            "exclusion_count": len(exclusions_for_product),
            "reasons": sorted({str(entry.get("reason")) for entry in exclusions_for_product if entry.get("reason")}),
        })
    publication = {"contract_version": CONTRACT, "as_of": captured_at,
        "source": {"snapshot_id": "discovery-capture:" + artifact_hash,
            "snapshot_hash": artifact_hash, "inventory_hash": inventory_hash, "revision": source_revision,
            "population_scope": population_scope,
            "data_start": [item.get("data_start") for item in candidates if item.get("data_start")],
            "data_end": [item.get("data_end") for item in candidates if item.get("data_end")], "available_at": captured_at},
        "policy": {"version": POLICY, "objective": "eval_pass_probability",
            "validation_status": "not_required", "calibration_status": "diagnostic_only",
            "thresholds": effective_thresholds, "validation_report_hash": report_hash, "threshold_semantics": "diagnostic_only",
            "shortlist_style": "account_objective", "alternative_objectives": [],
            "perspectives": []},
        "population": {"candidate_count": len(items),
            "winner_inventory_count": inventory_count,
            "published_winner_count": len(candidates),
            "winner_excluded_count": len(excluded),
            "winner_exclusions": excluded,
            "scenario_excluded_count": len(scenario_exclusions),
            "scenario_exclusions": scenario_exclusions,
            "product_availability": product_availability,
            "published_firms": sorted({item["product"]["firm"] for item in items})},
        "items": items}
    publication["publication_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "ralph:discovery:" + digest(publication)))
    return publication


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--sql-output", help="Optional reviewable INSERT script; never executed by this command")
    parser.add_argument("--validation-report", help="Optional historical comparison JSON retained as a diagnostic receipt")
    for name in ("min_recent_trades", "max_source_age_days", "max_failure_probability", "max_drawdown", "min_blocks"):
        parser.add_argument("--" + name, required=False, type=float, default=DIAGNOSTIC_THRESHOLDS[name])
    args = parser.parse_args()
    thresholds = {name: getattr(args, name) for name in ("min_recent_trades", "max_source_age_days", "max_failure_probability", "max_drawdown", "min_blocks")}
    if thresholds["max_failure_probability"] > 1 or any(value < 0 for value in thresholds.values()) or any(float(thresholds[key]).is_integer() is False for key in ("min_recent_trades", "min_blocks")):
        raise SystemExit("invalid gate thresholds")
    capture = json.loads(Path(args.input).read_text())
    report = json.loads(Path(args.validation_report).read_text()) if args.validation_report else None
    publication = build_publication(capture, thresholds, report)
    output = Path(args.output)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(publication, indent=2, sort_keys=True, allow_nan=False) + "\n")
    temporary.replace(output)
    if args.sql_output:
        sql_path = Path(args.sql_output)
        payload_text = json.dumps(publication, sort_keys=True, separators=(",", ":"), allow_nan=False)
        def literal(value):
            return "'" + str(value).replace("'", "''") + "'"
        values = [literal(publication['publication_id']) + '::uuid', literal(CONTRACT), literal(POLICY),
            'CURRENT_TIMESTAMP', literal(publication['as_of']) + '::timestamptz',
            literal(publication['source']['revision']), literal(publication['source']['snapshot_id']),
            literal(publication['source']['snapshot_hash']), str(len(publication['items'])), literal(payload_text) + '::jsonb']
        sql = ("-- Attended review artifact only. Execute only after independent review.\n"
            "\\set ON_ERROR_STOP on\nBEGIN;\nSET LOCAL standard_conforming_strings = on;\n"
            "INSERT INTO public.discovery_evidence_publications "
            "(publication_id, contract_version, policy_version, published_at, as_of, source_revision, source_snapshot_id, source_snapshot_hash, candidate_count, payload) VALUES ("
            + ', '.join(values) + ");\nCOMMIT;\n")
        sql_path.write_text(sql)
    print(json.dumps({"output": str(output), "publication_id": publication["publication_id"], "published": False}))


if __name__ == "__main__":
    main()
