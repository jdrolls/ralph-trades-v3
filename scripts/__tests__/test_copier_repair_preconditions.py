from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from copier_coverage_reconcile import (
    CopierExclusion,
    CopierFollower,
    CopierRoute,
    CopierRouteDiff,
    CopierTab,
    ExclusionEvidence,
    Seat,
    build_desired_state,
    plan_copier_state,
)
from copier_repair_preconditions import (
    HmacObserverReceiptVerifier,
    CopierObservationProvenance,
    ObserverKeyBinding,
    bind_copier_repair_precondition,
    desired_topology_digest,
    exclusion_attestation_digest,
    plan_digest,
    observed_topology_digest,
    sign_observer_receipt,
    validate_copier_repair_precondition,
    _observer_payload,
)

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
SECRET = b"observer-secret-1617-0123456789012345"


def seat() -> Seat:
    return Seat(
        "1", "SimCT-Tradeify-2", "GC.v.0", "33", "TDFY-1", "tradeify", "eval_passed", "2026-07-01",
        role="live", execution_status="execution_verified", account_active=True,
    )


def evidence(entries: tuple[CopierExclusion, ...] = ()) -> ExclusionEvidence:
    return ExclusionEvidence("reviewed:1617", entries, attested_at=NOW - timedelta(seconds=10))


def desired_and_plan(entries: tuple[CopierExclusion, ...] = ()):
    desired = build_desired_state(
        [seat()], {("SimCT-Tradeify-2", "GC"): "GC AUG26"}, evidence(entries), observed_at=NOW,
    )
    plan = plan_copier_state(
        desired,
        [CopierTab("SimCT-Tradeify-2", "GC AUG26", (CopierFollower("TDFY-1", True),))],
    )
    return desired, plan


def tabs() -> tuple[CopierTab, ...]:
    return (CopierTab("SimCT-Tradeify-2", "GC AUG26", (CopierFollower("TDFY-1", True),)),)


def verifier() -> HmacObserverReceiptVerifier:
    return HmacObserverReceiptVerifier((ObserverKeyBinding(
        "observer-key-1", SECRET, "observer-1", "nt-windows", "session-1",
    ),))


@pytest.mark.parametrize("observed_at,expected", [
    (datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc), "2026-09-08T12:00:00.000000+00:00"),
    (datetime(2026, 9, 8, 12, 0, 0, 123456, tzinfo=timezone.utc), "2026-09-08T12:00:00.123456+00:00"),
])
def test_observer_payload_timestamp_matches_postgres_canonical_microseconds(observed_at, expected):
    item = replace(observation(), observed_at=observed_at)
    payload = _observer_payload("sim-topology-a", "intent-1617-1", item)
    assert json.loads(payload)["observed_at"] == expected


def observation(intent: str = "intent-1617-1", replay: str = "replay-1") -> CopierObservationProvenance:
    desired, plan = desired_and_plan()
    unsigned = CopierObservationProvenance(
        "windows_uia", "obs-1", NOW - timedelta(seconds=5), observed_topology_digest(tabs()),
        key_id="observer-key-1", observer_id="observer-1", host="nt-windows",
        session_id="session-1", replay_key=replay, claim_id="claim-1",
        desired_topology_digest=desired_topology_digest(desired),
        exclusion_attestation_digest=exclusion_attestation_digest(evidence()),
        repair_plan_digest=plan_digest(plan),
    )
    return replace(unsigned, signature=sign_observer_receipt("sim-topology-a", intent, unsigned, SECRET))


def valid_binding():
    desired, plan = desired_and_plan()
    observed = replace(observation(), xml_sha256="b" * 64)
    observed = replace(observed, signature=sign_observer_receipt("sim-topology-a", "intent-1617-1", observed, SECRET))
    binding = bind_copier_repair_precondition(
        copier_id="sim-topology-a",
        durable_intent_id="intent-1617-1",
        desired=desired,
        exclusions=evidence(),
        plan=plan,
        tabs=tabs(),
        observation=observed,
        observer_verifier=verifier(),
        evidence_id="copier-evidence-1",
        now=NOW,
    )
    return desired, plan, binding


def test_binding_carries_exact_digests_and_identities() -> None:
    desired, plan, binding = valid_binding()
    assert binding.desired_topology_digest == desired_topology_digest(desired)
    assert binding.copier_id == "sim-topology-a"
    assert binding.durable_intent_id == "intent-1617-1"
    assert binding.repair_plan_digest
    assert binding.exclusion_attestation_digest
    assert binding.as_dict()["xml_sha256"] == "b" * 64
    assert validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )


def test_xml_only_observation_is_rejected() -> None:
    desired, plan = desired_and_plan()
    with pytest.raises(ValueError, match="XML is corroboration only"):
        bind_copier_repair_precondition(
            copier_id="sim-topology-a", durable_intent_id="intent-1", desired=desired,
            exclusions=evidence(), plan=plan,
            tabs=tabs(), observer_verifier=verifier(),
            observation=replace(observation(), source="xml_snapshot_v2"),
            evidence_id="evidence-1", now=NOW,
        )


