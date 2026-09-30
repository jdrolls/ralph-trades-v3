from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import nt_heartbeat_maintenance as m


SECRET = b"owner-only-test-secret-0123456789012345"


def request(**changes):
    value = {
        "request_id": "123e4567-e89b-12d3-a456-426614174000", "operation": m.OPERATION, "host": m.HOST,
        "machine_hostname": m.HOST,
        "user_sid": "S-1-5-21-1", "nt_pid": 42, "session_id": 7,
        "process_start_ticks": 99, "ref": "e" * 40, "artifact_sha": m.EXPECTED_ARTIFACT_SHA,
        "version": m.EXPECTED_VERSION, "staged_source_path": m.STAGED_SOURCE,
        "market_closed_approval": "owner-closed",
        "source_path": m.NATIVE_SOURCE, "old_source_sha": "b" * 64,
        "fills_sha": "c" * 64, "compile_input_digest": "d" * 64,
        "native_accounts": ["Apex-1", "Apex-2"], "issued_at": 100.0,
        "expires_at": 500.0, "firm_approval": "owner-firm",
        "copier_approval": "owner-copier", "slippage_approval": "owner-slip",
    }
    value.update(changes)
    value["signature"] = m.sign_request(value, SECRET)
    return value


def test_rejects_extra_bool_wildcard_and_expired():
    with pytest.raises(m.PolicyError):
        m.validate_grant(request(extra="x"), secret=SECRET, now=200)
    with pytest.raises(m.PolicyError):
        m.validate_grant(request(nt_pid=True), secret=SECRET, now=200)
    with pytest.raises(m.PolicyError):
        m.validate_grant(request(native_accounts=["*"]), secret=SECRET, now=200)
    with pytest.raises(m.PolicyError):
        m.validate_grant(request(expires_at=1001), secret=SECRET, now=200)


class Client:
    def __init__(self):
        self.n = 0
    def get_accounts(self, *, raise_on_degraded):
        self.n += 1
        return {"success": True, "accounts": [{"id": 1, "name": "Apex-1", "status": "Enabled"}, {"id": 2, "name": "Apex-2", "status": "Enabled"}]}
    def get_account_detail(self, name, *, raise_on_degraded): return {"connectionStatus": "Connected"}
    def get_positions(self, account_name, *, raise_on_degraded): return []
    def get_orders(self, account_name, *, raise_on_degraded): return []
    def read_full_snapshot(self, *, raise_on_degraded):
        return {"success": True, "type": "snapshot", "epoch": 200000,
                "accounts": [{"account": {"id": i, "name": n, "type": "NinjaTrader.Cbi.Account",
                    "status": "Enabled", "connectionStatus": "Connected", "isAccountFlat": True}, "positions": []}
                    for i, n in ((1, "Apex-1"), (2, "Apex-2"))]}
    def get_all_orders(self, *, raise_on_degraded): return {"success": True, "count": 0, "orders": []}


def test_native_reader_requires_exact_empty_native_lists():
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    assert len(m.NativeRiskReader(Client(), clock=lambda: 200).read(grant)["accounts"]) == 2
    class Unsafe(Client):
        def read_full_snapshot(self, *, raise_on_degraded):
            value = super().read_full_snapshot(raise_on_degraded=raise_on_degraded)
            value["accounts"][0]["positions"] = [{"unknown": True}]
            return value
    with pytest.raises(m.PolicyError):
        m.NativeRiskReader(Unsafe(), clock=lambda: 200).read(grant)


def test_native_inventory_allows_documented_metadata_but_requires_identity():
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    class MetadataClient(Client):
        def get_accounts(self, *, raise_on_degraded):
            value = super().get_accounts(raise_on_degraded=raise_on_degraded)
            for row in value["accounts"]: row["currency"] = "USD"
            return value
    assert len(m.NativeRiskReader(MetadataClient(), clock=lambda: 200).read(grant)["accounts"]) == 2


class Journal(m.AppendOnlyJournal):
    pass


class Session:
    def __init__(self, grant): self.calls = []
    def action(self, callback):
        self.calls.append("action")
        return callback()


class Recorder:
    def __init__(self, evidence=None):
        self.evidence = evidence
        self.session = Session(None)
    def __enter__(self): return self.session
    def __exit__(self, *exc):
        if self.evidence is None: self.evidence = {"scrub_verdict": "clean", "recording_sha256": "a" * 64, "evidence_hmac_sha256": "b" * 64}
        return False


