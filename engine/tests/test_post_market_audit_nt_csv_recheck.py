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


from datetime import date, datetime, timedelta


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
    monkeypatch.setattr(audit, "load_persisted_nt_executions", lambda db, d: [])
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [{"x": 1}] * 5)
    findings = [
        {"kind": "F_BUG_PHANTOM_DB_FILL", "strategy_id": 1, "account": "A", "instrument": "ES", "ralph_time": "t"},
        {"kind": "F_BUG_RACE_FILL_MISS", "strategy_id": 2, "account": "B", "instrument": "NQ", "nt_time": "t", "detail": "d"},
        {"kind": "F_BUG_RACE_FILL_MISS", "strategy_id": 3, "account": "C", "instrument": "GC", "nt_time": "t", "detail": "d"},
    ]
    monkeypatch.setattr(audit, "cross_check_nt", lambda s, o, p, n, **kwargs: findings)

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
    monkeypatch.setattr(audit, "load_persisted_nt_executions", lambda db, d: [])
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [])
    monkeypatch.setattr(audit, "cross_check_nt", lambda s, o, p, n, **kwargs: [])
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
    monkeypatch.setattr(audit, "load_persisted_nt_executions", lambda db, d: [])
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [])
    monkeypatch.setattr(audit, "cross_check_nt", lambda s, o, p, n, **kwargs: [])
    rc = audit.run_nt_csv_recheck(date(2026, 6, 24), nt_csv_override="/tmp/override.csv")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Source: /tmp/override.csv" in out
    assert "AUDIT_CSV_RECHECK=present" in out


def _strat(sid: int, account: str = "SimRalph-16", instr: str = "NQ.v.0"):
    return (sid, "momentum", instr, "{}", account, 1, 500, 2000, None, None)


def _order(sid: int, created_at: datetime, status: str = "Filled"):
    return (sid, status, None, created_at)


def _order_meta(
    sid: int,
    created_at: datetime,
    account: str = "SimRalph-16",
    instr: str = "NQ.v.0",
    status: str = "Filled",
    signal_reason: str | None = None,
):
    return (sid, status, None, created_at, signal_reason, account, instr, instr.split(".")[0])


def _position(
    sid: int,
    opened_at: datetime,
    closed_at: datetime | None,
    quantity: int = 1,
    account: str | None = None,
    instr: str | None = None,
):
    row = (sid, quantity, 22000.0, 0.0, opened_at, closed_at, 0, False)
    if account is None or instr is None:
        return row
    return row + (account, instr, instr.split(".")[0])


def _nt_exec(
    account: str,
    ts: datetime,
    instr: str = "NQ 09-26",
    mkt_pos: str = "Long",
    operation: str = "Buy",
):
    return {
        "ts_utc": ts,
        "exec_id": "x1",
        "instrument": instr,
        "account": account,
        "price": 22000.0,
        "quantity": 1,
        "mkt_pos": mkt_pos,
        "operation": operation,
        "order_id": "o1",
    }


def _persisted(
    row_id: int,
    account: str,
    ts: datetime,
    instr: str = "NQ 09-26",
    side: str = "Long",
    order_id: str = "o1",
    price: float = 22000.0,
    quantity: int = 1,
):
    return {
        "id": row_id,
        "execution_id": f"persisted-{row_id}",
        "order_id": order_id,
        "account": account,
        "instrument": instr,
        "side": side,
        "price": price,
        "quantity": quantity,
        "nt_time": ts,
        "received_at": ts + timedelta(milliseconds=598),
    }


def _phantoms(findings):
    return [f for f in findings if f["kind"] == "F_BUG_PHANTOM_DB_FILL"]


def _race_misses(findings):
    return [f for f in findings if f["kind"] == "F_BUG_RACE_FILL_MISS"]


def test_cross_check_skips_phantom_after_csv_coverage_but_keeps_before_cutoff():
    audit = load_post_market_audit_module()
    max_csv_ts = datetime(2026, 7, 6, 20, 0, 0)
    before_cutoff_missing = datetime(2026, 7, 6, 19, 59, 0)
    after_cutoff_missing = max_csv_ts + timedelta(seconds=31)
    findings = audit.cross_check_nt(
        strats=[
            _strat(311, "SimRalph-11", "GC.v.0"),
            _strat(312, "SimRalph-12", "GC.v.0"),
        ],
        orders=[
            _order(311, after_cutoff_missing),
            _order(312, before_cutoff_missing),
        ],
        positions=[],
        nt_execs=[_nt_exec("Manual", max_csv_ts, "GC 08-26")],
        nt_csv_coverage_max_ts=max_csv_ts,
    )
    phantoms = _phantoms(findings)
    assert len(phantoms) == 1, phantoms
    assert phantoms[0]["strategy_id"] == 312


