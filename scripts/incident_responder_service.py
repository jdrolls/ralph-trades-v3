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
import signal
import stat
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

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

# #1877: the responder reaches the money-path Postgres over Tailscale. A path
# flap used to stall a tick unboundedly until systemd's TimeoutStartSec=55
# SIGTERMed it. Every DB wait is now bounded: TCP connect, a dead peer
# (keepalives: 5s idle + 3 x 2s probes), unacknowledged sends (TCP user
# timeout), statements, row locks, and idle transactions.
DB_CONNECT_TIMEOUT_SECONDS = 10
DB_KEEPALIVES = 1
DB_KEEPALIVES_IDLE_SECONDS = 5
DB_KEEPALIVES_INTERVAL_SECONDS = 2
DB_KEEPALIVES_COUNT = 3
DB_TCP_USER_TIMEOUT_MS = 15_000
DB_STATEMENT_TIMEOUT_MS = 15_000
DB_LOCK_TIMEOUT_MS = 5_000
DB_IDLE_IN_TRANSACTION_TIMEOUT_MS = 30_000
DB_SESSION_OPTIONS = (
    f"-c statement_timeout={DB_STATEMENT_TIMEOUT_MS}"
    f" -c lock_timeout={DB_LOCK_TIMEOUT_MS}"
    f" -c idle_in_transaction_session_timeout={DB_IDLE_IN_TRANSACTION_TIMEOUT_MS}"
)
# Whole-cycle wall clock, well under the unit's TimeoutStartSec=55, so a stall
# ends as a classified exit rather than a systemd SIGTERM.
RUN_DEADLINE_SECONDS = 40
# EX_TEMPFAIL: the unit declares SuccessExitStatus=75, so a short DB blip is a
# non-paging tick. TEMPFAIL_ESCALATION_THRESHOLD consecutive transient ticks
# (~66s at the 11s cadence) fail the unit so a sustained outage still pages.
EX_TEMPFAIL = 75
TEMPFAIL_ESCALATION_THRESHOLD = 6
TEMPFAIL_STATE_ENVIRONMENT = "RALPH_RESPONDER_TEMPFAIL_STATE_FILE"
_MAX_TEMPFAIL_STATE_BYTES = 32
_MAX_TEMPFAIL_STREAK = 1_000_000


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


