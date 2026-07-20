"""Pure #1098 catalog/fingerprint tests; no database access."""
import importlib.util
import os

import pytest

PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "archetype_catalog.py")
spec = importlib.util.spec_from_file_location("archetype_catalog_test", PATH)
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)

AGGRESSIVE = {"rsi_bounce", "vwap_bands", "micro_scalp", "bb_fade", "grid_scalp"}
CAMPAIGN = [
    "orb", "trend", "trend_mtf", "mr", "donchian", "va", "keltner", "bb_squeeze",
    "stoch_pop", "session_mom", "rsi_bounce", "vwap_bands", "micro_scalp", "bb_fade", "grid_scalp",
]


def row(strategy, *, instrument="MNQ.v.0", size=.5, sl=16, candidates=(), edge=(), **extra):
    record = {
        "instrument_id": instrument,
        "contract_size": size,
        "strategy_type_id": strategy,
        "slippage_tier": "aggressive" if strategy in AGGRESSIVE else "standard",
        "sl_ticks": sl,
        "candidate_ids": list(candidates),
        "edge_candidate_ids": list(edge),
        "instrument_active": True,
        "firm_allowed": True,
        **extra,
    }
    record["target_identity"] = {
        "strategy_type_id": strategy,
        "instrument_id": instrument,
        "contract_scale": catalog._verifier.contract_scale(size),
        "bracket_band": catalog._verifier.bracket_band(sl),
    }
    record["target_id"] = catalog.target_id_for_identity(record["target_identity"])
    return record


def entry(report, suffix):
    return next(item for item in report["entries"] if suffix in item["key"])


def test_all_campaign_strategies_use_production_mechanic_branches():
    report = catalog.build_catalog([row(strategy) for strategy in CAMPAIGN])
    keys = {item["key"] for item in report["entries"]}
    assert len(CAMPAIGN) == 15
    assert any("stop_breakout" in key for key in keys)
    assert any("limit_scalp" in key for key in keys)
    assert any("limit_revert" in key for key in keys)
    assert any("type:trend" in key for key in keys)
    assert all("heartbeat_safety" not in key for key in keys)


@pytest.mark.parametrize("strategy", sorted(AGGRESSIVE))
def test_aggressive_strategies_map_to_limit_scalp(strategy):
    assert "|limit_scalp|" in catalog.derive_key(row(strategy))


def test_missing_slippage_tier_fails_loud():
    record = row("orb")
    del record["slippage_tier"]
    with pytest.raises(ValueError, match="slippage_tier"):
        catalog.derive_key(record)


def test_key_and_fingerprint_stability_and_material_movement():
    assert catalog.derive_key(row("orb", sl=12)) == catalog.derive_key(row("orb", sl=16))
    assert catalog.derive_key(row("orb", sl=12)) != catalog.derive_key(row("orb", sl=30))
    assert catalog.derive_key(row("orb", size=.5)) != catalog.derive_key(row("orb", size=1))
    assert catalog.derive_key(row("orb")) != catalog.derive_key(row("trend"))
    key = catalog.derive_key(row("orb"))
    fingerprint = catalog.execution_fingerprint(key)
    changed = dict(catalog.SEMANTIC_COMPONENTS)
    changed["executor_order_translation"] = "cross_trade_executor/vNEXT"
    assert fingerprint == catalog.execution_fingerprint(key)
    assert fingerprint != catalog.execution_fingerprint(key, changed)


@pytest.mark.parametrize("sl,band", [(8, "tight"), (17, "mid"), (40, "mid"), (41, "wide"), (None, "unknown")])
def test_bracket_band_boundaries(sl, band):
    assert catalog._verifier.bracket_band(sl) == band


def test_all_lifecycle_lanes_and_blocker_precedence_are_explicit():
    records = [
        row("orb", instrument="ES.v.0", candidates=()),
        row("trend", instrument="NQ.v.0", candidates=("a",)),
        row("mr", instrument="YM.v.0", candidates=("b",), edge=("b",)),
        row("va", instrument="CL.v.0", candidates=("c",), edge=("c",), certifying=True),
        row("keltner", instrument="GC.v.0", candidates=("d",), edge=("d",), certified=True),
        row("session_mom", instrument="RTY.v.0", candidates=("e",), edge=("e",), instrument_active=False),
    ]
    report = catalog.build_catalog(records)
    assert set(report["counts"]["lanes"]) == {"0", "1", "2", "3", "4"}
    assert {item["state"] for item in report["entries"]} == {
        "theoretical", "candidate_backed", "eligible", "certifying", "certified", "blocked",
    }
    blocked = entry(report, "type:session_mom")
    assert blocked["blocker"] == "instrument_unavailable"
    assert report["certified_exact_keys"] == [entry(report, "type:keltner")["key"]]


