#!/usr/bin/env python3
"""Deterministic, monitoring-only containment candidate evaluator.

This module reads incident lifecycle state and emits immutable
``would_contain`` decisions for incidents that are overdue and backed by the
latest monitoring-only ``remediation-contract-v1`` proposal. It is a read-only
control-plane projection: it issues only ``SELECT`` queries, performs no data
mutation, performs no lease coordination, and invokes no operational client or
adapter of any kind (#1584 monitoring-only slice).
"""
from __future__ import annotations

import argparse
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from incident_remediation import OrderedStep, RemediationClass, StepKind

CONTRACT_VERSION = "remediation-contract-v1"
DECISION_NAMESPACE_QUALIFIER = "ralph:would_contain:v1"
MIN_LIMIT = 1
MAX_LIMIT = 10_000
DEFAULT_LIMIT = 100

# Derived from the canonical remediation enum so the read predicate cannot
# drift from the set of recognized remediation classes.
_SUPPORTED_REMEDIATION_CLASSES: tuple[str, ...] = tuple(
    remediation_class.value for remediation_class in RemediationClass
)


# One read-only query selects every eligible candidate. The eligibility
# predicate mirrors ``IncidentLeaseCoordinator.acquire``: the latest
# monitoring-only attempt must be ``proposed`` with a valid nested
# remediation-contract-v1 proposal, and the incident must be open,
# actionable, monitoring_only, and past its SLA according to PostgreSQL wall
# clock time. A LEFT JOIN excludes any incident that still holds an active,
# unexpired ownership lease; expired leases do not match the join and
# therefore do not suppress a candidate. The latest-attempt subquery uses
# ``ORDER BY proposed_at DESC, attempt_id DESC LIMIT 1`` so a newer
# suppressed or malformed attempt makes the incident ineligible even if an
# older attempt was valid. Ordering and the bound are deterministic.
CANDIDATES_SQL = """
SELECT
    i.incident_id,
    i.sla_due_at,
    EXTRACT(EPOCH FROM (clock_timestamp() - i.sla_due_at))::float8 AS overdue_seconds,
    latest.details
FROM incidents i
CROSS JOIN LATERAL (
    SELECT attempt_state, details
    FROM remediation_attempts
    WHERE incident_id = i.incident_id
      AND activation_mode = 'monitoring_only'
    ORDER BY proposed_at DESC, attempt_id DESC
    LIMIT 1
) AS latest
LEFT JOIN incident_ownership_leases l
    ON l.incident_id = i.incident_id
   AND l.lease_state = 'active'
   AND l.expires_at > clock_timestamp()
WHERE i.lifecycle_state = 'open'
  AND i.classification = 'actionable'
  AND i.activation_mode = 'monitoring_only'
  AND i.sla_due_at <= clock_timestamp()
  AND latest.attempt_state = 'proposed'
  AND jsonb_typeof(latest.details) = 'object'
  AND latest.details->>'contract_version' = 'remediation-contract-v1'
  AND latest.details->>'disposition' = 'proposed'
  AND latest.details->>'source_remediation_class' = ANY(%s)
  AND jsonb_typeof(latest.details->'proposal') = 'object'
  AND latest.details->'proposal'->>'remediation_class' = latest.details->>'source_remediation_class'
  AND COALESCE(latest.details->'proposal'->>'idempotency_key', '') <> ''
  AND l.lease_id IS NULL
ORDER BY i.sla_due_at ASC, i.incident_id ASC
LIMIT %s
"""


class WatchdogShapeError(Exception):
    """A candidate row did not match the expected immutable decision shape."""


@dataclass(frozen=True)
class WouldContainDecision:
    """A deterministic, immutable would_contain decision for one incident."""

    incident_id: uuid.UUID
    remediation_class: str
    affected_scope: dict[str, str]
    proposal_idempotency_key: str
    scoped_containment_step: OrderedStep | None
    sla_due_at: datetime
    overdue_seconds: float
    decision_id: uuid.UUID

    def as_evidence(self) -> dict[str, Any]:
        return {
            "activation_mode": "monitoring_only",
            "incident_id": str(self.incident_id),
            "remediation_class": self.remediation_class,
            "affected_scope": dict(self.affected_scope),
            "proposal_idempotency_key": self.proposal_idempotency_key,
            "scoped_containment_step": _step_to_evidence(self.scoped_containment_step),
            "sla_due_at": _datetime_to_evidence(self.sla_due_at),
            "overdue_seconds": self.overdue_seconds,
            "decision_id": str(self.decision_id),
            "would_execute": False,
        }


