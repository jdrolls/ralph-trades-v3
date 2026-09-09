from __future__ import annotations

import ast
import json
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_responder_service as service  # noqa: E402
from incident_buzz_consumer import BuzzConsumerReport  # noqa: E402
from incident_lease import ClaimDisposition, ClaimResult, Lease  # noqa: E402
from incident_remediation import RemediationRequest, dispatch_remediation  # noqa: E402

MODULE = SCRIPTS / "incident_responder_service.py"
SCENARIOS = (
    ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"}),
    ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}),
    ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a"}),
    ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
)
RESPONDER_ENV = {
    "RALPH_RESPONDER_POSTGRES_HOST": "responder-db.example",
    "RALPH_RESPONDER_POSTGRES_PORT": "5432",
    "RALPH_RESPONDER_POSTGRES_USER": "ralph_responder",
    "RALPH_RESPONDER_POSTGRES_PASSWORD": "responder-secret",
    "RALPH_RESPONDER_POSTGRES_DB": "ralph",
}


def set_responder_env(monkeypatch, values=RESPONDER_ENV):
    for name in service._RESPONDER_DATABASE_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def stub_psycopg2(monkeypatch):
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        return object()

    monkeypatch.setitem(sys.modules, "psycopg2", types.SimpleNamespace(connect=connect))
    return calls


class Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.rows)


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self._cursor


class Factory:
    def __init__(self, rows):
        self.cursor = Cursor(rows)

    def __call__(self):
        return Connection(self.cursor)


class RecordingLeaseCoordinator:
    calls = []

    def __init__(self, _connection_factory):
        pass

    def acquire(self, incident_id, owner_id, ttl_seconds):
        self.calls.append((incident_id, owner_id, ttl_seconds))
        return ClaimResult(
            ClaimDisposition.ACQUIRED,
            Lease(uuid.uuid4(), uuid.UUID(incident_id), owner_id, datetime.now(timezone.utc) + timedelta(minutes=5)),
        )


def candidate_for(scenario=SCENARIOS[1], *, incident_id=None):
    incident_id = incident_id or uuid.uuid4()
    result = dispatch_remediation(RemediationRequest(str(incident_id), *scenario))
    assert result.proposal is not None
    return (str(incident_id), scenario[0], result.as_details()), result.proposal


def patch_leases(monkeypatch):
    RecordingLeaseCoordinator.calls = []
    monkeypatch.setattr(service, "IncidentLeaseCoordinator", RecordingLeaseCoordinator)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_run_reconstructs_every_canonical_class_before_acquiring_fixed_owner_lease(monkeypatch, scenario):
    row, proposal = candidate_for(scenario)
    factory = Factory([row])
    patch_leases(monkeypatch)

    evidence = service.run(factory, limit=1, ttl_seconds=30)

    assert RecordingLeaseCoordinator.calls == [(row[0], "ralph-responder", 30)]
    assert evidence[0].incident_id == row[0]
    assert evidence[0].proposal_idempotency_key == proposal.idempotency_key
    assert evidence[0].activation_mode == "monitoring_only"
    assert evidence[0].would_execute is False
    assert all(step.would_execute is False for step in evidence[0].steps)
    sql, params = factory.cursor.executed[0]
    assert sql.lstrip().startswith("SELECT")
    assert params[1] == 1


def test_invalid_persisted_shape_fails_before_any_lease_acquisition(monkeypatch):
    row, _ = candidate_for()
    bad_details = dict(row[2])
    bad_details["proposal"] = dict(bad_details["proposal"])
    bad_details["proposal"]["intention"] = "forged"
    patch_leases(monkeypatch)

    with pytest.raises(service.ResponderServiceShapeError):
        service.run(Factory([(row[0], row[1], bad_details)]), limit=1)

    assert RecordingLeaseCoordinator.calls == []


