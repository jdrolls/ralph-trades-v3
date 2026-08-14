from __future__ import annotations

import json
import os
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_control_plane as plane  # noqa: E402
from incident_buzz_consumer import BuzzConsumerConfig, BuzzConsumerReport  # noqa: E402
from incident_containment_watchdog import DECISION_NAMESPACE_QUALIFIER, WouldContainDecision  # noqa: E402
from incident_dorax_failover import (  # noqa: E402
    DoraXContainmentEvidence,
    DoraXEscalationRequest,
    derive_escalation_idempotency_key,
)
from incident_lease import ClaimDisposition, ClaimResult, Lease  # noqa: E402
from incident_remediation import RemediationRequest, dispatch_remediation  # noqa: E402

RESPONDER = "a" * 64
ALERT_AUTHOR = "b" * 64
DORAX = "c" * 64
OWNER = "d" * 64


def write_private(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def config_file(tmp_path: Path, *, switch: Path | None = None) -> Path:
    switch = switch or tmp_path / "kill"
    path = tmp_path / "control.env"
    write_private(path, "\n".join((
        f"RALPH_RESPONDER_PUBKEY={RESPONDER}",
        f"RALPH_ALERT_AUTHOR_PUBKEY={ALERT_AUTHOR}",
        f"RALPH_DORAX_PUBKEY={DORAX}",
        f"RALPH_OWNER_PUBKEY={OWNER}",
        f"RALPH_RESPONDER_HOST_KILL_SWITCH={switch}",
        "",
    )))
    return path


def test_control_config_requires_mode_0600_exact_distinct_host_local_identities(tmp_path):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    path = config_file(tmp_path, switch=switch)

    loaded = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(path)})
    assert loaded == plane.ControlPlaneConfig(RESPONDER, ALERT_AUTHOR, DORAX, OWNER, str(switch))

    path.chmod(0o644)
    with pytest.raises(plane.ControlPlaneConfigurationError, match="owner-only"):
        plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(path)})


@pytest.mark.parametrize("duplicate", (RESPONDER, ALERT_AUTHOR, DORAX))
def test_control_config_rejects_each_conflated_identity(tmp_path, duplicate):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    path = config_file(tmp_path, switch=switch)
    path.write_text(path.read_text().replace(f"RALPH_OWNER_PUBKEY={OWNER}", f"RALPH_OWNER_PUBKEY={duplicate}"))
    path.chmod(0o600)

    with pytest.raises(plane.ControlPlaneConfigurationError, match="distinct"):
        plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(path)})


def test_owner_pause_state_accepts_only_exact_owner_kind9_and_latest_resume():
    event = lambda identifier, author, created, content: {
        "id": identifier, "pubkey": author, "created_at": created, "kind": 9,
        "tags": [], "content": content,
    }
    paused, state = plane.owner_pause_state([
        event("d" * 64, "e" * 64, 10, "RALPH_RESPONDER_RESUME_V1"),
        event("f" * 64, OWNER, 11, "RALPH_RESPONDER_PAUSE_V1"),
        event("1" * 64, OWNER, 12, "RALPH_RESPONDER_RESUME_V1"),
    ], OWNER)
    assert (paused, state) == (False, "owner_resumed")
    assert plane.owner_pause_state([], OWNER) == (True, "owner_pause_state_missing")
    assert plane.owner_pause_state([event("f" * 64, OWNER, 1, "RALPH_RESPONDER_PAUSE_V1") | {"extra": True}], OWNER) == (True, "owner_pause_state_missing")


def test_runtime_keeps_intake_containment_and_evidence_live_during_provider_outage_and_both_pauses(tmp_path, monkeypatch):
    switch = tmp_path / "kill"
    write_private(switch, "pause\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    calls: list[str] = []
    monkeypatch.setattr(plane, "run_containment", lambda _factory, limit: calls.append(f"contain:{limit}") or [])
    monkeypatch.setattr(plane, "read_owner_pause_state", lambda *_args, **_kwargs: (True, "owner_paused"))

    def consume(_factory):
        calls.append("intake")
        return BuzzConsumerReport(accepted_count=1, events_seen=1, pages=1)

    def responder(_factory, limit, ttl):
        calls.append(f"responder:{limit}:{ttl}")
        return []

    evidence = plane.MonitoringControlPlane(lambda: object(), config).run(
        buzz_config=BuzzConsumerConfig("/bin/true", "relay", "ralph-alerts", "private", ALERT_AUTHOR),
        consume_buzz=consume, run_responder=responder, limit=1, ttl_seconds=30,
        provider_available=False, now=lambda: 1_000,
    )
    payload = json.loads(plane.render_evidence(evidence))
    assert calls == ["contain:1", "intake", "responder:1:30"]
    assert payload["provider_state"] == "provider_unavailable"
    assert payload["containment"]["projection"] == "deterministic_monitoring_only"
    assert payload["containment"]["would_execute"] is False
    assert payload["pause"]["model_remediation_paused"] is True
    assert payload["pause"]["owner_paused"] is True and payload["pause"]["host_paused"] is True
    assert payload["would_execute"] is False


@pytest.mark.parametrize("wrong_author", (RESPONDER, DORAX, OWNER, "e" * 64))
def test_runtime_rejects_every_alert_author_mismatch_before_any_callback(tmp_path, wrong_author):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    runtime = plane.MonitoringControlPlane(lambda: object(), config)
    with pytest.raises(plane.ControlPlaneStateError, match="alert-author Buzz trust binding"):
        runtime.run(
            buzz_config=BuzzConsumerConfig("/bin/true", "relay", "ralph-alerts", "private", wrong_author),
            consume_buzz=lambda _factory: pytest.fail("intake must not run"),
            run_responder=lambda *_args: pytest.fail("responder must not run"),
            limit=1, ttl_seconds=30, provider_available=None, now=lambda: 1_000,
        )


def test_missing_or_invalid_host_kill_switch_pauses_only_model_remediation(tmp_path):
    assert plane._host_pause(str(tmp_path / "missing")) == (True, "host_kill_switch_unavailable")
    invalid = tmp_path / "invalid"
    write_private(invalid, "unexpected\n")
    assert plane._host_pause(str(invalid)) == (True, "host_kill_switch_invalid")


def _dorax_request(*, event_change=None, containment=None):
    incident_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "control-plane-dorax"))
    result = dispatch_remediation(RemediationRequest(
        incident_id, "stale_tick_detected", "stale_tick_recovery",
        {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"},
    ))
    assert result.proposal is not None
    proposal = result.proposal
    thread = "e" * 64
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "control-plane-escalation"))
    event = {
        "event_version": "dorax-escalation-v1", "event_id": event_id,
        "incident_id": incident_id, "alert_thread_event_id": thread,
        "author_pubkey": RESPONDER, "target_pubkey": DORAX,
        "proposal_idempotency_key": proposal.idempotency_key,
        "escalation_idempotency_key": derive_escalation_idempotency_key(
            event_id, incident_id, thread, proposal.idempotency_key, RESPONDER, DORAX,
        ),
    }
    if event_change:
        event.update(event_change)
    if containment is None:
        containment = WouldContainDecision(
            uuid.UUID(incident_id), proposal.remediation_class.value,
            proposal.affected_scope.as_affected_scope(), proposal.idempotency_key,
            proposal.steps[0], datetime(2026, 8, 14, tzinfo=timezone.utc), 1.0,
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{DECISION_NAMESPACE_QUALIFIER}:{incident_id}:{proposal.remediation_class.value}:{proposal.idempotency_key}",
            ),
        )
    return DoraXEscalationRequest(
        event, proposal, "f" * 64, "0" * 64, 30, thread,
        (proposal.steps[0].idempotency_key,), containment,
    )


