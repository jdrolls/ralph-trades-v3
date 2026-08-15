#!/usr/bin/env python3
"""Database-backed, monitoring-only incident ownership leases.

This module is deliberately an inert coordination API: it only uses a caller-
supplied DB-API connection factory and has no operational adapters or clients.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Callable

from incident_remediation import RemediationClass

MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 3_600
_OWNER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SUPPORTED_REMEDIATION_CLASSES = frozenset(
    remediation_class.value for remediation_class in RemediationClass
)


class ClaimDisposition(str, Enum):
    ACQUIRED = "acquired"
    RENEWED = "renewed"
    BUSY = "busy"
    INELIGIBLE = "ineligible"


class ReleaseDisposition(str, Enum):
    RELEASED = "released"
    ALREADY_RELEASED = "already_released"
    NOT_FOUND = "not_found"
    NOT_OWNER = "not_owner"
    NOT_ACTIVE = "not_active"


@dataclass(frozen=True)
class Lease:
    lease_id: uuid.UUID
    incident_id: uuid.UUID
    owner_id: str
    expires_at: datetime


@dataclass(frozen=True)
class ClaimResult:
    disposition: ClaimDisposition
    lease: Lease | None = None


@dataclass(frozen=True)
class ReleaseResult:
    disposition: ReleaseDisposition
    lease: Lease | None = None


def _incident_uuid(incident_id: uuid.UUID | str) -> uuid.UUID:
    if isinstance(incident_id, uuid.UUID):
        return incident_id
    if not isinstance(incident_id, str):
        raise ValueError("incident_id must be a UUID")
    try:
        return uuid.UUID(incident_id)
    except (ValueError, AttributeError) as exc:
        raise ValueError("incident_id must be a UUID") from exc


def _validate_owner_and_ttl(owner_id: str, ttl_seconds: int) -> None:
    if not isinstance(owner_id, str) or not _OWNER_ID_RE.fullmatch(owner_id):
        raise ValueError("owner_id must be 1-128 safe identifier characters")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise ValueError("ttl_seconds must be an integer")
    if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}")


def _validate_owner(owner_id: str) -> None:
    if not isinstance(owner_id, str) or not _OWNER_ID_RE.fullmatch(owner_id):
        raise ValueError("owner_id must be 1-128 safe identifier characters")


class IncidentLeaseCoordinator:
    """Transactional lease coordinator for future monitoring-only responders."""

    def __init__(self, connection_factory: Callable[[], Any]):
        self._connection_factory = connection_factory

    def acquire(
        self, incident_id: uuid.UUID | str, owner_id: str, ttl_seconds: int
    ) -> ClaimResult:
        """Acquire or renew an eligible incident lease under its incident row lock."""
        incident = _incident_uuid(incident_id)
        _validate_owner_and_ttl(owner_id, ttl_seconds)
        with self._connection_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT lifecycle_state, classification, activation_mode "
                    "FROM incidents WHERE incident_id = %s FOR UPDATE",
                    (str(incident),),
                )
                row = cur.fetchone()
                if row is None or tuple(row) != ("open", "actionable", "monitoring_only"):
                    return ClaimResult(ClaimDisposition.INELIGIBLE)
                cur.execute(
                    """
                    SELECT 1
                    FROM (
                        SELECT attempt_state, details
                        FROM remediation_attempts
                        WHERE incident_id = %s
                          AND activation_mode = 'monitoring_only'
                        ORDER BY proposed_at DESC, attempt_id DESC
                        LIMIT 1
                    ) AS latest_attempt
                    WHERE attempt_state = 'proposed'
                      AND jsonb_typeof(details) = 'object'
                      AND details->>'contract_version' = 'remediation-contract-v1'
                      AND details->>'disposition' = 'proposed'
                      AND details->>'source_remediation_class' = ANY(%s)
                      AND jsonb_typeof(details->'proposal') = 'object'
                      AND details->'proposal'->>'remediation_class' = details->>'source_remediation_class'
                      AND COALESCE(details->'proposal'->>'idempotency_key', '') <> ''
                    """,
                    (str(incident), list(_SUPPORTED_REMEDIATION_CLASSES)),
                )
                if cur.fetchone() is None:
                    return ClaimResult(ClaimDisposition.INELIGIBLE)

                cur.execute(
                    """
                    SELECT lease_id, owner_id, expires_at
                    FROM incident_ownership_leases
                    WHERE incident_id = %s AND lease_state = 'active'
                    FOR UPDATE
                    """,
                    (str(incident),),
                )
                active = cur.fetchone()
                if active is not None:
                    active_id, active_owner, _active_expiry = active
                    # This query executes only after the active lease row lock.
                    # PostgreSQL performs the expiry comparison against its wall
                    # clock, rather than this transaction's start timestamp.
                    cur.execute(
                        "SELECT expires_at <= clock_timestamp() "
                        "FROM incident_ownership_leases WHERE lease_id = %s",
                        (str(active_id),),
                    )
                    if cur.fetchone()[0]:
                        cur.execute(
                            "UPDATE incident_ownership_leases "
                            "SET lease_state = 'expired', released_at = clock_timestamp() "
                            "WHERE lease_id = %s AND lease_state = 'active'",
                            (str(active_id),),
                        )
                    elif active_owner != owner_id:
                        return ClaimResult(ClaimDisposition.BUSY)
                    else:
                        cur.execute(
                            """
                            UPDATE incident_ownership_leases
                            SET expires_at = GREATEST(expires_at, clock_timestamp() + (%s * interval '1 second'))
                            WHERE lease_id = %s AND lease_state = 'active'
                            RETURNING expires_at
                            """,
                            (ttl_seconds, str(active_id)),
                        )
                        expires_at = cur.fetchone()[0]
                        return ClaimResult(
                            ClaimDisposition.RENEWED,
                            Lease(uuid.UUID(str(active_id)), incident, owner_id, expires_at),
                        )

                lease_id = uuid.uuid4()
                cur.execute(
                    """
                    INSERT INTO incident_ownership_leases
                        (lease_id, incident_id, owner_id, expires_at, activation_mode)
                    VALUES (%s, %s, %s, clock_timestamp() + (%s * interval '1 second'), 'monitoring_only')
                    RETURNING expires_at
                    """,
                    (str(lease_id), str(incident), owner_id, ttl_seconds),
                )
                expires_at = cur.fetchone()[0]
                return ClaimResult(
                    ClaimDisposition.ACQUIRED,
                    Lease(lease_id, incident, owner_id, expires_at),
                )

    def claim(
        self, incident_id: uuid.UUID | str, owner_id: str, ttl_seconds: int
    ) -> ClaimResult:
        """Compatibility spelling for :meth:`acquire`."""
        return self.acquire(incident_id, owner_id, ttl_seconds)

    def release(
        self, incident_id: uuid.UUID | str, lease_id: uuid.UUID | str, owner_id: str
    ) -> ReleaseResult:
        """Release only the exact owner/lease/incident tuple, idempotently."""
        incident = _incident_uuid(incident_id)
        lease_uuid = _incident_uuid(lease_id)
        _validate_owner(owner_id)
        with self._connection_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM incidents WHERE incident_id = %s FOR UPDATE", (str(incident),))
                if cur.fetchone() is None:
                    return ReleaseResult(ReleaseDisposition.NOT_FOUND)
                cur.execute(
                    """
                    SELECT owner_id, lease_state, expires_at
                    FROM incident_ownership_leases
                    WHERE incident_id = %s AND lease_id = %s
                    FOR UPDATE
                    """,
                    (str(incident), str(lease_uuid)),
                )
                row = cur.fetchone()
                if row is None:
                    return ReleaseResult(ReleaseDisposition.NOT_FOUND)
                stored_owner, state, expires_at = row
                lease = Lease(lease_uuid, incident, stored_owner, expires_at)
                if stored_owner != owner_id:
                    return ReleaseResult(ReleaseDisposition.NOT_OWNER)
                if state == "released":
                    return ReleaseResult(ReleaseDisposition.ALREADY_RELEASED, lease)
                if state != "active":
                    return ReleaseResult(ReleaseDisposition.NOT_ACTIVE, lease)
                cur.execute(
                    """
                    UPDATE incident_ownership_leases
                    SET lease_state = 'released', released_at = clock_timestamp()
                    WHERE lease_id = %s AND incident_id = %s AND owner_id = %s AND lease_state = 'active'
                    """,
                    (str(lease_uuid), str(incident), owner_id),
                )
                return ReleaseResult(ReleaseDisposition.RELEASED, lease)
