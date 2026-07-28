"""#1255 — exact classifier: BRACKET_FLIP / FRAME_OFFSET / GENUINE_SLIPPAGE / UNCLASSIFIED.

The correctness oracle for the fidelity mechanism split. #1246 supplied two fully
worked examples with exact tick arithmetic, so these tests were specified before the
code was written — seat 588 (a bracket flip with a *perfect* entry fill) and seat 253
(a contract-frame offset where both legs took profit). A classifier that reads either
of those as slippage is wrong, and the fill-delta gate built on it will keep demoting
faithful seats.

Pure module, no fixtures, no DB, no network:

    engine/.venv/bin/python -m pytest scripts/__tests__/test_fidelity_pair_classifier.py -q
"""
import importlib.util
import math
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)

# Do not cache a .pyc for the module under test. `spec_from_file_location` validates the
# cache on (mtime, size), so an edit that preserves file size can be shadowed by a stale
# bytecode file — which silently reruns the OLD module and makes a mutation check lie.
sys.dont_write_bytecode = True

_spec = importlib.util.spec_from_file_location(
    "fidelity_pair_classifier", os.path.join(_SCRIPTS, "fidelity_pair_classifier.py")
)
fpc = importlib.util.module_from_spec(_spec)
# Register BEFORE exec: `@dataclass` resolves field types via `sys.modules[cls.__module__]`,
# which is absent for a module loaded purely from a spec.
sys.modules[_spec.name] = fpc
_spec.loader.exec_module(fpc)


# --------------------------------------------------------------------------------------
# Fixtures from #1246's hand-verified pairs (#1255 acceptance criteria).
# --------------------------------------------------------------------------------------

# seat 588 — ES `trend_mtf`. BT took profit (+8.00 pts = +32t = exactly tp_ticks);
# live stopped out (-7.75 pts = -31t = exactly sl_ticks). Long.
SEAT_588 = dict(
    bt_e=7419.0961, bt_x=7427.0961,
    lv_e=7419.5, lv_x=7411.75,
    bt_dir=1, tick_size=0.25, sl_ticks=31, tp_ticks=32,
    basis=0.0, band_ticks=8.0,
)

# seat 253 — GC `orb`. BOTH sides took profit (+10.00 = exactly tp_ticks), with both
# legs offset by the same $12.7333 against a session basis of 0.545. Long.
SEAT_253 = dict(
    bt_e=4085.5667, bt_x=4095.5667,
    lv_e=4098.3, lv_x=4108.3,
    bt_dir=1, tick_size=0.1, sl_ticks=52, tp_ticks=100,
    basis=0.545, band_ticks=8.0,
)


def classify(**overrides):
    """Classify a fixture with optional field overrides."""
    params = dict(overrides)
    return fpc.classify_pair(**params)


# --------------------------------------------------------------------------------------
# AC — seat 588 must classify BRACKET_FLIP
# --------------------------------------------------------------------------------------

def test_seat_588_is_bracket_flip():
    result = classify(**SEAT_588)
    assert result.label == fpc.BRACKET_FLIP, result
    assert (result.bt_leg, result.live_leg) == (fpc.LEG_TP, fpc.LEG_SL)


def test_seat_588_legs_land_exactly_on_the_bracket():
    """The arithmetic the label rests on: +32t is exactly tp, -31t is exactly sl."""
    result = classify(**SEAT_588)
    assert result.bt_move_ticks == 32.0
    assert result.live_move_ticks == -31.0


def test_seat_588_entry_fill_is_perfect_so_slippage_would_be_the_wrong_read():
    """Entry delta sits inside the +/-2-tick tolerance — this is a *good* fill.

    #1246 describes this entry as 0.0; measured exactly it is 1.6156 ticks
    (0.4039 pts), i.e. well inside tolerance rather than literally zero. Either way
    the point stands and is the reason the fixture matters: the 63-tick exit gap is
    produced by the bracket flip, NOT by fill quality, so a classifier that reads
    seat 588 as slippage is wrong.
    """
    result = classify(**SEAT_588)
    assert abs(result.entry_delta_ticks) <= fpc.DEFAULT_LEG_TOLERANCE_TICKS
    assert math.isclose(result.entry_delta_ticks, 1.6156, abs_tol=1e-9)


