#!/usr/bin/env python3
"""Monitoring-only incident intake for validated ``alert_fires`` envelopes.

This observer is deliberately a database control-plane projection. It neither
imports nor invokes notification, model, SSH/service, broker, Windows, copier,
GitHub, or deployment clients. #1315 remains open, so alert_fires intake is not
presented as complete direct money-path coverage.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from alert_envelope import (  # noqa: E402
    MONITORING_MODE,
    SCHEMA_VERSION,
    sanitize_and_parse_alert_envelope,
)
from incident_remediation import (  # noqa: E402
    RemediationRequest,
    RemediationResult,
    dispatch_remediation,
)

CHECKPOINT_NAME = "monitoring_only_alert_fires_v1"


@dataclass(frozen=True)
class AlertFire:
    """The only alert_fires fields intake trusts; it never reads message prose."""

    fire_id: int
    fired_at: datetime
    payload: Any


@dataclass(frozen=True)
class ValidatedEnvelope:
    """Sanitized envelope plus its already-parsed occurrence timestamp."""

    envelope: dict[str, Any]
    occurred_at: datetime


@dataclass(frozen=True)
class IntakeDecision:
    classification: str
    route: str
    sla_minutes: float


@dataclass(frozen=True)
class IncidentIdentity:
    """Canonical IDs shared by dispatch and persistence for one v1 envelope."""

    incident_id: uuid.UUID
    observation_id: uuid.UUID
    event_id: uuid.UUID


@dataclass(frozen=True)
class PreparedIntake:
    """Validated monitoring-only state passed to the incident store."""

    fire: AlertFire
    envelope: dict[str, Any]
    decision: IntakeDecision
    occurred_at: datetime
    identity: IncidentIdentity
    remediation: RemediationResult


@dataclass(frozen=True)
class IntakeReport:
    """Audit counters for intake.

    ``accepted_count`` counts valid envelopes accepted into incident evidence,
    regardless of whether their requested remediation is later proposed or
    suppressed. Suppressed requests remain durable evidence by design.
    """

    scanned_count: int = 0
    accepted_count: int = 0
    legacy_unprocessable_count: int = 0
    invalid_envelope_count: int = 0


class IncidentStore(Protocol):
    """The sole capability granted to the monitoring-only runner."""

    def iter_alert_fires(self, *, after_id: int | None, limit: int) -> Iterable[AlertFire]: ...

    def replay_from_checkpoint(self, *, limit: int) -> IntakeReport: ...

    def ingest_envelope(self, intake: PreparedIntake) -> None: ...

    def record_intake_run(self, started_at: datetime, completed_at: datetime, report: IntakeReport) -> None: ...


class PostgreSQLAdapter(IncidentStore, Protocol):
    """PostgreSQL persistence capability for the incident lifecycle."""


class BuzzAdapter(Protocol):
    def publish(self, message: str) -> None: ...


class SSHServiceAdapter(Protocol):
    def run_service_command(self, host: str, command: str) -> str: ...


class BrokerAdapter(Protocol):
    def submit(self, request: dict[str, Any]) -> str: ...


class WindowsAdapter(Protocol):
    def invoke(self, command: str) -> str: ...


class CopierAdapter(Protocol):
    def reconcile(self, scope: dict[str, Any]) -> None: ...


class GitHubAdapter(Protocol):
    def create_issue(self, title: str, body: str) -> str: ...


class DeployAdapter(Protocol):
    def deploy(self, target: str) -> None: ...


class ForbiddenOperationalAdapter:
    """Scenario fake: any operational call is an immediate test failure."""

    def __init__(self, adapter_name: str):
        self.adapter_name = adapter_name

    def __getattr__(self, method: str):
        def forbidden(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError(f"monitoring-only observer invoked {self.adapter_name}.{method}")

        return forbidden


@dataclass(frozen=True)
class ScenarioAdapters:
    """Highest-level seam; runner receives all capabilities but uses only store."""

    incident_store: PostgreSQLAdapter
    buzz: BuzzAdapter
    ssh_services: SSHServiceAdapter
    broker: BrokerAdapter
    windows: WindowsAdapter
    copier: CopierAdapter
    github: GitHubAdapter
    deploy: DeployAdapter


# Explicit alert-type mapping is intentionally conservative. It is the only
# classifier: neither message text nor affected_scope prose is inferred.
DECISIONS: dict[str, IntakeDecision] = {
    # Existing alert producers: cache coverage, funded-account snapshots,
    # dark-follower liveness, and the live executor heartbeat.
    "active_instrument_cache_unhealthy": IntakeDecision("actionable", "investigate_data", 15),
    "account_snapshot_liveness": IntakeDecision("actionable", "investigate_liveness", 15),
    "dark_follower_liveness": IntakeDecision("actionable", "investigate_liveness", 30),
    "dark_follower_liveness_critical": IntakeDecision("actionable", "investigate_liveness", 15),
    "ralph_live_heartbeat_alert": IntakeDecision("actionable", "investigate_liveness", 15),
    # Dedicated remediation-capable alert types and their monitoring SLAs.
    "ninjatrader_unhealthy": IntakeDecision("actionable", "investigate_liveness", 1.5),
    "stale_tick_detected": IntakeDecision("actionable", "investigate_data", 1),
    "copier_follower_unarmed": IntakeDecision("actionable", "investigate_liveness", 0.5),
    "failed_order": IntakeDecision("actionable", "investigate_liveness", 0.5),
    "failed_close": IntakeDecision("actionable", "investigate_liveness", 0.25),
    "daily_digest": IntakeDecision("informational", "observe_only", 240),
    # Historical alert_fires success producer; it is a machine type, not an
    # invented interpretation of human prose.
    "archetype_verify_completed": IntakeDecision("self_healed", "observe_only", 60),
}
UNKNOWN_DECISION = IntakeDecision("unknown", "review_operator", 240)


def classify_alert(alert_type: str) -> IntakeDecision:
    """Classify known machine alert types; all other types stay explicit unknown."""
    return DECISIONS.get(alert_type, UNKNOWN_DECISION)


def _as_envelope(payload: Any) -> ValidatedEnvelope | None:
    """Return a sanitized, validated monitoring-only envelope, otherwise None."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if not isinstance(payload, dict):
        return None
    try:
        # Sanitization validates the complete canonical envelope before its
        # details can reach the incident projection. Keep its parsed timestamp
        # with the envelope so ingestion cannot introduce a replay-stalling
        # timestamp parse after the validation boundary.
        sanitized, occurred_at = sanitize_and_parse_alert_envelope(payload)
        # A validated envelope is durable intake state, not a view of a
        # caller-owned payload. Canonical JSON round-tripping also verifies it
        # can safely become the JSONB evidence persisted by PreparedIntake.
        detached = json.loads(json.dumps(sanitized, sort_keys=True, separators=(",", ":"), allow_nan=False))
    except (TypeError, ValueError, OverflowError, json.JSONDecodeError):
        return None
    if detached["schema_version"] != SCHEMA_VERSION or detached["mode"] != MONITORING_MODE:
        return None
    return ValidatedEnvelope(detached, occurred_at)


