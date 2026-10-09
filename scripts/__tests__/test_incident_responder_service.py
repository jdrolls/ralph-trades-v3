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


def test_cli_passes_only_host_kill_switch_era_arguments_to_the_control_plane(monkeypatch, capsys):
    # Buzz is removed (#2121): the control plane receives no intake seam at all.
    class FakeControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **kwargs):
            assert set(kwargs) == {"run_responder", "limit", "ttl_seconds", "provider_available"}
            return object()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", FakeControlPlane)
    monkeypatch.setattr(service, "render_evidence", lambda _evidence: '{"activation_mode":"monitoring_only","would_execute":false}')

    assert service.main(["--limit", "1", "--ttl-seconds", "30"], connection_factory=Factory([])) == 0
    assert not hasattr(service, "consume_buzz")
    assert not hasattr(service, "load_responder_buzz_config")


def test_cli_emits_bounded_monitoring_only_control_plane_journal_evidence(monkeypatch, capsys):
    class FakeControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **kwargs):
            assert kwargs["provider_available"] is None
            return object()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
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
        "connect_timeout": 10,
        "keepalives": 1,
        "keepalives_idle": 5,
        "keepalives_interval": 2,
        "keepalives_count": 3,
        "tcp_user_timeout": 15000,
        "options": "-c statement_timeout=15000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=30000",
    }]


# --- #1877: bounded DB waits, overall deadline, transient tempfail streak ---

try:
    import psycopg2
    from psycopg2 import errors as pg_errors
except ImportError:  # pragma: no cover - the engine venv always ships psycopg2
    psycopg2 = pg_errors = None
requires_psycopg2 = pytest.mark.skipif(psycopg2 is None, reason="psycopg2 not installed")

UNAVAILABLE = {"activation_mode": "monitoring_only", "error": "database_unavailable", "would_execute": False}
PERSISTENT = {"activation_mode": "monitoring_only", "error": "database_unavailable_persistent", "would_execute": False}


@requires_psycopg2
def test_statement_and_lock_timeout_cancellations_are_operational_errors():
    # The transient classification relies on these psycopg2 subclass relations.
    assert issubclass(pg_errors.QueryCanceled, psycopg2.OperationalError)
    assert issubclass(pg_errors.LockNotAvailable, psycopg2.OperationalError)


def raising_control_plane(monkeypatch, exc_factory):
    class RaisingControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **_kwargs):
            raise exc_factory()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", RaisingControlPlane)


def succeeding_control_plane(monkeypatch):
    class OkControlPlane:
        def __init__(self, _factory, _config):
            pass

        def run(self, **_kwargs):
            return object()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", OkControlPlane)
    monkeypatch.setattr(service, "render_evidence", lambda _evidence: '{"activation_mode":"monitoring_only","would_execute":false}')


@pytest.fixture
def streak_file(tmp_path, monkeypatch):
    path = tmp_path / "tempfail-streak"
    monkeypatch.setenv("RALPH_RESPONDER_TEMPFAIL_STATE_FILE", str(path))
    return path


def run_main(capsys):
    code = service.main(["--limit", "1"], connection_factory=lambda: object())
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "exc_factory",
    (
        lambda: psycopg2.OperationalError("timeout expired"),
        lambda: pg_errors.QueryCanceled("canceling statement due to statement timeout"),
        lambda: pg_errors.LockNotAvailable("canceling statement due to lock timeout"),
        lambda: service.ResponderDeadlineExceeded("deadline"),
    ),
    ids=("operational", "statement-timeout", "lock-timeout", "deadline"),
)
@requires_psycopg2
def test_transient_database_unavailability_is_tempfail_and_counts(monkeypatch, capsys, streak_file, exc_factory):
    raising_control_plane(monkeypatch, exc_factory)

    assert run_main(capsys) == (75, UNAVAILABLE)
    assert streak_file.read_text().strip() == "1"
    assert run_main(capsys) == (75, UNAVAILABLE)
    assert streak_file.read_text().strip() == "2"


@requires_psycopg2
def test_operational_error_from_the_connection_factory_is_transient(monkeypatch, capsys, streak_file):
    def unreachable():
        raise psycopg2.OperationalError("connection to server timed out")

    class FactoryCallingControlPlane:
        def __init__(self, factory, _config):
            self._factory = factory

        def run(self, **_kwargs):
            self._factory()

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", FactoryCallingControlPlane)

    assert service.main(["--limit", "1"], connection_factory=unreachable) == 75
    assert json.loads(capsys.readouterr().out) == UNAVAILABLE
    assert streak_file.read_text().strip() == "1"


