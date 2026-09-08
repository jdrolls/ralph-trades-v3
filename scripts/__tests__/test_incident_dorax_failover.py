from __future__ import annotations

import ast
import json
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from incident_containment_watchdog import (  # noqa: E402
    DECISION_NAMESPACE_QUALIFIER,
    WouldContainDecision,
)
from incident_dorax_failover import (  # noqa: E402
    DORAX_OWNER_ID,
    ESCALATION_EVENT_VERSION,
    DoraXEscalationRequest,
    coordinate_dorax_failover,
    derive_escalation_idempotency_key,
)
from incident_lease import ClaimDisposition, ClaimResult, Lease  # noqa: E402
from incident_remediation import RemediationRequest, dispatch_remediation  # noqa: E402

MODULE = SCRIPTS / "incident_dorax_failover.py"
NOW = datetime(2026, 8, 14, tzinfo=timezone.utc)
EXPIRY = datetime(2026, 8, 15, tzinfo=timezone.utc)
RESPONDER_PUBKEY = "a" * 64
DORAX_PUBKEY = "b" * 64
ALERT_THREAD_EVENT_ID = "c" * 64


def proposal_for_event():
    incident_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "dorax-failover-incident"))
    result = dispatch_remediation(RemediationRequest(
        incident_id,
        "stale_tick_detected",
        "stale_tick_recovery",
        {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"},
    ))
    assert result.proposal is not None
    return incident_id, result.proposal


def valid_event(proposal_incident_id, proposal, **changes):
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "dorax-failover-event"))
    event = {
        "event_version": ESCALATION_EVENT_VERSION,
        "event_id": event_id,
        "incident_id": proposal_incident_id,
        "alert_thread_event_id": ALERT_THREAD_EVENT_ID,
        "author_pubkey": RESPONDER_PUBKEY,
        "target_pubkey": DORAX_PUBKEY,
        "proposal_idempotency_key": proposal.idempotency_key,
        "escalation_idempotency_key": derive_escalation_idempotency_key(
            event_id,
            proposal_incident_id,
            ALERT_THREAD_EVENT_ID,
            proposal.idempotency_key,
            RESPONDER_PUBKEY,
            DORAX_PUBKEY,
        ),
    }
    event.update(changes)
    return event


def canonical_containment_decision(proposal, **changes):
    incident_id = changes.pop("incident_id", proposal.idempotency_key.split(":", 1)[0])
    remediation_class = changes.pop("remediation_class", proposal.remediation_class.value)
    affected_scope = changes.pop("affected_scope", proposal.affected_scope.as_affected_scope())
    proposal_key = changes.pop("proposal_idempotency_key", proposal.idempotency_key)
    scoped_step = changes.pop("scoped_containment_step", proposal.steps[0])
    decision_id = changes.pop("decision_id", uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"{DECISION_NAMESPACE_QUALIFIER}:{incident_id}:{remediation_class}:{proposal_key}",
    ))
    assert changes == {}
    return WouldContainDecision(
        uuid.UUID(incident_id),
        remediation_class,
        affected_scope,
        proposal_key,
        scoped_step,
        NOW,
        1.0,
        decision_id,
    )


def valid_request(**changes):
    incident_id, proposal = proposal_for_event()
    event = changes.pop("event", valid_event(incident_id, proposal))
    containment_evidence = changes.pop(
        "containment_evidence", canonical_containment_decision(proposal),
    )
    return DoraXEscalationRequest(
        event,
        changes.pop("proposal", proposal),
        changes.pop("trusted_responder_pubkey", RESPONDER_PUBKEY),
        changes.pop("trusted_dorax_pubkey", DORAX_PUBKEY),
        changes.pop("ttl_seconds", 30),
        changes.pop("expected_alert_thread_event_id", ALERT_THREAD_EVENT_ID),
        changes.pop("completed_step_idempotency_keys", ()),
        containment_evidence,
    )