# --- shape coercion helpers -------------------------------------------------


def _coerce_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except (ValueError, AttributeError) as exc:
            raise WatchdogShapeError("incident_id is not a UUID") from exc
    raise WatchdogShapeError("incident_id is not a UUID")


def _coerce_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise WatchdogShapeError("sla_due_at is not a datetime") from exc
    raise WatchdogShapeError("sla_due_at is not a datetime")


def _coerce_overdue(value: Any) -> float:
    if isinstance(value, bool):
        raise WatchdogShapeError("overdue_seconds is not numeric")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise WatchdogShapeError("overdue_seconds is not numeric") from exc


def _coerce_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise WatchdogShapeError(f"{name} is not valid JSON") from exc
    if not isinstance(value, Mapping):
        raise WatchdogShapeError(f"{name} must be an object")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise WatchdogShapeError(f"{name} must be a non-empty string")
    return value


def _coerce_remediation_class(value: Any) -> str:
    if isinstance(value, RemediationClass):
        return value.value
    if isinstance(value, str):
        return value
    raise WatchdogShapeError("proposal.remediation_class must be a string")


def _require_scope(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise WatchdogShapeError("affected_scope must be an object")
    scope: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise WatchdogShapeError("affected_scope keys and values must be strings")
        scope[key] = item
    return scope


def _parse_ordered_step(step: Mapping[str, Any]) -> OrderedStep:
    ordinal = step.get("ordinal")
    if isinstance(ordinal, bool) or not isinstance(ordinal, int):
        raise WatchdogShapeError("step.ordinal must be an integer")
    kind_raw = step.get("kind")
    if isinstance(kind_raw, StepKind):
        kind = kind_raw
    elif isinstance(kind_raw, str):
        try:
            kind = StepKind(kind_raw)
        except ValueError as exc:
            raise WatchdogShapeError("step.kind is not a recognized StepKind") from exc
    else:
        raise WatchdogShapeError("step.kind must be a string")
    idempotency_key = step.get("idempotency_key")
    if not isinstance(idempotency_key, str) or not idempotency_key:
        raise WatchdogShapeError("step.idempotency_key must be a non-empty string")
    intention = step.get("intention")
    if not isinstance(intention, str):
        raise WatchdogShapeError("step.intention must be a string")
    safety = step.get("safety_constraints")
    if not isinstance(safety, (list, tuple)):
        raise WatchdogShapeError("step.safety_constraints must be a list")
    constraints = tuple(safety)
    if not all(isinstance(constraint, str) for constraint in constraints):
        raise WatchdogShapeError("step.safety_constraints must be strings")
    return OrderedStep(ordinal, kind, idempotency_key, intention, constraints)


def _select_scoped_containment_step(steps: Any) -> OrderedStep | None:
    # as_details()/asdict() keeps steps as a tuple in memory, while the
    # JSONB round trip returns a list; both are ordered, read-only shapes.
    if not isinstance(steps, (list, tuple)):
        raise WatchdogShapeError("proposal.steps must be a list")
    for step in steps:
        if not isinstance(step, Mapping):
            raise WatchdogShapeError("each step must be an object")
        kind_raw = step.get("kind")
        kind_value = kind_raw.value if isinstance(kind_raw, StepKind) else kind_raw
        if kind_value == StepKind.SCOPED_CONTAINMENT.value:
            return _parse_ordered_step(step)
    return None


def _step_to_evidence(step: OrderedStep | None) -> dict[str, Any] | None:
    if step is None:
        return None
    return {
        "ordinal": step.ordinal,
        "kind": step.kind.value if isinstance(step.kind, StepKind) else step.kind,
        "idempotency_key": step.idempotency_key,
        "intention": step.intention,
        "safety_constraints": list(step.safety_constraints),
    }


def _datetime_to_evidence(value: datetime) -> str:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).isoformat()
    return value.isoformat()