def test_seat_588_is_not_read_as_frame_offset_or_slippage():
    result = classify(**SEAT_588)
    assert result.label not in (fpc.FRAME_OFFSET, fpc.GENUINE_SLIPPAGE)
    # The frame-offset predicate must fail on its own terms, not merely lose precedence.
    assert not fpc.is_frame_offset(
        SEAT_588["bt_e"], SEAT_588["bt_x"], SEAT_588["lv_e"], SEAT_588["lv_x"],
        result.bt_move_ticks, result.live_move_ticks,
        SEAT_588["tick_size"], SEAT_588["basis"], SEAT_588["band_ticks"],
    )


# --------------------------------------------------------------------------------------
# AC — the flip-width property: |exit delta| ~ tp_ticks + sl_ticks
# --------------------------------------------------------------------------------------

def test_flip_exit_delta_equals_tp_plus_sl_for_seat_588():
    """A flip's exit gap is `tp_ticks + sl_ticks` wide by construction.

    For ES that is 63 ticks — which breaches the 32-tick fill-delta tail threshold on
    EVERY flip, regardless of how good the fills were. That relationship is the whole
    argument for classifying flips out of the gate rather than tuning the threshold.
    """
    result = classify(**SEAT_588)
    expected_width = SEAT_588["tp_ticks"] + SEAT_588["sl_ticks"]
    assert expected_width == 63
    assert abs(abs(result.exit_delta_ticks) - expected_width) <= fpc.DEFAULT_LEG_TOLERANCE_TICKS
    assert result.diagnostics["expected_flip_width_ticks"] == expected_width


def test_flip_exit_delta_breaches_the_tail_threshold_regardless_of_fill_quality():
    """32 ticks is the #1174 tail threshold; a 63-tick-wide flip clears it every time."""
    tail_threshold_ticks = 32.0
    result = classify(**SEAT_588)
    assert abs(result.exit_delta_ticks) > tail_threshold_ticks


def test_flip_width_property_holds_for_a_synthetic_perfect_fill_flip():
    """Same property with entry delta driven to exactly zero — the width is structural."""
    tick, sl, tp = 0.25, 31.0, 32.0
    bt_e = lv_e = 5000.0
    result = fpc.classify_pair(
        bt_e=bt_e, bt_x=bt_e + tp * tick,       # BT hits TP
        lv_e=lv_e, lv_x=lv_e - sl * tick,       # live hits SL
        bt_dir=1, tick_size=tick, sl_ticks=sl, tp_ticks=tp, basis=0.0, band_ticks=8.0,
    )
    assert result.label == fpc.BRACKET_FLIP
    assert result.entry_delta_ticks == 0.0
    assert abs(result.exit_delta_ticks) == tp + sl == 63.0


def test_flip_in_the_other_direction_is_also_a_flip():
    """Live TP / BT SL is symmetric — the label is about disagreement, not which side won."""
    result = classify(**{**SEAT_588, "bt_x": 7419.0961 - 31 * 0.25, "lv_x": 7419.5 + 32 * 0.25})
    assert result.label == fpc.BRACKET_FLIP
    assert (result.bt_leg, result.live_leg) == (fpc.LEG_SL, fpc.LEG_TP)


def test_short_side_flip_uses_direction_adjusted_moves():
    """A short's TP is a *lower* price; the direction factor must carry that."""
    tick, sl, tp = 0.25, 31.0, 32.0
    entry = 5000.0
    result = fpc.classify_pair(
        bt_e=entry, bt_x=entry - tp * tick,     # short BT hits TP (price fell)
        lv_e=entry, lv_x=entry + sl * tick,     # short live hits SL (price rose)
        bt_dir=-1, tick_size=tick, sl_ticks=sl, tp_ticks=tp, basis=0.0, band_ticks=8.0,
    )
    assert result.label == fpc.BRACKET_FLIP
    assert (result.bt_move_ticks, result.live_move_ticks) == (32.0, -31.0)


