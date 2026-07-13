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


def make_group(specs, run_at, key, sid_base=1, edge="edge_validated", exec_status="verifying", regimes=2):
    """Build a faithful (key, run_at) group from per-seat (matched,t0,t1).

    Pooled values come from the gate's own recompute (so a faithful group is
    consistent by construction) and inherited_status comes from the REAL
    decide_inheritance (so the re-derivation check passes by construction).
    Callers tamper a copy to force violations.
    """
    # Include seat_execution_status so recompute_pooled can count verified_seats (the
    # #795 axis input), and judge the group by the rule in force at its run_at (#871).
    seat_rows = [
        {"seat_matched": m, "seat_t0": t0, "seat_t1": t1, "seat_execution_status": exec_status}
        for (m, t0, t1) in specs
    ]
    rec = M.recompute_pooled(seat_rows, regimes, M._rule_for_run_at(run_at))
    status = rec["status"]
    gold = M.instrument_root(key.split("|")[0]) in M.GOLD_GATED_ROOTS
    rows = []
    for i, (m, t0, t1) in enumerate(specs):
        seat = {
            "t0": t0,
            "matched": m,
            "t1": t1,
            "edge_status": edge,
            "execution_status": exec_status,
            "regimes": regimes,
        }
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


def test_pre_989_verified_inherit_not_flagged():
    # A pre-#989 row can legitimately store inherit_execution_verified. Keep
    # three execution-verified contributors so the epoch-B pooled rule remains
    # satisfied after making one seat an inheritance candidate.
    rows = make_group([(10, 0, 10)] * 4, "2026-07-01", KEY, regimes=2,
                      exec_status="execution_verified")
    candidate = rows[0]
    candidate["seat_execution_status"] = "verifying"
    candidate["inherited_status"] = M.decide_inheritance(
        {
            "t0": candidate["seat_t0"],
            "matched": candidate["seat_matched"],
            "t1": candidate["seat_t1"],
            "edge_status": candidate["seat_edge_status"],
            "execution_status": candidate["seat_execution_status"],
            "regimes": 2,
        },
        candidate["archetype_status"],
        False,
    )[0]
    assert candidate["inherited_status"] == "inherit_execution_verified"
    assert M.check_group(KEY, "2026-07-01", rows) == []


def test_regime_floor_boundary_pending_vs_verified_not_violation():
    rows = make_group(VERIFIED, "2026-06-08", KEY, regimes=2)
    candidate = rows[0]
    candidate["inherited_status"] = M.decide_inheritance(
        {
            "t0": candidate["seat_t0"],
            "matched": candidate["seat_matched"],
            "t1": candidate["seat_t1"],
            "edge_status": candidate["seat_edge_status"],
            "execution_status": candidate["seat_execution_status"],
            "regimes": 0,
        },
        candidate["archetype_status"],
        False,
    )[0]
    assert candidate["inherited_status"] == "inherit_pending"
    assert M.check_group(KEY, "2026-06-08", rows) == []

    verdict = M.prove(rows)
    assert verdict["inherited_regime_floor_audited"] is False
    assert verdict["inherited_regime_floor_boundary_hits"] == 1


def test_regime_floor_boundary_reverse_mismatch_still_flagged():
    rows = make_group([(4, 0, 4), (13, 0, 13), (13, 0, 13)],
                      "2026-06-08", KEY, regimes=2)
    assert rows[0]["inherited_status"] == "inherit_pending"
    rows[0]["inherited_status"] = "inherit_execution_verified"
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
    assert M.empty_verdict(allow_empty=False)["inherited_regime_floor_audited"] is False
    assert M.empty_verdict(allow_empty=False)["inherited_regime_floor_boundary_hits"] == 0


# --- Criteria-epoch fidelity (issue #871) ----------------------------------
# Epoch run_at anchors — comfortably inside each producer-rule window (~20:xx UTC,
# clear of the 22:58Z/#795 and 02:55Z/#835 merge boundaries), matching real runs.
RUN_A = "2026-06-08 01:09:53.290151"  # epoch A: t1_rate gate, regime floor 1
RUN_B = "2026-06-26 20:27:43.294512"  # epoch B: verified_seats gate, regime floor 1
RUN_C = "2026-07-03 20:00:00.000000"  # epoch C: verified_seats gate, regime floor 2 (current)


def test_epoch_map_boundaries():
    # Boundary is inclusive on the newer epoch (>=). One second either side flips it.
    assert M._rule_for_run_at("2026-06-25 22:58:40").epoch.startswith("A")
    assert M._rule_for_run_at("2026-06-25 22:58:41").epoch.startswith("B")
    assert M._rule_for_run_at("2026-07-02 02:55:44").epoch.startswith("B")
    assert M._rule_for_run_at("2026-07-02 02:55:45").epoch.startswith("C")
    # Unparseable sentinel -> legacy pre-#795 epoch (used only by synthetic fixtures).
    assert M._rule_for_run_at("snap-000").epoch.startswith("A")


def test_run_at_tz_normalization():
    # tz-AWARE run_at must normalize to naive-UTC before comparison (tz-naive column).
    from datetime import datetime, timezone, timedelta

    aware_utc = datetime(2026, 6, 25, 23, 30, tzinfo=timezone.utc)  # after #795 -> epoch B
    assert M._rule_for_run_at(aware_utc).epoch.startswith("B")
    # 2026-06-25 19:30 in UTC-6 == 2026-06-26 01:30 UTC -> still epoch B (post-#795).
    aware_mt = datetime(2026, 6, 25, 19, 30, tzinfo=timezone(timedelta(hours=-6)))
    assert M._rule_for_run_at(aware_mt).epoch.startswith("B")
    # naive datetime treated as UTC.
    assert M._rule_for_run_at(datetime(2026, 6, 8, 1, 9)).epoch.startswith("A")


