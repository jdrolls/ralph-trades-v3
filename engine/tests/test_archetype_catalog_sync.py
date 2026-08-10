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


# --- #1099 unattended publication envelope ---------------------------------


def published_from(report_dict, **overrides):
    """The currently-published snapshot shape that `report_dict` would republish."""
    current = {
        "catalog_schema_version": report_dict["catalog_schema_version"],
        "key_schema_version": report_dict["key_schema_version"],
        "fingerprint_schema_version": report_dict["fingerprint_schema_version"],
        "current_denominator": report_dict["denominator"]["current"],
        "target_count": sum(len(entry["targets"]) for entry in report_dict["entries"]),
    }
    current.update(overrides)
    return current


def test_unattended_envelope_admits_a_same_shape_republication():
    current = report()
    assert sync.evaluate_unattended_envelope(current, published_from(current)) == []


def test_unattended_envelope_refuses_first_publication():
    # Nothing published yet is an operator decision, never a scheduled one.
    assert sync.evaluate_unattended_envelope(report(), None) == ["no_current_snapshot"]
    assert sync.evaluate_unattended_envelope(report(), {}) == ["no_current_snapshot"]


@pytest.mark.parametrize("field", [
    "catalog_schema_version", "key_schema_version", "fingerprint_schema_version",
])
def test_unattended_envelope_refuses_a_schema_version_move(field):
    current = report()
    violations = sync.evaluate_unattended_envelope(
        current, published_from(current, **{field: "something-else/v9"}),
    )
    assert violations == [f"{field}_changed"]


def test_unattended_envelope_refuses_a_target_or_denominator_collapse():
    current = report()
    targets = sum(len(entry["targets"]) for entry in current["entries"])
    denominator = current["denominator"]["current"]
    # A published catalog twice this size means half the targets just vanished.
    violations = sync.evaluate_unattended_envelope(
        current, published_from(current, target_count=targets * 2, current_denominator=denominator * 2),
    )
    assert violations == ["denominator_shrink", "target_count_shrink"]


def test_unattended_envelope_tolerates_shrink_inside_the_envelope_and_any_growth():
    current = report()
    targets = sum(len(entry["targets"]) for entry in current["entries"])
    denominator = current["denominator"]["current"]
    # Exactly at the 10% boundary is admitted; one target beyond it is refused.
    at_boundary = published_from(
        current,
        target_count=(targets * 100) // (100 - sync.UNATTENDED_MAX_SHRINK_PCT),
        current_denominator=(denominator * 100) // (100 - sync.UNATTENDED_MAX_SHRINK_PCT),
    )
    assert sync.evaluate_unattended_envelope(current, at_boundary) == []
    beyond = published_from(current, target_count=targets * 10, current_denominator=denominator)
    assert "target_count_shrink" in sync.evaluate_unattended_envelope(current, beyond)
    grown = published_from(current, target_count=1, current_denominator=1)
    assert sync.evaluate_unattended_envelope(current, grown) == []


def test_unattended_envelope_refuses_an_empty_catalog():
    emptied = copy.deepcopy(report())
    reference = published_from(emptied)
    for entry in emptied["entries"]:
        entry["targets"] = []
    violations = sync.evaluate_unattended_envelope(emptied, reference)
    assert "empty_catalog" in violations
    assert "target_count_shrink" in violations


def test_auto_current_hash_and_unattended_require_their_partner_flags(tmp_path, capsys):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(report()), encoding="utf-8")
    # `auto` skips the operator's hash review, so it is only legal unattended.
    with pytest.raises(SystemExit, match="auto requires --unattended"):
        sync.main([
            str(path), "--apply", "--database-url", "postgresql://unused/db",
            "--expect-database", "db", "--expect-current-hash", "auto",
            "--confirm-hash", report()["snapshot_hash"],
        ])
    # The envelope only exists on the write path; it must not look like a dry-run flag.
    with pytest.raises(SystemExit, match="--unattended requires --apply"):
        sync.main([str(path), "--unattended"])


def test_dry_run_stays_pure_with_the_new_flag_absent(tmp_path, capsys):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(report()), encoding="utf-8")
    assert sync.main([str(path)]) == 0
    out = capsys.readouterr().out
    assert "mode=dry-run" in out
    assert "publication_mode=unattended" not in out