# --------------------------------------------------------------------------------------
# AC — seat 253 must classify FRAME_OFFSET (not BRACKET_FLIP, not slippage)
# --------------------------------------------------------------------------------------

def test_seat_253_is_frame_offset():
    result = classify(**SEAT_253)
    assert result.label == fpc.FRAME_OFFSET, result


def test_seat_253_is_not_a_bracket_flip_because_both_legs_took_profit():
    result = classify(**SEAT_253)
    assert (result.bt_leg, result.live_leg) == (fpc.LEG_TP, fpc.LEG_TP)
    assert not fpc.is_bracket_flip(result.bt_leg, result.live_leg)
    assert result.label != fpc.BRACKET_FLIP


def test_seat_253_is_not_read_as_slippage():
    result = classify(**SEAT_253)
    assert result.label != fpc.GENUINE_SLIPPAGE
    assert not fpc.is_genuine_slippage(**SEAT_253)


def test_seat_253_offsets_are_identical_on_both_legs():
    """The defining shape: entry and exit shifted by the same $12.7333, move unchanged."""
    result = classify(**SEAT_253)
    assert math.isclose(result.entry_delta_ticks, result.exit_delta_ticks, abs_tol=1e-6)
    assert math.isclose(result.internal_move_divergence_ticks, 0.0, abs_tol=1e-6)
    assert result.bt_move_ticks == 100.0 == result.live_move_ticks


def test_seat_253_offset_survives_the_session_basis():
    """Clause 3: 12.7333 - 0.545 = 12.1883 residual, far beyond band 8 * 0.1 tick."""
    result = classify(**SEAT_253)
    residual_price = abs(result.basis_residual_ticks * SEAT_253["tick_size"])
    assert math.isclose(residual_price, 12.1883, abs_tol=1e-4)
    assert residual_price > SEAT_253["band_ticks"] * SEAT_253["tick_size"]
    assert result.diagnostics["frame_offset_source"] == "contract_frame"


def test_offset_fully_explained_by_basis_is_not_a_frame_offset():
    """The basis clause is load-bearing: a shift the basis explains is NOT a frame offset.

    Same identical-offset geometry as seat 253, but with the session basis equal to the
    offset — the residual collapses to zero, so this is ordinary market-frame noise the
    scorer already corrects for, and it falls through to GENUINE_SLIPPAGE.
    """
    result = classify(**{**SEAT_253, "basis": 4098.3 - 4085.5667})
    assert result.label == fpc.GENUINE_SLIPPAGE
    assert math.isclose(result.basis_residual_ticks, 0.0, abs_tol=1e-6)


# --------------------------------------------------------------------------------------
# AC — a GENUINE_SLIPPAGE case and an UNCLASSIFIED case
# --------------------------------------------------------------------------------------

def test_genuine_slippage_when_legs_agree_and_offsets_diverge():
    """Both sides took profit, but the entry and exit drifted by *different* amounts."""
    result = classify(**{**SEAT_253, "lv_e": 4085.5667 + 1.0, "lv_x": 4095.5667 + 3.0})
    assert result.label == fpc.GENUINE_SLIPPAGE
    assert result.reason == "not_flip_not_frame"
    assert result.internal_move_divergence_ticks > fpc.DEFAULT_LEG_TOLERANCE_TICKS


def test_genuine_slippage_predicate_agrees_with_the_classifier():
    pair = {**SEAT_253, "lv_e": 4085.5667 + 1.0, "lv_x": 4095.5667 + 3.0}
    assert fpc.is_genuine_slippage(**pair)


