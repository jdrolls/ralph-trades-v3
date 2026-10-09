"""#1901 part D — fill drift, latency and coverage denominators for the audit.

Pure-function tests for ``scripts/execution_fill_drift.py`` plus the
post_market_audit wiring that feeds it (reference prices from the backtest
signal frame, clean copy-trade groups for follower legs). No database.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    script_path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def drift():
    return _load("execution_fill_drift")


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def _fill(price, qty=1, t=None, *, fid=None, side="Long", account="SRC"):
    return {
        "id": fid,
        "price": price,
        "quantity": qty,
        "nt_time": t or _utc(2026, 10, 1, 14, 0),
        "side": side,
        "account": account,
    }


# ── instrument config ────────────────────────────────────────────────────

def test_tick_value_map_matches_apex_instrument_config(drift):
    """Drift guard: the audit's tick values mirror apex INSTRUMENT_CONFIG exactly."""
    engine_dir = REPO_ROOT / "engine"
    if str(engine_dir) not in sys.path:
        sys.path.insert(0, str(engine_dir))
    from src.core.apex import ApexPhaseSimulator

    apex = {
        root: (cfg["tick_value"], cfg["point_value"])
        for root, cfg in ApexPhaseSimulator.INSTRUMENT_CONFIG.items()
    }
    ours = {
        root: (drift.TICK_VALUE_BY_ROOT[root], drift.point_value_for_root(root))
        for root in drift.TICK_VALUE_BY_ROOT
    }
    assert ours == apex


def test_tick_size_is_tick_value_over_point_value(drift):
    es = drift.instrument_tick_spec("ES")
    assert es == {"root": "ES", "tick_size": 0.25, "tick_value": 12.5, "point_value": 50.0}
    assert drift.instrument_tick_spec("es dec26")["root"] == "ES"
    assert drift.instrument_tick_spec("NOPE") is None


# ── adverse drift sign convention ────────────────────────────────────────

@pytest.mark.parametrize(
    "side,leg,reference,actual,expected_ticks",
    [
        ("long", "entry", 5000.00, 5000.50, 2.0),    # paid up -> adverse
        ("long", "entry", 5000.00, 4999.75, -1.0),   # bought cheaper -> favorable
        ("short", "entry", 5000.00, 4999.50, 2.0),   # sold lower -> adverse
        ("short", "entry", 5000.00, 5000.25, -1.0),  # sold higher -> favorable
        ("long", "exit", 5010.00, 5009.50, 2.0),     # sold lower on exit -> adverse
        ("long", "exit", 5010.00, 5010.25, -1.0),
        ("short", "exit", 4990.00, 4990.75, 3.0),    # bought back higher -> adverse
        ("short", "exit", 4990.00, 4989.75, -1.0),
    ],
)
def test_adverse_drift_sign_convention(drift, side, leg, reference, actual, expected_ticks):
    result = drift.adverse_fill_drift(side, leg, reference, actual, 2, "ES")
    assert result["status"] == "available"
    assert result["ticks"] == pytest.approx(expected_ticks)
    # dollars = ticks x tick_value x qty
    assert result["dollars"] == pytest.approx(expected_ticks * 12.5 * 2)


def test_zero_drift_is_not_negative_zero(drift):
    import math

    result = drift.adverse_fill_drift("short", "exit", 4998.0, 4998.0, 1, "ES")
    assert result["ticks"] == 0.0 and math.copysign(1.0, result["ticks"]) == 1.0
    assert math.copysign(1.0, result["dollars"]) == 1.0


def test_adverse_drift_unavailable_is_not_zero(drift):
    missing_ref = drift.adverse_fill_drift("long", "entry", None, 5000.0, 1, "ES")
    assert missing_ref["status"] == "unavailable"
    assert missing_ref["ticks"] is None and missing_ref["dollars"] is None
    assert "reference" in missing_ref["reason"]

    missing_fill = drift.adverse_fill_drift("long", "entry", 5000.0, None, 1, "ES")
    assert missing_fill["status"] == "unavailable" and missing_fill["ticks"] is None

    unknown_root = drift.adverse_fill_drift("long", "entry", 1.0, 1.1, 1, "ZZZ")
    assert unknown_root["status"] == "unavailable"
    assert "tick" in unknown_root["reason"]

    bad_side = drift.adverse_fill_drift("flat", "entry", 1.0, 1.1, 1, "ES")
    assert bad_side["status"] == "unavailable"


def test_tolerance_is_declared_uncalibrated_not_invented(drift):
    result = drift.adverse_fill_drift("long", "entry", 5000.0, 5001.0, 1, "ES")
    tol = result["tolerance"]
    assert tol["status"] == "uncalibrated"
    assert tol["ticks"] is None
    assert tol["source"] is None
    assert result["within_tolerance"] is None


# ── partial fills ────────────────────────────────────────────────────────

def test_weighted_average_fill_weights_by_quantity_and_counts_each_fill_once(drift):
    fills = [
        _fill(100.0, 1, _utc(2026, 10, 1, 14, 0, 1), fid=1),
        _fill(101.0, 3, _utc(2026, 10, 1, 14, 0, 3), fid=2),
        _fill(101.0, 3, _utc(2026, 10, 1, 14, 0, 3), fid=2),  # duplicate row of fill 2
    ]
    result = drift.weighted_average_fill(fills)
    assert result["status"] == "available"
    assert result["quantity"] == 4
    assert result["fill_count"] == 2
    assert result["duplicate_fill_count"] == 1
    assert result["price"] == pytest.approx((100.0 * 1 + 101.0 * 3) / 4)
    assert result["first_time"] == pd.Timestamp("2026-10-01 14:00:01")
    assert result["last_time"] == pd.Timestamp("2026-10-01 14:00:03")


def test_weighted_average_fill_without_ids_keeps_distinct_partials(drift):
    # Identical partials without a durable id are NOT collapsed: identity is unknown.
    fills = [_fill(100.0, 1), _fill(100.0, 1)]
    result = drift.weighted_average_fill(fills)
    assert result["quantity"] == 2 and result["fill_count"] == 2


