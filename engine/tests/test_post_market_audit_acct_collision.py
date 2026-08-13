"""Regression tests for post_market_audit effective-account collision guard (#569).

`check_broker_orphans` and `cross_check_nt` build (effective_account, base) → sid
maps.  Before #569 both used last-write-wins / first-match-wins semantics, silently
cross-attributing or suppressing findings when two strategies shared the same
(broker_account_name, base) key.

These tests assert the hardened behavior:
  - `check_broker_orphans`: prints ALARM and continues (still overwrites, but loud)
  - `cross_check_nt`: emits F_BUG_ACCOUNT_COLLISION finding for every colliding key

Live evidence produced a repeated false-positive finding. These regression tests
ensure the detector continues to guard true duplicate execution slots while
respecting the executor's actual instrument translation rules.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path


def load_pma():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── Shared fixtures ───────────────────────────────────────────────────────────

def _strat(sid: int, account: str, instr: str = "NQ.v.0", contract_size=1.0):
    """Minimal strats row consumed by cross_check_nt / check_broker_orphans.

    Positional contract: [0]=id, [1]=type, [2]=instrument, [3]=params, [4]=account,
    [5]=contract_size, [6]=dll, [7]=maxdd, [8]=session_start, [9]=session_end.
    """
    return (sid, "momentum", instr, "{}", account, contract_size, 500, 2000, None, None)


def _order(sid: int, created_at: datetime, status: str = "Filled"):
    return (sid, status, None, created_at)


def _nt_exec(account: str, ts: datetime, instr: str = "NQ 09-26"):
    return {
        "ts_utc": ts,
        "exec_id": "x1",
        "instrument": instr,
        "account": account,
        "price": 22000.0,
        "quantity": 1,
        "mkt_pos": "Long",
        "operation": "Buy",
        "order_id": "o1",
    }


def _collisions(findings: list) -> list:
    return [f for f in findings if f["kind"] == "F_BUG_ACCOUNT_COLLISION"]


def _race_misses(findings: list) -> list:
    return [f for f in findings if f["kind"] == "F_BUG_RACE_FILL_MISS"]


# ── cross_check_nt: collision detection ───────────────────────────────────────

def test_cross_check_nt_no_collision_distinct_accounts():
    """Happy path: two strats on different accounts → no collision finding."""
    m = load_pma()
    strats = [
        _strat(1, "SimCT-Apex-1", "NQ.v.0"),
        _strat(2, "SimCT-Apex-2", "NQ.v.0"),
    ]
    findings = m.cross_check_nt(strats, [], [], [])
    assert _collisions(findings) == [], _collisions(findings)


def test_cross_check_nt_no_collision_distinct_instruments():
    """Two strats on same account but different instruments → no collision."""
    m = load_pma()
    strats = [
        _strat(1, "SimCT-Apex-1", "NQ.v.0"),
        _strat(2, "SimCT-Apex-1", "ES.v.0"),
    ]
    findings = m.cross_check_nt(strats, [], [], [])
    assert _collisions(findings) == [], _collisions(findings)


def test_cross_check_nt_collision_emits_finding():
    """Two strats on same account+base → F_BUG_ACCOUNT_COLLISION finding emitted.

    Use GC (gold) which has no mini-alias so exactly one collision key is produced.
    NQ would produce two findings (NQ + MNQ alias) — tested separately in the mini case.
    """
    m = load_pma()
    strats = [
        _strat(10, "SimCT-Apex-1", "GC.v.0"),
        _strat(11, "SimCT-Apex-1", "GC.v.0"),  # same account AND base → collision
    ]
    findings = m.cross_check_nt(strats, [], [], [])
    colls = _collisions(findings)
    assert len(colls) == 1, f"expected 1 collision, got {colls}"
    c = colls[0]
    assert c["account"] == "SimCT-Apex-1"
    assert c["instrument"] == "GC"
    assert set(c["strategy_ids"]) == {10, 11}


def test_cross_check_nt_collision_finding_has_both_sids():
    """Collision finding must carry both sids so operator knows which strategies collide."""
    m = load_pma()
    strats = [
        _strat(20, "SimCT-Apex-2", "ES.v.0"),
        _strat(21, "SimCT-Apex-2", "ES.v.0"),
    ]
    findings = m.cross_check_nt(strats, [], [], [])
    c = _collisions(findings)[0]
    assert 20 in c["strategy_ids"] and 21 in c["strategy_ids"]


def test_cross_check_nt_full_and_micro_do_not_collide():
    """Full YM and configured MYM are distinct broker routing slots."""
    m = load_pma()
    strats = [
        _strat(30, "SimRalph-148", "YM.v.0", 1.0),
        _strat(31, "SimRalph-148", "MYM.v.0", 1.0),
    ]
    findings = m.cross_check_nt(strats, [], [], [])
    assert _collisions(findings) == []


def test_cross_check_nt_fractional_full_and_micro_collide_on_micro():
    """Fractional YM executes as MYM and collides with a configured MYM slot."""
    m = load_pma()
    strats = [
        _strat(30, "SimRalph-148", "YM.v.0", 0.1),
        _strat(31, "SimRalph-148", "MYM.v.0", 1.0),
    ]
    colls = _collisions(m.cross_check_nt(strats, [], [], []))
    assert len(colls) == 1, colls
    assert colls[0]["instrument"] == "MYM"
    assert set(colls[0]["strategy_ids"]) == {30, 31}


def test_strategy_execution_base_hydrates_falsy_sizes_to_full_instrument_slot():
    """Executor's ``contract_size or 1.0`` makes zero/None full-size seats."""
    m = load_pma()
    for contract_size in (0.0, None):
        assert m.strategy_execution_base(
            _strat(34, "SimRalph-148", "YM.v.0", contract_size)
        ) == "YM"