def test_partial_leg_resolution_is_slippage_not_unclassified():
    """Spec: UNCLASSIFIED is for ill-formed INPUTS only.

    A well-formed pair where BT hit TP and live exited somewhere off-bracket is not a
    flip (one leg is OTHER) and not a frame offset, so it is `neither of the above and
    otherwise well-formed` — GENUINE_SLIPPAGE. It must never be swept into
    UNCLASSIFIED, which would understate the slippage population the gate scores.
    """
    result = classify(**{**SEAT_588, "lv_x": 7419.5 + 3.0})  # +12 ticks: neither TP nor SL
    assert result.live_leg == fpc.LEG_OTHER
    assert result.label == fpc.GENUINE_SLIPPAGE


def test_both_legs_other_is_still_slippage():
    result = classify(**{**SEAT_588, "bt_x": 7419.0961 + 1.0, "lv_x": 7419.5 + 1.5})
    assert (result.bt_leg, result.live_leg) == (fpc.LEG_OTHER, fpc.LEG_OTHER)
    assert result.label == fpc.GENUINE_SLIPPAGE


def test_unclassified_on_missing_price():
    result = classify(**{**SEAT_588, "lv_x": None})
    assert result.label == fpc.UNCLASSIFIED
    assert result.reason == "missing_or_nonfinite_prices"
    assert result.bt_leg is None and result.bt_move_ticks is None


def test_unclassified_on_nan_and_inf_prices():
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert classify(**{**SEAT_588, "bt_e": bad}).label == fpc.UNCLASSIFIED


def test_unclassified_on_missing_or_nonpositive_geometry():
    for override in ({"tick_size": None}, {"tick_size": 0}, {"tick_size": -0.25},
                     {"sl_ticks": None}, {"sl_ticks": 0}, {"tp_ticks": None}, {"tp_ticks": -1}):
        result = classify(**{**SEAT_588, **override})
        assert result.label == fpc.UNCLASSIFIED, override
        assert result.reason == "invalid_geometry", override


def test_unclassified_on_missing_basis():
    assert classify(**{**SEAT_588, "basis": None}).label == fpc.UNCLASSIFIED


def test_unclassified_on_unusable_direction():
    for bad_dir in (None, 0, "", "sideways", float("nan"), True):
        result = classify(**{**SEAT_588, "bt_dir": bad_dir})
        assert result.label == fpc.UNCLASSIFIED, bad_dir


def test_unclassified_is_emitted_never_coerced_into_slippage():
    """The population-size guarantee: an ill-formed pair is not silently labeled."""
    result = classify(**{**SEAT_588, "tick_size": None})
    assert result.label == fpc.UNCLASSIFIED
    assert result.label != fpc.GENUINE_SLIPPAGE
    assert not fpc.is_genuine_slippage(**{**SEAT_588, "tick_size": None})
    assert fpc.is_unclassified(**{**SEAT_588, "tick_size": None})


def test_well_formed_and_unclassified_are_exact_inverses():
    assert fpc.is_well_formed(**SEAT_588)
    assert not fpc.is_unclassified(**SEAT_588)
    assert not fpc.is_well_formed(**{**SEAT_588, "basis": None})
    assert fpc.is_unclassified(**{**SEAT_588, "basis": None})


# --------------------------------------------------------------------------------------
# AC — the +/-2-tick tolerance boundary, pinned on BOTH sides
# --------------------------------------------------------------------------------------

def test_leg_tolerance_boundary_inside_is_classified():
    """Exactly 2 ticks off TP still resolves to TP (inclusive boundary)."""
    tick, tp, sl = 0.25, 32.0, 31.0
    assert fpc.resolve_leg(tp - 2.0, sl, tp) == fpc.LEG_TP
    assert fpc.resolve_leg(tp + 2.0, sl, tp) == fpc.LEG_TP
    assert fpc.resolve_leg(-sl - 2.0, sl, tp) == fpc.LEG_SL
    assert fpc.resolve_leg(-sl + 2.0, sl, tp) == fpc.LEG_SL
    assert tick  # geometry documented for the reader; not used by resolve_leg


