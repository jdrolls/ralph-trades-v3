from __future__ import annotations

import ast
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import ninjatrader_recovery_drill as drill  # noqa: E402

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
GRANT_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
LEASE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
INTENT_ID = uuid.UUID("00000000-0000-4000-8000-000000000003")


class Cursor:
    def __init__(self, rows):
        self.rows = iter(rows)
        self.executed: list[str] = []
        self.parameters: list[tuple[object, ...]] = []
        self.rowcount = 1
        self.current = None

    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, sql, _params=()):
        self.executed.append(" ".join(sql.split()))
        self.parameters.append(_params)
        self.current = next(self.rows, None)
    def fetchone(self): return self.current
    def fetchall(self): return self.current or []


class Connection:
    def __init__(self, cursor): self.cursor_value = cursor
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def cursor(self): return self.cursor_value


def factory(cursor):
    return lambda: Connection(cursor)


def issue(
    secret=b"s" * 32,
    *,
    issued_at=NOW,
    expires_at=NOW + timedelta(minutes=10),
    max_lease_seconds=120,
):
    bare = drill.GrantIssueRequest(
        GRANT_ID, "simralph-owner", issued_at, expires_at,
        drill.IncidentKind.NINJATRADER_UNHEALTHY, max_lease_seconds, b"x" * 32,
    )
    return drill.GrantIssueRequest(
        bare.grant_id, bare.issuer_id, bare.issued_at, bare.expires_at,
        bare.incident_kind, bare.max_lease_seconds, drill.sign_grant_issue(bare, secret),
    )


def issuer(secret=b"s" * 32):
    return drill.IssuerConfiguration("simralph-owner", secret)


def locked_rows(*, grant_state="active", kill=False, lease_holder="attending.operator", lease_state="active", intent_insert=(INTENT_ID,)):
    expiry = NOW + timedelta(minutes=5)
    return [None, (grant_state, expiry), (kill,), (False,), (str(GRANT_ID), lease_holder, lease_state, expiry), (False,), intent_insert]


def test_default_deny_when_server_issuer_secret_is_absent_before_database_access():
    calls = 0
    def connect():
        nonlocal calls
        calls += 1
        raise AssertionError("issuer denial must not access persistence")
    result = drill.PostgresSimulationGrantStore(connect, issuer(None)).issue(issue(), actor_id="simralph-owner")
    assert result.denial_reason is drill.DenialReason.ISSUER_UNCONFIGURED
    assert calls == 0


@pytest.mark.parametrize("tamper", ["issuer_id", "expires_at", "max_lease_seconds"])
def test_self_signed_or_forged_grants_are_rejected(tamper):
    request = issue()
    values = dict(request.__dict__)
    values[tamper] = "attacker" if tamper == "issuer_id" else (NOW + timedelta(minutes=9) if tamper == "expires_at" else 119)
    forged = drill.GrantIssueRequest(**values)
    result = drill.PostgresSimulationGrantStore(lambda: (_ for _ in ()).throw(AssertionError()), issuer()).issue(forged, actor_id="simralph-owner")
    assert result.disposition is drill.StoreDisposition.DENIED
    assert result.denial_reason in {drill.DenialReason.INVALID_ISSUER, drill.DenialReason.FORGED_GRANT}


def test_self_signed_grant_with_an_attacker_secret_is_rejected_before_database_access():
    attacker_signed = issue(secret=b"a" * 32)
    result = drill.PostgresSimulationGrantStore(lambda: (_ for _ in ()).throw(AssertionError()), issuer()).issue(attacker_signed, actor_id="simralph-owner")
    assert result.denial_reason is drill.DenialReason.FORGED_GRANT


def test_issuer_signature_cannot_be_replayed_by_a_different_actor():
    result = drill.PostgresSimulationGrantStore(lambda: (_ for _ in ()).throw(AssertionError()), issuer()).issue(issue(), actor_id="other.operator")
    assert result.denial_reason is drill.DenialReason.INVALID_ISSUER


def test_owner_issued_grant_is_persisted_with_an_atomic_insert():
    row = (str(GRANT_ID), "simralph-owner", NOW, NOW + timedelta(minutes=10), "ninjatrader_unhealthy", 120, drill.scope_digest(drill.IncidentKind.NINJATRADER_UNHEALTHY), "active")
    cursor = Cursor([None, ("issued", None, *row)])
    result = drill.PostgresSimulationGrantStore(factory(cursor), issuer()).issue(issue(), actor_id="simralph-owner")
    assert result.disposition is drill.StoreDisposition.ISSUED
    assert result.grant is not None and result.grant.grant_id == GRANT_ID
    assert "FROM sim_recovery_issue_grant" in cursor.executed[-1]


