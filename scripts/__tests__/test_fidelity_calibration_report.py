"""Offline coverage for the #1258 calibration report. No DB, no network."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "fidelity_calibration_report", _SCRIPTS / "fidelity_calibration_report.py"
)
rep = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rep
assert _spec.loader is not None
_spec.loader.exec_module(rep)

BRACKET_FLIP = rep.BRACKET_FLIP
FRAME_OFFSET = rep.FRAME_OFFSET
GENUINE_SLIPPAGE = rep.GENUINE_SLIPPAGE
UNCLASSIFIED = rep.UNCLASSIFIED


def inputs(bt_e=100.0, bt_x=101.5, lv_e=100.0, lv_x=101.5, basis=0.0,
           tick=0.25, sl=4.0, tp=6.0, band=8.0, tol=2.0) -> dict:
    return {"bt_e": bt_e, "bt_x": bt_x, "lv_e": lv_e, "lv_x": lv_x, "basis": basis,
            "tick_size": tick, "sl_ticks": sl, "tp_ticks": tp,
            "band_ticks": band, "leg_tolerance_ticks": tol}


def corpus_row(seat: int, label: str, d_e: float, d_x: float, line: int = 1, **kw) -> dict:
    return {"seat_id": seat, "label": label, "bt_dir": 1, "source_line_no": line,
            "inputs": inputs(**kw),
            "gate": {"d_e_gate": d_e, "d_x_gate": d_x, "present": True}}


# ------------------------------------------------------- independent re-derivation

def test_hand_classify_detects_a_bracket_flip():
    """Backtest hits TP (+6t), live hits SL (-4t): legs resolve and disagree."""
    label, w = rep.hand_classify(inputs(bt_x=101.5, lv_x=99.0), bt_dir=1)
    assert w["bt_leg"] == "TP" and w["live_leg"] == "SL"
    assert label == BRACKET_FLIP


def test_hand_classify_detects_a_frame_offset():
    """Both legs translated by the same basis-surviving shift."""
    shift = 5.0  # 20 ticks at 0.25, well beyond band*tick = 2.0
    label, w = rep.hand_classify(
        inputs(lv_e=100.0 + shift, lv_x=101.5 + shift, basis=0.0), bt_dir=1)
    assert w["clause1_same_shift"] and w["clause2_internal_move"] and w["clause3_survives_basis"]
    assert label == FRAME_OFFSET


def test_frame_offset_requires_the_shift_to_survive_basis():
    """A shift the session basis already explains is ordinary market-frame noise."""
    shift = 5.0
    label, w = rep.hand_classify(
        inputs(lv_e=100.0 + shift, lv_x=101.5 + shift, basis=shift), bt_dir=1)
    assert w["clause3_survives_basis"] is False
    assert label == GENUINE_SLIPPAGE


def test_hand_classify_flags_ill_formed_inputs():
    bad = inputs(); bad["tick_size"] = 0
    assert rep.hand_classify(bad, bt_dir=1)[0] == UNCLASSIFIED
    missing = inputs(); missing["sl_ticks"] = None
    assert rep.hand_classify(missing, bt_dir=1)[0] == UNCLASSIFIED


def test_flip_outranks_frame_offset():
    """Precedence is fixed and total; the two mechanisms must never race."""
    # Legs disagree AND the pair is translated -- flip must win.
    label, _ = rep.hand_classify(inputs(bt_x=101.5, lv_e=105.0, lv_x=103.5), bt_dir=1)
    assert label == BRACKET_FLIP


def test_hand_verifier_is_load_bearing_not_vacuous():
    """A verifier that always agrees proves nothing. Mutated labels must all be caught."""
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(20)]
    clean = rep.hand_verify(rows, 20, seed=1258)
    assert clean["agreed"] == 20 and clean["disagreements"] == []

    mutated = [dict(r, label=BRACKET_FLIP) for r in rows]
    caught = rep.hand_verify(mutated, 20, seed=1258)
    assert caught["agreed"] == 0
    assert len(caught["disagreements"]) == 20


def test_hand_verification_is_deterministic_for_a_seed():
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(50)]
    a = rep.hand_verify(rows, 20, seed=7)
    b = rep.hand_verify(rows, 20, seed=7)
    assert [c["source_line_no"] for c in a["checks"]] == [c["source_line_no"] for c in b["checks"]]


def test_disagreements_are_listed_not_just_counted():
    """#1258: a 20/20 claim with no disagreement list is not evidence."""
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(19)]
    rows.append(corpus_row(1, BRACKET_FLIP, 1.0, 1.0, line=99))  # wrong label
    out = rep.hand_verify(rows, 20, seed=1258)
    assert len(out["disagreements"]) == 1
    d = out["disagreements"][0]
    assert d["machine_label"] == BRACKET_FLIP and d["hand_label"] == GENUINE_SLIPPAGE
    assert d["workings"]["why"], "a disagreement must carry its reasoning"


