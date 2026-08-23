#!/usr/bin/env python3
"""Lease-bound responder intent projection and bounded recovery execution.

The projection half remains pure.  The execution half accepts only projected,
canonically-authorized intents and an injected capability; it owns ordering and
readiness policy but has no generic command or reboot escape hatch.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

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
    AuthorityAction,
    AuthorityDecision,
    ResponderActionRequest,
    evaluate_responder_authority,
)

ACTIVATION_MODE = "monitoring_only"
INTENT_NAMESPACE = "ralph:responder-adapter-intent:v1"
RECOVERY_ACTIVATION_MODE = "recovery_v1"
CANONICAL_FEED_PROVIDER = "IBKR"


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


@dataclass(frozen=True)
class RecoveryConfig:
    """Bounds shared by both supported recovery paths."""

    claim_deadline_seconds: int
    visible_close_timeout_seconds: int = 20
    forced_termination_timeout_seconds: int = 10
    heartbeat_max_age_seconds: int = 45
    tick_max_age_seconds: int = 45
    stabilization_seconds: int = 90
    poll_interval_seconds: int = 10
    max_polls: int = 30


@dataclass(frozen=True)
class RecoverySnapshot:
    """One complete adapter probe; absence is represented by ``False``/``None``."""

    observed_at: datetime
    process_running: bool
    control_center_visible: bool
    control_center_responsive: bool
    broker_connected: bool
    account_connected: bool
    addon_loaded: bool
    copier_ready: bool
    position_integrity_known: bool
    heartbeat_received_at: datetime | None
    heartbeat_contract: str | None
    heartbeat_feed: str | None
    heartbeat_provider: str | None
    last_tick_utc: datetime | None
    blocking_dialogs: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecoveryActionEvidence:
    action: str
    succeeded: bool
    at: str
    detail: str


@dataclass(frozen=True)
class RecoveryEvidence:
    activation_mode: str
    incident_id: str
    remediation_class: str
    affected_scope: tuple[tuple[str, str], ...]
    containment_scope: tuple[tuple[str, str], ...]
    claimed_within_seconds: float
    outcome: str
    would_execute: bool
    actions: tuple[RecoveryActionEvidence, ...]
    blocking_dialogs: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "activation_mode": self.activation_mode,
            "incident_id": self.incident_id,
            "remediation_class": self.remediation_class,
            "affected_scope": dict(self.affected_scope),
            "containment_scope": dict(self.containment_scope),
            "claimed_within_seconds": self.claimed_within_seconds,
            "outcome": self.outcome,
            "would_execute": self.would_execute,
            "actions": [action.__dict__.copy() for action in self.actions],
            "blocking_dialogs": list(self.blocking_dialogs),
        }


class RecoveryCapability(Protocol):
    """Narrow operational boundary implemented by the recorded UI/entry adapter."""

    simulation_only: bool

    def probe(self, scope: dict[str, str]) -> RecoverySnapshot: ...
    def contain(self, scope: dict[str, str]) -> bool: ...
    def request_visible_close(self, scope: dict[str, str], timeout_seconds: int) -> bool: ...
    def force_terminate(self, scope: dict[str, str], timeout_seconds: int) -> bool: ...
    def launch(self, scope: dict[str, str]) -> datetime: ...
    def restore_feed(self, scope: dict[str, str]) -> bool: ...
    def resume(self, scope: dict[str, str]) -> bool: ...
    def surface_blocking_dialogs(self, dialogs: tuple[str, ...]) -> None: ...


def windows_reboot_authorized() -> bool:
    """Windows reboot is deliberately not representable by RecoveryCapability."""
    return False


def _sanitized_exception_type_name(error: Exception) -> str:
    """Return a bounded type label without incorporating exception payload text."""
    name = type(error).__name__
    sanitized = "".join(
        character if character.isascii() and (character.isalnum() or character == "_") else "_"
        for character in name
    )
    return sanitized[:128] or "Exception"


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


def project_recovery_intents(
    *,
    lease_disposition: Any,
    incident_id: Any,
    lease_id: Any,
    proposal: Any,
) -> tuple[AdapterIntent, ...]:
    """Project the complete canonical recovery sequence under one owned lease."""
    canonical_incident_id = _canonical_uuid(incident_id)
    canonical_lease_id = _canonical_uuid(lease_id)
    if canonical_incident_id is None or canonical_lease_id is None:
        raise ValueError("canonical incident and lease UUIDs are required")
    canonical = _canonical_proposal(proposal, canonical_incident_id)
    if (
        canonical is None
        or canonical.remediation_class not in (
            RemediationClass.NINJATRADER_RECOVERY,
            RemediationClass.STALE_TICK_RECOVERY,
        )
    ):
        raise ValueError("canonical executable recovery proposal is required")
    completed: list[str] = []
    intents: list[AdapterIntent] = []
    for step in canonical.steps:
        request = ResponderActionRequest(
            proposal=canonical,
            step=step,
            affected_scope=canonical.affected_scope.as_affected_scope(),
            proposal_idempotency_key=canonical.idempotency_key,
            step_idempotency_key=step.idempotency_key,
            action=AuthorityAction.PROPOSED_STEP,
            completed_step_idempotency_keys=tuple(completed),
        )
        decision = evaluate_responder_authority(request)
        intent = project_monitoring_intent(
            lease_disposition=lease_disposition,
            incident_id=canonical_incident_id,
            lease_id=canonical_lease_id,
            authority_request=request,
            authority_decision=decision,
        )
        if intent is None:
            raise ValueError("recovery intent projection was denied")
        intents.append(intent)
        completed.append(step.idempotency_key)
    return tuple(intents)


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    try:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return None


def _valid_config(config: Any) -> bool:
    if not isinstance(config, RecoveryConfig):
        return False
    values = (
        config.claim_deadline_seconds,
        config.visible_close_timeout_seconds,
        config.forced_termination_timeout_seconds,
        config.heartbeat_max_age_seconds,
        config.tick_max_age_seconds,
        config.stabilization_seconds,
        config.poll_interval_seconds,
        config.max_polls,
    )
    return all(type(value) is int and value > 0 for value in values)


def _canonical_execution_intents(intents: Any) -> tuple[AdapterIntent, ...] | None:
    """Require every canonical step, in order, under one lease/proposal/scope."""
    if type(intents) is not tuple or not intents or not all(type(item) is AdapterIntent for item in intents):
        return None
    first = intents[0]
    if first.remediation_class == RemediationClass.NINJATRADER_RECOVERY.value:
        expected = (
            StepKind.VISIBLE_CLOSE.value,
            StepKind.BOUNDED_FORCED_TERMINATION.value,
            StepKind.NORMAL_LAUNCH.value,
        )
    elif first.remediation_class == RemediationClass.STALE_TICK_RECOVERY.value:
        expected = (
            StepKind.SCOPED_CONTAINMENT.value,
            StepKind.FEED_RESTORATION.value,
            StepKind.STABILITY_WINDOW.value,
            StepKind.SCOPED_RESUME.value,
        )
    else:
        return None
    shared = (
        first.incident_id,
        first.proposal_idempotency_key,
        first.lease_id,
        first.remediation_class,
        first.affected_scope,
    )
    if tuple(item.step_kind for item in intents) != expected:
        return None
    for ordinal, item in enumerate(intents, start=1):
        if (
            item.activation_mode != ACTIVATION_MODE
            or item.ordinal != ordinal
            or item.would_execute is not False
            or (
                item.incident_id,
                item.proposal_idempotency_key,
                item.lease_id,
                item.remediation_class,
                item.affected_scope,
            ) != shared
        ):
            return None
    return intents


def _valid_snapshot(snapshot: Any) -> bool:
    if not isinstance(snapshot, RecoverySnapshot) or _utc(snapshot.observed_at) is None:
        return False
    boolean_fields = (
        snapshot.process_running,
        snapshot.control_center_visible,
        snapshot.control_center_responsive,
        snapshot.broker_connected,
        snapshot.account_connected,
        snapshot.addon_loaded,
        snapshot.copier_ready,
        snapshot.position_integrity_known,
    )
    return (
        all(type(value) is bool for value in boolean_fields)
        and _utc(snapshot.heartbeat_received_at) is not None
        and _utc(snapshot.last_tick_utc) is not None
        and type(snapshot.blocking_dialogs) is tuple
        and all(type(dialog) is str and dialog.strip() for dialog in snapshot.blocking_dialogs)
    )


def _fresh_post_boundary(
    snapshot: RecoverySnapshot,
    *,
    now: datetime,
    boundary: datetime,
    config: RecoveryConfig,
    scope: dict[str, str],
) -> bool:
    received = _utc(snapshot.heartbeat_received_at)
    tick = _utc(snapshot.last_tick_utc)
    if received is None or tick is None or received <= boundary or tick <= boundary:
        return False
    heartbeat_age = (now - received).total_seconds()
    tick_age = (now - tick).total_seconds()
    if not (0 <= heartbeat_age <= config.heartbeat_max_age_seconds):
        return False
    if not (0 <= tick_age <= config.tick_max_age_seconds):
        return False
    if snapshot.heartbeat_provider != CANONICAL_FEED_PROVIDER:
        return False
    if scope.get("kind") == "contract":
        return (
            snapshot.heartbeat_contract == scope.get("contract")
            and snapshot.heartbeat_feed == scope.get("feed")
        )
    return True


def _readiness_green(
    remediation_class: str,
    snapshot: RecoverySnapshot,
    *,
    now: datetime,
    boundary: datetime,
    config: RecoveryConfig,
    scope: dict[str, str],
) -> bool:
    if snapshot.blocking_dialogs or not _fresh_post_boundary(
        snapshot, now=now, boundary=boundary, config=config, scope=scope,
    ):
        return False
    if remediation_class == RemediationClass.STALE_TICK_RECOVERY.value:
        return True
    return all((
        snapshot.process_running,
        snapshot.control_center_visible,
        snapshot.control_center_responsive,
        snapshot.broker_connected,
        snapshot.account_connected,
        snapshot.addon_loaded,
        snapshot.copier_ready,
    ))


def execute_recovery(
    *,
    intents: Any,
    capability: RecoveryCapability,
    incident_detected_at: Any,
    config: RecoveryConfig,
    simulation_drill: bool = False,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> RecoveryEvidence:
    """Execute one bounded recovery after canonical lease/authority projection.

    The capability is intentionally narrow.  In particular there is no reboot,
    arbitrary command, order, or global-resume method to call accidentally.
    """
    canonical = _canonical_execution_intents(intents)
    now_fn = clock or (lambda: datetime.now(timezone.utc))
    sleep_fn = sleeper or time.sleep
    if canonical is None or not _valid_config(config):
        raise ValueError("canonical intents and positive recovery bounds are required")
    detected = _utc(incident_detected_at)
    claimed = _utc(now_fn())
    if detected is None or claimed is None:
        raise ValueError("aware recovery clocks are required")
    first = canonical[0]
    class_deadline = (
        60
        if first.remediation_class == RemediationClass.STALE_TICK_RECOVERY.value
        else 90
    )
    claim_age = (claimed - detected).total_seconds()
    if claim_age < 0 or claim_age > min(config.claim_deadline_seconds, class_deadline):
        raise ValueError("incident claim deadline missed")
    if simulation_drill and getattr(capability, "simulation_only", None) is not True:
        raise ValueError("simulation drill capability is not simulation-only")

    authorized_scope = first.affected_scope
    actions: list[RecoveryActionEvidence] = []

    def scope_copy(scope: tuple[tuple[str, str], ...] = authorized_scope) -> dict[str, str]:
        """Return a detached capability input from immutable authorized evidence."""
        return dict(scope)

    def record(action: str, succeeded: bool, detail: str) -> None:
        at = _utc(now_fn())
        if at is None:
            raise ValueError("recovery clock became invalid")
        actions.append(RecoveryActionEvidence(action, succeeded, at.isoformat(), detail))

    def finish(
        outcome: str,
        containment: tuple[tuple[str, str], ...],
        dialogs: tuple[str, ...] = (),
    ) -> RecoveryEvidence:
        return RecoveryEvidence(
            RECOVERY_ACTIVATION_MODE,
            first.incident_id,
            first.remediation_class,
            authorized_scope,
            containment,
            claim_age,
            outcome,
            True,
            tuple(actions),
            dialogs,
        )

    initial = capability.probe(scope_copy())
    if not _valid_snapshot(initial):
        return finish("probe_failed", authorized_scope)
    containment = authorized_scope if initial.position_integrity_known else (
        ("kind", "all_entries"),
        ("reason", "position_integrity_uncertain"),
    )
    contained = capability.contain(scope_copy(containment)) is True
    record(
        "scoped_containment",
        contained,
        "exact affected scope" if containment == authorized_scope else "broadened: position integrity uncertain",
    )
    if not contained:
        return finish("containment_failed", containment)
    if initial.blocking_dialogs:
        capability.surface_blocking_dialogs(initial.blocking_dialogs)
        record("blocking_dialog", False, "surfaced to recovery UI before UI mutation")
        return finish("blocking_dialog", containment, initial.blocking_dialogs)

    boundary = claimed
    if first.remediation_class == RemediationClass.NINJATRADER_RECOVERY.value:
        visible_closed = capability.request_visible_close(
            scope_copy(), config.visible_close_timeout_seconds,
        ) is True
        record("visible_close", visible_closed, f"timeout={config.visible_close_timeout_seconds}s")
        after_close = capability.probe(scope_copy())
        if not _valid_snapshot(after_close):
            return finish("post_close_probe_failed", containment)
        if after_close.process_running:
            forced = capability.force_terminate(
                scope_copy(), config.forced_termination_timeout_seconds,
            ) is True
            record("bounded_forced_termination", forced, f"timeout={config.forced_termination_timeout_seconds}s")
            if not forced:
                return finish("forced_termination_failed", containment)
            after_force = capability.probe(scope_copy())
            if not _valid_snapshot(after_force) or after_force.process_running:
                return finish("forced_termination_unverified", containment)
        launch_exception_type: str | None = None
        try:
            launched = _utc(capability.launch(scope_copy()))
        except Exception as error:
            launched = None
            launch_exception_type = _sanitized_exception_type_name(error)
        record(
            "normal_launch",
            launched is not None,
            "launch succeeded" if launched is not None else (
                f"launch failed: {launch_exception_type}; Windows reboot deterministically unavailable"
                if launch_exception_type is not None
                else "launch failed: Windows reboot deterministically unavailable"
            ),
        )
        if launched is None:
            return finish("launch_failed", containment)
        boundary = launched
        restored = capability.restore_feed(scope_copy()) is True
        record("feed_restoration", restored, "post-launch exact feed restoration")
        if not restored:
            return finish("feed_restoration_failed", containment)
    else:
        restored = capability.restore_feed(scope_copy()) is True
        record("feed_restoration", restored, "exact contract/feed only")
        if not restored:
            return finish("feed_restoration_failed", containment)

    healthy_since: datetime | None = None
    for _poll in range(config.max_polls):
        snapshot = capability.probe(scope_copy())
        if not _valid_snapshot(snapshot):
            return finish("readiness_probe_failed", containment)
        else:
            now = _utc(now_fn())
            if now is None:
                raise ValueError("recovery clock became invalid")
            if snapshot.blocking_dialogs:
                capability.surface_blocking_dialogs(snapshot.blocking_dialogs)
                record("blocking_dialog", False, "surfaced to recovery UI")
                return finish("blocking_dialog", containment, snapshot.blocking_dialogs)
            if _readiness_green(
                first.remediation_class,
                snapshot,
                now=now,
                boundary=boundary,
                config=config,
                scope=scope_copy(),
            ):
                if healthy_since is None:
                    healthy_since = now
                if (now - healthy_since).total_seconds() >= config.stabilization_seconds:
                    detail = (
                        "exact feed and post-boundary heartbeat predicates green"
                        if first.remediation_class == RemediationClass.STALE_TICK_RECOVERY.value
                        else "process/UI/broker/account/addon/feed/heartbeat/copier predicates green"
                    )
                    record("readiness_verified", True, detail)
                    resumed = capability.resume(scope_copy()) is True
                    record("scoped_resume", resumed, "exact affected scope only")
                    return finish("resumed" if resumed else "resume_failed", containment)
            else:
                healthy_since = None
        sleep_fn(config.poll_interval_seconds)
    record("stability_window", False, "bounded poll budget exhausted")
    return finish("stabilization_timeout", containment)


def execute_claimed_recovery(
    *,
    lease_disposition: Any,
    incident_id: Any,
    lease_id: Any,
    proposal: Any,
    capability: RecoveryCapability,
    incident_detected_at: Any,
    config: RecoveryConfig,
    simulation_drill: bool = False,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> RecoveryEvidence:
    """One public claim-to-resume seam for the responder/UI integration."""
    intents = project_recovery_intents(
        lease_disposition=lease_disposition,
        incident_id=incident_id,
        lease_id=lease_id,
        proposal=proposal,
    )
    return execute_recovery(
        intents=intents,
        capability=capability,
        incident_detected_at=incident_detected_at,
        config=config,
        simulation_drill=simulation_drill,
        clock=clock,
        sleeper=sleeper,
    )
