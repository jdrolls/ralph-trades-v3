from __future__ import annotations

import ast
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from incident_lease import (  # noqa: E402
    ClaimDisposition,
    IncidentLeaseCoordinator,
    ReleaseDisposition,
    _SUPPORTED_REMEDIATION_CLASSES,
)
from incident_remediation import RemediationClass  # noqa: E402


class MemoryCursor:
    def __init__(self, database: "MemoryDatabase"):
        self.db = database
        self.result = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=()):
        compact = " ".join(sql.split())
        self.db.executed_sql.append(compact)
        if compact.startswith("SELECT lifecycle_state"):
            self.result = (("open", "actionable", "monitoring_only"),) if self.db.incident_exists and self.db.eligible else ()
        elif compact.startswith("SELECT 1 FROM ( SELECT attempt_state, details FROM remediation_attempts"):
            self.result = ((1,),) if self.db.latest_monitoring_attempt_is_eligible() else ()
        elif compact.startswith("SELECT lease_id, owner_id, expires_at"):
            lease = self.db.active
            self.result = ((lease["id"], lease["owner"], lease["expires"]),) if lease else ()
        elif compact.startswith("SELECT expires_at <= clock_timestamp() FROM incident_ownership_leases"):
            self.result = ((self.db.active["expires"] <= self.db.now,),)
        elif compact.startswith("UPDATE incident_ownership_leases SET lease_state = 'expired'"):
            self.db.active["state"] = "expired"
            self.db.active["released"] = self.db.now
            self.db.active = None
            self.result = ()
        elif compact.startswith("UPDATE incident_ownership_leases SET expires_at"):
            self.db.active["expires"] = max(
                self.db.active["expires"],
                self.db.now + timedelta(seconds=params[0]),
            )
            self.result = ((self.db.active["expires"],),)
        elif compact.startswith("INSERT INTO incident_ownership_leases"):
            self.db.active = {"id": params[0], "owner": params[2], "expires": self.db.now + timedelta(seconds=params[3]), "state": "active", "released": None}
            self.db.history.append(self.db.active)
            self.result = ((self.db.active["expires"],),)
        elif compact.startswith("SELECT 1 FROM incidents"):
            self.result = ((1,),) if self.db.incident_exists else ()
        elif compact.startswith("SELECT owner_id, lease_state, expires_at"):
            lease = next((item for item in self.db.history if item["id"] == params[1]), None)
            self.result = ((lease["owner"], lease["state"], lease["expires"]),) if lease else ()
        elif compact.startswith("UPDATE incident_ownership_leases SET lease_state = 'released'"):
            lease = next(item for item in self.db.history if item["id"] == params[0])
            lease["state"] = "released"
            lease["released"] = self.db.now
            if self.db.active is lease:
                self.db.active = None
            self.result = ()
        else:
            raise AssertionError(f"unexpected SQL: {compact}")

    def fetchone(self):
        return self.result[0] if self.result else None


class MemoryConnection:
    def __init__(self, database):
        self.database = database

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return MemoryCursor(self.database)


class MemoryDatabase:
    def __init__(self):
        self.now = datetime(2026, 8, 13, tzinfo=timezone.utc)
        self.incident_exists = True
        self.eligible = True
        self.proposal = True
        self.remediation_attempts = []
        self.executed_sql = []
        self.active = None
        self.history = []

    def latest_monitoring_attempt_is_eligible(self):
        attempts = [
            attempt
            for attempt in self.remediation_attempts
            if attempt["activation_mode"] == "monitoring_only"
        ]
        if not attempts:
            return self.proposal
        latest = max(attempts, key=lambda attempt: (attempt["proposed_at"], attempt["attempt_id"]))
        return latest["eligible"]

    def connect(self):
        return MemoryConnection(self)


@pytest.fixture
def coordinator():
    database = MemoryDatabase()
    return database, IncidentLeaseCoordinator(database.connect)


@pytest.mark.parametrize("owner,ttl", [("", 1), ("bad space", 1), ("x" * 129, 1), ("owner", 0), ("owner", 3601), ("owner", True)])
def test_claim_rejects_invalid_owner_or_ttl_before_connect(owner, ttl):
    calls = 0

    def connect():
        nonlocal calls
        calls += 1
        raise AssertionError("invalid input must not connect or mutate")

    with pytest.raises(ValueError):
        IncidentLeaseCoordinator(connect).claim(uuid.uuid4(), owner, ttl)
    assert calls == 0


def test_missing_or_ineligible_incidents_fail_closed(coordinator):
    database, leases = coordinator
    database.incident_exists = False
    assert leases.claim(uuid.uuid4(), "responder", 30).disposition is ClaimDisposition.INELIGIBLE
    database.incident_exists = True
    for attribute in ("eligible", "proposal"):
        setattr(database, attribute, False)
        assert leases.claim(uuid.uuid4(), "responder", 30).disposition is ClaimDisposition.INELIGIBLE
        setattr(database, attribute, True)