def test_leg_tolerance_boundary_outside_is_not_classified():
    """Just past 2 ticks falls off the bracket to OTHER."""
    tp, sl = 32.0, 31.0
    assert fpc.resolve_leg(tp - 2.001, sl, tp) == fpc.LEG_OTHER
    assert fpc.resolve_leg(tp + 2.001, sl, tp) == fpc.LEG_OTHER
    assert fpc.resolve_leg(-sl - 2.001, sl, tp) == fpc.LEG_OTHER
    assert fpc.resolve_leg(-sl + 2.001, sl, tp) == fpc.LEG_OTHER


def test_flip_survives_a_leg_exactly_two_ticks_off_the_bracket():
    """Seat 588 with live 2 ticks shy of the stop is still a flip."""
    result = classify(**{**SEAT_588, "lv_x": 7419.5 - (31 - 2) * 0.25})
    assert result.live_leg == fpc.LEG_SL
    assert result.label == fpc.BRACKET_FLIP


def test_flip_collapses_when_a_leg_falls_just_outside_tolerance():
    """One tick further out and the leg is OTHER — no flip, so it reads as slippage."""
    result = classify(**{**SEAT_588, "lv_x": 7419.5 - (31 - 2.001) * 0.25})
    assert result.live_leg == fpc.LEG_OTHER
    assert result.label == fpc.GENUINE_SLIPPAGE


def test_frame_offset_boundary_inside_is_classified():
    """Legs whose offsets differ by exactly 2 ticks still read as a frame offset."""
    tick = SEAT_253["tick_size"]
    result = classify(**{**SEAT_253, "lv_x": SEAT_253["lv_x"] + 2 * tick})
    assert math.isclose(
        abs((result.entry_delta_ticks - result.exit_delta_ticks)), 2.0, abs_tol=1e-6
    )
    assert result.label == fpc.FRAME_OFFSET


def test_frame_offset_boundary_outside_is_not_classified():
    """Just past 2 ticks of leg-offset divergence, the translation story fails."""
    tick = SEAT_253["tick_size"]
    result = classify(**{**SEAT_253, "lv_x": SEAT_253["lv_x"] + 2.001 * tick})
    assert result.label == fpc.GENUINE_SLIPPAGE


def test_frame_offset_clauses_one_and_two_are_algebraically_identical():
    """#1255 finding: the spec's clauses 1 and 2 are the SAME statement, not two filters.

    Clause 1 measures `|(lv_e - bt_e) - (lv_x - bt_x)|`; clause 2 measures
    `|bt_move_ticks - live_move_ticks|`. Expanding clause 1 in ticks gives
    `-dir * (live_move - bt_move)`, and `|dir| == 1`, so the two are equal for every
    input. Surfaced by a mutation check: deleting clause 1 broke no test, because
    clause 2 already carries it.

    Consequence for calibration (#1257): FRAME_OFFSET has exactly TWO free parameters
    (`leg_tolerance_ticks`, `band_ticks`), not three. Tuning "the offset clause" and
    "the move clause" separately is not possible.
    """
    for direction in (1, -1):
        for tick in (0.25, 0.1, 0.01, 1.0):
            for bt_e, bt_x, lv_e, lv_x in (
                (5000.0, 5008.0, 5002.0, 5010.0),
                (4085.5667, 4095.5667, 4098.3, 4108.3),
                (7419.0961, 7427.0961, 7419.5, 7411.75),
                (100.0, 97.5, 103.25, 99.0),
            ):
                clause_one = abs((lv_e - bt_e) - (lv_x - bt_x)) / tick
                clause_two = abs(
                    fpc.move_ticks(bt_e, bt_x, direction, tick)
                    - fpc.move_ticks(lv_e, lv_x, direction, tick)
                )
                assert math.isclose(clause_one, clause_two, rel_tol=1e-9, abs_tol=1e-9)


