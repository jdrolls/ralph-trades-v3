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
from incident_containment_watchdog import DECISION_NAMESPACE_QUALIFIER, WouldContainDecision  # noqa: E402
from incident_dorax_failover import (  # noqa: E402
    DoraXContainmentEvidence,
    DoraXEscalationRequest,
    derive_escalation_idempotency_key,
)
from incident_lease import ClaimDisposition, ClaimResult, Lease  # noqa: E402
from incident_remediation import RemediationRequest, dispatch_remediation  # noqa: E402

RESPONDER = "a" * 64
# Retired (#2121) Buzz-era identities still present in live host config files.
ALERT_AUTHOR = "b" * 64
DORAX = "c" * 64
OWNER = "d" * 64


def write_private(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def config_file(tmp_path: Path, *, switch: Path | None = None, legacy: bool = False) -> Path:
    """Write the current 3-key config, or the pre-#2121 live 5-key shape."""
    switch = switch or tmp_path / "kill"
    path = tmp_path / "control.env"
    lines = [f"RALPH_RESPONDER_PUBKEY={RESPONDER}"]
    if legacy:
        lines.append(f"RALPH_ALERT_AUTHOR_PUBKEY={ALERT_AUTHOR}")
    lines.append(f"RALPH_DORAX_PUBKEY={DORAX}")
    if legacy:
        lines.append(f"RALPH_OWNER_PUBKEY={OWNER}")
    lines += [f"RALPH_RESPONDER_HOST_KILL_SWITCH={switch}", ""]
    write_private(path, "\n".join(lines))
    return path


def _load(path: Path) -> plane.ControlPlaneConfig:
    return plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(path)})


def test_control_config_requires_mode_0600_exact_distinct_host_local_identities(tmp_path):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    path = config_file(tmp_path, switch=switch)

    loaded = _load(path)
    assert loaded == plane.ControlPlaneConfig(RESPONDER, DORAX, str(switch))

    path.chmod(0o644)
    with pytest.raises(plane.ControlPlaneConfigurationError, match="owner-only"):
        _load(path)


def test_control_config_still_loads_the_pre_2121_live_five_key_file(tmp_path):
    # Deploy compatibility: the live ralph-discovery file still carries the
    # retired Buzz alert-author and owner keys; the first tick after a pull
    # must accept and ignore them.
    switch = tmp_path / "kill"
    write_private(switch, "pause\n")
    path = config_file(tmp_path, switch=switch, legacy=True)
    assert "RALPH_OWNER_PUBKEY=" in path.read_text()
    assert "RALPH_ALERT_AUTHOR_PUBKEY=" in path.read_text()

    assert _load(path) == plane.ControlPlaneConfig(RESPONDER, DORAX, str(switch))


def test_control_config_rejects_unknown_keys_and_duplicate_retired_keys(tmp_path):
    path = config_file(tmp_path, legacy=True)
    write_private(path, path.read_text() + "RALPH_SOMETHING_ELSE=1\n")
    with pytest.raises(plane.ControlPlaneConfigurationError, match="over-permissive"):
        _load(path)

    path = config_file(tmp_path, legacy=True)
    write_private(path, path.read_text() + f"RALPH_OWNER_PUBKEY={OWNER}\n")
    with pytest.raises(plane.ControlPlaneConfigurationError, match="over-permissive"):
        _load(path)


@pytest.mark.parametrize("missing", ("RALPH_RESPONDER_PUBKEY", "RALPH_DORAX_PUBKEY", "RALPH_RESPONDER_HOST_KILL_SWITCH"))
@pytest.mark.parametrize("legacy", (False, True))
def test_control_config_still_requires_every_remaining_key(tmp_path, missing, legacy):
    path = config_file(tmp_path, legacy=legacy)
    write_private(path, "".join(
        line + "\n" for line in path.read_text().splitlines() if line and not line.startswith(f"{missing}=")
    ))
    with pytest.raises(plane.ControlPlaneConfigurationError, match="incomplete"):
        _load(path)


def test_control_config_rejects_conflated_responder_and_dorax_identity(tmp_path):
    path = config_file(tmp_path)
    write_private(path, path.read_text().replace(f"RALPH_DORAX_PUBKEY={DORAX}", f"RALPH_DORAX_PUBKEY={RESPONDER}"))

    with pytest.raises(plane.ControlPlaneConfigurationError, match="distinct"):
        _load(path)


def test_control_plane_has_no_buzz_or_owner_pause_surface():
    assert not hasattr(plane, "owner_pause_state")
    assert not hasattr(plane, "read_owner_pause_state")
    source = Path(plane.__file__).read_text()
    assert "incident_buzz" not in source
    assert set(plane.PauseState(False, "host_resumed").as_dict()) == {
        "host_paused", "host_state", "model_remediation_paused", "would_execute",
    }


