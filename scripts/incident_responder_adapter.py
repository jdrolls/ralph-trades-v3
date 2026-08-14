#!/usr/bin/env python3
"""Pure monitoring-only adapter-intent projection for responder evidence.

This module deliberately models no operational capability.  It converts an
exact lease and canonical authority decision into detached evidence only.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from incident_lease import ClaimDisposition
from incident_remediation import (
    ALLOWED_REMEDIATION_BY_ALERT_TYPE,
    CONTRACT_VERSION,
    OrderedStep,
    RemediationClass,
    RemediationProposal,
    RemediationRequest,
    RemediationTarget,
    StepKind,
    dispatch_remediation,
)
from incident_responder_authority import (
    AuthorityDecision,
    ResponderActionRequest,
    evaluate_responder_authority,
)

ACTIVATION_MODE = "monitoring_only"
INTENT_NAMESPACE = "ralph:responder-adapter-intent:v1"


@dataclass(frozen=True)
class AdapterIntent:
    """Detached, non-executable evidence for one authorized canonical step."""

    activation_mode: str
    intent_idempotency_key: str
    incident_id: str
    proposal_idempotency_key: str
    lease_id: str
    remediation_class: str
    affected_scope: tuple[tuple[str, str], ...]
    ordinal: int
    step_kind: str
    step_idempotency_key: str
    authority_decision_idempotency_key: str
    would_execute: bool = field(default=False, init=False)

    def as_dict(self) -> dict[str, Any]:
        """Return a fresh JSON-compatible evidence payload."""
        return {
            "activation_mode": self.activation_mode,
            "intent_idempotency_key": self.intent_idempotency_key,
            "incident_id": self.incident_id,
            "proposal_idempotency_key": self.proposal_idempotency_key,
            "lease_id": self.lease_id,
            "remediation_class": self.remediation_class,
            "affected_scope": dict(self.affected_scope),
            "ordinal": self.ordinal,
            "step_kind": self.step_kind,
            "step_idempotency_key": self.step_idempotency_key,
            "authority_decision_idempotency_key": self.authority_decision_idempotency_key,
            "would_execute": False,
        }


def _canonical_uuid(value: Any) -> str | None:
    if type(value) is not str:
        return None
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return None
    return value if str(parsed) == value else None


def _canonical_proposal(proposal: Any, incident_id: str) -> RemediationProposal | None:
    """Regenerate the public proposal so lookalike objects cannot project."""
    if (
        type(proposal) is not RemediationProposal
        or proposal.contract_version != CONTRACT_VERSION
        or not isinstance(proposal.remediation_class, RemediationClass)
        or type(proposal.affected_scope) is not RemediationTarget
    ):
        return None
    try:
        alert_type = next(
            alert for alert, remediation_class in ALLOWED_REMEDIATION_BY_ALERT_TYPE.items()
            if remediation_class is proposal.remediation_class
        )
        canonical = dispatch_remediation(RemediationRequest(
            incident_id,
            alert_type,
            proposal.remediation_class.value,
            proposal.affected_scope.as_affected_scope(),
        )).proposal
    except (AttributeError, KeyError, StopIteration, TypeError, ValueError, RecursionError):
        return None
    return proposal if canonical is not None and canonical == proposal else None


def _canonical_scope(value: Any) -> tuple[tuple[str, str], ...] | None:
    if type(value) is not tuple or not all(
        type(pair) is tuple
        and len(pair) == 2
        and type(pair[0]) is str
        and type(pair[1]) is str
        for pair in value
    ):
        return None
    return value


def _intent_key(
    incident_id: str,
    proposal_key: str,
    lease_id: str,
    remediation_class: str,
    scope: tuple[tuple[str, str], ...],
    ordinal: int,
    step_kind: str,
    step_key: str,
    decision_key: str,
) -> str:
    payload = {
        "affected_scope": list(scope),
        "authority_decision_idempotency_key": decision_key,
        "incident_id": incident_id,
        "lease_id": lease_id,
        "ordinal": ordinal,
        "proposal_idempotency_key": proposal_key,
        "remediation_class": remediation_class,
        "step_idempotency_key": step_key,
        "step_kind": step_kind,
    }
    encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return f"{INTENT_NAMESPACE}:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


def project_monitoring_intent(
    *,
    lease_disposition: Any,
    incident_id: Any,
    lease_id: Any,
    authority_request: Any,
    authority_decision: Any,
) -> AdapterIntent | None:
    """Project only acquired/renewed, canonically authorized evidence.

    The authority request is re-evaluated and compared exactly, so fabricated
    decision-shaped objects cannot become adapter intent evidence.
    """
    if lease_disposition not in (ClaimDisposition.ACQUIRED, ClaimDisposition.RENEWED):
        return None
    canonical_incident_id = _canonical_uuid(incident_id)
    canonical_lease_id = _canonical_uuid(lease_id)
    if canonical_incident_id is None or canonical_lease_id is None:
        return None
    if type(authority_request) is not ResponderActionRequest or type(authority_decision) is not AuthorityDecision:
        return None
    proposal = _canonical_proposal(authority_request.proposal, canonical_incident_id)
    if proposal is None or type(authority_request.step) is not OrderedStep:
        return None
    step = authority_request.step
    if step not in proposal.steps or not isinstance(step.kind, StepKind):
        return None
    scope = _canonical_scope(authority_decision.affected_scope)
    expected_scope = tuple(sorted(proposal.affected_scope.as_affected_scope().items()))
    if scope != expected_scope:
        return None
    try:
        canonical_decision = evaluate_responder_authority(authority_request)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None
    if (
        canonical_decision != authority_decision
        or authority_decision.would_authorize is not True
        or authority_decision.denial_reason is not None
        or authority_decision.remediation_class is not proposal.remediation_class
        or authority_decision.step_kind is not step.kind
        or type(authority_decision.decision_idempotency_key) is not str
        or not authority_decision.decision_idempotency_key
    ):
        return None
    return AdapterIntent(
        activation_mode=ACTIVATION_MODE,
        intent_idempotency_key=_intent_key(
            canonical_incident_id,
            proposal.idempotency_key,
            canonical_lease_id,
            proposal.remediation_class.value,
            scope,
            step.ordinal,
            step.kind.value,
            step.idempotency_key,
            authority_decision.decision_idempotency_key,
        ),
        incident_id=canonical_incident_id,
        proposal_idempotency_key=proposal.idempotency_key,
        lease_id=canonical_lease_id,
        remediation_class=proposal.remediation_class.value,
        affected_scope=scope,
        ordinal=step.ordinal,
        step_kind=step.kind.value,
        step_idempotency_key=step.idempotency_key,
        authority_decision_idempotency_key=authority_decision.decision_idempotency_key,
    )