def test_claim_renew_busy_expire_takeover_and_release(coordinator):
    database, leases = coordinator
    incident = uuid.uuid4()
    first = leases.claim(incident, "responder-a", 30)
    assert first.disposition is ClaimDisposition.ACQUIRED
    assert first.lease is not None
    first_expiry = first.lease.expires_at

    renewed = leases.claim(incident, "responder-a", 30)
    assert renewed.disposition is ClaimDisposition.RENEWED
    assert renewed.lease is not None and renewed.lease.lease_id == first.lease.lease_id
    assert renewed.lease.expires_at == first_expiry
    assert leases.claim(incident, "responder-b", 30).disposition is ClaimDisposition.BUSY

    database.now = renewed.lease.expires_at
    takeover = leases.claim(incident, "responder-b", 30)
    assert takeover.disposition is ClaimDisposition.ACQUIRED
    assert takeover.lease is not None and takeover.lease.lease_id != first.lease.lease_id
    assert database.history[0]["state"] == "expired"
    assert database.history[0]["released"] == database.now

    assert leases.release(incident, takeover.lease.lease_id, "wrong-owner").disposition is ReleaseDisposition.NOT_OWNER
    assert leases.release(incident, uuid.uuid4(), "responder-b").disposition is ReleaseDisposition.NOT_FOUND
    assert leases.release(incident, takeover.lease.lease_id, "responder-b").disposition is ReleaseDisposition.RELEASED
    assert leases.release(incident, takeover.lease.lease_id, "responder-b").disposition is ReleaseDisposition.ALREADY_RELEASED


def test_same_owner_renewal_keeps_the_single_requested_horizon(coordinator):
    database, leases = coordinator
    incident = uuid.uuid4()
    acquired = leases.claim(incident, "responder", 30)
    assert acquired.lease is not None

    database.now += timedelta(seconds=5)
    requested_horizon = database.now + timedelta(seconds=30)
    renewed = leases.claim(incident, "responder", 30)
    assert renewed.disposition is ClaimDisposition.RENEWED
    assert renewed.lease is not None
    assert renewed.lease.lease_id == acquired.lease.lease_id
    assert renewed.lease.expires_at == requested_horizon

    for _ in range(3):
        repeated = leases.claim(incident, "responder", 30)
        assert repeated.disposition is ClaimDisposition.RENEWED
        assert repeated.lease is not None
        assert repeated.lease.lease_id == acquired.lease.lease_id
        assert repeated.lease.expires_at == requested_horizon


def test_expiry_comparison_is_issued_after_the_active_lease_lock(coordinator):
    database, leases = coordinator
    incident = uuid.uuid4()
    assert leases.claim(incident, "responder", 30).disposition is ClaimDisposition.ACQUIRED
    database.executed_sql.clear()

    assert leases.claim(incident, "responder", 30).disposition is ClaimDisposition.RENEWED
    active_lock_index = next(
        index
        for index, sql in enumerate(database.executed_sql)
        if sql.startswith("SELECT lease_id, owner_id, expires_at")
    )
    expiry_comparison_index = next(
        index
        for index, sql in enumerate(database.executed_sql)
        if sql.startswith("SELECT expires_at <= clock_timestamp()")
    )
    assert active_lock_index < expiry_comparison_index


def test_lease_eligibility_set_is_derived_from_canonical_remediation_enum():
    assert _SUPPORTED_REMEDIATION_CLASSES == frozenset(
        remediation_class.value for remediation_class in RemediationClass
    )


def test_lease_sql_uses_post_lock_postgres_wall_clock_for_all_timestamp_decisions():
    source = Path(__file__).resolve().parents[1].joinpath("incident_lease.py").read_text()

    assert "now()" not in source
    assert "SELECT expires_at <= clock_timestamp()" in source
    assert "released_at = clock_timestamp()" in source
    assert "GREATEST(expires_at, clock_timestamp() + (%s * interval '1 second'))" in source
    assert "clock_timestamp() + (%s * interval '1 second'), 'monitoring_only'" in source


def test_newer_suppressed_attempt_makes_incident_ineligible(coordinator):
    database, leases = coordinator
    database.remediation_attempts = [
        {
            "attempt_id": uuid.UUID("00000000-0000-4000-8000-000000000001"),
            "proposed_at": database.now - timedelta(seconds=1),
            "activation_mode": "monitoring_only",
            "eligible": True,
        },
        {
            "attempt_id": uuid.UUID("00000000-0000-4000-8000-000000000002"),
            "proposed_at": database.now,
            "activation_mode": "monitoring_only",
            "eligible": False,
        },
    ]

    result = leases.claim(uuid.uuid4(), "responder", 30)
    assert result.disposition is ClaimDisposition.INELIGIBLE
    assert result.lease is None
    eligibility_sql = next(
        sql for sql in database.executed_sql
        if sql.startswith("SELECT 1 FROM ( SELECT attempt_state, details FROM remediation_attempts")
    )
    assert "ORDER BY proposed_at DESC, attempt_id DESC LIMIT 1" in eligibility_sql
    assert "WHERE attempt_state = 'proposed'" in eligibility_sql


def test_release_validation_is_before_connection():
    with pytest.raises(ValueError):
        IncidentLeaseCoordinator(lambda: (_ for _ in ()).throw(AssertionError())).release("not-a-uuid", uuid.uuid4(), "owner")
    with pytest.raises(ValueError):
        IncidentLeaseCoordinator(lambda: (_ for _ in ()).throw(AssertionError())).release(uuid.uuid4(), uuid.uuid4(), "bad owner")


def test_coordinator_has_zero_operational_adapter_capability():
    source = Path(__file__).resolve().parents[1].joinpath("incident_lease.py").read_text()
    tree = ast.parse(source)
    imports = {
        (node.module or "").split(".")[0] if isinstance(node, ast.ImportFrom) else alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }
    assert imports <= {
        "__future__", "re", "uuid", "dataclasses", "datetime", "enum", "typing",
        "incident_remediation",
    }
    assert not any(
        isinstance(node, ast.ClassDef) and node.name.endswith(("Adapter", "Client"))
        for node in ast.walk(tree)
    )