@pytest.mark.parametrize("mutation", [
    lambda details: details.pop("proposal"),
    lambda details: details.__setitem__("incident_id", str(uuid.uuid4())),
    lambda details: details.__setitem__("contract_version", "old-contract"),
])
def test_malformed_mismatched_and_stale_evidence_fail_loud(monkeypatch, mutation):
    row, _ = candidate_for()
    details = json.loads(json.dumps(row[2]))
    mutation(details)
    patch_leases(monkeypatch)

    with pytest.raises(service.ResponderServiceShapeError):
        service.run(Factory([(row[0], row[1], details)]), limit=1)

    assert RecordingLeaseCoordinator.calls == []


@pytest.mark.parametrize("value", [0, -1, 10_001, True, "1"])
def test_limit_validation_rejects_invalid_values(value):
    with pytest.raises(ValueError):
        service.validate_limit(value)


@pytest.mark.parametrize("value", [0, 3601, True, "30"])
def test_ttl_validation_rejects_invalid_values(value):
    with pytest.raises(ValueError):
        service.validate_ttl_seconds(value)


def test_consume_buzz_reports_disabled_when_intake_is_retired(monkeypatch):
    # Buzz is retired (#1747): a None config must skip the relay entirely and
    # never touch the database seam.
    monkeypatch.setattr(service, "load_responder_buzz_config", lambda: None)

    def _fail_factory():
        pytest.fail("database must not be opened when Buzz intake is retired")

    report = service.consume_buzz(_fail_factory)
    assert report == BuzzConsumerReport(state="disabled")


def test_cli_passes_retired_buzz_config_to_the_control_plane(monkeypatch, capsys):
    class FakeControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **kwargs):
            assert kwargs["buzz_config"] is None
            return object()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "load_responder_buzz_config", lambda: None)
    monkeypatch.setattr(service, "MonitoringControlPlane", FakeControlPlane)
    monkeypatch.setattr(service, "render_evidence", lambda _evidence: '{"activation_mode":"monitoring_only","would_execute":false}')

    assert service.main(["--limit", "1", "--ttl-seconds", "30"], connection_factory=Factory([])) == 0


def test_cli_emits_bounded_monitoring_only_control_plane_journal_evidence(monkeypatch, capsys):
    class FakeControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **kwargs):
            assert kwargs["provider_available"] is None
            return object()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "load_responder_buzz_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", FakeControlPlane)
    monkeypatch.setattr(service, "render_evidence", lambda _evidence: '{"activation_mode":"monitoring_only","would_execute":false}')

    assert service.main(["--limit", "1", "--ttl-seconds", "30"], connection_factory=Factory([])) == 0
    assert json.loads(capsys.readouterr().out) == {"activation_mode": "monitoring_only", "would_execute": False}


@pytest.mark.parametrize(
    ("contents", "expected"),
    (("available\n", True), ("unavailable\n", False), ("unknown\n", None), ("invalid\n", None)),
)
def test_provider_state_is_exact_bounded_owner_only_host_local_evidence(tmp_path, monkeypatch, contents, expected):
    state = tmp_path / "provider-state"
    state.write_text(contents)
    state.chmod(0o600)
    monkeypatch.setenv("RALPH_RESPONDER_PROVIDER_STATE_FILE", str(state))

    assert service._provider_available_from_environment() is expected

    state.chmod(0o644)
    assert service._provider_available_from_environment() is None


def test_provider_state_absence_is_unknown_without_a_hard_coded_outage(monkeypatch):
    monkeypatch.delenv("RALPH_RESPONDER_PROVIDER_STATE_FILE", raising=False)
    monkeypatch.setenv("RALPH_RESPONDER_PROVIDER_AVAILABLE", "0")

    assert service._provider_available_from_environment() is None


def test_cli_database_failure_never_becomes_an_empty_success(monkeypatch, capsys):
    class FailingControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **_kwargs):
            raise OSError("unavailable")

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "load_responder_buzz_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", FailingControlPlane)
    assert service.main(["--limit", "1"], connection_factory=lambda: object()) == 1
    assert json.loads(capsys.readouterr().out) == {
        "activation_mode": "monitoring_only",
        "error": "database_failure",
        "would_execute": False,
    }


