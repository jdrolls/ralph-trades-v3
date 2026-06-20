#!/usr/bin/env python3
"""Tests for scripts/prove_archetype_accumulator.py — the #723 proof gate.

Pure-function tests against synthetic shadow-row fixtures (no DB). The harness
imports the REAL pooling thresholds + decide_inheritance from archetype_verify,
so these tests exercise the actual producer rule as the oracle.
"""

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO = os.path.dirname(SCRIPTS)
if os.path.join(REPO, "engine") not in sys.path:
    sys.path.insert(0, os.path.join(REPO, "engine"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load("prove_archetype_accumulator", os.path.join(SCRIPTS, "prove_archetype_accumulator.py"))


def make_group(specs, run_at, key, sid_base=1, edge="edge_validated", exec_status="verifying", regimes=1):
    """Build a faithful (key, run_at) group from per-seat (matched,t0,t1).

    Pooled values come from the gate's own recompute (so a faithful group is
    consistent by construction) and inherited_status comes from the REAL
    decide_inheritance (so the re-derivation check passes by construction).
    Callers tamper a copy to force violations.
    """
    seat_rows = [{"seat_matched": m, "seat_t0": t0, "seat_t1": t1} for (m, t0, t1) in specs]
    rec = M.recompute_pooled(seat_rows, regimes)
    status = rec["status"]
    gold = M.instrument_root(key.split("|")[0]) in M.GOLD_GATED_ROOTS
    rows = []
    for i, (m, t0, t1) in enumerate(specs):
        seat = {"t0": t0, "matched": m, "t1": t1, "edge_status": edge, "execution_status": exec_status}
        inh = M.decide_inheritance(seat, status, gold)[0]
        rows.append(
            {
                "run_at": run_at,
                "archetype_key": key,
                "live_strategy_id": sid_base + i,
                "pooled_matched": rec["pooled_matched"],
                "pooled_t0": rec["pooled_t0"],
                "pooled_t1": rec["pooled_t1"],
                "pooled_t2": 0,
                "pooled_regimes": regimes,
                "distinct_seats": rec["distinct_seats"],
                "pooled_t1_rate": rec["pooled_t1_rate"],
                "archetype_status": status,
                "seat_matched": m,
                "seat_t0": t0,
                "seat_t1": t1,
                "seat_t1_rate": (t1 / m) if m else 0.0,
                "seat_execution_status": exec_status,
                "seat_edge_status": edge,
                "inherited_status": inh,
            }
        )
    return rows


KEY = "CL|standard|stop_breakout|tight"
VERIFIED = [(10, 0, 10), (10, 0, 10), (10, 0, 9)]  # pooled 30, distinct 3, t1_rate>=0.9 -> verified


def test_faithful_verified_group_no_violation():
    rows = make_group(VERIFIED, "2026-06-08", KEY)
    assert rows[0]["archetype_status"] == "archetype_verified"
    assert M.check_group(KEY, "2026-06-08", rows) == []


def test_aggregate_mismatch_flagged():
    rows = make_group(VERIFIED, "2026-06-08", KEY)
    for r in rows:
        r["pooled_matched"] += 5
    v = M.check_group(KEY, "2026-06-08", rows)
    assert any("pooled_matched" in d["detail"] for d in v), v


def test_status_rule_mismatch_flagged():
    rows = make_group(VERIFIED, "2026-06-08", KEY)
    for r in rows:
        r["archetype_status"] = "archetype_unverified"
    v = M.check_group(KEY, "2026-06-08", rows)
    assert any("archetype_status" in d["detail"] for d in v), v


def test_t0_leak_in_verified_group_flagged():
    rows = make_group(VERIFIED, "2026-06-08", KEY)
    rows[0]["seat_t0"] = 2  # contributor went fatal but stored still says verified
    for r in rows:
        r["archetype_status"] = "archetype_verified"
        r["pooled_t0"] = 0  # keep stored aggregate to isolate the leak branch from agg mismatch
    v = M.check_group(KEY, "2026-06-08", rows)
    assert any("t0_leak" in d["detail"] for d in v), v


def test_intra_group_inconsistency_flagged():
    rows = make_group(VERIFIED, "2026-06-08", KEY)
    rows[1]["pooled_matched"] = 999  # one row disagrees with the rest of its group
    v = M.check_group(KEY, "2026-06-08", rows)
    assert any("intra-group" in d["detail"] for d in v), v


def test_inherited_status_rederivation_mismatch_flagged():
    # stored claims an inherit but the seat preconditions do NOT hold (unverified archetype).
    rows = make_group([(1, 0, 1)], "2026-06-08", KEY, exec_status="verifying")
    assert rows[0]["archetype_status"] == "archetype_unverified"  # 1 seat -> not verified
    rows[0]["inherited_status"] = "inherit_execution_verified"  # tamper: should be not_inherited
    v = M.check_group(KEY, "2026-06-08", rows)
    assert any("re-derivation mismatch" in d["detail"] for d in v), v


def test_null_required_field_flagged():
    rows = make_group(VERIFIED, "2026-06-08", KEY)
    rows[0]["seat_t0"] = None  # NULL on a proof-critical field
    v = M.check_group(KEY, "2026-06-08", rows)
    assert any("seat_t0 is NULL" in d["detail"] for d in v), v


def test_fp_t0_driven_vs_coverage_driven():
    a = make_group(VERIFIED, "snap-000", KEY, sid_base=1000)
    # t0-driven: same seat goes fatal in a strictly-later snapshot.
    b_fatal = make_group([(10, 0, 10), (10, 0, 10), (10, 0, 9)], "snap-001", KEY, sid_base=1000)
    b_fatal[0]["seat_t0"] = 3
    b_fatal[0]["archetype_status"] = "archetype_unverified"
    fp = M.analyze_fp_history(a + b_fatal)
    assert len(fp["pooled_fp_events"]) == 1 and fp["pooled_fp_events"][0]["live_strategy_id"] == 1000, fp

    # coverage-driven: same seats just lose matched coverage, t0 stays 0 -> NOT an FP.
    b_cov = make_group([(0, 0, 0), (0, 0, 0), (0, 0, 0)], "snap-001", KEY, sid_base=1000)
    fp2 = M.analyze_fp_history(a + b_cov)
    assert len(fp2["pooled_fp_events"]) == 0, "coverage-driven un-verification must NOT be a FP"


def test_zero_inheritance_events_blocks_flip():
    # verified group, but seats don't inherit (already execution_verified) -> 0 events.
    rows = make_group(VERIFIED, "2026-06-08", KEY, exec_status="execution_verified")
    assert all(r["inherited_status"] == "not_inherited" for r in rows)
    verdict = M.prove(rows)
    assert verdict["fidelity_pass"] is True
    assert verdict["inherit_event_count"] == 0
    assert verdict["flip_authorized"] is False
    assert any("inheritance event" in r for r in verdict["flip_blocked_reasons"])


def test_censored_inheritance_blocks_flip():
    # inherit events with NO strictly-later observation -> survival unproven -> censored -> block.
    rows = make_group(VERIFIED, "snap-000", KEY, sid_base=2000, exec_status="verifying")
    assert all(r["inherited_status"] == "inherit_execution_verified" for r in rows)
    verdict = M.prove(rows, min_inherit_events=1)  # event-count satisfied; censoring must still block
    assert verdict["inherit_event_count"] == 3
    assert len(verdict["inherit_censored_events"]) == 3
    assert verdict["flip_authorized"] is False
    assert any("CENSORED" in r for r in verdict["flip_blocked_reasons"])


def test_fatal_after_inheritance_is_fp():
    a = make_group(VERIFIED, "snap-000", KEY, sid_base=3000, exec_status="verifying")
    b = make_group([(10, 0, 10), (10, 0, 10), (10, 0, 9)], "snap-001", KEY, sid_base=3000, exec_status="execution_verified")
    b[0]["seat_t0"] = 4
    b[0]["archetype_status"] = "archetype_unverified"
    verdict = M.prove(a + b, min_inherit_events=1)
    assert len(verdict["inherit_fatal_events"]) == 1, verdict["inherit_fatal_events"]
    assert verdict["inherit_fp_rate"] and verdict["inherit_fp_rate"] > 0
    assert verdict["fidelity_pass"] is False  # an inheritance FP is a fidelity failure
    assert verdict["flip_authorized"] is False


def test_inheritance_authorized_when_proven_and_sufficient():
    rows = []
    # snap-000: 25 seats inherit (events needing survival).
    rows += make_group([(10, 0, 10)] * 25, "snap-000", KEY, sid_base=5000, exec_status="verifying")
    # snap-001: SAME 25 seats survive (t0==0) but no longer inherit (already verified) -> no new censored,
    # and the latest run still verifies the key.
    rows += make_group([(10, 0, 10)] * 25, "snap-001", KEY, sid_base=5000, exec_status="execution_verified")
    verdict = M.prove(rows, min_inherit_events=20)
    assert verdict["inherit_event_count"] == 25, verdict["inherit_event_count"]
    assert verdict["inherit_survived_events"] == 25
    assert len(verdict["inherit_censored_events"]) == 0
    assert verdict["inherit_fp_rate"] == 0.0
    assert verdict["latest_run_verified_keys"] >= 1
    assert verdict["fidelity_pass"] is True
    assert verdict["flip_authorized"] is True, verdict["flip_blocked_reasons"]


def test_proven_fatal_at_slo_boundary_blocks_flip():
    # Forge 2nd-pass HIGH: a PROVEN inheritance fatal at exactly the SLO rate (1/50=0.02)
    # must still block (zero-tolerance), where strict `> fp_slo` would have authorized.
    rows = []
    # snap-000: 50 seats inherit (events).
    rows += make_group([(10, 0, 10)] * 50, "snap-000", KEY, sid_base=6000, exec_status="verifying")
    # snap-001: SAME seats, no longer inheriting; seat 6000 goes fatal (t0>0), the other 49 survive.
    rows += make_group([(10, 5, 10)] + [(10, 0, 10)] * 49, "snap-001", KEY, sid_base=6000, exec_status="execution_verified")
    # snap-002 (latest): a separate clean verified group so latest_run_verified_keys>0, no new events.
    rows += make_group([(10, 0, 10)] * 3, "snap-002", KEY, sid_base=7000, exec_status="execution_verified")
    verdict = M.prove(rows, min_inherit_events=20)
    assert verdict["inherit_event_count"] == 50
    assert len(verdict["inherit_fatal_events"]) == 1
    assert len(verdict["inherit_censored_events"]) == 0
    assert verdict["inherit_survived_events"] == 49
    assert verdict["latest_run_verified_keys"] >= 1
    assert abs(verdict["inherit_fp_rate"] - 0.02) < 1e-9  # exactly the SLO
    assert verdict["fidelity_pass"] is False  # zero-tolerance: a proven fatal fails the gate
    assert verdict["flip_authorized"] is False
    assert any("zero-tolerance" in r for r in verdict["flip_blocked_reasons"])


def test_empty_history_fails_by_default():
    assert M.empty_verdict(allow_empty=False)["fidelity_pass"] is False
    assert M.empty_verdict(allow_empty=True)["fidelity_pass"] is True
    assert M.empty_verdict(allow_empty=False)["flip_authorized"] is False


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([os.path.abspath(__file__), "-v", "-p", "no:cacheprovider"]))
