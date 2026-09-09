from __future__ import annotations

import ast
import stat
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_buzz_consumer as consumer  # noqa: E402
from alert_envelope import build_alert_envelope, serialize_alert_envelope  # noqa: E402
from incident_buzz_consumer import (  # noqa: E402
    BuzzConsumerConfig,
    BuzzConsumerConfigurationError,
    BuzzConsumerReport,
    BuzzConsumerTransportError,
    consume_trusted_buzz,
    load_responder_buzz_config,
)
from incident_observer import AlertFire, IntakeReport  # noqa: E402

AUTHOR = "a" * 64
EVENT_ID = "b" * 64
ALERT_EVENT_ID = "00000000-0000-4000-8000-000000000001"
CHANNEL_ID = "9803fda3-a655-404e-a30a-1edd356c79c6"


def payload():
    return build_alert_envelope(
        alert_type="stale_tick_detected", subject_id="MNQ", severity="CRITICAL", source="watchdog",
        alert_event_id=ALERT_EVENT_ID, host="test", detected_at="2026-08-13T21:00:00Z",
        details={"age_seconds": 91},
    )


def event(*, event_id=EVENT_ID, author=AUTHOR, created_at=1_000, content=None):
    return {
        "id": event_id, "pubkey": author, "created_at": created_at, "kind": 9, "tags": [],
        "content": content or f"`RALPH_ALERT_ENVELOPE_V1 {serialize_alert_envelope(payload())}`",
    }


def config() -> BuzzConsumerConfig:
    return BuzzConsumerConfig("/bin/true", "https://relay.invalid", CHANNEL_ID, "key", AUTHOR)


def callbacks():
    fire = AlertFire(1, datetime(2026, 8, 13, tzinfo=timezone.utc), payload())
    calls = []
    return fire, calls, lambda identifier: fire if identifier == ALERT_EVENT_ID else None, lambda row: (calls.append(row), IntakeReport(1, 1, 0, 0))[1]


def clear_shared_buzz_environment(monkeypatch):
    """Isolate responder config tests from the alert-sink safety fixture."""
    for name in consumer._SHARED_BUZZ_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


def test_consumer_accepts_once_and_rejects_duplicate_stale_and_untrusted(monkeypatch):
    fire, calls, lookup, intake = callbacks()
    pages = [[event(), event(), event(event_id="c" * 64, created_at=700), event(event_id="d" * 64, author="e" * 64)]]
    monkeypatch.setattr("incident_buzz_consumer._page", lambda *_args, **_kwargs: pages.pop(0) if pages else [])

    report = consume_trusted_buzz(config(), lookup_fire=lookup, intake_immediately=intake, now=lambda: 1_000)

    assert report == BuzzConsumerReport(accepted_count=1, rejected_count=3, pages=1, events_seen=2)
    assert calls == [fire]


def test_consumer_rejects_trusted_event_without_the_exact_durable_row(monkeypatch):
    monkeypatch.setattr("incident_buzz_consumer._page", lambda *_args, **_kwargs: [event()])
    with pytest.raises(BuzzConsumerTransportError, match="durable correlation"):
        consume_trusted_buzz(config(), lookup_fire=lambda _event_id: None, intake_immediately=lambda _fire: IntakeReport(1, 1, 0, 0), now=lambda: 1_000)


def test_consumer_fails_loud_when_page_bound_does_not_reach_window(monkeypatch):
    # Shrink the constants only in this unit test so three full pages can fit
    # inside the otherwise fixed two-minute delivery window.
    monkeypatch.setattr("incident_buzz_consumer.MAX_PAGE_SIZE", 2)
    monkeypatch.setattr("incident_buzz_consumer.MAX_PAGES", 3)
    pages = [
        [event(event_id=f"{index:064x}", created_at=999 - index) for index in range(page * 2, page * 2 + 2)]
        for page in range(3)
    ]
    monkeypatch.setattr("incident_buzz_consumer._page", lambda *_args, **_kwargs: pages.pop(0))
    _fire, _calls, lookup, intake = callbacks()
    with pytest.raises(BuzzConsumerTransportError, match="page bound"):
        consume_trusted_buzz(config(), lookup_fire=lookup, intake_immediately=intake, now=lambda: 1_000)


def test_config_requires_owner_only_dedicated_complete_contract(tmp_path, monkeypatch):
    clear_shared_buzz_environment(monkeypatch)
    binary = tmp_path / "buzz"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    key = tmp_path / "key"
    key.write_text("private-key\n")
    key.chmod(0o600)
    environment = tmp_path / "responder.env"
    environment.write_text(
        f"RALPH_RESPONDER_BUZZ_BIN={binary}\nRALPH_RESPONDER_BUZZ_RELAY_URL=https://relay.invalid\n"
        f"RALPH_RESPONDER_BUZZ_CHANNEL={CHANNEL_ID}\nRALPH_RESPONDER_BUZZ_KEY_FILE={key}\n"
        f"RALPH_RESPONDER_BUZZ_TRUSTED_AUTHOR={AUTHOR}\n"
    )
    environment.chmod(0o600)
    monkeypatch.setenv("RALPH_RESPONDER_BUZZ_ENV", str(environment))
    # Arbitrary Buzz-prefixed telemetry is not credential/config state and
    # must not make the dedicated contract depend on the ambient environment.
    monkeypatch.setenv("BUZZ_TRACE_ID", "trace-only")

    loaded = load_responder_buzz_config()
    assert loaded.channel == CHANNEL_ID and loaded.private_key == "private-key"

    # The legacy alert-sink config and a process-level private key must never
    # be able to substitute for the responder-only contract.
    for shared_name in ("RALPH_BUZZ_ALERT_ENV", "BUZZ_PRIVATE_KEY"):
        monkeypatch.setenv(shared_name, "shared")
        with pytest.raises(BuzzConsumerConfigurationError, match="shared"):
            load_responder_buzz_config()
        monkeypatch.delenv(shared_name)
    environment.chmod(0o644)
    with pytest.raises(BuzzConsumerConfigurationError, match="owner-only"):
        load_responder_buzz_config()