def test_revoke_calls_the_authoritative_database_entrypoint_with_the_actor_context():
    cursor = Cursor([None, ("recorded", None)])
    result = drill.PostgresSimulationGrantStore(factory(cursor), issuer()).revoke(GRANT_ID, actor_id="simralph-owner")

    assert result.disposition is drill.StoreDisposition.RECORDED
    assert cursor.executed == [
        "SELECT set_config('ralph.sim_recovery_actor', %s, true)",
        "SELECT disposition, denial_reason FROM sim_recovery_revoke_grant(%s)",
    ]
    assert cursor.parameters == [("simralph-owner",), (str(GRANT_ID),)]


@pytest.mark.parametrize("ttl_seconds", [1, drill.MAX_LEASE_TTL_SECONDS])
def test_acquire_lease_calls_the_authoritative_database_entrypoint_at_ttl_bounds(ttl_seconds):
    expiry = NOW + timedelta(seconds=ttl_seconds)
    row = (
        "acquired", None, str(LEASE_ID), str(GRANT_ID),
        drill.scope_digest(drill.IncidentKind.NINJATRADER_UNHEALTHY), "attending.operator",
        NOW, expiry, "active",
    )
    cursor = Cursor([None, row])
    result = drill.PostgresSimulationGrantStore(factory(cursor), issuer()).acquire_lease(
        GRANT_ID, "attending.operator", ttl_seconds,
    )

    assert result.disposition is drill.StoreDisposition.ACQUIRED
    assert result.lease is not None and result.lease.lease_id == LEASE_ID
    assert cursor.executed == [
        "SELECT set_config('ralph.sim_recovery_actor', %s, true)",
        "SELECT disposition, denial_reason, lease_id, grant_id, scope_digest, holder_id, acquired_at, expires_at, lease_state FROM sim_recovery_acquire_lease(%s,%s,%s)",
    ]
    assert cursor.parameters == [
        ("attending.operator",),
        (str(GRANT_ID), "attending.operator", ttl_seconds),
    ]


def test_release_lease_calls_the_authoritative_database_entrypoint_with_the_lease_holder():
    cursor = Cursor([None, ("released", None)])
    result = drill.PostgresSimulationGrantStore(factory(cursor), issuer()).release_lease(
        LEASE_ID, "attending.operator",
    )

    assert result.disposition is drill.StoreDisposition.RELEASED
    assert cursor.executed == [
        "SELECT set_config('ralph.sim_recovery_actor', %s, true)",
        "SELECT disposition, denial_reason FROM sim_recovery_release_lease(%s,%s)",
    ]
    assert cursor.parameters == [("attending.operator",), (str(LEASE_ID), "attending.operator")]


def test_kill_switch_can_be_reenabled_through_its_database_entrypoint():
    cursor = Cursor([None, ("recorded", None)])
    result = drill.PostgresSimulationGrantStore(factory(cursor), issuer()).set_kill_switch(
        active=True, actor_id="simralph-owner",
    )

    assert result.disposition is drill.StoreDisposition.RECORDED
    assert cursor.executed == [
        "SELECT set_config('ralph.sim_recovery_actor', %s, true)",
        "SELECT disposition, denial_reason FROM sim_recovery_set_kill_switch(%s)",
    ]
    assert cursor.parameters == [("simralph-owner",), (True,)]
    migration = (SCRIPTS / "migrate_2026-09-03_1616_simralph_test_recovery_grants.sql").read_text()
    assert "UPDATE sim_recovery_kill_switch SET is_active = p_active" in migration


@pytest.mark.parametrize(("ttl_seconds", "accepted"), [
    (drill.MAX_GRANT_TTL_SECONDS, True),
    (drill.MAX_GRANT_TTL_SECONDS + 1, False),
    (0, False),
])
def test_grant_ttl_accepts_the_exact_maximum_and_rejects_out_of_bounds_values(ttl_seconds, accepted):
    request = issue(expires_at=NOW + timedelta(seconds=ttl_seconds))
    if not accepted:
        result = drill.PostgresSimulationGrantStore(
            lambda: (_ for _ in ()).throw(AssertionError("invalid TTL must not access persistence")), issuer(),
        ).issue(request, actor_id="simralph-owner")
        assert result.denial_reason is drill.DenialReason.INVALID_BOUNDARY
        return

    row = (
        str(GRANT_ID), "simralph-owner", NOW, NOW + timedelta(seconds=ttl_seconds),
        "ninjatrader_unhealthy", 120,
        drill.scope_digest(drill.IncidentKind.NINJATRADER_UNHEALTHY), "active",
    )
    result = drill.PostgresSimulationGrantStore(factory(Cursor([None, ("issued", None, *row)])), issuer()).issue(
        request, actor_id="simralph-owner",
    )
    assert result.disposition is drill.StoreDisposition.ISSUED


