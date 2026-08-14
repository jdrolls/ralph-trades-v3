from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_control_plane as plane  # noqa: E402
from incident_buzz_consumer import BuzzConsumerConfig, BuzzConsumerReport  # noqa: E402

RESPONDER = "a" * 64
DORAX = "b" * 64
OWNER = "c" * 64


def write_private(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def config_file(tmp_path: Path, *, switch: Path | None = None) -> Path:
    switch = switch or tmp_path / "kill"
    path = tmp_path / "control.env"
    write_private(path, "\n".join((
        f"RALPH_RESPONDER_PUBKEY={RESPONDER}",
        f"RALPH_DORAX_PUBKEY={DORAX}",
        f"RALPH_OWNER_PUBKEY={OWNER}",
        f"RALPH_RESPONDER_HOST_KILL_SWITCH={switch}",
        "",
    )))
    return path


def test_control_config_requires_mode_0600_exact_distinct_host_local_identities(tmp_path):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    path = config_file(tmp_path, switch=switch)

    loaded = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(path)})
    assert loaded == plane.ControlPlaneConfig(RESPONDER, DORAX, OWNER, str(switch))

    path.chmod(0o644)
    with pytest.raises(plane.ControlPlaneConfigurationError, match="owner-only"):
        plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(path)})


def test_owner_pause_state_accepts_only_exact_owner_kind9_and_latest_resume():
    event = lambda identifier, author, created, content: {
        "id": identifier, "pubkey": author, "created_at": created, "kind": 9,
        "tags": [], "content": content,
    }
    paused, state = plane.owner_pause_state([
        event("d" * 64, "e" * 64, 10, "RALPH_RESPONDER_RESUME_V1"),
        event("f" * 64, OWNER, 11, "RALPH_RESPONDER_PAUSE_V1"),
        event("1" * 64, OWNER, 12, "RALPH_RESPONDER_RESUME_V1"),
    ], OWNER)
    assert (paused, state) == (False, "owner_resumed")
    assert plane.owner_pause_state([], OWNER) == (True, "owner_pause_state_missing")
    assert plane.owner_pause_state([event("f" * 64, OWNER, 1, "RALPH_RESPONDER_PAUSE_V1") | {"extra": True}], OWNER) == (True, "owner_pause_state_missing")


def test_runtime_keeps_intake_containment_and_evidence_live_during_provider_outage_and_both_pauses(tmp_path, monkeypatch):
    switch = tmp_path / "kill"
    write_private(switch, "pause\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    calls: list[str] = []
    monkeypatch.setattr(plane, "run_containment", lambda _factory, limit: calls.append(f"contain:{limit}") or [])
    monkeypatch.setattr(plane, "read_owner_pause_state", lambda *_args, **_kwargs: (True, "owner_paused"))

    def consume(_factory):
        calls.append("intake")
        return BuzzConsumerReport(accepted_count=1, events_seen=1, pages=1)

    def responder(_factory, limit, ttl):
        calls.append(f"responder:{limit}:{ttl}")
        return []

    evidence = plane.MonitoringControlPlane(lambda: object(), config).run(
        buzz_config=BuzzConsumerConfig("/bin/true", "relay", "ralph-alerts", "private", RESPONDER),
        consume_buzz=consume, run_responder=responder, limit=1, ttl_seconds=30,
        provider_available=False, now=lambda: 1_000,
    )
    payload = json.loads(plane.render_evidence(evidence))
    assert calls == ["contain:1", "intake", "responder:1:30"]
    assert payload["provider_state"] == "provider_unavailable"
    assert payload["pause"]["model_remediation_paused"] is True
    assert payload["pause"]["owner_paused"] is True and payload["pause"]["host_paused"] is True
    assert payload["would_execute"] is False


def test_runtime_rejects_mismatched_responder_trust_before_any_callback(tmp_path):
    switch = tmp_path / "kill"
    write_private(switch, "resume\n")
    config = plane.load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": str(config_file(tmp_path, switch=switch))})
    runtime = plane.MonitoringControlPlane(lambda: object(), config)
    with pytest.raises(plane.ControlPlaneStateError, match="trust binding"):
        runtime.run(
            buzz_config=BuzzConsumerConfig("/bin/true", "relay", "ralph-alerts", "private", "d" * 64),
            consume_buzz=lambda _factory: pytest.fail("intake must not run"),
            run_responder=lambda *_args: pytest.fail("responder must not run"),
            limit=1, ttl_seconds=30, provider_available=None, now=lambda: 1_000,
        )


def test_missing_or_invalid_host_kill_switch_pauses_only_model_remediation(tmp_path):
    assert plane._host_pause(str(tmp_path / "missing")) == (True, "host_kill_switch_unavailable")
    invalid = tmp_path / "invalid"
    write_private(invalid, "unexpected\n")
    assert plane._host_pause(str(invalid)) == (True, "host_kill_switch_invalid")
