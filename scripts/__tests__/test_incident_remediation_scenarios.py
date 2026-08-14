from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from incident_observer import (  # noqa: E402
    AlertFire,
    IncidentIdentity,
    IntakeDecision,
    IntakeReport,
    MonitoringOnlyRunner,
    ScenarioAdapters,
    _report_for_fires,
)
from incident_remediation import RemediationResult  # noqa: E402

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

    def ingest_envelope(self, fire: AlertFire, envelope: dict[str, Any], decision: IntakeDecision, occurred_at: datetime, identity: IncidentIdentity, remediation: RemediationResult) -> None:
        del fire, envelope, decision, occurred_at
        if str(identity.event_id) not in self.seen_events:
            self.seen_events.add(str(identity.event_id))
            self.records.append((identity, remediation))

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
    result = []
    for index, scenario in enumerate(SCENARIOS, start=1):
        payload = {
            "schema_version": 1,
            "alert_event_id": scenario["event_id"],
            "alert_type": "future_monitor",
            "subject_id": "scenario",
            "severity": "CRITICAL",
            "source": "scenario-test",
            "host": "test-host",
            "detected_at": "2026-08-13T21:00:00Z",
            "remediation_class": scenario["remediation_class"],
            "affected_scope": scenario["scope"],
            "dedup_key": scenario["dedup_key"],
            "mode": "monitoring_only",
            "details": scenario.get("details", {}),
        }
        result.append(AlertFire(index, datetime.now(timezone.utc), payload))
    return result


def test_scenario_corpus_dispatches_only_exact_classes_without_operational_access():
    store = RecordingStore(fires())
    report = MonitoringOnlyRunner(adapters(store, ExplodingOperationalAdapter())).run(after_id=0)

    assert report == IntakeReport(scanned_count=8, accepted_count=8)
    assert len(store.records) == 7  # duplicate delivery has the same v1 event identity
    by_class = {result.source_remediation_class: result for _, result in store.records}
    for supported in ("ninjatrader_recovery", "stale_tick_recovery", "copier_repair", "failed_order_close_recovery"):
        assert by_class[supported].attempt_state == "proposed"
        assert by_class[supported].proposal is not None
    assert by_class["restart_everything_now"].attempt_state == "suppressed"
    assert by_class["restart_everything_now"].proposal is None
    invalid = next(result for _, result in store.records if result.suppression_reason == "invalid_class_specific_scope")
    assert invalid.attempt_state == "suppressed"
    ninja = by_class["ninjatrader_recovery"].proposal
    stale = by_class["stale_tick_recovery"].proposal
    copier = by_class["copier_repair"].proposal
    close = by_class["failed_order_close_recovery"].proposal
    assert ninja is not None and "Windows reboot prohibited" in ninja.safety_constraints
    assert stale is not None and "restart alone cannot prove feed recovery" in stale.safety_constraints
    assert copier is not None and "never invoke a potentially real-follower canary" in copier.safety_constraints
    assert close is not None and "blind resend prohibited" in close.safety_constraints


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