class FailingLeaseCoordinator:
    error = None

    def __init__(self, _connection_factory):
        pass

    def acquire(self, incident_id, owner_id, ttl_seconds):
        raise self.error


def patch_failing_leases(monkeypatch, error):
    FailingLeaseCoordinator.error = error
    monkeypatch.setattr(service, "IncidentLeaseCoordinator", FailingLeaseCoordinator)


@requires_psycopg2
def test_transient_lease_acquire_error_survives_the_coordinator_boundary(monkeypatch):
    row, _ = candidate_for()
    error = psycopg2.OperationalError("server closed the connection unexpectedly")
    patch_failing_leases(monkeypatch, error)

    with pytest.raises(psycopg2.OperationalError) as raised:
        service.run(Factory([row]), limit=1, ttl_seconds=30)

    assert raised.value is error


def test_non_transient_lease_acquire_error_still_fails_loud(monkeypatch):
    row, _ = candidate_for()
    patch_failing_leases(monkeypatch, RuntimeError("lease table corrupt"))

    with pytest.raises(RuntimeError, match="invalid evidence"):
        service.run(Factory([row]), limit=1, ttl_seconds=30)


@requires_psycopg2
def test_transient_lease_acquire_error_is_tempfail_end_to_end(monkeypatch, capsys, streak_file):
    row, _ = candidate_for()
    patch_failing_leases(monkeypatch, psycopg2.OperationalError("timeout expired"))

    class RunningControlPlane:
        def __init__(self, factory, _config):
            self._factory = factory

        def run(self, *, run_responder, limit, ttl_seconds, **_kwargs):
            return run_responder(self._factory, limit=limit, ttl_seconds=ttl_seconds)

    monkeypatch.setattr(service, "load_control_plane_config", lambda: object())
    monkeypatch.setattr(service, "MonitoringControlPlane", RunningControlPlane)

    assert service.main(["--limit", "1"], connection_factory=Factory([row])) == 75
    assert json.loads(capsys.readouterr().out) == UNAVAILABLE
    assert streak_file.read_text().strip() == "1"


@requires_psycopg2
def test_sixth_consecutive_transient_escalates_to_unit_failure(monkeypatch, capsys, streak_file):
    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))

    for expected_streak in range(1, 6):
        assert run_main(capsys) == (75, UNAVAILABLE)
        assert streak_file.read_text().strip() == str(expected_streak)
    assert run_main(capsys) == (1, PERSISTENT)
    assert run_main(capsys) == (1, PERSISTENT)
    assert streak_file.read_text().strip() == "7"


@requires_psycopg2
def test_success_resets_the_transient_streak(monkeypatch, capsys, streak_file):
    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))
    for _ in range(5):
        assert run_main(capsys)[0] == 75

    succeeding_control_plane(monkeypatch)
    assert service.main(["--limit", "1"], connection_factory=lambda: object()) == 0
    capsys.readouterr()
    assert not streak_file.exists() or streak_file.read_text().strip() == "0"

    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))
    assert run_main(capsys) == (75, UNAVAILABLE)
    assert streak_file.read_text().strip() == "1"


@pytest.mark.parametrize("value", (None, "", "relative/streak"), ids=("unset", "empty", "relative"))
@requires_psycopg2
def test_streak_disabled_keeps_fail_loud_behaviour(monkeypatch, capsys, tmp_path, value):
    if value is None:
        monkeypatch.delenv("RALPH_RESPONDER_TEMPFAIL_STATE_FILE", raising=False)
    else:
        monkeypatch.setenv("RALPH_RESPONDER_TEMPFAIL_STATE_FILE", value)
    monkeypatch.chdir(tmp_path)
    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))

    code, payload = run_main(capsys)
    assert code == 1
    assert payload["error"] in ("database_unavailable", "database_unavailable_persistent")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("contents", (b"garbage\n", b"-3\n", b"\xff\xfe", b"9" * 100, b""), ids=("text", "negative", "binary", "oversize", "empty"))
@requires_psycopg2
def test_garbage_streak_state_is_treated_as_zero(monkeypatch, capsys, streak_file, contents):
    streak_file.write_bytes(contents)
    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))

    assert run_main(capsys) == (75, UNAVAILABLE)
    assert streak_file.read_text().strip() == "1"