def test_control_plane_binds_dorax_responder_mention_thread_containment_expiry_and_completed_steps(tmp_path, monkeypatch):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    calls = []

    class RecordingCoordinator:
        def __init__(self, _factory):
            pass

        def acquire(self, incident_id, owner_id, ttl_seconds):
            calls.append((incident_id, owner_id, ttl_seconds))
            return ClaimResult(ClaimDisposition.ACQUIRED, Lease(
                uuid.uuid5(uuid.NAMESPACE_URL, "control-plane-lease"), uuid.UUID(incident_id),
                owner_id, datetime(2026, 8, 15, tzinfo=timezone.utc),
            ))

    monkeypatch.setattr(plane, "IncidentLeaseCoordinator", RecordingCoordinator)
    evidence = plane.MonitoringControlPlane(lambda: object(), config).coordinate_dorax(_dorax_request())

    assert calls == [(evidence.incident_id, "dorax", 30)]
    assert evidence.authentication_succeeded is True and evidence.mention_succeeded is True
    assert evidence.lease_expires_at == "2026-08-15T00:00:00+00:00"
    assert evidence.responder_cycle is not None
    assert evidence.responder_cycle.steps[0].denial_reason == "duplicate_destructive_action"
    assert all(step.would_execute is False for step in evidence.responder_cycle.steps)


@pytest.mark.parametrize("event_change, bad_containment", [
    ({"author_pubkey": ALERT_AUTHOR}, False),
    ({"target_pubkey": ALERT_AUTHOR}, False),
    ({"alert_thread_event_id": "f" * 64}, False),
    ({}, True),
])
def test_control_plane_rejects_dorax_binding_failures_before_lease(tmp_path, monkeypatch, event_change, bad_containment):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    calls = []

    class RecordingCoordinator:
        def __init__(self, _factory):
            pass

        def acquire(self, *args):
            calls.append(args)
            pytest.fail("lease must not run")

    request = _dorax_request(event_change=event_change)
    if bad_containment:
        request = _dorax_request(containment=object())
    monkeypatch.setattr(plane, "IncidentLeaseCoordinator", RecordingCoordinator)
    evidence = plane.MonitoringControlPlane(lambda: object(), config).coordinate_dorax(request)

    assert evidence.denial_reason is not None
    assert calls == []


def test_control_plane_does_not_admit_caller_supplied_detached_containment_evidence(tmp_path, monkeypatch):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    source = _dorax_request()
    assert type(source.containment_evidence) is DoraXContainmentEvidence
    request = DoraXEscalationRequest(
        source.event, source.proposal, source.trusted_responder_pubkey,
        source.trusted_dorax_pubkey, source.ttl_seconds,
        source.expected_alert_thread_event_id,
        source.completed_step_idempotency_keys, source.containment_evidence,
    )
    calls = []

    class RecordingCoordinator:
        def __init__(self, _factory):
            pass

        def acquire(self, *args):
            calls.append(args)
            pytest.fail("lease must not run")

    monkeypatch.setattr(plane, "IncidentLeaseCoordinator", RecordingCoordinator)
    evidence = plane.MonitoringControlPlane(lambda: object(), config).coordinate_dorax(request)

    assert evidence.denial_reason == "invalid_containment_evidence"
    assert calls == []


def test_control_plane_rejects_wrong_dorax_request_type_without_downstream_capability(tmp_path, monkeypatch):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    monkeypatch.setattr(plane, "IncidentLeaseCoordinator", lambda _factory: pytest.fail("downstream must not run"))

    evidence = plane.MonitoringControlPlane(lambda: object(), config).coordinate_dorax(object())

    assert evidence.denial_reason == "invalid_escalation_request"
    assert evidence.would_execute is False
