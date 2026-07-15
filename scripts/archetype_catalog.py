#!/usr/bin/env python3
"""Deterministic, read-only archetype catalog (issue #1098).

This module deliberately imports the deployed key derivation from
``archetype_verify``.  It accepts JSON records from a separately-authorized
snapshot/export; it never opens a database and has no write mode.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from collections import Counter

KEY_SCHEMA_VERSION = "archetype-key/v1"
FINGERPRINT_SCHEMA_VERSION = "execution-fingerprint/v1"
BLOCKERS = frozenset(("no_supply", "no_edge_validated", "instrument_unavailable", "roll", "other"))
LIFECYCLE = frozenset(("theoretical", "candidate_backed", "eligible", "certifying", "certified", "blocked", "superseded"))
# These are explicit semantic contracts, not source hashes: unrelated commits and
# calendar time cannot affect a certificate fingerprint.

def _load_verifier():
    path = os.path.join(os.path.dirname(__file__), "archetype_verify.py")
    spec = importlib.util.spec_from_file_location("archetype_verify_for_catalog", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

_verifier = _load_verifier()
KEY_SCHEMA_VERSION = _verifier.ARCHETYPE_KEY_SCHEMA_VERSION
FINGERPRINT_SCHEMA_VERSION = _verifier.EXECUTION_FINGERPRINT_SCHEMA_VERSION
SEMANTIC_COMPONENTS = _verifier.EXECUTION_FINGERPRINT_COMPONENTS

def derive_key(record):
    """Call the production derivation; do not duplicate its taxonomy."""
    return _verifier.derive_archetype_key(
        record.get("instrument_id"), record.get("contract_size"),
        record.get("strategy_type_id"), record.get("slippage_tier", "standard"),
        record.get("sl_ticks"),
    )

def execution_fingerprint(key, components=None, *, key_schema_version=KEY_SCHEMA_VERSION,
                          fingerprint_schema_version=FINGERPRINT_SCHEMA_VERSION):
    if key_schema_version != KEY_SCHEMA_VERSION or fingerprint_schema_version != FINGERPRINT_SCHEMA_VERSION:
        raise ValueError("unknown key/fingerprint schema version")
    return _verifier.derive_execution_fingerprint(key, components)

def _state(record):
    if record.get("superseded"):
        return "superseded", None
    if not record.get("instrument_active", True):
        return "blocked", "instrument_unavailable"
    if record.get("roll"):
        return "blocked", "roll"
    supply = int(record.get("supply", 0) or 0)
    edge = int(record.get("edge_validated_supply", 0) or 0)
    if supply <= 0:
        # An explicitly enumerated code-valid target stays visible even while
        # discovery has no candidate supply. Observed-only inputs retain the
        # conservative blocked state below.
        if record.get("theoretical"):
            return "theoretical", "no_supply"
        return "blocked", "no_supply"
    if edge <= 0:
        return "candidate_backed", "no_edge_validated"
    if record.get("certified"):
        return "certified", None
    if record.get("certifying"):
        return "certifying", None
    return "eligible", None

def build_catalog(records, *, baseline_denominator=136):
    """Build stable JSON-ready catalog from normalized target records.

    Records are already candidate-shaped using refresh_bench's discovery-volume
    threshold (10). Multiple records for a key are folded deterministically.
    """
    folded = {}
    for raw in records:
        record = dict(raw)
        key = derive_key(record)
        prior = folded.get(key)
        if prior is None:
            folded[key] = record
        else:
            # sum supply/evidence but preserve any hard blocker or lifecycle proof
            prior["supply"] = int(prior.get("supply", 0) or 0) + int(record.get("supply", 0) or 0)
            prior["edge_validated_supply"] = int(prior.get("edge_validated_supply", 0) or 0) + int(record.get("edge_validated_supply", 0) or 0)
            for flag in ("instrument_active", "roll", "certifying", "certified", "superseded"):
                if flag in record: prior[flag] = bool(prior.get(flag)) or bool(record.get(flag))
    entries = []
    for key in sorted(folded):
        r = folded[key]
        state, blocker = _state(r)
        entry = {"key": key, "key_schema_version": KEY_SCHEMA_VERSION,
                 "execution_fingerprint": execution_fingerprint(key),
                 "state": state, "blocker": blocker,
                 "supply": int(r.get("supply", 0) or 0),
                 "edge_validated_supply": int(r.get("edge_validated_supply", 0) or 0),
                 "lane": 4 if state == "certified" else (3 if state == "certifying" else (2 if state == "eligible" else (1 if state == "candidate_backed" else 0)))}
        entries.append(entry)
    states, lanes, blockers = Counter(e["state"] for e in entries), Counter(str(e["lane"]) for e in entries), Counter(e["blocker"] for e in entries if e["blocker"])
    denominator = len(entries)
    return {"catalog_schema_version": "archetype-catalog/v1", "candidate_shaping": {"source": "scripts/refresh_bench.ts", "minimum_discovery_volume": 10},
            "denominator": {"baseline": baseline_denominator, "current": denominator, "delta": denominator-baseline_denominator,
                            "explanation": "Baseline 136 was the planning snapshot; current denominator is derived from current candidate-shaping inputs."},
            "counts": {"states": {x: states[x] for x in sorted(LIFECYCLE)}, "lanes": {str(x): lanes[str(x)] for x in range(5)}, "blockers": {x: blockers[x] for x in sorted(BLOCKERS)}},
            "fingerprint_components": SEMANTIC_COMPONENTS, "entries": entries}

def main(argv=None):
    p = argparse.ArgumentParser(description="Read-only deterministic archetype catalog")
    p.add_argument("--input", required=True, help="JSON array of candidate-shaped records")
    p.add_argument("--output", help="optional JSON output path (never DB)")
    args = p.parse_args(argv)
    with open(args.input) as fh: records = json.load(fh)
    report = build_catalog(records)
    output = json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    if args.output:
        with open(args.output, "w") as fh: fh.write(output)
    else: print(output, end="")
    return 0

if __name__ == "__main__": raise SystemExit(main())