@pytest.mark.parametrize(("contents", "paused", "state"), (
    ("pause\n", True, "host_paused"),
    ("resume\n", False, "host_resumed"),
    ("resume", False, "host_resumed"),
    ("Resume\n", True, "host_kill_switch_invalid"),
    ("unexpected\n", True, "host_kill_switch_invalid"),
    (" resume ", True, "host_kill_switch_invalid"),
    ("\tresume\t", True, "host_kill_switch_invalid"),
    ("\n\nresume\n\n", True, "host_kill_switch_invalid"),
    ("resume\r\n", True, "host_kill_switch_invalid"),
    ("resume\n\n", True, "host_kill_switch_invalid"),
    (None, True, "host_kill_switch_unavailable"),
    ("x" * 65, True, "host_kill_switch_unavailable"),
))
def test_host_kill_switch_is_the_sole_fail_closed_pause_source(tmp_path, monkeypatch, contents, paused, state):
    switch = tmp_path / "kill"
    if contents is not None:
        write_private(switch, contents)
    config = _load(config_file(tmp_path, switch=switch, legacy=True))
    monkeypatch.setattr(plane, "run_containment", lambda _factory, _limit: [])

    evidence = plane.MonitoringControlPlane(lambda: object(), config).run(
        run_responder=lambda *_a: [], limit=1, ttl_seconds=30, provider_available=None,
    )
    payload = json.loads(plane.render_evidence(evidence))

    assert payload["pause"] == {
        "host_paused": paused, "host_state": state,
        "model_remediation_paused": paused, "would_execute": False,
    }
    assert "buzz" not in payload


def test_host_kill_switch_with_group_or_world_access_stays_paused(tmp_path):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    switch.chmod(0o640)
    assert plane._host_pause(str(switch)) == (True, "host_kill_switch_unavailable")


def test_runtime_keeps_containment_and_evidence_live_during_provider_outage_and_pause(tmp_path, monkeypatch):
    switch = tmp_path / "kill"
    write_private(switch, "pause\n")
    config = _load(config_file(tmp_path, switch=switch))
    calls: list[str] = []
    monkeypatch.setattr(plane, "run_containment", lambda _factory, limit: calls.append(f"contain:{limit}") or [])

    def responder(_factory, limit, ttl):
        calls.append(f"responder:{limit}:{ttl}")
        return []

    evidence = plane.MonitoringControlPlane(lambda: object(), config).run(
        run_responder=responder, limit=1, ttl_seconds=30, provider_available=False,
    )
    payload = json.loads(plane.render_evidence(evidence))
    assert calls == ["contain:1", "responder:1:30"]
    assert payload["provider_state"] == "provider_unavailable"
    assert payload["containment"]["projection"] == "deterministic_monitoring_only"
    assert payload["containment"]["would_execute"] is False
    assert payload["pause"]["model_remediation_paused"] is True
    assert payload["pause"]["host_paused"] is True
    assert payload["would_execute"] is False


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
    config = _load(config_file(tmp_path, switch=switch))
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
    evidence = plane.MonitoringControlPlane(lambda: object(), config).coordinate_dorax(
        _dorax_request(), clock=lambda: datetime(2026, 8, 14, tzinfo=timezone.utc),
    )

    assert calls == [(evidence.incident_id, "dorax", 30)]
    assert evidence.authentication_succeeded is True and evidence.mention_succeeded is True
    assert evidence.lease_expires_at == "2026-08-15T00:00:00+00:00"
    assert evidence.responder_cycle is not None
    assert evidence.responder_cycle.steps[0].denial_reason == "duplicate_destructive_action"
    assert all(step.would_execute is False for step in evidence.responder_cycle.steps)


@pytest.mark.parametrize("event_change, bad_containment", [
    ({"author_pubkey": ALERT_AUTHOR}, False),
    ({"target_pubkey": OWNER}, False),
    ({"alert_thread_event_id": "f" * 64}, False),
    ({}, True),
])
def test_control_plane_rejects_dorax_binding_failures_before_lease(tmp_path, monkeypatch, event_change, bad_containment):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = _load(config_file(tmp_path, switch=switch))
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
    config = _load(config_file(tmp_path, switch=switch))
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
    config = _load(config_file(tmp_path, switch=switch))
    monkeypatch.setattr(plane, "IncidentLeaseCoordinator", lambda _factory: pytest.fail("downstream must not run"))

    evidence = plane.MonitoringControlPlane(lambda: object(), config).coordinate_dorax(object())

    assert evidence.denial_reason == "invalid_escalation_request"
    assert evidence.would_execute is False
