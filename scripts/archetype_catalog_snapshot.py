#!/usr/bin/env python3
"""Generate the authoritative archetype target snapshot from exported DB facts (#1098).

The export supplies mutable facts (instruments, winners, firms, evidence). Strategy,
scale, key, fingerprint, and firm-policy semantics come from production code.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import sys
from collections import defaultdict
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE_ROOT = os.path.join(REPO_ROOT, "engine")
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from src.config import HAS_MINI_INSTRUMENTS, MINI_INSTRUMENT_MAP, INSTRUMENT_PARAM_OVERRIDES  # noqa: E402
from src.core.firm_instrument_matrix import ALLOWED, FIRMS, availability  # noqa: E402
from src.learning.bayesian import effective_int_parameter_range  # noqa: E402
from src.strategies import STRATEGY_REGISTRY  # noqa: E402

CATALOG_PATH = os.path.join(REPO_ROOT, "scripts", "archetype_catalog.py")
_spec = importlib.util.spec_from_file_location("archetype_catalog_snapshot_model", CATALOG_PATH)
catalog = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(catalog)

ARCHIVED_STRATEGIES = frozenset({"heartbeat_safety"})
REQUIRED_SOURCE_LISTS = (
    "instruments", "winners", "firms", "current_evidence",
    "certificate_history", "roll_blocked_instruments",
)


def campaign_strategies() -> tuple[str, ...]:
    return tuple(sorted(name for name in STRATEGY_REGISTRY if name not in ARCHIVED_STRATEGIES))


def _validate_source(source: dict[str, Any]) -> None:
    if source.get("source_schema_version") != catalog.SOURCE_SCHEMA_VERSION:
        raise ValueError("unknown archetype source schema version")
    for name in REQUIRED_SOURCE_LISTS:
        if not isinstance(source.get(name), list):
            raise ValueError(f"source requires {name}[]")
    if not source["instruments"] or not source["winners"] or not source["firms"]:
        raise ValueError("source instruments, winners, and firms must be non-empty")
    for name in ("instrument_snapshot_version", "firm_matrix_version"):
        if not isinstance(source.get(name), str) or not source[name].strip():
            raise ValueError(f"source requires non-empty {name}")
    for row in source["instruments"]:
        if not isinstance(row, dict) or not isinstance(row.get("instrument_id"), str):
            raise ValueError("every instrument requires instrument_id")
        if not isinstance(row.get("active"), bool):
            raise ValueError(f"instrument {row.get('instrument_id')} requires boolean active")
        tick_value = row.get("tick_value")
        if row["active"] and (
            not isinstance(tick_value, (int, float))
            or not math.isfinite(float(tick_value))
            or float(tick_value) <= 0
        ):
            raise ValueError(f"active instrument {row['instrument_id']} requires finite positive tick_value")


def _slippage_tier(strategy_type: str) -> str:
    strategy = STRATEGY_REGISTRY.get(strategy_type)
    if strategy is None or strategy_type == "heartbeat_safety":
        raise ValueError(f"unknown campaign strategy: {strategy_type}")
    tier = getattr(strategy, "slippage_tier", None)
    if tier not in {"standard", "aggressive", "pessimistic"}:
        raise ValueError(f"unknown slippage tier for {strategy_type}: {tier}")
    return tier


def _sl_schema(strategy_type: str, instrument_id: str, tick_value: float) -> dict[str, Any]:
    strategy = STRATEGY_REGISTRY[strategy_type]
    schema = dict(strategy.parameter_schema.get("sl_ticks") or {})
    if not {"min", "max"}.issubset(schema):
        raise ValueError(f"strategy {strategy_type} has no bounded sl_ticks schema")
    override = (INSTRUMENT_PARAM_OVERRIDES.get(instrument_id) or {}).get("sl_ticks")
    minimum, maximum = effective_int_parameter_range(
        "sl_ticks", schema, tick_value=tick_value, override=override,
    )
    return {"min": minimum, "max": maximum, "default": min(max(int(schema.get("default", minimum)), minimum), maximum)}


def _band_representatives(strategy_type: str, instrument_id: str, tick_value: float) -> list[float]:
    schema = _sl_schema(strategy_type, instrument_id, tick_value)
    minimum, maximum = float(schema["min"]), float(schema["max"])
    candidates = [float(schema["default"]), minimum, maximum, 16.0, 17.0, 40.0, 41.0]
    by_band: dict[str, float] = {}
    for value in candidates:
        if minimum <= value <= maximum:
            by_band.setdefault(catalog._verifier.bracket_band(value), value)
    return [by_band[band] for band in ("tight", "mid", "wide") if band in by_band]


def _scale_representatives(instrument_id: str, winners: list[dict[str, Any]]) -> list[float]:
    values = {1.0}
    if instrument_id in HAS_MINI_INSTRUMENTS:
        values.add(0.5)
    for winner in winners:
        if winner.get("instrument_id") == instrument_id and winner.get("contract_size") is not None:
            values.add(float(winner["contract_size"]))
    # Key identity is micro/standard. Retain one deterministic representative per class.
    by_scale: dict[str, float] = {}
    for value in sorted(values):
        by_scale.setdefault(catalog._verifier.contract_scale(value), value)
    return [by_scale[name] for name in ("micro", "standard") if name in by_scale]


def _firm_context(firms: list[str], instrument_id: str) -> tuple[bool, dict[str, str]]:
    states: dict[str, str] = {}
    for firm in sorted(set(firms)):
        if firm not in FIRMS:
            raise ValueError(f"unknown firm in source: {firm}")
        states[firm] = availability(firm, instrument_id).state
    return any(state == ALLOWED for state in states.values()), states


def _is_candidate(winner: dict[str, Any]) -> bool:
    return (
        int(winner["discovery_volume"]) >= 10
        and float(winner["net_profit"]) > 0
        and int(winner["trials_at_discovery"]) > 0
        and winner["apex_potential_score"] is not None
        and winner["backtest_data_end"] is not None
        and not winner["already_seated"]
    )


def _candidate_rows(source: dict[str, Any], active_instrument_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Index candidates by exact target identity, never by semantic key alone."""
    by_target_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    required = {
        "id", "instrument_id", "strategy_type_id", "contract_size", "parameters",
        "discovery_volume", "edge_status", "enrollment_eligible", "net_profit",
        "trials_at_discovery", "apex_potential_score", "backtest_data_end", "already_seated",
    }
    strategies = set(campaign_strategies())
    for winner in source["winners"]:
        if not isinstance(winner, dict) or not required.issubset(winner):
            missing = sorted(required - set(winner if isinstance(winner, dict) else {}))
            raise ValueError(f"winner source row missing fields: {missing}")
        strategy_type = str(winner["strategy_type_id"])
        if strategy_type in ARCHIVED_STRATEGIES:
            continue
        if strategy_type not in strategies:
            raise ValueError(f"winner {winner['id']} has unknown strategy {strategy_type}")
        if winner["instrument_id"] not in active_instrument_ids:
            continue
        if not isinstance(winner["already_seated"], bool) or not isinstance(winner["enrollment_eligible"], bool):
            raise ValueError(f"winner {winner['id']} requires boolean seat/enrollment flags")
        parameters = winner["parameters"]
        if not isinstance(parameters, dict) or "sl_ticks" not in parameters:
            raise ValueError(f"winner {winner['id']} lacks sl_ticks")
        identity = {
            "strategy_type_id": strategy_type,
            "instrument_id": winner["instrument_id"],
            "contract_scale": catalog._verifier.contract_scale(winner["contract_size"]),
            "bracket_band": catalog._verifier.bracket_band(parameters["sl_ticks"]),
        }
        by_target_id[catalog.target_id_for_identity(identity)].append(winner)
    return by_target_id


