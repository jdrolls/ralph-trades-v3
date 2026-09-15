from copy import deepcopy
import math

import pytest

from src.research.rolling_purchase_replay import replay, seal


def candidate(candidate_id="best", *, rank=1, related_key=None, fee=50, reserve=25):
    return {
        "candidate_id": candidate_id, "available_at": "2026-01-01T00:00:00Z",
        "discovered_at": "2026-01-01T00:00:00Z", "data_end": "2025-12-31T23:59:00Z",
        "snapshot_id": "snapshot-1", "snapshot_hash": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        "ranking_policy_version": "net-received-cash/v1", "eligible": True,
        "exclusion_reasons": [], "rank": rank, "net_received_cash": 100 - rank,
        "purchase_fee": fee, "reserved_obligations": reserve, "related_key": related_key,
        "parameters": {"period": 7}, "strategy_fingerprint": f"fp-{candidate_id}",
    }


def base():
    return seal({
        "schema_version": "rolling-purchase-input/v1",
        "manifest": {
            "experiment_id": "fixture-v1", "policy_id": "rolling-canonical-v1",
            "ranking_policy_version": "net-received-cash/v1",
            "lifecycle_version": "pa-cash-lifecycle-v1", "cost_model_version": "round-trip-cost/v2",
            "fill_model_version": "explicit-baseline-fill/v3",
            "currency": "USD", "evidence_class": "synthetic_counterfactual",
            "study_start": "2026-01-01T00:00:00Z", "study_end": "2026-01-06T00:00:00Z",
            "code_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "data_hash": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "random_seed": 7,
            "initial_cash": 150, "max_concurrent_accounts": 1,
        },
        "availability_matrix": [
            {"source": "candidate_history", "available": True, "coverage": "partial",
             "as_of": "2026-01-06T00:00:00Z", "limitation": "fixture only"},
        ],
        "decisions": [
            {"decision_id": "d1", "decision_at": "2026-01-02T00:00:00Z",
             "account_id": "account-1", "attempt_id": "attempt-1", "seat_id": "seat-a",
             "lineage_id": "program-1", "candidates": [candidate("second", rank=2), candidate()]},
            {"decision_id": "d2", "decision_at": "2026-01-04T00:00:00Z",
             "account_id": "account-2", "attempt_id": "attempt-2", "seat_id": "seat-a",
             "lineage_id": "program-1", "candidates": [candidate()]},
        ],
        "events": [
            {"event_id": "activation", "event_at": "2026-01-02T06:00:00Z",
             "observed_at": "2026-01-02T06:00:00Z", "kind": "activation",
             "account_id": "account-1", "identity_contract": "continuing_account"},
            {"event_id": "request", "event_at": "2026-01-02T12:00:00Z",
             "observed_at": "2026-01-02T12:00:00Z", "kind": "payout_requested",
             "account_id": "account-1", "amount": 75},
            {"event_id": "receipt", "event_at": "2026-01-03T00:00:00Z",
             "observed_at": "2026-01-03T12:00:00Z", "kind": "payout_settled",
             "account_id": "account-1", "amount": 75},
            {"event_id": "failure", "event_at": "2026-01-03T13:00:00Z",
             "observed_at": "2026-01-03T14:00:00Z", "kind": "failure",
             "account_id": "account-1", "related_key": "rk"},
        ],
    })


def reseal(data):
    return seal(data)


def test_cash_causality_terminal_slot_reuse_lineage_and_censoring():
    result = replay(base())
    assert [d["selected_candidate_id"] for d in result["decisions"]] == ["best", "best"]
    assert result["summary"] == {
        "opening_cash": 150.0, "external_contributions": 0.0, "cash_received": 75.0,
        "prop_fees_paid": 100.0, "closing_cash": 125.0, "reserved_obligations": 25.0,
        "available_cash": 100.0, "accounts_purchased": 2, "terminal_accounts": 1,
        "censored_accounts": 1,
    }
    assert [a["attempt_id"] for a in result["accounts"]] == ["attempt-1", "attempt-2"]
    assert all(a["lineage_id"] == "program-1" for a in result["accounts"])
    assert result["accounts"][0]["terminal_reason"] == "failure"