def test_opposite_direction_nearby_nt_exec_does_not_suppress_phantom_fill():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[
            _order_meta(
                374,
                t,
                "SimRalph-16",
                "NQ.v.0",
                signal_reason="entry_short (bars_ago=1)",
            )
        ],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", t, "NQ 09-26", mkt_pos="Long")],
    )
    phantoms = _phantoms(findings)
    assert len(phantoms) == 1, phantoms
    assert phantoms[0]["strategy_id"] == 374


def test_recheck_uses_filename_export_time_not_last_execution_for_coverage(capsys, monkeypatch):
    audit = load_post_market_audit_module()
    export_path = "/tmp/NinjaTrader Grid 2026-07-06 04-05 PM.csv"
    last_exec_ts = datetime(2026, 7, 6, 19, 0, 0)
    order_after_last_exec = datetime(2026, 7, 6, 20, 4, 0)

    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: export_path)
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(
        audit,
        "load_live_data",
        lambda db, d: (
            [_strat(312, "SimRalph-12", "GC.v.0")],
            [],
            [_order_meta(312, order_after_last_exec, "SimRalph-12", "GC.v.0")],
            set(),
        ),
    )
    monkeypatch.setattr(audit, "load_persisted_nt_executions", lambda db, d: [])
    monkeypatch.setattr(
        audit,
        "parse_nt_executions",
        lambda p, d: [_nt_exec("Manual", last_exec_ts, "GC 08-26")],
    )

    rc = audit.run_nt_csv_recheck(date(2026, 7, 6))
    out = capsys.readouterr().out
    assert rc == 0
    assert "AUDIT_CSV_RECHECK=present phantom=1 race=0 collisions=0" in out


def test_filename_export_time_plus_phantom_grace_still_skips_later_orders():
    audit = load_post_market_audit_module()
    coverage_end = audit.parse_nt_grid_export_ts_from_filename(
        "/tmp/NinjaTrader Grid 2026-07-06 04-05 PM.csv"
    )
    assert coverage_end == datetime(2026, 7, 6, 20, 5, 0)

    findings = audit.cross_check_nt(
        strats=[_strat(313, "SimRalph-13", "GC.v.0")],
        orders=[_order_meta(313, coverage_end + timedelta(seconds=31), "SimRalph-13", "GC.v.0")],
        positions=[],
        nt_execs=[],
        nt_csv_coverage_max_ts=coverage_end,
    )
    assert _phantoms(findings) == [], findings


def test_historical_disabled_strategy_order_suppresses_current_sid_race():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[_order_meta(355, t, "SimRalph-16", "NQ.v.0")],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", t, "NQ 09-26")],
    )
    assert _race_misses(findings) == [], findings


def test_historical_disabled_strategy_order_still_flags_phantom_before_cutoff():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[],
        orders=[_order_meta(355, t, "SimRalph-16", "NQ.v.0")],
        positions=[],
        nt_execs=[],
        nt_csv_coverage_max_ts=t + timedelta(minutes=1),
    )
    phantoms = _phantoms(findings)
    assert len(phantoms) == 1, phantoms
    assert phantoms[0]["strategy_id"] == 355
    assert phantoms[0]["account"] == "SimRalph-16"
    assert phantoms[0]["instrument"] == "NQ"


def test_genuine_unmatched_nt_exec_still_flags_race():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", t, "NQ 09-26")],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1, misses
    assert misses[0]["strategy_id"] == 374


