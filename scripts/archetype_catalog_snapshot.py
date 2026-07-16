#!/usr/bin/env python3
"""Generate the authoritative archetype target snapshot from exported DB facts (#1098).

The export supplies mutable facts (instruments, winners, firms, evidence). Strategy,
scale, key, fingerprint, and firm-policy semantics come from production code.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections import defaultdict
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE_ROOT = os.path.join(REPO_ROOT, "engine")
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from src.config import HAS_MINI_INSTRUMENTS, MINI_INSTRUMENT_MAP, INSTRUMENT_PARAM_OVERRIDES  # noqa: E402
from src.core.firm_instrument_matrix import ALLOWED, CAVEAT, FIRMS, availability  # noqa: E402
from src.strategies import STRATEGY_REGISTRY  # noqa: E402

CATALOG_PATH = os.path.join(REPO_ROOT, "scripts", "archetype_catalog.py")
_spec = importlib.util.spec_from_file_location("archetype_catalog_snapshot_model", CATALOG_PATH)
catalog = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(catalog)

CAMPAIGN_STRATEGIES = tuple(sorted(name for name in STRATEGY_REGISTRY if name != "heartbeat_safety"))
EXPECTED_CAMPAIGN_STRATEGIES = (
    "bb_fade", "bb_squeeze", "donchian", "grid_scalp", "keltner", "micro_scalp",
    "mr", "orb", "rsi_bounce", "session_mom", "stoch_pop", "trend", "trend_mtf",
    "va", "vwap_bands",
)


def _validate_source(source: dict[str, Any]) -> None:
    if source.get("source_schema_version") != catalog.SOURCE_SCHEMA_VERSION:
        raise ValueError("unknown archetype source schema version")
    if CAMPAIGN_STRATEGIES != EXPECTED_CAMPAIGN_STRATEGIES:
        raise ValueError(f"production campaign roster drifted: {CAMPAIGN_STRATEGIES}")
    if not isinstance(source.get("instruments"), list) or not isinstance(source.get("winners"), list):
        raise ValueError("source requires instruments[] and winners[]")


def _slippage_tier(strategy_type: str) -> str:
    strategy = STRATEGY_REGISTRY.get(strategy_type)
    if strategy is None or strategy_type == "heartbeat_safety":
        raise ValueError(f"unknown campaign strategy: {strategy_type}")
    tier = getattr(strategy, "slippage_tier", None)
    if tier not in {"standard", "aggressive", "pessimistic"}:
        raise ValueError(f"unknown slippage tier for {strategy_type}: {tier}")
    return tier


def _sl_schema(strategy_type: str, instrument_id: str) -> dict[str, Any]:
    strategy = STRATEGY_REGISTRY[strategy_type]
    schema = dict(strategy.parameter_schema.get("sl_ticks") or {})
    override = (INSTRUMENT_PARAM_OVERRIDES.get(instrument_id) or {}).get("sl_ticks")
    if override:
        schema.update(override)
    if not {"min", "max"}.issubset(schema):
        raise ValueError(f"strategy {strategy_type} has no bounded sl_ticks schema")
    schema.setdefault("default", schema["min"])
    return schema


def _band_representatives(strategy_type: str, instrument_id: str) -> list[float]:
    schema = _sl_schema(strategy_type, instrument_id)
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
    return any(state in {ALLOWED, CAVEAT} for state in states.values()), states


def _candidate_rows(source: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for winner in source["winners"]:
        strategy_type = str(winner.get("strategy_type_id") or "")
        if strategy_type not in CAMPAIGN_STRATEGIES:
            continue
        parameters = winner.get("parameters") or {}
        if "sl_ticks" not in parameters:
            raise ValueError(f"winner {winner.get('id')} lacks sl_ticks")
        record = {
            "instrument_id": winner["instrument_id"],
            "contract_size": winner["contract_size"],
            "strategy_type_id": strategy_type,
            "slippage_tier": _slippage_tier(strategy_type),
            "sl_ticks": parameters["sl_ticks"],
        }
        by_key[catalog.derive_key(record)].append(winner)
    return by_key


def build_snapshot(source: dict[str, Any], *, baseline_denominator: int = 136) -> dict[str, Any]:
    _validate_source(source)
    instruments = sorted(
        (row for row in source["instruments"] if bool(row.get("active"))),
        key=lambda row: str(row["instrument_id"]),
    )
    winners = list(source["winners"])
    candidate_by_key = _candidate_rows(source)
    evidence = {row["archetype_key"]: row for row in source.get("current_evidence", [])}
    history: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in source.get("certificate_history", []):
        history[row["archetype_key"]].append(row)
    roll_blocked = set(source.get("roll_blocked_instruments", []))
    firms = [str(firm).lower() for firm in source.get("firms", [])]

    records = []
    for instrument in instruments:
        instrument_id = str(instrument["instrument_id"])
        firm_allowed, firm_states = _firm_context(firms, instrument_id)
        for strategy_type in CAMPAIGN_STRATEGIES:
            tier = _slippage_tier(strategy_type)
            for contract_size in _scale_representatives(instrument_id, winners):
                for sl_ticks in _band_representatives(strategy_type, instrument_id):
                    base = {
                        "instrument_id": instrument_id,
                        "contract_size": contract_size,
                        "strategy_type_id": strategy_type,
                        "slippage_tier": tier,
                        "sl_ticks": sl_ticks,
                    }
                    key = catalog.derive_key(base)
                    fingerprint = catalog.execution_fingerprint(key)
                    candidates = candidate_by_key.get(key, [])
                    candidate_ids = [str(row["id"]) for row in candidates if int(row.get("discovery_volume", 0)) >= 10]
                    edge_candidates = [
                        str(row["id"]) for row in candidates
                        if int(row.get("discovery_volume", 0)) >= 10 and row.get("edge_status") == "edge_validated"
                    ]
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
                    target_identity = {
                        "strategy_type_id": strategy_type,
                        "instrument_id": instrument_id,
                        "contract_scale": catalog._verifier.contract_scale(contract_size),
                        "bracket_band": catalog._verifier.bracket_band(sl_ticks),
                    }
                    records.append({
                        **base,
                        "target_id": catalog.content_hash(target_identity),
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
         "detail": {"runtime": len(STRATEGY_REGISTRY), "campaign": len(CAMPAIGN_STRATEGIES), "excluded": ["heartbeat_safety"]}},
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