def test_frame_offset_basis_band_boundary_is_strict():
    """Clause 3 uses a STRICT `>`: a residual exactly at the band is not a frame offset.

    Built from binary-exact values (tick 0.25, band 8 -> band*tick == 2.0 exactly) so the
    boundary is probed at true equality rather than at a float-representation artifact.
    """
    tick, tp, sl, band = 0.25, 32.0, 31.0, 8.0
    assert band * tick == 2.0
    geometry = dict(bt_dir=1, tick_size=tick, sl_ticks=sl, tp_ticks=tp, band_ticks=band)
    # Both legs take profit, translated by exactly 2.0 price units (== band * tick).
    pair = dict(bt_e=5000.0, bt_x=5000.0 + tp * tick, lv_e=5002.0, lv_x=5002.0 + tp * tick)

    at_band = fpc.classify_pair(**pair, **geometry, basis=0.0)
    assert at_band.basis_residual_ticks * tick == band * tick
    assert at_band.label == fpc.GENUINE_SLIPPAGE

    just_past = fpc.classify_pair(**pair, **geometry, basis=-0.25)
    assert just_past.label == fpc.FRAME_OFFSET


def test_tolerance_is_configurable_and_defaults_to_two_ticks():
    assert fpc.DEFAULT_LEG_TOLERANCE_TICKS == 2.0
    off_bracket = {**SEAT_588, "lv_x": 7419.5 - (31 - 3) * 0.25}
    assert classify(**off_bracket).label == fpc.GENUINE_SLIPPAGE
    widened = fpc.classify_pair(**off_bracket, leg_tolerance_ticks=4.0)
    assert widened.label == fpc.BRACKET_FLIP


# --------------------------------------------------------------------------------------
# Module contract — purity, closed label set, totality
# --------------------------------------------------------------------------------------

def test_module_imports_no_io_capable_dependencies():
    """`no I/O of any kind` is the module's headline claim — pin it structurally."""
    source = open(os.path.join(_SCRIPTS, "fidelity_pair_classifier.py"), encoding="utf-8").read()
    banned = ("import os", "import sys", "import json", "import sqlalchemy", "import logging",
              "import requests", "import subprocess", "import argparse", "from pathlib",
              "open(", "print(")
    for token in banned:
        assert token not in source, f"classifier must stay pure — found {token!r}"


def test_every_result_carries_a_label_from_the_closed_set():
    cases = [
        SEAT_588, SEAT_253,
        {**SEAT_588, "lv_x": None},
        {**SEAT_588, "lv_x": 7419.5 + 3.0},
        {**SEAT_253, "basis": 4098.3 - 4085.5667},
    ]
    for case in cases:
        assert classify(**case).label in fpc.LABELS


def test_labels_are_mutually_exclusive_for_the_two_worked_fixtures():
    assert classify(**SEAT_588).label == fpc.BRACKET_FLIP
    assert classify(**SEAT_253).label == fpc.FRAME_OFFSET
    assert classify(**SEAT_588).label != classify(**SEAT_253).label


def test_classification_is_frozen():
    result = classify(**SEAT_588)
    try:
        result.label = fpc.GENUINE_SLIPPAGE
    except Exception:
        return
    raise AssertionError("Classification must be immutable")


def test_as_dict_is_json_safe_and_carries_the_label():
    import json as _json  # test-side only; the module under test imports none

    payload = classify(**SEAT_253).as_dict()
    assert payload["label"] == fpc.FRAME_OFFSET
    assert payload["frame_offset_source"] == "contract_frame"
    _json.loads(_json.dumps(payload))


def test_direction_normalizes_the_scorer_dump_tokens():
    assert fpc.normalize_direction("L") == 1.0
    assert fpc.normalize_direction("S") == -1.0
    assert fpc.normalize_direction(1) == 1.0
    assert fpc.normalize_direction(-2.5) == -1.0
    assert fpc.normalize_direction(0) is None
    assert classify(**{**SEAT_588, "bt_dir": "L"}).label == fpc.BRACKET_FLIP


def test_classifier_is_pure_and_repeatable():
    pair = dict(SEAT_588)
    first = classify(**pair)
    second = classify(**pair)
    assert first == second
    assert pair == SEAT_588  # inputs untouched


# --------------------------------------------------------------------------------------
# AC — #1285 MIS_PAIRED: bracket-span-scaled pairing-artifact detection
# --------------------------------------------------------------------------------------