def calculate_incident_identity(envelope: dict[str, Any]) -> IncidentIdentity:
    """Calculate the single identity source used by remediation and storage."""
    event_id = uuid.UUID(envelope["alert_event_id"])
    return IncidentIdentity(
        incident_id=uuid.uuid5(
            uuid.NAMESPACE_URL, f"ralph:incident:v1:{envelope['alert_type']}:{envelope['dedup_key']}"
        ),
        observation_id=uuid.uuid5(uuid.NAMESPACE_URL, f"ralph:observation:v1:{event_id}"),
        event_id=event_id,
    )


def is_legacy_pre_envelope(payload: Any) -> bool:
    """A legacy row has no v1 event identity and is never parsed from prose."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return True
    return not isinstance(payload, dict) or "alert_event_id" not in payload


def _report_for_fires(
    fires: Iterable[AlertFire],
    ingest: Callable[[PreparedIntake], None],
) -> IntakeReport:
    """Validate and project fires without inferring anything from legacy prose."""
    scanned = accepted = legacy = invalid = 0
    for fire in fires:
        scanned += 1
        envelope = _as_envelope(fire.payload)
        if envelope is None:
            if is_legacy_pre_envelope(fire.payload):
                legacy += 1
            else:
                invalid += 1
            continue
        identity = calculate_incident_identity(envelope.envelope)
        remediation = dispatch_remediation(
            RemediationRequest(
                incident_id=str(identity.incident_id),
                alert_type=envelope.envelope["alert_type"],
                remediation_class=envelope.envelope["remediation_class"],
                affected_scope=envelope.envelope["affected_scope"],
            )
        )
        ingest(
            PreparedIntake(
                fire=fire,
                envelope=envelope.envelope,
                decision=classify_alert(envelope.envelope["alert_type"]),
                occurred_at=envelope.occurred_at,
                identity=identity,
                remediation=remediation,
            )
        )
        accepted += 1
    return IntakeReport(scanned, accepted, legacy, invalid)


class MonitoringOnlyRunner:
    """Runs intake through IncidentStore only; operational adapters are inert."""

    def __init__(self, adapters: ScenarioAdapters):
        self._store = adapters.incident_store

    def run(self, *, after_id: int | None = None, limit: int = 500) -> IntakeReport:
        if limit < 1 or limit > 10_000:
            raise ValueError("limit must be between 1 and 10000")
        if after_id is None:
            # The store atomically holds the singleton cursor while it ingests
            # and advances it. A failed transaction leaves both unchanged.
            return self._store.replay_from_checkpoint(limit=limit)
        started_at = datetime.now(timezone.utc)
        report = _report_for_fires(
            self._store.iter_alert_fires(after_id=after_id, limit=limit), self._store.ingest_envelope
        )
        self._store.record_intake_run(started_at, datetime.now(timezone.utc), report)
        return report

    def intake_immediately(self, fire: AlertFire) -> IntakeReport:
        """Immediate intake seam for a known persisted AlertFire/envelope.

        This intentionally does not move the recovery checkpoint: a later
        checkpoint replay of the same durable row is safe and idempotent.
        """
        started_at = datetime.now(timezone.utc)
        report = _report_for_fires((fire,), self._store.ingest_envelope)
        self._store.record_intake_run(started_at, datetime.now(timezone.utc), report)
        return report


class PostgresIncidentStore:
    """DB-API store; checkpoint replay is one transaction under a row lock."""

    def __init__(self, connection_factory: Callable[[], Any]):
        self._connection_factory = connection_factory

    def iter_alert_fires(self, *, after_id: int | None, limit: int) -> Iterable[AlertFire]:
        sql = """
            SELECT id, fired_at, payload
            FROM alert_fires
            WHERE (%s IS NULL OR id > %s)
            ORDER BY id ASC
            LIMIT %s
        """
        with self._connection_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (after_id, after_id, limit))
                rows = cur.fetchall()
        return [AlertFire(int(row[0]), row[1], row[2]) for row in rows]

    def replay_from_checkpoint(self, *, limit: int) -> IntakeReport:
        """Ingest one ordered batch and advance its singleton cursor atomically."""
        started_at = datetime.now(timezone.utc)
        with self._connection_factory() as conn:
            with conn.cursor() as cur:
                # The row lock makes concurrent runners serialize. The INSERT
                # also makes first use race-safe without a separate migration step.
                cur.execute(
                    "INSERT INTO incident_intake_checkpoints (checkpoint_name) VALUES (%s) "
                    "ON CONFLICT (checkpoint_name) DO NOTHING",
                    (CHECKPOINT_NAME,),
                )
                cur.execute(
                    "SELECT last_alert_fire_id FROM incident_intake_checkpoints "
                    "WHERE checkpoint_name = %s FOR UPDATE",
                    (CHECKPOINT_NAME,),
                )
                checkpoint = cur.fetchone()
                if checkpoint is None:
                    raise RuntimeError("incident intake checkpoint was not created")
                after_id = checkpoint[0]
                cur.execute(
                    """
                    SELECT id, fired_at, payload
                    FROM alert_fires
                    WHERE (%s IS NULL OR id > %s)
                    ORDER BY id ASC
                    LIMIT %s
                    """,
                    (after_id, after_id, limit),
                )
                fires = [AlertFire(int(row[0]), row[1], row[2]) for row in cur.fetchall()]
                report = _report_for_fires(
                    fires,
                    lambda intake: self._ingest_envelope(cur, intake),
                )
                if fires:
                    # Every scanned row advances the cursor, including legacy
                    # and invalid rows. This executes in the same transaction as
                    # the inserts, so a failure cannot skip an unprocessed row.
                    cur.execute(
                        "UPDATE incident_intake_checkpoints SET last_alert_fire_id = %s, updated_at = now() "
                        "WHERE checkpoint_name = %s",
                        (fires[-1].fire_id, CHECKPOINT_NAME),
                    )
                self._record_intake_run(cur, started_at, datetime.now(timezone.utc), report)
                return report

    def ingest_envelope(self, intake: PreparedIntake) -> None:
        with self._connection_factory() as conn:
            with conn.cursor() as cur:
                self._ingest_envelope(cur, intake)

    def _ingest_envelope(self, cur: Any, intake: PreparedIntake) -> None:
        fire = intake.fire
        envelope = intake.envelope
        decision = intake.decision
        occurred_at = intake.occurred_at
        identity = intake.identity
        remediation = intake.remediation
        event_id = identity.event_id
        incident_id = identity.incident_id
        observation_id = identity.observation_id
        if remediation.incident_id != str(incident_id):
            raise RuntimeError("remediation result identity does not match envelope incident identity")
        sla_due_at = occurred_at + timedelta(minutes=decision.sla_minutes)
        envelope_json = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
        evidence_json = json.dumps({"alert_fire_id": fire.fire_id, "validated_schema_version": SCHEMA_VERSION})
        action_key = f"route:{event_id}"

        # The advisory lock serializes a v1 event across immediate/recovery
        # callers even if a malformed producer changes its dedup_key.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1584))", (str(event_id),))
        cur.execute(
            "SELECT 1 FROM alert_observations WHERE alert_event_id = %s OR alert_fire_id = %s",
            (str(event_id), fire.fire_id),
        )
        if cur.fetchone() is not None:
            return
        cur.execute(
            """
            INSERT INTO incidents (
                incident_id, fingerprint, alert_type, classification,
                lifecycle_state, activation_mode, hypothetical_route,
                sla_due_at, first_observed_at, last_observed_at, observation_count
            ) VALUES (%s, %s, %s, %s, 'open', 'monitoring_only', %s, %s, %s, %s, 0)
            ON CONFLICT (fingerprint) DO UPDATE SET
                last_observed_at = GREATEST(incidents.last_observed_at, EXCLUDED.last_observed_at),
                sla_due_at = LEAST(incidents.sla_due_at, EXCLUDED.sla_due_at),
                updated_at = now()
            RETURNING incident_id
            """,
            (
                str(incident_id),
                f"v1:{envelope['alert_type']}:{envelope['dedup_key']}",
                envelope["alert_type"],
                decision.classification,
                decision.route,
                sla_due_at,
                occurred_at,
                occurred_at,
            ),
        )
        persisted_incident_id = cur.fetchone()[0]
        if str(persisted_incident_id) != str(incident_id):
            raise RuntimeError("persisted incident identity does not match calculated incident identity")
        cur.execute(
            """
            INSERT INTO alert_observations (
                observation_id, incident_id, alert_fire_id, alert_event_id, observed_at, envelope, ingestion_mode, activation_mode
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, 'monitoring_only', 'monitoring_only')
            ON CONFLICT (alert_event_id) DO NOTHING
            RETURNING observation_id
            """,
            (str(observation_id), persisted_incident_id, fire.fire_id, str(event_id), occurred_at, envelope_json),
        )
        inserted = cur.fetchone()
        if inserted is None:
            return
        cur.execute("UPDATE incidents SET observation_count = observation_count + 1, updated_at = now() WHERE incident_id = %s", (persisted_incident_id,))
        cur.execute(
            """
            INSERT INTO remediation_attempts (
                attempt_id, incident_id, observation_id, route, attempt_state, activation_mode, details
            ) VALUES (%s, %s, %s, %s, %s, 'monitoring_only', %s::jsonb)
            ON CONFLICT (incident_id, observation_id) DO NOTHING
            """,
            (
                str(uuid.uuid5(uuid.NAMESPACE_URL, f"ralph:attempt:v1:{event_id}")),
                persisted_incident_id,
                inserted[0],
                decision.route,
                remediation.attempt_state,
                json.dumps(remediation.as_details(), sort_keys=True, separators=(",", ":")),
            ),
        )
        cur.execute(
            """
            INSERT INTO consequential_actions (
                action_id, incident_id, idempotency_key, action_kind, action_state, activation_mode, details
            ) VALUES (%s, %s, %s, 'route_record', 'recorded', 'monitoring_only', %s::jsonb)
            ON CONFLICT (incident_id, idempotency_key) DO NOTHING
            """,
            (str(uuid.uuid5(uuid.NAMESPACE_URL, f"ralph:action:v1:{event_id}")), persisted_incident_id,
             action_key, json.dumps({"route": decision.route, "executed": False})),
        )
        cur.execute(
            """
            INSERT INTO incident_verification_evidence (
                evidence_id, incident_id, alert_event_id, evidence_kind, verification_state, activation_mode, evidence
            ) VALUES (%s, %s, %s, 'envelope_validation', 'verified', 'monitoring_only', %s::jsonb)
            ON CONFLICT (incident_id, alert_event_id, evidence_kind) DO NOTHING
            """,
            (str(uuid.uuid5(uuid.NAMESPACE_URL, f"ralph:evidence:v1:{event_id}")), persisted_incident_id,
             str(event_id), evidence_json),
        )

    def record_intake_run(self, started_at: datetime, completed_at: datetime, report: IntakeReport) -> None:
        with self._connection_factory() as conn:
            with conn.cursor() as cur:
                self._record_intake_run(cur, started_at, completed_at, report)

    @staticmethod
    def _record_intake_run(cur: Any, started_at: datetime, completed_at: datetime, report: IntakeReport) -> None:
        cur.execute(
            """
            INSERT INTO incident_intake_runs (
                intake_run_id, started_at, completed_at, scanned_count, accepted_count,
                legacy_unprocessable_count, invalid_envelope_count, activation_mode
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'monitoring_only')
            """,
            (str(uuid.uuid4()), started_at, completed_at, report.scanned_count, report.accepted_count,
             report.legacy_unprocessable_count, report.invalid_envelope_count),
        )

def _db_connect() -> Any:
    import psycopg2  # type: ignore

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def _forbidden_adapters(store: IncidentStore) -> ScenarioAdapters:
    return ScenarioAdapters(
        incident_store=store,
        buzz=ForbiddenOperationalAdapter("buzz"),
        ssh_services=ForbiddenOperationalAdapter("ssh_services"),
        broker=ForbiddenOperationalAdapter("broker"),
        windows=ForbiddenOperationalAdapter("windows"),
        copier=ForbiddenOperationalAdapter("copier"),
        github=ForbiddenOperationalAdapter("github"),
        deploy=ForbiddenOperationalAdapter("deploy"),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay validated monitoring-only alert_fires into incident lifecycle tables")
    parser.add_argument("--after-id", type=int)
    parser.add_argument("--limit", type=int, default=500)
    args = parser.parse_args(argv)
    try:
        store = PostgresIncidentStore(_db_connect)
        report = MonitoringOnlyRunner(_forbidden_adapters(store)).run(after_id=args.after_id, limit=args.limit)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report.__dict__, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
