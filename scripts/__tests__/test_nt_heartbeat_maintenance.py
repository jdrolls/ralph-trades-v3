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
        "process_start_ticks": 99, "ref": "e" * 40, "artifact_sha": "a" * 64,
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


def test_native_reader_requires_exact_empty_native_lists():
    grant = m.validate_grant(request(), secret=SECRET, now=200)
    assert len(m.NativeRiskReader(Client(), clock=lambda: 200).read(grant)["accounts"]) == 2
    class Unsafe(Client):
        def get_positions(self, account_id, *, raise_on_degraded): return [{"unknown": True}]
    with pytest.raises(m.PolicyError):
        m.NativeRiskReader(Unsafe(), clock=lambda: 200).read(grant)


class Journal(m.AppendOnlyJournal):
    pass


class Session:
    def __init__(self, grant): self.calls = []
    def action(self, name, callback):
        self.calls.append(name)
        return callback()


class Backend:
    def __init__(self): self.calls = []
    def __getattr__(self, name):
        def call(scope):
            self.calls.append(name)
            return True if name == "compile" else ({"verified": True} if name == "verify" else None)
        return call


class Risk:
    def read(self, scope, *, raise_on_degraded=True):
        return {"accounts": [{"name": n, "positions": [], "orders": []} for n in scope.native_accounts]}


def test_end_to_end_claims_before_mutation_and_is_one_shot(tmp_path):
    grant = request()
    path = tmp_path / "journal.jsonl"
    backend, sessions = Backend(), []
    out = m.execute_maintenance(grant, secret=SECRET, journal=Journal(path), backend=backend,
            risk_gate=Risk(), recorded_session_factory=lambda g: (sessions.append(Session(g)) or sessions[-1]), clock=lambda: 200, kill_switch=lambda: False)
    assert out == {"verified": True}
    assert json.loads(path.read_text().splitlines()[0])["event"] == "claim"
    assert backend.calls == ["preflight", "backup", "migrate_auth", "replace_source", "compile", "close", "launch", "verify"]
    with pytest.raises(m.PolicyError):
        m.execute_maintenance(grant, secret=SECRET, journal=Journal(path), backend=backend,
            risk_gate=Risk(), recorded_session_factory=lambda g: Session(g), clock=lambda: 200, kill_switch=lambda: False)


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
    monkeypatch.setattr(journal, "append", lambda event: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        journal.claim(grant)
    with pytest.raises(m.PolicyError):
        journal.claim(grant)
