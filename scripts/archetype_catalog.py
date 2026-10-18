#!/usr/bin/env python3
"""Pure archetype catalog reduction and deterministic JSON rendering (#1098).

Input rows are normalized target identities produced by ``archetype_catalog_snapshot``.
This module never opens a database and deliberately delegates semantic key and
fingerprint derivation to ``archetype_verify``.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from collections import Counter
from typing import Any, Iterable

CATALOG_SCHEMA_VERSION = "archetype-catalog/v3"
SOURCE_SCHEMA_VERSION = "archetype-source/v1"
BASELINE_VERSION = "issue-1095-planning-count/2026-07-15"
KEY_SCHEMA_VERSION = "archetype-key/v1"
FINGERPRINT_SCHEMA_VERSION = "execution-fingerprint/v1"
LIFECYCLE = (
    "theoretical", "candidate_backed", "eligible", "certifying",
    "certified", "blocked", "superseded",
)
BLOCKER_PRECEDENCE = (
    "unknown_schema", "instrument_unavailable", "roll", "no_supply",
    "no_edge_validated", "firm_unavailable", "enrollment_guard", "capacity", "other",
)
LANE_BY_STATE = {
    "theoretical": 0, "candidate_backed": 1, "eligible": 2,
    "certifying": 3, "certified": 4, "blocked": 0, "superseded": 0,
}


def _load_verifier():
    path = os.path.join(os.path.dirname(__file__), "archetype_verify.py")
    spec = importlib.util.spec_from_file_location("archetype_verify_for_catalog", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


_verifier = _load_verifier()
KEY_SCHEMA_VERSION = _verifier.ARCHETYPE_KEY_SCHEMA_VERSION
FINGERPRINT_SCHEMA_VERSION = _verifier.EXECUTION_FINGERPRINT_SCHEMA_VERSION
SEMANTIC_COMPONENTS = _verifier.EXECUTION_FINGERPRINT_COMPONENTS
SCOPED_COMPONENT_OVERRIDES = _verifier.EXECUTION_FINGERPRINT_SCOPED_OVERRIDES
TARGET_IDENTITY_FIELDS = (
    "strategy_type_id", "instrument_id", "contract_scale", "bracket_band",
)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def content_hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def target_identity(record: dict[str, Any]) -> dict[str, str]:
    """Return the canonical, lossless identity used to derive a target id."""
    supplied = record.get("target_identity")
    if supplied is None:
        # Kept for pure reducer callers; snapshots always supply this explicitly.
        supplied = {
            "strategy_type_id": record.get("strategy_type_id"),
            "instrument_id": record.get("instrument_id"),
            "contract_scale": _verifier.contract_scale(record.get("contract_size")),
            "bracket_band": _verifier.bracket_band(record.get("sl_ticks")),
        }
    if not isinstance(supplied, dict) or set(supplied) != set(TARGET_IDENTITY_FIELDS):
        raise ValueError("target identity must contain exactly the canonical identity fields")
    identity = {field: supplied[field] for field in TARGET_IDENTITY_FIELDS}
    if not all(isinstance(value, str) and value for value in identity.values()):
        raise ValueError("target identity fields must be non-empty strings")
    return identity


def target_id_for_identity(identity: dict[str, Any]) -> str:
    """Hash the canonical target identity; shared by snapshot, sync, and tests."""
    normalized = target_identity({"target_identity": identity})
    return content_hash(normalized)


def derive_key(record: dict[str, Any]) -> str:
    """Call the production derivation; missing semantic inputs fail loud."""
    required = ("instrument_id", "contract_size", "strategy_type_id", "slippage_tier", "sl_ticks")
    missing = [name for name in required if name not in record]
    if missing:
        raise ValueError(f"target is missing key inputs: {', '.join(missing)}")
    return _verifier.derive_archetype_key(
        record["instrument_id"], record["contract_size"], record["strategy_type_id"],
        record["slippage_tier"], record["sl_ticks"],
    )


def execution_fingerprint(
    key: str,
    components: dict[str, str] | None = None,
    *,
    key_schema_version: str = KEY_SCHEMA_VERSION,
    fingerprint_schema_version: str = FINGERPRINT_SCHEMA_VERSION,
) -> str:
    if key_schema_version != KEY_SCHEMA_VERSION:
        raise ValueError(f"unknown key schema version: {key_schema_version}")
    if fingerprint_schema_version != FINGERPRINT_SCHEMA_VERSION:
        raise ValueError(f"unknown fingerprint schema version: {fingerprint_schema_version}")
    return _verifier.derive_execution_fingerprint(key, components)


def _string_set(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, (list, tuple, set)):
        return {str(item) for item in value if item is not None}
    return {str(value)}


def _primary_blocker(blockers: Iterable[str]) -> str | None:
    values = set(blockers)
    return next((name for name in BLOCKER_PRECEDENCE if name in values), None)


def _state(aggregate: dict[str, Any]) -> tuple[str, list[str]]:
    blockers = set(aggregate["blockers"])
    if not aggregate["instrument_active"]:
        blockers.add("instrument_unavailable")
    if aggregate["roll_blocked"]:
        blockers.add("roll")
    if not aggregate["firm_allowed"]:
        blockers.add("firm_unavailable")
    # #1148: firm availability is a deployment question, not a research one.
    # UNKNOWN is not prohibited; DISALLOWED remains hard via instrument_unavailable
    # and the SQL promotion hard-exclude.
    hard = blockers - {"no_supply", "no_edge_validated", "firm_unavailable"}
    ordered = sorted(
        blockers,
        key=lambda item: BLOCKER_PRECEDENCE.index(item)
        if item in BLOCKER_PRECEDENCE else len(BLOCKER_PRECEDENCE),
    )
    if hard:
        return "blocked", ordered
    # Certification is durable for an unchanged fingerprint even after dedicated
    # candidate seats are released; no calendar or supply expiration applies.
    if aggregate["certified"]:
        return "certified", ordered
    if aggregate["supply"] <= 0:
        return "theoretical", sorted(
            set(ordered) | {"no_supply"},
            key=lambda item: BLOCKER_PRECEDENCE.index(item)
            if item in BLOCKER_PRECEDENCE else len(BLOCKER_PRECEDENCE),
        )
    if aggregate["edge_validated_supply"] <= 0:
        return "candidate_backed", sorted(
            set(ordered) | {"no_edge_validated"},
            key=lambda item: BLOCKER_PRECEDENCE.index(item)
            if item in BLOCKER_PRECEDENCE else len(BLOCKER_PRECEDENCE),
        )
    if aggregate["certifying"] or aggregate["reopened"]:
        return "certifying", ordered
    return "eligible", ordered


def _new_aggregate(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "targets": {}, "strategy_types": set(), "instrument_ids": set(),
        "candidate_ids": set(), "edge_candidate_ids": set(), "seat_ids": set(),
        "winner_ids": set(), "blockers": set(), "instrument_active": True,
        "firm_allowed": False, "roll_blocked": False, "certifying": False,
        "certified": False, "reopened": False, "superseded_fingerprints": set(),
        "fingerprint": record.get("execution_fingerprint"),
    }


def _fold_record(aggregate: dict[str, Any], record: dict[str, Any]) -> None:
    identity = target_identity(record)
    expected_target_id = target_id_for_identity(identity)
    target_id = record.get("target_id", expected_target_id)
    if target_id != expected_target_id:
        raise ValueError("target id does not match canonical target identity")
    candidate_ids = sorted(_string_set(record.get("candidate_ids")))
    edge_candidate_ids = sorted(_string_set(record.get("edge_candidate_ids")))
    if not set(edge_candidate_ids).issubset(candidate_ids):
        raise ValueError("edge candidate ids must be a subset of candidate ids")
    target_state_input = {
        "blockers": set(_string_set(record.get("blockers"))),
        "instrument_active": bool(record.get("instrument_active", False)),
        "firm_allowed": bool(record.get("firm_allowed", False)),
        "roll_blocked": bool(record.get("roll_blocked", False)),
        "certifying": bool(record.get("certifying", False)),
        "certified": bool(record.get("certified", False)),
        "reopened": bool(record.get("reopened", False)),
        "supply": len(candidate_ids),
        "edge_validated_supply": len(edge_candidate_ids),
    }
    target_lifecycle, target_blockers = _state(target_state_input)
    exact_target = {
        "target_id": target_id,
        "target_identity": identity,
        "strategy_type_id": identity["strategy_type_id"],
        "instrument_id": identity["instrument_id"],
        "contract_scale": identity["contract_scale"],
        "bracket_band": identity["bracket_band"],
        "candidate_winner_ids": candidate_ids,
        "edge_candidate_winner_ids": edge_candidate_ids,
        "candidate_supply": len(candidate_ids),
        "edge_validated_supply": len(edge_candidate_ids),
        "lifecycle_status": target_lifecycle,
        "lane": LANE_BY_STATE[target_lifecycle],
        "primary_blocker": _primary_blocker(target_blockers),
        "blockers": target_blockers,
    }
    prior = aggregate["targets"].get(target_id)
    if prior is not None and prior != exact_target:
        raise ValueError("contradictory duplicate target identity")
    aggregate["targets"][target_id] = exact_target
    aggregate["strategy_types"].update(_string_set(record.get("strategy_type_id")))
    aggregate["instrument_ids"].update(_string_set(record.get("instrument_id")))
    aggregate["candidate_ids"].update(candidate_ids)
    aggregate["edge_candidate_ids"].update(edge_candidate_ids)
    aggregate["seat_ids"].update(_string_set(record.get("contributing_seat_ids")))
    aggregate["winner_ids"].update(_string_set(record.get("contributing_winner_ids")))
    aggregate["blockers"].update(_string_set(record.get("blockers")))
    aggregate["instrument_active"] = aggregate["instrument_active"] and bool(record.get("instrument_active", False))
    aggregate["firm_allowed"] = aggregate["firm_allowed"] or bool(record.get("firm_allowed", False))
    aggregate["roll_blocked"] = aggregate["roll_blocked"] or bool(record.get("roll_blocked", False))
    aggregate["certifying"] = aggregate["certifying"] or bool(record.get("certifying", False))
    aggregate["certified"] = aggregate["certified"] or bool(record.get("certified", False))
    aggregate["reopened"] = aggregate["reopened"] or bool(record.get("reopened", False))
    aggregate["superseded_fingerprints"].update(_string_set(record.get("superseded_fingerprints")))


def _reconciliation(entries: list[dict[str, Any]], baseline_denominator: int) -> list[dict[str, Any]]:
    lines = [{
        "kind": "planning_baseline", "id": BASELINE_VERSION, "delta": -baseline_denominator,
        "reason": "count-only planning estimate from issue #1095; no historical key manifest exists",
    }]
    lines.extend({
        "kind": "current_target", "id": entry["key"], "delta": 1,
        "reason": "authoritatively generated current semantic archetype key",
    } for entry in entries)
    return lines


def build_catalog(
    records: Iterable[dict[str, Any]],
    *,
    baseline_denominator: int = 136,
    source_versions: dict[str, Any] | None = None,
    drift: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    folded: dict[str, dict[str, Any]] = {}
    for raw in records:
        record = dict(raw)
        key = derive_key(record)
        expected = execution_fingerprint(key)
        supplied = record.get("execution_fingerprint")
        if supplied is not None and supplied != expected:
            raise ValueError(f"execution fingerprint mismatch for {key}")
        aggregate = folded.setdefault(key, _new_aggregate({**record, "execution_fingerprint": expected}))
        if aggregate["fingerprint"] not in (None, expected):
            raise ValueError(f"contradictory current fingerprints for {key}")
        aggregate["fingerprint"] = expected
        _fold_record(aggregate, record)

    entries = []
    for key in sorted(folded):
        aggregate = folded[key]
        aggregate["supply"] = len(aggregate["candidate_ids"])
        aggregate["edge_validated_supply"] = len(aggregate["edge_candidate_ids"])
        state, blockers = _state(aggregate)
        entries.append({
            "key": key,
            "key_schema_version": KEY_SCHEMA_VERSION,
            "execution_fingerprint": aggregate["fingerprint"],
            "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
            "state": state,
            "lane": LANE_BY_STATE[state],
            "blocker": _primary_blocker(blockers),
            "blockers": blockers,
            "supply": aggregate["supply"],
            "edge_validated_supply": aggregate["edge_validated_supply"],
            "target_ids": sorted(aggregate["targets"]),
            "targets": [aggregate["targets"][target_id] for target_id in sorted(aggregate["targets"])],
            "strategy_types": sorted(aggregate["strategy_types"]),
            "instrument_ids": sorted(aggregate["instrument_ids"]),
            "contributing_seat_ids": sorted(aggregate["seat_ids"]),
            "contributing_winner_ids": sorted(aggregate["winner_ids"]),
            "reopened": aggregate["reopened"],
            "superseded_fingerprints": sorted(aggregate["superseded_fingerprints"]),
        })

    states = Counter(entry["state"] for entry in entries)
    lanes = Counter(str(entry["lane"]) for entry in entries)
    blockers = Counter(blocker for entry in entries for blocker in entry["blockers"])
    current = len(entries)
    reconciliation = _reconciliation(entries, baseline_denominator)
    if sum(int(line["delta"]) for line in reconciliation) != current - baseline_denominator:
        raise AssertionError("reconciliation lines do not equal denominator delta")

    report = {
        "catalog_schema_version": CATALOG_SCHEMA_VERSION,
        "key_schema_version": KEY_SCHEMA_VERSION,
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "baseline_version": BASELINE_VERSION,
        "source_versions": source_versions or {
            "instrument_snapshot": "caller-supplied",
            "firm_matrix": "caller-supplied",
            "strategy_roster": "caller-supplied",
        },
        "candidate_shaping": {"source": "scripts/refresh_bench.ts", "minimum_discovery_volume": 10},
        "denominator": {
            "baseline": baseline_denominator, "current": current,
            "delta": current - baseline_denominator,
            "baseline_kind": "count_only_planning_estimate",
        },
        "reconciliation": reconciliation,
        "drift": sorted(drift or [], key=lambda item: (str(item.get("kind")), str(item.get("id")))),
        "counts": {
            "states": {state: states[state] for state in LIFECYCLE},
            "lanes": {str(lane): lanes[str(lane)] for lane in range(5)},
            "blockers": {name: blockers[name] for name in BLOCKER_PRECEDENCE},
        },
        "fingerprint_components": dict(sorted(SEMANTIC_COMPONENTS.items())),
        "certified_exact_keys": [entry["key"] for entry in entries if entry["state"] == "certified"],
        "entries": entries,
    }
    if SCOPED_COMPONENT_OVERRIDES:
        # #2182: only present when scoped overrides exist, so snapshot hashes of
        # unscoped catalogs are unchanged.  Per-key vectors are in each fingerprint.
        report["fingerprint_scoped_overrides"] = {
            name: dict(sorted(scopes.items())) for name, scopes in sorted(SCOPED_COMPONENT_OVERRIDES.items())
        }
    report["snapshot_hash"] = content_hash(report)
    return report


def validate_report(report: dict[str, Any]) -> None:
    if report.get("catalog_schema_version") != CATALOG_SCHEMA_VERSION:
        raise ValueError("unknown catalog schema version")
    if report.get("key_schema_version") != KEY_SCHEMA_VERSION:
        raise ValueError("unknown key schema version")
    if report.get("fingerprint_schema_version") != FINGERPRINT_SCHEMA_VERSION:
        raise ValueError("unknown fingerprint schema version")
    expected = dict(report)
    supplied_hash = expected.pop("snapshot_hash", None)
    if supplied_hash != content_hash(expected):
        raise ValueError("snapshot hash mismatch")
    denominator = report.get("denominator", {})
    entries = report.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("catalog snapshot must contain at least one target key")
    current = int(denominator.get("current", 0))
    if current != len(entries):
        raise ValueError("denominator current does not equal entry count")
    delta = current - int(denominator.get("baseline", 0))
    if int(denominator.get("delta", 0)) != delta:
        raise ValueError("stored denominator delta does not equal current minus baseline")
    reconciliation = report.get("reconciliation", [])
    if sum(int(line.get("delta", 0)) for line in reconciliation) != delta:
        raise ValueError("reconciliation does not equal denominator delta")
    planning_lines = [line for line in reconciliation if line.get("kind") == "planning_baseline"]
    if len(planning_lines) != 1 or int(planning_lines[0].get("delta", 0)) != -int(denominator["baseline"]):
        raise ValueError("reconciliation requires exactly one exact planning-baseline line")
    source_versions = report.get("source_versions")
    for name in ("instrument_snapshot", "firm_matrix", "strategy_roster"):
        if not isinstance(source_versions, dict) or not source_versions.get(name):
            raise ValueError(f"catalog snapshot requires source version {name}")
    keys: set[str] = set()
    target_ids: set[str] = set()
    for entry in entries:
        key = entry.get("key")
        if not isinstance(key, str) or key in keys:
            raise ValueError(f"duplicate or invalid catalog key: {key}")
        keys.add(key)
        if entry.get("key_schema_version") != KEY_SCHEMA_VERSION or entry.get("fingerprint_schema_version") != FINGERPRINT_SCHEMA_VERSION:
            raise ValueError(f"unknown entry schema for {key}")
        if entry.get("execution_fingerprint") != execution_fingerprint(key):
            raise ValueError(f"execution fingerprint mismatch for {key}")
        if entry.get("state") not in LIFECYCLE or entry.get("lane") != LANE_BY_STATE[entry["state"]]:
            raise ValueError(f"invalid lifecycle/lane for {key}")
        ids = entry.get("target_ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError(f"catalog key {key} has no exact target identities")
        if target_ids.intersection(ids):
            raise ValueError(f"duplicate target identity under key {key}")
        target_ids.update(ids)
        targets = entry.get("targets")
        if not isinstance(targets, list) or [target.get("target_id") for target in targets] != ids:
            raise ValueError(f"catalog key {key} has invalid exact target maps")
        for target in targets:
            identity = target_identity({"target_identity": target.get("target_identity")})
            if target.get("target_id") != target_id_for_identity(identity):
                raise ValueError(f"target id does not rehash for {key}")
            for field in TARGET_IDENTITY_FIELDS:
                if target.get(field) != identity[field]:
                    raise ValueError(f"target scalar identity mismatch for {key}")
            candidates = target.get("candidate_winner_ids")
            edge_candidates = target.get("edge_candidate_winner_ids")
            if candidates != sorted(set(candidates or [])) or edge_candidates != sorted(set(edge_candidates or [])):
                raise ValueError(f"target candidate maps must be sorted and unique for {key}")
            if target.get("candidate_supply") != len(candidates) or target.get("edge_validated_supply") != len(edge_candidates):
                raise ValueError(f"target candidate counts do not match maps for {key}")
            if not set(edge_candidates).issubset(candidates):
                raise ValueError(f"target edge candidate map is not scoped to candidates for {key}")
            if target.get("lifecycle_status") not in LIFECYCLE or target.get("lane") != LANE_BY_STATE[target["lifecycle_status"]]:
                raise ValueError(f"invalid exact target lifecycle/lane for {key}")
    current_lines = {line.get("id") for line in reconciliation if line.get("kind") == "current_target"}
    if current_lines != keys:
        raise ValueError("reconciliation current-target lines do not match catalog keys")
    certified = [entry["key"] for entry in entries if entry["state"] == "certified"]
    if report.get("certified_exact_keys") != certified:
        raise ValueError("certified_exact_keys does not match entry lifecycle")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Reduce normalized archetype targets to deterministic JSON")
    parser.add_argument("--input", required=True, help="JSON array of normalized target records")
    parser.add_argument("--output", help="optional output path")
    args = parser.parse_args(argv)
    with open(args.input, encoding="utf-8") as handle:
        records = json.load(handle)
    report = build_catalog(records)
    output = canonical_json(report) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(output)
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