def test_weighted_average_fill_empty_is_unavailable(drift):
    result = drift.weighted_average_fill([])
    assert result["status"] == "unavailable"
    assert result["price"] is None and result["quantity"] == 0


def test_weighted_average_fill_rejects_malformed_rows(drift):
    result = drift.weighted_average_fill([_fill(None, 1), _fill(100.0, 0)])
    assert result["status"] == "unavailable"
    assert result["malformed_fill_count"] == 2


# ── latency ──────────────────────────────────────────────────────────────

def test_latency_all_segments(drift):
    lat = drift.latency_breakdown(
        reference_time=_utc(2026, 10, 1, 14, 0, 0),
        submit_time=datetime(2026, 10, 1, 14, 0, 2),  # naive == UTC (DB convention)
        master_fill_time=_utc(2026, 10, 1, 14, 0, 3),
        follower_fill_time=_utc(2026, 10, 1, 14, 0, 4, 500000),
    )
    assert lat["signal_to_submit"] == {"status": "available", "seconds": 2.0, "reason": None}
    assert lat["submit_to_master_fill"]["seconds"] == 1.0
    assert lat["master_to_follower_fill"]["seconds"] == 1.5
    assert lat["signal_to_master_fill"]["seconds"] == 3.0


def test_latency_missing_timestamps_reported_unavailable(drift):
    lat = drift.latency_breakdown(
        reference_time=None,
        submit_time=_utc(2026, 10, 1, 14, 0, 2),
        master_fill_time=_utc(2026, 10, 1, 14, 0, 3),
        follower_fill_time=None,
    )
    assert lat["signal_to_submit"]["status"] == "unavailable"
    assert lat["signal_to_submit"]["seconds"] is None
    assert "reference" in lat["signal_to_submit"]["reason"]
    assert lat["submit_to_master_fill"]["seconds"] == 1.0
    assert lat["master_to_follower_fill"]["status"] == "unavailable"
    assert "follower" in lat["master_to_follower_fill"]["reason"]


# ── entry chain resolution (durable ids only) ────────────────────────────

def test_resolve_entry_chain_by_durable_ids(drift):
    fills = [{"matched_order_id": 11}, {"matched_order_id": 11}]
    orders = {11: {"id": 11, "decision_fingerprint": "fp1", "created_at": datetime(2026, 10, 1, 14, 0, 2)}}
    decisions = {"fp1": [{"candidate_time": _utc(2026, 10, 1, 13, 55), "action": "Buy"}]}
    chain = drift.resolve_entry_chain(fills, orders, decisions)
    assert chain["status"] == "resolved"
    assert chain["decision_fingerprint"] == "fp1"
    assert chain["action"] == "Buy"
    assert chain["submit_time"] == datetime(2026, 10, 1, 14, 0, 2)


@pytest.mark.parametrize(
    "fills,orders,decisions,status,reason_fragment",
    [
        ([], {}, {}, "unresolved", "no master entry fill"),
        ([{"matched_order_id": None}], {}, {}, "unresolved", "matched_order_id"),
        ([{"matched_order_id": 5}], {}, {}, "unresolved", "live_orders"),
        ([{"matched_order_id": 5}], {5: {"id": 5, "decision_fingerprint": None}}, {}, "unresolved", "fingerprint"),
        ([{"matched_order_id": 5}], {5: {"id": 5, "decision_fingerprint": "fp"}}, {}, "unresolved", "receipt"),
        (
            [{"matched_order_id": 5}, {"matched_order_id": 6}],
            {5: {"id": 5, "decision_fingerprint": "a"}, 6: {"id": 6, "decision_fingerprint": "b"}},
            {"a": [{"candidate_time": _utc(2026, 1, 1), "action": "Buy"}],
             "b": [{"candidate_time": _utc(2026, 1, 1), "action": "Buy"}]},
            "ambiguous", "fingerprints",
        ),
        (
            [{"matched_order_id": 5}],
            {5: {"id": 5, "decision_fingerprint": "a"}},
            {"a": [{"candidate_time": _utc(2026, 1, 1), "action": "Buy"},
                   {"candidate_time": _utc(2026, 1, 1, 0, 5), "action": "Buy"}]},
            "ambiguous", "receipts",
        ),
    ],
)
def test_resolve_entry_chain_gaps(drift, fills, orders, decisions, status, reason_fragment):
    chain = drift.resolve_entry_chain(fills, orders, decisions)
    assert chain["status"] == status
    assert reason_fragment in chain["reason"]


def test_entry_chain_with_any_unlinked_fill_is_unresolved(drift):
    """Sol review MEDIUM (PR #2172): one fill lacking matched_order_id must not be
    silently dropped while the rest of the chain resolves."""
    orders = {11: {"id": 11, "decision_fingerprint": "fp1", "created_at": datetime(2026, 10, 1, 14)}}
    decisions = {"fp1": [{"candidate_time": _utc(2026, 10, 1, 13, 55), "action": "Buy"}]}
    chain = drift.resolve_entry_chain(
        [{"matched_order_id": 11}, {"matched_order_id": None}], orders, decisions)
    assert chain["status"] == "unresolved"
    assert "1 of 2" in chain["reason"] and "matched_order_id" in chain["reason"]


def test_entry_chain_with_any_order_missing_fingerprint_is_unresolved(drift):
    orders = {
        11: {"id": 11, "decision_fingerprint": "fp1", "created_at": datetime(2026, 10, 1, 14)},
        12: {"id": 12, "decision_fingerprint": None, "created_at": datetime(2026, 10, 1, 14)},
    }
    decisions = {"fp1": [{"candidate_time": _utc(2026, 10, 1, 13, 55), "action": "Buy"}]}
    chain = drift.resolve_entry_chain(
        [{"matched_order_id": 11}, {"matched_order_id": 12}], orders, decisions)
    assert chain["status"] == "unresolved"
    assert "1 of 2" in chain["reason"] and "decision_fingerprint" in chain["reason"]


