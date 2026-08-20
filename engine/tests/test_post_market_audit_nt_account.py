"""Regression tests for post_market_audit NT-exec account matching (#563).

`cross_check_nt` reconciles Ralph DB rows against NinjaTrader executions by
account name. NT (and CrossTrade) execute/report fills under
`sim_accounts.broker_account_name` when that override is set — e.g. sid 243's
sim account is `SimCT-Apex-3` (hyphen) but the broker account is `SimCT-Apex3`
(no hyphen, the deliberate CrossTrade-routing override).

Before #563, `load_live_data` selected raw `sa.name` into strat field [4], so
every NT exec under an override account failed to match and produced false
`F_BUG_PHANTOM_DB_FILL` findings (5 on sid 243, 2026-06-10) and silently
unreconciled `F_BUG_RACE_FILL_MISS` execs. The fix selects
`COALESCE(sa.broker_account_name, sa.name)` so field [4] carries the effective
broker account the NT side uses.

These tests pin the consumer behavior (`cross_check_nt` keys correctly on the
effective account in field [4]) AND the producer change (the SELECT uses
COALESCE). They assert the bug→fix DELTA: with the raw sim name in field [4]
the false phantom / silent race-skip reproduce; with the effective broker
account they do not. The end-to-end SQL proof is the real-data audit run on
2026-06-10 (acceptance #1), which this unit suite cannot exercise without a DB.
"""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime
from pathlib import Path


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SID = 243
RAW_NAME = "SimCT-Apex-3"      # sim_accounts.name
BROKER_NAME = "SimCT-Apex3"    # sim_accounts.broker_account_name (NT/CrossTrade side)


def _strat(account: str, sid: int = SID, instr: str = "GC.v.0"):
    """A `strats` row as cross_check_nt indexes it: [0]=id, [2]=instr, [4]=account."""
    return (sid, "donchian", instr, "{}", account, 1, 500, 2000, None, None)


def _order(sid: int, created_at: datetime, status: str = "Filled"):
    """A `live_orders` row: [0]=sid, [1]=status, [2]=err, [3]=created_at."""
    return (sid, status, None, created_at)


def _nt_exec(account: str, ts: datetime, instr: str = "GC 06-26", mkt_pos="Long"):
    return {
        "ts_utc": ts,
        "exec_id": "x1",
        "instrument": instr,
        "account": account,
        "price": 4480.0,
        "quantity": 1,
        "mkt_pos": mkt_pos,
        "operation": "Buy",
        "order_id": "o1",
    }


def _phantoms(findings):
    return [f for f in findings if f["kind"] == "F_BUG_PHANTOM_DB_FILL"]


def _race_misses(findings):
    return [f for f in findings if f["kind"] == "F_BUG_RACE_FILL_MISS"]


# ── Phantom-fill path (ISC-1 / ISC-2) ──────────────────────────────────────

def test_override_account_exec_matches_no_phantom():
    """FIX: effective broker account in field [4] + NT exec under that name → no phantom."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 13, 46, 0)
    findings = m.cross_check_nt(
        strats=[_strat(BROKER_NAME)],
        orders=[_order(SID, t)],
        positions=[],
        nt_execs=[_nt_exec(BROKER_NAME, t)],
    )
    assert _phantoms(findings) == [], _phantoms(findings)


def test_raw_simname_against_override_exec_reproduces_false_phantom():
    """BUG: raw sa.name in field [4] can't match the override-named NT exec → false phantom.

    This is the exact 2026-06-10 sid-243 failure. It proves the account key is
    load-bearing and that COALESCE (which supplies BROKER_NAME) is what closes it,
    so test_override_account_exec_matches_no_phantom is not passing by coincidence.
    """
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 13, 46, 0)
    findings = m.cross_check_nt(
        strats=[_strat(RAW_NAME)],
        orders=[_order(SID, t)],
        positions=[],
        nt_execs=[_nt_exec(BROKER_NAME, t)],
    )
    assert len(_phantoms(findings)) == 1


def test_genuinely_missing_exec_still_flags_phantom():
    """ISC-A1: the fix does not blanket-suppress — a real missing exec still flags."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    findings = m.cross_check_nt(
        strats=[_strat("SimCT-Apex-2", sid=244, instr="MNQ.v.0")],
        orders=[_order(244, t)],
        positions=[],
        nt_execs=[],  # no NT exec at all
    )
    assert len(_phantoms(findings)) == 1


def test_non_override_account_still_matches_under_name():
    """Fall-through: for the majority of accounts broker_account_name == name, so
    COALESCE resolves to the same value and matching is byte-identical (no-op).

    Documents the common production path: a non-override account (e.g.
    'SimCT-Apex-2') whose NT exec reports under the same name still matches → no
    phantom. Guards against a future change that breaks the COALESCE fall-through.
    """
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    findings = m.cross_check_nt(
        strats=[_strat("SimCT-Apex-2", sid=244, instr="MNQ.v.0")],
        orders=[_order(244, t)],
        positions=[],
        nt_execs=[_nt_exec("SimCT-Apex-2", t, instr="MNQ 06-26")],
    )
    assert _phantoms(findings) == [], _phantoms(findings)


