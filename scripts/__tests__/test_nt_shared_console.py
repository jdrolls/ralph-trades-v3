import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
TOOLS = ROOT / "scripts" / "ninjatrader-console"


def load(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


lease = load("nt_ui_lease")
record = load("record_computer_use")


class Clock:
    def __init__(self, value=1000.0): self.value = value
    def __call__(self): return self.value


def store(tmp_path, clock=None, human=lambda: False, rdp=lambda: False, ready=lambda: True):
    return lease.LeaseStore(tmp_path / "lease.json", clock=clock or Clock(),
        human_input_active=human, rdp_active=rdp, console_ready=ready)


def test_transitions_and_generation(tmp_path):
    s = store(tmp_path)
    assert s.status()["state"] == lease.FREE
    owned = s.acquire("agent-1")
    assert owned["state"] == lease.AGENT_OWNED
    assert s.heartbeat("agent-1", owned["generation"])["generation"] == owned["generation"]
    assert s.release("agent-1", owned["generation"])["state"] == lease.FREE


@pytest.mark.parametrize("owner", ["", " space", "x" * 129, "bad$", None])
def test_owner_validation(owner):
    with pytest.raises(lease.LeaseError): lease.validate_owner(owner)


@pytest.mark.parametrize("value", [True, -1, 1.0, None])
def test_generation_validation(value):
    with pytest.raises(lease.LeaseError): lease.validate_generation(value)


def test_atomic_concurrent_acquire(tmp_path):
    s = store(tmp_path); results = []
    barrier = threading.Barrier(2)
    def run(owner):
        barrier.wait()
        try: s.acquire(owner); results.append("won")
        except lease.LeaseError: results.append("lost")
    threads = [threading.Thread(target=run, args=(f"agent-{n}",)) for n in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    assert sorted(results) == ["lost", "won"]


@pytest.mark.parametrize("mutate", [
    lambda x: "{",
    lambda x: json.dumps(dict(x, state="UNKNOWN")),
    lambda x: json.dumps(dict(x, generation=True)),
    lambda x: json.dumps(dict(x, observed_at=float("nan"))),
    lambda x: json.dumps(dict(x, observed_at=x["updated_at"] - 1)),
    lambda x: json.dumps(dict(x, observed_at=x["observed_at"] + 99)),
])
def test_malformed_future_and_clock_regressed_fail_closed(tmp_path, mutate):
    clock = Clock(); s = store(tmp_path, clock)
    state = lease.default_state(clock())
    s.path.write_text(mutate(state), encoding="utf-8")
    with pytest.raises(lease.LeaseError): s.status()


def test_stale_agent_state_fails(tmp_path):
    clock = Clock(); s = store(tmp_path, clock)
    owned = s.acquire("agent")
    clock.value += 31
    with pytest.raises(lease.LeaseError): s.status()


@pytest.mark.parametrize("kind", ["human", "rdp"])
def test_acquire_latches_human_takeover(tmp_path, kind):
    s = store(tmp_path, human=lambda: kind == "human", rdp=lambda: kind == "rdp")
    with pytest.raises(lease.LeaseError): s.acquire("agent")
    assert json.loads(s.path.read_text())["state"] == lease.HUMAN_OWNED


def test_disconnect_does_not_clear_human_and_recovery_is_explicit(tmp_path):
    s = store(tmp_path)
    s.suspend_for_rdp()
    assert s.monitor_once()["state"] == lease.HUMAN_OWNED
    assert s.recover_console()["state"] == lease.FREE


def test_recovery_requires_no_rdp_and_console_readiness(tmp_path):
    for rdp, ready in ((True, True), (False, False)):
        s = store(tmp_path / f"{rdp}-{ready}", rdp=lambda r=rdp: r, ready=lambda q=ready: q)
        s.suspend_for_rdp()
        with pytest.raises(lease.LeaseError): s.recover_console()


def test_monitor_probe_error_latches_human(tmp_path):
    def broken(): raise OSError("probe")
    s = store(tmp_path, human=broken); s.acquire = lambda owner: None
    now = s.clock(); s.path.parent.mkdir(parents=True, exist_ok=True)
    s.path.write_text(json.dumps({"state": lease.AGENT_OWNED, "owner": "agent", "generation": 1,
        "updated_at": now, "observed_at": now, "reason": "test"}))
    with pytest.raises(lease.LeaseError): s.monitor_once()
    assert json.loads(s.path.read_text())["state"] == lease.HUMAN_OWNED


class Capture:
    def __init__(self, path, *, initiated=True, early=False):
        self.path = path; self.early = early; self.initiated = initiated; self.terminated = False
    def poll(self): return 1 if self.early else (0 if self.terminated else None)
    def output_initiated(self): return self.initiated
    def terminate(self): self.terminated = True
    def wait(self, timeout=None): return 0


def controller(tmp_path, *, initiated=True, early=False):
    s = store(tmp_path); owned = s.acquire("agent")
    def factory(path):
        path.write_bytes(b"video")
        return Capture(path, initiated=initiated, early=early)
    return s, owned, record.RecordingController(s, tmp_path / "audit", capture_factory=factory,
        secrets=("TOPSECRET",), patterns=(r"password\s*=" ,))


def test_recording_requires_lease_and_capture_health(tmp_path):
    s = store(tmp_path)
    c = record.RecordingController(s, tmp_path / "audit", capture_factory=lambda p: Capture(p))
    with pytest.raises(record.RecordingError): c.start(owner="agent", generation=1, incident_id="inc")
    _, owned, c = controller(tmp_path / "bad", initiated=False)
    with pytest.raises(record.RecordingError): c.start(owner="agent", generation=owned["generation"], incident_id="inc")


def test_assert_safe_takeover_and_generation(tmp_path):
    s, owned, c = controller(tmp_path)
    session = c.start(owner="agent", generation=owned["generation"], incident_id="inc")
    record.assert_safe(session)
    s.suspend_for_rdp()
    with pytest.raises(record.RecordingError): record.assert_safe(session)


def test_finalize_scrub_and_evidence(tmp_path):
    _, owned, c = controller(tmp_path)
    session = c.start(owner="agent", generation=owned["generation"], incident_id="inc")
    evidence = session.finalize(scrub_input=["ordinary window text"])
    assert evidence["approved"] and len(evidence["recording_sha256"]) == 64
    assert json.loads(session.evidence_path.read_text())["lease_generation"] == owned["generation"]


@pytest.mark.parametrize("text", [None, [], ["TOPSECRET"], ["password = hello"]])
def test_scrub_failures_preserve_not_clean_evidence(tmp_path, text):
    _, owned, c = controller(tmp_path)
    session = c.start(owner="agent", generation=owned["generation"], incident_id="inc")
    with pytest.raises(record.RecordingError): session.finalize(scrub_input=text)
    assert json.loads(session.evidence_path.read_text())["approved"] is False


def test_empty_and_early_capture_fail(tmp_path):
    s = store(tmp_path); owned = s.acquire("agent")
    c = record.RecordingController(s, tmp_path / "audit", capture_factory=lambda p: Capture(p))
    session = c.start(owner="agent", generation=owned["generation"], incident_id="inc")
    with pytest.raises(record.RecordingError): session.finalize(scrub_input=["clean"])
    _, owned2, c2 = controller(tmp_path / "early", early=True)
    with pytest.raises(record.RecordingError): c2.start(owner="agent", generation=owned2["generation"], incident_id="inc")


def test_retention_boundary_old_and_symlink_safety(tmp_path):
    root = tmp_path / "audit"; recordings = root / "recordings"; evidence = root / "evidence"
    recordings.mkdir(parents=True); evidence.mkdir()
    now = 10_000_000.0; cutoff = now - 90 * 86400
    boundary = recordings / "boundary.mkv"; boundary.write_text("keep"); os.utime(boundary, (cutoff, cutoff))
    old = evidence / "old.json"; old.write_text("old"); os.utime(old, (cutoff - 1, cutoff - 1))
    outside = tmp_path / "outside"; outside.write_text("safe")
    (recordings / "link").symlink_to(outside)
    removed = record.prune_retention(root, now=now)
    assert old in removed and boundary.exists() and outside.read_text() == "safe"


def test_ps51_interactive_registration_contract():
    text = (TOOLS / "Install-RalphSharedConsole.ps1").read_text()
    registration = next(line for line in text.splitlines() if "New-ScheduledTaskPrincipal -UserId" in line)
    assert "-LogonType Interactive " in registration
    assert "InteractiveToken" not in registration
    assert "$principal.LogonType -ne 'InteractiveToken'" in text
    assert "New-ScheduledTaskTrigger -AtLogOn -User $identity.Account" in text