@pytest.mark.parametrize("channel", ["ralph-alerts", "not-a-uuid", CHANNEL_ID.upper()])
def test_config_rejects_noncanonical_or_invalid_channel_uuid(tmp_path, monkeypatch, channel):
    clear_shared_buzz_environment(monkeypatch)
    binary = tmp_path / "buzz"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    key = tmp_path / "key"
    key.write_text("private-key\n")
    key.chmod(0o600)
    environment = tmp_path / "responder.env"
    environment.write_text(
        f"RALPH_RESPONDER_BUZZ_BIN={binary}\nRALPH_RESPONDER_BUZZ_RELAY_URL=https://relay.invalid\n"
        f"RALPH_RESPONDER_BUZZ_CHANNEL={channel}\nRALPH_RESPONDER_BUZZ_KEY_FILE={key}\n"
        f"RALPH_RESPONDER_BUZZ_TRUSTED_AUTHOR={AUTHOR}\n"
    )
    environment.chmod(0o600)
    monkeypatch.setenv("RALPH_RESPONDER_BUZZ_ENV", str(environment))

    with pytest.raises(BuzzConsumerConfigurationError, match="channel is invalid"):
        load_responder_buzz_config()


def test_page_passes_configured_uuid_as_cli_channel_argument(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout=b"[]")

    monkeypatch.setattr(consumer.subprocess, "run", fake_run)

    assert consumer._page(config(), since=100, before=200) == []
    command = captured["command"]
    channel_index = command.index("--channel")
    assert command[channel_index + 1] == CHANNEL_ID
    assert captured["kwargs"]["timeout"] == consumer.REQUEST_TIMEOUT_SECONDS
    assert captured["kwargs"]["env"] == {
        "PATH": "/usr/bin:/bin",
        "BUZZ_RELAY_URL": "https://relay.invalid",
        "BUZZ_PRIVATE_KEY": "key",
    }


@pytest.mark.parametrize("response", [
    {"returncode": 2, "stdout": b""},
    {"returncode": 0, "stdout": b"x" * (consumer.MAX_RESPONSE_BYTES + 1)},
    {"returncode": 0, "stdout": b"not-json"},
    {"returncode": 0, "stdout": b'{"object": true}'},
], ids=["relay-error", "oversize", "malformed", "invalid-shape"])
def test_page_read_failures_raise_relay_unavailable(monkeypatch, response):
    # A relay outage must degrade (BuzzRelayUnavailableError), not masquerade
    # as a durable-correlation anomaly on the loud base class (#1747).
    monkeypatch.setattr(consumer.subprocess, "run", lambda *_a, **_k: SimpleNamespace(**response))

    with pytest.raises(consumer.BuzzRelayUnavailableError):
        consumer._page(config(), since=100, before=200)


def test_page_timeout_raises_relay_unavailable(monkeypatch):
    def fake_run(*_args, **_kwargs):
        raise consumer.subprocess.TimeoutExpired(cmd="buzz", timeout=consumer.REQUEST_TIMEOUT_SECONDS)

    monkeypatch.setattr(consumer.subprocess, "run", fake_run)

    with pytest.raises(consumer.BuzzRelayUnavailableError):
        consumer._page(config(), since=100, before=200)


def test_config_rejects_unknown_or_missing_config_keys(tmp_path, monkeypatch):
    clear_shared_buzz_environment(monkeypatch)
    config_file = tmp_path / "bad.env"
    config_file.write_text("UNRELATED=value\n")
    config_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("RALPH_RESPONDER_BUZZ_ENV", str(config_file))
    with pytest.raises(BuzzConsumerConfigurationError, match="incomplete or over-permissive"):
        load_responder_buzz_config()


def test_config_absent_env_var_retires_intake_without_error(monkeypatch):
    # Buzz is retired (#1747): an absent RALPH_RESPONDER_BUZZ_ENV is the
    # explicit retirement signal and must disable intake, not fail the cycle.
    clear_shared_buzz_environment(monkeypatch)
    monkeypatch.delenv("RALPH_RESPONDER_BUZZ_ENV", raising=False)

    assert load_responder_buzz_config() is None


def test_consumer_has_no_operational_capability_imports():
    tree = ast.parse((SCRIPTS / "incident_buzz_consumer.py").read_text())
    imports = {
        (alias.name if isinstance(node, ast.Import) else (node.module or "")).split(".")[0]
        for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }
    assert not imports & {"requests", "broker", "ssh", "github", "deploy", "openai", "paramiko"}