def test_partially_attested_trade_never_reaches_matched_or_drift(drift):
    chain = drift.resolve_entry_chain(
        [{"matched_order_id": 11}, {"matched_order_id": None}],
        {11: {"id": 11, "decision_fingerprint": "fp1", "created_at": datetime(2026, 10, 1, 14, 0, 2)}},
        {"fp1": [{"candidate_time": T0, "action": "Buy"}]},
    )
    report = drift.build_execution_drift_report(
        [_trade(1, chain=chain)], {1: _reference([_ref_entry()])}, strategy_ids=[1])
    cov = report["strategies"][1]["coverage"]
    assert cov["matched"] == 0 and cov["unresolved"] == 1
    assert report["strategies"][1]["fill_drift"]["entry_master_vs_reference"]["n"] == 0


# ── report: coverage, decision parity, drift exclusion ───────────────────

T0 = _utc(2026, 10, 1, 14, 0)


def _trade(position_id, *, sid=1, side="long", chain=None, candidate=T0, action="Buy",
           entry=5000.25, exit_=5005.0, pnl=100.0, followers=None, intended_exit=None):
    entry_side, exit_side = ("Long", "Short") if side == "long" else ("Short", "Long")
    return {
        "strategy_id": sid,
        "position_id": position_id,
        "side": side,
        "quantity": 1,
        "instrument_root": "ES",
        "realized_pnl": pnl,
        "is_bench": False,
        "entry_chain": chain or {
            "status": "resolved", "reason": None, "decision_fingerprint": f"fp{position_id}",
            "candidate_time": candidate, "action": action,
            "submit_time": datetime(2026, 10, 1, 14, 0, 2),
        },
        "master_entry_fills": [_fill(entry, 1, _utc(2026, 10, 1, 14, 0, 3), fid=position_id * 10, side=entry_side)],
        "master_exit_fills": [_fill(exit_, 1, _utc(2026, 10, 1, 15, 0), fid=position_id * 10 + 1, side=exit_side)],
        "intended_exit": intended_exit or {"price": None, "kind": "other",
                                           "reason": "non-bracket exit; no intended exit price recorded"},
        "followers": followers or [],
    }


def _reference(entries, status="available", reason=None):
    return {"status": status, "reason": reason, "entries": entries}


def _ref_entry(t=T0, action="Buy", price=5000.0, ref_time=None):
    return {"time": t, "action": action, "reference_price": price,
            "reference_time": ref_time or _utc(2026, 10, 1, 14, 0, 0)}