@pytest.mark.parametrize(
    "changes",
    (
        {},
        {"RALPH_RESPONDER_POSTGRES_PASSWORD": ""},
        {"RALPH_RESPONDER_POSTGRES_HOST": "  "},
        {"RALPH_RESPONDER_POSTGRES_USER": "ralph"},
        {"RALPH_RESPONDER_POSTGRES_DB": "other"},
        {"RALPH_RESPONDER_POSTGRES_PORT": "5433"},
    ),
    ids=("missing", "blank", "whitespace", "shared-user", "wrong-db", "wrong-port"),
)
def test_responder_connector_rejects_invalid_environment_before_connect(monkeypatch, changes):
    values = dict(RESPONDER_ENV)
    values.update(changes)
    if not changes:
        values.pop("RALPH_RESPONDER_POSTGRES_HOST")
    set_responder_env(monkeypatch, values)
    calls = stub_psycopg2(monkeypatch)

    with pytest.raises(service.ResponderDatabaseConfigurationError):
        service._responder_db_connect()

    assert calls == []


@pytest.mark.parametrize("missing_name", service._RESPONDER_DATABASE_ENVIRONMENT)
def test_responder_connector_rejects_every_missing_required_variable(monkeypatch, missing_name):
    values = dict(RESPONDER_ENV)
    values.pop(missing_name)
    set_responder_env(monkeypatch, values)
    calls = stub_psycopg2(monkeypatch)

    with pytest.raises(service.ResponderDatabaseConfigurationError):
        service._responder_db_connect()

    assert calls == []


def test_responder_connector_does_not_default_to_shared_port(monkeypatch):
    values = dict(RESPONDER_ENV)
    values.pop("RALPH_RESPONDER_POSTGRES_PORT")
    set_responder_env(monkeypatch, values)
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    calls = stub_psycopg2(monkeypatch)

    with pytest.raises(service.ResponderDatabaseConfigurationError):
        service._responder_db_connect()

    assert calls == []


def test_responder_connector_uses_only_exact_responder_environment(monkeypatch):
    set_responder_env(monkeypatch)
    calls = stub_psycopg2(monkeypatch)

    service._responder_db_connect()

    assert calls == [{
        "host": RESPONDER_ENV["RALPH_RESPONDER_POSTGRES_HOST"],
        "port": RESPONDER_ENV["RALPH_RESPONDER_POSTGRES_PORT"],
        "user": RESPONDER_ENV["RALPH_RESPONDER_POSTGRES_USER"],
        "password": RESPONDER_ENV["RALPH_RESPONDER_POSTGRES_PASSWORD"],
        "dbname": RESPONDER_ENV["RALPH_RESPONDER_POSTGRES_DB"],
    }]


def test_runner_has_only_database_and_coordination_capabilities():
    source = MODULE.read_text()
    tree = ast.parse(source)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add((node.module or "").split(".")[0])
    assert imports <= {
        "__future__", "argparse", "json", "uuid", "dataclasses", "datetime", "typing", "os", "stat", "psycopg2",
        "incident_buzz_consumer", "incident_buzz_intake", "incident_observer", "incident_lease", "incident_remediation", "incident_responder", "incident_control_plane",
    }
    forbidden = {
        "subprocess", "socket", "shutil", "pathlib", "requests", "http", "urllib", "paramiko",
        "ssh", "broker", "windows", "copier", "buzz", "github", "deploy", "openai",
    }
    assert not imports & forbidden
    assert "incident_containment_watchdog" not in source
    assert set(service._RESPONDER_DATABASE_ENVIRONMENT) == set(RESPONDER_ENV)
    string_literals = {
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert not any(value.startswith("POSTGRES_") for value in string_literals)
    assert not any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {"exec", "eval", "compile", "open", "__import__"}
        for node in ast.walk(tree)
    )
    upper = service.CANDIDATES_SQL.upper()
    assert upper.lstrip().startswith("SELECT")
    assert not any(token in upper for token in ("INSERT", "UPDATE", "DELETE", "ALTER", "DROP", "CREATE", "TRUNCATE"))