class RecordingLeaseCapability:
    def __init__(self, disposition=ClaimDisposition.ACQUIRED, *, malformed=False):
        self.disposition = disposition
        self.malformed = malformed
        self.calls = []
        self.lease_id = uuid.uuid5(uuid.NAMESPACE_URL, "dorax-lease")

    def acquire(self, incident_id, owner_id, ttl_seconds):
        self.calls.append((incident_id, owner_id, ttl_seconds))
        if self.malformed:
            return object()
        if self.disposition is ClaimDisposition.BUSY:
            return ClaimResult(ClaimDisposition.BUSY)
        return ClaimResult(self.disposition, Lease(
            self.lease_id, uuid.UUID(incident_id), owner_id, EXPIRY,
        ))


def coordinate(capability, request):
    return coordinate_dorax_failover(capability, request, clock=lambda: NOW)


def test_valid_acquired_takeover_uses_fixed_dorax_owner_and_remains_monitoring_only():
    lease = RecordingLeaseCapability(ClaimDisposition.ACQUIRED)
    evidence = coordinate(lease, valid_request())

    assert lease.calls == [(evidence.incident_id, DORAX_OWNER_ID, 30)]
    assert evidence.activation_mode == "monitoring_only"
    assert evidence.owner_id == DORAX_OWNER_ID
    assert evidence.authentication_succeeded is True
    assert evidence.mention_succeeded is True
    assert evidence.lease_disposition == "acquired"
    assert evidence.lease_id == str(lease.lease_id)
    assert evidence.lease_expires_at == "2026-08-15T00:00:00+00:00"
    assert evidence.denial_reason is None
    assert evidence.would_execute is False
    assert evidence.responder_cycle is not None
    assert evidence.responder_cycle.would_execute is False
    assert all(step.would_execute is False for step in evidence.responder_cycle.steps)


def test_valid_same_owner_renewal_records_renewed_evidence():
    lease = RecordingLeaseCapability(ClaimDisposition.RENEWED)
    evidence = coordinate(lease, valid_request())

    assert lease.calls[0][1] == DORAX_OWNER_ID
    assert evidence.lease_disposition == "renewed"
    assert evidence.lease_id == str(lease.lease_id)
    assert evidence.denial_reason is None


def test_unexpired_ralph_responder_lease_remains_busy_without_authority_steps():
    lease = RecordingLeaseCapability(ClaimDisposition.BUSY)
    evidence = coordinate(lease, valid_request())

    assert lease.calls[0][1] == DORAX_OWNER_ID
    assert evidence.lease_disposition == "busy"
    assert evidence.lease_id is None
    assert evidence.denial_reason == "lease_not_acquired"
    assert evidence.responder_cycle is not None
    assert evidence.responder_cycle.steps == ()
    assert evidence.would_execute is False


def test_malformed_claim_evidence_and_lease_exception_fail_closed():
    malformed = RecordingLeaseCapability(malformed=True)
    malformed_evidence = coordinate(malformed, valid_request())

    class FailingLeaseCapability:
        calls = 0

        def acquire(self, _incident_id, _owner_id, _ttl_seconds):
            self.calls += 1
            raise RuntimeError("unavailable")

    failing = FailingLeaseCapability()
    failed_evidence = coordinate(failing, valid_request())

    assert malformed_evidence.denial_reason == "invalid_lease_result"
    assert malformed_evidence.lease_id is None
    assert failed_evidence.denial_reason == "lease_capability_failure"
    assert failing.calls == 1
    assert all(item.would_execute is False for item in (malformed_evidence, failed_evidence))


@pytest.mark.parametrize("event_change, reason, auth, mention", [
    ({"author_pubkey": "d" * 64}, "unauthenticated_author", False, True),
    ({"target_pubkey": "e" * 64}, "invalid_dorax_mention", True, False),
])
def test_wrong_authenticated_identity_or_mention_is_denied_before_lease(event_change, reason, auth, mention):
    incident_id, proposal = proposal_for_event()
    lease = RecordingLeaseCapability()
    evidence = coordinate(lease, valid_request(event=valid_event(incident_id, proposal, **event_change)))

    assert evidence.denial_reason == reason
    assert evidence.authentication_succeeded is auth
    assert evidence.mention_succeeded is mention
    assert lease.calls == []


