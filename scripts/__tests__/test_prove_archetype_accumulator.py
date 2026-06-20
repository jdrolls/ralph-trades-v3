#!/usr/bin/env python3
"""Tests for scripts/prove_archetype_accumulator.py — the #723 proof gate.

Pure-function tests against synthetic shadow-row fixtures (no DB). The harness
imports the REAL pool_archetype_evidence + thresholds from archetype_verify, so
these tests exercise the actual producer code as the oracle.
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


prove_mod = _load("prove_archetype_accumulator", os.path.join(SCRIPTS, "prove_archetype_accumulator.py"))
POOL_FN = prove_mod.POOL_FN
TH = prove_mod.THRESHOLDS


def make_group(seat_specs, run_at, key, regimes=1):
    """Build a faithful (archetype_key, run_at) group from per-seat (matched,t0,t1).

    Runs the REAL pool fn to get canonical pooled_* so the fixture is by
    construction consistent; callers can then tamper a copy to force a violation.
    """
    contributors = []
    injected = False
    for (m, t0, t1) in seat_specs:
        r = {"matched": m, "t0": t0, "t1": t1, "t2": 0, "regimes": 0}
        if m > 0 and not injected:
            r["regimes"] = regimes
            injected = True
        contributors.append(r)
    pooled = POOL_FN(contributors)
    rows = []
    for sid, (m, t0, t1) in enumerate(seat_specs, start=1):
        rows.append(
            {
                "run_at": run_at,
                "archetype_key": key,
                "live_strategy_id": sid * 100 + (1 if "B" in str(run_at) else 0),
                "pooled_matched": pooled["pooled_matched"],
                "pooled_t0": pooled["pooled_t0"],
                "pooled_t1": pooled["pooled_t1"],
                "pooled_regimes": regimes,
                "distinct_seats": pooled["distinct_seats"],
                "pooled_t1_rate": pooled["pooled_t1_rate"],
                "archetype_status": pooled["status"],
                "seat_matched": m,
                "seat_t0": t0,
                "seat_t1": t1,
                "seat_t1_rate": (t1 / m) if m else 0.0,
                "inherited_status": "not_inherited",
            }
        )
    return rows


# A verified group: 3 seats, each matched>=10 t0==0 high t1 -> pooled matched>=20,
# distinct>=3, t1_rate>=0.90, every t0==0  -> archetype_verified.
VERIFIED_SPECS = [(10, 0, 10), (10, 0, 10), (10, 0, 9)]


def test_faithful_verified_group_no_discrepancy():
    rows = make_group(VERIFIED_SPECS, "2026-06-08", "CL|standard|stop_breakout|tight")
    assert rows[0]["archetype_status"] == "archetype_verified"
    _rec, disc = prove_mod.check_group(rows, pool_fn=POOL_FN)
    assert disc == [], f"expected faithful group to reproduce cleanly, got {disc}"


def test_aggregate_mismatch_flagged():
    rows = make_group(VERIFIED_SPECS, "2026-06-08", "CL|standard|stop_breakout|tight")
    for r in rows:
        r["pooled_matched"] = r["pooled_matched"] + 5  # tamper stored aggregate
    _rec, disc = prove_mod.check_group(rows, pool_fn=POOL_FN)
    assert any("pooled_matched" in d for d in disc), disc


def test_status_rule_mismatch_flagged():
    rows = make_group(VERIFIED_SPECS, "2026-06-08", "CL|standard|stop_breakout|tight")
    for r in rows:
        r["archetype_status"] = "archetype_unverified"  # stored says unverified, real code says verified
    _rec, disc = prove_mod.check_group(rows, pool_fn=POOL_FN)
    assert any("archetype_status" in d for d in disc), disc


def test_t0_leak_in_verified_group_flagged():
    # stored claims verified, but a contributor carries seat_t0>0 -> never-waive-t0 violation.
    rows = make_group(VERIFIED_SPECS, "2026-06-08", "CL|standard|stop_breakout|tight")
    rows[0]["seat_t0"] = 2
    rows[0]["archetype_status"] = "archetype_verified"  # keep stored status verified to isolate the leak check
    for r in rows:
        r["archetype_status"] = "archetype_verified"
    _rec, disc = prove_mod.check_group(rows, pool_fn=POOL_FN)
    assert any("t0_leak" in d for d in disc), disc


def test_fp_t0_driven_vs_coverage_driven():
    key = "CL|standard|stop_breakout|tight"
    # Snapshot A: verified (seats clean). Snapshot B: SAME seats, one develops t0>0.
    a = make_group(VERIFIED_SPECS, "2026-06-08A", key)
    # Force seat ids to be stable across snapshots so the trajectory links.
    for i, r in enumerate(a):
        r["live_strategy_id"] = 1000 + i
    b = []
    for i, r in enumerate(a):
        nb = dict(r)
        nb["run_at"] = "2026-06-09B"
        nb["live_strategy_id"] = 1000 + i
        nb["archetype_status"] = "archetype_unverified"
        nb["seat_t0"] = 3 if i == 0 else 0  # seat 1000 went fatal later
        b.append(nb)
    fp = prove_mod.analyze_fp_history(a + b)
    assert len(fp["pooled_fp_events"]) == 1, fp
    assert fp["pooled_fp_events"][0]["live_strategy_id"] == 1000

    # Coverage-driven: same verified A, but B just loses matched coverage (t0 stays 0).
    b2 = []
    for i, r in enumerate(a):
        nb = dict(r)
        nb["run_at"] = "2026-06-09B"
        nb["live_strategy_id"] = 1000 + i
        nb["archetype_status"] = "archetype_unverified"
        nb["seat_matched"] = 0
        nb["seat_t0"] = 0
        b2.append(nb)
    fp2 = prove_mod.analyze_fp_history(a + b2)
    assert len(fp2["pooled_fp_events"]) == 0, "coverage-driven un-verification must NOT be a FP"


def test_zero_inheritance_events_blocks_flip():
    # The real-world current state: groups exist, none ever inherit.
    rows = make_group(VERIFIED_SPECS, "2026-06-08", "CL|standard|stop_breakout|tight")
    verdict = prove_mod.prove(rows, pool_fn=POOL_FN)
    assert verdict["fidelity_pass"] is True
    assert verdict["inherit_event_count"] == 0
    assert verdict["flip_authorized"] is False
    assert any("inheritance event" in r for r in verdict["flip_blocked_reasons"])


def test_inheritance_authorized_when_clean_and_sufficient():
    # Synthesize >= min_inherit_events inheritance events, all clean (no later t0).
    key = "CL|standard|stop_breakout|tight"
    rows = []
    for n in range(25):
        # Distinct run_at per group so each is its own (key, run_at) bucket;
        # a shared run_at would merge all contributors into one group and (correctly)
        # fail reproduction against the per-group stored pooled values.
        g = make_group(VERIFIED_SPECS, f"snap-{n:03d}", key)
        # mark one seat per group as an inheritance event, unique stable id
        g[0]["live_strategy_id"] = 5000 + n
        g[0]["inherited_status"] = "inherit_execution_verified"
        rows.extend(g)
    verdict = prove_mod.prove(rows, pool_fn=POOL_FN, min_inherit_events=20)
    assert verdict["inherit_event_count"] == 25, verdict["inherit_event_count"]
    assert verdict["inherit_fp_rate"] == 0.0
    # latest_run_verified_keys>0 because the group is verified; fidelity passes; events sufficient.
    assert verdict["flip_authorized"] is True, verdict["flip_blocked_reasons"]


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([os.path.abspath(__file__), "-v", "-p", "no:cacheprovider"]))