def test_firm_unavailable_is_soft_and_actionable_blockers_take_precedence():
    def assert_precedence(target):
        assert target["blockers"][0] == target["primary_blocker"]
        assert target["blockers"] == sorted(
            target["blockers"], key=catalog.BLOCKER_PRECEDENCE.index
        )

    theoretical = catalog.build_catalog([row("orb", firm_allowed=False)])
    theoretical_target = theoretical["entries"][0]["targets"][0]
    assert theoretical_target["lifecycle_status"] == "theoretical"
    assert set(theoretical_target["blockers"]) == {"no_supply", "firm_unavailable"}
    assert theoretical_target["primary_blocker"] == "no_supply"
    assert_precedence(theoretical_target)

    candidate_backed = catalog.build_catalog([row("orb", candidates=("a",), firm_allowed=False)])
    candidate_target = candidate_backed["entries"][0]["targets"][0]
    assert candidate_target["lifecycle_status"] == "candidate_backed"
    assert set(candidate_target["blockers"]) == {"no_edge_validated", "firm_unavailable"}
    assert candidate_target["primary_blocker"] == "no_edge_validated"
    assert_precedence(candidate_target)

    eligible = catalog.build_catalog([row("orb", candidates=("a",), edge=("a",), firm_allowed=False)])
    eligible_target = eligible["entries"][0]["targets"][0]
    assert eligible_target["lifecycle_status"] == "eligible"
    assert eligible_target["blockers"] == ["firm_unavailable"]
    assert eligible_target["primary_blocker"] == "firm_unavailable"
    assert catalog._primary_blocker({"firm_unavailable", "no_supply"}) == "no_supply"
    assert catalog._primary_blocker({"firm_unavailable", "no_edge_validated"}) == "no_edge_validated"


def test_disallowed_matrix_instruments_stay_blocked_in_catalog():
    from src.core.firm_instrument_matrix import DISALLOWED, FIRMS, INSTRUMENTS, availability

    # The SQL session_deploy_gate hard-exclude remains independently pinned by
    # test_firm_matrix_sql_equivalence.py (instruments.active=false ≡ matrix exclusion).
    for firm in FIRMS:
        for instrument in INSTRUMENTS:
            if availability(firm, instrument).state != DISALLOWED:
                continue
            report = catalog.build_catalog([
                row("orb", instrument=instrument, instrument_active=False, firm_allowed=False),
            ])
            target = report["entries"][0]["targets"][0]
            assert target["lifecycle_status"] == "blocked"
            assert target["primary_blocker"] == "instrument_unavailable"
            assert "instrument_unavailable" in target["blockers"]


def test_duplicate_key_preserves_hard_blocker_and_unions_provenance():
    active = row("orb", candidates=("a",), edge=("a",))
    inactive = row("donchian", candidates=("b",), edge=("b",), instrument_active=False)
    report = catalog.build_catalog([active, inactive])
    assert len(report["entries"]) == 1
    item = report["entries"][0]
    assert item["state"] == "blocked"
    assert item["blocker"] == "instrument_unavailable"
    assert item["supply"] == 2
    assert len(item["target_ids"]) == 2
    assert {target["strategy_type_id"] for target in item["targets"]} == {"orb", "donchian"}


def test_exact_targets_rehash_and_keep_candidate_maps_scoped_to_identity():
    first = row("orb", candidates=("a",), edge=("a",))
    second = row("donchian", candidates=("b",), edge=("b",))
    report = catalog.build_catalog([first, second])
    item = report["entries"][0]
    maps = {target["strategy_type_id"]: target for target in item["targets"]}
    assert maps["orb"]["candidate_winner_ids"] == ["a"]
    assert maps["donchian"]["candidate_winner_ids"] == ["b"]
    assert maps["orb"]["target_id"] == catalog.target_id_for_identity(maps["orb"]["target_identity"])
    catalog.validate_report(report)


def test_reconciliation_is_truthful_for_count_only_136_baseline_and_deterministic():
    records = [row("orb"), row("trend")]
    first = catalog.build_catalog(records)
    second = catalog.build_catalog(reversed(records))
    assert first == second
    assert first["denominator"] == {
        "baseline": 136, "current": 2, "delta": -134,
        "baseline_kind": "count_only_planning_estimate",
    }
    assert sum(line["delta"] for line in first["reconciliation"]) == -134
    catalog.validate_report(first)


def test_unknown_versions_hash_tampering_and_incomplete_reports_fail_loud():
    with pytest.raises(ValueError, match="key schema"):
        catalog.execution_fingerprint("x", key_schema_version="unknown/v9")
    report = catalog.build_catalog([row("orb")])
    report["denominator"]["current"] += 1
    with pytest.raises(ValueError, match="hash"):
        catalog.validate_report(report)

    structurally_bad = catalog.build_catalog([row("orb")])
    structurally_bad["denominator"]["current"] = 0
    structurally_bad.pop("snapshot_hash")
    structurally_bad["snapshot_hash"] = catalog.content_hash(structurally_bad)
    with pytest.raises(ValueError, match="entry count"):
        catalog.validate_report(structurally_bad)

    wrong_delta = catalog.build_catalog([row("orb")])
    wrong_delta["denominator"]["delta"] += 1
    wrong_delta.pop("snapshot_hash")
    wrong_delta["snapshot_hash"] = catalog.content_hash(wrong_delta)
    with pytest.raises(ValueError, match="stored denominator delta"):
        catalog.validate_report(wrong_delta)

    with pytest.raises(ValueError, match="at least one"):
        catalog.validate_report(catalog.build_catalog([]))