@pytest.mark.parametrize("mutate", [
    lambda event: event.pop("target_pubkey"),
    lambda event: event.update(target_pubkey=""),
    lambda event: event.update(target_pubkey="not ascii \u2603"),
    lambda event: event.update(target_pubkey="x" * 129),
])
def test_missing_or_malformed_explicit_mention_is_denied_before_lease(mutate):
    incident_id, proposal = proposal_for_event()
    event = valid_event(incident_id, proposal)
    mutate(event)
    lease = RecordingLeaseCapability()

    evidence = coordinate(lease, valid_request(event=event))

    assert evidence.denial_reason == "invalid_escalation_event"
    assert lease.calls == []


@pytest.mark.parametrize("event_field", ["author_pubkey", "target_pubkey"])
@pytest.mark.parametrize("bad_pubkey", [
    "A" * 64,
    "a" * 63,
    "g" * 64,
    "é" * 64,
])
def test_noncanonical_buzz_event_pubkeys_are_denied_before_lease(event_field, bad_pubkey):
    incident_id, proposal = proposal_for_event()
    lease = RecordingLeaseCapability()
    evidence = coordinate(
        lease,
        valid_request(event=valid_event(incident_id, proposal, **{event_field: bad_pubkey})),
    )

    assert evidence.denial_reason == "invalid_escalation_event"
    assert lease.calls == []


@pytest.mark.parametrize("trusted_field", [
    "trusted_responder_pubkey",
    "trusted_dorax_pubkey",
])
@pytest.mark.parametrize("bad_pubkey", [
    "A" * 64,
    "a" * 63,
    "g" * 64,
    "é" * 64,
])
def test_noncanonical_trusted_buzz_pubkeys_are_denied_before_lease(trusted_field, bad_pubkey):
    lease = RecordingLeaseCapability()
    evidence = coordinate(lease, valid_request(**{trusted_field: bad_pubkey}))

    assert evidence.denial_reason == "invalid_trusted_identity"
    assert lease.calls == []


def test_equal_or_malformed_trusted_identities_are_fail_closed_before_lease():
    lease = RecordingLeaseCapability()
    equal = coordinate(lease, valid_request(trusted_dorax_pubkey=RESPONDER_PUBKEY))
    malformed = coordinate(lease, valid_request(trusted_dorax_pubkey="bad pubkey"))

    assert equal.denial_reason == "equal_trusted_identities"
    assert malformed.denial_reason == "invalid_trusted_identity"
    assert lease.calls == []


@pytest.mark.parametrize("identifier, attacker_key", [
    ("proposal_idempotency_key", ""),
    ("proposal_idempotency_key", "x" * 257),
    ("proposal_idempotency_key", "non-ascii-\u2603"),
    ("proposal_idempotency_key", "unsafe/key"),
    ("escalation_idempotency_key", ""),
    ("escalation_idempotency_key", "x" * 257),
    ("escalation_idempotency_key", "non-ascii-\u2603"),
    ("escalation_idempotency_key", "unsafe/key"),
])
def test_invalid_idempotency_identifiers_are_not_echoed_or_leased(identifier, attacker_key):
    incident_id, proposal = proposal_for_event()
    lease = RecordingLeaseCapability()
    event = valid_event(incident_id, proposal, **{identifier: attacker_key})

    evidence = coordinate(lease, valid_request(event=event))

    assert evidence.denial_reason == "invalid_escalation_event"
    assert evidence.proposal_idempotency_key is None
    assert evidence.escalation_idempotency_key is None
    if attacker_key:
        assert attacker_key not in json.dumps(evidence.as_dict())
    assert lease.calls == []