# --- public read/evaluate API -----------------------------------------------


def validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if not MIN_LIMIT <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between {MIN_LIMIT} and {MAX_LIMIT}")


def collect_candidates(
    connection_factory: Callable[[], Any], limit: int
) -> list[tuple[Any, ...]]:
    """Execute the read query and return its raw candidate rows."""
    with connection_factory() as conn:
        with conn.cursor() as cur:
            cur.execute(CANDIDATES_SQL, (list(_SUPPORTED_REMEDIATION_CLASSES), limit))
            rows = cur.fetchall()
    return [tuple(row) for row in rows]


def build_decisions(rows: Iterable[tuple[Any, ...]]) -> list[WouldContainDecision]:
    """Map raw candidate rows into deterministic would_contain decisions.

    The read query already enforces eligibility; this layer defends the
    decision shape and fails closed with :class:`WatchdogShapeError` if a row
    does not carry the canonical proposal evidence.
    """
    decisions: list[WouldContainDecision] = []
    for row in rows:
        materialized = tuple(row)
        if len(materialized) < 4:
            raise WatchdogShapeError("candidate row is missing required columns")
        incident_id = _coerce_uuid(materialized[0])
        sla_due_at = _coerce_datetime(materialized[1])
        overdue_seconds = _coerce_overdue(materialized[2])
        details = _coerce_mapping(materialized[3], "details")
        proposal = _coerce_mapping(details.get("proposal"), "proposal")
        remediation_class = _require_str(
            details.get("source_remediation_class"), "source_remediation_class"
        )
        proposal_class = _coerce_remediation_class(proposal.get("remediation_class"))
        if proposal_class != remediation_class:
            raise WatchdogShapeError(
                "proposal.remediation_class does not match source_remediation_class"
            )
        idempotency_key = _require_str(
            proposal.get("idempotency_key"), "proposal.idempotency_key"
        )
        affected_scope = _require_scope(proposal.get("affected_scope"))
        scoped_step = _select_scoped_containment_step(proposal.get("steps"))
        decision_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{DECISION_NAMESPACE_QUALIFIER}:{incident_id}:{remediation_class}:{idempotency_key}",
        )
        decisions.append(
            WouldContainDecision(
                incident_id=incident_id,
                remediation_class=remediation_class,
                affected_scope=affected_scope,
                proposal_idempotency_key=idempotency_key,
                scoped_containment_step=scoped_step,
                sla_due_at=sla_due_at,
                overdue_seconds=overdue_seconds,
                decision_id=decision_id,
            )
        )
    return decisions


def run(
    connection_factory: Callable[[], Any], limit: int = DEFAULT_LIMIT
) -> list[WouldContainDecision]:
    """Validate the bound, read candidates, and build decisions."""
    validate_limit(limit)
    rows = collect_candidates(connection_factory, limit)
    return build_decisions(rows)


def prove_select_only() -> None:
    """Static proof that the sole constructed statement is a bounded read query."""
    assert CANDIDATES_SQL.lstrip().upper().startswith(("SELECT", "WITH"))
    assert "clock_timestamp()" in CANDIDATES_SQL
    assert " ORDER BY " in CANDIDATES_SQL
    assert " LIMIT " in CANDIDATES_SQL


def _db_connect() -> Any:
    import os

    import psycopg2  # type: ignore

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def main(
    argv: list[str] | None = None, *, connection_factory: Callable[[], Any] | None = None
) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Emit deterministic would_contain decisions for overdue "
            "monitoring-only incidents"
        )
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    factory = connection_factory if connection_factory is not None else _db_connect
    try:
        decisions = run(factory, args.limit)
    except WatchdogShapeError as exc:
        print(json.dumps({"error": "shape_failure", "detail": str(exc)}, sort_keys=True))
        return 2
    except ValueError as exc:
        print(json.dumps({"error": "validation_failure", "detail": str(exc)}, sort_keys=True))
        return 2
    except Exception as exc:  # DB or connection failures fail loud.
        print(json.dumps({"error": "database_failure", "detail": type(exc).__name__}, sort_keys=True))
        return 1
    payload = {
        "decisions": [decision.as_evidence() for decision in decisions],
        "count": len(decisions),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