def test_strategy_execution_base_mini_dispatch_matches_executor():
    """Mapped fractional seats own MYM only when the executor can dispatch one."""
    m = load_pma()
    for contract_size in (0.04, 0.05, -0.1, float("nan"), float("inf"), "bad"):
        assert m.strategy_execution_base(_strat(34, "SimRalph-148", "YM.v.0", contract_size)) == ""
    assert m.strategy_execution_base(_strat(34, "SimRalph-148", "YM.v.0", 0.1)) == "MYM"
    assert m.strategy_execution_base(_strat(34, "SimRalph-148", "YM.v.0", 1.0)) == "YM"


def test_strategy_execution_base_non_mini_requires_positive_dispatch_quantity():
    """Non-mini dispatch uses int(size), so sub-unit and negative sizes skip."""
    m = load_pma()
    for contract_size in (0.5, -0.1):
        assert m.strategy_execution_base(_strat(35, "SimRalph-148", "SI.v.0", contract_size)) == ""
    assert m.strategy_execution_base(_strat(35, "SimRalph-148", "SI.v.0", 1.0)) == "SI"


def test_cross_check_nt_phantom_fill_uses_persisted_execution_instrument():
    """Historical order metadata wins over today's enabled-seat execution size."""
    m = load_pma()
    t = datetime(2026, 6, 10, 14, 0, 0)

    def order(sid, historical_base):
        return (sid, "Filled", None, t, "", "SimRalph-148", "YM.v.0", historical_base)

    persisted_micro_findings = m.cross_check_nt(
        [_strat(32, "SimRalph-148", "YM.v.0", 1.0)],
        [order(32, "MYM")], [], [_nt_exec("SimRalph-148", t, "MYM 09-26")],
    )
    assert not [f for f in persisted_micro_findings if f["kind"] == "F_BUG_PHANTOM_DB_FILL"]

    persisted_full_findings = m.cross_check_nt(
        [_strat(33, "SimRalph-148", "YM.v.0", 0.1)],
        [order(33, "YM")], [], [_nt_exec("SimRalph-148", t, "YM 09-26")],
    )
    assert not [f for f in persisted_full_findings if f["kind"] == "F_BUG_PHANTOM_DB_FILL"]


def test_cross_check_nt_collision_does_not_suppress_race_miss():
    """Even with a collision, NT exec still produces a RACE_FILL_MISS (attributed to first sid).

    NQ strats produce two collision keys (NQ + MNQ alias) so we assert >= 1 collision
    rather than exactly 1; the key property is that RACE_FILL_MISS is still emitted
    and attributed to the first sid rather than being silently dropped.
    """
    m = load_pma()
    t = datetime(2026, 6, 10, 14, 0, 0)  # post 13:30 UTC
    strats = [
        _strat(40, "SimCT-Apex-4", "NQ.v.0"),
        _strat(41, "SimCT-Apex-4", "NQ.v.0"),
    ]
    findings = m.cross_check_nt(
        strats,
        orders=[],
        positions=[],
        nt_execs=[_nt_exec("SimCT-Apex-4", t, "NQ 09-26")],
    )
    colls = _collisions(findings)
    assert len(colls) >= 1, f"expected at least 1 collision finding: {colls}"
    misses = _race_misses(findings)
    assert len(misses) == 1, f"expected 1 RACE_FILL_MISS: {misses}"
    # Attribution goes to first sid (stable, not silent)
    assert misses[0]["strategy_id"] == 40


# ── check_broker_orphans: ALARM on collision ───────────────────────────────────

class _FakeBrokerPosition:
    """Minimal stand-in for a CrossTrade position object."""
    def __init__(self, account: str, instrument: str = "NQ 09-26", net_pos: int = 1):
        self.account_name = account
        self.instrument = instrument
        self.net_pos = net_pos
        self.avg_price = 22000.0
        self.unrealized_pnl = 0.0


def test_broker_orphans_collision_prints_alarm(capsys):
    """ALARM is printed when two strats share the same (effective_account, base) key."""
    m = load_pma()
    strats = [
        _strat(50, "SimCT-Apex-1", "NQ.v.0"),
        _strat(51, "SimCT-Apex-1", "NQ.v.0"),  # collision!
    ]
    m.check_broker_orphans(strats, positions=[_FakeBrokerPosition("SimCT-Apex-1")])
    captured = capsys.readouterr()
    assert "ALARM" in captured.out
    assert "effective-account collision" in captured.out
    assert "SimCT-Apex-1" in captured.out
    assert "50" in captured.out and "51" in captured.out