def test_physically_persisted_exec_suppresses_attribution_race():
    """#1398: persistence, not a nearby order/position, disproves fill loss."""
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", csv_ts, "NQ 09-26")],
        persisted_nt_execs=[
            _persisted(
                818,
                "SimRalph-16",
                csv_ts + timedelta(milliseconds=417),
                "NQ 09-26",
            )
        ],
    )
    assert _race_misses(findings) == [], findings
    assert not [
        f for f in findings
        if f["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
    ]


def test_source_only_exec_still_flags_race_after_persistence_reconciliation():
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", csv_ts, "NQ 09-26")],
        persisted_nt_execs=[],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1, findings
    assert misses[0]["strategy_id"] == 374


def test_unavailable_persistence_query_degrades_instead_of_guessing_race():
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", csv_ts, "NQ 09-26")],
        persisted_nt_execs=None,
    )
    degraded = [
        f for f in findings
        if f["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
    ]
    assert len(degraded) == 1, findings
    assert degraded[0]["unattributed"] is True
    assert _race_misses(findings) == [], findings


def test_same_second_partial_fill_cohort_is_attested_by_cardinality():
    """Equal cohorts prove persistence without claiming an individual pairing."""
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    csv_execs = [
        _nt_exec("SimRalph-16", csv_ts, "NQ 09-26"),
        {**_nt_exec("SimRalph-16", csv_ts, "NQ 09-26"), "exec_id": "x2"},
    ]
    persisted = [
        _persisted(817, "SimRalph-16", csv_ts + timedelta(milliseconds=123)),
        _persisted(818, "SimRalph-16", csv_ts + timedelta(milliseconds=598)),
    ]
    source_only, degraded = audit.reconcile_nt_csv_persistence(
        csv_execs,
        persisted,
    )
    assert source_only == []
    assert degraded == []

    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=csv_execs,
        persisted_nt_execs=persisted,
    )
    degraded = [
        f for f in findings
        if f["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
    ]
    assert degraded == [], findings
    assert _race_misses(findings) == [], findings


def test_same_second_partial_fill_shortfall_remains_loud_and_unattributed():
    """A partial cohort cannot guess which indistinguishable execution is absent."""
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    csv_execs = [
        _nt_exec("SimRalph-16", csv_ts, "NQ 09-26"),
        {**_nt_exec("SimRalph-16", csv_ts, "NQ 09-26"), "exec_id": "x2"},
    ]
    persisted = [
        _persisted(817, "SimRalph-16", csv_ts + timedelta(milliseconds=123)),
    ]

    source_only, degraded = audit.reconcile_nt_csv_persistence(
        csv_execs,
        persisted,
    )
    assert source_only == []
    assert len(degraded) == 1, degraded
    assert degraded[0]["unattributed"] is True
    assert degraded[0]["candidate_persisted_ids"] == [817]

    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=csv_execs,
        persisted_nt_execs=persisted,
    )
    persistence_degraded = [
        f for f in findings
        if f["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
    ]
    assert len(persistence_degraded) == 1, findings
    assert _race_misses(findings) == [], findings


def test_duplicate_persisted_identity_fails_closed_instead_of_adding_capacity():
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    persisted = _persisted(
        817,
        "SimRalph-16",
        csv_ts + timedelta(milliseconds=123),
    )

    duplicate_id = {**persisted, "execution_id": "persisted-818"}
    source_only, degraded = audit.reconcile_nt_csv_persistence(
        [_nt_exec("SimRalph-16", csv_ts, "NQ 09-26")],
        [persisted, duplicate_id],
    )

    assert source_only == []
    assert len(degraded) == 1
    assert degraded[0]["unattributed"] is True
    assert "duplicate stable identity" in degraded[0]["detail"]
    assert degraded[0]["duplicate_stable_identities"] == {"id": ["817"]}
    assert degraded[0]["affected_accounts"] == ["SimRalph-16"]
    assert degraded[0]["affected_instruments"] == ["NQ 09-26"]
    assert degraded[0]["account"] == "SimRalph-16"
    assert degraded[0]["instrument"] == "NQ 09-26"
    assert degraded[0]["candidate_persisted_ids"] == [817, 817]


def test_duplicate_execution_id_suppresses_race_classification_end_to_end():
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    first = _persisted(817, "SimRalph-16", csv_ts + timedelta(milliseconds=123))
    second = {
        **_persisted(818, "SimRalph-16", csv_ts + timedelta(milliseconds=456)),
        "execution_id": first["execution_id"],
    }

    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", csv_ts, "NQ 09-26")],
        persisted_nt_execs=[first, second],
    )

    persistence_degraded = [
        finding for finding in findings
        if finding["kind"] == "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"
    ]
    assert len(persistence_degraded) == 1, findings
    assert persistence_degraded[0]["duplicate_stable_identities"] == {
        "execution_id": ["persisted-817"]
    }
    assert _race_misses(findings) == [], findings


def test_duplicate_identity_normalizes_equivalent_string_and_integer_ids():
    audit = load_post_market_audit_module()
    csv_ts = datetime(2026, 7, 31, 14, 45, 0)
    first = _persisted(817, "SimRalph-16", csv_ts + timedelta(milliseconds=123))
    second = {
        **_persisted(818, "SimRalph-16", csv_ts + timedelta(milliseconds=456)),
        "id": "817",
    }

    source_only, degraded = audit.reconcile_nt_csv_persistence([], [first, second])

    assert source_only == []
    assert len(degraded) == 1
    assert degraded[0]["duplicate_stable_identities"] == {"id": ["817"]}


