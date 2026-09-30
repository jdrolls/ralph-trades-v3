"""Full lifecycle: real policy/backend/risk/recorder, fake external boundaries."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/ninjatrader-console")]
import nt_heartbeat_maintenance as policy
from nt_heartbeat_deploy_windows import Backend, STAGED, ACTIVE, DLL, REQUIRED_MARKERS
from record_computer_use import ComputerUseRecorder
from nt_ui_lease import AGENT_OWNED, HUMAN_OWNED
from test_nt_heartbeat_maintenance import Client, request, SECRET
from test_nt_heartbeat_deploy_windows import Probe, SOURCE_OLD


def lifecycle(tmp_path, *, compile_failure=False, takeover=False, delay_launch=False, launch_takeover=False, takeover_risk=False, source_takeover=False):
    probe = Probe()
    probe.t = 200
    probe.files[STAGED] = (ROOT / "services/nt-webhook/RalphTickHeartbeatExporter.cs").read_bytes()
    assert hashlib.sha256(probe.files[STAGED]).hexdigest() == policy.EXPECTED_ARTIFACT_SHA
    probe.proc = [{"pid": 44, "name": "NinjaTrader.exe", "start_ticks": 100, "session": "2", "user_sid": "S-1-5-21"}]
    raw = request(machine_hostname="NINJATRADER-JDR", user_sid="S-1-5-21", nt_pid=44,
                  session_id=2, process_start_ticks=100, old_source_sha=hashlib.sha256(SOURCE_OLD).hexdigest(),
                  fills_sha="b" * 64, compile_input_digest="c" * 64)
    class NativeClient(Client):
        offline = False
        def get_accounts(self, **kwargs):
            assert not self.offline, "risk REST must not run after NT closes"
            if takeover_risk and "compile" in ui.calls and not self.offline and self.n >= 1:
                lease.state = HUMAN_OWNED
            return super().get_accounts(**kwargs)
    client = NativeClient()
    class Lease:
        state = AGENT_OWNED
        released = False
        def acquire(self, owner): return {"generation": 1}
        def status(self): return {"state": self.state, "generation": 1}
        def heartbeat(self, generation): pass
        def release(self, generation): self.released = True
    lease = Lease()
    original_atomic_replace = probe.atomic_replace
    def fenced_atomic_replace(source, target, *, expected_sha):
        if source_takeover and target == ACTIVE:
            lease.state = HUMAN_OWNED
        return original_atomic_replace(source, target, expected_sha=expected_sha)
    probe.atomic_replace = fenced_atomic_replace
    class Handle:
        alive = True
        def is_alive(self): return self.alive
        def stop(self): self.alive = False
    class Capture:
        def start(self, path): path.write_bytes(b"synthetic capture boundary"); return Handle()
    artifacts = {}
    for group in ("metadata", "logs", "ocr_text"):
        path = tmp_path / group; path.write_text("clean boundary evidence")
        artifacts[group] = [path]
    recorder = ComputerUseRecorder(tmp_path / "evidence", lease, Capture(), [r"SECRET=[^ ]+"], clock=probe.now)
    sessions = []
    def factory(grant):
        session = recorder.session(grant.request_id, "heartbeat-" + grant.request_id, artifacts, True, heartbeat_interval=.05)
        sessions.append(session)
        return session
    backend = Backend(probe, timeout=1)
    class UI:
        calls = []
        def prepare_actions(self): return ["open_new", "open_editor", "compile"]
        def ui_action(self, name):
            self.calls.append(name)
            if name == "compile":
                if not compile_failure:
                    probe.files[DLL] = b"x" + (policy.EXPECTED_VERSION + " " + " ".join(REQUIRED_MARKERS)).encode("utf-16le")
                    probe.mtimes[DLL] = 199
                if takeover: lease.state = HUMAN_OWNED
            return True
        def assert_compile_clean(self): return True
        def ui_close_owned_window(self):
            self.calls.append("close")
            probe.proc = []; client.offline = True
            return True
    ui = UI(); ui.calls = []; backend.ui = ui
    real_hashes = probe.input_hashes
    def input_hashes():
        values = real_hashes()
        if backend._closed:
            if delay_launch: probe.t += 36
            if launch_takeover: lease.state = HUMAN_OWNED
        return values
    probe.input_hashes = input_hashes
    def launch(executable, **kwargs):
        callback = kwargs.get("final_authorize")
        if callback is not None:
            callback()
        probe.actions.append("launch")
        probe.proc = [{"pid": 99, "name": "NinjaTrader.exe", "start_ticks": 621355968000000000 + 200 * 10_000_000,
                       "session": "2", "user_sid": "S-1-5-21"}]
        probe.runtime = {"addonVersion": policy.EXPECTED_VERSION, "ntPid": 99,
                         "ntStartUnixSeconds": 200, "configured": True}
    probe.launch = launch
    def execute():
        return policy.execute_maintenance(raw, secret=SECRET, journal=policy.AppendOnlyJournal(tmp_path / "journal"),
                backend=backend, risk_gate=policy.NativeRiskReader(client, clock=probe.now),
                recorded_session_factory=factory, clock=probe.now, kill_switch=lambda: False)
    return execute, probe, ui, lease, sessions


def test_full_lifecycle_real_seams_and_offline_restart(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path)
    result = execute()
    assert result["nt_pid"] == 99 and result["result"] == "loaded"
    assert ui.calls == ["open_new", "open_editor", "compile", "close"]
    assert probe.actions == ["launch"] and lease.released
    assert probe.files[ACTIVE] == probe.files[STAGED]
    assert sessions[0].evidence["scrub_verdict"] == "clean"
    assert len(result["recording_sha256"]) == 64
    assert [json.loads(x)["event"] for x in (tmp_path / "journal").read_text().splitlines()] == ["claim", "success"]
    with pytest.raises(policy.PolicyError): execute()


def test_full_lifecycle_compile_failure_restores_without_restart(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path, compile_failure=True)
    with pytest.raises(policy.MaintenanceUnknown): execute()
    assert probe.files[ACTIVE] == SOURCE_OLD and probe.actions == []
    assert "close" not in ui.calls and lease.released
    assert json.loads((tmp_path / "journal").read_text().splitlines()[-1])["event"] == "unknown"


def test_full_lifecycle_takeover_prevents_close_and_launch(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path, takeover=True)
    with pytest.raises(policy.MaintenanceUnknown): execute()
    assert "close" not in ui.calls and probe.actions == []
    assert sessions[0].evidence["scrub_verdict"] == "not_clean"


def test_launch_preparation_expiry_blocks_popen_and_consumes_request(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path, delay_launch=True)
    with pytest.raises(policy.MaintenanceUnknown):
        execute()
    assert probe.actions == []
    assert sessions[0].evidence["scrub_verdict"] == "clean"
    with pytest.raises(policy.PolicyError):
        execute()


def test_launch_hash_takeover_blocks_popen(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path, launch_takeover=True)
    with pytest.raises(policy.MaintenanceUnknown): execute()
    assert "close" in ui.calls and probe.actions == []


def test_takeover_during_final_native_risk_read_blocks_close_and_launch(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path, takeover_risk=True)
    with pytest.raises(policy.MaintenanceUnknown):
        execute()
    assert "compile" in ui.calls and "close" not in ui.calls and probe.actions == []


def test_takeover_at_source_write_fence_preserves_old_source(tmp_path):
    execute, probe, ui, lease, sessions = lifecycle(tmp_path, source_takeover=True)
    with pytest.raises(policy.MaintenanceUnknown):
        execute()
    assert probe.files[ACTIVE] == SOURCE_OLD
    assert "close" not in ui.calls and probe.actions == []
    assert lease.released
    assert json.loads((tmp_path / "journal").read_text().splitlines()[-1])["event"] == "unknown"


def test_actual_http_reader_matches_documented_native_risk_payloads():
    # Official NT8 schemas: /accounts has id/name/status; snapshot epoch is
    # Unix milliseconds and rich account metadata is nested in each card.
    from test_nt_heartbeat_native_read import Response, make_reader
    grant = policy.validate_grant(request(issued_at=100, expires_at=500), secret=SECRET, now=200)
    inventory = {"success": True, "accounts": [{"id": i, "name": n, "status": "Enabled"}
                    for i, n in ((1, "Apex-1"), (2, "Apex-2"))]}
    snapshot = {"success": True, "type": "snapshot", "timestamp": "1970-01-01T00:03:20Z", "epoch": 200000,
        "accounts": [{"account": {"id": i, "name": n, "status": "Enabled", "type": "NinjaTrader.Cbi.Account",
            "connectionStatus": "Connected", "isAccountFlat": True, "provider": "Simulator", "item": {}}, "positions": []}
            for i, n in ((1, "Apex-1"), (2, "Apex-2"))]}
    orders = {"success": True, "count": 0, "orders": []}
    reader, calls = make_reader([Response(x) for x in (inventory, snapshot, orders, snapshot, orders, inventory)])
    result = policy.NativeRiskReader(reader, clock=lambda: 200).read(grant)
    assert len(result["accounts"]) == 2 and len(calls) == 6
