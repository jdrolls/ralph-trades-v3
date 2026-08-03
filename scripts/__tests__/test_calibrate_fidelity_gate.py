"""Offline coverage for the #1257 fidelity-gate calibration. No DB, no network."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "calibrate_fidelity_gate", _SCRIPTS / "calibrate_fidelity_gate.py"
)
cal = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cal
assert _spec.loader is not None
_spec.loader.exec_module(cal)

BRACKET_FLIP = cal.BRACKET_FLIP
FRAME_OFFSET = cal.FRAME_OFFSET
GENUINE_SLIPPAGE = cal.GENUINE_SLIPPAGE


def row(seat: int, label: str, d_e: float, d_x: float) -> dict:
    return {
        "seat_id": seat,
        "label": label,
        "gate": {"d_e_gate": d_e, "d_x_gate": d_x, "present": True},
        "deltas": {"d_e": d_e, "d_x": d_x, "d_x_adj": d_x},
    }


# ---------------------------------------------------------------- gate replication

def test_median_gate_matches_the_scorer_predicate():
    """|median| > band fails; exactly at the band passes (scorer uses >, not >=)."""
    over = cal.evaluate_gate([9.0] * 25, [0.0] * 25, 25)
    assert over["verdict"] == "exec_failed" and "median_entry" in over["breaches"]
    at_band = cal.evaluate_gate([8.0] * 25, [0.0] * 25, 25)
    assert at_band["verdict"] == "execution_verified"


def test_tail_guard_requires_the_1178_min_matched_floor():
    """A fat tail below the floor is recorded but NOT gated (#1178).

    The tail must be a real upper-5% mass, not one outlier: at n=25 the p95 index is 22.8,
    so a lone spike at index 24 leaves p95 sitting on the zeros and never trips the guard.
    """
    below = cal.evaluate_gate([0.0] * 12 + [500.0] * 4, [0.0] * 16, 16)
    assert below["p95_entry"] > 32.0, "the tail is present in the data"
    assert below["tail_active"] is False
    assert below["verdict"] == "execution_verified", "tail must not gate below matched=20"

    above = cal.evaluate_gate([0.0] * 20 + [500.0] * 5, [0.0] * 25, 25)
    assert above["tail_active"] is True
    assert above["verdict"] == "exec_failed" and "tail_entry" in above["breaches"]


def test_absent_leg_series_is_skipped_not_scored_as_zero():
    """Fail-closed None discipline: no samples must never read as a clean pass on 0.0."""
    res = cal.evaluate_gate([], [], 25)
    assert res["median_entry"] is None and res["p95_entry"] is None
    assert res["verdict"] == "execution_verified"  # skipped, matching the scorer's None-skip


# ---------------------------------------------------------------- the #1254 trap

def test_seat_clearing_only_by_tail_deactivation_is_excluded_from_fp():
    """Removing pairs can push matched below 20, switching the tail guard OFF rather than
    explaining the tail. Counting that as a false positive inflated #1254's FP 0.14 -> 0.36."""
    # 25 pairs: 19 genuine (5 of them a real fat tail) + 6 flips. Removing the 6 -> matched 19.
    rows = [row(1, GENUINE_SLIPPAGE, 0.0, 0.0) for _ in range(14)]
    rows += [row(1, GENUINE_SLIPPAGE, 500.0, 0.0) for _ in range(5)]
    rows += [row(1, BRACKET_FLIP, 0.0, 0.0) for _ in range(6)]
    scored = cal.score_seat(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)

    assert scored["gate_full"]["verdict"] == "exec_failed"
    assert scored["gate_without_mechanisms"]["tail_active"] is False
    # The decisive point: the tail is STILL there after removal -- it was never explained,
    # the guard was merely switched off by the matched count falling under the floor.
    assert scored["gate_without_mechanisms"]["p95_entry"] > 32.0
    assert scored["clears_only_because_tail_deactivated"] is True

    out = cal.calibrate(rows, {1: "exec_failed"}, min_cohort_seats=1)
    fp = out["report"]["false_positives"]
    assert fp["seats"] == [], "tail-deactivated seat must not be counted a false positive"
    assert fp["excluded_tail_deactivated"] == [1]
    assert fp["denominator"] == 0, "it must leave the denominator too, not just the numerator"


def test_genuine_clear_is_counted_as_a_false_positive():
    """Contrast case: the tail is explained AND matched stays above the floor."""
    rows = [row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(25)]
    rows += [row(1, BRACKET_FLIP, 500.0, 500.0) for _ in range(3)]
    scored = cal.score_seat(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert scored["gate_full"]["verdict"] == "exec_failed"
    assert scored["gate_without_mechanisms"]["tail_active"] is True
    assert scored["clears_only_because_tail_deactivated"] is False

    out = cal.calibrate(rows, {1: "exec_failed"}, min_cohort_seats=1)
    assert out["report"]["false_positives"]["seats"] == [1]


# ---------------------------------------------------------------- honesty invariants

def test_empty_fn_denominator_is_null_not_zero():
    """'No passing seats to check' and 'checked and found none' are opposite claims.
    Emitting 0.0 would report the gate clean in the FN direction on absent evidence."""
    rows = [row(1, GENUINE_SLIPPAGE, 50.0, 0.0) for _ in range(25)]
    out = cal.calibrate(rows, {1: "exec_failed"}, min_cohort_seats=1)
    fn = out["report"]["false_negatives"]
    assert fn["rate"] is None
    assert out["false_negative_rate"] is None
    assert fn["not_computable_reason"], "an unmeasured rate must carry its reason"
    breached = out["report"]["slo_breached"]
    assert any("rate_not_computable" in b and "false_negative_rate" in b for b in breached), breached
    assert any("unmeasured (not zero)" in b for b in breached), "the reason must say it is not zero"
    assert out["calibration_state"] == "observe_only"


def test_deferred_seat_is_excluded_from_both_directions():
    """A seat that defers on an earlier gate never reached the fill-delta predicates."""
    rows = [row(1, GENUINE_SLIPPAGE, 50.0, 0.0) for _ in range(25)]
    rows += [row(2, GENUINE_SLIPPAGE, 0.0, 0.0) for _ in range(25)]
    out = cal.calibrate(rows, {1: "exec_failed", 2: "verifying"}, min_cohort_seats=1)
    rep = out["report"]
    assert rep["excluded_not_gate_decided"] == [{"seat_id": 2, "verdict": "verifying"}]
    assert 2 not in rep["false_positives"]["seats"]
    assert 2 not in rep["false_negatives"]["seats"]
    assert rep["cohort"]["failed_seats"] == [1] and rep["cohort"]["passed_seats"] == []
    # A deferred seat must not be scored as a replication disagreement either.
    assert all(d["seat_id"] != 2 for d in rep["replication_disagreements"])


def test_gate_blind_corpus_is_rejected_loudly():
    """Re-deriving gate values offline is the #1265 defect. Refuse, do not fall back."""
    blind = [{"seat_id": 1, "label": GENUINE_SLIPPAGE,
              "gate": {"d_e_gate": None, "d_x_gate": None, "present": False},
              "deltas": {"d_e": 1.0, "d_x": 1.0, "d_x_adj": 1.0}}]
    with pytest.raises(RuntimeError, match="gate_blind"):
        cal.calibrate(blind, {1: "exec_failed"})


def test_partially_gate_blind_corpus_is_rejected():
    """A mixed vintage would silently weight only the gate-bearing subset."""
    mixed = [row(1, GENUINE_SLIPPAGE, 1.0, 1.0),
             {"seat_id": 1, "label": GENUINE_SLIPPAGE,
              "gate": {"d_e_gate": None, "d_x_gate": None, "present": False},
              "deltas": {}}]
    with pytest.raises(RuntimeError, match="partially gate-blind"):
        cal.calibrate(mixed, {1: "exec_failed"})


def test_state_is_calibrated_only_when_every_slo_holds():
    """Two clean passing seats, two clean failing seats, rates 0.0 -> calibrated."""
    rows = []
    for seat in (1, 2):                                    # fail on real slippage
        rows += [row(seat, GENUINE_SLIPPAGE, 50.0, 0.0) for _ in range(25)]
    for seat in (3, 4):                                    # pass cleanly
        rows += [row(seat, GENUINE_SLIPPAGE, 0.5, 0.5) for _ in range(25)]
    verdicts = {1: "exec_failed", 2: "exec_failed",
                3: "execution_verified", 4: "execution_verified"}
    out = cal.calibrate(rows, verdicts, min_cohort_seats=2)
    assert out["false_positive_rate"] == 0.0
    assert out["false_negative_rate"] == 0.0
    assert out["report"]["slo_breached"] == []
    assert out["calibration_state"] == "calibrated"


def test_replication_disagreement_forces_observe_only():
    """If the mirror cannot reproduce the gate, the FP/FN it reports describe the mirror."""
    rows = [row(1, GENUINE_SLIPPAGE, 0.0, 0.0) for _ in range(25)]   # replicates as verified
    out = cal.calibrate(rows, {1: "exec_failed"}, min_cohort_seats=1)  # but actually failed
    assert len(out["report"]["replication_disagreements"]) == 1
    assert out["calibration_state"] == "observe_only"
    assert any("replication" in b for b in out["report"]["slo_breached"])


def test_hand_verification_absent_records_null_not_a_borrowed_rate():
    rows = [row(1, GENUINE_SLIPPAGE, 0.5, 0.5) for _ in range(25)]
    out = cal.calibrate(rows, {1: "execution_verified"}, min_cohort_seats=1)
    hv = out["report"]["hand_verification"]
    assert hv["agreement_rate"] is None
    assert "null rather than carrying a prior vintage" in hv["note"]


def test_calibration_hash_is_content_addressed():
    """Same report -> same hash; a changed input -> a different hash (the table's identity)."""
    rows = [row(1, GENUINE_SLIPPAGE, 0.5, 0.5) for _ in range(25)]
    a = cal.calibrate(rows, {1: "execution_verified"}, min_cohort_seats=1)
    b = cal.calibrate(rows, {1: "execution_verified"}, min_cohort_seats=1)
    assert a["calibration_hash"] == b["calibration_hash"]
    assert a["calibration_hash"].startswith("sha256:")
    c = cal.calibrate(rows, {1: "execution_verified"}, min_cohort_seats=1, max_fp=0.99)
    assert c["calibration_hash"] != a["calibration_hash"]


def test_mirrored_constants_match_the_scorer_source():
    """The mirror is only safe while it matches; drift must fail loudly."""
    problems = cal.assert_constants(str(_SCRIPTS / "execution_verify.py"))
    assert problems == [], f"gate constants drifted from the scorer: {problems}"


def test_row_with_only_one_finite_gate_leg_is_rejected():
    """A scored pair feeds BOTH leg series in the scorer. One finite leg means the dump is
    not faithful -- and would make `matched` (which decides tail_active) disagree with the
    sample count the p95 is actually taken over."""
    rows = [row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(5)]
    rows.append({"seat_id": 1, "label": GENUINE_SLIPPAGE, "source_line_no": 6,
                 "gate": {"d_e_gate": 3.0, "d_x_gate": None, "present": True},
                 "deltas": {}})
    with pytest.raises(RuntimeError, match="one finite gate leg"):
        cal.calibrate(rows, {1: "exec_failed"}, min_cohort_seats=1)


MIS_PAIRED = cal.MIS_PAIRED


def test_mis_paired_is_explanatory_and_dropped_for_fp_counterfactual():
    rows = [row(1, GENUINE_SLIPPAGE, 1.0, 1.0) for _ in range(25)]
    rows += [row(1, MIS_PAIRED, 500.0, 500.0) for _ in range(3)]
    assert MIS_PAIRED in cal.EXPLANATORY_LABELS
    scored = cal.score_seat(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert scored["gate_full"]["verdict"] == "exec_failed"
    assert scored["gate_without_mechanisms"]["verdict"] == "execution_verified"
    assert cal.calibrate(rows, {1: "exec_failed"}, min_cohort_seats=1)["report"]["false_positives"]["seats"] == [1]


def test_mis_paired_pairs_are_excluded_from_genuine_only_fn_counterfactual():
    # The material breach is entirely pairing noise; genuine-only must not call it a missed fill defect.
    rows = [row(1, MIS_PAIRED, 50.0, 0.0) for _ in range(25)]
    scored = cal.score_seat(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert scored["gate_genuine_only"]["verdict"] == "execution_verified"
    out = cal.calibrate(rows, {1: "execution_verified"}, min_cohort_seats=1)
    assert out["report"]["false_negatives"]["seats"] == []


def test_gate_constants_remain_pinned_for_1285():
    assert cal.DEFAULT_MAX_FILL_DELTA_TICKS == 8.0
    assert cal.DEFAULT_FILL_DELTA_TAIL_MULT == 4.0
    assert cal.DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED == 20


def test_mis_paired_tail_deactivation_is_not_a_false_positive():
    rows = [row(1, GENUINE_SLIPPAGE, 0.0, 0.0) for _ in range(14)]
    rows += [row(1, GENUINE_SLIPPAGE, 500.0, 0.0) for _ in range(5)]
    rows += [row(1, MIS_PAIRED, 0.0, 0.0) for _ in range(6)]
    scored = cal.score_seat(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert scored["gate_without_mechanisms"]["tail_active"] is False
    assert scored["clears_only_because_tail_deactivated"] is True


# ------------------------------------------- #1285 end-to-end over the real 43-seat corpus
#
# These exercise the SHIPPED artifacts against the real in-repo fixtures, not a synthetic
# stand-in: the classifier relabels the merged #1284 corpus and the calibrator scores it.
# If the mis-pairing bound, the precedence order, or EXPLANATORY_LABELS changes, the stored
# evidence in `mis_paired_relabel_2026-07-28.json` stops matching and this fails loudly —
# which is the point. Regenerate the fixture deliberately; never silence the test.

_FIXTURES = _SCRIPTS / "__fixtures__"
_CORPUS_43 = _FIXTURES / "fidelity_corpus" / "corpus_2026-07-27_43seat.jsonl"
_VERDICTS_43 = _FIXTURES / "fidelity_calibration" / "gate_verdicts_2026-07-27_43seat.json"
_RELABEL_EVIDENCE = _FIXTURES / "fidelity_calibration" / "mis_paired_relabel_2026-07-28.json"


def _relabelled_43seat_corpus() -> list[dict]:
    """The real corpus, re-classified through the real classifier at the default multiplier."""
    from fidelity_pair_classifier import classify_pair  # noqa: PLC0415 — same lazy style as above

    rows = [json.loads(line) for line in _CORPUS_43.read_text().splitlines() if line.strip()]
    for r in rows:
        i = r["inputs"]
        c = classify_pair(
            i["bt_e"], i["bt_x"], i["lv_e"], i["lv_x"], r["bt_dir"],
            i["tick_size"], i["sl_ticks"], i["tp_ticks"], i["basis"],
            i["band_ticks"], i["leg_tolerance_ticks"],
        )
        r["label"] = c.label
        r["classification"] = c.as_dict()
    return rows


def test_1285_relabel_only_refines_genuine_slippage_on_the_real_corpus():
    """No BRACKET_FLIP or FRAME_OFFSET pair may move — precedence guarantees it."""
    before = [json.loads(l) for l in _CORPUS_43.read_text().splitlines() if l.strip()]
    after = _relabelled_43seat_corpus()
    evidence = json.loads(_RELABEL_EVIDENCE.read_text())

    moved = [(b["label"], a["label"]) for b, a in zip(before, after) if b["label"] != a["label"]]
    assert set(moved) == {(GENUINE_SLIPPAGE, MIS_PAIRED)}
    assert len(moved) == evidence["relabel"]["pairs_reclassified"] == 61


def test_1285_calibration_rerun_matches_the_stored_evidence():
    """FN moves 1 -> 2 (seat 505 joins 416); FP moves only because MIS_PAIRED is explanatory."""
    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}
    evidence = json.loads(_RELABEL_EVIDENCE.read_text())
    report = cal.calibrate(_relabelled_43seat_corpus(), verdicts)["report"]

    assert report["false_negatives"]["seats"] == evidence["after_5_label"]["false_negatives"]["seats"] == [416, 505]
    assert report["false_positives"]["seats"] == evidence["after_5_label"]["false_positives"]["seats"]
    assert report["label_histogram"] == evidence["after_5_label"]["label_histogram"]
    # The mirror must still reproduce the scorer, or every rate above measures the mirror.
    assert report["replication_disagreements"] == []
    # Tail-deactivated seats stay excluded — no seat clears by having its evidence switched off.
    assert report["false_positives"]["excluded_tail_deactivated"] == [426, 489, 491]


def test_1285_seat_505_false_negative_is_a_median_breach_not_a_tail_breach():
    """The #1178 floor is NOT what masked 505: the tail is inactive before AND after, and the
    newly exposed breach arrives through the 8-tick median gate the floor does not govern."""
    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}
    seat = cal.calibrate(_relabelled_43seat_corpus(), verdicts)["report"]["per_seat"]["505"]

    assert seat["gate_full"]["verdict"] == "execution_verified"
    assert seat["gate_full"]["tail_active"] is False
    assert seat["gate_genuine_only"]["verdict"] == "exec_failed"
    assert seat["gate_genuine_only"]["tail_active"] is False
    assert seat["gate_genuine_only"]["breaches"] == ["median_entry"]
    # The artifacts were diluting the median toward zero: 0.94 -> 17.60 ticks.
    assert seat["gate_genuine_only"]["median_entry"] > 2 * cal.DEFAULT_MAX_FILL_DELTA_TICKS


def test_1285_false_positive_move_is_definitional_and_reversible():
    """Scoring the SAME relabelled corpus with MIS_PAIRED not explanatory returns the original
    FP seats. The 0.3158 rate therefore carries zero data and must not argue the gate is strict.

    Uses the `explanatory_labels` override directly (#1248) rather than monkeypatching the
    module constant -- the override is now a first-class parameter precisely so a caller can
    score an alternate mechanism set without mutating global state.
    """
    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}
    evidence = json.loads(_RELABEL_EVIDENCE.read_text())
    rows = _relabelled_43seat_corpus()

    control = cal.calibrate(
        rows, verdicts, explanatory_labels=(BRACKET_FLIP, FRAME_OFFSET))["report"]

    assert control["false_positives"]["seats"] == evidence["before_4_label"]["false_positives"]["seats"] == [456, 588]
    # FN is label-driven, so it does NOT revert — that is what makes it a data result.
    assert control["false_negatives"]["seats"] == [416, 505]


# --------------------------------------------------- #1393 median evidence floor

def test_1393_harness_default_is_floor_free_so_recorded_rows_still_reproduce():
    """The harness default MUST NOT adopt the scorer's 20-pair floor.

    #1257's and #1285's calibration rows — and every fixture and doc pinned against them —
    were measured on the pre-#1393 floor-free gate. If this harness silently re-scored under
    a later gate, a recorded row would stop describing the run that produced it. The scorer's
    own constant is a separate question and is still pinned by --assert-constants.
    """
    assert cal.CALIBRATION_MEDIAN_MIN_MATCHED_DEFAULT == 0
    assert cal.DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED == 20

    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}
    report = cal.calibrate(_relabelled_43seat_corpus(), verdicts)["report"]
    assert report["false_positives"]["seats"] == [287, 311, 391, 401, 456, 588]
    assert report["false_negatives"]["seats"] == [416, 505]
    assert report["replication_disagreements"] == []


def test_1393_floor_removes_two_labeled_false_positives_and_records_its_blast_radius():
    """Scored evidence for the 20-pair floor, per docs/analysis/1393-median-fill-delta-sample-noise.md.

    Seats 401 and 456 carry matched 18 and 13 — below-floor breaches that now defer instead
    of exec_failing, and both were labeled false positives. The FN move to 0 is an ARTIFACT
    of the genuine-only counterfactual being a smaller sample than the floor, NOT improved
    detection; the companion test below pins that reading so it cannot be quoted as a win.
    """
    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}
    report = cal.calibrate(_relabelled_43seat_corpus(), verdicts, median_min_matched=20)["report"]

    assert report["false_positives"]["seats"] == [287, 311, 391, 588]
    assert report["false_positives"]["rate"] < 0.3157894736842105  # floor-free baseline
    # 8 of 42 seats change verdict; the recorded verdicts predate #1393. Expected, not a defect.
    assert len(report["replication_disagreements"]) == 8


def test_1393_false_negative_drop_to_zero_is_a_small_sample_artifact():
    """505 and 416 leave the FN numerator only because their genuine-only samples are
    below the floor and therefore defer. Real divergence detection did not improve."""
    verdicts = {int(k): v for k, v in json.loads(_VERDICTS_43.read_text()).items()}
    report = cal.calibrate(_relabelled_43seat_corpus(), verdicts, median_min_matched=20)["report"]

    assert report["false_negatives"]["seats"] == []
    for seat_id in ("505", "416"):
        genuine = report["per_seat"][seat_id]["gate_genuine_only"]
        assert genuine["matched"] < 20, seat_id
        assert genuine["median_gate_active"] is False, seat_id
        # It defers on insufficient evidence — it did not become a pass.
        assert genuine["verdict"] == "verifying", seat_id
