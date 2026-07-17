"""Authoritative source enumeration and snapshot tests for #1098."""
import copy
import importlib.util
import json
import os
from types import SimpleNamespace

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


def winner_key(row):
    return snapshot.catalog.derive_key({
        "instrument_id": row["instrument_id"], "contract_size": row["contract_size"],
        "strategy_type_id": row["strategy_type_id"],
        "slippage_tier": snapshot._slippage_tier(row["strategy_type_id"]),
        "sl_ticks": row["parameters"]["sl_ticks"],
    })


def test_campaign_roster_is_runtime_derived_and_excludes_only_archived_strategies(monkeypatch):
    assert len(snapshot.campaign_strategies()) == 15
    assert "heartbeat_safety" not in snapshot.campaign_strategies()
    monkeypatch.setitem(snapshot.STRATEGY_REGISTRY, "new_strategy", SimpleNamespace(
        slippage_tier="standard", parameter_schema={"sl_ticks": {"type": "int", "min": 4, "max": 100, "default": 20}},
    ))
    report = snapshot.build_snapshot(source())
    assert any("type:new_strategy" in entry["key"] for entry in report["entries"])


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
    assert strategy_types == set(snapshot.campaign_strategies())


def test_effective_optimizer_ranges_cover_reachable_scales_bands_and_mechanics():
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

    scaled = source()
    scaled["firms"] = ["apex"]
    scaled["instruments"] = [{"instrument_id": "M2K.v.0", "active": True, "tick_value": 0.5}]
    for row in scaled["winners"]:
        row["instrument_id"] = "M2K.v.0"
    scaled_report = snapshot.build_snapshot(scaled)
    assert {entry["key"].rsplit("|", 1)[-1] for entry in scaled_report["entries"]} == {"wide"}


def test_current_exact_fingerprint_controls_certified_state_and_survives_no_supply():
    data = source()
    winner = next(row for row in data["winners"] if row["strategy_type_id"] == "trend")
    key = winner_key(winner)
    data["current_evidence"] = [{
        "archetype_key": key,
        "key_schema_version": snapshot.catalog.KEY_SCHEMA_VERSION,
        "execution_fingerprint": snapshot.catalog.execution_fingerprint(key),
        "fingerprint_schema_version": snapshot.catalog.FINGERPRINT_SCHEMA_VERSION,
        "status": "archetype_verified",
        "lifecycle_status": "certified",
    }]
    data["winners"] = [row for row in data["winners"] if row["strategy_type_id"] != "trend"]
    report = snapshot.build_snapshot(data)
    assert key in report["certified_exact_keys"]


def test_legacy_evidence_is_historical_only_not_a_generation_failure():
    data = source()
    key = winner_key(data["winners"][0])
    data["current_evidence"] = [{
        "archetype_key": key,
        "key_schema_version": "archetype-key/legacy-v0",
        "execution_fingerprint": "legacy:abc",
        "fingerprint_schema_version": "execution-fingerprint/legacy-v0",
        "status": "archetype_verified",
    }]
    report = snapshot.build_snapshot(data)
    assert key not in report["certified_exact_keys"]


def test_candidate_supply_excludes_inactive_versions_and_refresh_bench_rejections():
    data = source()
    orb = next(row for row in data["winners"] if row["strategy_type_id"] == "orb")
    key = winner_key(orb)
    baseline = next(entry for entry in snapshot.build_snapshot(data)["entries"] if entry["key"] == key)["supply"]
    inactive = copy.deepcopy(orb)
    inactive.update(id="inactive-version", instrument_id="ES.v.1")
    invalid = copy.deepcopy(orb)
    invalid.update(id="negative", net_profit=-1, trials_at_discovery=0, apex_potential_score=None)
    data["winners"].extend([inactive, invalid])
    actual = next(entry for entry in snapshot.build_snapshot(data)["entries"] if entry["key"] == key)["supply"]
    assert actual == baseline


def test_exact_target_maps_rehash_and_do_not_smear_same_key_candidates():
    report = snapshot.build_snapshot(source())
    shared = next(entry for entry in report["entries"] if len(entry["targets"]) > 1)
    by_strategy = {target["strategy_type_id"]: target for target in shared["targets"]}
    assert len(by_strategy) > 1
    for target in shared["targets"]:
        assert target["target_id"] == snapshot.catalog.target_id_for_identity(target["target_identity"])
        assert target["candidate_supply"] == len(target["candidate_winner_ids"])
        assert target["edge_validated_supply"] == len(target["edge_candidate_winner_ids"])
    # The fixture only has an orb candidate, so candidate maps belonging to
    # another exact identity in its semantic key must remain empty.
    orb = next(target for entry in report["entries"] for target in entry["targets"]
               if target["strategy_type_id"] == "orb" and target["candidate_supply"] > 0)
    peers = next(entry for entry in report["entries"] if orb in entry["targets"])["targets"]
    assert any(target["target_id"] != orb["target_id"] and not target["candidate_winner_ids"] for target in peers)


def test_unknown_or_incomplete_source_fails_loud():
    data = source()
    data["source_schema_version"] = "unknown/v9"
    with pytest.raises(ValueError, match="source schema"):
        snapshot.build_snapshot(data)

    for field in snapshot.REQUIRED_SOURCE_LISTS:
        data = source()
        del data[field]
        with pytest.raises(ValueError, match=field):
            snapshot.build_snapshot(data)

    data = source()
    data["instruments"] = []
    with pytest.raises(ValueError, match="non-empty"):
        snapshot.build_snapshot(data)


def test_unknown_or_duplicate_semantic_evidence_fails_loud():
    data = source()
    key = winner_key(data["winners"][0])
    bad = {
        "archetype_key": key, "key_schema_version": "unknown/v9",
        "execution_fingerprint": "bad",
        "fingerprint_schema_version": snapshot.catalog.FINGERPRINT_SCHEMA_VERSION,
    }
    data["current_evidence"] = [bad]
    with pytest.raises(ValueError, match="unknown evidence schema"):
        snapshot.build_snapshot(data)

    data = source()
    good = {
        "archetype_key": key, "key_schema_version": snapshot.catalog.KEY_SCHEMA_VERSION,
        "execution_fingerprint": snapshot.catalog.execution_fingerprint(key),
        "fingerprint_schema_version": snapshot.catalog.FINGERPRINT_SCHEMA_VERSION,
    }
    data["current_evidence"] = [good, dict(good)]
    with pytest.raises(ValueError, match="duplicate current evidence"):
        snapshot.build_snapshot(data)