def test_request_or_refusal_is_not_cash_and_cannot_fund_purchase():
    data = base()
    data["manifest"]["initial_cash"] = 75
    data["events"] = [
        {"event_id": "activation", "event_at": "2026-01-02T06:00:00Z",
         "observed_at": "2026-01-02T06:00:00Z", "kind": "activation",
         "account_id": "account-1", "identity_contract": "continuing_account"},
        {"event_id": "request", "event_at": "2026-01-02T12:00:00Z",
         "observed_at": "2026-01-02T12:00:00Z", "kind": "payout_requested",
         "account_id": "account-1", "amount": 75},
        {"event_id": "refused", "event_at": "2026-01-03T00:00:00Z",
         "observed_at": "2026-01-03T00:00:00Z", "kind": "payout_refused", "account_id": "account-1"},
        {"event_id": "failed", "event_at": "2026-01-03T01:00:00Z",
         "observed_at": "2026-01-03T01:00:00Z", "kind": "failure", "account_id": "account-1"},
    ]
    result = replay(reseal(data))
    assert result["decisions"][1]["reason"] == "insufficient_available_cash"
    assert result["summary"]["cash_received"] == 0


def test_future_discovery_and_same_time_observation_affect_only_later_decisions():
    data = base()
    data["manifest"]["max_concurrent_accounts"] = 2
    future = candidate("future", rank=1, fee=0, reserve=0)
    future["available_at"] = future["discovered_at"] = "2026-01-02T00:00:00Z"
    fallback = candidate("fallback", rank=2)
    data["decisions"][0]["candidates"] = [future, fallback]
    data["events"][3]["observed_at"] = data["decisions"][1]["decision_at"]
    data["events"][3]["related_key"] = "rk"
    data["decisions"][1]["candidates"][0]["related_key"] = "rk"
    result = replay(reseal(data))
    assert result["decisions"][0]["selected_candidate_id"] == "fallback"
    assert "discovered_after_cutoff" in result["decisions"][0]["exclusions"]["future"]
    # An outcome first observed at the exact decision instant is not known to that decision.
    assert result["decisions"][1]["selected_candidate_id"] == "best"


def test_related_failure_changes_only_subsequent_purchase():
    data = base()
    later = data["decisions"][1]["candidates"][0]
    later["eligible"] = False
    later["exclusion_reasons"] = ["canonical_related_failure_adjustment"]
    later["failure_observation_ids"] = ["failure"]
    result = replay(reseal(data))
    assert result["decisions"][0]["selected_candidate_id"] == "best"
    assert result["decisions"][1]["selected_candidate_id"] is None
    assert "canonical_related_failure_adjustment" in result["decisions"][1]["exclusions"]["best"]

    later["eligible"] = True
    later["exclusion_reasons"] = []
    data["events"][3]["observed_at"] = data["decisions"][1]["decision_at"]
    result = replay(reseal(data))
    assert "failure_evidence_not_available" in result["decisions"][1]["exclusions"]["best"]


def test_activation_identity_contracts_preserve_or_make_as_of_funded_choice():
    data = base()
    data["decisions"] = data["decisions"][:1]
    data["events"] = [{"event_id": "activate", "event_at": "2026-01-03T00:00:00Z",
                       "observed_at": "2026-01-03T01:00:00Z", "kind": "activation",
                       "account_id": "account-1", "identity_contract": "continuing_account",
                       "funded_strategy_id": "different"}]
    with pytest.raises(ValueError, match="must preserve strategy"):
        replay(reseal(data))
    data["events"][0].update(identity_contract="new_funded_account", funded_account_id="funded-1",
                             funded_strategy_available_at="2026-01-03T00:30:00Z",
                             funded_strategy_parameters={"period": 11},
                             funded_strategy_fingerprint="fp-different",
                             ranking_policy_version="net-received-cash/v1",
                             funded_snapshot_id="funded-snapshot-1",
                             funded_snapshot_hash="eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee")
    result = replay(reseal(data))
    assert result["accounts"][0]["strategy_id"] == "best"
    assert result["accounts"][0]["successor_account_id"] == "funded-1"
    assert result["accounts"][1]["strategy_id"] == "different"
    assert result["accounts"][1]["predecessor_account_id"] == "account-1"