class Backend:
    def __init__(self, *, compile_error=False): self.calls = []; self.compile_error = compile_error
    def bind_effect_fence(self, callback): self.fence = callback
    def preflight(self, scope): self.calls.append("preflight")
    def backup(self, scope): self.calls.append("backup")
    def migrate_auth(self, scope): self.calls.append("migrate_auth")
    def replace_source(self, scope): self.calls.append("replace_source")
    def compile(self, scope, session):
        def effect():
            self.calls.append("compile")
            if self.compile_error: raise RuntimeError("compile")
        return session.action(effect)
    def restore_old_source(self, scope): self.calls.append("restore_old_source")
    def close(self, scope, session): return session.action(lambda: self.calls.append("close"))
    def assert_closed(self, target): self.calls.append("assert_closed")
    def launch(self, scope, *, final_authorize=None):
        if final_authorize is not None: final_authorize()
        self.calls.append("launch")
    def verify(self, scope): self.calls.append("verify"); return {"verified": True, "pid": 43}


class Risk:
    def read(self, scope, *, raise_on_degraded=True):
        return {"accounts": [{"name": n, "positions": [], "orders": []} for n in scope.native_accounts], "read_started": 200, "observed_at": 200}


def test_end_to_end_claims_before_mutation_and_is_one_shot(tmp_path):
    grant = request()
    path = tmp_path / "journal.jsonl"
    backend, sessions = Backend(), []
    out = m.execute_maintenance(grant, secret=SECRET, journal=Journal(path), backend=backend,
            risk_gate=Risk(), recorded_session_factory=lambda g: Recorder(), clock=lambda: 200, kill_switch=lambda: False)
    assert out["result"] == "loaded"
    assert json.loads(path.read_text().splitlines()[0])["event"] == "claim"
    assert backend.calls[:6] == ["preflight", "backup", "migrate_auth", "replace_source", "compile", "close"]
    assert backend.calls[6:9] == ["assert_closed", "assert_closed", "launch"]
    with pytest.raises(m.PolicyError):
        m.execute_maintenance(grant, secret=SECRET, journal=Journal(path), backend=backend,
            risk_gate=Risk(), recorded_session_factory=lambda g: Recorder(), clock=lambda: 200, kill_switch=lambda: False)


def test_parsed_grant_with_integer_lease_times_executes(tmp_path):
    parsed = m.validate_grant(request(issued_at=100, expires_at=500), secret=SECRET, now=200)
    out = m.execute_maintenance(parsed, secret=SECRET, journal=Journal(tmp_path / "j"), backend=Backend(),
        risk_gate=Risk(), recorded_session_factory=lambda g: Recorder(), clock=lambda: 200, kill_switch=lambda: False)
    assert out["result"] == "loaded"


def test_claim_is_atomic_under_concurrency_and_has_stable_metadata(tmp_path):
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    journal = Journal(tmp_path / "journal.jsonl")
    def claim():
        try:
            journal.claim(grant)
            return True
        except m.PolicyError:
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: claim(), range(8)))
    assert sum(results) == 1
    claim_files = list(tmp_path.glob("*.claim"))
    assert len(claim_files) == 1
    claim = json.loads(claim_files[0].read_text())
    assert claim["request_id"] == grant.request_id
    assert len(claim["claim_id"]) == 36
    assert len(claim["canonical_request_hash"]) == 64


def test_refuses_malformed_existing_journal_and_symlink_ancestor(tmp_path):
    malformed = tmp_path / "bad.jsonl"
    malformed.write_text("not-json\n")
    with pytest.raises(m.PolicyError):
        Journal(malformed).append({"event": "claim", "request_id": "x"})
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(m.PolicyError):
        Journal(link / "journal.jsonl").claim(m.validate_grant(request(), secret=SECRET, now=200))


def test_claim_works_when_platform_has_no_o_nofollow(tmp_path, monkeypatch):
    monkeypatch.delattr(m.os, "O_NOFOLLOW", raising=False)
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    Journal(tmp_path / "journal.jsonl").claim(grant)


