"""#1110 sync input checks stay pure until an explicit apply opens a database."""
import copy
import importlib.util
import json
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def load(name):
    path = os.path.join(ROOT, "scripts", name)
    spec = importlib.util.spec_from_file_location(name.replace(".", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snapshot = load("archetype_catalog_snapshot.py")
sync = load("archetype_catalog_sync.py")
FIXTURE = os.path.join(ROOT, "scripts", "__tests__", "fixtures", "archetype_catalog_source.json")


def report():
    with open(FIXTURE, encoding="utf-8") as handle:
        return snapshot.build_snapshot(json.load(handle))


def test_sync_flattens_exact_identity_maps_without_key_level_smearing():
    params = sync._target_params(report())
    assert params
    rsi = next(item for item in params if item["strategy_type_id"] == "rsi_bounce" and item["candidate_supply"])
    same_key_peers = [item for item in params if item["entry"]["key"] == rsi["entry"]["key"]]
    assert rsi["candidate_winner_ids"] == '["33333333-3333-4333-8333-333333333333"]'
    assert any(item["target_id"] != rsi["target_id"] and item["candidate_winner_ids"] == "[]" for item in same_key_peers)


def test_sync_rejects_empty_or_non_uuid_positive_candidate_maps_before_apply():
    broken = copy.deepcopy(report())
    target = next(target for entry in broken["entries"] for target in entry["targets"] if target["candidate_supply"])
    target["candidate_winner_ids"] = []
    with pytest.raises(ValueError, match="candidate count does not match map"):
        sync._target_params(broken)

    broken = copy.deepcopy(report())
    target = next(target for entry in broken["entries"] for target in entry["targets"] if target["candidate_supply"])
    target["candidate_winner_ids"] = ["not-a-uuid"]
    with pytest.raises(ValueError, match="UUID"):
        sync._target_params(broken)
