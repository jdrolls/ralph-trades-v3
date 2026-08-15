#!/usr/bin/env python3
"""Pure, monitoring-only DoraX escalation and lease-takeover contract."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any, Callable
import uuid

from incident_containment_watchdog import (
    DECISION_NAMESPACE_QUALIFIER,
    WouldContainDecision,
)
from incident_remediation import OrderedStep, StepKind
from incident_responder import (
    ACTIVATION_MODE,
    LeaseCapability,
    MonitoringOnlyResponderCoordinator,
    ResponderCycleEvidence,
    ResponderCycleRequest,
    _proposal_identity,
)

DORAX_OWNER_ID = "dorax"
ESCALATION_EVENT_VERSION = "dorax-escalation-v1"
BUZZ_IDENTITY_LENGTH = 64
MAX_IDEMPOTENCY_KEY_LENGTH = 256
_EVENT_FIELDS = frozenset({
    "event_version",
    "event_id",
    "incident_id",
    "alert_thread_event_id",
    "author_pubkey",
    "target_pubkey",
    "proposal_idempotency_key",
    "escalation_idempotency_key",
})
_HEX_CHARACTERS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class DoraXContainmentEvidence:
    """Detached watchdog evidence required before a DoraX lease attempt."""

    incident_id: str
    remediation_class: str
    affected_scope: tuple[tuple[str, str], ...]
    proposal_idempotency_key: str
    scoped_containment_step_idempotency_key: str | None
    decision_id: str

    @classmethod
    def from_would_contain_decision(
        cls, decision: Any,
    ) -> DoraXContainmentEvidence | None:
        """Detach only an exact canonical watchdog decision shape."""
        if type(decision) is not WouldContainDecision:
            return None
        if type(decision.incident_id) is not uuid.UUID or type(decision.decision_id) is not uuid.UUID:
            return None
        if type(decision.remediation_class) is not str or not decision.remediation_class:
            return None
        if type(decision.proposal_idempotency_key) is not str or not decision.proposal_idempotency_key:
            return None
        scope = decision.affected_scope
        if type(scope) is not dict or not all(
            type(key) is str and type(value) is str for key, value in scope.items()
        ):
            return None
        step = decision.scoped_containment_step
        if step is None:
            step_key = None
        elif (
            type(step) is OrderedStep
            and step.kind is StepKind.SCOPED_CONTAINMENT
            and type(step.idempotency_key) is str
            and step.idempotency_key
        ):
            step_key = step.idempotency_key
        else:
            return None
        return cls(
            str(decision.incident_id),
            decision.remediation_class,
            tuple(sorted(scope.items())),
            decision.proposal_idempotency_key,
            step_key,
            str(decision.decision_id),
        )


_MALFORMED_CONTAINMENT_EVIDENCE = object()


@dataclass(frozen=True)
class DoraXEscalationRequest:
    """Detached inputs for one exact, caller-authenticated escalation event."""

    event: Any
    proposal: Any
    trusted_responder_pubkey: Any
    trusted_dorax_pubkey: Any
    ttl_seconds: Any
    expected_alert_thread_event_id: Any
    completed_step_idempotency_keys: Any = ()
    containment_evidence: Any = None

    def __post_init__(self) -> None:
        """Detach completion history and canonical watchdog containment evidence."""
        history = self.completed_step_idempotency_keys
        object.__setattr__(
            self,
            "completed_step_idempotency_keys",
            tuple(history) if type(history) in (tuple, list) else None,
        )
        evidence = self.containment_evidence
        if evidence is None:
            detached_evidence = None
        else:
            detached_evidence = DoraXContainmentEvidence.from_would_contain_decision(evidence)
            if detached_evidence is None:
                detached_evidence = _MALFORMED_CONTAINMENT_EVIDENCE
        object.__setattr__(self, "containment_evidence", detached_evidence)

    def bind_trusted_identities(
        self, trusted_responder_pubkey: Any, trusted_dorax_pubkey: Any,
    ) -> DoraXEscalationRequest:
        """Bind configured identities without re-admitting detached containment input.

        The source request has already converted raw watchdog evidence to either
        a canonical ``DoraXContainmentEvidence`` shape or the private malformed
        sentinel. Reconstructing it through ``__post_init__`` would reject the
        canonical detached value. This narrow rebinding path carries only that
        internally derived result; callers still cannot supply detached evidence
        through the public constructor.
        """
        bound = DoraXEscalationRequest(
            self.event,
            self.proposal,
            trusted_responder_pubkey,
            trusted_dorax_pubkey,
            self.ttl_seconds,
            self.expected_alert_thread_event_id,
            self.completed_step_idempotency_keys,
        )
        object.__setattr__(bound, "containment_evidence", self.containment_evidence)
        return bound


@dataclass(frozen=True)
class DoraXFailoverEvidence:
    """Bounded JSON-compatible record of a non-executing takeover decision."""

    activation_mode: str
    owner_id: str
    event_id: str | None
    incident_id: str | None
    alert_thread_event_id: str | None
    proposal_idempotency_key: str | None
    escalation_idempotency_key: str | None
    authentication_succeeded: bool
    mention_succeeded: bool
    lease_disposition: str | None
    lease_id: str | None
    lease_expires_at: str | None
    would_execute: bool
    denial_reason: str | None
    responder_cycle: ResponderCycleEvidence | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "activation_mode": self.activation_mode,
            "owner_id": self.owner_id,
            "event_id": self.event_id,
            "incident_id": self.incident_id,
            "alert_thread_event_id": self.alert_thread_event_id,
            "proposal_idempotency_key": self.proposal_idempotency_key,
            "escalation_idempotency_key": self.escalation_idempotency_key,
            "authentication_succeeded": self.authentication_succeeded,
            "mention_succeeded": self.mention_succeeded,
            "lease_disposition": self.lease_disposition,
            "lease_id": self.lease_id,
            "lease_expires_at": self.lease_expires_at,
            "would_execute": self.would_execute,
            "denial_reason": self.denial_reason,
            "responder_cycle": (
                self.responder_cycle.as_dict() if self.responder_cycle is not None else None
            ),
        }


def _canonical_uuid(value: Any) -> str | None:
    if type(value) is not str:
        return None
    try:
        return value if str(uuid.UUID(value)) == value else None
    except (AttributeError, TypeError, ValueError):
        return None


def _valid_buzz_identity(value: Any) -> bool:
    """Accept exactly the canonical lowercase hexadecimal Buzz identity shape."""
    return (
        type(value) is str
        and len(value) == BUZZ_IDENTITY_LENGTH
        and all(character in _HEX_CHARACTERS for character in value)
    )


def _valid_idempotency_key(value: Any) -> bool:
    """Accept only bounded ASCII identifiers safe for evidence and hashing."""
    return (
        type(value) is str
        and 1 <= len(value) <= MAX_IDEMPOTENCY_KEY_LENGTH
        and value.isascii()
        and all(character.isalnum() or character in "._:-" for character in value)
    )


def derive_escalation_idempotency_key(
    event_id: str,
    incident_id: str,
    alert_thread_event_id: str,
    proposal_idempotency_key: str,
    author_pubkey: str,
    target_pubkey: str,
) -> str:
    """Return the stable key for validated, canonical escalation fields."""
    if _canonical_uuid(event_id) is None:
        raise ValueError("invalid_event_id")
    if _canonical_uuid(incident_id) is None:
        raise ValueError("invalid_incident_id")
    if not _valid_buzz_identity(alert_thread_event_id):
        raise ValueError("invalid_alert_thread_event_id")
    if not _valid_idempotency_key(proposal_idempotency_key):
        raise ValueError("invalid_proposal_idempotency_key")
    if not _valid_buzz_identity(author_pubkey):
        raise ValueError("invalid_author_pubkey")
    if not _valid_buzz_identity(target_pubkey):
        raise ValueError("invalid_target_pubkey")
    material = "\x1f".join((
        ESCALATION_EVENT_VERSION,
        DORAX_OWNER_ID,
        event_id,
        incident_id,
        alert_thread_event_id,
        proposal_idempotency_key,
        author_pubkey,
        target_pubkey,
    ))
    return f"{ESCALATION_EVENT_VERSION}:{sha256(material.encode('ascii')).hexdigest()}"


def _invalid_evidence(
    reason: str,
    *,
    event_id: str | None = None,
    incident_id: str | None = None,
    alert_thread_event_id: str | None = None,
    proposal_key: str | None = None,
    escalation_key: str | None = None,
    authenticated: bool = False,
    mentioned: bool = False,
) -> DoraXFailoverEvidence:
    return DoraXFailoverEvidence(
        ACTIVATION_MODE, DORAX_OWNER_ID, event_id, incident_id, alert_thread_event_id,
        proposal_key, escalation_key, authenticated, mentioned, None, None, None, False, reason, None,
    )


def _event_identity(event: Any) -> tuple[str, str, str, str, str, str, str] | None:
    """Validate the sole versioned event schema without interpreting prose."""
    if type(event) is not dict or frozenset(event) != _EVENT_FIELDS:
        return None
    if event["event_version"] != ESCALATION_EVENT_VERSION:
        return None
    event_id = _canonical_uuid(event["event_id"])
    incident_id = _canonical_uuid(event["incident_id"])
    alert_thread_event_id = event["alert_thread_event_id"]
    proposal_key = event["proposal_idempotency_key"]
    escalation_key = event["escalation_idempotency_key"]
    author = event["author_pubkey"]
    target = event["target_pubkey"]
    if (
        event_id is None
        or incident_id is None
        or not _valid_buzz_identity(alert_thread_event_id)
        or not _valid_idempotency_key(proposal_key)
        or not _valid_idempotency_key(escalation_key)
        or not _valid_buzz_identity(author)
        or not _valid_buzz_identity(target)
    ):
        return None
    return event_id, incident_id, alert_thread_event_id, proposal_key, escalation_key, author, target


def _valid_completion_history(value: Any, proposal: Any) -> bool:
    """Require a bounded, duplicate-free subset of canonical proposal step keys."""
    if type(value) is not tuple or not isinstance(proposal.steps, tuple):
        return False
    canonical_keys = tuple(step.idempotency_key for step in proposal.steps)
    if len(value) > len(canonical_keys):
        return False
    return (
        all(type(key) is str and key in canonical_keys for key in value)
        and len(value) == len(set(value))
    )


def _containment_denial_reason(
    evidence: Any,
    proposal: Any,
    incident_id: str,
    remediation_class: str,
    proposal_key: str,
) -> str | None:
    """Bind detached watchdog evidence to this exact canonical proposal."""
    if evidence is None:
        return "missing_containment_evidence"
    if type(evidence) is not DoraXContainmentEvidence:
        return "invalid_containment_evidence"
    try:
        proposal_scope = proposal.affected_scope.as_affected_scope()
        canonical_scope = tuple(sorted(proposal_scope.items()))
    except (AttributeError, TypeError, ValueError):
        return "invalid_containment_evidence"
    if evidence.incident_id != incident_id:
        return "containment_incident_id_mismatch"
    if evidence.remediation_class != remediation_class:
        return "containment_remediation_class_mismatch"
    if evidence.affected_scope != canonical_scope:
        return "containment_affected_scope_mismatch"
    if evidence.proposal_idempotency_key != proposal_key:
        return "containment_proposal_idempotency_key_mismatch"
    scoped_steps = tuple(
        step for step in proposal.steps
        if type(step) is OrderedStep and step.kind is StepKind.SCOPED_CONTAINMENT
    )
    if len(scoped_steps) != 1 or evidence.scoped_containment_step_idempotency_key is None:
        return "containment_scoped_step_missing"
    if evidence.scoped_containment_step_idempotency_key != scoped_steps[0].idempotency_key:
        return "containment_scoped_step_idempotency_key_mismatch"
    try:
        expected_decision_id = str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{DECISION_NAMESPACE_QUALIFIER}:{incident_id}:{remediation_class}:{proposal_key}",
        ))
    except (AttributeError, TypeError, ValueError):
        return "invalid_containment_evidence"
    if evidence.decision_id != expected_decision_id:
        return "containment_decision_id_mismatch"
    return None


class DoraXFailoverCoordinator:
    """Validate a trusted exact escalation, then reuse responder lease coordination."""

    def __init__(
        self,
        lease_capability: LeaseCapability,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self._responder = MonitoringOnlyResponderCoordinator(lease_capability, clock=clock)

    def coordinate(self, request: Any) -> DoraXFailoverEvidence:
        """Return evidence only; invalid events never reach the lease capability."""
        if type(request) is not DoraXEscalationRequest:
            return _invalid_evidence("invalid_escalation_request")
        event_identity = _event_identity(request.event)
        if event_identity is None:
            return _invalid_evidence("invalid_escalation_event")
        (
            event_id,
            incident_id,
            alert_thread_event_id,
            proposal_key,
            escalation_key,
            author,
            target,
        ) = event_identity
        evidence_identity = {
            "event_id": event_id,
            "incident_id": incident_id,
            "alert_thread_event_id": alert_thread_event_id,
            "proposal_key": proposal_key,
            "escalation_key": escalation_key,
        }
        if (
            not _valid_buzz_identity(request.trusted_responder_pubkey)
            or not _valid_buzz_identity(request.trusted_dorax_pubkey)
        ):
            return _invalid_evidence("invalid_trusted_identity", **evidence_identity)
        if request.trusted_responder_pubkey == request.trusted_dorax_pubkey:
            return _invalid_evidence("equal_trusted_identities", **evidence_identity)
        authenticated = author == request.trusted_responder_pubkey
        mentioned = target == request.trusted_dorax_pubkey
        if not authenticated:
            return _invalid_evidence(
                "unauthenticated_author", **evidence_identity, mentioned=mentioned,
            )
        if not mentioned:
            return _invalid_evidence(
                "invalid_dorax_mention", **evidence_identity, authenticated=True,
            )
        if not _valid_buzz_identity(request.expected_alert_thread_event_id):
            return _invalid_evidence(
                "invalid_expected_alert_thread_event_id", **evidence_identity,
                authenticated=True, mentioned=True,
            )
        if alert_thread_event_id != request.expected_alert_thread_event_id:
            return _invalid_evidence(
                "alert_thread_event_id_mismatch", **evidence_identity,
                authenticated=True, mentioned=True,
            )
        proposal_identity = _proposal_identity(request.proposal)
        if proposal_identity is None:
            return _invalid_evidence(
                "invalid_proposal", **evidence_identity, authenticated=True, mentioned=True,
            )
        proposal_incident_id, canonical_proposal_key, _remediation_class = proposal_identity
        if incident_id != proposal_incident_id:
            return _invalid_evidence(
                "incident_id_mismatch", **evidence_identity, authenticated=True, mentioned=True,
            )
        if proposal_key != canonical_proposal_key:
            return _invalid_evidence(
                "proposal_idempotency_key_mismatch", **evidence_identity,
                authenticated=True, mentioned=True,
            )
        containment_reason = _containment_denial_reason(
            request.containment_evidence,
            request.proposal,
            incident_id,
            _remediation_class,
            canonical_proposal_key,
        )
        if containment_reason is not None:
            return _invalid_evidence(
                containment_reason, **evidence_identity, authenticated=True, mentioned=True,
            )
        if not _valid_completion_history(request.completed_step_idempotency_keys, request.proposal):
            return _invalid_evidence(
                "invalid_completion_history", **evidence_identity,
                authenticated=True, mentioned=True,
            )
        expected_key = derive_escalation_idempotency_key(
            event_id,
            incident_id,
            alert_thread_event_id,
            proposal_key,
            author,
            target,
        )
        if escalation_key != expected_key:
            return _invalid_evidence(
                "escalation_idempotency_key_mismatch", **evidence_identity,
                authenticated=True, mentioned=True,
            )

        cycle = self._responder.coordinate(ResponderCycleRequest(
            request.proposal,
            DORAX_OWNER_ID,
            request.ttl_seconds,
            completed_step_idempotency_keys=request.completed_step_idempotency_keys,
        ))
        return DoraXFailoverEvidence(
            ACTIVATION_MODE,
            DORAX_OWNER_ID,
            event_id,
            incident_id,
            alert_thread_event_id,
            proposal_key,
            escalation_key,
            True,
            True,
            cycle.lease_disposition,
            cycle.lease_id,
            cycle.lease_expires_at,
            False,
            cycle.denial_reason,
            cycle,
        )


def coordinate_dorax_failover(
    lease_capability: LeaseCapability,
    request: Any,
    *,
    clock: Callable[[], datetime] | None = None,
) -> DoraXFailoverEvidence:
    """Convenience entry point for one inert DoraX escalation decision."""
    return DoraXFailoverCoordinator(lease_capability, clock=clock).coordinate(request)