def test_tamper_unknown_account_nan_and_negative_budget_fail_loudly():
    data = base()
    data["manifest"]["initial_cash"] = 999
    with pytest.raises(ValueError, match="tampered"):
        replay(data)
    data = base(); data["events"][0]["account_id"] = "missing"
    with pytest.raises(ValueError, match="unknown account"):
        replay(reseal(data))
    data = base(); data["manifest"]["initial_cash"] = -1
    with pytest.raises(ValueError, match="non-negative"):
        replay(reseal(data))
    data = base(); data["decisions"][0]["candidates"][0]["purchase_fee"] = math.nan
    with pytest.raises(ValueError, match="finite"):
        replay(reseal(data))


def test_replay_is_deterministic_and_does_not_mutate_input():
    data = base(); before = deepcopy(data)
    assert replay(data) == replay(data)
    assert data == before


def test_negative_economics_remain_visible_and_reserved_cash_is_protected():
    data = base()
    data["decisions"] = data["decisions"][:1]
    data["decisions"][0]["candidates"] = [candidate("negative", rank=1, fee=50, reserve=75)]
    data["decisions"][0]["candidates"][0]["net_received_cash"] = -20
    data["events"] = [{"event_id": "renew", "event_at": "2026-01-03T00:00:00Z",
                       "observed_at": "2026-01-03T00:00:00Z", "kind": "renewal_fee",
                       "account_id": "account-1", "amount": 110}]
    with pytest.raises(ValueError, match="reserved or negative cash"):
        replay(reseal(data))


def test_historical_missing_coverage_is_explicitly_unidentifiable():
    data = base()
    data["manifest"]["evidence_class"] = "reconstructible_historical"
    result = replay(reseal(data))
    assert result["research_conclusion"] == "unidentifiable_history"
    assert all(d["reason"] == "unidentifiable_historical_evidence" for d in result["decisions"])
    assert result["summary"]["accounts_purchased"] == 0


def test_rejects_noncanonical_ranker_and_receipt_without_request():
    data = base(); data["manifest"]["ranking_policy_version"] = "alternate-ranker/v1"
    for decision in data["decisions"]:
        for row in decision["candidates"]:
            row["ranking_policy_version"] = "alternate-ranker/v1"
    with pytest.raises(ValueError, match="canonical ranking"):
        replay(reseal(data))
    data = base(); data["events"] = [event for event in data["events"] if event["event_id"] == "receipt"]
    with pytest.raises(ValueError, match="no pending request"):
        replay(reseal(data))


def test_terminal_account_cannot_fabricate_a_new_payout():
    data = base()
    data["decisions"] = data["decisions"][:1]
    data["events"].extend([
        {"event_id": "late-request", "event_at": "2026-01-04T00:00:00Z",
         "observed_at": "2026-01-04T00:00:00Z", "kind": "payout_requested",
         "account_id": "account-1", "amount": 100},
        {"event_id": "late-settlement", "event_at": "2026-01-05T00:00:00Z",
         "observed_at": "2026-01-05T00:00:00Z", "kind": "payout_settled",
         "account_id": "account-1", "amount": 100},
    ])
    with pytest.raises(ValueError, match="open funded account"):
        replay(reseal(data))

    data = base()
    data["events"][3]["pending_survives_failure"] = "false"
    with pytest.raises(ValueError, match="must be boolean"):
        replay(reseal(data))