# ------------------------------------------------------- fix prediction

def test_fix_prediction_reports_the_smallest_clearing_removal():
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(25)]
    rows += [corpus_row(1, BRACKET_FLIP, 500.0, 500.0, line=100 + i) for i in range(3)]
    fx = rep.predict_fix(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert fx["clears"] is True
    assert fx["requires"] == [BRACKET_FLIP], "must not over-claim that FRAME_OFFSET is needed"
    assert fx["tail_deactivated"] is False


def test_fix_prediction_marks_a_tail_deactivated_clear_as_not_a_fix():
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 0.0, 0.0, line=i) for i in range(14)]
    rows += [corpus_row(1, GENUINE_SLIPPAGE, 500.0, 0.0, line=50 + i) for i in range(5)]
    rows += [corpus_row(1, BRACKET_FLIP, 0.0, 0.0, line=100 + i) for i in range(6)]
    fx = rep.predict_fix(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert fx["clears"] is True
    assert fx["tail_deactivated"] is True
    assert fx["residual_p95_entry"] > 32.0, "the tail is still there -- it was not explained"
    assert "DOES NOT clear honestly" in fx["note"]


def test_fix_prediction_reports_no_clear_when_slippage_alone_breaches():
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 50.0, 0.0, line=i) for i in range(25)]
    fx = rep.predict_fix(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert fx["clears"] is False
    assert fx["requires"] is None
    assert "must stay failed" in fx["note"]


# ------------------------------------------------------- assessment

def _report_for(rows, verdicts):
    return rep.build_report(rows, verdicts, max_fill_delta_ticks=8.0, tail_mult=4.0,
                            tail_min_matched=20, hand_n=5, seed=1,
                            corpus_id="t", model_id="m", calibration_hash="h")


def test_tail_deactivated_seats_are_not_counted_as_clearing():
    """The report's headline count must not absorb a deactivated tail as a graduation."""
    rows = [corpus_row(419, GENUINE_SLIPPAGE, 0.0, 0.0, line=i) for i in range(14)]
    rows += [corpus_row(419, GENUINE_SLIPPAGE, 500.0, 0.0, line=50 + i) for i in range(5)]
    rows += [corpus_row(419, BRACKET_FLIP, 0.0, 0.0, line=100 + i) for i in range(6)]
    out = _report_for(rows, {419: "exec_failed"})
    a = out["assessment"]
    assert a["clears_honestly"] == []
    assert a["clears_only_by_tail_deactivation"] == [419]


def test_expectation_is_scored_not_assumed():
    """Only 1 of the ten clearing must read as NOT supporting #1244's 4-6 prediction."""
    rows = [corpus_row(588, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(25)]
    rows += [corpus_row(588, BRACKET_FLIP, 500.0, 500.0, line=100 + i) for i in range(3)]
    out = _report_for(rows, {588: "exec_failed"})
    a = out["assessment"]
    assert a["clears_honestly"] == [588]
    assert a["expectation_supported"] is False
    assert "does NOT support" in a["verdict"]


def test_must_stay_failed_seats_are_tracked_explicitly():
    """375/417/567 are #1244's named 'must stay failed' seats."""
    rows = [corpus_row(375, GENUINE_SLIPPAGE, 50.0, 0.0, line=i) for i in range(25)]
    out = _report_for(rows, {375: "exec_failed"})
    a = out["assessment"]
    assert 375 in a["must_stay_failed_confirmed"]
    assert a["must_stay_failed_violated"] == []


def test_a_violated_must_stay_failed_seat_is_surfaced():
    """If 375 cleared, the report must say so loudly rather than bury it."""
    rows = [corpus_row(375, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(25)]
    rows += [corpus_row(375, BRACKET_FLIP, 500.0, 500.0, line=100 + i) for i in range(3)]
    out = _report_for(rows, {375: "exec_failed"})
    assert out["assessment"]["must_stay_failed_violated"] == [375]


def test_unclassified_population_size_is_reported_as_a_finding():
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(5)]
    up = _report_for(rows, {1: "exec_failed"})["assessment"]["unclassified_population"]
    assert up["count"] == 0 and "itself a finding" in up["finding"]

    rows.append(corpus_row(1, UNCLASSIFIED, 1.0, 1.0, line=99))
    up2 = _report_for(rows, {1: "exec_failed"})["assessment"]["unclassified_population"]
    assert up2["count"] == 1 and "finding in its own right" in up2["finding"]


def test_markdown_renders_and_carries_the_guardrail():
    rows = [corpus_row(588, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(25)]
    md = rep.render_markdown(_report_for(rows, {588: "exec_failed"}))
    assert "# Fidelity gate calibration report (#1258)" in md
    assert "threshold weakening wearing a bug fix's clothes" in md
    assert "## 20-pair hand verification" in md


MIS_PAIRED = rep.MIS_PAIRED


def test_hand_classify_detects_mis_paired_and_agrees_with_classifier():
    import fidelity_pair_classifier as classifier

    fixtures = [
        inputs(bt_x=101.5, lv_x=99.0),  # flip
        inputs(lv_e=105.0, lv_x=106.5),  # frame offset
        inputs(bt_x=101.5, lv_x=102.0),  # in-span genuine slippage
        inputs(bt_x=101.5, lv_x=105.0),  # +6t versus +20t: over the 10t bracket span
    ]
    expected = [BRACKET_FLIP, FRAME_OFFSET, GENUINE_SLIPPAGE, MIS_PAIRED]
    for fixture, want in zip(fixtures, expected):
        hand, workings = rep.hand_classify(fixture, bt_dir=1)
        machine = classifier.classify_pair(
            fixture["bt_e"], fixture["bt_x"], fixture["lv_e"], fixture["lv_x"], 1,
            fixture["tick_size"], fixture["sl_ticks"], fixture["tp_ticks"], fixture["basis"],
            band_ticks=fixture["band_ticks"], leg_tolerance_ticks=fixture["leg_tolerance_ticks"],
        ).label
        assert hand == machine == want
        if want == MIS_PAIRED:
            assert workings["internal_move_divergence_ticks"] > workings["mis_pairing_bound_ticks"]


def test_hand_classify_honors_and_defaults_mis_pairing_multiplier():
    over_span = inputs(bt_x=101.5, lv_x=105.0)
    assert rep.hand_classify(over_span, bt_dir=1)[0] == MIS_PAIRED
    over_span["mis_pairing_divergence_mult"] = 100.0
    assert rep.hand_classify(over_span, bt_dir=1)[0] == GENUINE_SLIPPAGE


def test_predict_fix_can_name_mis_paired_as_the_minimal_explanation():
    rows = [corpus_row(1, GENUINE_SLIPPAGE, 1.0, 1.0, line=i) for i in range(25)]
    rows += [corpus_row(1, MIS_PAIRED, 500.0, 500.0, line=100 + i) for i in range(3)]
    fx = rep.predict_fix(rows, max_fill_delta_ticks=8.0, tail_mult=4.0, tail_min_matched=20)
    assert fx["clears"] is True
    assert fx["requires"] == [MIS_PAIRED]
