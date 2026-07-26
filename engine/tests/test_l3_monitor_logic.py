"""#725 AC-7 — orchestration-logic tests for execution_verify.run_l3_monitor / _read_l3_config.

These cover the L3-monitor DECISION layer (verdict -> action routing, observe-vs-autodemote
gating, config fail-safe) with a fake DB — NO engine backtest compute, NO real database. This
is the "buggy verdict-logic hides in the untested orchestration layer" defense: the SQL fn is
proven by the ephemeral-pg test; this proves the Python that decides WHEN to call it.
"""
import importlib.util
import os
import sys
import types

import pytest

_HERE = os.path.dirname(__file__)
_SCRIPT = os.path.abspath(os.path.join(_HERE, "..", "..", "scripts", "execution_verify.py"))


def _load_ev():
    spec = importlib.util.spec_from_file_location("execution_verify_ut", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ev = _load_ev()


class FakeResult:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [self._row] if self._row else []


class FakeDB:
    """Routes db.execute by SQL substring; records demote/audit/update calls."""

    def __init__(self, *, autodemote, sla=0.50, mult=1.0, config_raises=False,
                 demote_returns="demoted", demote_raises=False):
        self.autodemote = autodemote
        self.sla = sla
        self.mult = mult
        self.config_raises = config_raises
        self.demote_returns = demote_returns  # 'demoted' | 'deferred'
        self.demote_raises = demote_raises
        self.demote_calls = []
        self.audit_actions = []
        self.update_config_calls = []
        self.commits = 0

    def execute(self, stmt, params=None):
        s = str(stmt)
        if "SELECT l3_monitor_autodemote_enabled" in s:
            if self.config_raises:
                raise RuntimeError("config read boom")
            return FakeResult((self.autodemote, self.sla, self.mult))
        if "demote_live_strategy(" in s:
            self.demote_calls.append(params)
            if self.demote_raises:
                raise RuntimeError("simulated demote write failure")
            if self.demote_returns == "deferred":
                return FakeResult((params["id"], False, "deferred: 1 open position(s)"))
            return FakeResult((params["id"], True, f"demoted to {params['ts']}"))
        if "INSERT INTO l3_fidelity_events" in s:
            self.audit_actions.append(params["ac"])
            return FakeResult(None)
        if "UPDATE ft_pipeline_config" in s:
            self.update_config_calls.append(params)
            return FakeResult(None)
        return FakeResult(None)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def _patch_session(monkeypatch, fake):
    fake_mod = types.ModuleType("src.database.connection")
    fake_mod.SyncSessionLocal = lambda: fake
    monkeypatch.setitem(sys.modules, "src.database.connection", fake_mod)
    # ensure parent packages resolve
    for pkg in ("src", "src.database"):
        if pkg not in sys.modules:
            m = types.ModuleType(pkg)
            m.__path__ = []
            monkeypatch.setitem(sys.modules, pkg, m)


class Args:
    enable_autodemote = False


class DryRunArgs:
    dry_run = True
    enable_autodemote = False


class DryRunAutodemoteArgs(DryRunArgs):
    enable_autodemote = True


def _results():
    # one exec_failed (re-verify demote), one quarantined (terminal demote),
    # one verifying (no action), one execution_verified (healthy).
    return [
        {"id": 1, "status": "exec_failed", "t0": 0, "t1": 5, "t2": 1, "matched": 20,
         "coverage": 0.4, "unmatched_bt": 30, "reason": "T1 rate low"},
        {"id": 2, "status": "quarantined", "t0": 3, "t1": 2, "t2": 0, "matched": 20,
         "coverage": 0.6, "unmatched_bt": 10, "reason": "T0 fatal"},
        {"id": 3, "status": "verifying", "t0": 0, "t1": 1, "t2": 0, "matched": 2,
         "coverage": 0.1, "unmatched_bt": 5, "reason": "defer: insufficient"},
        {"id": 4, "status": "execution_verified", "t0": 0, "t1": 19, "t2": 0, "matched": 20,
         "coverage": 0.9, "unmatched_bt": 2, "reason": "ok"},
    ]


def test_observe_mode_never_demotes(monkeypatch):
    fake = FakeDB(autodemote=False)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_results(), Args())
    assert rc == 0
    assert fake.demote_calls == [], "observe mode must NOT call demote_live_strategy"
    # two breaches (seat 1,2) audited as 'observed', no live mutation
    assert fake.audit_actions.count("observed") == 2