def test_broker_orphans_no_alarm_distinct_accounts(capsys):
    """No alarm when accounts are distinct — the common production case."""
    m = load_pma()
    strats = [
        _strat(60, "SimCT-Apex-1", "NQ.v.0"),
        _strat(61, "SimCT-Apex-2", "NQ.v.0"),
    ]
    m.check_broker_orphans(strats, positions=[
        _FakeBrokerPosition("SimCT-Apex-1"),
        _FakeBrokerPosition("SimCT-Apex-2"),
    ])
    captured = capsys.readouterr()
    assert "ALARM" not in captured.out


def test_broker_orphans_no_alarm_same_account_diff_instrument(capsys):
    """No alarm when the same account runs different instruments."""
    m = load_pma()
    strats = [
        _strat(70, "SimCT-Apex-1", "NQ.v.0"),
        _strat(71, "SimCT-Apex-1", "ES.v.0"),
    ]
    m.check_broker_orphans(strats, positions=[])
    captured = capsys.readouterr()
    assert "ALARM" not in captured.out


def test_broker_orphans_full_ym_and_explicit_mym_do_not_collide_or_cross_attribute(capsys):
    """Production orphan checker keeps full YM and explicit MYM separate."""
    m = load_pma()
    strats = [
        _strat(80, "SimRalph-148", "YM.v.0", 1.0),
        _strat(81, "SimRalph-148", "MYM.v.0", 1.0),
    ]
    orphans = m.check_broker_orphans(strats, positions=[
        _FakeBrokerPosition("SimRalph-148", "YM 09-26"),
        _FakeBrokerPosition("SimRalph-148", "MYMU6"),
    ])
    assert [o["matched_strategy_id"] for o in orphans] == [80, 81]
    assert "ALARM" not in capsys.readouterr().out


def test_broker_orphans_fractional_ym_and_mym_report_true_collision(capsys):
    """Production orphan checker alarms when fractional YM and MYM both route MYM."""
    m = load_pma()
    strats = [
        _strat(82, "SimRalph-148", "YM.v.0", 0.1),
        _strat(83, "SimRalph-148", "MYM.v.0", 1.0),
    ]
    orphans = m.check_broker_orphans(
        strats, positions=[_FakeBrokerPosition("SimRalph-148", "MYM SEP26")]
    )
    assert orphans[0]["matched_strategy_id"] == 83
    assert "effective-account collision" in capsys.readouterr().out


def test_invalid_ym_seat_neither_collides_nor_claims_full_ym_broker_position(capsys):
    """A skipped fractional YM seat must not be routed as a full YM seat."""
    m = load_pma()
    strats = [
        _strat(84, "SimRalph-148", "YM.v.0", 0.05),  # executor skips: 0 MYM
        _strat(85, "SimRalph-148", "YM.v.0", 1.0),
    ]
    assert _collisions(m.cross_check_nt(strats, [], [], [])) == []
    orphans = m.check_broker_orphans(
        strats, positions=[_FakeBrokerPosition("SimRalph-148", "YM 09-26")]
    )
    assert orphans[0]["matched_strategy_id"] == 85
    assert "ALARM" not in capsys.readouterr().out


def test_no_slot_seats_neither_collide_nor_claim_broker_positions(capsys):
    """Skipped mapped and non-mini seats stay out of production collision/orphan maps."""
    m = load_pma()
    strats = [
        _strat(86, "SimRalph-148", "YM.v.0", 0.05),
        _strat(87, "SimRalph-148", "GC.v.0", 0.5),
    ]
    assert _collisions(m.cross_check_nt(strats, [], [], [])) == []
    orphans = m.check_broker_orphans(strats, positions=[
        _FakeBrokerPosition("SimRalph-148", "YM 09-26"),
        _FakeBrokerPosition("SimRalph-148", "GC 08-26"),
    ])
    assert [orphan["matched_strategy_id"] for orphan in orphans] == [None, None]
    assert "ALARM" not in capsys.readouterr().out


def test_zero_ym_hydrates_full_and_collides_with_full_ym_broker_position(capsys):
    """A zero YM size hydrates to one and therefore shares the full YM slot."""
    m = load_pma()
    strats = [
        _strat(88, "SimRalph-148", "YM.v.0", 0.0),
        _strat(89, "SimRalph-148", "YM.v.0", 1.0),
    ]
    colls = _collisions(m.cross_check_nt(strats, [], [], []))
    assert len(colls) == 1
    assert colls[0]["instrument"] == "YM"
    orphans = m.check_broker_orphans(
        strats, positions=[_FakeBrokerPosition("SimRalph-148", "YM 09-26")]
    )
    assert orphans[0]["matched_strategy_id"] == 89
    assert "effective-account collision" in capsys.readouterr().out
