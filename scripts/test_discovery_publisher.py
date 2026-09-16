import pytest
import hashlib
import json
import subprocess
import sys
from discovery_publisher import build_publication

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def capture():
    product = {"status": "modeled_scenario", "goal": "evaluation",
        "account_type": "evaluation", "firm": "apex", "product": "evaluation",
        "plan": "50k-trailing-intraday", "account_size": 50000,
        "platform": "tradovate", "drawdown_type": "intraday", "rule_version": "r1"}
    scenario = {"product": product,
        "recent": {"status": "insufficient", "start_day": 10, "end_day": 20,
            "net_profit": 0, "max_drawdown": 0, "trades": 2},
        "quality": {"complete_count": 1, "censored_count": 0,
            "failure_count": 1, "pass_count": 0, "nonoverlapping_block_count": 1,
            "deadlines": [{"deadline_trading_sessions": 5, "lower_bound": 0.0}]}}
    result = {"contract_version": "discovery-capture/v2", "source_revision": "abc123",
        "captured_at": "2026-09-15T00:00:00+00:00", "inventory_count": 1,
        "inventory_hash": "a" * 64, "excluded": [], "product_catalog": [product],
        "candidates": [{"winner_id": "w1", "strategy_type": "orb", "instrument": "NQ",
            "session": "GLOBEX", "parameters": {}, "parameter_hash": digest({}), "sizing": 1,
            "source": {"dataset_hash": "d" * 64}, "data_end": "2026-09-14T00:00:00+00:00", "execution_contract": {},
            "historical_run_provenance_available": False,
            "scenarios": [scenario]}]}
    result["artifact_hash"] = digest(result)
    return result


THRESHOLDS = {"min_recent_trades": 10, "max_source_age_days": 7,
              "max_failure_probability": 0.5, "max_drawdown": 1000, "min_blocks": 1}


def test_maps_full_universe_and_ranks_the_evaluation_account_objective():
    result = build_publication(capture(), THRESHOLDS)
    assert result["policy"]["validation_status"] == "not_required"
    assert result["policy"]["threshold_semantics"] == "diagnostic_only"
    assert result["population"]["winner_inventory_count"] == 1
    assert result["population"]["winner_excluded_count"] == 0
    assert result["items"][0]["economic"] == {"status": "unknown", "costs": None}
    assert result["items"][0]["research"]["recommendation_eligible"] is False
    assert result["items"][0]["research"]["status"] == "rankable"
    assert "recent_evidence_not_positive" in result["items"][0]["diagnostic_reasons"]


def test_rejects_unreconciled_capture():
    raw = capture()
    raw["inventory_count"] = 2
    with pytest.raises(ValueError, match="reconciliation"):
        build_publication(raw, THRESHOLDS)


@pytest.mark.parametrize("mutate, message", [
    (lambda raw: raw["candidates"].append(dict(raw["candidates"][0])), "duplicate candidate winner_id"),
    (lambda raw: raw["excluded"].extend([{"winner_id": "excluded-1", "reasons": ["missing_data"]}] * 2), "duplicate excluded winner_id"),
    (lambda raw: raw["excluded"].append({"winner_id": "w1", "reasons": ["missing_data"]}), "candidate/excluded winner_id overlap"),
])
def test_rejects_nonpartitioned_winner_population(mutate, message):
    raw = capture()
    mutate(raw)
    raw["inventory_count"] = len(raw["candidates"]) + len(raw["excluded"])
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    with pytest.raises(ValueError, match=message):
        build_publication(raw, THRESHOLDS)


def test_missing_deadline_evidence_is_diagnostic_only():
    raw = capture()
    raw["candidates"][0]["scenarios"][0]["quality"]["deadlines"] = []
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    result = build_publication(raw, THRESHOLDS)
    assert result["items"][0]["research"]["forward"]["pass_probability_5_sessions"] is None
    assert result["items"][0]["research"]["recommendation_eligible"] is False


