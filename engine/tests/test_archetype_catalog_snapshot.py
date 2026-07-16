"""Authoritative source enumeration and snapshot tests for #1098."""
import copy
import importlib.util
import json
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
PATH = os.path.join(ROOT, "scripts", "archetype_catalog_snapshot.py")
FIXTURE = os.path.join(ROOT, "scripts", "__tests__", "fixtures", "archetype_catalog_source.json")
spec = importlib.util.spec_from_file_location("archetype_catalog_snapshot_test", PATH)
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


def source():
    with open(FIXTURE, encoding="utf-8") as handle:
        return json.load(handle)


def test_campaign_roster_is_15_and_explicitly_excludes_heartbeat_safety():
    assert len(snapshot.CAMPAIGN_STRATEGIES) == 15
    assert snapshot.CAMPAIGN_STRATEGIES == snapshot.EXPECTED_CAMPAIGN_STRATEGIES
    assert "heartbeat_safety" not in snapshot.CAMPAIGN_STRATEGIES


def test_snapshot_is_reproducible_and_reconciles_count_only_baseline():
    first = snapshot.build_snapshot(source())
    second = snapshot.build_snapshot(copy.deepcopy(source()))
    assert first == second
    assert first["snapshot_hash"].startswith("sha256:")
    assert first["denominator"]["current"] == len(first["entries"])
    assert sum(line["delta"] for line in first["reconciliation"]) == first["denominator"]["delta"]
    assert {item["id"] for item in first["drift"]} == {
        "runtime-vs-campaign", "matrix-vs-enabled-bench", "has-mini-vs-map",
    }
    strategy_types = {strategy for entry in first["entries"] for strategy in entry["strategy_types"]}
    assert strategy_types == set(snapshot.CAMPAIGN_STRATEGIES)


def test_schema_driven_enumeration_covers_scales_bands_and_mechanics():
    report = snapshot.build_snapshot(source())
    keys = {entry["key"] for entry in report["entries"]}
    assert any("|micro|" in key for key in keys)
    assert any("|standard|" in key for key in keys)
    assert any("|tight" in key for key in keys)
    assert any("|mid" in key for key in keys)
    assert any("|wide" in key for key in keys)
    assert any("|limit_scalp|" in key for key in keys)
    assert any("|stop_breakout|" in key for key in keys)
    assert any("|limit_revert|" in key for key in keys)


def test_current_exact_fingerprint_controls_certified_state():
    data = source()
    winner = next(row for row in data["winners"] if row["strategy_type_id"] == "trend")
    record = {
        "instrument_id": winner["instrument_id"],
        "contract_size": winner["contract_size"],
        "strategy_type_id": winner["strategy_type_id"],
        "slippage_tier": snapshot._slippage_tier(winner["strategy_type_id"]),
        "sl_ticks": winner["parameters"]["sl_ticks"],
    }
    key = snapshot.catalog.derive_key(record)
    data["current_evidence"] = [{
        "archetype_key": key,
        "key_schema_version": snapshot.catalog.KEY_SCHEMA_VERSION,
        "execution_fingerprint": snapshot.catalog.execution_fingerprint(key),
        "fingerprint_schema_version": snapshot.catalog.FINGERPRINT_SCHEMA_VERSION,
        "status": "archetype_verified",
        "lifecycle_status": "certified",
    }]
    report = snapshot.build_snapshot(data)
    assert key in report["certified_exact_keys"]


def test_unknown_source_or_evidence_schema_fails_loud():
    data = source()
    data["source_schema_version"] = "unknown/v9"
    with pytest.raises(ValueError, match="source schema"):
        snapshot.build_snapshot(data)

    data = source()
    winner = data["winners"][0]
    record = {
        "instrument_id": winner["instrument_id"], "contract_size": winner["contract_size"],
        "strategy_type_id": winner["strategy_type_id"],
        "slippage_tier": snapshot._slippage_tier(winner["strategy_type_id"]),
        "sl_ticks": winner["parameters"]["sl_ticks"],
    }
    data["current_evidence"] = [{
        "archetype_key": snapshot.catalog.derive_key(record),
        "key_schema_version": "unknown/v9",
        "execution_fingerprint": "bad",
        "fingerprint_schema_version": snapshot.catalog.FINGERPRINT_SCHEMA_VERSION,
    }]
    with pytest.raises(ValueError, match="unknown key schema"):
        snapshot.build_snapshot(data)
