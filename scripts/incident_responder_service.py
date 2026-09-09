#!/usr/bin/env python3
"""Bounded monitoring-only responder runner (Part of #1584).

The runner reads canonical incident proposals, obtains the existing ownership
lease through the responder coordinator, and emits journal evidence. It has no
execution path beyond that injected lease capability.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from incident_buzz_consumer import (
    BuzzConsumerReport,
    consume_trusted_buzz,
    load_responder_buzz_config,
)
from incident_control_plane import (
    ControlPlaneConfigurationError,
    ControlPlaneStateError,
    MonitoringControlPlane,
    load_control_plane_config,
    render_evidence,
)
from incident_lease import (
    MAX_TTL_SECONDS,
    MIN_TTL_SECONDS,
    IncidentLeaseCoordinator,
)
from incident_observer import AlertFire, MonitoringOnlyRunner, PostgresIncidentStore, _forbidden_adapters
from incident_remediation import Disposition, RemediationRequest, RemediationProposal, dispatch_remediation
from incident_responder import MonitoringOnlyResponderCoordinator, ResponderCycleEvidence, ResponderCycleRequest

ACTIVATION_MODE = "monitoring_only"
OWNER_ID = "ralph-responder"
MIN_LIMIT = 1
MAX_LIMIT = 10_000
DEFAULT_LIMIT = 100
DEFAULT_TTL_SECONDS = 30
MAX_EVIDENCE_BYTES = 1_000_000
_SUPPORTED_REMEDIATION_CLASSES = (
    "ninjatrader_recovery",
    "stale_tick_recovery",
    "copier_repair",
    "failed_order_close_recovery",
)
_RESPONDER_DATABASE_ENVIRONMENT = (
    "RALPH_RESPONDER_POSTGRES_HOST",
    "RALPH_RESPONDER_POSTGRES_PORT",
    "RALPH_RESPONDER_POSTGRES_USER",
    "RALPH_RESPONDER_POSTGRES_PASSWORD",
    "RALPH_RESPONDER_POSTGRES_DB",
)


class ResponderDatabaseConfigurationError(ValueError):
    """Responder database identity is missing or does not meet its contract."""


# This is the runner's sole constructed database statement. The lateral query
# makes the persisted latest monitoring-only attempt authoritative, while the
# ordering and limit make a cycle deterministic and bounded.
CANDIDATES_SQL = """
SELECT i.incident_id, i.alert_type, latest.details
FROM incidents i
CROSS JOIN LATERAL (
    SELECT attempt_state, details
    FROM remediation_attempts
    WHERE incident_id = i.incident_id
      AND activation_mode = 'monitoring_only'
    ORDER BY proposed_at DESC, attempt_id DESC
    LIMIT 1
) AS latest
WHERE i.lifecycle_state = 'open'
  AND i.classification = 'actionable'
  AND i.activation_mode = 'monitoring_only'
  AND latest.attempt_state = 'proposed'
  AND jsonb_typeof(latest.details) = 'object'
  AND latest.details->>'contract_version' = 'remediation-contract-v1'
  AND latest.details->>'disposition' = 'proposed'
  AND latest.details->>'source_remediation_class' = ANY(%s)
  AND jsonb_typeof(latest.details->'proposal') = 'object'
  AND latest.details->'proposal'->>'remediation_class' = latest.details->>'source_remediation_class'
  AND COALESCE(latest.details->'proposal'->>'idempotency_key', '') <> ''
