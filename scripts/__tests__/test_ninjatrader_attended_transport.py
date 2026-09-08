"""Attended protocol security regressions; no host, GUI, or database actions."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ninjatrader_recovery_transport import (
    ClaimJournal, TransportError, canonical, open_packet, seal,
    validate_attendance, validate_challenge, validate_permit,
)
from ninjatrader_recovery_observer import validate_frame

KEY = b"t" * 32
NOW = 1800000000


def challenge():
    return {"nonce": "12345678901234567890123456789012", "session_id": 3, "worker_pid": 999,
            "issued_at": NOW - 1, "expires_at": NOW + 100, "host": "nt-windows", "mode": "attended_console"}


def permit():
    return {**{name: str(uuid.uuid4()) for name in ("claim_id", "intent_id", "grant_id", "lease_id", "observer_run_id")},
            "operation": "ninjatrader_close", "host": "nt-windows", "process_id": 100,
            "process_started_at": datetime.fromtimestamp(NOW - 100, timezone.utc).isoformat(),
            "session_id": 3, "nonce": challenge()["nonce"], "gate_evidence_id": "gate-1",
            "issued_at": NOW - 1, "expires_at": NOW + 9}


def ack(p):
    return {"nonce": challenge()["nonce"], "session_id": 3, "worker_pid": 999,
            "claim_id": p["claim_id"], "issued_at": NOW - 1, "expires_at": NOW + 1,
            "capture_sha256": "a" * 64, "observer_run_id": p["observer_run_id"],
            "foreground_pid": 50, "foreground_window_id": 123, "window_title_sha256": "b" * 64, "mode": "attended_console"}


def test_exact_authenticated_binding_and_durable_one_shot(tmp_path):
    ch, p = challenge(), permit()
    assert validate_challenge(ch, NOW) == ch
    packet = canonical(seal(p, KEY, purpose="dispatch"))
    decoded = open_packet(packet, KEY, purpose="dispatch")
    assert validate_permit(decoded, ch, NOW) == p
    assert validate_attendance(ack(p), ch, p, NOW)["claim_id"] == p["claim_id"]
    ClaimJournal(tmp_path).consume(p, NOW)
    # A new process/store instance cannot repeat either the claim or intent.
    with pytest.raises(TransportError): ClaimJournal(tmp_path).consume(p, NOW)
    p["claim_id"] = str(uuid.uuid4())
    with pytest.raises(TransportError): ClaimJournal(tmp_path).consume(p, NOW)


@pytest.mark.parametrize("changes", [
    {"operation": "windows_reboot"}, {"host": "*"}, {"session_id": 4},
    {"nonce": "0" * 32}, {"expires_at": NOW}, {"expires_at": NOW + 11},
    {"issued_at": NOW + 1}, {"process_id": True}, {"process_started_at": None},
    {"process_started_at": "2026-01-01T00:00:00"}, {"session_id": True},
    {"command": "arbitrary-shell"}, {"attended": True},
])
def test_invalid_dispatch_never_becomes_authority(changes):
    p = {**permit(), **changes}
    with pytest.raises(TransportError): validate_permit(p, challenge(), NOW)


def test_purpose_and_key_separation_and_duplicate_keys():
    packet = canonical(seal(permit(), KEY, purpose="dispatch"))
    with pytest.raises(TransportError): open_packet(packet, b"o" * 32, purpose="dispatch")
    with pytest.raises(TransportError): open_packet(packet, KEY, purpose="attendance")
    with pytest.raises(TransportError): open_packet(b'{"mac":"a","mac":"b"}', KEY, purpose="dispatch")


@pytest.mark.parametrize("changes", [
    {"session_id": 4}, {"worker_pid": 998}, {"mode": "AGENT_OWNED"},
    {"claim_id": str(uuid.uuid4())}, {"observer_run_id": str(uuid.uuid4())},
    {"capture_sha256": ""}, {"expires_at": NOW + 2}, {"expires_at": NOW},
    {"attended": True}, {"nonce": "0" * 32},
])
def test_attendance_rejects_replay_staleness_and_custody_swap(changes):
    p = permit()
    with pytest.raises(TransportError): validate_attendance({**ack(p), **changes}, challenge(), p, NOW)


def frame():
    return {"started_at": NOW, "finished_at": NOW + .1, "foreground_pid": 99,
            "foreground_bundle": "com.carriez.rustdesk", "input_counters": [0] * 9,
            "ocr_sha256": "a" * 64, "foreground_window_id": 123, "window_title_sha256": "b" * 64}


def test_mac_native_frame_latches_any_input_or_app_process_change():
    f = frame()
    baseline = validate_frame(f, started=NOW, now=NOW + .2, baseline=None)
    for mutated in ({**f, "input_counters": [0] * 8 + [1]}, {**f, "foreground_pid": 100}, {**f, "foreground_window_id": 124}, {**f, "foreground_bundle": "com.carriez.RustDesk"}):
        with pytest.raises(TransportError): validate_frame(mutated, started=NOW, now=NOW + .2, baseline=baseline)
    with pytest.raises(TransportError): validate_frame(f, started=NOW, now=NOW + 3, baseline=baseline)


def test_launch_permit_can_only_bind_process_absence():
    p = {**permit(), "operation": "ninjatrader_launch"}
    with pytest.raises(TransportError): validate_permit(p, challenge(), NOW)
    p.update(process_id=None, process_started_at=None)
    validate_permit(p, challenge(), NOW)


def test_native_dispatch_never_launches_after_final_custody_refusal(monkeypatch):
    import ninjatrader_recovery_worker as worker
    p = {**permit(), "operation": "ninjatrader_launch", "process_id": None, "process_started_at": None}
    calls = []
    class Probe:
        def process_ids(self): return []
    monkeypatch.setattr(worker.WindowsNinjaTraderPlatform, "launch_normal", lambda self: calls.append("launch") or True)
    def denied(): raise TransportError("custody lost")
    with pytest.raises(TransportError): worker.dispatch_once(p, probe=Probe(), custody=(3, 100), assert_safe=denied)
    assert calls == []


def test_native_launch_requests_once_and_does_not_report_success(monkeypatch):
    import ninjatrader_recovery_worker as worker
    p = {**permit(), "operation": "ninjatrader_launch", "process_id": None, "process_started_at": None}
    calls = []
    class Probe:
        def process_ids(self): return []
    monkeypatch.setattr(worker.WindowsNinjaTraderPlatform, "launch_normal", lambda self: calls.append("launch") or True)
    result = worker.dispatch_once(p, probe=Probe(), custody=(3, 100), assert_safe=lambda: calls.append("check"))
    assert calls == ["check", "launch"]
    assert result["dispatch_state"] == "requested"
    assert "success" not in result.values()


def test_native_launch_refuses_existing_process_before_effect(monkeypatch):
    import ninjatrader_recovery_worker as worker
    p = {**permit(), "operation": "ninjatrader_launch", "process_id": None, "process_started_at": None}
    calls = []
    class Probe:
        def process_ids(self): return [100]
    monkeypatch.setattr(worker.WindowsNinjaTraderPlatform, "launch_normal", lambda self: calls.append("launch"))
    with pytest.raises(TransportError): worker.dispatch_once(p, probe=Probe(), custody=(3, 100), assert_safe=lambda: calls.append("check"))
    assert calls == []
