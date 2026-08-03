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

# Sibling contract tests live in scripts/__tests__/test_l3_unmonitorable_alarm.py — update both together.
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
        self.audit_reasons = []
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
            self.audit_reasons.append(params["rs"])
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


def _measured_fleet_results():
    """#1376: compact real-live shape behind the 2026-08-01 fleet mismatch."""
    verdicts = [
        {"id": sid, "status": status, "t0": 0, "t1": 10, "t2": 0,
         "matched": 10, "unmatched_bt": 2, "coverage": 10 / 12, "reason": "ok"}
        for sid, status in zip(
            range(1, 11),
            ("execution_verified", "exec_failed") * 5,
        )
    ]
    deferred = [
        {"id": sid, "status": "verifying", "t0": 0, "t1": 0, "t2": 0,
         "matched": 0, "unmatched_bt": unmatched_bt, "coverage": 0.0,
         "reason": "defer: insufficient live evidence"}
        for sid, unmatched_bt in ((462, 206), (757, 72), (784, 76))
    ]
    return verdicts + deferred


def test_fleet_rate_excludes_deferred_seats(monkeypatch):
    # The production 19-seat contaminated aggregate was 120 / (120 + 395) = 0.233.
    # This pins the observed number next to the compact 10-verdict/3-deferred shape below.
    old_contaminated_rate = 120 / (120 + 395)
    assert old_contaminated_rate == pytest.approx(0.2330097087)

    fake = FakeDB(autodemote=False, sla=0.50)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_measured_fleet_results(), Args())

    assert rc == 0
    assert "sla_breach" not in fake.audit_actions, "0.833 verdict-only rate must pass 0.50 SLA"


def test_fleet_rate_breach_reason_names_excluded_deferred_seats(monkeypatch):
    fake = FakeDB(autodemote=False, sla=0.90)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(_measured_fleet_results(), Args())

    assert rc == 0
    reason = next(
        reason for action, reason in zip(fake.audit_actions, fake.audit_reasons)
        if action == "sla_breach"
    )
    assert "10 verdict-scored live seat(s)" in reason
    assert "3 deferred seat(s) with 354 unpaired backtest signal(s) excluded" in reason


def test_l3_unmonitorable_absent_rate_escalates_to_alarm():
    line = ev.l3_unmonitorable_alarm_line(4, 4, None, 0.50, 4)
    assert line.startswith("ALARM: l3_monitor")
    assert "UNMEASURABLE" in line


def test_l3_unmonitorable_absent_rate_without_signal_is_note():
    line = ev.l3_unmonitorable_alarm_line(4, 4, None, 0.50, 0)
    assert line.startswith("NOTE: l3_monitor")
    assert "ALARM: l3_monitor" not in line


def test_l3_unmonitorable_healthy_measured_rate_remains_note():
    # #1160: 2026-07-20 false-alarm receipt.
    line = ev.l3_unmonitorable_alarm_line(3, 5, 0.721, 0.50, 0)
    assert line.startswith("NOTE: l3_monitor")


def test_l3_unmonitorable_measured_breach_remains_alarm():
    line = ev.l3_unmonitorable_alarm_line(3, 5, 0.233, 0.50, 0)
    assert line.startswith("ALARM: l3_monitor")
    assert "0.233" in line


def test_l3_unmonitorable_below_threshold_returns_none_regardless_of_rate():
    assert ev.l3_unmonitorable_alarm_line(1, 5, None, 0.50, 0) is None


def test_fleet_rate_all_deferred_is_a_breach_not_silence(monkeypatch, capsys):
    results = [
        {"id": 462, "status": "verifying", "matched": 0, "unmatched_bt": 206,
         "t0": 0, "t1": 0, "t2": 0, "coverage": 0.0, "reason": "defer"},
        {"id": 757, "status": "verifying", "matched": 0, "unmatched_bt": 72,
         "t0": 0, "t1": 0, "t2": 0, "coverage": 0.0, "reason": "defer"},
    ]
    fake = FakeDB(autodemote=True)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(results, Args())
    stdout = capsys.readouterr().out

    assert rc == 0
    assert "ALARM: l3_monitor" in stdout
    reason = next(
        reason for action, reason in zip(fake.audit_actions, fake.audit_reasons)
        if action == "sla_breach"
    )
    assert "UNMEASURABLE" in reason
    assert fake.update_config_calls == []


def test_fleet_rate_all_deferred_zero_signal_is_silent(monkeypatch, capsys):
    results = [
        {"id": 462, "status": "verifying", "matched": 0, "unmatched_bt": 0,
         "t0": 0, "t1": 0, "t2": 0, "coverage": 0.0, "reason": "defer"},
        {"id": 757, "status": "verifying", "matched": 0, "unmatched_bt": 0,
         "t0": 0, "t1": 0, "t2": 0, "coverage": 0.0, "reason": "defer"},
    ]
    fake = FakeDB(autodemote=True)
    _patch_session(monkeypatch, fake)
    rc = ev.run_l3_monitor(results, Args())
    stdout = capsys.readouterr().out

    assert rc == 0
    assert "ALARM: l3_monitor" not in stdout
    assert "sla_breach" not in fake.audit_actions


@pytest.mark.parametrize(
    ("strategy_type_id", "params"),
    ((1, {}), (42, {"base_timeframe": "5m"}), ("trend_mtf", {"sl_ticks": 31})),
)
def test_backtest_entry_semantic_is_next_bar_open_only(strategy_type_id, params):
    assert ev._backtest_entry_semantic(strategy_type_id, params) == ev.BT_ENTRY_NEXT_BAR_OPEN
    assert not any("lag_adjusted" in name for name in dir(ev))