ORDER BY i.sla_due_at ASC, i.incident_id ASC
LIMIT %s
"""


class ResponderServiceShapeError(Exception):
    """Persisted candidate evidence was not an exact canonical proposal."""


@dataclass(frozen=True)
class Candidate:
    """Raw, deterministic row required to reconstruct one proposal."""

    incident_id: str
    alert_type: str
    details: Mapping[str, Any]


def validate_limit(limit: Any) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if not MIN_LIMIT <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between {MIN_LIMIT} and {MAX_LIMIT}")


def validate_ttl_seconds(ttl_seconds: Any) -> None:
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise ValueError("ttl_seconds must be an integer")
    if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise ValueError(
            f"ttl_seconds must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}"
        )


def _canonical_incident_id(value: Any) -> str:
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        raise ResponderServiceShapeError("incident_id must be a UUID")
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError) as exc:
        raise ResponderServiceShapeError("incident_id must be a UUID") from exc
    if str(parsed) != value:
        raise ResponderServiceShapeError("incident_id must be canonical")
    return value


def _details_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ResponderServiceShapeError("details must be valid JSON") from exc
    if not isinstance(value, Mapping):
        raise ResponderServiceShapeError("details must be an object")
    return value


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ResponderServiceShapeError("details must be JSON-compatible") from exc


def _responder_db_connect() -> Any:
    """Connect only with the separately attributable responder identity."""
    import os
    import psycopg2

    values = {name: os.environ.get(name) for name in _RESPONDER_DATABASE_ENVIRONMENT}
    if any(value is None or not value.strip() for value in values.values()):
        raise ResponderDatabaseConfigurationError("responder database environment is incomplete")
    if (
        values["RALPH_RESPONDER_POSTGRES_USER"] != "ralph_responder"
        or values["RALPH_RESPONDER_POSTGRES_DB"] != "ralph"
        or values["RALPH_RESPONDER_POSTGRES_PORT"] != "5432"
    ):
        raise ResponderDatabaseConfigurationError("responder database identity is invalid")
    return psycopg2.connect(
        host=values["RALPH_RESPONDER_POSTGRES_HOST"],
        port=values["RALPH_RESPONDER_POSTGRES_PORT"],
        user=values["RALPH_RESPONDER_POSTGRES_USER"],
        password=values["RALPH_RESPONDER_POSTGRES_PASSWORD"],
        dbname=values["RALPH_RESPONDER_POSTGRES_DB"],
    )


def lookup_durable_fire(connection_factory: Callable[[], Any], alert_event_id: str) -> AlertFire | None:
    """Read exactly one pre-existing durable fire without accepting prose input."""
    sql = "SELECT id, fired_at, payload FROM alert_fires WHERE payload->>'alert_event_id' = %s ORDER BY id ASC LIMIT 2"
    with connection_factory() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (alert_event_id,))
            rows = cur.fetchall()
    if len(rows) > 1:
        raise ResponderServiceShapeError("durable alert event identity is ambiguous")
    if not rows:
        return None
    row = tuple(rows[0])
    if len(row) != 3 or type(row[0]) is not int:
        raise ResponderServiceShapeError("durable alert fire has invalid shape")
    return AlertFire(row[0], row[1], row[2])


def consume_buzz(connection_factory: Callable[[], Any]) -> BuzzConsumerReport:
    """Consume trusted Buzz through the existing immediate-intake seam.

    A ``None`` config means Buzz intake is retired on this host; the cycle
    records the disabled state and keeps its database work live.
    """
    config = load_responder_buzz_config()
    if config is None:
        return BuzzConsumerReport(state="disabled")
    store = PostgresIncidentStore(connection_factory)
    runner = MonitoringOnlyRunner(_forbidden_adapters(store))
    return consume_trusted_buzz(
        config,
        lookup_fire=lambda alert_event_id: lookup_durable_fire(connection_factory, alert_event_id),
        intake_immediately=runner.intake_immediately,
    )


def collect_candidates(connection_factory: Callable[[], Any], limit: int) -> list[Candidate]:
    """Read the bounded latest-attempt candidate set without reshaping it."""
    with connection_factory() as conn:
        with conn.cursor() as cur:
            cur.execute(CANDIDATES_SQL, (list(_SUPPORTED_REMEDIATION_CLASSES), limit))
            rows = cur.fetchall()
    candidates: list[Candidate] = []
    for row in rows:
        materialized = tuple(row)
        if len(materialized) != 3:
            raise ResponderServiceShapeError("candidate row has unexpected columns")
        incident_id = _canonical_incident_id(materialized[0])
        alert_type = materialized[1]
        if not isinstance(alert_type, str) or not alert_type:
            raise ResponderServiceShapeError("alert_type must be a non-empty string")
        candidates.append(Candidate(incident_id, alert_type, _details_mapping(materialized[2])))
    return candidates


def reconstruct_proposal(candidate: Candidate) -> RemediationProposal:
    """Require persisted evidence to equal a fresh canonical dispatch result."""
    details = candidate.details
    source_class = details.get("source_remediation_class")
    proposal_shape = details.get("proposal")
    if not isinstance(source_class, str) or not isinstance(proposal_shape, Mapping):
        raise ResponderServiceShapeError("proposal source shape is invalid")
    scope = proposal_shape.get("affected_scope")
    if not isinstance(scope, Mapping):
        raise ResponderServiceShapeError("proposal affected_scope must be an object")
    result = dispatch_remediation(
        RemediationRequest(candidate.incident_id, candidate.alert_type, source_class, scope)
    )
    if result.disposition is not Disposition.PROPOSED or result.proposal is None:
        raise ResponderServiceShapeError("proposal is not authorized by canonical dispatch")
    if _canonical_json(details) != _canonical_json(result.as_details()):
        raise ResponderServiceShapeError("persisted proposal is not canonical")
    return result.proposal


def _evidence_payload(evidence: list[ResponderCycleEvidence], buzz: BuzzConsumerReport) -> dict[str, Any]:
    return {
        "activation_mode": ACTIVATION_MODE,
        "buzz": {
            "accepted_count": buzz.accepted_count,
            "events_seen": buzz.events_seen,
            "pages": buzz.pages,
            "rejected_count": buzz.rejected_count,
            "would_execute": False,
        },
        "count": len(evidence),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "would_execute": False,
        "cycles": [item.as_dict() for item in evidence],
    }


def run(
    connection_factory: Callable[[], Any],
    limit: int = DEFAULT_LIMIT,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> list[ResponderCycleEvidence]:
    """Validate all rows before acquiring any monitoring-only lease."""
    validate_limit(limit)
    validate_ttl_seconds(ttl_seconds)
    candidates = collect_candidates(connection_factory, limit)
    proposals = [(candidate.incident_id, reconstruct_proposal(candidate)) for candidate in candidates]
    coordinator = MonitoringOnlyResponderCoordinator(IncidentLeaseCoordinator(connection_factory))
    evidence: list[ResponderCycleEvidence] = []
    for incident_id, proposal in proposals:
        cycle = coordinator.coordinate(ResponderCycleRequest(
            proposal=proposal,
            owner_id=OWNER_ID,
            ttl_seconds=ttl_seconds,
        ))
        if (
            cycle.activation_mode != ACTIVATION_MODE
            or cycle.incident_id != incident_id
            or cycle.would_execute is not False
            or cycle.denial_reason not in (None, "lease_not_acquired")
        ):
            raise RuntimeError("lease coordination returned invalid evidence")
        evidence.append(cycle)
    return evidence


def _print_payload(payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise ResponderServiceShapeError("evidence exceeds journal bound")
    print(encoded)


def _provider_available_from_environment() -> bool | None:
    """Read one bounded owner-only host-local provider state; failure is unknown."""
    path = os.environ.get("RALPH_RESPONDER_PROVIDER_STATE_FILE", "")
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            return None
        raw = os.read(descriptor, 65)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if not raw or len(raw) > 64:
        return None
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    return {
        "available": True,
        "unavailable": False,
        "unknown": None,
    }.get(value)


def main(
    argv: list[str] | None = None, *, connection_factory: Callable[[], Any] | None = None
) -> int:
    parser = argparse.ArgumentParser(description="Emit monitoring-only responder lease evidence")
    parser.add_argument("--limit", default=str(DEFAULT_LIMIT))
    parser.add_argument("--ttl-seconds", default=str(DEFAULT_TTL_SECONDS))
    args = parser.parse_args(argv)
    try:
        limit = int(args.limit)
        ttl_seconds = int(args.ttl_seconds)
        factory = connection_factory if connection_factory is not None else _responder_db_connect
        control_config = load_control_plane_config()
        buzz_config = load_responder_buzz_config()
        evidence = MonitoringControlPlane(factory, control_config).run(
            buzz_config=buzz_config,
            consume_buzz=consume_buzz,
            run_responder=run,
            limit=limit,
            ttl_seconds=ttl_seconds,
            provider_available=_provider_available_from_environment(),
            now=lambda: datetime.now(timezone.utc).timestamp(),
        )
        print(render_evidence(evidence))
        return 0
    except (ResponderServiceShapeError, ControlPlaneConfigurationError, ControlPlaneStateError):
        print(json.dumps({"activation_mode": ACTIVATION_MODE, "error": "shape_failure", "would_execute": False}, sort_keys=True))
        return 2
    except ValueError:
        print(json.dumps({"activation_mode": ACTIVATION_MODE, "error": "validation_failure", "would_execute": False}, sort_keys=True))
        return 2
    except Exception:
        print(json.dumps({"activation_mode": ACTIVATION_MODE, "error": "database_failure", "would_execute": False}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