@requires_psycopg2
def test_unreadable_streak_state_is_treated_as_zero(monkeypatch, capsys, streak_file):
    streak_file.mkdir()  # a directory cannot be read as a count, nor replaced by a file
    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))

    # Read falls back to 0; the atomic replace onto a directory fails, so the
    # runner cannot track the streak and must fail loud rather than crash.
    code, payload = run_main(capsys)
    assert code == 1
    assert payload["would_execute"] is False


@requires_psycopg2
def test_streak_write_failure_falls_back_to_fail_loud(monkeypatch, capsys, tmp_path):
    missing_dir = tmp_path / "absent" / "streak"
    monkeypatch.setenv("RALPH_RESPONDER_TEMPFAIL_STATE_FILE", str(missing_dir))
    raising_control_plane(monkeypatch, lambda: psycopg2.OperationalError("down"))

    code, payload = run_main(capsys)
    assert code == 1
    assert payload["would_execute"] is False
    assert not (tmp_path / "absent").exists()


def test_real_deadline_interrupts_a_stalled_cycle_and_is_disarmed(monkeypatch, capsys, streak_file):
    import signal as stdlib_signal
    import time

    raising_control_plane(monkeypatch, lambda: time.sleep(5) or RuntimeError("unreachable"))
    monkeypatch.setattr(service, "RUN_DEADLINE_SECONDS", 0.05)
    sentinel = stdlib_signal.getsignal(stdlib_signal.SIGALRM)

    started = time.monotonic()
    assert run_main(capsys) == (75, UNAVAILABLE)
    assert time.monotonic() - started < 2
    assert stdlib_signal.getitimer(stdlib_signal.ITIMER_REAL) == (0.0, 0.0)
    assert stdlib_signal.getsignal(stdlib_signal.SIGALRM) is sentinel


def test_successful_run_disarms_the_deadline(monkeypatch, capsys):
    import signal as stdlib_signal

    succeeding_control_plane(monkeypatch)
    assert service.main(["--limit", "1"], connection_factory=lambda: object()) == 0
    assert stdlib_signal.getitimer(stdlib_signal.ITIMER_REAL) == (0.0, 0.0)


def test_deadline_is_well_under_systemd_start_timeout():
    assert service.RUN_DEADLINE_SECONDS == 40
    assert issubclass(service.ResponderDeadlineExceeded, BaseException)
    # Must escape the coordinator's broad ``except Exception`` lease guard.
    assert not issubclass(service.ResponderDeadlineExceeded, Exception)


def test_non_transient_generic_failure_keeps_database_failure_exit(monkeypatch, capsys, streak_file):
    raising_control_plane(monkeypatch, lambda: RuntimeError("lease coordination returned invalid evidence"))

    assert run_main(capsys) == (1, {"activation_mode": "monitoring_only", "error": "database_failure", "would_execute": False})
    assert not streak_file.exists()


@requires_psycopg2
def test_non_transient_interface_error_is_not_tempfail(monkeypatch, capsys, streak_file):
    raising_control_plane(monkeypatch, lambda: psycopg2.InterfaceError("connection already closed"))

    assert run_main(capsys)[0] == 1
    assert not streak_file.exists()


def test_shape_and_validation_failures_keep_exit_two(monkeypatch, capsys, streak_file):
    raising_control_plane(monkeypatch, lambda: service.ResponderServiceShapeError("bad"))
    assert run_main(capsys) == (2, {"activation_mode": "monitoring_only", "error": "shape_failure", "would_execute": False})

    raising_control_plane(monkeypatch, lambda: ValueError("bad limit"))
    assert run_main(capsys) == (2, {"activation_mode": "monitoring_only", "error": "validation_failure", "would_execute": False})
    assert not streak_file.exists()


def test_transient_classification_survives_a_stubbed_psycopg2_without_operational_error(monkeypatch, capsys, streak_file):
    # Other tests stub psycopg2 with only ``connect``; classification must not crash.
    stub_psycopg2(monkeypatch)
    raising_control_plane(monkeypatch, lambda: OSError("unavailable"))

    assert run_main(capsys) == (1, {"activation_mode": "monitoring_only", "error": "database_failure", "would_execute": False})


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
        "__future__", "argparse", "json", "uuid", "dataclasses", "typing", "os", "signal", "stat", "psycopg2",
        "incident_lease", "incident_remediation", "incident_responder", "incident_control_plane",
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