def test_matched_trade_reports_entry_drift_and_latency(drift):
    report = drift.build_execution_drift_report(
        [_trade(1)], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    trade = report["trades"][0]
    assert trade["decision"]["outcome"] == "matched"
    assert trade["entry_drift"]["master_vs_reference"]["ticks"] == pytest.approx(1.0)
    assert trade["entry_drift"]["master_vs_reference"]["dollars"] == pytest.approx(12.5)
    assert trade["latency"]["signal_to_submit"]["seconds"] == 2.0
    summary = report["strategies"][1]
    assert summary["coverage"]["reference_signals"] == 1
    assert summary["coverage"]["matched"] == 1
    assert summary["coverage"]["coverage_ratio"] == "1/1"
    assert summary["decision_parity"]["status"] == "MATCH"
    assert summary["fill_drift"]["entry_master_vs_reference"]["n"] == 1
    assert summary["fill_drift"]["entry_master_vs_reference"]["total_dollars"] == pytest.approx(12.5)
    assert summary["fill_drift"]["entry_master_vs_reference"]["tolerance"]["status"] == "uncalibrated"


def test_missing_and_extra_flagged_even_with_positive_pnl(drift):
    # Reference has 2 signals; live took one of them plus one never-referenced trade.
    trades = [
        _trade(1, candidate=T0, pnl=500.0),
        _trade(2, candidate=_utc(2026, 10, 1, 16, 0), pnl=900.0),  # extra
    ]
    reference = _reference([_ref_entry(t=T0), _ref_entry(t=_utc(2026, 10, 1, 15, 0))])
    report = drift.build_execution_drift_report(trades, {1: reference}, strategy_ids=[1])
    summary = report["strategies"][1]
    cov = summary["coverage"]
    assert cov["matched"] == 1
    assert cov["missing"] == 1
    assert cov["extra"] == 1
    assert cov["coverage_ratio"] == "1/2"
    assert summary["decision_parity"]["status"] == "DIVERGENT"
    assert summary["live_pnl"] == pytest.approx(1400.0)
    assert summary["decision_parity"]["positive_pnl_does_not_excuse"] is True
    assert report["overall"]["decision_parity"]["status"] == "DIVERGENT"
    assert report["overall"]["coverage"]["missing"] == 1
    assert report["overall"]["coverage"]["extra"] == 1


def test_ambiguous_excluded_from_drift_but_counted(drift):
    ambiguous_chain = {"status": "ambiguous", "reason": "2 decision fingerprints",
                       "decision_fingerprint": None, "candidate_time": None, "action": None,
                       "submit_time": None}
    trades = [_trade(1), _trade(2, chain=ambiguous_chain, entry=5010.0)]
    report = drift.build_execution_drift_report(
        trades, {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    by_pid = {t["position_id"]: t for t in report["trades"]}
    assert by_pid[2]["decision"]["outcome"] == "ambiguous"
    assert by_pid[2]["entry_drift"]["master_vs_reference"]["status"] == "excluded"
    cov = report["strategies"][1]["coverage"]
    assert cov["live_trades"] == 2
    assert cov["ambiguous"] == 1
    assert cov["matched"] == 1
    drift_summary = report["strategies"][1]["fill_drift"]["entry_master_vs_reference"]
    assert drift_summary["n"] == 1  # ambiguous trade's 40-tick entry is not in the numbers
    assert drift_summary["excluded"] == 1
    assert report["strategies"][1]["decision_parity"]["status"] == "INCOMPLETE"


def test_two_live_trades_claiming_one_reference_signal_are_ambiguous(drift):
    trades = [_trade(1), _trade(2)]  # both resolved to the same candidate time/action
    report = drift.build_execution_drift_report(
        trades, {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    cov = report["strategies"][1]["coverage"]
    assert cov["ambiguous"] == 2
    assert cov["matched"] == 0
    assert cov["reference_signals_ambiguous"] == 1
    assert cov["missing"] == 0


def test_unresolved_trade_counted_not_called_extra(drift):
    unresolved = {"status": "unresolved", "reason": "no live_signal_decisions receipt",
                  "decision_fingerprint": "fp", "candidate_time": None, "action": None,
                  "submit_time": datetime(2026, 10, 1, 14, 0, 2)}
    report = drift.build_execution_drift_report(
        [_trade(1, chain=unresolved)], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    cov = report["strategies"][1]["coverage"]
    assert cov["unresolved"] == 1
    assert cov["extra"] == 0
    assert cov["missing"] == 1
    # Submit latency still reported from the durable order even without a receipt.
    trade = report["trades"][0]
    assert trade["latency"]["submit_to_master_fill"]["seconds"] == 1.0


def test_unavailable_reference_reported_unavailable_not_zero(drift):
    report = drift.build_execution_drift_report(
        [_trade(1)], {1: _reference([], status="unavailable", reason="backtests not run")},
        strategy_ids=[1, 2],
    )
    s1 = report["strategies"][1]
    assert s1["coverage"]["reference_signals"] is None
    assert s1["coverage"]["missing"] is None
    assert s1["coverage"]["extra"] is None
    assert s1["coverage"]["reference_unavailable"] == 1
    assert s1["coverage"]["coverage_ratio"] is None
    assert s1["decision_parity"]["status"] == "UNAVAILABLE"
    assert s1["decision_parity"]["reason"] == "backtests not run"
    assert report["trades"][0]["entry_drift"]["master_vs_reference"]["status"] == "unavailable"
    assert s1["fill_drift"]["entry_master_vs_reference"]["n"] == 0
    assert s1["fill_drift"]["entry_master_vs_reference"]["unavailable"] == 1
    assert s1["fill_drift"]["entry_master_vs_reference"]["mean_ticks"] is None
    # Strategy 2 has no trades and no reference entry at all -> unavailable, not zero.
    s2 = report["strategies"][2]
    assert s2["coverage"]["reference_signals"] is None
    assert s2["decision_parity"]["status"] == "UNAVAILABLE"
    assert report["overall"]["coverage"]["reference_signals"] is None
    assert report["overall"]["coverage"]["strategies_reference_unavailable"] == 2


def test_side_mismatch_is_a_decision_divergence(drift):
    report = drift.build_execution_drift_report(
        [_trade(1, side="short", action="Buy", entry=4999.75)],
        {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    trade = report["trades"][0]
    assert trade["decision"]["outcome"] == "matched"
    assert trade["decision"]["side_mismatch"] is True
    assert report["strategies"][1]["decision_parity"]["side_mismatches"] == 1
    assert report["strategies"][1]["decision_parity"]["status"] == "DIVERGENT"


def _durable(fill, position_id=1):
    return {**fill, "matched_position_id": position_id}


def test_follower_drift_and_exit_vs_intended_bracket(drift):
    follower = {
        "account": "MIRROR-1", "status": "resolved", "reason": None,
        "entry_fills": [_durable(_fill(5000.50, 1, _utc(2026, 10, 1, 14, 0, 4), fid=901, account="MIRROR-1"))],
        "exit_fills": [_durable(_fill(4994.50, 1, _utc(2026, 10, 1, 15, 0, 1), fid=902, side="Short",
                                      account="MIRROR-1"))],
    }
    trade = _trade(1, exit_=4994.75, followers=[follower],
                   intended_exit={"price": 4995.0, "kind": "stop", "reason": None})
    report = drift.build_execution_drift_report(
        [trade], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    rec = report["trades"][0]
    assert rec["exit_drift"]["master_vs_intended"]["ticks"] == pytest.approx(1.0)
    leg = rec["followers"][0]
    assert leg["entry_drift_vs_master"]["ticks"] == pytest.approx(1.0)
    assert leg["entry_drift_vs_reference"]["ticks"] == pytest.approx(2.0)
    assert leg["exit_drift_vs_master"]["ticks"] == pytest.approx(1.0)
    assert leg["latency_master_to_follower_fill"]["seconds"] == 1.0
    fd = report["strategies"][1]["fill_drift"]
    assert fd["entry_follower_vs_master"]["n"] == 1
    assert fd["exit_master_vs_intended"]["total_dollars"] == pytest.approx(12.5)
    fc = report["strategies"][1]["follower_coverage"]
    assert fc == {"legs": 1, "resolved": 1, "ambiguous": 0, "unresolved": 0,
                  "unresolved_follower_attribution": 0}


@pytest.mark.parametrize("linked_entry,linked_exit", [(False, False), (True, False), (False, True)])
def test_proximity_only_follower_leg_never_contributes_drift(drift, linked_entry, linked_exit):
    """Sol review HIGH (PR #2172): a leg the copy-trade matcher placed by time
    window, with no matched_position_id/order link back to the source position,
    is counted in coverage but excluded from every drift number."""
    entry = _fill(5000.50, 1, _utc(2026, 10, 1, 14, 0, 4), fid=901, account="MIRROR-1")
    exit_ = _fill(4994.50, 1, _utc(2026, 10, 1, 15, 0, 1), fid=902, side="Short", account="MIRROR-1")
    entry = {**entry, "order_id": None, "matched_position_id": 1 if linked_entry else None}
    exit_ = {**exit_, "order_id": None, "matched_position_id": 1 if linked_exit else None}
    follower = {"account": "MIRROR-1", "status": "resolved", "reason": None,
                "entry_fills": [entry], "exit_fills": [exit_]}
    report = drift.build_execution_drift_report(
        [_trade(1, followers=[follower])], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    leg = report["trades"][0]["followers"][0]
    assert leg["attribution"] == "unresolved_follower_attribution"
    assert "durable link" in leg["attribution_reason"]
    for key in ("entry_drift_vs_master", "entry_drift_vs_reference", "exit_drift_vs_master"):
        assert leg[key]["status"] == "excluded" and leg[key]["ticks"] is None
    fd = report["strategies"][1]["fill_drift"]
    for metric in ("entry_follower_vs_master", "entry_follower_vs_reference", "exit_follower_vs_master"):
        assert fd[metric]["n"] == 0 and fd[metric]["excluded"] == 1
        assert fd[metric]["total_dollars"] is None
    fc = report["strategies"][1]["follower_coverage"]
    assert fc["legs"] == 1 and fc["resolved"] == 0 and fc["unresolved_follower_attribution"] == 1
    assert report["overall"]["follower_coverage"]["unresolved_follower_attribution"] == 1
    assert "unresolved_follower_attribution=1" in "\n".join(drift.render_execution_drift_lines(report))


def test_follower_link_to_a_different_position_is_not_durable(drift):
    follower = {"account": "M", "status": "resolved", "reason": None,
                "entry_fills": [_durable(_fill(5000.5, 1, fid=901), position_id=99)], "exit_fills": []}
    ok, reason = drift.follower_leg_is_durable(follower, 1)
    assert ok is False and "1 of 1" in reason


def test_ambiguous_follower_excluded_from_follower_drift(drift):
    follower = {"account": "MIRROR-1", "status": "ambiguous", "reason": "possible cross-follower fills",
                "entry_fills": [_fill(5003.0, 1, fid=901)], "exit_fills": []}
    report = drift.build_execution_drift_report(
        [_trade(1, followers=[follower])], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    leg = report["trades"][0]["followers"][0]
    assert leg["entry_drift_vs_master"]["status"] == "excluded"
    fd = report["strategies"][1]["fill_drift"]["entry_follower_vs_master"]
    assert fd["n"] == 0 and fd["excluded"] == 1
    assert report["strategies"][1]["follower_coverage"]["ambiguous"] == 1


def test_non_bracket_exit_reports_unavailable_intended_price(drift):
    report = drift.build_execution_drift_report(
        [_trade(1)], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    exit_drift = report["trades"][0]["exit_drift"]["master_vs_intended"]
    assert exit_drift["status"] == "unavailable"
    assert exit_drift["ticks"] is None


def test_render_report_lines_mentions_coverage_and_uncalibrated(drift):
    report = drift.build_execution_drift_report(
        [_trade(1)], {1: _reference([_ref_entry(), _ref_entry(t=_utc(2026, 10, 1, 15))])},
        strategy_ids=[1],
    )
    text = "\n".join(drift.render_execution_drift_lines(report))
    assert "matched 1/2" in text
    assert "missing=1" in text
    assert "uncalibrated" in text
    assert "DIVERGENT" in text


def test_summary_is_json_serializable(drift):
    import json

    report = drift.build_execution_drift_report(
        [_trade(1)], {1: _reference([_ref_entry()])}, strategy_ids=[1],
    )
    payload = drift.execution_drift_summary_payload(report)
    json.dumps(payload, default=str)
    assert set(payload) >= {"overall", "strategies", "tolerance_calibration"}


# ── post_market_audit wiring ─────────────────────────────────────────────

@pytest.fixture(scope="module")
def audit():
    return _load("post_market_audit")


def test_reference_entry_prices_use_backtester_next_bar_open(audit):
    idx = pd.date_range("2026-10-01 14:00", periods=4, freq="1min", tz="UTC")
    frame = pd.DataFrame({"Open": [10.0, 11.0, 12.0, 13.0]}, index=idx)
    entries = [{"time": idx[1], "action": "Buy"}, {"time": idx[3], "action": "Sell"}]
    prices = audit.reference_entry_prices(entries, frame, entry_offset_bars=1)
    assert prices[0]["reference_price"] == 12.0
    assert prices[0]["reference_time"] == idx[2]
    # Signal on the last bar has no executable bar -> unavailable, not a guess.
    assert prices[1]["reference_price"] is None
    htf = audit.reference_entry_prices(entries[:1], frame, entry_offset_bars=0)
    assert htf[0]["reference_price"] == 11.0


def test_copy_trade_parity_include_clean_returns_clean_groups(audit):
    t0 = _utc(2026, 10, 1, 14, 0)
    t1 = _utc(2026, 10, 1, 14, 30)
    pos = {
        "live_strategy_id": 7, "source_account": "SRC", "mirror_account": "MIR",
        "instrument_id": "ES.v.0", "position_id": 1, "contract_symbol": "ES DEC26",
        "quantity": 1, "avg_entry_price": 5000.0, "opened_at": t0, "closed_at": t1,
        "realized_pnl": 50.0, "entry_suspect": False,
    }
    mirror = [
        {"account": "MIR", "instrument": "ES DEC26", "side": "Long", "quantity": 1,
         "price": 5000.0, "nt_time": t0, "classification": "mirror"},
        {"account": "MIR", "instrument": "ES DEC26", "side": "Short", "quantity": 1,
         "price": 5001.0, "nt_time": t1, "classification": "mirror"},
    ]
    assert audit.build_copy_trade_parity_records([pos], mirror) == []
    clean = audit.build_copy_trade_parity_records([pos], mirror, include_clean=True)
    assert [r["kind"] for r in clean] == [audit.COPY_TRADE_CLEAN_KIND]
    assert clean[0]["positions"][0]["fills"] == mirror


SRC_ACCT = "SimSRC-1"
T_OPEN = _utc(2026, 10, 1, 14, 0)
T_EXIT = _utc(2026, 10, 1, 15, 0)
BRACKET_POSITION = {"stop_order_id": "STP1", "take_profit_order_id": "TP1",
                    "effective_account": SRC_ACCT, "opened_at": T_OPEN}


def _ev(price, t, *, account=SRC_ACCT, state="Working", field="stop_price", instrument="ES DEC26"):
    other = "limit_price" if field == "stop_price" else "stop_price"
    return {field: price, other: None, "nt_time": t, "order_state": state,
            "account": account, "instrument": instrument}


def _exit(order_id, t=T_EXIT, account=SRC_ACCT):
    return {"order_id": order_id, "nt_time": t, "account": account, "instrument": "ES DEC26"}


def test_intended_exit_uses_position_bracket_order_ids(audit):
    events = {
        "STP1": [
            _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Submitted"),
            _ev(4995.0, _utc(2026, 10, 1, 14, 1, 1), state="Accepted"),
            _ev(4999.0, _utc(2026, 10, 1, 15, 0, 1), state="Filled"),  # after the last fill: outside lifetime
        ],
        "TP1": [_ev(5010.0, _utc(2026, 10, 1, 14, 1), field="limit_price", state="Working")],
    }
    stop = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert stop["status"] == "resolved" and stop["kind"] == "stop" and stop["price"] == 4995.0
    target = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("TP1")], events)
    assert target["kind"] == "target" and target["price"] == 5010.0
    other = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("FLAT9")], events)
    assert other["price"] is None and other["kind"] == "other"
    split = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1"), _exit("TP1")], events)
    assert split["price"] is None
    none = audit.intended_exit_from_brackets(BRACKET_POSITION, [], events)
    assert none["price"] is None and none["reason"] == "no master exit fill"


def test_cross_account_same_order_id_is_ignored(audit, drift):
    """Sol round 2 repro: another account's event with the recycled id must not
    become the intended price (was 4900 -> -379 ticks / -$4737.50)."""
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1)),
        _ev(4900.0, _utc(2026, 10, 1, 14, 59), account="OTHER-ACCT"),  # newest overall, wrong account
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "resolved" and result["price"] == 4995.0
    trade = _trade(1, exit_=4994.75, intended_exit=result)
    report = drift.build_execution_drift_report([trade], {1: _reference([_ref_entry()])}, strategy_ids=[1])
    exit_drift = report["trades"][0]["exit_drift"]["master_vs_intended"]
    assert exit_drift["ticks"] == pytest.approx(1.0) and exit_drift["dollars"] == pytest.approx(12.5)


def test_recycled_id_from_earlier_lifetime_on_same_account_is_ignored(audit):
    events = {"STP1": [
        _ev(4800.0, _utc(2026, 10, 1, 9, 0), state="Accepted"),   # earlier lifetime, before submit
        _ev(4800.0, _utc(2026, 10, 1, 9, 30), state="Cancelled"),
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
    ]}
    result = audit.intended_exit_from_brackets(
        BRACKET_POSITION, [_exit("STP1")], events, window_start=_utc(2026, 10, 1, 13, 59, 58))
    assert result["status"] == "resolved" and result["price"] == 4995.0


def test_ambiguous_order_history_within_lifetime_is_unresolved(audit, drift):
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4995.0, _utc(2026, 10, 1, 14, 10), state="Cancelled"),   # first lifetime ends
        _ev(4980.0, _utc(2026, 10, 1, 14, 20), state="Accepted"),    # id recycled inside the window
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "unresolved" and result["price"] is None
    assert "2 order lifetimes" in result["reason"]
    report = drift.build_execution_drift_report(
        [_trade(1, intended_exit=result)], {1: _reference([_ref_entry()])}, strategy_ids=[1])
    assert report["trades"][0]["exit_drift"]["master_vs_intended"]["status"] == "excluded"
    summary = report["strategies"][1]
    assert summary["coverage"]["exit_attribution_unresolved"] == 1
    assert summary["fill_drift"]["exit_master_vs_intended"]["n"] == 0
    assert summary["fill_drift"]["exit_master_vs_intended"]["excluded"] == 1
    assert report["overall"]["coverage"]["exit_attribution_unresolved"] == 1


def test_exit_account_mismatch_with_position_is_unresolved(audit):
    result = audit.intended_exit_from_brackets(
        BRACKET_POSITION, [_exit("STP1", account="SOMEONE-ELSE")],
        {"STP1": [_ev(4995.0, _utc(2026, 10, 1, 14, 1), account="SOMEONE-ELSE")]})
    assert result["status"] == "unresolved"


# ── Sol round 3: attested-only intended exit price ──────────────────────

def test_pending_amendment_is_unresolved(audit):
    """Probe: an unconfirmed ChangeSubmitted must never become the price."""
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4990.0, _utc(2026, 10, 1, 14, 30), state="ChangeSubmitted"),  # never confirmed
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "unresolved" and result["price"] is None
    assert "ChangeSubmitted".lower() in result["reason"]


@pytest.mark.parametrize("state", ["ChangePending", "ChangeSubmitted", "Changed", "Replaced", "Amended"])
def test_any_change_family_state_is_unresolved_even_at_same_price(audit, state):
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4995.0, _utc(2026, 10, 1, 14, 30), state=state),
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "unresolved"


def test_dedup_trailing_stop_history_is_unresolved(audit):
    """Probe: the exporter dedups (order_id, state), so a trailing stop shows the
    first Working at the original price, one ChangeSubmitted, and then nothing —
    the operative price at the fill is not in the history."""
    events = {"STP1": [
        _ev(4990.0, _utc(2026, 10, 1, 14, 1), state="Submitted"),
        _ev(4990.0, _utc(2026, 10, 1, 14, 1, 1), state="Accepted"),
        _ev(4990.0, _utc(2026, 10, 1, 14, 1, 2), state="Working"),
        _ev(4993.0, _utc(2026, 10, 1, 14, 20), state="ChangeSubmitted"),
        # later re-emitted Working at 4996/4998 were deduped by the exporter
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "unresolved" and result["price"] is None


def test_managed_bracket_seat_is_unavailable(audit, drift):
    managed = {**BRACKET_POSITION, "strategy_parameters": '{"sl_ticks": 8, "trail_ticks": 4}'}
    events = {"STP1": [_ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted")]}
    result = audit.intended_exit_from_brackets(managed, [_exit("STP1")], events)
    assert result["status"] == "unavailable" and result["price"] is None
    assert result["reason"].startswith("managed_bracket")
    report = drift.build_execution_drift_report(
        [_trade(1, intended_exit=result)], {1: _reference([_ref_entry()])}, strategy_ids=[1])
    exit_drift = report["trades"][0]["exit_drift"]["master_vs_intended"]
    assert exit_drift["status"] == "unavailable" and exit_drift["reason"].startswith("managed_bracket")
    # A declared-but-disabled modifier, and ordinary params, are not managed.
    assert audit.strategy_manages_bracket({"trail_ticks": 0})[0] is False
    assert audit.strategy_manages_bracket({"sl_ticks": 8, "tp_ticks": 16})[0] is False
    assert audit.strategy_manages_bracket("{not json")[0] is True


def test_same_timestamp_conflict_is_unresolved_in_every_order(audit):
    """Probe: tie permutation — input order must not pick the price."""
    t = _utc(2026, 10, 1, 14, 1)
    a = _ev(4995.0, t, state="Accepted")
    b = _ev(4990.0, t, state="Working")
    results = [
        audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], {"STP1": order})
        for order in ([a, b], [b, a])
    ]
    assert results[0] == results[1]
    assert results[0]["status"] == "unresolved"
    assert "same timestamp" in results[0]["reason"]


def test_terminal_and_new_event_tie_is_order_independent(audit):
    t = _utc(2026, 10, 1, 14, 10)
    events = [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4995.0, t, state="Cancelled"),
        _ev(4995.0, t, state="Accepted"),
    ]
    forward = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], {"STP1": events})
    backward = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], {"STP1": events[::-1]})
    assert forward == backward