@pytest.mark.parametrize("ttl_seconds", [0, drill.MAX_LEASE_TTL_SECONDS + 1, True])
def test_lease_ttl_outside_the_inclusive_bounds_is_rejected_before_persistence(ttl_seconds):
    result = drill.PostgresSimulationGrantStore(
        lambda: (_ for _ in ()).throw(AssertionError("invalid TTL must not access persistence")), issuer(),
    ).acquire_lease(GRANT_ID, "attending.operator", ttl_seconds)

    assert result.denial_reason is drill.DenialReason.INVALID_BOUNDARY


def test_database_scope_schema_allows_only_exact_simralph_test_simulation_scope():
    migration = (SCRIPTS / "migrate_2026-09-03_1616_simralph_test_recovery_grants.sql").read_text()

    assert drill.SIMULATION_ACCOUNT_ID == "SimRalph-Test"
    assert {"account_id", "simulation_only"}.isdisjoint(drill.GrantIssueRequest.__dataclass_fields__)
    assert "account_id text NOT NULL DEFAULT 'SimRalph-Test' CHECK (account_id = 'SimRalph-Test')" in migration
    assert "simulation_only boolean NOT NULL DEFAULT true CHECK (simulation_only)" in migration
    assert "SIMULATION_ACCOUNT_ID, request.incident_kind.value, \"true\"" in (SCRIPTS / "ninjatrader_recovery_drill.py").read_text()


def test_readiness_receipt_proof_requires_every_readiness_field_but_not_stabilization():
    proof = drill.ReadinessProof(True, True, True, True, True, True, True, False)
    receipt = drill.TranscriptReceiptRequest(
        uuid.UUID("00000000-0000-4000-8000-000000000004"), GRANT_ID, LEASE_ID,
        "attending.operator", drill.DrillStep.READINESS_VERIFICATION, NOW,
        ("simulation://evidence/readiness",), proof,
    )

    assert drill._valid_receipt_request(receipt) is True
    result = drill.PostgresSimulationGrantStore(
        factory(Cursor([None, ("recorded", None)])), issuer(),
    ).record_transcript(receipt)
    assert result.disposition is drill.StoreDisposition.RECORDED


@pytest.mark.parametrize("proof", [
    None,
    drill.ReadinessProof(True, True, True, True, False, True, True, False),
    drill.ReadinessProof(True, True, True, True, 1, True, True, False),
])
def test_readiness_receipt_proof_rejects_missing_false_or_non_boolean_required_fields(proof):
    receipt = drill.TranscriptReceiptRequest(
        uuid.UUID("00000000-0000-4000-8000-000000000004"), GRANT_ID, LEASE_ID,
        "attending.operator", drill.DrillStep.READINESS_VERIFICATION, NOW,
        ("simulation://evidence/readiness",), proof,
    )

    assert drill._valid_receipt_request(receipt) is False
    result = drill.PostgresSimulationGrantStore(
        lambda: (_ for _ in ()).throw(AssertionError("invalid proof must not access persistence")), issuer(),
    ).record_transcript(receipt)
    assert result.denial_reason is drill.DenialReason.INVALID_BOUNDARY


def test_stabilization_receipt_proof_requires_stabilized_true():
    receipt = drill.TranscriptReceiptRequest(
        uuid.UUID("00000000-0000-4000-8000-000000000004"), GRANT_ID, LEASE_ID,
        "attending.operator", drill.DrillStep.STABILIZATION_PROOF, NOW,
        ("simulation://evidence/stabilization",),
        drill.ReadinessProof(True, True, True, True, True, True, True, False),
    )

    assert drill._valid_receipt_request(receipt) is False