def test_cli_writes_reviewable_sql_without_database_access(tmp_path):
    input_path = tmp_path / "capture.json"
    output_path = tmp_path / "publication.json"
    sql_path = tmp_path / "publication.sql"
    input_path.write_text(json.dumps(capture()))
    subprocess.run([sys.executable, "scripts/discovery_publisher.py", "--input", str(input_path), "--output", str(output_path), "--sql-output", str(sql_path), *sum(([f"--{key}", str(value)] for key, value in THRESHOLDS.items()), [])], check=True)
    sql = sql_path.read_text()
    assert "INSERT INTO public.discovery_evidence_publications" in sql
    assert "account-fit-profitability/v1" in sql
    assert "not_required" in sql


def test_scenario_and_recency_are_explicit():
    result = build_publication(capture(), THRESHOLDS)["items"][0]
    assert result["product"]["plan"] == "50k-trailing-intraday"
    assert result["research"]["source_age_days"] == 1
    assert result["research"]["recent"]["strength"] is None


def test_publication_compacts_per_start_rows_but_retains_capture_scope():
    raw = capture()
    scenario = raw["candidates"][0]["scenarios"][0]
    scenario["quality"]["starts"] = [{"decision_day": day} for day in range(100)]
    scenario["post_discovery"] = {"status": "measured", "scope": "holdout",
        "quality": {**scenario["quality"], "starts": [{"decision_day": 1}]}}
    raw["population_scope"] = {"kind": "prior_latest_discovery_publication_winners",
        "source_publication_id": "prior-publication", "winner_count": 1,
        "purpose": "issue-1947-live-multi-firm-refresh"}
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    result = build_publication(raw, THRESHOLDS)
    provenance = result["items"][0]["research"]["provenance"]
    assert "starts" not in provenance["historical_quality"]
    assert "starts" not in provenance["post_discovery"]["quality"]
    assert result["source"]["population_scope"] == raw["population_scope"]


def test_rejects_unreconciled_population_scope():
    raw = capture()
    raw["population_scope"] = {"kind": "prior_latest_discovery_publication_winners",
        "source_publication_id": "prior-publication", "winner_count": 2,
        "purpose": "issue-1947-live-multi-firm-refresh"}
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    with pytest.raises(ValueError, match="population_scope"):
        build_publication(raw, THRESHOLDS)


def test_accepts_reconciled_full_inventory_scope():
    raw = capture()
    raw["population_scope"] = {
        "contract_version": "discovery-population-scope/v1",
        "kind": "full_inventory", "purpose": "daily_full_universe_discovery",
        "inventory_hash": raw["inventory_hash"], "inventory_count": 1,
        "eligible_count": 1, "attempted_count": 1, "completed_count": 1,
        "attempted_at": raw["captured_at"], "completed_at": raw["captured_at"],
        "coverage": {}, "counts": {}, "dataset_identities": ["d" * 64],
        "source_cutoffs": [raw["candidates"][0]["data_end"]],
    }
    raw["artifact_hash"] = digest({key: value for key, value in raw.items()
                                    if key != "artifact_hash"})
    result = build_publication(raw, THRESHOLDS)
    assert result["source"]["population_scope"]["kind"] == "full_inventory"


def test_mixed_firm_products_are_published_without_apex_projection():
    raw = capture()
    goat = {**raw["product_catalog"][0], "firm": "goat", "plan": "eod-challenge",
            "drawdown_type": "eod", "rule_version": "goat-eod-v1"}
    raw["product_catalog"].append(goat)
    raw["candidates"][0]["scenarios"].append({
        **raw["candidates"][0]["scenarios"][0], "product": goat})
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    result = build_publication(raw, THRESHOLDS)
    assert [item["product"]["firm"] for item in result["items"]] == ["apex", "goat"]
    assert len({item["candidate_id"] for item in result["items"]}) == 2
    assert result["population"]["published_firms"] == ["apex", "goat"]
    assert all(entry["status"] == "available" for entry in result["population"]["product_availability"])