def test_amended_partials_are_unresolved(audit):
    """Probe: two partial exit fills with an amendment between them cannot share
    one intended price."""
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4995.0, _utc(2026, 10, 1, 15, 0), state="PartFilled"),
        _ev(4992.0, _utc(2026, 10, 1, 15, 2), state="ChangeSubmitted"),
    ]}
    fills = [_exit("STP1", t=_utc(2026, 10, 1, 15, 0)), _exit("STP1", t=_utc(2026, 10, 1, 15, 5))]
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, fills, events)
    assert result["status"] == "unresolved" and result["price"] is None


def test_unamended_partials_share_the_single_attested_price(audit, drift):
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4995.0, _utc(2026, 10, 1, 15, 0), state="PartFilled"),
        _ev(4995.0, _utc(2026, 10, 1, 15, 5), state="Filled"),
    ]}
    fills = [_exit("STP1", t=_utc(2026, 10, 1, 15, 0)), _exit("STP1", t=_utc(2026, 10, 1, 15, 5))]
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, fills, events)
    assert result["status"] == "resolved" and result["price"] == 4995.0
    trade = _trade(1, intended_exit=result)
    trade["quantity"] = 2
    trade["master_exit_fills"] = [
        _fill(4994.75, 1, _utc(2026, 10, 1, 15, 0), fid=11, side="Short"),
        _fill(4994.25, 1, _utc(2026, 10, 1, 15, 5), fid=12, side="Short"),
    ]
    report = drift.build_execution_drift_report([trade], {1: _reference([_ref_entry()])}, strategy_ids=[1])
    exit_drift = report["trades"][0]["exit_drift"]["master_vs_intended"]
    # qty-weighted 4994.50 vs the one attested 4995.00 -> 2 ticks adverse x 2 contracts
    assert exit_drift["ticks"] == pytest.approx(2.0) and exit_drift["dollars"] == pytest.approx(50.0)