def build_snapshot(source: dict[str, Any], *, baseline_denominator: int = 136) -> dict[str, Any]:
    _validate_source(source)
    instruments = sorted(
        (row for row in source["instruments"] if row["active"]),
        key=lambda row: str(row["instrument_id"]),
    )
    if not instruments:
        raise ValueError("source has no active instruments")
    active_instrument_ids = {str(row["instrument_id"]) for row in instruments}
    winners = list(source["winners"])
    candidate_by_target_id = _candidate_rows(source, active_instrument_ids)
    evidence: dict[str, dict[str, Any]] = {}
    legacy_evidence: list[dict[str, Any]] = []
    for row in source["current_evidence"]:
        if not isinstance(row, dict) or "archetype_key" not in row:
            raise ValueError("every current_evidence row requires archetype_key")
        key_schema = row.get("key_schema_version")
        fingerprint_schema = row.get("fingerprint_schema_version")
        if (key_schema, fingerprint_schema) == ("archetype-key/legacy-v0", "execution-fingerprint/legacy-v0"):
            legacy_evidence.append(row)
            continue
        if key_schema != catalog.KEY_SCHEMA_VERSION or fingerprint_schema != catalog.FINGERPRINT_SCHEMA_VERSION:
            raise ValueError(f"unknown evidence schema for {row['archetype_key']}")
        if row["archetype_key"] in evidence:
            raise ValueError(f"duplicate current evidence for {row['archetype_key']}")
        evidence[row["archetype_key"]] = row
    history: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in source["certificate_history"] + legacy_evidence:
        if not isinstance(row, dict) or "archetype_key" not in row:
            raise ValueError("every certificate history row requires archetype_key")
        history[row["archetype_key"]].append(row)
    roll_blocked = set(source["roll_blocked_instruments"])
    firms = [str(firm).lower() for firm in source["firms"]]
    strategies = campaign_strategies()

    records = []
    for instrument in instruments:
        instrument_id = str(instrument["instrument_id"])
        tick_value = float(instrument["tick_value"])
        firm_allowed, firm_states = _firm_context(firms, instrument_id)
        contract_sizes = _scale_representatives(instrument_id, winners)
        for strategy_type in strategies:
            tier = _slippage_tier(strategy_type)
            for contract_size in contract_sizes:
                for sl_ticks in _band_representatives(strategy_type, instrument_id, tick_value):
                    base = {
                        "instrument_id": instrument_id,
                        "contract_size": contract_size,
                        "strategy_type_id": strategy_type,
                        "slippage_tier": tier,
                        "sl_ticks": sl_ticks,
                    }
                    key = catalog.derive_key(base)
                    fingerprint = catalog.execution_fingerprint(key)
                    target_identity = {
                        "strategy_type_id": strategy_type,
                        "instrument_id": instrument_id,
                        "contract_scale": catalog._verifier.contract_scale(contract_size),
                        "bracket_band": catalog._verifier.bracket_band(sl_ticks),
                    }
                    target_id = catalog.target_id_for_identity(target_identity)
                    candidates = candidate_by_target_id.get(target_id, [])
                    candidate_ids = sorted(str(row["id"]) for row in candidates if _is_candidate(row))
                    edge_candidates = sorted(
                        str(row["id"]) for row in candidates
                        if _is_candidate(row) and row["edge_status"] == "edge_validated"
                    )
                    blockers = set()
                    if edge_candidates and not any(bool(row.get("enrollment_eligible", False)) for row in candidates if str(row["id"]) in edge_candidates):
                        blockers.add("enrollment_guard")
                    current = evidence.get(key, {})
                    if current:
                        if current.get("key_schema_version") != catalog.KEY_SCHEMA_VERSION:
                            raise ValueError(f"unknown key schema for evidence {key}")
                        if current.get("fingerprint_schema_version") != catalog.FINGERPRINT_SCHEMA_VERSION:
                            raise ValueError(f"unknown fingerprint schema for evidence {key}")
                        if current.get("execution_fingerprint") != fingerprint:
                            raise ValueError(f"current evidence fingerprint mismatch for {key}")
                    superseded = sorted({
                        row["execution_fingerprint"] for row in history.get(key, [])
                        if row.get("superseded_at") or row.get("event_type") == "superseded"
                    })
                    records.append({
                        **base,
                        "target_id": target_id,
                        "target_identity": target_identity,
                        "execution_fingerprint": fingerprint,
                        "instrument_active": True,
                        "firm_allowed": firm_allowed,
                        "firm_states": firm_states,
                        "roll_blocked": instrument_id in roll_blocked,
                        "candidate_ids": candidate_ids,
                        "edge_candidate_ids": edge_candidates,
                        "blockers": sorted(blockers),
                        "certified": current.get("status") == "archetype_verified" and current.get("lifecycle_status") == "certified",
                        "certifying": current.get("lifecycle_status") == "certifying",
                        "reopened": current.get("latest_event_type") == "reopened",
                        "contributing_seat_ids": current.get("contributing_seat_ids", []),
                        "contributing_winner_ids": current.get("contributing_winner_ids", []),
                        "superseded_fingerprints": superseded,
                    })

    matrix_only = sorted(set(FIRMS) - set(firms))
    bench_only = sorted(set(firms) - set(FIRMS))
    mini_map_only = sorted(set(MINI_INSTRUMENT_MAP) - set(HAS_MINI_INSTRUMENTS))
    drift = [
        {"kind": "strategy_roster", "id": "runtime-vs-campaign", "impact": 0,
         "detail": {"runtime": len(STRATEGY_REGISTRY), "campaign": len(strategies), "excluded": ["heartbeat_safety"]}},
        {"kind": "firm_roster", "id": "matrix-vs-enabled-bench", "impact": 0,
         "detail": {"matrix": len(FIRMS), "enabled_bench": len(firms), "matrix_only": matrix_only, "bench_only": bench_only}},
        {"kind": "mini_support", "id": "has-mini-vs-map", "impact": 0,
         "detail": {"map_only": mini_map_only}},
    ]
    return catalog.build_catalog(
        records,
        baseline_denominator=baseline_denominator,
        source_versions={
            "source_schema": source["source_schema_version"],
            "instrument_snapshot": source.get("instrument_snapshot_version"),
            "firm_matrix": source.get("firm_matrix_version"),
            "strategy_roster": "campaign-strategies/v1",
        },
        drift=drift,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate authoritative archetype catalog snapshot")
    parser.add_argument("--input", required=True, help="read-only exported mutable facts JSON")
    parser.add_argument("--output", help="optional snapshot output path")
    parser.add_argument("--baseline", type=int, default=136)
    args = parser.parse_args(argv)
    with open(args.input, encoding="utf-8") as handle:
        source = json.load(handle)
    report = build_snapshot(source, baseline_denominator=args.baseline)
    output = catalog.canonical_json(report) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(output)
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