# ── Race-fill-miss path (ISC-3) ─────────────────────────────────────────────

def test_race_fill_miss_uses_effective_account():
    """FIX (AC #3): an unmatched override-account NT exec is reconciled against the
    strategy via the effective account → attributed RACE_FILL_MISS for the sid."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)  # post 13:30 UTC session open
    findings = m.cross_check_nt(
        strats=[_strat(BROKER_NAME)],
        orders=[],       # no Ralph order
        positions=[],    # no closed position to match the exit
        nt_execs=[_nt_exec(BROKER_NAME, t)],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1 and misses[0]["strategy_id"] == SID, misses


def test_race_fill_miss_invisible_under_raw_simname():
    """BUG: raw sa.name can't map the override-named exec → exec silently unreconciled."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    findings = m.cross_check_nt(
        strats=[_strat(RAW_NAME)],
        orders=[],
        positions=[],
        nt_execs=[_nt_exec(BROKER_NAME, t)],
    )
    assert _race_misses(findings) == []


# ── Persisted historical contract attribution ───────────────────────────────

def test_disabled_fractional_ym_persisted_mym_order_matches_nt_fill():
    """A disabled historical micro order is not rewritten to today's YM config."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    historical_order = (701, "Filled", None, t, "", "SimRalph-148", "MYM SEP26", "MYM")
    findings = m.cross_check_nt(
        strats=[],
        orders=[historical_order],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-148", t, instr="MYMU6")],
    )
    assert _phantoms(findings) == [], _phantoms(findings)


def test_unmatched_persisted_mym_execution_attributes_historical_sid():
    """RACE_FILL_MISS uses historical MYM metadata even after the seat is disabled."""
    m = load_post_market_audit_module()
    order_time = datetime(2026, 6, 10, 14, 0, 0)
    exec_time = datetime(2026, 6, 10, 14, 2, 0)
    historical_order = (702, "Rejected", None, order_time, "", "SimRalph-148", "MYM SEP26", "MYM")
    findings = m.cross_check_nt(
        strats=[],
        orders=[historical_order],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-148", exec_time, instr="MYM SEP26")],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1 and misses[0]["strategy_id"] == 702, misses


def test_persisted_order_contract_wins_over_current_strategy_size():
    """Changing a currently enabled YM seat cannot rewrite yesterday's MYM order."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    # Today's full-size YM configuration differs from yesterday's persisted MYM order.
    current_strat = _strat("SimRalph-148", sid=703, instr="YM.v.0")
    historical_order = (703, "Filled", None, t, "", "SimRalph-148", "MYM SEP26", "MYM")
    findings = m.cross_check_nt(
        strats=[current_strat],
        orders=[historical_order],
        positions=[],
        nt_execs=[_nt_exec("SimRalph-148", t, instr="MYM SEP26")],
    )
    assert _phantoms(findings) == [], _phantoms(findings)


# ── Producer-side SQL fix (pins the actual change in CI) ─────────────────────

def test_load_live_data_select_uses_coalesce_broker_account():
    """The strat-load SELECT must resolve the broker override; raw sa.name regresses #563.

    The real fix is SQL-side, so the unit suite can only static-pin it here; the
    end-to-end proof is the 2026-06-10 real-data audit run (acceptance #1).
    """
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "post_market_audit.py"
    src = script_path.read_text()
    # The load_live_data SELECT field [4] must be the COALESCE, not bare `sa.name,`.
    assert re.search(r"COALESCE\(\s*sa\.broker_account_name\s*,\s*sa\.name\s*\)", src), \
        "load_live_data SELECT no longer COALESCEs broker_account_name — #563 regression"


def test_load_live_data_select_positional_contract():
    """Lock the positional tuple contract the fix depends on (Forge LOW).

    field [4] is consumed by index everywhere (cross_check_nt s[4], sid_account,
    sid_by_acct_instr). The COALESCE must stay in the 5th column slot — immediately
    after w.parameters::text (field [3]) — and sa.role must remain just before
    ls.max_positions (it is carved off into bench_strategy_ids before strats is
    truncated). A future SELECT reorder would keep the regex guard above green
    while silently moving the effective account off [4]; this pins the order.
    """
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "post_market_audit.py"
    src = script_path.read_text()
    assert re.search(
        r"w\.parameters::text,\s*COALESCE\(\s*sa\.broker_account_name\s*,\s*sa\.name\s*\)",
        src,
    ), "COALESCE effective-account moved off field [4] (must follow w.parameters::text) — #563"
    assert re.search(r"ls\.session_end,\s*ls\.trading_days,\s*sa\.role,\s*ls\.max_positions", src), \
        "sa.role no longer immediately before ls.max_positions — strats carve-out assumption broken"
    assert "strats.append(tuple(r[:16]))" in src, \
        "strats tuple must retain role + max_positions for #895 position-window model"
    for table_alias in ("lo", "lp"):
        assert re.search(
            rf"COALESCE\(NULLIF\(BTRIM\({table_alias}\.contract_symbol\), ''\), w\.instrument_id\) AS instrument_id",
            src,
        ), f"{table_alias}.contract_symbol must precede mutable winner instrument metadata"
        assert re.search(
            rf"SPLIT_PART\(COALESCE\(NULLIF\(BTRIM\({table_alias}\.contract_symbol\), ''\), w\.instrument_id\), ' ', 1\)",
            src,
        ), f"{table_alias}.contract_symbol root normalization moved or was removed"


