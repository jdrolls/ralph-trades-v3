from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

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
    CopierObservationProvenance,
    bind_copier_repair_precondition,
    desired_topology_digest,
    observed_topology_digest,
    validate_copier_repair_precondition,
)

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)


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


class ObserverVerifier:
    def verify(self, *, copier_id, observation, tabs):
        return copier_id == "sim-topology-a" and observation.observation_id == "obs-1"


def valid_binding():
    desired, plan = desired_and_plan()
    binding = bind_copier_repair_precondition(
        copier_id="sim-topology-a",
        durable_intent_id="intent-1617-1",
        desired=desired,
        exclusions=evidence(),
        plan=plan,
        tabs=tabs(),
        observation=CopierObservationProvenance(
            "cross_trade_snapshot", "obs-1", NOW - timedelta(seconds=5), observed_topology_digest(tabs()), "b" * 64,
        ),
        observer_verifier=ObserverVerifier(),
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
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
    )


def test_xml_only_observation_is_rejected() -> None:
    desired, plan = desired_and_plan()
    with pytest.raises(ValueError, match="XML is corroboration only"):
        bind_copier_repair_precondition(
            copier_id="sim-topology-a", durable_intent_id="intent-1", desired=desired,
            exclusions=evidence(), plan=plan,
            tabs=tabs(), observer_verifier=ObserverVerifier(),
            observation=CopierObservationProvenance("xml", "obs-1", NOW, observed_topology_digest(tabs())),
            evidence_id="evidence-1", now=NOW,
        )


@pytest.mark.parametrize("field", ["desired_topology_digest", "exclusion_attestation_digest", "repair_plan_digest"])
def test_forged_binding_digest_is_rejected(field: str) -> None:
    desired, plan, binding = valid_binding()
    forged = replace(binding, **{field: "f" * 64})
    assert not validate_copier_repair_precondition(
        forged, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
    )


def test_changed_desired_route_is_rejected_even_with_original_binding() -> None:
    desired, plan, binding = valid_binding()
    altered = replace(desired, routes=())
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=altered, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
    )


def test_changed_durable_intent_or_copier_scope_is_rejected() -> None:
    desired, plan, binding = valid_binding()
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-b", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
    )
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-2",
        desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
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
        tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
    )


def test_legitimate_excluded_disarm_plan_binds_without_fabricated_route_metadata() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary isolation",
    )
    desired, _ = desired_and_plan((exclusion,))
    observed_tabs = tabs()
    plan = plan_copier_state(desired, observed_tabs)
    observed = observed_topology_digest(observed_tabs)
    binding = bind_copier_repair_precondition(
        copier_id="sim-topology-a", durable_intent_id="intent-1617-1", desired=desired,
        exclusions=evidence((exclusion,)), plan=plan, tabs=observed_tabs,
        observation=CopierObservationProvenance("cross_trade_snapshot", "obs-1", NOW, observed),
        observer_verifier=ObserverVerifier(), evidence_id="evidence-disarm", now=NOW,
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
            tabs=tabs(), observer_verifier=ObserverVerifier(),
            observation=CopierObservationProvenance("cross_trade_snapshot", "obs-1", NOW, observed_topology_digest(tabs())),
            evidence_id="evidence-1", now=NOW,
        )
    forged_plan = replace(plan, excluded=(other_exclusion,))
    assert not validate_copier_repair_precondition(
        binding, copier_id="sim-topology-a", durable_intent_id="intent-1617-1",
        desired=desired, exclusions=evidence(), plan=forged_plan, tabs=tabs(), observer_verifier=ObserverVerifier(), now=NOW,
    )


def test_stale_or_future_observation_is_rejected() -> None:
    desired, plan = desired_and_plan()
    for observed_at in (NOW - timedelta(seconds=61), NOW + timedelta(seconds=1)):
        with pytest.raises(ValueError, match="copier observation is stale"):
            bind_copier_repair_precondition(
                copier_id="sim-topology-a", durable_intent_id="intent-1", desired=desired,
                exclusions=evidence(), plan=plan,
                tabs=tabs(), observer_verifier=ObserverVerifier(),
                observation=CopierObservationProvenance("cross_trade_snapshot", "obs-1", observed_at, observed_topology_digest(tabs())),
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
                tabs=tabs(), observer_verifier=ObserverVerifier(),
                observation=CopierObservationProvenance("cross_trade_snapshot", "obs-1", NOW, observed_topology_digest(tabs())),
                evidence_id="evidence-1", now=NOW,
            )
