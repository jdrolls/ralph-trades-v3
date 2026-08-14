from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))

from incident_observer import (  # noqa: E402
    AlertFire,
    ForbiddenOperationalAdapter,
    IntakeDecision,
    IntakeReport,
    MonitoringOnlyRunner,
    PreparedIntake,
    ScenarioAdapters,
    _as_envelope,
    _report_for_fires,
    classify_alert,
)

FIXTURE_PATH = SCRIPTS_DIR / "fixtures" / "incident_observer_replay.json"


@dataclass
class MemoryIncidentStore:
    fires: list[AlertFire]
    incidents: dict[str, dict[str, Any]] = field(default_factory=dict)
    observations: set[str] = field(default_factory=set)
    actions: set[tuple[str, str]] = field(default_factory=set)
    remediations: list[Any] = field(default_factory=list)
    reports: list[IntakeReport] = field(default_factory=list)
    checkpoint: int | None = None

    def iter_alert_fires(self, *, after_id: int | None, limit: int):
        return sorted(
            (fire for fire in self.fires if after_id is None or fire.fire_id > after_id),
            key=lambda fire: fire.fire_id,
        )[:limit]

    def replay_from_checkpoint(self, *, limit: int) -> IntakeReport:
        fires = list(self.iter_alert_fires(after_id=self.checkpoint, limit=limit))
        report = _report_for_fires(fires, self.ingest_envelope)
        if fires:
            self.checkpoint = fires[-1].fire_id
        self.record_intake_run(datetime.now(timezone.utc), datetime.now(timezone.utc), report)
        return report

    def ingest_envelope(self, intake: PreparedIntake) -> None:
        envelope = intake.envelope
        fingerprint = f"v1:{envelope['alert_type']}:{envelope['dedup_key']}"
        incident = self.incidents.setdefault(
            fingerprint,
            {
                "classification": intake.decision.classification,
                "route": intake.decision.route,
                "sla_minutes": intake.decision.sla_minutes,
                "count": 0,
            },
        )
        event_id = envelope["alert_event_id"]
        if event_id in self.observations:
            return
        self.observations.add(event_id)
        incident["count"] += 1
        self.remediations.append(intake.remediation)
        self.actions.add((fingerprint, f"route:{event_id}"))

    def record_intake_run(self, _started_at: datetime, _completed_at: datetime, report: IntakeReport) -> None:
        self.reports.append(report)


def forbidden_adapters(store: MemoryIncidentStore) -> ScenarioAdapters:
    return ScenarioAdapters(
        incident_store=store,
        buzz=ForbiddenOperationalAdapter("buzz"),
        ssh_services=ForbiddenOperationalAdapter("ssh_services"),
        broker=ForbiddenOperationalAdapter("broker"),
        windows=ForbiddenOperationalAdapter("windows"),
        copier=ForbiddenOperationalAdapter("copier"),
        github=ForbiddenOperationalAdapter("github"),
        deploy=ForbiddenOperationalAdapter("deploy"),
    )


def fixture_fires() -> list[AlertFire]:
    raw = json.loads(FIXTURE_PATH.read_text())
    return [
        AlertFire(
            fire_id=item["alert_fire"]["id"],
            fired_at=datetime.fromisoformat(item["alert_fire"]["fired_at"].replace("Z", "+00:00")),
            payload=item["alert_fire"]["payload"],
        )
        for item in raw
    ]


def test_replay_fixture_classifications_are_explicit_and_machine_mapped():
    raw = json.loads(FIXTURE_PATH.read_text())
    for item in raw:
        payload = item["alert_fire"]["payload"]
        if payload is None:
            assert item["classification"] == "legacy_unprocessable"
        else:
            assert classify_alert(payload["alert_type"]).classification == item["classification"]


def test_immediate_intake_and_checkpoint_replay_of_same_persisted_row_converge():
    fire = fixture_fires()[0]
    immediate = MemoryIncidentStore([fire])
    recovery = MemoryIncidentStore([fire])

    # Immediate delivery enters through its own seam, not through runner.run().
    assert MonitoringOnlyRunner(forbidden_adapters(immediate)).intake_immediately(fire) == IntakeReport(1, 1, 0, 0)
    # Recovery takes the durable checkpoint path over that exact alert_fires row.
    assert MonitoringOnlyRunner(forbidden_adapters(recovery)).run() == IntakeReport(1, 1, 0, 0)
    assert recovery.checkpoint == fire.fire_id

    assert recovery.incidents == immediate.incidents
    assert recovery.observations == immediate.observations
    assert recovery.actions == immediate.actions


def test_checkpoint_advances_past_legacy_invalid_and_duplicate_rows():
    valid = fixture_fires()[0]
    invalid = AlertFire(3001, valid.fired_at, {**valid.payload, "mode": "execute"})
    legacy = AlertFire(3002, valid.fired_at, None)
    duplicate = AlertFire(3003, valid.fired_at, valid.payload)
    store = MemoryIncidentStore([valid, invalid, legacy, duplicate])
    runner = MonitoringOnlyRunner(forbidden_adapters(store))

    assert runner.run() == IntakeReport(4, 2, 1, 1)
    assert store.checkpoint == duplicate.fire_id
    assert runner.run() == IntakeReport()
    assert len(store.observations) == 1
    assert len(store.actions) == 1