def test_journal_write_failure_leaves_claim_nonreplayable(tmp_path, monkeypatch):
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    journal = Journal(tmp_path / "journal.jsonl")
    monkeypatch.setattr(journal, "_append_locked", lambda event: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        journal.claim(grant)
    with pytest.raises(m.PolicyError):
        journal.claim(grant)


def test_claim_cannot_be_replayed_after_either_witness_is_deleted(tmp_path):
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    path = tmp_path / "journal.jsonl"
    Journal(path).claim(grant)
    sidecar = next(tmp_path.glob("*.claim"))
    sidecar.unlink()
    with pytest.raises(m.PolicyError): Journal(path).claim(grant)
    sidecar.write_text("recreated")
    path.unlink()
    with pytest.raises(m.PolicyError): Journal(path).claim(grant)


def test_expiry_during_risk_read_has_no_backend_effect(tmp_path):
    grant = request()
    backend = Backend()
    now = [200]
    class ExpiringRisk(Risk):
        def read(self, scope, *, raise_on_degraded=True):
            now[0] = 600
            return super().read(scope, raise_on_degraded=raise_on_degraded)
    with pytest.raises(m.MaintenanceUnknown):
        m.execute_maintenance(grant, secret=SECRET, journal=Journal(tmp_path / "j"), backend=backend,
            risk_gate=ExpiringRisk(), recorded_session_factory=lambda g: Recorder(), clock=lambda: now[0], kill_switch=lambda: False)
    assert backend.calls == []


def test_compile_failure_restores_without_close_or_launch(tmp_path):
    backend = Backend(compile_error=True)
    with pytest.raises(m.MaintenanceUnknown):
        m.execute_maintenance(request(), secret=SECRET, journal=Journal(tmp_path / "j"), backend=backend,
            risk_gate=Risk(), recorded_session_factory=lambda g: Recorder(), clock=lambda: 200, kill_switch=lambda: False)
    assert "restore_old_source" in backend.calls
    assert "close" not in backend.calls and "launch" not in backend.calls


def test_failed_recording_evidence_is_unknown_after_effects(tmp_path):
    backend = Backend()
    with pytest.raises(m.MaintenanceUnknown):
        m.execute_maintenance(request(), secret=SECRET, journal=Journal(tmp_path / "j"), backend=backend,
            risk_gate=Risk(), recorded_session_factory=lambda g: Recorder({"scrub_verdict": "not_clean"}), clock=lambda: 200, kill_switch=lambda: False)
    assert "launch" in backend.calls


def test_missing_granted_account_fails_before_effects(tmp_path):
    backend = Backend()
    class IncompleteRisk(Risk):
        def read(self, scope, *, raise_on_degraded=True):
            value = super().read(scope, raise_on_degraded=raise_on_degraded)
            value["accounts"] = value["accounts"][:-1]
            return value
    with pytest.raises(m.MaintenanceUnknown):
        m.execute_maintenance(request(), secret=SECRET, journal=Journal(tmp_path / "j"), backend=backend,
            risk_gate=IncompleteRisk(), recorded_session_factory=lambda g: Recorder(), clock=lambda: 200, kill_switch=lambda: False)
    assert backend.calls == []


def test_real_computer_use_recorder_context_finalizes_clean(tmp_path):
    sys.path.insert(0, str(Path(__file__).parents[1] / "ninjatrader-console"))
    from nt_ui_lease import AGENT_OWNED
    from record_computer_use import ComputerUseRecorder

    class Lease:
        def __init__(self): self.generation = 1
        def acquire(self, owner): return {"generation": self.generation}
        def status(self): return {"state": AGENT_OWNED, "generation": self.generation}
        def heartbeat(self, generation): assert generation == self.generation
        def release(self, generation): assert generation == self.generation

    class Handle:
        def __init__(self): self.alive = True
        def is_alive(self): return self.alive
        def stop(self): self.alive = False

    class Capture:
        def start(self, path):
            path.write_bytes(b"recorded computer use")
            return Handle()

    artifacts = {}
    for name in ("metadata", "logs", "ocr_text"):
        path = tmp_path / name
        path.write_text("safe evidence")
        artifacts[name] = [str(path)]
    recorder = ComputerUseRecorder(tmp_path / "evidence", Lease(), Capture(), [r"SECRET=[^ ]+"])
    with recorder.session("incident-1977", "session-1", artifacts, True, heartbeat_interval=0.05) as session:
        session.action(lambda: True)
    assert session.evidence["scrub_verdict"] == "clean"
    assert len(session.evidence["recording_sha256"]) == 64


def test_native_reader_rejects_delayed_final_inventory():
    now = [200.0]
    class DelayedClient(Client):
        reads = 0
        def get_accounts(self, **kwargs):
            self.reads += 1
            if self.reads == 2: now[0] += 6
            return super().get_accounts(**kwargs)
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    with pytest.raises(m.PolicyError):
        m.NativeRiskReader(DelayedClient(), clock=lambda: now[0]).read(grant)