@pytest.mark.parametrize("mutate", [
    lambda event: event.update(event_version="dorax-escalation-v2"),
    lambda event: event.update(extra="no prose"),
    lambda event: event.pop("alert_thread_event_id"),
    lambda event: event.update(alert_thread_event_id="A" * 64),
    lambda event: event.pop("event_id"),
    lambda event: event.update(event_id="not-a-uuid"),
    lambda event: event.update(incident_id=str(uuid.uuid4()).upper()),
])
def test_closed_event_shape_and_canonical_uuid_requirements_fail_before_lease(mutate):
    incident_id, proposal = proposal_for_event()
    event = valid_event(incident_id, proposal)
    mutate(event)
    lease = RecordingLeaseCapability()

    evidence = coordinate(lease, valid_request(event=event))

    assert evidence.denial_reason == "invalid_escalation_event"
    assert lease.calls == []


@pytest.mark.parametrize("expected_thread", [
    None,
    "A" * 64,
    "d" * 64,
])
def test_expected_alert_thread_identity_is_validated_and_bound_before_lease(expected_thread):
    lease = RecordingLeaseCapability()
    evidence = coordinate(
        lease,
        valid_request(expected_alert_thread_event_id=expected_thread),
    )

    expected_reason = (
        "invalid_expected_alert_thread_event_id"
        if expected_thread is None or expected_thread == "A" * 64
        else "alert_thread_event_id_mismatch"
    )
    assert evidence.denial_reason == expected_reason
    assert evidence.alert_thread_event_id == ALERT_THREAD_EVENT_ID
    assert lease.calls == []


def test_alert_thread_identity_changes_escalation_idempotency_key():
    incident_id, proposal = proposal_for_event()
    event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "dorax-failover-event"))

    first = derive_escalation_idempotency_key(
        event_id, incident_id, ALERT_THREAD_EVENT_ID, proposal.idempotency_key,
        RESPONDER_PUBKEY, DORAX_PUBKEY,
    )
    second = derive_escalation_idempotency_key(
        event_id, incident_id, "d" * 64, proposal.idempotency_key,
        RESPONDER_PUBKEY, DORAX_PUBKEY,
    )

    assert first != second


@pytest.mark.parametrize("event_change, reason", [
    ({"incident_id": str(uuid.uuid4())}, "incident_id_mismatch"),
    ({"proposal_idempotency_key": "foreign-key"}, "proposal_idempotency_key_mismatch"),
    ({"escalation_idempotency_key": "forged"}, "escalation_idempotency_key_mismatch"),
])
def test_event_incident_proposal_and_idempotency_key_mismatches_fail_before_lease(event_change, reason):
    incident_id, proposal = proposal_for_event()
    lease = RecordingLeaseCapability()
    evidence = coordinate(lease, valid_request(event=valid_event(incident_id, proposal, **event_change)))

    assert evidence.denial_reason == reason
    assert lease.calls == []


def test_subclassed_escalation_request_is_denied_before_containment_or_lease():
    class NonCanonicalRequest(DoraXEscalationRequest):
        pass

    incident_id, proposal = proposal_for_event()
    request = NonCanonicalRequest(
        valid_event(incident_id, proposal), proposal, RESPONDER_PUBKEY, DORAX_PUBKEY,
        30, ALERT_THREAD_EVENT_ID, (), canonical_containment_decision(proposal),
    )
    lease = RecordingLeaseCapability()

    evidence = coordinate(lease, request)

    assert evidence.denial_reason == "invalid_escalation_request"
    assert lease.calls == []


def test_omitted_or_malformed_containment_evidence_is_denied_without_leaking_or_leasing():
    incident_id, proposal = proposal_for_event()
    missing_request = DoraXEscalationRequest(
        valid_event(incident_id, proposal), proposal, RESPONDER_PUBKEY, DORAX_PUBKEY,
        30, ALERT_THREAD_EVENT_ID,
    )
    attacker_text = "untrusted containment evidence \u2603"
    malformed_request = valid_request(containment_evidence={"attacker_text": attacker_text})

    for request, reason in (
        (missing_request, "missing_containment_evidence"),
        (malformed_request, "invalid_containment_evidence"),
    ):
        lease = RecordingLeaseCapability()
        evidence = coordinate(lease, request)

        assert evidence.denial_reason == reason
        assert attacker_text not in json.dumps(evidence.as_dict())
        assert lease.calls == []