# ── Persisted effective-account attribution (issue #1583) ──────────────────

def test_order_snapshot_wins_after_sim_account_reassignment():
    """A SimA order remains SimA after its strategy's current account becomes SimB."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    historical_order = (SID, "Filled", None, t, "", "SimA", "GC 06-26", "GC")
    findings = m.cross_check_nt(
        strats=[_strat("SimB")],
        orders=[historical_order],
        positions=[],
        nt_execs=[_nt_exec("SimA", t)],
    )
    assert _phantoms(findings) == [], _phantoms(findings)


def test_order_snapshot_does_not_follow_reassigned_current_account():
    """A current SimB execution cannot satisfy a historical order routed to SimA."""
    m = load_post_market_audit_module()
    t = datetime(2026, 6, 10, 14, 0, 0)
    historical_order = (SID, "Filled", None, t, "", "SimA", "GC 06-26", "GC")
    findings = m.cross_check_nt(
        strats=[_strat("SimB")],
        orders=[historical_order],
        positions=[],
        nt_execs=[_nt_exec("SimB", t)],
    )
    phantoms = _phantoms(findings)
    assert len(phantoms) == 1 and phantoms[0]["account"] == "SimA", phantoms


def test_position_snapshot_attributes_race_after_sim_account_reassignment():
    """Historical position activity maps an unmatched SimA fill to its original sid."""
    m = load_post_market_audit_module()
    opened = datetime(2026, 6, 10, 13, 55, 0)
    exec_time = datetime(2026, 6, 10, 14, 2, 0)
    historical_position = (
        SID, 1, 4480.0, None, opened, None, None, False,
        "SimA", "GC 06-26", "GC",
    )
    findings = m.cross_check_nt(
        strats=[_strat("SimB")],
        orders=[],
        positions=[historical_position],
        nt_execs=[_nt_exec("SimA", exec_time)],
    )
    misses = _race_misses(findings)
    assert len(misses) == 1, misses
    assert misses[0]["strategy_id"] == SID and misses[0]["account"] == "SimA"


def test_historical_loaders_prefer_snapshot_with_legacy_fallback():
    """SQL consumers use nonblank snapshots first and current mapping only for legacy rows."""
    repo_root = Path(__file__).resolve().parents[2]
    audit_src = (repo_root / "scripts" / "post_market_audit.py").read_text()
    parity_src = (repo_root / "engine" / "src" / "jobs" / "fill_parity_check.py").read_text()
    reconciler_src = (repo_root / "services" / "nt-webhook" / "reconciler.py").read_text()

    for alias in ("lo", "lp"):
        expected = f"NULLIF(BTRIM({alias}.effective_account), '')"
        assert expected in audit_src
    assert "NULLIF(BTRIM(lo.effective_account), '')" in parity_src
    assert "NULLIF(BTRIM(o.effective_account), '')" in reconciler_src
    assert reconciler_src.count("NULLIF(BTRIM(p.effective_account), '')") >= 4
    assert reconciler_src.count("LOWER(sa.name) = LOWER(%(account)s)") >= 3


def test_migration_marks_legacy_rows_without_nondeterministic_backfill():
    """NULL is explicit legacy provenance; today's mapping is never frozen onto old rows."""
    repo_root = Path(__file__).resolve().parents[2]
    migration = (
        repo_root / "engine" / "migrations" / "v5.2.9_persist_effective_account.sql"
    ).read_text()
    assert migration.count("ADD COLUMN IF NOT EXISTS effective_account TEXT") == 2
    assert migration.count("NULL means legacy row") == 2
    assert "UPDATE live_orders" not in migration
    assert "UPDATE live_positions" not in migration


def test_executor_writers_bind_effective_account_snapshot():
    """Both production INSERTs bind the execution-time account value."""
    repo_root = Path(__file__).resolve().parents[2]
    src = (repo_root / "engine" / "src" / "live" / "executor.py").read_text()
    order_insert = src.split("INSERT INTO live_orders", 1)[1].split("RETURNING id", 1)[0]
    position_insert = src.split("INSERT INTO live_positions", 1)[1].split('"""', 1)[0]
    assert "effective_account" in order_insert and ":effective_account" in order_insert
    assert "effective_account" in position_insert and ":effective_account" in position_insert
