"""Tests for issue #784: consumer-side NT CSV re-check (run_nt_csv_recheck).

The nightly-batch audit's NT CSV cross-reference runs ~5 min after the close and
races the NT Grid CSV copy+Syncthing (~10-15 min later) → a clean day is falsely
AUDIT_CSV_SKIPPED. The PostMarketCheck orchestrator runs ~2h later (CSV present)
and calls run_nt_csv_recheck to upgrade the attestation without re-running
backtests. It reuses the EXACT CSV-layer functions of the full audit
(find_nt_csv_for_date → parse_nt_executions → cross_check_nt) and emits exactly
one machine-readable line: AUDIT_CSV_RECHECK=present|absent. It MUST always
return 0 (a recheck failure stays PARTIAL, never breaks the orchestrator, never
falsely upgrades).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeDB:
    def close(self):
        pass


from datetime import date


def test_recheck_absent_when_no_csv(capsys, monkeypatch):
    audit = load_post_market_audit_module()
    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: None)
    rc = audit.run_nt_csv_recheck(date(2026, 6, 24))
    out = capsys.readouterr().out
    assert rc == 0
    assert "AUDIT_CSV_RECHECK=absent" in out
    assert "AUDIT_CSV_RECHECK=present" not in out


def test_recheck_present_with_findings(capsys, monkeypatch):
    audit = load_post_market_audit_module()
    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: "/tmp/fake.csv")
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(audit, "load_live_data", lambda db, d: ([], [], [], set()))
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [{"x": 1}] * 5)
    findings = [
        {"kind": "F_BUG_PHANTOM_DB_FILL", "strategy_id": 1, "account": "A", "instrument": "ES", "ralph_time": "t"},
        {"kind": "F_BUG_RACE_FILL_MISS", "strategy_id": 2, "account": "B", "instrument": "NQ", "nt_time": "t", "detail": "d"},
        {"kind": "F_BUG_RACE_FILL_MISS", "strategy_id": 3, "account": "C", "instrument": "GC", "nt_time": "t", "detail": "d"},
    ]
    monkeypatch.setattr(audit, "cross_check_nt", lambda s, o, p, n: findings)

    rc = audit.run_nt_csv_recheck(date(2026, 6, 24))
    out = capsys.readouterr().out
    assert rc == 0
    assert "AUDIT_CSV_RECHECK=present phantom=1 race=2 collisions=0" in out


def test_recheck_present_clean(capsys, monkeypatch):
    audit = load_post_market_audit_module()
    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: "/tmp/fake.csv")
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(audit, "load_live_data", lambda db, d: ([], [], [], set()))
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [])
    monkeypatch.setattr(audit, "cross_check_nt", lambda s, o, p, n: [])
    rc = audit.run_nt_csv_recheck(date(2026, 6, 24))
    out = capsys.readouterr().out
    assert rc == 0
    assert "AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0" in out


def test_recheck_fails_safe_to_absent_on_error(capsys, monkeypatch):
    """A DB/load error must yield 'absent' (stay PARTIAL), never a false upgrade
    and never a non-zero exit that breaks the orchestrator."""
    audit = load_post_market_audit_module()
    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: "/tmp/fake.csv")
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)

    def _boom():
        raise RuntimeError("pg down")

    monkeypatch.setattr(audit, "SyncSessionLocal", _boom)
    rc = audit.run_nt_csv_recheck(date(2026, 6, 24))
    out = capsys.readouterr().out
    assert rc == 0
    assert "AUDIT_CSV_RECHECK=absent" in out
    assert "AUDIT_CSV_RECHECK=present" not in out


def test_recheck_uses_override_path(capsys, monkeypatch):
    audit = load_post_market_audit_module()
    # find_nt_csv_for_date must NOT be consulted when an override is given.
    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: (_ for _ in ()).throw(AssertionError("should not be called")))
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(audit, "load_live_data", lambda db, d: ([], [], [], set()))
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [])
    monkeypatch.setattr(audit, "cross_check_nt", lambda s, o, p, n: [])
    rc = audit.run_nt_csv_recheck(date(2026, 6, 24), nt_csv_override="/tmp/override.csv")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Source: /tmp/override.csv" in out
    assert "AUDIT_CSV_RECHECK=present" in out