def test_offset_bearing_iso_string_epochs():
    # Regression (Cato #873): a POSITIVE-offset ISO string must NOT have its offset
    # truncated. 2026-06-25T23:30+06:00 == 17:30 UTC -> epoch A (before #795 22:58Z);
    # the same wall-clock at -06:00 == 2026-06-26 05:30 UTC -> epoch B.
    assert M._rule_for_run_at("2026-06-25T23:30:00+06:00").epoch.startswith("A")
    assert M._rule_for_run_at("2026-06-25T23:30:00-06:00").epoch.startswith("B")
    # Zulu suffix normalizes to UTC.
    assert M._rule_for_run_at("2026-06-25T23:30:00Z").epoch.startswith("B")
    # Naive/no-offset and date-only forms still parse (strptime fallback).
    assert M._parse_run_at("2026-06-08 01:09:53.290151") is not None
    assert M._parse_run_at("2026-06-08") is not None
    assert M._parse_run_at("not-a-timestamp") is None


def test_epoch_b_verified_seats_rule_no_violation():
    # ES-shape: 3 execution_verified seats, low t1_rate (0.5), regime floor 1.
    # Verifies under epoch B (verified_seats>=3) but would FAIL epoch A (t1_rate<0.90).
    low_t1 = [(10, 0, 5), (10, 0, 5), (10, 0, 5)]  # pooled 30, t1_rate 0.5
    rows_b = make_group(low_t1, RUN_B, KEY, exec_status="execution_verified", regimes=1)
    assert rows_b[0]["archetype_status"] == "archetype_verified", "epoch B should verify on verified_seats"
    assert M.check_group(KEY, RUN_B, rows_b) == []  # reproduced by its own epoch rule

    # SAME shape at epoch A would NOT verify (t1_rate axis) — proves the axes differ.
    rows_a = make_group(low_t1, RUN_A, KEY, exec_status="execution_verified", regimes=1)
    assert rows_a[0]["archetype_status"] == "archetype_unverified"


def test_epoch_regime_floor_bump_c_stricter():
    # verified_seats satisfied, regime count == 1. Epoch B floor(1) verifies;
    # epoch C floor(2) does NOT — proves the #835 regime bump is epoch-versioned.
    seats = [(10, 0, 10), (10, 0, 10), (10, 0, 10)]
    rows_b = make_group(seats, RUN_B, KEY, exec_status="execution_verified", regimes=1)
    assert rows_b[0]["archetype_status"] == "archetype_verified"
    rows_c = make_group(seats, RUN_C, KEY, exec_status="execution_verified", regimes=1)
    assert rows_c[0]["archetype_status"] == "archetype_unverified", "epoch C regime floor is 2"
    # regime count 2 at epoch C verifies again.
    rows_c2 = make_group(seats, RUN_C, KEY, exec_status="execution_verified", regimes=2)
    assert rows_c2[0]["archetype_status"] == "archetype_verified"
    assert M.check_group(KEY, RUN_C, rows_c2) == []


def test_epoch_aware_is_load_bearing_regression():
    # The exact #871 bug: a snapshot written under an OLDER rule must NOT be flagged
    # just because the CURRENT rule would judge it differently. We build a faithful
    # epoch-A group (verified via t1_rate, regime=1) and a faithful epoch-B group
    # (verified via verified_seats, regime=1); both must pass check_group. If the
    # gate reverted to a single current-rule recompute, BOTH would flag (regime<2).
    cl_a = make_group([(11, 0, 11), (11, 0, 11), (11, 0, 11)], RUN_A, KEY, regimes=1)  # t1_rate 1.0
    assert cl_a[0]["archetype_status"] == "archetype_verified"
    assert M.check_group(KEY, RUN_A, cl_a) == []

    es_b = make_group(
        [(200, 0, 150)] * 3 + [(5, 0, 3)] * 8, RUN_B, KEY,
        exec_status="execution_verified", regimes=1,
    )  # verified_seats=11, t1_rate<0.90
    assert es_b[0]["archetype_status"] == "archetype_verified"
    assert M.check_group(KEY, RUN_B, es_b) == []

    # A REAL corruption is still caught within an epoch: tamper the epoch-B stored
    # status and confirm the epoch-aware recompute flags it (effect, not artifact).
    tampered = make_group([(200, 0, 150)] * 3, RUN_B, KEY, exec_status="execution_verified", regimes=1)
    for r in tampered:
        r["archetype_status"] = "archetype_unverified"
    v = M.check_group(KEY, RUN_B, tampered)
    assert any("archetype_status" in d["detail"] for d in v), v


def test_prove_reports_epoch_breakdown():
    rows = make_group([(10, 0, 10)] * 3, RUN_A, KEY, sid_base=8000)
    rows += make_group([(10, 0, 10)] * 3, RUN_B, KEY, sid_base=8100, exec_status="execution_verified", regimes=1)
    verdict = M.prove(rows)
    assert verdict["status_epoch_aware"] is True
    epochs = verdict["status_rule_epochs"]
    assert sum(epochs.values()) == verdict["groups_checked"]
    assert any(k.startswith("A") for k in epochs) and any(k.startswith("B") for k in epochs)


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([os.path.abspath(__file__), "-v", "-p", "no:cacheprovider"]))