@pytest.mark.parametrize(
    ("decision_change", "reason"),
    [
        ({"incident_id": str(uuid.uuid4())}, "containment_incident_id_mismatch"),
        ({"remediation_class": "copier_repair"}, "containment_remediation_class_mismatch"),
        (
            {"affected_scope": {"kind": "contract", "contract": "MNQ 09-26", "feed": "secondary"}},
            "containment_affected_scope_mismatch",
        ),
        ({"proposal_idempotency_key": "foreign-proposal-key"}, "containment_proposal_idempotency_key_mismatch"),
    ],
)
def test_containment_evidence_must_bind_to_the_exact_proposal_before_lease(decision_change, reason):
    _incident_id, proposal = proposal_for_event()
    lease = RecordingLeaseCapability()
    evidence = coordinate(
        lease,
        valid_request(
            proposal=proposal,
            containment_evidence=canonical_containment_decision(proposal, **decision_change),
        ),
    )

    assert evidence.denial_reason == reason
    assert lease.calls == []


def test_containment_evidence_requires_the_exact_scoped_step_and_canonical_decision_id():
    _incident_id, proposal = proposal_for_event()
    foreign_step = replace(proposal.steps[0], idempotency_key="foreign-scoped-step")
    malformed_id = uuid.uuid4()
    cases = (
        (
            canonical_containment_decision(proposal, scoped_containment_step=foreign_step),
            "containment_scoped_step_idempotency_key_mismatch",
        ),
        (
            canonical_containment_decision(proposal, decision_id=malformed_id),
            "containment_decision_id_mismatch",
        ),
    )

    for containment_evidence, reason in cases:
        lease = RecordingLeaseCapability()
        evidence = coordinate(
            lease,
            valid_request(proposal=proposal, containment_evidence=containment_evidence),
        )

        assert evidence.denial_reason == reason
        assert lease.calls == []


def test_canonical_containment_evidence_without_a_scoped_step_is_denied_before_lease():
    incident_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "dorax-failover-no-scoped-step"))
    result = dispatch_remediation(RemediationRequest(
        incident_id,
        "ninjatrader_unhealthy",
        "ninjatrader_recovery",
        {"kind": "ninjatrader", "host": "nt-01"},
    ))
    assert result.proposal is not None
    proposal = result.proposal
    lease = RecordingLeaseCapability()
    request = DoraXEscalationRequest(
        valid_event(incident_id, proposal), proposal, RESPONDER_PUBKEY, DORAX_PUBKEY,
        30, ALERT_THREAD_EVENT_ID, (),
        canonical_containment_decision(proposal, scoped_containment_step=None),
    )

    evidence = coordinate(lease, request)

    assert evidence.denial_reason == "containment_scoped_step_missing"
    assert lease.calls == []


@pytest.mark.parametrize("ttl", [0, 3601, True, "30"])
def test_invalid_ttl_never_invokes_lease_capability(ttl):
    lease = RecordingLeaseCapability()
    evidence = coordinate(lease, valid_request(ttl_seconds=ttl))

    assert evidence.denial_reason == "invalid_lease_request"
    assert lease.calls == []


@pytest.mark.parametrize("history", [
    None,
    "not-a-sequence",
    ("foreign-step-key",),
])
def test_malformed_or_unknown_completion_history_is_denied_before_lease(history):
    lease = RecordingLeaseCapability()
    evidence = coordinate(lease, valid_request(completed_step_idempotency_keys=history))

    assert evidence.denial_reason == "invalid_completion_history"
    assert lease.calls == []