def test_archived_grid_csv_shape_matches_unique_persisted_fill(tmp_path):
    """Exercise the real 2026 Grid CSV parser through physical reconciliation."""
    audit = load_post_market_audit_module()
    csv_path = tmp_path / "NinjaTrader Grid 2026-07-31 04-05 PM.csv"
    csv_path.write_text(
        "Time,Category,Message,\n"
        "7/31/2026 2:45:00 PM,Execution,"
        "Execution='880001' Instrument='NQ 09-26' Account='SimRalph-16' "
        "Exchange=Default Price=22000 Quantity=1 Market position=Long "
        "Operation=Operation_Add Order='o1' Time='7/31/2026 2:45 PM',\n"
    )
    csv_execs = audit.parse_nt_executions(str(csv_path), date(2026, 7, 31))
    assert len(csv_execs) == 1
    source_only, degraded = audit.reconcile_nt_csv_persistence(
        csv_execs,
        [
            _persisted(
                818,
                "SimRalph-16",
                datetime(2026, 7, 31, 14, 45, 0, 417000),
            )
        ],
    )
    assert source_only == []
    assert degraded == []


def test_recheck_ambiguous_persistence_stays_partial(capsys, monkeypatch):
    audit = load_post_market_audit_module()
    monkeypatch.setattr(audit, "find_nt_csv_for_date", lambda d: "/tmp/fake.csv")
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    monkeypatch.setattr(audit, "SyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(audit, "load_live_data", lambda db, d: ([], [], [], set()))
    monkeypatch.setattr(audit, "load_persisted_nt_executions", lambda db, d: [])
    monkeypatch.setattr(audit, "parse_nt_executions", lambda p, d: [{"x": 1}])
    monkeypatch.setattr(
        audit,
        "cross_check_nt",
        lambda *args, **kwargs: [{
            "kind": "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED",
            "detail": "same-second partial-fill ambiguity",
        }],
    )
    rc = audit.run_nt_csv_recheck(date(2026, 7, 31))
    out = capsys.readouterr().out
    assert rc == 0
    assert "AUDIT_NT_PERSISTENCE_DEGRADED=true count=1" in out
    assert "AUDIT_CSV_RECHECK=absent" in out
    assert "AUDIT_CSV_RECHECK=present" not in out


def test_opposite_direction_nearby_order_does_not_suppress_race():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 45, 0)
    findings = audit.cross_check_nt(
        strats=[_strat(374, "SimRalph-16", "NQ.v.0")],
        orders=[
            _order_meta(
                374,
                t,
                "SimRalph-16",
                "NQ.v.0",
                signal_reason="entry_short (bars_ago=1)",
            )
        ],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-16", t, "NQ 09-26", mkt_pos="Long")],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1, misses
    assert misses[0]["strategy_id"] == 374


def test_exit_close_38s_lag_suppresses_race():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 52, 59)
    findings = audit.cross_check_nt(
        strats=[_strat(358, "SimRalph-7", "CL.v.0")],
        orders=[],
        positions=[_position(358, t - timedelta(minutes=5), t + timedelta(seconds=38))],
        nt_execs=[_nt_exec("SimRalph-7", t, "CL 08-26")],
    )
    assert _race_misses(findings) == [], findings


def test_exit_close_outside_widened_tolerance_still_flags_race():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 52, 59)
    findings = audit.cross_check_nt(
        strats=[_strat(358, "SimRalph-7", "CL.v.0")],
        orders=[],
        positions=[_position(358, t - timedelta(minutes=5), t + timedelta(seconds=61))],
        nt_execs=[_nt_exec("SimRalph-7", t, "CL 08-26")],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1, misses


def test_opposite_direction_nearby_close_does_not_suppress_race():
    audit = load_post_market_audit_module()
    t = datetime(2026, 7, 6, 14, 52, 59)
    findings = audit.cross_check_nt(
        strats=[_strat(358, "SimRalph-7", "CL.v.0")],
        orders=[],
        positions=[
            _position(
                358,
                t - timedelta(minutes=5),
                t + timedelta(seconds=38),
                quantity=1,
                account="SimRalph-7",
                instr="CL.v.0",
            )
        ],
        nt_execs=[_nt_exec("SimRalph-7", t, "CL 08-26", mkt_pos="Long")],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1, misses
    assert misses[0]["strategy_id"] == 358