def test_intent_is_consumed_atomically_and_replay_is_denied():
    request = drill.IntentRequest(INTENT_ID, GRANT_ID, LEASE_ID, "attending.operator", drill.DrillStep.VISIBLE_CLOSE)
    first = Cursor([None, ("represented", None)])
    result = drill.PostgresSimulationGrantStore(factory(first), issuer()).consume_intent(request)
    assert result.disposition is drill.StoreDisposition.REPRESENTED
    assert any("FROM sim_recovery_consume_intent" in sql for sql in first.executed)
    replay = Cursor([None, ("denied", "duplicate_intent")])
    denied = drill.PostgresSimulationGrantStore(factory(replay), issuer()).consume_intent(request)
    assert denied.denial_reason is drill.DenialReason.DUPLICATE_INTENT


def test_kill_or_revocation_checked_under_the_grant_lock_between_steps():
    request = drill.IntentRequest(INTENT_ID, GRANT_ID, LEASE_ID, "attending.operator", drill.DrillStep.VISIBLE_CLOSE)
    killed = drill.PostgresSimulationGrantStore(factory(Cursor([None, ("denied", "kill_switch_active")])), issuer()).consume_intent(request)
    revoked = drill.PostgresSimulationGrantStore(factory(Cursor([None, ("denied", "revoked_grant")])), issuer()).consume_intent(request)
    assert killed.denial_reason is drill.DenialReason.KILL_SWITCH_ACTIVE
    assert revoked.denial_reason is drill.DenialReason.REVOKED_GRANT


def test_receipt_observer_must_exactly_match_the_acquired_lease_holder():
    receipt = drill.TranscriptReceiptRequest(uuid.uuid4(), GRANT_ID, LEASE_ID, "forged.observer", drill.DrillStep.VISIBLE_CLOSE, NOW, ("simulation://evidence/1",))
    cursor = Cursor([None, ("denied", "receipt_holder_mismatch")])
    result = drill.PostgresSimulationGrantStore(factory(cursor), issuer()).record_transcript(receipt)
    assert result.denial_reason is drill.DenialReason.RECEIPT_HOLDER_MISMATCH
    assert any("FROM sim_recovery_record_receipt" in sql for sql in cursor.executed)


def test_database_functions_own_all_mutation_and_prerequisite_decisions():
    store = drill.PostgresSimulationGrantStore
    intent = drill.IntentRequest(INTENT_ID, GRANT_ID, LEASE_ID, "attending.operator", drill.DrillStep.BOUNDED_TERMINATION)
    result = store(factory(Cursor([None, ("denied", "prerequisite_incomplete")])), issuer()).consume_intent(intent)
    assert result.denial_reason is drill.DenialReason.PREREQUISITE_INCOMPLETE
    source = (SCRIPTS / "ninjatrader_recovery_drill.py").read_text()
    for function_name in (
        "sim_recovery_set_kill_switch", "sim_recovery_revoke_grant", "sim_recovery_acquire_lease",
        "sim_recovery_release_lease", "sim_recovery_consume_intent", "sim_recovery_record_receipt",
    ):
        assert function_name in source
    for relation in (
        "sim_recovery_kill_switch", "sim_recovery_grants", "sim_recovery_leases",
        "sim_recovery_intents", "sim_recovery_receipts", "sim_recovery_transitions",
    ):
        assert f"INSERT INTO {relation}" not in source
        assert f"UPDATE {relation}" not in source
        assert f"DELETE FROM {relation}" not in source


def test_default_representation_is_inert_and_has_no_action_capability():
    request = drill.IntentRequest(INTENT_ID, GRANT_ID, LEASE_ID, "attending.operator", drill.DrillStep.VISIBLE_CLOSE)
    result, representation = drill.PostgresSimulationGrantStore(factory(Cursor([None, ("represented", None)])), issuer()).represent(request)
    assert result.disposition is drill.StoreDisposition.REPRESENTED
    assert representation is not None and representation.would_execute is False
    assert not hasattr(representation, "execute")


def test_no_caller_provided_registry_or_operational_adapter_can_be_production_truth():
    source = (SCRIPTS / "ninjatrader_recovery_drill.py").read_text()
    tree = ast.parse(source)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import): imports.update(name.name.split(".")[0] for name in node.names)
        if isinstance(node, ast.ImportFrom): imports.add((node.module or "").split(".")[0])
    assert "DurableGrantRegistry" not in source
    assert "InertRecoveryDrillAdapter" not in source
    assert not imports & {"os", "subprocess", "socket", "requests", "http", "urllib", "paramiko", "shutil", "pathlib", "asyncpg", "psycopg2", "sqlalchemy"}
    assert "def main(" not in source and "__main__" not in source
    assert "would_execute: bool = False" in source
