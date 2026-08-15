from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from alert_envelope import build_alert_envelope  # noqa: E402
from incident_observer import (  # noqa: E402
    AlertFire,
    IncidentIdentity,
    IntakeReport,
    MonitoringOnlyRunner,
    PreparedIntake,
    ScenarioAdapters,
    _report_for_fires,
)
from incident_remediation import (  # noqa: E402
    ALLOWED_REMEDIATION_BY_ALERT_TYPE,
    Disposition,
    RemediationRequest,
    RemediationResult,
    dispatch_remediation,
)

SCENARIOS = json.loads((SCRIPTS / "fixtures" / "incident_remediation_scenarios.json").read_text())


@dataclass
class RecordingStore:
    fires: list[AlertFire]
    records: list[tuple[IncidentIdentity, RemediationResult]] = field(default_factory=list)
    seen_events: set[str] = field(default_factory=set)
    reports: list[IntakeReport] = field(default_factory=list)

    def iter_alert_fires(self, *, after_id: int | None, limit: int):
        return [fire for fire in self.fires if after_id is None or fire.fire_id > after_id][:limit]

    def replay_from_checkpoint(self, *, limit: int) -> IntakeReport:
        report = _report_for_fires(self.fires[:limit], self.ingest_envelope)
        self.record_intake_run(datetime.now(timezone.utc), datetime.now(timezone.utc), report)
        return report

    def ingest_envelope(self, intake: PreparedIntake) -> None:
        event_id = str(intake.identity.event_id)
        if event_id not in self.seen_events:
            self.seen_events.add(event_id)
            self.records.append((intake.identity, intake.remediation))

    def record_intake_run(self, started_at: datetime, completed_at: datetime, report: IntakeReport) -> None:
        del started_at, completed_at
        self.reports.append(report)


class ExplodingOperationalAdapter:
    def __getattr__(self, name: str):
        raise AssertionError(f"operational adapter was accessed: {name}")


class LedgerOperationalAdapter:
    def __init__(self, ledger: list[str]):
        self.ledger = ledger

    def __getattr__(self, name: str):
        def record(*_args: Any, **_kwargs: Any) -> None:
            self.ledger.append(name)
        return record


def adapters(store: RecordingStore, operational: Any) -> ScenarioAdapters:
    return ScenarioAdapters(store, operational, operational, operational, operational, operational, operational, operational)


def fires() -> list[AlertFire]:
    return [
        AlertFire(
            index,
            datetime.now(timezone.utc),
            build_alert_envelope(
                alert_event_id=scenario["event_id"],
                alert_type=scenario["alert_type"],
                subject_id="scenario",
                severity="CRITICAL",
                source="scenario-test",
                host="test-host",
                detected_at="2026-08-13T21:00:00Z",
                remediation_class=scenario["remediation_class"],
                affected_scope=scenario["scope"],
                dedup_key=scenario["dedup_key"],
                details=scenario.get("details", {}),
            ),
        )
        for index, scenario in enumerate(SCENARIOS, start=1)
    ]


def test_scenario_corpus_dispatches_only_authorized_pairs_without_operational_access():
    store = RecordingStore(fires())
    report = MonitoringOnlyRunner(adapters(store, ExplodingOperationalAdapter())).run(after_id=0)

    assert report == IntakeReport(scanned_count=8, accepted_count=8)
    assert len(store.records) == 7  # duplicate delivery has the same v1 event identity
    proposed_by_class = {
        result.source_remediation_class: result
        for _, result in store.records
        if result.disposition is Disposition.PROPOSED
    }
    for supported in ("ninjatrader_recovery", "stale_tick_recovery", "copier_repair", "failed_order_close_recovery"):
        assert proposed_by_class[supported].proposal is not None
    mismatch = next(result for _, result in store.records if result.suppression_reason == "alert_type_remediation_mismatch")
    assert mismatch.source_remediation_class == "failed_order_close_recovery"
    assert mismatch.proposal is None
    invalid = next(result for _, result in store.records if result.suppression_reason == "invalid_class_specific_scope")
    assert invalid.attempt_state == "suppressed"
    ninja = proposed_by_class["ninjatrader_recovery"].proposal
    stale = proposed_by_class["stale_tick_recovery"].proposal
    copier = proposed_by_class["copier_repair"].proposal
    close = proposed_by_class["failed_order_close_recovery"].proposal
    assert ninja is not None and "Windows reboot prohibited" in ninja.safety_constraints
    assert stale is not None and "restart alone cannot prove feed recovery" in stale.safety_constraints
    assert copier is not None and "never invoke a potentially real-follower canary" in copier.safety_constraints
    assert close is not None and "blind resend prohibited" in close.safety_constraints


