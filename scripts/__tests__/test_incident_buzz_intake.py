from __future__ import annotations

import json
import sys
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))

from alert_envelope import build_alert_envelope, serialize_alert_envelope  # noqa: E402
from incident_buzz_intake import (  # noqa: E402
    MAX_CONTENT_BYTES,
    MAX_MARKER_BYTES,
    BuzzIntakeContractError,
    BuzzIntakeEvidence,
    intake_trusted_buzz_event,
)
from incident_observer import (  # noqa: E402
    AlertFire,
    ForbiddenOperationalAdapter,
    IntakeReport,
    MonitoringOnlyRunner,
    PreparedIntake,
    ScenarioAdapters,
)

AUTHOR = "a" * 64
EVENT_ID = "b" * 64
ALERT_EVENT_ID = "00000000-0000-4000-8000-000000000001"


def envelope(**changes: Any) -> dict[str, Any]:
    return {
        **build_alert_envelope(
            alert_type="stale_tick_detected",
            subject_id="MNQ",
            severity="CRITICAL",
            source="watchdog",
            alert_event_id=ALERT_EVENT_ID,
            host="ralph-discovery",
            detected_at="2026-08-13T21:00:00Z",
            details={"age_seconds": 91},
        ),
        **changes,
    }


def event(content: Any, **changes: Any) -> dict[str, Any]:
    return {
        "id": EVENT_ID,
        "pubkey": AUTHOR,
        "created_at": 1_786_120_800,
        "kind": 9,
        "tags": [],
        "content": content,
        **changes,
    }


def marked(payload: dict[str, Any], prefix: str = "operator context ") -> str:
    return f"{prefix}`RALPH_ALERT_ENVELOPE_V1 {serialize_alert_envelope(payload)}`"


def fire(payload: Any | None = None) -> AlertFire:
    return AlertFire(123, datetime(2026, 8, 13, tzinfo=timezone.utc), envelope() if payload is None else payload)


class Callbacks:
    def __init__(self, row: Any):
        self.row = row
        self.lookup_ids: list[str] = []
        self.intakes: list[AlertFire] = []

    def lookup(self, alert_event_id: str) -> Any:
        self.lookup_ids.append(alert_event_id)
        return self.row

    def intake(self, durable_fire: AlertFire) -> IntakeReport:
        self.intakes.append(durable_fire)
        return IntakeReport(1, 1, 0, 0)


class ImmediateMemoryIncidentStore:
    """Minimal idempotent store fake for the real immediate-runner seam."""

    def __init__(self) -> None:
        self.checkpoint: int | None = None
        self.incident_ids: set[str] = set()
        self.observation_ids: set[str] = set()
        self.action_keys: set[tuple[str, str]] = set()
        self.reports: list[IntakeReport] = []

    def iter_alert_fires(self, *, after_id: int | None, limit: int):
        return ()

    def replay_from_checkpoint(self, *, limit: int) -> IntakeReport:
        return IntakeReport()

    def ingest_envelope(self, intake: PreparedIntake) -> None:
        incident_id = str(intake.identity.incident_id)
        observation_id = str(intake.identity.observation_id)
        if observation_id in self.observation_ids:
            return
        self.incident_ids.add(incident_id)
        self.observation_ids.add(observation_id)
        self.action_keys.add((incident_id, f"route:{intake.identity.event_id}"))

    def record_intake_run(self, _started_at: datetime, _completed_at: datetime, report: IntakeReport) -> None:
        self.reports.append(report)


def immediate_runner(store: ImmediateMemoryIncidentStore) -> MonitoringOnlyRunner:
    forbidden = lambda name: ForbiddenOperationalAdapter(name)
    return MonitoringOnlyRunner(
        ScenarioAdapters(
            incident_store=store,
            buzz=forbidden("buzz"),
            ssh_services=forbidden("ssh_services"),
            broker=forbidden("broker"),
            windows=forbidden("windows"),
            copier=forbidden("copier"),
            github=forbidden("github"),
            deploy=forbidden("deploy"),
        )
    )


def deliver(raw_event: Any, callbacks: Callbacks, authors: Any = (AUTHOR,)):
    return intake_trusted_buzz_event(
        raw_event,
        trusted_authors=authors,
        lookup_fire=callbacks.lookup,
        intake_immediately=callbacks.intake,
    )