# seat 505 — ES-ish 0.25 tick geometry: sl=45/tp=137 gives a 182-tick span. The
# corpus pair's internal moves were about -52.8t and +144.0t, a 196.8-tick divergence.
SEAT_505_MIS_PAIRED = dict(
    bt_e=5000.0, bt_x=4986.8,
    lv_e=5000.0, lv_x=5036.0,
    bt_dir=1, tick_size=0.25, sl_ticks=45, tp_ticks=137,
    basis=0.0, band_ticks=8.0,
)

# seat 485 — sl=244/tp=40 gives a 284-tick span. Its roughly 206-tick divergence is
# large, but remains geometrically possible for this instrument's own bracket.
SEAT_485_INSIDE_ITS_OWN_BRACKET = dict(
    bt_e=1000.0, bt_x=1000.0,
    lv_e=1000.0, lv_x=1020.6,
    bt_dir=1, tick_size=0.1, sl_ticks=244, tp_ticks=40,
    basis=0.0, band_ticks=8.0,
)


def test_seat_505_shape_is_mis_paired_beyond_its_bracket_span():
    result = classify(**SEAT_505_MIS_PAIRED)
    assert result.label == fpc.MIS_PAIRED
    assert result.reason == "internal_move_divergence_exceeds_bracket_span"
    assert math.isclose(result.bt_move_ticks, -52.8, abs_tol=1e-9)
    assert math.isclose(result.live_move_ticks, 144.0, abs_tol=1e-9)
    assert math.isclose(result.internal_move_divergence_ticks, 196.8, abs_tol=1e-9)
    assert result.mis_pairing_bound_ticks == 182.0
    assert result.diagnostics["bracket_span_ticks"] == 182.0


def test_seat_485_large_divergence_inside_own_bracket_stays_genuine_slippage_not_flat_bound():
    result = classify(**SEAT_485_INSIDE_ITS_OWN_BRACKET)
    assert result.internal_move_divergence_ticks > 200.0
    assert result.internal_move_divergence_ticks < 284.0
    assert result.mis_pairing_bound_ticks == 284.0
    assert result.label == fpc.GENUINE_SLIPPAGE


def test_bracket_flip_outranks_mis_paired_at_the_bracket_span_boundary():
    tick, sl, tp = 0.25, 45.0, 137.0
    result = fpc.classify_pair(
        bt_e=5000.0, bt_x=5000.0 - sl * tick,
        lv_e=5000.0, lv_x=5000.0 + tp * tick,
        bt_dir=1, tick_size=tick, sl_ticks=sl, tp_ticks=tp, basis=0.0, band_ticks=8.0,
    )
    assert result.internal_move_divergence_ticks == result.mis_pairing_bound_ticks == sl + tp
    assert result.label == fpc.BRACKET_FLIP


def test_divergence_exactly_at_bracket_span_stays_genuine_slippage():
    """The strict `>` preserves equality; this is also the #1285 mutation sentinel."""
    result = fpc.classify_pair(
        bt_e=5000.0, bt_x=5000.0,
        lv_e=5000.0, lv_x=5000.0 + 182.0 * 0.25,
        bt_dir=1, tick_size=0.25, sl_ticks=45.0, tp_ticks=137.0,
        basis=0.0, band_ticks=8.0,
    )
    assert result.internal_move_divergence_ticks == result.mis_pairing_bound_ticks == 182.0
    assert result.label == fpc.GENUINE_SLIPPAGE


def test_frame_offset_never_reaches_mis_paired_label_and_bounds_its_internal_divergence():
    """FRAME_OFFSET clause 2 bounds divergence by leg tolerance before this branch."""
    for direction in (1, -1):
        for move_delta in (-2.0, -1.0, 0.0, 1.0, 2.0):
            tick = 0.25
            result = fpc.classify_pair(
                bt_e=5000.0, bt_x=5008.0,
                lv_e=5004.0, lv_x=5012.0 + move_delta * tick,
                bt_dir=direction, tick_size=tick, sl_ticks=31.0, tp_ticks=32.0,
                basis=0.0, band_ticks=8.0,
            )
            assert result.label == fpc.FRAME_OFFSET
            assert result.internal_move_divergence_ticks <= result.tolerance_ticks
            assert result.label != fpc.MIS_PAIRED