def test_duplicate_or_oversized_completion_history_is_denied_before_lease():
    _incident_id, proposal = proposal_for_event()
    key = proposal.steps[0].idempotency_key
    oversized = tuple(step.idempotency_key for step in proposal.steps) + (key,)

    for history in ((key, key), oversized):
        lease = RecordingLeaseCapability()
        evidence = coordinate(
            lease,
            valid_request(
                proposal=proposal,
                completed_step_idempotency_keys=history,
            ),
        )

        assert evidence.denial_reason == "invalid_completion_history"
        assert lease.calls == []


def test_persisted_completed_step_history_reuses_authority_duplicate_denial():
    _incident_id, proposal = proposal_for_event()
    lease = RecordingLeaseCapability()
    evidence = coordinate(
        lease,
        valid_request(
            proposal=proposal,
            completed_step_idempotency_keys=[proposal.steps[0].idempotency_key],
        ),
    )

    assert lease.calls[0][1] == DORAX_OWNER_ID
    assert evidence.responder_cycle is not None
    completed_step, uncompleted_step = evidence.responder_cycle.steps[:2]
    assert completed_step.denial_reason == "duplicate_destructive_action"
    assert completed_step.would_authorize is False
    assert completed_step.would_execute is False
    assert uncompleted_step.denial_reason == "operation_step_mismatch"
    assert uncompleted_step.would_authorize is False
    assert uncompleted_step.would_execute is False


def test_duplicate_event_has_stable_identity_and_same_lease_can_renew():
    class AcquiringThenRenewingLease(RecordingLeaseCapability):
        def acquire(self, incident_id, owner_id, ttl_seconds):
            self.calls.append((incident_id, owner_id, ttl_seconds))
            disposition = ClaimDisposition.ACQUIRED if len(self.calls) == 1 else ClaimDisposition.RENEWED
            return ClaimResult(disposition, Lease(
                self.lease_id, uuid.UUID(incident_id), owner_id, EXPIRY,
            ))

    lease = AcquiringThenRenewingLease()
    request = valid_request()
    first = coordinate(lease, request)
    second = coordinate(lease, request)

    assert first.event_id == second.event_id
    assert first.escalation_idempotency_key == second.escalation_idempotency_key
    assert first.proposal_idempotency_key == second.proposal_idempotency_key
    assert first.lease_id == second.lease_id == str(lease.lease_id)
    assert (first.lease_disposition, second.lease_disposition) == ("acquired", "renewed")
    assert all(item.would_execute is False for item in (first, second))


def test_evidence_is_immutable_bounded_and_json_serializable_without_event_prose():
    evidence = coordinate(RecordingLeaseCapability(), valid_request())
    rendered = evidence.as_dict()

    assert json.loads(json.dumps(rendered)) == rendered
    assert "author_pubkey" not in rendered
    assert "target_pubkey" not in rendered
    assert set(rendered) == {
        "activation_mode", "owner_id", "event_id", "incident_id",
        "alert_thread_event_id", "proposal_idempotency_key", "escalation_idempotency_key",
        "authentication_succeeded", "mention_succeeded", "lease_disposition",
        "lease_id", "lease_expires_at", "would_execute", "denial_reason",
        "responder_cycle",
    }
    with pytest.raises(Exception):
        evidence.would_execute = True  # type: ignore[misc]


def test_module_has_no_operational_or_connection_capability():
    tree = ast.parse(MODULE.read_text())
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add((node.module or "").split(".")[0])
    assert imports <= {
        "__future__", "dataclasses", "datetime", "hashlib", "typing", "uuid",
        "incident_containment_watchdog", "incident_remediation", "incident_responder",
    }
    forbidden = {
        "asyncpg", "broker", "buzz", "copier", "github", "http", "os", "paramiko",
        "pathlib", "psycopg2", "requests", "socket", "sqlalchemy", "ssh", "subprocess",
        "urllib", "windows",
    }
    assert not imports & forbidden
    assert "IncidentLeaseCoordinator" not in MODULE.read_text()
    assert not any(
        isinstance(node, ast.ClassDef) and node.name.endswith(("Client", "Adapter", "Service"))
        for node in ast.walk(tree)
    )