class ResponderDeadlineExceeded(BaseException):
    """The cycle overran RUN_DEADLINE_SECONDS (#1877).

    Deliberately a BaseException: the lease coordinator wraps ``acquire`` in a
    broad ``except Exception`` that would otherwise absorb the deadline and let
    the stalled cycle continue to the next proposal.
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
        connect_timeout=DB_CONNECT_TIMEOUT_SECONDS,
        keepalives=DB_KEEPALIVES,
        keepalives_idle=DB_KEEPALIVES_IDLE_SECONDS,
        keepalives_interval=DB_KEEPALIVES_INTERVAL_SECONDS,
        keepalives_count=DB_KEEPALIVES_COUNT,
        tcp_user_timeout=DB_TCP_USER_TIMEOUT_MS,
        options=DB_SESSION_OPTIONS,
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


class _TransientRecordingLease:
    """Lease capability that remembers a transient DB error from ``acquire`` (#1877).

    ``MonitoringOnlyResponderCoordinator`` deliberately converts any acquire
    exception into a ``lease_capability_failure`` denial. Without this, a
    Tailscale drop during lease acquisition would bypass the tempfail streak
    and page on the first tick. Non-transient errors are not recorded, so
    they still fail loud as invalid evidence.
    """

    def __init__(self, inner: IncidentLeaseCoordinator):
        self._inner = inner
        self._transient: BaseException | None = None

    def acquire(self, incident_id: Any, owner_id: str, ttl_seconds: int) -> Any:
        self._transient = None
        try:
            return self._inner.acquire(incident_id, owner_id, ttl_seconds)
        except _transient_database_errors() as exc:
            self._transient = exc
            raise

    def raise_recorded_transient(self) -> None:
        if self._transient is not None:
            raise self._transient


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
    lease_capability = _TransientRecordingLease(IncidentLeaseCoordinator(connection_factory))
    coordinator = MonitoringOnlyResponderCoordinator(lease_capability)
    evidence: list[ResponderCycleEvidence] = []
    for incident_id, proposal in proposals:
        cycle = coordinator.coordinate(ResponderCycleRequest(
            proposal=proposal,
            owner_id=OWNER_ID,
            ttl_seconds=ttl_seconds,
        ))
        if cycle.denial_reason == "lease_capability_failure":
            # #1877: the coordinator folds every acquire error into one
            # denial; surface a transient DB error so main() can classify it.
            lease_capability.raise_recorded_transient()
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


def _transient_database_errors() -> tuple[type[BaseException], ...]:
    """Exceptions meaning the database was briefly unreachable, not wrong (#1877).

    ``psycopg2.OperationalError`` covers connect timeout/refusal, a server that
    closed the connection, and statement/lock timeout cancellations
    (``QueryCanceled`` and ``LockNotAvailable`` subclass it).
    """
    try:
        import psycopg2

        operational = psycopg2.OperationalError
    except (ImportError, AttributeError):
        return (ResponderDeadlineExceeded,)
    if not (isinstance(operational, type) and issubclass(operational, BaseException)):
        return (ResponderDeadlineExceeded,)
    return (operational, ResponderDeadlineExceeded)


def _raise_deadline(_signum: int, _frame: Any) -> None:
    raise ResponderDeadlineExceeded(f"responder cycle exceeded {RUN_DEADLINE_SECONDS}s")


def _tempfail_state_path() -> str | None:
    path = os.environ.get(TEMPFAIL_STATE_ENVIRONMENT, "")
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return None
    return path


def _read_tempfail_streak(path: str) -> int:
    """Defensive read: absent, unreadable, or malformed state counts as zero."""
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return 0
    try:
        raw = os.read(descriptor, _MAX_TEMPFAIL_STATE_BYTES + 1)
    except OSError:
        return 0
    finally:
        os.close(descriptor)
    if not raw or len(raw) > _MAX_TEMPFAIL_STATE_BYTES:
        return 0
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return 0
    if not text.isdigit():
        return 0
    return min(int(text), _MAX_TEMPFAIL_STREAK)


def _write_tempfail_streak(path: str, count: int) -> bool:
    """Atomically persist the streak; any failure reports False, never raises."""
    temporary = f"{path}.{os.getpid()}.tmp"
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(descriptor, f"{count}\n".encode("ascii"))
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return False
    return True


def _reset_tempfail_streak() -> None:
    path = _tempfail_state_path()
    if path is None:
        return
    try:
        os.unlink(path)
    except OSError:
        # A stale count can only escalate a later blip sooner: fail toward alerting.
        pass


def _transient_failure_exit() -> int:
    """EX_TEMPFAIL for a short blip; fail the unit once the streak persists.

    Without a usable absolute state file the streak cannot be tracked, so the
    runner keeps its pre-#1877 fail-loud exit of 1.
    """
    path = _tempfail_state_path()
    streak: int | None = None
    if path is not None:
        candidate = min(_read_tempfail_streak(path) + 1, _MAX_TEMPFAIL_STREAK)
        if _write_tempfail_streak(path, candidate):
            streak = candidate
    if streak is None:
        error, code = "database_unavailable", 1
    elif streak >= TEMPFAIL_ESCALATION_THRESHOLD:
        error, code = "database_unavailable_persistent", 1
    else:
        error, code = "database_unavailable", EX_TEMPFAIL
    print(json.dumps({"activation_mode": ACTIVATION_MODE, "error": error, "would_execute": False}, sort_keys=True))
    return code


def main(
    argv: list[str] | None = None, *, connection_factory: Callable[[], Any] | None = None
) -> int:
    parser = argparse.ArgumentParser(description="Emit monitoring-only responder lease evidence")
    parser.add_argument("--limit", default=str(DEFAULT_LIMIT))
    parser.add_argument("--ttl-seconds", default=str(DEFAULT_TTL_SECONDS))
    args = parser.parse_args(argv)
    transient_errors = _transient_database_errors()
    previous_alarm_handler = signal.signal(signal.SIGALRM, _raise_deadline)
    signal.setitimer(signal.ITIMER_REAL, RUN_DEADLINE_SECONDS)
    try:
        try:
            limit = int(args.limit)
            ttl_seconds = int(args.ttl_seconds)
            factory = connection_factory if connection_factory is not None else _responder_db_connect
            control_config = load_control_plane_config()
            evidence = MonitoringControlPlane(factory, control_config).run(
                run_responder=run,
                limit=limit,
                ttl_seconds=ttl_seconds,
                provider_available=_provider_available_from_environment(),
            )
            rendered = render_evidence(evidence)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm_handler)
        print(rendered)
        _reset_tempfail_streak()
        return 0
    except transient_errors:
        return _transient_failure_exit()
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