@pytest.mark.parametrize(
    ("alert_type", "remediation_class", "scope"),
    [
        ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"}),
        ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}),
        ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a"}),
        ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
        ("failed_close", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
    ],
)
def test_every_canonical_alert_type_class_pair_proposes(alert_type: str, remediation_class: str, scope: dict[str, str]):
    result = dispatch_remediation(RemediationRequest("incident-1", alert_type, remediation_class, scope))

    assert ALLOWED_REMEDIATION_BY_ALERT_TYPE[alert_type].value == remediation_class
    assert result.disposition is Disposition.PROPOSED
    assert result.proposal is not None


@pytest.mark.parametrize("alert_type, remediation_class", [
    ("daily_digest", "failed_order_close_recovery"),
    ("unknown_alert_type", "failed_order_close_recovery"),
    ("stale_tick_detected", "copier_repair"),
])
def test_known_class_with_daily_unknown_or_cross_class_alert_type_is_suppressed(alert_type: str, remediation_class: str):
    valid_order_scope = {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}
    result = dispatch_remediation(RemediationRequest("incident-1", alert_type, remediation_class, valid_order_scope))

    assert result.disposition is Disposition.SUPPRESSED
    assert result.proposal is None
    assert result.suppression_reason == "alert_type_remediation_mismatch"


@pytest.mark.parametrize(
    ("alert_type", "remediation_class", "scope"),
    [
        ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader"}),
        ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "  "}),
        ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "contract", "host": "nt-01"}),
        ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01", "extra": "no"}),
        ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26"}),
        ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "  "}),
        ("stale_tick_detected", "stale_tick_recovery", {"kind": "copier", "contract": "MNQ 09-26", "feed": "primary"}),
        ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary", "extra": "no"}),
        ("copier_follower_unarmed", "copier_repair", {"kind": "copier"}),
        ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "  "}),
        ("copier_follower_unarmed", "copier_repair", {"kind": "contract", "copier_id": "sim-topology-a"}),
        ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a", "extra": "no"}),
        ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44"}),
        ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "  "}),
        ("failed_order", "failed_order_close_recovery", {"kind": "copier", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
        ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44", "extra": "no"}),
    ],
)
def test_class_specific_scope_rejects_missing_blank_wrong_kind_and_extra_keys(
    alert_type: str,
    remediation_class: str,
    scope: dict[str, str],
):
    result = dispatch_remediation(RemediationRequest("incident-1", alert_type, remediation_class, scope))

    assert result.disposition is Disposition.SUPPRESSED
    assert result.proposal is None
    assert result.suppression_reason == "invalid_class_specific_scope"


@pytest.mark.parametrize(
    ("alert_type", "remediation_class", "scope"),
    [
        ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": 1}),
        ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": 1}),
        ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": 1}),
        ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": 44, "durable_intent_id": "intent-44"}),
    ],
)
def test_class_specific_scope_rejects_non_string_values(
    alert_type: str,
    remediation_class: str,
    scope: dict[str, object],
):
    result = dispatch_remediation(RemediationRequest("incident-1", alert_type, remediation_class, scope))

    assert result.disposition is Disposition.SUPPRESSED
    assert result.proposal is None
    assert result.suppression_reason == "invalid_class_specific_scope"


