"""Offline coverage for the #1248 flip-only exclusion counterfactual. No DB, no network."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
sys.dont_write_bytecode = True


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sbe = _load("score_bracket_flip_exclusion", "score_bracket_flip_exclusion.py")
cal = sys.modules["calibrate_fidelity_gate"]

BRACKET_FLIP = sbe.BRACKET_FLIP
FRAME_OFFSET = cal.FRAME_OFFSET
MIS_PAIRED = cal.MIS_PAIRED
GENUINE_SLIPPAGE = cal.GENUINE_SLIPPAGE


def scored_row(seat: int, label: str, d_e: float, d_x: float) -> dict:
    return {
        "seat_id": seat,
        "label": label,
        "gate": {"d_e_gate": d_e, "d_x_gate": d_x, "present": True},
        "deltas": {"d_e": d_e, "d_x": d_x, "d_e_adj": d_e, "d_x_adj": d_x},
    }


def flip_row(seat: int, bt_leg: str, live_leg: str) -> dict:
    return {
        "seat_id": seat,
        "label": BRACKET_FLIP,
        "gate": {"d_e_gate": 0.0, "d_x_gate": 63.0, "present": True},
        "deltas": {"d_e": 0.0, "d_x": 63.0, "d_e_adj": 0.0, "d_x_adj": 63.0},
        "classification": {"label": BRACKET_FLIP, "bt_leg": bt_leg, "live_leg": live_leg},
    }


def corpus_row(seat: int, bt_e: float, bt_x: float, lv_e: float, lv_x: float, bt_dir: int = 1,
               basis: float = 0.0, tick: float = 0.25, sl: float = 4.0, tp: float = 6.0,
               band: float = 8.0, tol: float = 2.0) -> dict:
    return {
        "seat_id": seat,
        "bt_dir": bt_dir,
        "label": "PLACEHOLDER",
        "classification": {"label": "PLACEHOLDER"},
        "inputs": {"bt_e": bt_e, "bt_x": bt_x, "lv_e": lv_e, "lv_x": lv_x, "basis": basis,
                   "tick_size": tick, "sl_ticks": sl, "tp_ticks": tp, "band_ticks": band,
                   "leg_tolerance_ticks": tol},
        "gate": {"d_e_gate": (lv_e - bt_e) / tick, "d_x_gate": (lv_x - bt_x) / tick, "present": True},
        "deltas": {"d_e": (lv_e - bt_e) / tick, "d_x": (lv_x - bt_x) / tick,
                   "d_e_adj": (lv_e - bt_e) / tick, "d_x_adj": (lv_x - bt_x) / tick},
    }


# --------------------------------------------------------------------------------- flip direction

def test_flip_direction_stats_fleet_and_per_seat_skew():
    rows = [flip_row(1, "TP", "SL"), flip_row(1, "TP", "SL"), flip_row(1, "SL", "TP"),
            flip_row(2, "TP", "SL")]
    stats = sbe.flip_direction_stats(rows, min_flips=1)
    assert stats["fleet"]["bt_tp_live_sl"] == 3
    assert stats["fleet"]["bt_sl_live_tp"] == 1
    assert stats["fleet"]["skew"] == pytest.approx(0.75)
    assert stats["per_seat"]["1"]["flips"] == 3
    assert stats["per_seat"]["1"]["skew"] == pytest.approx(2 / 3)
    assert stats["per_seat"]["2"]["flips"] == 1
    assert stats["per_seat"]["2"]["skew"] == 1.0


def test_flip_direction_stats_min_flips_floor_excludes_thin_seats():
    rows = [flip_row(1, "TP", "SL")] * 3 + [flip_row(2, "TP", "SL")] * 12
    stats = sbe.flip_direction_stats(rows, min_flips=10)
    assert "1" not in stats["seats_clearing_min_flips_floor"]
    assert "2" in stats["seats_clearing_min_flips_floor"]


def test_flip_direction_stats_ignores_non_flip_labels():
    rows = [scored_row(1, GENUINE_SLIPPAGE, 1.0, 1.0)] * 5
    stats = sbe.flip_direction_stats(rows, min_flips=1)
    assert stats["fleet"]["flips"] == 0
    assert stats["fleet"]["skew"] is None
    assert stats["seats_clearing_min_flips_floor"] == {}


# --------------------------------------------------------------------------------- relabeling

def test_relabel_with_current_classifier_reproduces_bracket_flip():
    """Seat 588's own row-1 fixture from #1244/#1248: entry delta 0, a 32/31 bracket, and a
    move that resolves to opposite legs -- must classify as BRACKET_FLIP, not GENUINE_SLIPPAGE."""
    rows = [corpus_row(588, bt_e=7419.0961, bt_x=7427.0961, lv_e=7419.5, lv_x=7411.75,
                       bt_dir=1, basis=0.545, tick=0.25, sl=31, tp=32)]
    relabeled = sbe.relabel_with_current_classifier(rows)
    assert relabeled[0]["label"] == BRACKET_FLIP
    assert relabeled[0]["classification"]["bt_leg"] == "TP"
    assert relabeled[0]["classification"]["live_leg"] == "SL"


def test_relabel_preserves_gate_and_deltas_verbatim():
    rows = [corpus_row(1, bt_e=100.0, bt_x=101.5, lv_e=100.0, lv_x=101.5, sl=4.0, tp=6.0)]
    relabeled = sbe.relabel_with_current_classifier(rows)
    assert relabeled[0]["gate"] == rows[0]["gate"]
    assert relabeled[0]["deltas"] == rows[0]["deltas"]


# --------------------------------------------------------------------------------- build_report

#: 25 clean genuine-slippage pairs plus 2 fat outliers land the outliers inside the p95
#: window (n=27, p95 index ~24.7) while leaving `matched` at 25 -- safely above the #1178
#: 20-pair tail-guard floor -- once the 2 outliers are removed. Fewer genuine pairs would
#: trip the #1254 tail-deactivation trap instead of a real clear (see `score_seat`).
_CLEAN_PAIRS = 25


def test_build_report_flags_disagreement_between_counterfactuals():
    """Seat 1: the fat exit tail is 2 BRACKET_FLIP pairs -- flip-only removal clears it, and so
    does the combined removal (flips are a subset of what combined drops), so the two agree.
    Seat 2: the fat exit tail is 2 FRAME_OFFSET pairs, no flips at all -- flip-only removal
    touches nothing and it stays failed, while combined removal clears it. The counterfactuals
    must disagree on seat 2."""
    seat1 = ([scored_row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(_CLEAN_PAIRS)]
             + [scored_row(1, BRACKET_FLIP, 0.0, 63.0) for _ in range(2)])
    seat2 = ([scored_row(2, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(_CLEAN_PAIRS)]
             + [scored_row(2, FRAME_OFFSET, 0.0, 63.0) for _ in range(2)])
    rows = seat1 + seat2
    verdicts = {1: "exec_failed", 2: "exec_failed"}

    report = sbe.build_report(rows, verdicts, corpus_id="synthetic", min_cohort_seats=1)

    assert 1 in report["combined_counterfactual"]["false_positives"]["seats"]
    assert 1 in report["flip_only_counterfactual"]["false_positives"]["seats"]
    assert 1 in report["counterfactual_disagreement"]["cleared_by_both"]

    assert 2 in report["combined_counterfactual"]["false_positives"]["seats"]
    assert 2 not in report["flip_only_counterfactual"]["false_positives"]["seats"]
    assert 2 in report["counterfactual_disagreement"]["cleared_by_combined_only"]


def test_build_report_recommends_against_exclusion_when_fp_exceeds_slo():
    rows = ([scored_row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(_CLEAN_PAIRS)]
            + [scored_row(1, BRACKET_FLIP, 0.0, 63.0) for _ in range(2)])
    verdicts = {1: "exec_failed"}
    report = sbe.build_report(rows, verdicts, corpus_id="synthetic", min_cohort_seats=1)
    rec = report["recommendation"]
    assert rec["bracket_flip_exclusion_default"] is False
    assert "exceeds the" in rec["bracket_flip_exclusion_reason"]


def test_build_report_detects_the_reverse_disagreement_direction():
    """`cleared_by_flip_only_only` is a REACHABLE path, not a formality.

    Removing the FRAME_OFFSET pairs alongside the flips drops `matched` from 27 to 22 and
    re-weights the p95 upward onto the surviving fat genuine pairs, so the COMBINED removal
    leaves the seat failed while the narrower flip-only removal clears it. The real 43-seat
    corpus happens to show this set empty, so without a synthetic case nothing would prove
    the code can populate it at all.
    """
    rows = ([scored_row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(20)]
            + [scored_row(1, GENUINE_SLIPPAGE, 0.0, 40.0) for _ in range(2)]
            + [scored_row(1, FRAME_OFFSET, 0.0, 1.0) for _ in range(5)]
            + [scored_row(1, BRACKET_FLIP, 0.0, 300.0) for _ in range(2)])
    verdicts = {1: "exec_failed"}

    report = sbe.build_report(rows, verdicts, corpus_id="synthetic", min_cohort_seats=1)

    assert 1 in report["flip_only_counterfactual"]["false_positives"]["seats"]
    assert 1 not in report["combined_counterfactual"]["false_positives"]["seats"]
    assert report["counterfactual_disagreement"]["cleared_by_flip_only_only"] == [1]
    assert report["counterfactual_disagreement"]["cleared_by_combined_only"] == []


def test_build_report_asymmetry_threshold_stays_none_without_a_positive_example():
    """Every flip-heavy seat here is symmetric (skew 0.5) -- there is no one-sided example to
    calibrate a threshold against, so the recommendation must stay inert."""
    rows = ([scored_row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(20)]
            + [flip_row(1, "TP", "SL")] * 6 + [flip_row(1, "SL", "TP")] * 6)
    for r in rows:
        r["gate"] = r.get("gate") or {"d_e_gate": 0.0, "d_x_gate": 0.0, "present": True}
    verdicts = {1: "exec_failed"}
    report = sbe.build_report(rows, verdicts, corpus_id="synthetic", min_cohort_seats=1,
                              asymmetry_min_flips=10)
    rec = report["recommendation"]
    assert rec["bracket_flip_asymmetry_max"] is None
    assert "no positive" in rec["bracket_flip_asymmetry_reason"]


def test_zero_flip_corpus_must_not_vacuously_recommend_enabling_the_exclusion():
    """A corpus with NO flips scores a flip-only FP rate of 0.0 -- removing zero pairs cannot
    clear a seat -- which passes the SLO numerically while carrying zero evidence about the
    exclusion. Recommending ON from that is a vacuous truth, and exactly the "graduates seats
    without moving FP/FN" failure the epic's guardrail forbids. Absence of evidence must read
    as absence of evidence."""
    rows = [scored_row(1, GENUINE_SLIPPAGE, 50.0, 0.0) for _ in range(25)]
    verdicts = {1: "exec_failed"}

    report = sbe.build_report(rows, verdicts, corpus_id="synthetic", min_cohort_seats=1)

    assert report["flip_direction"]["fleet"]["flips"] == 0
    assert report["flip_direction"]["fleet"]["skew"] is None
    assert report["flip_direction"]["seats_clearing_min_flips_floor"] == {}
    # Removing zero pairs cannot clear anything, so flip-only finds no false positive...
    assert report["flip_only_counterfactual"]["false_positives"]["seats"] == []
    assert report["flip_only_counterfactual"]["false_positives"]["rate"] == 0.0
    # ...and that 0.0 must NOT be read as "within SLO, safe to enable".
    rec = report["recommendation"]
    assert rec["bracket_flip_exclusion_default"] is False
    assert "vacuous" in rec["bracket_flip_exclusion_reason"]
    assert rec["bracket_flip_asymmetry_max"] is None


def test_flip_evidence_gate_does_not_suppress_a_genuinely_supported_recommendation():
    """The zero-flip guard must not make the recommendation unreachable.

    Both seats FAIL on a genuine-slippage median breach and each also carries flips that are
    NOT load-bearing for that breach -- so removing the flips clears neither seat, the
    flip-only FP rate is a real 0/2, and the recommendation is supported by evidence rather
    than by the absence of it. Distinguishing this from the zero-flip case is the whole point
    of the `has_flip_evidence` guard.
    """
    rows = []
    for seat in (1, 2):
        rows += [scored_row(seat, GENUINE_SLIPPAGE, 50.0, 0.0) for _ in range(_CLEAN_PAIRS)]
        rows += [scored_row(seat, BRACKET_FLIP, 50.0, 0.0) for _ in range(2)]
    verdicts = {1: "exec_failed", 2: "exec_failed"}

    report = sbe.build_report(rows, verdicts, corpus_id="synthetic", min_cohort_seats=1)

    assert report["flip_direction"]["fleet"]["flips"] == 4
    fp = report["flip_only_counterfactual"]["false_positives"]
    assert fp["seats"] == [] and fp["denominator"] == 2 and fp["rate"] == 0.0
    rec = report["recommendation"]
    assert rec["bracket_flip_exclusion_default"] is True
    assert "is within the" in rec["bracket_flip_exclusion_reason"]


# --------------------------------------------------------------------------------- real corpus

_CORPUS_43 = _SCRIPTS / "__fixtures__" / "fidelity_corpus" / "corpus_2026-07-27_43seat.jsonl"
_VERDICTS_43 = _SCRIPTS / "__fixtures__" / "fidelity_calibration" / "gate_verdicts_2026-07-27_43seat.json"


def test_real_corpus_flip_only_fp_rate_is_lower_but_still_breaches_slo():
    """Pinned against the in-repo 43-seat corpus (#1256/#1257), relabeled with the current
    (post-#1285) classifier. If this drifts, the recorded evidence in
    docs/forward-testing/1248-bracket-flip-exclusion-counterfactual.md is stale — regenerate
    it deliberately with score_bracket_flip_exclusion.py, never silence this test."""
    raw_rows = [json.loads(l) for l in _CORPUS_43.read_text().splitlines() if l.strip()]
    rows = sbe.relabel_with_current_classifier(raw_rows)
    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}

    report = sbe.build_report(rows, verdicts, corpus_id="corpus43_2026-07-27")

    combined_fp = report["combined_counterfactual"]["false_positives"]
    flip_fp = report["flip_only_counterfactual"]["false_positives"]
    assert combined_fp["seats"] == [287, 311, 391, 401, 456, 588]
    assert combined_fp["rate"] == pytest.approx(0.3157894736842105)
    assert flip_fp["seats"] == [311, 401, 588]
    assert flip_fp["rate"] == pytest.approx(0.15)

    # FN is identical in both counterfactuals — it is defined on GENUINE_SLIPPAGE only and does
    # not depend on which mechanism labels the FP side removes.
    assert (report["combined_counterfactual"]["false_negatives"]["rate"]
            == report["flip_only_counterfactual"]["false_negatives"]["rate"]
            == pytest.approx(0.14285714285714285))

    assert report["counterfactual_disagreement"]["cleared_by_combined_only"] == [287, 391, 456]
    assert report["counterfactual_disagreement"]["cleared_by_flip_only_only"] == []

    rec = report["recommendation"]
    assert rec["bracket_flip_exclusion_default"] is False
    assert rec["bracket_flip_asymmetry_max"] is None
