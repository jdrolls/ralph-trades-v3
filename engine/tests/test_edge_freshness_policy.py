from datetime import datetime, timezone

from src.core.edge_freshness_policy import (
    ConsumerStage,
    Decision,
    FreshnessPolicy,
    evaluate_freshness,
    from_receipt,
    gate_config_fingerprint,
)


NOW = datetime(2026, 9, 15, tzinfo=timezone.utc)
POLICY = FreshnessPolicy("edge/v3", "fill/v2", "semantic/abc", "config/1", appeal_gate_version="edge/v3-appeal")


def row(**overrides):
    value = {
        "edge_status": "edge_validated",
        "edge_scored_at": "2026-09-14T00:00:00Z",
        "edge_gate_version": "edge/v3",
        "edge_fill_model": "fill/v2",
        "scoring_fingerprint": "semantic/abc",
        "effective_config_fingerprint": "config/1",
    }
    value.update(overrides)
    return value


def test_pass_is_usable_only_at_each_stage_with_its_own_age_window():
    for stage in ConsumerStage:
        assert evaluate_freshness(row(), stage, POLICY, now=NOW).decision == Decision.CURRENT_EDGE_PREREQUISITE


def test_old_pass_requires_rescore_for_research_and_recommendation():
    old = row(edge_scored_at="2026-08-01T00:00:00Z")
    assert evaluate_freshness(old, ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW).decision == Decision.RESCORE
    assert evaluate_freshness(old, ConsumerStage.RECOMMENDATION, POLICY, now=NOW).decision == Decision.RESCORE


def test_version_change_invalidates_pass_even_when_recent():
    result = evaluate_freshness(row(edge_gate_version="edge/v4"), ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW)
    assert result.decision == Decision.RESCORE
    assert "edge_gate_version_mismatch" in result.reasons


def test_registered_stricter_appeal_version_is_accepted_but_unknown_suffix_is_not():
    accepted = evaluate_freshness(row(edge_gate_version="edge/v3-appeal"), ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW)
    unknown = evaluate_freshness(row(edge_gate_version="edge/v3-appeal-2"), ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW)
    assert accepted.decision is Decision.CURRENT_EDGE_PREREQUISITE
    assert unknown.decision is Decision.RESCORE


def test_missing_or_inferred_legacy_versions_are_unknown_and_fail_closed():
    result = evaluate_freshness(row(edge_gate_version="edge/pre-2.0?", edge_fill_model=None, scoring_fingerprint=None), ConsumerStage.RECOMMENDATION, POLICY, now=NOW)
    assert result.decision == Decision.RESCORE
    assert "inferred_version_unknown" in result.reasons
    assert "legacy_version_unknown" in result.reasons


def test_current_rejection_is_retained_but_stale_rejection_is_rescore_candidate():
    current = evaluate_freshness(row(edge_status="edge_rejected"), ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW)
    stale = evaluate_freshness(row(edge_status="edge_rejected", edge_scored_at="2026-08-01T00:00:00Z"), ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW)
    assert current.decision == Decision.RETAIN_REJECTION
    assert stale.decision == Decision.RESCORE


def test_terminal_rejection_is_never_automatically_overturned():
    result = evaluate_freshness(row(edge_status="edge_rejected_final", edge_gate_version="old"), ConsumerStage.EXECUTION_APPROVAL, POLICY, now=NOW)
    assert result.decision == Decision.RETAIN_REJECTION
    assert result.reasons == ("terminal_rejection",)


def test_execution_stage_is_only_a_prerequisite_and_does_not_inspect_seat_status():
    result = evaluate_freshness(row(execution_status="pending"), ConsumerStage.EXECUTION_APPROVAL, POLICY, now=NOW)
    assert result.decision == Decision.CURRENT_EDGE_PREREQUISITE


def test_unvalidated_and_deferred_rows_cannot_enter_any_stage():
    for status in ("discovered", None):
        result = evaluate_freshness(row(edge_status=status), ConsumerStage.RECOMMENDATION, POLICY, now=NOW)
        assert result.decision == Decision.BLOCK
        assert result.reasons == ("edge_not_validated",)


def test_stage_strings_and_unknown_values_are_handled_explicitly():
    assert evaluate_freshness(row(), "recommendation", POLICY, now=NOW).stage is ConsumerStage.RECOMMENDATION
    try:
        evaluate_freshness(row(), "bogus", POLICY, now=NOW)
    except ValueError as exc:
        assert "unknown consumer stage" in str(exc)
    else:
        raise AssertionError("unknown stage was accepted")


