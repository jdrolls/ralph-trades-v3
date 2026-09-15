#!/usr/bin/env python3
"""Build an attended, immutable fee-independent discovery publication.

This command only maps a reviewed ``discovery_capture/v1`` JSON artifact to a
publication JSON artifact. It never opens a database connection or writes
production tables. Publication requires explicit gate thresholds, but remains
``requires_historical_validation`` until a separate holdout calibration proves
those thresholds.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
from datetime import date

CONTRACT = "discovery-evidence/v1"
POLICY = "fast-pass-recent-strength-risk/v1"
CAPTURE = "discovery-capture/v1"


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


def map_candidate(raw: dict, captured_at: str) -> dict:
    winner_id = raw.get("winner_id")
    if not isinstance(winner_id, str) or not winner_id:
        raise ValueError("candidate winner_id is required")
    strategy = {"type": raw.get("strategy_type"), "instrument": raw.get("instrument"),
                "session": raw.get("session"), "sizing": raw.get("sizing"),
                "parameters": raw.get("parameters"), "parameter_hash": raw.get("parameter_hash")}
    if not all(isinstance(strategy[key], str) and strategy[key] for key in ("type", "instrument", "session")):
        raise ValueError(f"candidate {winner_id} has incomplete strategy identity")
    recent = required_mapping(raw.get("recent"), f"candidate {winner_id} recent")
    quality = required_mapping(raw.get("quality"), f"candidate {winner_id} quality")
    deadlines = quality.get("deadlines")
    if not isinstance(deadlines, list):
        raise ValueError(f"candidate {winner_id} deadlines are required")
    five = next((entry for entry in deadlines if isinstance(entry, dict) and entry.get("deadline_trading_sessions") == 5), None)
    if five is None:
        raise ValueError(f"candidate {winner_id} lacks five-session probability")
    pass_probability = finite(five.get("lower_bound"), f"candidate {winner_id} pass probability")
    if pass_probability is None or not 0 <= pass_probability <= 1:
        raise ValueError(f"candidate {winner_id} pass probability must be within [0,1]")
    failure = finite(quality.get("failure_count"), f"candidate {winner_id} failure count")
    complete = finite(quality.get("complete_count"), f"candidate {winner_id} complete count")
    censored = finite(quality.get("censored_count"), f"candidate {winner_id} censored count")
    failure_probability = None if failure is None or complete is None or censored is None or complete + censored <= 0 else min(1.0, (failure + censored) / (complete + censored))
    if failure_probability is None:
        raise ValueError(f"candidate {winner_id} lacks failure denominator")
    def ordinal_iso(value):
        return date.fromordinal(int(value)).isoformat() if isinstance(value, int) and value > 0 else None
    return {"candidate_id": winner_id, "winner_id": winner_id, "winner_name": raw.get("winner_name"),
        "strategy": strategy, "diversity_key": f"{strategy['type']}:{strategy['instrument']}:{strategy['session']}",
        "research": {"recommendation_eligible": False, "status": "requires_historical_validation",
            "quality_tier": "unvalidated", "source_age_days": None, "computed_at": captured_at,
            "recent": {"status": recent.get("status"), "window_start": ordinal_iso(recent.get("start_day")),
                "window_end": ordinal_iso(recent.get("end_day")), "window_calendar_days": recent.get("window_calendar_days"),
                "net_profit": finite(recent.get("net_profit"), "recent net_profit"),
                "max_drawdown": finite(recent.get("max_drawdown"), "recent max_drawdown"),
                "trades": recent.get("trades"), "strength": (finite(recent.get("net_profit"), "recent net_profit") / max(finite(recent.get("max_drawdown"), "recent max_drawdown") or 1.0, 1.0)) if finite(recent.get("net_profit"), "recent net_profit") is not None and finite(recent.get("net_profit"), "recent net_profit") > 0 else None},
            "forward": {"status": "unavailable", "evidence_scope": "historical_replay_not_forward_oos", "pass_probability_5_sessions": pass_probability,
                "failure_probability": failure_probability, "total_pass_probability": (finite(quality.get("pass_count"), "pass count") / (complete + censored)) if finite(quality.get("pass_count"), "pass count") is not None and complete is not None and censored is not None and complete + censored > 0 else None,
                "sample_count": quality.get("complete_count"), "effective_sample_size": quality.get("nonoverlapping_block_count"),
                "blocks": quality.get("nonoverlapping_block_count"), "deadlines": deadlines,
                "probability_definition": "lower_bound=passed_count/total_starts; upper_bound adds right-censored starts"},
            "provenance": {"dataset": raw.get("source"), "execution_contract": raw.get("execution_contract"),
                "historical_run_provenance_available": raw.get("historical_run_provenance_available")}},
        "product": {"status": "general_research", "goal": "evaluation", "firm": None, "product": None, "plan": None, "rule_version": raw.get("rule_version")},
        "execution": {"status": "research_only", "certificate_status": None, "certificate_id": None},
        "economic": {"status": "unknown", "costs": None}, "reasons": ["policy_requires_historical_validation",
            "speed_perspective_available_after_validation", "reliability_perspective_available_after_validation",
            "risk_perspective_available_after_validation"]}


def build_publication(capture: dict, thresholds: dict) -> dict:
    if capture.get("contract_version") != CAPTURE:
        raise ValueError("input is not discovery-capture/v1")
    candidates = capture.get("candidates")
    excluded = capture.get("excluded")
    if not isinstance(candidates, list) or not isinstance(excluded, list):
        raise ValueError("capture candidates and excluded arrays are required")
    inventory_count = capture.get("inventory_count")
    if not isinstance(inventory_count, int) or inventory_count < 0 or len(candidates) + len(excluded) != inventory_count:
        raise ValueError("capture inventory reconciliation failed")
    source_revision = capture.get("source_revision")
    captured_at = capture.get("captured_at")
    inventory_hash = capture.get("inventory_hash")
    artifact_hash = capture.get("artifact_hash")
    if not isinstance(source_revision, str) or not source_revision or not isinstance(captured_at, str):
        raise ValueError("capture source identity is incomplete")
    if not isinstance(inventory_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", inventory_hash):
        raise ValueError("capture inventory_hash must be sha256")
    if not isinstance(artifact_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", artifact_hash):
        raise ValueError("capture artifact_hash must be sha256")
    unsigned_capture = {key: value for key, value in capture.items() if key != "artifact_hash"}
    if digest(unsigned_capture) != artifact_hash:
        raise ValueError("capture artifact_hash does not match content")
    items = [map_candidate(required_mapping(item, "candidate"), captured_at) for item in candidates]
    publication_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ralph:discovery:" + artifact_hash + ":" + digest(thresholds)))
    return {"contract_version": CONTRACT, "publication_id": publication_id, "as_of": captured_at,
        "source": {"snapshot_id": "discovery-capture:" + artifact_hash,
            "snapshot_hash": artifact_hash, "inventory_hash": inventory_hash, "revision": source_revision,
            "data_start": [item.get("data_start") for item in candidates if item.get("data_start")],
            "data_end": [item.get("data_end") for item in candidates if item.get("data_end")], "available_at": captured_at},
        "policy": {"version": POLICY, "objective": "fast_passing_subject_to_recent_strength_and_acceptable_risk",
            "validation_status": "requires_historical_validation", "calibration_status": "separate_holdout_required",
            "thresholds": thresholds, "alternative_objectives": ["pass_reliability_first"],
            "perspectives": [{"id": "fast_pass", "status": "declared_unvalidated", "authority": "server"},
                {"id": "reliability_first", "status": "declared_unvalidated", "authority": "server"},
                {"id": "lower_drawdown", "status": "declared_unvalidated", "authority": "server"}]},
        "population": {"candidate_count": len(items), "inventory_count": inventory_count,
            "excluded_count": len(excluded), "exclusions": excluded}, "items": items}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--sql-output", help="Optional reviewable INSERT script; never executed by this command")
    for name in ("min_recent_trades", "max_source_age_days", "max_failure_probability", "max_drawdown", "min_blocks"):
        parser.add_argument("--" + name, required=True, type=float)
    args = parser.parse_args()
    thresholds = {name: getattr(args, name) for name in ("min_recent_trades", "max_source_age_days", "max_failure_probability", "max_drawdown", "min_blocks")}
    if thresholds["max_failure_probability"] > 1 or any(value < 0 for value in thresholds.values()) or any(float(thresholds[key]).is_integer() is False for key in ("min_recent_trades", "min_blocks")):
        raise SystemExit("invalid gate thresholds")
    capture = json.loads(Path(args.input).read_text())
    publication = build_publication(capture, thresholds)
    output = Path(args.output)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(publication, indent=2, sort_keys=True, allow_nan=False) + "\n")
    temporary.replace(output)
    if args.sql_output:
        sql_path = Path(args.sql_output)
        payload_text = json.dumps(publication, sort_keys=True, separators=(",", ":"), allow_nan=False)
        tag = "$discovery_" + publication["publication_id"].replace("-", "") + "$"
        sql = ("-- Attended review artifact only. Execute only after independent review.\n"
            "BEGIN;\nINSERT INTO public.discovery_evidence_publications "
            "(publication_id, contract_version, policy_version, published_at, as_of, source_revision, source_snapshot_id, source_snapshot_hash, candidate_count, payload) VALUES ("
            f"'{publication['publication_id']}'::uuid, 'discovery-evidence/v1', 'fast-pass-recent-strength-risk/v1', "
            f"'{publication['as_of']}'::timestamptz, '{publication['as_of']}'::timestamptz, "
            f"{json.dumps(publication['source']['revision'])}, {json.dumps(publication['source']['snapshot_id'])}, "
            f"{json.dumps(publication['source']['snapshot_hash'])}, {len(publication['items'])}, {tag}{payload_text}{tag}::jsonb);\n"
            "COMMIT;\n")
        sql_path.write_text(sql)
    print(json.dumps({"output": str(output), "publication_id": publication["publication_id"], "published": False}))


if __name__ == "__main__":
    main()