def test_mis_pairing_multiplier_zero_and_large_endpoints():
    non_flip_non_frame_pairs = (
        SEAT_485_INSIDE_ITS_OWN_BRACKET,
        {
            "bt_e": 5000.0, "bt_x": 5000.0,
            "lv_e": 5000.0, "lv_x": 5001.25,
            "bt_dir": 1, "tick_size": 0.25, "sl_ticks": 10.0, "tp_ticks": 10.0,
            "basis": 0.0, "band_ticks": 8.0,
        },
    )
    for pair in non_flip_non_frame_pairs:
        assert classify(**pair).label == fpc.GENUINE_SLIPPAGE
        assert classify(**pair, mis_pairing_divergence_mult=0.0).label == fpc.MIS_PAIRED
        assert classify(**pair, mis_pairing_divergence_mult=1_000_000.0).label == fpc.GENUINE_SLIPPAGE


def test_invalid_mis_pairing_multiplier_is_unclassified_and_predicate_agrees():
    for mult in (float("nan"), -1.0):
        result = classify(**SEAT_505_MIS_PAIRED, mis_pairing_divergence_mult=mult)
        assert result.label == fpc.UNCLASSIFIED
        assert result.reason == "invalid_mis_pairing_mult"
        assert fpc.is_unclassified(**SEAT_505_MIS_PAIRED, mis_pairing_divergence_mult=mult)


def test_classify_pair_eleven_existing_positional_args_remains_compatible():
    pair = SEAT_485_INSIDE_ITS_OWN_BRACKET
    existing_args = tuple(pair[key] for key in (
        "bt_e", "bt_x", "lv_e", "lv_x", "bt_dir", "tick_size", "sl_ticks", "tp_ticks",
        "basis", "band_ticks",
    )) + (fpc.DEFAULT_LEG_TOLERANCE_TICKS,)
    assert len(existing_args) == 11
    assert fpc.classify_pair(*existing_args).label == fpc.GENUINE_SLIPPAGE


def test_labels_are_the_closed_five_tuple_and_all_results_belong_to_it():
    assert fpc.LABELS == (
        fpc.BRACKET_FLIP, fpc.FRAME_OFFSET, fpc.MIS_PAIRED,
        fpc.GENUINE_SLIPPAGE, fpc.UNCLASSIFIED,
    )
    for pair in (SEAT_588, SEAT_253, SEAT_505_MIS_PAIRED, SEAT_485_INSIDE_ITS_OWN_BRACKET):
        result = classify(**pair)
        assert result.label in fpc.LABELS
        assert result.mis_pairing_bound_ticks is not None
        assert result.mis_pairing_divergence_mult == fpc.DEFAULT_MIS_PAIRING_DIVERGENCE_MULT


def test_mis_paired_predicate_agrees_with_classifier_outside_flip_and_frame_offset():
    for pair in (
        SEAT_505_MIS_PAIRED,
        SEAT_485_INSIDE_ITS_OWN_BRACKET,
        {
            "bt_e": 5000.0, "bt_x": 5000.0,
            "lv_e": 5000.0, "lv_x": 5045.5,
            "bt_dir": 1, "tick_size": 0.25, "sl_ticks": 45.0, "tp_ticks": 137.0,
            "basis": 0.0, "band_ticks": 8.0,
        },
    ):
        result = classify(**pair)
        assert result.label not in (fpc.BRACKET_FLIP, fpc.FRAME_OFFSET)
        assert fpc.is_mis_paired(
            result.bt_move_ticks, result.live_move_ticks,
            pair["sl_ticks"], pair["tp_ticks"],
        ) == (result.label == fpc.MIS_PAIRED)