def test_autodemote_calls_fn_with_correct_targets(monkeypatch):
    fake = FakeDB(autodemote=True)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_results(), Args())
    assert rc == 0
    targets = {c["id"]: c["ts"] for c in fake.demote_calls}
    assert targets == {1: "verifying", 2: "quarantined"}, \
        "exec_failed -> verifying (re-verify), quarantined -> quarantined (terminal)"


def test_open_position_defer_is_not_a_failure(monkeypatch):
    fake = FakeDB(autodemote=True, demote_returns="deferred")
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_results(), Args())
    assert rc == 0, "a deferred (open-position) demote is a clean outcome, not a write failure"


def test_demote_write_failure_escalates_nonzero(monkeypatch):
    # A money-path demote that fails to persist must NOT report healthy: run_l3_monitor must
    # count write_failures and return 1 (the wrapper's EXIT_CODE path then flags FAILED).
    fake = FakeDB(autodemote=True, demote_raises=True)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_results(), Args())
    assert rc == 1, "a demote write failure must escalate to a non-zero return (not silent success)"


def test_config_read_failure_fails_to_observe_only(monkeypatch):
    fake = FakeDB(autodemote=True, config_raises=True)
    _patch_session(monkeypatch, fake)
    cfg = ev._read_l3_config(fake)
    assert cfg["autodemote_enabled"] is False, "config read failure must fail to OBSERVE-ONLY"
    assert cfg["config_ok"] is False


def test_fleet_sla_breach_tightens_only_when_autodemote(monkeypatch):
    # fleet match rate = sum(matched)/sum(matched+unmatched_bt) = 62 / 109 ≈ 0.569.
    # Set SLA high (0.90) so it breaches; observe mode must NOT write the config.
    fake_obs = FakeDB(autodemote=False, sla=0.90)
    _patch_session(monkeypatch, fake_obs)
    ev.run_l3_monitor(_results(), Args())
    assert fake_obs.update_config_calls == [], "observe mode must not tighten the L2 gate"
    assert "sla_breach" in fake_obs.audit_actions

    fake_on = FakeDB(autodemote=True, sla=0.90, mult=1.0)
    _patch_session(monkeypatch, fake_on)
    ev.run_l3_monitor(_results(), Args())
    assert len(fake_on.update_config_calls) == 1, "autodemote mode tightens the L2 gate on SLA breach"
    new_mult = fake_on.update_config_calls[0]["m"]
    assert 1.0 < new_mult <= 1.10, f"tighten must be a bounded raise, got {new_mult}"


def test_dry_run_suppresses_all_writes(monkeypatch):
    fake = FakeDB(autodemote=True, sla=0.90)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_results(), DryRunArgs())
    assert fake.demote_calls == []
    assert fake.update_config_calls == []
    assert fake.audit_actions == []
    assert fake.commits == 0
    assert rc == 0


def test_dry_run_overrides_enable_autodemote(monkeypatch):
    fake = FakeDB(autodemote=False)
    _patch_session(monkeypatch, fake)
    ev.run_l3_monitor(_results(), DryRunAutodemoteArgs())
    assert fake.demote_calls == []


def test_dry_run_summary_reports_suppression(monkeypatch, capsys):
    fake = FakeDB(autodemote=True)
    _patch_session(monkeypatch, fake)
    ev.run_l3_monitor(_results(), DryRunArgs())
    stdout = capsys.readouterr().out
    assert "autodemote=False (suppressed by --dry-run)" in stdout
    assert "DRY-RUN: autodemote SUPPRESSED — 2 candidate seat(s) would have been eligible" in stdout


def test_armed_run_prints_will_mutate_banner(monkeypatch, capsys):
    fake = FakeDB(autodemote=True)
    _patch_session(monkeypatch, fake)
    ev.run_l3_monitor(_results(), Args())
    stdout = capsys.readouterr().out
    assert "WILL MUTATE: 2 candidate seat(s)" in stdout
    assert len(fake.demote_calls) == 2