def test_accepts_trusted_canonical_event_and_passes_exact_durable_object():
    durable = fire()
    callbacks = Callbacks(durable)

    result = deliver(event(marked(durable.payload)), callbacks)

    assert result.status == "accepted"
    assert result.reason == "accepted"
    assert result.evidence == BuzzIntakeEvidence(EVENT_ID, AUTHOR, ALERT_EVENT_ID, 123)
    assert callbacks.lookup_ids == [ALERT_EVENT_ID]
    assert callbacks.intakes == [durable]
    assert callbacks.intakes[0] is durable
    assert result.evidence.activation_mode == "monitoring_only"
    assert result.evidence.would_execute is False
    with pytest.raises(FrozenInstanceError):
        result.evidence.alert_fire_id = 0  # type: ignore[misc]


@pytest.mark.parametrize("report", [None, object()], ids=["none", "wrong_type"])
def test_non_report_immediate_intake_result_raises_contract_error_without_accepted_evidence(report: Any):
    callbacks = Callbacks(fire())

    with pytest.raises(BuzzIntakeContractError, match="immediate intake must return one successful IntakeReport"):
        intake_trusted_buzz_event(
            event(marked(callbacks.row.payload)),
            trusted_authors=(AUTHOR,),
            lookup_fire=callbacks.lookup,
            intake_immediately=lambda _fire: report,  # type: ignore[return-value]
        )

    assert callbacks.lookup_ids == [ALERT_EVENT_ID]
    assert callbacks.intakes == []


@pytest.mark.parametrize(
    "report",
    [
        IntakeReport(True, 1, 0, 0),
        IntakeReport(0, 1, 0, 0),
        IntakeReport(1, 0, 0, 0),
        IntakeReport(1, 1, 1, 0),
        IntakeReport(1, 1, 0, 1),
    ],
    ids=["non_integer_scanned", "scanned", "accepted", "legacy", "invalid"],
)
def test_wrong_immediate_intake_counters_raise_contract_error_without_accepted_evidence(report: IntakeReport):
    durable = fire()

    with pytest.raises(BuzzIntakeContractError, match="immediate intake must return one successful IntakeReport"):
        intake_trusted_buzz_event(
            event(marked(durable.payload)),
            trusted_authors=(AUTHOR,),
            lookup_fire=lambda _alert_event_id: durable,
            intake_immediately=lambda _fire: report,
        )


def test_immediate_intake_exception_propagates_loudly():
    durable = fire()

    def exploding_intake(_fire: AlertFire) -> IntakeReport:
        raise RuntimeError("in-memory intake failure")

    with pytest.raises(RuntimeError, match="in-memory intake failure"):
        intake_trusted_buzz_event(
            event(marked(durable.payload)),
            trusted_authors=(AUTHOR,),
            lookup_fire=lambda _alert_event_id: durable,
            intake_immediately=exploding_intake,
        )


@pytest.mark.parametrize(
    ("authors", "raw_event", "reason"),
    [
        ((AUTHOR,), event(marked(envelope()), pubkey="c" * 64), "untrusted_author"),
        ((), event(marked(envelope())), "invalid_trusted_authors"),
        (("A" * 64,), event(marked(envelope())), "invalid_trusted_authors"),
        ((AUTHOR,), "not a mapping", "invalid_event"),
        ((AUTHOR,), event(marked(envelope()), id="B" * 64), "invalid_event"),
        ((AUTHOR,), event(marked(envelope()), pubkey="bad"), "invalid_event"),
        ((AUTHOR,), event(marked(envelope()), created_at=True), "invalid_event"),
        ((AUTHOR,), event(marked(envelope()), kind="9"), "invalid_event"),
        ((AUTHOR,), event(None), "invalid_event"),
    ],
)
def test_author_and_security_shape_rejections_never_invoke_callbacks(authors, raw_event, reason):
    callbacks = Callbacks(fire())

    result = deliver(raw_event, callbacks, authors)

    assert result.reason == reason
    assert callbacks.lookup_ids == []
    assert callbacks.intakes == []