def test_unsupported_class_stays_distinct_from_authorization_mismatch():
    result = dispatch_remediation(
        RemediationRequest("incident-1", "daily_digest", "restart_everything_now", {"kind": "unknown"})
    )

    assert result.disposition is Disposition.SUPPRESSED
    assert result.suppression_reason == "unsupported_remediation_class"


def test_repeated_observations_share_incident_scoped_proposal_and_step_keys_with_empty_operational_ledger():
    ledger: list[str] = []
    store = RecordingStore(fires())
    MonitoringOnlyRunner(adapters(store, LedgerOperationalAdapter(ledger))).run(after_id=0)

    stale = [(identity, result) for identity, result in store.records if result.source_remediation_class == "stale_tick_recovery" and result.proposal]
    assert len(stale) == 2
    first, second = stale
    assert first[0].incident_id == second[0].incident_id
    assert first[1].proposal is not None and second[1].proposal is not None
    assert first[1].proposal.idempotency_key == second[1].proposal.idempotency_key
    assert [step.idempotency_key for step in first[1].proposal.steps] == [step.idempotency_key for step in second[1].proposal.steps]
    assert ledger == []


def test_scope_digest_keeps_same_scope_keys_stable_and_separates_distinct_scopes():
    first_scope = {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    same_scope = {"feed": "primary", "contract": "MNQ 09-26", "kind": "contract"}
    different_scope = {"kind": "contract", "contract": "MES 09-26", "feed": "primary"}
    first = dispatch_remediation(RemediationRequest("incident-1", "stale_tick_detected", "stale_tick_recovery", first_scope))
    same = dispatch_remediation(RemediationRequest("incident-1", "stale_tick_detected", "stale_tick_recovery", same_scope))
    different = dispatch_remediation(RemediationRequest("incident-1", "stale_tick_detected", "stale_tick_recovery", different_scope))

    assert first.proposal is not None and same.proposal is not None and different.proposal is not None
    assert first.proposal.idempotency_key == same.proposal.idempotency_key
    assert [step.idempotency_key for step in first.proposal.steps] == [step.idempotency_key for step in same.proposal.steps]
    assert first.proposal.idempotency_key != different.proposal.idempotency_key
    assert [step.idempotency_key for step in first.proposal.steps] != [step.idempotency_key for step in different.proposal.steps]


def test_proposal_persists_its_canonical_immutable_target_scope():
    scope = {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    request = RemediationRequest("incident-1", "stale_tick_detected", "stale_tick_recovery", scope)
    scope["contract"] = "MUTATED"
    result = dispatch_remediation(request)

    assert result.proposal is not None
    assert result.proposal.affected_scope.as_affected_scope() == {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    assert result.as_details()["proposal"]["affected_scope"] == {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    with pytest.raises((AttributeError, TypeError)):
        result.proposal.affected_scope.kind = "mutated"  # type: ignore[misc]


def test_authorization_mapping_cannot_be_mutated_in_process():
    with pytest.raises(TypeError):
        ALLOWED_REMEDIATION_BY_ALERT_TYPE["daily_digest"] = dispatch_remediation  # type: ignore[index,assignment]


def test_suppressed_remediation_is_accepted_as_incident_evidence_without_a_proposal():
    daily = next(fire for fire in fires() if fire.payload["alert_type"] == "daily_digest")
    store = RecordingStore([daily])

    report = MonitoringOnlyRunner(adapters(store, ExplodingOperationalAdapter())).run(after_id=0)

    assert report == IntakeReport(scanned_count=1, accepted_count=1)
    assert len(store.records) == 1
    assert store.records[0][1].disposition is Disposition.SUPPRESSED
    assert store.records[0][1].proposal is None
    assert store.records[0][1].suppression_reason == "alert_type_remediation_mismatch"