def test_exact_age_boundary_passes_and_one_microsecond_after_requires_rescore():
    boundary = row(edge_scored_at="2026-09-08T00:00:00Z")
    assert evaluate_freshness(boundary, ConsumerStage.RECOMMENDATION, POLICY, now=NOW).decision is Decision.CURRENT_EDGE_PREREQUISITE
    after = row(edge_scored_at="2026-09-07T23:59:59.999999Z")
    assert evaluate_freshness(after, ConsumerStage.RECOMMENDATION, POLICY, now=NOW).decision is Decision.RESCORE


def test_future_and_malformed_timestamps_fail_closed():
    for stamp in ("2026-09-16T00:00:00Z", "not-a-timestamp", "2026-09-15T00:00:00"):
        result = evaluate_freshness(row(edge_scored_at=stamp), ConsumerStage.RESEARCH_ADMISSION, POLICY, now=NOW)
        assert result.decision is Decision.RESCORE
        assert "edge_verdict_timestamp_unknown" in result.reasons or "edge_verdict_timestamp_future" in result.reasons


def test_policy_rejects_invalid_windows_and_versions():
    cases = [
        ((), {"research_max_age_days": 7, "recommendation_max_age_days": 30}),
        ((), {"execution_max_age_days": -1}),
        ((), {"research_max_age_days": 1.5}),
        (("x?",), {}),
        ((), {"effective_config_fingerprint": "config?"}),
    ]
    for args, kwargs in cases:
        try:
            base_kwargs = {"effective_config_fingerprint": "config/1"}
            base_kwargs.update(kwargs)
            FreshnessPolicy("edge/v3", "fill/v2", *(args or ("semantic/abc",)), **base_kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid policy accepted: {kwargs}")


def test_effective_config_fingerprint_is_part_of_version_identity_when_registered():
    policy = FreshnessPolicy("edge/v3", "fill/v2", "semantic/abc", "config/1")
    assert evaluate_freshness(row(effective_config_fingerprint="config/2"), ConsumerStage.RESEARCH_ADMISSION, policy, now=NOW).decision is Decision.RESCORE
    assert evaluate_freshness(row(effective_config_fingerprint="config/1"), ConsumerStage.RESEARCH_ADMISSION, policy, now=NOW).decision is Decision.CURRENT_EDGE_PREREQUISITE


def test_appeal_receipt_does_not_reset_stale_rejection_or_overturn_terminal():
    stale = evaluate_freshness(row(edge_status="edge_rejected", edge_scored_at="2026-08-01T00:00:00Z", edge_appeal_count=1), ConsumerStage.RECOMMENDATION, POLICY, now=NOW)
    terminal = evaluate_freshness(row(edge_status="edge_rejected_final", edge_appeal_count=1), ConsumerStage.RECOMMENDATION, POLICY, now=NOW)
    assert stale.decision is Decision.RESCORE
    assert terminal.decision is Decision.RETAIN_REJECTION


def test_receipt_adapter_maps_governing_verdict_and_rejects_deferred_appeal():
    receipt = {"verdict_status": "edge_validated", "attempted_at": "2026-09-14T00:00:00Z", "gate_version": "edge/v3", "fill_model": "fill/v2", "scoring_fingerprint": "semantic/abc", "gate_config": {"ci_confidence": 0.95}, "attempt_kind": "validation", "appeal_consumed": False}
    adapted = from_receipt(receipt)
    assert evaluate_freshness(adapted, "recommendation", FreshnessPolicy("edge/v3", "fill/v2", "semantic/abc", gate_config_fingerprint(receipt["gate_config"])), now=NOW).decision is Decision.CURRENT_EDGE_PREREQUISITE
    receipt["attempt_kind"] = "appeal"
    receipt["verdict_status"] = "edge_rejected"
    try:
        from_receipt(receipt)
    except ValueError as exc:
        assert "non-consuming appeal" in str(exc)
    else:
        raise AssertionError("deferred appeal was accepted as governing verdict")


def test_gate_config_fingerprint_is_canonical():
    assert gate_config_fingerprint({"b": 2, "a": 1}) == gate_config_fingerprint({"a": 1, "b": 2})