def test_filled_price_disagreeing_with_submit_is_unresolved(audit):
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1), state="Accepted"),
        _ev(4990.0, _utc(2026, 10, 1, 14, 59), state="Filled"),  # price moved with no change event
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "unresolved"


def test_only_fill_state_carries_price_is_unresolved(audit):
    events = {"STP1": [_ev(4995.0, _utc(2026, 10, 1, 14, 59), state="Filled")]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["status"] == "unresolved"
    assert "original-submit" in result["reason"]


def test_event_for_other_contract_is_ignored(audit):
    events = {"STP1": [
        _ev(4995.0, _utc(2026, 10, 1, 14, 1)),
        _ev(4900.0, _utc(2026, 10, 1, 14, 30), instrument="ES MAR27"),
    ]}
    result = audit.intended_exit_from_brackets(BRACKET_POSITION, [_exit("STP1")], events)
    assert result["price"] == 4995.0


def test_follower_legs_reuse_parity_assignment_and_status(audit):
    base = {"fills": [{"id": 1, "side": "Long"}], "warnings": []}
    records = [
        {"mirror_account": "M1", "positions": [{**base, "position_id": 1}]},
        {"mirror_account": "M2", "positions": [{**base, "position_id": 1,
                                                 "possible_cross_follower_fills": [{"account": "M3"}]}]},
        {"mirror_account": "M3", "positions": [{**base, "position_id": 2, "missing_or_bad_mirror_fills": True,
                                                 "warnings": ["unclosed mirror quantity 1 after replay"]}]},
        # G/B split repeats position 1 for M1 — emitted once.
        {"mirror_account": "M1", "positions": [{**base, "position_id": 1}]},
    ]
    legs = audit.build_drift_follower_legs(records)
    assert [(leg["account"], leg["status"]) for leg in legs[1]] == [("M1", "resolved"), ("M2", "ambiguous")]
    assert legs[2][0]["status"] == "unresolved"
    assert "unclosed" in legs[2][0]["reason"]


def test_reference_builder_marks_unavailable_reasons(audit):
    t = pd.Timestamp("2026-10-01 14:00", tz="UTC")
    ref = audit.build_drift_reference_by_strategy(
        [1, 2, 3], run_backtests=True,
        bt_entry_map={1: [{"time": t, "action": "Buy"}], 2: [{"time": t, "action": "Buy"}]},
        reference_entries_by_sid={1: [{"time": t, "action": "Buy", "reference_price": 5.0,
                                       "reference_time": t}]},
        source_degradation_by_strategy={2: "capture gap"},
    )
    assert ref[1]["status"] == "available"
    assert ref[1]["entries"][0]["reference_price"] == 5.0
    assert ref[2]["status"] == "unavailable" and "capture gap" in ref[2]["reason"]
    assert ref[3]["status"] == "unavailable"
    off = audit.build_drift_reference_by_strategy(
        [1], run_backtests=False, bt_entry_map={}, reference_entries_by_sid={},
        source_degradation_by_strategy={})
    assert "backtests not run" in off[1]["reason"]


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeDB:
    """Dispatch read-only SELECTs by table; records every statement."""

    def __init__(self, tables):
        self.tables = tables
        self.statements = []

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        assert sql.lstrip().upper().startswith("SELECT")
        for marker, rows in self.tables.items():
            if marker in sql:
                return _Rows(rows)
        raise AssertionError(f"unexpected query: {sql[:80]}")


def test_loader_builds_durable_chain_end_to_end(audit):
    from datetime import date

    t_sig = _utc(2026, 10, 1, 13, 59)
    t_sub = datetime(2026, 10, 1, 14, 0, 2)
    db = _FakeDB({
        "FROM live_positions": [(41, 7, -2, _utc(2026, 10, 1, 14, 0, 3), _utc(2026, 10, 1, 15),
                                 120.0, "ES DEC26", "STP", "TP", "SRC")],
        "FROM nt_executions": [
            (1, "e1", None, "SRC", "ES DEC26", "Short", 1, 5000.0, _utc(2026, 10, 1, 14, 0, 3),
             900, "O1", "matched_order", 41),
            (2, "e2", None, "SRC", "ES DEC26", "Short", 1, 4999.5, _utc(2026, 10, 1, 14, 0, 4),
             900, "O1", "partial_fill", 41),
            (3, "e3", None, "SRC", "ES DEC26", "Long", 2, 4998.0, _utc(2026, 10, 1, 15),
             None, "TP", "matched_position", 41),
        ],
        "FROM live_orders": [(900, t_sub, "fp41", "Sell", "Market", 2, 7)],
        "FROM live_signal_decisions": [("fp41", t_sig, "Sell", 7), ("fp41", t_sig, "Buy", 8)],
        "FROM nt_order_events": [
            ("TP", None, 4998.0, _utc(2026, 10, 1, 14, 1), "Working", "SRC", "ES DEC26"),
            ("TP", None, 4900.0, _utc(2026, 10, 1, 14, 30), "Working", "OTHER", "ES DEC26"),
        ],
    })
    trades = audit.load_execution_drift_trades(db, date(2026, 10, 1), [7], {7}, [])
    assert len(trades) == 1
    trade = trades[0]
    assert trade["side"] == "short" and trade["quantity"] == 2
    assert trade["instrument_root"] == "ES"
    assert trade["is_bench"] is True
    assert trade["entry_chain"]["status"] == "resolved"
    assert trade["entry_chain"]["action"] == "Sell"
    assert len(trade["master_entry_fills"]) == 2 and len(trade["master_exit_fills"]) == 1
    # Another strategy's receipt with the same fingerprint (action Buy) is not borrowed.
    assert {k: trade["intended_exit"][k] for k in ("status", "price", "kind", "reason", "order_id", "account")} \
        == {"status": "resolved", "price": 4998.0, "kind": "target", "reason": None,
            "order_id": "TP", "account": "SRC"}
    # Master fills never include follower rows.
    assert all("'mirror'" in s for s in db.statements if "FROM nt_executions" in s)
    # Bracket events are read scoped by account, never by the bare order id alone.
    assert all("account IN" in s for s in db.statements if "FROM nt_order_events" in s)


def test_loader_never_borrows_another_strategys_entry_order(audit):
    from datetime import date

    db = _FakeDB({
        "FROM live_positions": [(41, 7, 1, _utc(2026, 10, 1, 14, 0, 3), None, None, "ES DEC26",
                                 None, None, "SRC")],
        "FROM nt_executions": [
            (1, "e1", None, "SRC", "ES DEC26", "Long", 1, 5000.0, _utc(2026, 10, 1, 14, 0, 3),
             900, "O1", "matched_order", 41),
        ],
        "FROM live_orders": [(900, datetime(2026, 10, 1, 14, 0, 2), "fp", "Buy", "Market", 1, 8)],
        "FROM live_signal_decisions": [("fp", _utc(2026, 10, 1, 13, 59), "Buy", 8)],
    })
    trade = audit.load_execution_drift_trades(db, date(2026, 10, 1), [7], set(), [])[0]
    assert trade["entry_chain"]["status"] == "unresolved"
    assert "another strategy" in trade["entry_chain"]["reason"]


class _ClosingSession:
    def close(self):
        pass


def _section_kwargs():
    return dict(
        target_date=datetime(2026, 10, 1).date(), strats=[], bench_strategy_ids=set(),
        copy_trade_all_records=[], run_backtests=False, bt_entry_map={},
        reference_entries_by_sid={}, source_degradation_by_strategy={},
    )


@pytest.mark.parametrize("failing", ["render", "build", "sidecar"])
def test_execution_drift_section_failure_never_escapes(audit, monkeypatch, capsys, failing):
    """Sol review MEDIUM (PR #2172): render/serialize/sidecar failures stay inside
    the section guard so main() still reaches AUDIT_VERDICT."""
    monkeypatch.setattr(audit, "SyncSessionLocal", _ClosingSession)

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"{failing} exploded")

    if failing == "render":
        monkeypatch.setattr(audit.fill_drift, "render_execution_drift_lines", boom)
    elif failing == "build":
        monkeypatch.setattr(audit.fill_drift, "build_execution_drift_report", boom)
    else:
        monkeypatch.setattr(audit, "write_execution_drift_jsonl", boom)

    result = audit.run_execution_drift_section(**_section_kwargs())  # must not raise
    out = capsys.readouterr()
    if failing == "sidecar":
        # The report itself rendered; only the observational sidecar failed, loudly.
        assert result is not None
        assert 'AUDIT_EXECUTION_DRIFT_SUMMARY={"coverage"' in out.out
        assert "JSONL write FAILED" in out.out
        assert "sidecar exploded" in out.err
    else:
        assert result is None
        assert "execution drift section unavailable" in out.out
        assert f"{failing} exploded" in out.out
        assert "EXECUTION DRIFT COVERAGE: unavailable" in out.out
        assert 'AUDIT_EXECUTION_DRIFT_SUMMARY={"status": "unavailable"}' in out.out
        # Nothing half-rendered and no "available" summary leaked.
        assert '"status":"available"' not in out.out
        assert "EXECUTION DRIFT & COVERAGE (#1901)" not in out.out


def test_execution_drift_section_happy_path_prints_summary(audit, monkeypatch, capsys):
    monkeypatch.setattr(audit, "SyncSessionLocal", _ClosingSession)
    report = audit.run_execution_drift_section(**_section_kwargs(), write_jsonl=False)
    out = capsys.readouterr().out
    assert report is not None
    assert "EXECUTION DRIFT & COVERAGE (#1901)" in out
    assert '"status":"available"' in out
