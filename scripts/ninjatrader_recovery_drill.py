#!/usr/bin/env python3
"""Durable, simulation-only attended-recovery grant registry.

This module persists and authorizes *representations* of a human drill only.
It has no shell, network, process, provider, broker, copier, or order client.
Every successful representation has ``would_execute=False``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Protocol, Sequence

SIMULATION_ACCOUNT_ID = "SimRalph-Test"
MAX_GRANT_TTL_SECONDS = 900
MAX_LEASE_TTL_SECONDS = 300
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class IncidentKind(str, Enum):
    NINJATRADER_UNHEALTHY = "ninjatrader_unhealthy"
    STALE_TICK_DETECTED = "stale_tick_detected"


class DrillStep(str, Enum):
    VISIBLE_CLOSE = "visible_close"
    BOUNDED_TERMINATION = "bounded_termination"
    NORMAL_LAUNCH = "normal_launch"
    READINESS_VERIFICATION = "readiness_verification"
    STABILIZATION_PROOF = "stabilization_proof"
    REPRESENTED_RESUMPTION = "represented_resumption"


DECLARED_DRILL_STEPS: tuple[DrillStep, ...] = tuple(DrillStep)


class GrantState(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"


class LeaseState(str, Enum):
    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"


class StoreDisposition(str, Enum):
    ISSUED = "issued"
    DUPLICATE = "duplicate"
    DENIED = "denied"
    ACQUIRED = "acquired"
    BUSY = "busy"
    RELEASED = "released"
    RECORDED = "recorded"
    REPRESENTED = "represented"


class DenialReason(str, Enum):
    ISSUER_UNCONFIGURED = "issuer_unconfigured"
    INVALID_ISSUER = "invalid_issuer"
    FORGED_GRANT = "forged_grant"
    INVALID_BOUNDARY = "invalid_boundary"
    KILL_SWITCH_ACTIVE = "kill_switch_active"
    REVOKED_GRANT = "revoked_grant"
    EXPIRED_GRANT = "expired_grant"
    UNKNOWN_GRANT = "unknown_grant"
    UNKNOWN_LEASE = "unknown_lease"
    LEASE_HOLDER_MISMATCH = "lease_holder_mismatch"
    EXPIRED_LEASE = "expired_lease"
    LEASE_NOT_ACTIVE = "lease_not_active"
    DUPLICATE_INTENT = "duplicate_intent"
    PREREQUISITE_INCOMPLETE = "prerequisite_incomplete"
    DUPLICATE_RECEIPT = "duplicate_receipt"
    RECEIPT_HOLDER_MISMATCH = "receipt_holder_mismatch"
    INTENT_NOT_CONSUMED = "intent_not_consumed"


@dataclass(frozen=True)
class IssuerConfiguration:
    """Server-side configuration; an absent/empty secret is an explicit denial."""

    issuer_id: str
    secret: bytes | None

    def is_configured(self) -> bool:
        return bool(_safe_owner(self.issuer_id) and isinstance(self.secret, bytes) and len(self.secret) >= 32)


@dataclass(frozen=True)
class GrantIssueRequest:
    grant_id: uuid.UUID
    issuer_id: str
    issued_at: datetime
    expires_at: datetime
    incident_kind: IncidentKind
    max_lease_seconds: int
    signature: bytes


@dataclass(frozen=True)
class Grant:
    grant_id: uuid.UUID
    issuer_id: str
    issued_at: datetime
    expires_at: datetime
    incident_kind: IncidentKind
    max_lease_seconds: int
    scope_digest: str
    state: GrantState


@dataclass(frozen=True)
class Lease:
    lease_id: uuid.UUID
    grant_id: uuid.UUID
    scope_digest: str
    holder_id: str
    acquired_at: datetime
    expires_at: datetime
    state: LeaseState


@dataclass(frozen=True)
class IntentRequest:
    intent_id: uuid.UUID
    grant_id: uuid.UUID
    lease_id: uuid.UUID
    holder_id: str
    step: DrillStep


@dataclass(frozen=True)
class ReadinessProof:
    process_present: bool
    control_center_visible: bool
    addon_loaded: bool
    account_connected: bool
    fresh_feed: bool
    heartbeat_fresh: bool
    copier_ready: bool
    stabilized: bool

    def is_complete(self) -> bool:
        return all(type(value) is bool and value for value in self.__dict__.values())

    def as_dict(self) -> dict[str, bool]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class TranscriptReceiptRequest:
    receipt_id: uuid.UUID
    grant_id: uuid.UUID
    lease_id: uuid.UUID
    observer_id: str
    step: DrillStep
    observed_at: datetime
    artifact_refs: tuple[str, ...]
    readiness_proof: ReadinessProof | None = None


@dataclass(frozen=True)
class StoreResult:
    disposition: StoreDisposition
    denial_reason: DenialReason | None = None
    grant: Grant | None = None
    lease: Lease | None = None


@dataclass(frozen=True)
class DrillRepresentation:
    grant_id: uuid.UUID
    lease_id: uuid.UUID
    intent_id: uuid.UUID
    step: DrillStep
    scope_account_id: str = SIMULATION_ACCOUNT_ID
    would_execute: bool = False


class ConnectionFactory(Protocol):
    def __call__(self) -> object: ...


def _safe_owner(value: object) -> str | None:
    return value if isinstance(value, str) and _OWNER_RE.fullmatch(value) else None


def _utc(value: object) -> datetime | None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _duration_is_valid(start: datetime, end: datetime, maximum: int) -> bool:
    return start < end and end - start <= timedelta(seconds=maximum)


def scope_digest(incident_kind: IncidentKind) -> str:
    return hashlib.sha256(f"{SIMULATION_ACCOUNT_ID}|{incident_kind.value}|true".encode()).hexdigest()


def step_key(grant_id: uuid.UUID, step: DrillStep) -> str:
    return f"{grant_id}:simralph-recovery-v2:{scope_digest_for_step(grant_id, step)}:{step.value}"


def scope_digest_for_step(grant_id: uuid.UUID, step: DrillStep) -> str:
    # The UUID and step are deliberately not authority inputs; this stable value
    # only makes the durable key unambiguous.  The database owns the real scope.
    return hashlib.sha256(f"{grant_id}:{step.value}".encode()).hexdigest()


def intent_key(intent_id: uuid.UUID, grant_id: uuid.UUID, step: DrillStep) -> str:
    return hashlib.sha256(f"{intent_id}:{grant_id}:{step_key(grant_id, step)}".encode()).hexdigest()


def _signing_payload(request: GrantIssueRequest) -> bytes:
    issued, expires = _utc(request.issued_at), _utc(request.expires_at)
    if issued is None or expires is None:
        return b""
    return "|".join((
        str(request.grant_id), request.issuer_id,
        str(int(issued.timestamp() * 1_000_000)), str(int(expires.timestamp() * 1_000_000)),
        SIMULATION_ACCOUNT_ID, request.incident_kind.value, "true", str(request.max_lease_seconds),
    )).encode()


def sign_grant_issue(request: GrantIssueRequest, secret: bytes) -> bytes:
    """Owner-side signing helper; callers must supply a real secret explicitly."""
    if not isinstance(secret, bytes) or not secret:
        raise ValueError("issuer secret must be nonempty bytes")
    return hmac.new(secret, _signing_payload(request), hashlib.sha256).digest()


class PostgresSimulationGrantStore:
    """PostgreSQL is the only production authority and replay-prevention source."""

    def __init__(self, connection_factory: ConnectionFactory, issuer: IssuerConfiguration):
        self._connection_factory = connection_factory
        self._issuer = issuer

    def issue(self, request: GrantIssueRequest, *, actor_id: str) -> StoreResult:
        reason = self._validate_issue(request, actor_id)
        if reason is not None:
            return StoreResult(StoreDisposition.DENIED, reason)
        assert _safe_owner(actor_id) is not None
        issued, expires = _utc(request.issued_at), _utc(request.expires_at)
        assert issued is not None and expires is not None
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, actor_id)
                cursor.execute(
                    "SELECT disposition, denial_reason, grant_id, issuer_id, issued_at, expires_at, incident_kind, max_lease_seconds, scope_digest, grant_state "
                    "FROM sim_recovery_issue_grant(%s,%s,%s,%s,%s,%s,%s)",
                    (str(request.grant_id), request.issuer_id, issued, expires, request.incident_kind.value,
                     request.max_lease_seconds, request.signature),
                )
                row = cursor.fetchone()
                if not isinstance(row, Sequence) or len(row) != 10 or not isinstance(row[0], str):
                    return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
                if row[0] == "duplicate":
                    return StoreResult(StoreDisposition.DUPLICATE)
                if row[0] != "issued":
                    try:
                        return StoreResult(StoreDisposition.DENIED, DenialReason(str(row[1])))
                    except ValueError:
                        return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
                try:
                    return StoreResult(StoreDisposition.ISSUED, grant=_grant_from_row(row[2:]))
                except (TypeError, ValueError, IndexError):
                    return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)

    def set_kill_switch(self, *, active: bool, actor_id: str) -> StoreResult:
        if type(active) is not bool or _safe_owner(actor_id) is None:
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, actor_id)
                cursor.execute("SELECT disposition, denial_reason FROM sim_recovery_set_kill_switch(%s)", (active,))
                return _simple_result(cursor.fetchone())

    def revoke(self, grant_id: uuid.UUID, *, actor_id: str) -> StoreResult:
        if not isinstance(grant_id, uuid.UUID) or _safe_owner(actor_id) is None:
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, actor_id)
                cursor.execute("SELECT disposition, denial_reason FROM sim_recovery_revoke_grant(%s)", (str(grant_id),))
                return _simple_result(cursor.fetchone())

    def acquire_lease(self, grant_id: uuid.UUID, holder_id: str, ttl_seconds: int) -> StoreResult:
        if not isinstance(grant_id, uuid.UUID) or _safe_owner(holder_id) is None or type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_LEASE_TTL_SECONDS:
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, holder_id)
                cursor.execute(
                    "SELECT disposition, denial_reason, lease_id, grant_id, scope_digest, holder_id, acquired_at, expires_at, lease_state "
                    "FROM sim_recovery_acquire_lease(%s,%s,%s)",
                    (str(grant_id), holder_id, ttl_seconds),
                )
                row = cursor.fetchone()
                result = _simple_result(row)
                if result.disposition is not StoreDisposition.ACQUIRED:
                    return result
                if not isinstance(row, Sequence) or len(row) != 9:
                    return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
                try:
                    return StoreResult(StoreDisposition.ACQUIRED, lease=_lease_from_row(row[2:]))
                except (TypeError, ValueError, IndexError):
                    return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)

    def release_lease(self, lease_id: uuid.UUID, holder_id: str) -> StoreResult:
        if not isinstance(lease_id, uuid.UUID) or _safe_owner(holder_id) is None:
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, holder_id)
                cursor.execute("SELECT disposition, denial_reason FROM sim_recovery_release_lease(%s,%s)", (str(lease_id), holder_id))
                return _simple_result(cursor.fetchone())

    def represent(self, request: IntentRequest) -> tuple[StoreResult, DrillRepresentation | None]:
        result = self.consume_intent(request)
        if result.disposition is not StoreDisposition.REPRESENTED:
            return result, None
        return result, DrillRepresentation(request.grant_id, request.lease_id, request.intent_id, request.step)

    def consume_intent(self, request: IntentRequest) -> StoreResult:
        if not _valid_intent_request(request):
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, request.holder_id)
                cursor.execute(
                    "SELECT disposition, denial_reason FROM sim_recovery_consume_intent(%s,%s,%s,%s,%s)",
                    (str(request.intent_id), str(request.grant_id), str(request.lease_id), request.holder_id, request.step.value),
                )
                return _simple_result(cursor.fetchone())

    def record_transcript(self, request: TranscriptReceiptRequest) -> StoreResult:
        if not _valid_receipt_request(request):
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        observed = _utc(request.observed_at)
        assert observed is not None
        with self._connection_factory() as connection:
            with connection.cursor() as cursor:
                self._actor(cursor, request.observer_id)
                cursor.execute(
                    "SELECT disposition, denial_reason FROM sim_recovery_record_receipt(%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb)",
                    (str(request.receipt_id), str(request.grant_id), str(request.lease_id), request.observer_id,
                     request.step.value, observed, json.dumps(list(request.artifact_refs)),
                     json.dumps(request.readiness_proof.as_dict()) if request.readiness_proof else None),
                )
                return _simple_result(cursor.fetchone())

    def _validate_issue(self, request: GrantIssueRequest, actor_id: str) -> DenialReason | None:
        if not self._issuer.is_configured():
            return DenialReason.ISSUER_UNCONFIGURED
        if (_safe_owner(actor_id) is None or not isinstance(request, GrantIssueRequest)
                or request.issuer_id != self._issuer.issuer_id or actor_id != self._issuer.issuer_id):
            return DenialReason.INVALID_ISSUER
        issued, expires = _utc(request.issued_at), _utc(request.expires_at)
        if (issued is None or expires is None or not _duration_is_valid(issued, expires, MAX_GRANT_TTL_SECONDS)
                or type(request.max_lease_seconds) is not int or not 1 <= request.max_lease_seconds <= MAX_LEASE_TTL_SECONDS
                or not isinstance(request.incident_kind, IncidentKind) or not isinstance(request.signature, bytes) or len(request.signature) != 32):
            return DenialReason.INVALID_BOUNDARY
        expected = sign_grant_issue(request, self._issuer.secret or b"")
        return None if hmac.compare_digest(expected, request.signature) else DenialReason.FORGED_GRANT

    @staticmethod
    def _actor(cursor: object, actor_id: str) -> None:
        cursor.execute("SELECT set_config('ralph.sim_recovery_actor', %s, true)", (actor_id,))

def _simple_result(row: Sequence[object] | None) -> StoreResult:
    """Validate a SECURITY DEFINER entrypoint response before using it."""
    if not isinstance(row, Sequence) or len(row) < 2 or not isinstance(row[0], str):
        return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
    try:
        disposition = StoreDisposition(row[0])
    except ValueError:
        return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
    if row[1] is None:
        if disposition is StoreDisposition.DENIED:
            return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
        return StoreResult(disposition)
    if disposition is not StoreDisposition.DENIED:
        return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)
    try:
        return StoreResult(StoreDisposition.DENIED, DenialReason(str(row[1])))
    except ValueError:
        return StoreResult(StoreDisposition.DENIED, DenialReason.INVALID_BOUNDARY)


def _valid_intent_request(value: object) -> bool:
    return (isinstance(value, IntentRequest) and isinstance(value.intent_id, uuid.UUID) and isinstance(value.grant_id, uuid.UUID)
            and isinstance(value.lease_id, uuid.UUID) and _safe_owner(value.holder_id) is not None and isinstance(value.step, DrillStep))


def _valid_receipt_request(value: object) -> bool:
    if not isinstance(value, TranscriptReceiptRequest) or not isinstance(value.receipt_id, uuid.UUID) or not isinstance(value.grant_id, uuid.UUID) or not isinstance(value.lease_id, uuid.UUID):
        return False
    if _safe_owner(value.observer_id) is None or not isinstance(value.step, DrillStep) or _utc(value.observed_at) is None:
        return False
    if type(value.artifact_refs) is not tuple or not value.artifact_refs or not all(isinstance(ref, str) and 0 < len(ref) <= 512 and ref == ref.strip() for ref in value.artifact_refs):
        return False
    proof = value.readiness_proof
    if value.step is DrillStep.READINESS_VERIFICATION:
        return isinstance(proof, ReadinessProof) and all(
            getattr(proof, field) is True for field in (
                "process_present", "control_center_visible", "addon_loaded", "account_connected",
                "fresh_feed", "heartbeat_fresh", "copier_ready",
            )
        )
    if value.step is DrillStep.STABILIZATION_PROOF:
        return isinstance(proof, ReadinessProof) and proof.is_complete()
    return proof is None


def _grant_from_row(row: Sequence[object]) -> Grant:
    if len(row) != 8 or _safe_owner(row[1]) is None or _utc(row[2]) is None or _utc(row[3]) is None:
        raise ValueError("invalid grant response")
    digest = row[6]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid grant scope digest")
    return Grant(uuid.UUID(str(row[0])), str(row[1]), row[2], row[3], IncidentKind(row[4]), int(row[5]), digest, GrantState(row[7]))


def _lease_from_row(row: Sequence[object] | None) -> Lease:
    if row is None or len(row) != 7 or _safe_owner(row[3]) is None or _utc(row[4]) is None or _utc(row[5]) is None:
        raise ValueError("invalid lease response")
    digest = row[2]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid lease scope digest")
    return Lease(uuid.UUID(str(row[0])), uuid.UUID(str(row[1])), digest, str(row[3]), row[4], row[5], LeaseState(row[6]))