@pytest.mark.parametrize(
    "content",
    [
        "human prose only",
        marked(envelope()) + " trailing prose",
        marked(envelope()) + " `RALPH_ALERT_ENVELOPE_V1 {} `",
        "`RALPH_ALERT_ENVELOPE_V1 {not-json}`",
        "`RALPH_ALERT_ENVELOPE_V1 []`",
        "`RALPH_ALERT_ENVELOPE_V1 {}`",
        "`RALPH_ALERT_ENVELOPE_V1 " + json.dumps(envelope()) + "`",
        "`RALPH_ALERT_ENVELOPE_V1 " + serialize_alert_envelope(envelope(details={"blob": "x" * MAX_MARKER_BYTES})) + "`",
        "x" * (MAX_CONTENT_BYTES + 1),
    ],
    ids=[
        "missing",
        "trailing_text",
        "duplicate",
        "malformed_json",
        "non_object",
        "invalid_envelope",
        "noncanonical_json",
        "oversized_marker",
        "oversized_content",
    ],
)
def test_marker_failures_never_reach_correlation(content):
    callbacks = Callbacks(fire())

    result = deliver(event(content), callbacks)

    assert result.reason in {"invalid_event", "invalid_marker"}
    assert callbacks.lookup_ids == []
    assert callbacks.intakes == []


@pytest.mark.parametrize(
    ("row", "content_payload", "reason"),
    [
        (None, envelope(), "missing_durable_fire"),
        ({"not": "a fire"}, envelope(), "invalid_durable_fire"),
        (fire({"not": "an envelope"}), envelope(), "invalid_durable_payload"),
        (fire(envelope(alert_event_id="00000000-0000-4000-8000-000000000002")), envelope(), "durable_event_id_mismatch"),
        (fire(envelope(alert_type="failed_order")), envelope(), "durable_envelope_mismatch"),
        (fire(envelope(details={"blob": "x" * MAX_MARKER_BYTES})), envelope(), "invalid_durable_payload"),
    ],
    ids=["missing", "wrong_type", "invalid_payload", "event_id_mismatch", "canonical_mismatch", "oversized_durable"],
)
def test_durable_correlation_failures_do_not_invoke_intake(row, content_payload, reason):
    callbacks = Callbacks(row)

    result = deliver(event(marked(content_payload)), callbacks)

    assert result.reason == reason
    assert callbacks.lookup_ids == [ALERT_EVENT_ID]
    assert callbacks.intakes == []


@pytest.mark.parametrize(
    "row",
    [
        AlertFire(True, datetime(2026, 8, 13, tzinfo=timezone.utc), envelope()),
        AlertFire(0, datetime(2026, 8, 13, tzinfo=timezone.utc), envelope()),
        AlertFire(123, datetime(2026, 8, 13), envelope()),
        AlertFire(123, "not a datetime", envelope()),  # type: ignore[arg-type]
    ],
    ids=["boolean_fire_id", "zero_fire_id", "naive_fired_at", "non_datetime_fired_at"],
)
def test_invalid_durable_metadata_does_not_invoke_intake(row: AlertFire):
    callbacks = Callbacks(row)

    result = deliver(event(marked(envelope())), callbacks)

    assert result.status == "rejected"
    assert result.reason == "invalid_durable_fire"
    assert result.evidence is None
    assert callbacks.lookup_ids == [ALERT_EVENT_ID]
    assert callbacks.intakes == []


def test_duplicate_delivery_converges_through_real_immediate_runner_without_advancing_checkpoint():
    durable = fire()
    store = ImmediateMemoryIncidentStore()
    runner = immediate_runner(store)
    delivery = event(marked(durable.payload))

    first = intake_trusted_buzz_event(
        delivery,
        trusted_authors=(AUTHOR,),
        lookup_fire=lambda _alert_event_id: durable,
        intake_immediately=runner.intake_immediately,
    )
    second = intake_trusted_buzz_event(
        delivery,
        trusted_authors=(AUTHOR,),
        lookup_fire=lambda _alert_event_id: durable,
        intake_immediately=runner.intake_immediately,
    )

    assert [first.status, second.status] == ["accepted", "accepted"]
    assert store.reports == [IntakeReport(1, 1, 0, 0), IntakeReport(1, 1, 0, 0)]
    assert len(store.incident_ids) == 1
    assert len(store.observation_ids) == 1
    assert len(store.action_keys) == 1
    assert store.checkpoint is None


def test_lookup_exception_propagates_without_intake():
    callbacks = Callbacks(fire())
    expected = RuntimeError("in-memory failure")

    def exploding_lookup(_alert_event_id: str) -> AlertFire:
        raise expected

    with pytest.raises(RuntimeError) as raised:
        intake_trusted_buzz_event(
            event(marked(envelope())),
            trusted_authors=(AUTHOR,),
            lookup_fire=exploding_lookup,
            intake_immediately=callbacks.intake,
        )

    assert raised.value is expected
    assert callbacks.intakes == []