def validation_report():
    return {"schema": "discovery-policy-comparison/v1", "policy_version": "account-fit-profitability/v1",
            "validation_status": "reviewed_for_release", "calibration_status": "selected_on_calibration",
            "source_freshness_limit_days": 7, "validated_instruments": ["NQ"],
            "independent_review": "GLM-5.3-flash review receipt: PASS",
            "calibration": {"thresholds": {"min_trades": 10, "max_failure_upper_bound": 0.5, "max_drawdown": 1000, "min_blocks": 1}, "metrics": {"n": 1}},
            "holdout": {"metrics": {"n": 1}, "selected_ids": ["w1"]}}


def validated_capture():
    raw = capture()
    candidate = raw["candidates"][0]["scenarios"][0]
    candidate["recent"].update({"status": "observed_positive", "net_profit": 100, "max_drawdown": 100, "trades": 10})
    candidate["post_discovery"] = {"status": "measured", "scope": "holdout", "quality": {
        "complete_count": 1, "censored_count": 0, "failure_count": 0, "pass_count": 1,
        "nonoverlapping_block_count": 1,
        "deadlines": [{"deadline_trading_sessions": 5, "lower_bound": 0.8, "upper_bound": 0.9}]}}
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    return raw


def test_validation_report_is_retained_as_a_diagnostic_receipt():
    result = build_publication(validated_capture(), THRESHOLDS, validation_report())
    assert result["policy"]["validation_status"] == "not_required"
    assert result["policy"]["validation_report_hash"] == digest(validation_report())
    assert result["items"][0]["research"]["recommendation_eligible"] is True


def test_observed_pass_count_remains_diagnostic_when_the_published_pass_estimate_is_positive():
    raw = validated_capture()
    raw["candidates"][0]["scenarios"][0]["post_discovery"]["quality"]["pass_count"] = 0
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    candidate = build_publication(raw, THRESHOLDS, validation_report())["items"][0]
    assert candidate["research"]["recommendation_eligible"] is True
    assert candidate["research"]["quality_tier"] == "positive_eval_objective"
    assert "no_observed_forward_pass" in candidate["rejection_reasons"]


def test_quality_status_failure_never_claims_all_gates_passed():
    raw = validated_capture()
    raw["candidates"][0]["scenarios"][0]["post_discovery"]["quality"]["status"] = "insufficient"
    raw["artifact_hash"] = digest({key: value for key, value in raw.items() if key != "artifact_hash"})
    candidate = build_publication(raw, THRESHOLDS, validation_report())["items"][0]
    assert candidate["research"]["recommendation_eligible"] is True
    assert "forward_quality_not_measured" in candidate["diagnostic_reasons"]


def test_empty_calibration_report_does_not_veto_publication():
    report = validation_report()
    report["calibration"]["metrics"]["n"] = 0
    result = build_publication(validated_capture(), THRESHOLDS, report)
    assert result["policy"]["validation_report_hash"] == digest(report)


def test_mismatched_thresholds_and_bare_flag_do_not_veto_publication():
    report = validation_report()
    report["calibration"]["thresholds"]["min_trades"] = 20
    result = build_publication(validated_capture(), THRESHOLDS, report)
    assert result["policy"]["validation_report_hash"] == digest(report)
    bare = build_publication(validated_capture(), THRESHOLDS)
    assert bare["policy"]["validation_status"] == "not_required"


def test_promotion_report_hash_changes_immutable_publication_id():
    first = build_publication(validated_capture(), THRESHOLDS, validation_report())
    second_report = validation_report()
    second_report["independent_review"] = "GLM-5.3-flash review receipt: PASS; rerun"
    second = build_publication(validated_capture(), THRESHOLDS, second_report)
    assert first["publication_id"] != second["publication_id"]