def test_duplicate_delivery_is_idempotent_for_observation_and_action():
    original = fixture_fires()[0]
    duplicate = AlertFire(original.fire_id + 100, datetime.now(timezone.utc), original.payload)
    store = MemoryIncidentStore([original, duplicate])

    report = MonitoringOnlyRunner(forbidden_adapters(store)).run()

    assert report == IntakeReport(2, 2, 0, 0)
    assert len(store.incidents) == 1
    assert len(store.observations) == 1
    assert len(store.actions) == 1
    assert next(iter(store.incidents.values()))["count"] == 1


def test_legacy_and_invalid_rows_are_audited_without_scope_inference():
    valid = fixture_fires()[0]
    invalid_mode = dict(valid.payload)
    invalid_mode["mode"] = "execute"
    invalid = AlertFire(3001, valid.fired_at, invalid_mode)
    legacy = AlertFire(3002, valid.fired_at, {"message": "close every account now"})
    store = MemoryIncidentStore([legacy, invalid])

    report = MonitoringOnlyRunner(forbidden_adapters(store)).run()

    assert report == IntakeReport(scanned_count=2, accepted_count=0, legacy_unprocessable_count=1, invalid_envelope_count=1)
    assert store.incidents == {}
    assert store.observations == set()
    assert store.reports == [report]


def test_invalid_detected_at_is_counted_and_does_not_stall_direct_replay():
    fire = fixture_fires()[0]
    invalid_timestamp = AlertFire(fire.fire_id, fire.fired_at, {**fire.payload, "detected_at": "not-a-timestamp"})
    store = MemoryIncidentStore([invalid_timestamp])

    report = MonitoringOnlyRunner(forbidden_adapters(store)).run(after_id=0)

    assert report == IntakeReport(1, 0, 0, 1)
    assert store.incidents == {}


def test_observer_sanitizes_nested_secrets_before_ingestion():
    envelope = dict(fixture_fires()[0].payload)
    envelope["details"] = {"safe": "kept", "nested": {"token": "do-not-persist"}}

    validated = _as_envelope(envelope)

    assert validated is not None
    assert validated.envelope["details"] == {"safe": "kept", "nested": {"token": "[redacted]"}}


def test_validated_envelope_is_detached_from_caller_owned_nested_scope_and_details():
    envelope = dict(fixture_fires()[0].payload)
    envelope["affected_scope"] = {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    envelope["details"] = {"nested": {"safe": "original"}}

    validated = _as_envelope(envelope)
    envelope["affected_scope"]["contract"] = "MUTATED"
    envelope["details"]["nested"]["safe"] = "MUTATED"

    assert validated is not None
    assert validated.envelope["affected_scope"] == {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}
    assert validated.envelope["details"] == {"nested": {"safe": "original"}}


def test_cross_type_dedup_keys_have_distinct_incident_fingerprints():
    known = fixture_fires()[0]
    unknown_payload = {
        **known.payload,
        "alert_event_id": "10000000-0000-4000-8000-000000000099",
        "alert_type": "future_monitor",
    }
    unknown = AlertFire(known.fire_id + 1, known.fired_at, unknown_payload)
    store = MemoryIncidentStore([unknown, known])

    report = MonitoringOnlyRunner(forbidden_adapters(store)).run(after_id=0)

    assert report == IntakeReport(2, 2, 0, 0)
    assert set(store.incidents) == {
        "v1:active_instrument_cache_unhealthy:active_instrument_cache_unhealthy:MNQ",
        "v1:future_monitor:active_instrument_cache_unhealthy:MNQ",
    }
    assert store.incidents["v1:active_instrument_cache_unhealthy:active_instrument_cache_unhealthy:MNQ"]["classification"] == "actionable"
    assert store.incidents["v1:future_monitor:active_instrument_cache_unhealthy:MNQ"]["classification"] == "unknown"


def test_classification_drives_hypothetical_route_and_sla_without_prose():
    assert classify_alert("active_instrument_cache_unhealthy") == IntakeDecision("actionable", "investigate_data", 15)
    assert classify_alert("account_snapshot_liveness") == IntakeDecision("actionable", "investigate_liveness", 15)
    assert classify_alert("ninjatrader_unhealthy") == IntakeDecision("actionable", "investigate_liveness", 1.5)
    assert classify_alert("stale_tick_detected") == IntakeDecision("actionable", "investigate_data", 1)
    assert classify_alert("copier_follower_unarmed") == IntakeDecision("actionable", "investigate_liveness", 0.5)
    assert classify_alert("failed_order") == IntakeDecision("actionable", "investigate_liveness", 0.5)
    assert classify_alert("failed_close") == IntakeDecision("actionable", "investigate_liveness", 0.25)
    assert classify_alert("daily_digest") == IntakeDecision("informational", "observe_only", 240)
    assert classify_alert("archetype_verify_completed") == IntakeDecision("self_healed", "observe_only", 60)
    assert classify_alert("a prose-only future alert") == IntakeDecision("unknown", "review_operator", 240)


def test_runner_does_not_invoke_any_operational_adapter():
    store = MemoryIncidentStore(fixture_fires()[:1])
    report = MonitoringOnlyRunner(forbidden_adapters(store)).run()

    assert report.accepted_count == 1
    # Any access to an operational adapter would already have raised AssertionError.


@pytest.mark.parametrize("limit", [0, -1, 10_001])
def test_limit_is_bounded(limit: int):
    with pytest.raises(ValueError, match="between 1 and 10000"):
        MonitoringOnlyRunner(forbidden_adapters(MemoryIncidentStore([]))).run(limit=limit)