def test_forged_signature_and_cross_intent_claim_are_rejected() -> None:
    desired, plan = desired_and_plan()
    forged = replace(observation(), signature="0" * 64)
    with pytest.raises(ValueError, match="authenticated observer"):
        bind_copier_repair_precondition(
            copier_id="sim-topology-a", durable_intent_id="intent-1617-1", desired=desired,
            exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(),
            observation=forged, evidence_id="evidence-1", now=NOW,
        )
    cross_claim = observation(intent="intent-other")
    with pytest.raises(ValueError, match="authenticated observer"):
        bind_copier_repair_precondition(
            copier_id="sim-topology-a", durable_intent_id="intent-1617-1", desired=desired,
            exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(),
            observation=cross_claim, evidence_id="evidence-1", now=NOW,
        )


def test_observer_receipt_replay_and_host_session_mismatch_are_rejected() -> None:
    desired, plan = desired_and_plan()
    verifier_instance = verifier()
    signed = observation(replay="replay-once")
    kwargs = dict(
        copier_id="sim-topology-a", durable_intent_id="intent-1617-1", desired=desired,
        exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier_instance,
        observation=signed, evidence_id="evidence-1", now=NOW,
    )
    bind_copier_repair_precondition(**kwargs)
    with pytest.raises(ValueError, match="authenticated observer"):
        bind_copier_repair_precondition(**kwargs)
    wrong_host = replace(observation(replay="replay-host"), host="other-host")
    with pytest.raises(ValueError, match="authenticated observer"):
        bind_copier_repair_precondition(**{**kwargs, "observation": wrong_host})


@pytest.mark.parametrize("field", ["desired_topology_digest", "exclusion_attestation_digest", "repair_plan_digest"])
def test_forged_binding_digest_is_rejected(field: str) -> None:
    desired, plan, binding = valid_binding()
    forged = replace(binding, **{field: "f" * 64})
    assert not validate_copier_repair_precondition(
        forged, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )


def test_changed_desired_route_is_rejected_even_with_original_binding() -> None:
    desired, plan, binding = valid_binding()
    altered = replace(desired, routes=())
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=altered, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )


def test_changed_durable_intent_or_copier_scope_is_rejected() -> None:
    desired, plan, binding = valid_binding()
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-b", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-2",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )


def test_forged_unrelated_plan_does_not_bind_to_observed_tabs() -> None:
    desired, plan, binding = valid_binding()
    forged_diff = CopierRouteDiff(
        CopierRoute("Other-Master", "GC", "GC AUG26", "TDFY-1", "tradeify", "9", "99"),
        "missing_tab", "forged unrelated route", "create_tab",
    )
    forged_plan = replace(plan, diffs=(forged_diff,))
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=forged_plan,
        tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )


def test_legitimate_excluded_disarm_plan_binds_without_fabricated_route_metadata() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary isolation",
    )
    desired, _ = desired_and_plan((exclusion,))
    observed_tabs = tabs()
    plan = plan_copier_state(desired, observed_tabs)
    observed = observed_topology_digest(observed_tabs)
    unsigned = replace(observation(), observed_at=NOW,
                       desired_topology_digest=desired_topology_digest(desired),
                       exclusion_attestation_digest=exclusion_attestation_digest(evidence((exclusion,))),
                       repair_plan_digest=plan_digest(plan))
    binding = bind_copier_repair_precondition(
        copier_id="sim-topology-a", durable_intent_id="intent-1617-1", desired=desired,
        exclusions=evidence((exclusion,)), plan=plan, tabs=observed_tabs,
            observation=replace(unsigned, signature=sign_observer_receipt(
                "sim-topology-a", "intent-1617-1", unsigned, SECRET)),
        observer_verifier=verifier(), evidence_id="evidence-disarm", now=NOW,
    )
    assert binding.repair_plan_digest


def test_desired_exclusions_must_match_attestation_and_plan() -> None:
    desired, plan, binding = valid_binding()
    other_exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "different reason",
    )
    with pytest.raises(ValueError, match="desired exclusions do not match"):
        bind_copier_repair_precondition(
            copier_id="sim-topology-a", durable_intent_id="intent-1617-1", desired=desired,
            exclusions=evidence((other_exclusion,)), plan=plan,
            tabs=tabs(), observer_verifier=verifier(), observation=observation(),
            evidence_id="evidence-1", now=NOW,
        )
    forged_plan = replace(plan, excluded=(other_exclusion,))
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=forged_plan, tabs=tabs(), observer_verifier=verifier(), now=NOW,
    )


def test_stale_or_future_observation_is_rejected() -> None:
    desired, plan = desired_and_plan()
    for observed_at in (NOW - timedelta(seconds=11), NOW + timedelta(seconds=1)):
        with pytest.raises(ValueError, match="copier observation is stale"):
            bind_copier_repair_precondition(
                copier_id="sim-topology-a", durable_intent_id="intent-1", desired=desired,
                exclusions=evidence(), plan=plan,
                tabs=tabs(), observer_verifier=verifier(),
                observation=replace(observation(), observed_at=observed_at),
                evidence_id="evidence-1", now=NOW,
            )


def test_stale_or_future_exclusion_attestation_is_rejected() -> None:
    desired, plan = desired_and_plan()
    for attested_at in (NOW - timedelta(seconds=301), NOW + timedelta(seconds=1)):
        stale = ExclusionEvidence("reviewed:1617", (), attested_at=attested_at)
        with pytest.raises(ValueError, match="exclusion attestation is stale"):
            bind_copier_repair_precondition(
                copier_id="sim-topology-a", durable_intent_id="intent-1", desired=desired,
                exclusions=stale, plan=plan,
                tabs=tabs(), observer_verifier=verifier(), observation=observation(),
                evidence_id="evidence-1", now=NOW,
            )
