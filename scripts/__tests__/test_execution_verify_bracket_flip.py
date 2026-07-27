"""#1248 (M1) — bracket-outcome flips classified out of the fill-delta accumulators.

The exit fill-delta conflated FILL-PRICE SLIPPAGE (live exit vs backtest exit for the same exit
event — what the gate intends to measure) with BRACKET-OUTCOME DIVERGENCE (live and backtest
resolving opposite legs of the same bracket). The second is structural: a flip ALWAYS produces
|exit delta| ~ tp_ticks + sl_ticks, so every seat whose bracket sums above the 32-tick tail
threshold breached on EVERY flip regardless of fill quality.

These tests pin the classifier against the real seat-588 row (which must classify as a flip, to
the tick), against genuine slippage (which must not), against the seat-253 FRAME_OFFSET shape
(both sides hit TP — not a flip), and against the fail-safe paths: missing bracket parameters are
COUNTED, not silently read as "not a flip and therefore fine", and the flag OFF leaves every
accumulator byte-identical to before.

Run under the engine venv (execution_verify imports src.* lazily):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_execution_verify_bracket_flip.py -q
"""
import datetime
import importlib.util
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "ev", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

# ── Seat 588: Cosmic Condor-ff5b, ES trend_mtf ────────────────────────────────
ES_TICK = 0.25
ES_SL = 31.0
ES_TP = 32.0
BAND = 8

# The exact row from #1244/#1248, session 2026-06-26. Entry delta 0.0 — the fill is PERFECT.
# BT 7419.0961 -> 7427.0961 = +8.00pts = +32t = exactly tp_ticks  (backtest hit take-profit)
# live 7419.5  -> 7411.75   = -7.75pts = -31t = exactly -sl_ticks (live hit stop-loss)
# The 63-tick "exit slippage" is just 32 + 31, the bracket round-trip.
SEAT588_BT_ENTRY, SEAT588_BT_EXIT = 7419.0961, 7427.0961
SEAT588_LV_ENTRY, SEAT588_LV_EXIT = 7419.5, 7411.75

# ── Seat 253: Alpha Avenger-40dc, GC orb — the FRAME_OFFSET shape (#1249/M2) ──
GC_TICK = 0.1
GC_SL = 52.0
GC_TP = 100.0
# Both sides moved +10.00 = exactly tp_ticks(100): both hit TAKE-PROFIT. The legs are offset by
# the same $12.73 (a contract-month frame), so this is NOT a flip and M1 must not claim it.
SEAT253_BT_ENTRY, SEAT253_BT_EXIT = 4085.5667, 4095.5667
SEAT253_LV_ENTRY, SEAT253_LV_EXIT = 4098.3, 4108.3


def _pair(action, t_bt, bt_entry, live_entry, bt_exit, live_exit):
    return {
        "bt_trade": {"action": action, "size": 1, "entry_price": bt_entry,
                     "exit_price": bt_exit, "entry_time_s": float(t_bt)},
        "live_trade": {"action": action, "size": 1, "entry_price": live_entry,
                       "exit_price": live_exit, "opened_at_s": float(t_bt) + 5.0},
    }


def _run(pairs, tick=ES_TICK, sl=ES_SL, tp=ES_TP, exclusion=False, min_matched=None):
    session = {
        "session_date": datetime.date(2026, 6, 26),
        "pairs": pairs,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "session_bars": [100.0, 101.0, 100.5, 102.0],
    }
    return ev.accumulate_window(
        [session], BAND, tick, 120, False,
        min_matched=(len(pairs) if min_matched is None else min_matched),
        expected_lag_secs=900.0,
        # No lag series and next_bar_open => the adjusted model coincides with raw, so these
        # tests isolate the FLIP behaviour from the #1166/#1168 two-model machinery.
        lag_price_move_fn=None, entry_timing_mode="next_bar_open", lag_aware=False,
        sl_ticks=sl, tp_ticks=tp, bracket_flip_exclusion=exclusion,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# 1. The classifier itself — the load-bearing fixtures
# ═══════════════════════════════════════════════════════════════════════════════

def test_seat588_row_classifies_as_bracket_flip():
    """The real seat-588 pair: perfect entry fill, opposite bracket legs resolved."""
    got = ev.classify_bracket_flip(
        SEAT588_BT_ENTRY, SEAT588_BT_EXIT, SEAT588_LV_ENTRY, SEAT588_LV_EXIT,
        1.0, ES_TICK, ES_SL, ES_TP)
    assert got["classifiable"] is True
    assert got["bt_leg"] == "TP"      # +32t == tp_ticks, exact
    assert got["live_leg"] == "SL"    # -31t == -sl_ticks, exact
    assert got["flip"] is True
    assert got["direction"] == "bt_tp_live_sl"


def test_genuine_slippage_is_not_a_flip():
    """Same bracket, same leg on both sides, live exit slipped 4 ticks worse. Not a flip —
    this is exactly the population the fill-delta gate is supposed to keep measuring."""
    got = ev.classify_bracket_flip(
        7419.0961, 7427.0961, 7419.5, 7427.25, 1.0, ES_TICK, ES_SL, ES_TP)
    assert got["classifiable"] is True
    assert got["bt_leg"] == "TP"
    assert got["live_leg"] == "TP"    # +31t, one tick inside the ±2t rounding tolerance
    assert got["flip"] is False


def test_frame_offset_pair_is_not_a_flip():
    """Seat 253's FRAME_OFFSET row: both sides hit TAKE-PROFIT at exactly +100 ticks on frames
    $12.73 apart. M1 must leave this to #1249/M2 rather than claiming it."""
    got = ev.classify_bracket_flip(
        SEAT253_BT_ENTRY, SEAT253_BT_EXIT, SEAT253_LV_ENTRY, SEAT253_LV_EXIT,
        1.0, GC_TICK, GC_SL, GC_TP)
    assert got["classifiable"] is True
    assert got["bt_leg"] == "TP" and got["live_leg"] == "TP"
    assert got["flip"] is False


def test_short_side_flip_uses_trade_direction():
    """A SHORT that hit TP in the backtest and SL live. Moves are signed in the TRADE's
    direction, so the classifier must invert with bt_dir rather than with raw price order."""
    # short: BT 7419.0961 -> 7411.0961 (price DOWN 8.00 = +32t in trade direction) = TP
    #        live 7419.5   -> 7427.25   (price UP  7.75 = -31t in trade direction) = SL
    got = ev.classify_bracket_flip(
        7419.0961, 7411.0961, 7419.5, 7427.25, -1.0, ES_TICK, ES_SL, ES_TP)
    assert got["flip"] is True and got["direction"] == "bt_tp_live_sl"


def test_flip_classification_is_basis_and_frame_independent():
    """Shifting BOTH live legs by an arbitrary frame offset must not change the verdict —
    each side's move is computed inside its own frame, so basis/contract-month offsets cancel."""
    base = ev.classify_bracket_flip(
        SEAT588_BT_ENTRY, SEAT588_BT_EXIT, SEAT588_LV_ENTRY, SEAT588_LV_EXIT,
        1.0, ES_TICK, ES_SL, ES_TP)
    shifted = ev.classify_bracket_flip(
        SEAT588_BT_ENTRY, SEAT588_BT_EXIT, SEAT588_LV_ENTRY + 41.75, SEAT588_LV_EXIT + 41.75,
        1.0, ES_TICK, ES_SL, ES_TP)
    assert base["flip"] is True and shifted["flip"] is True
    assert base["direction"] == shifted["direction"]


def test_missing_bracket_parameters_is_a_no_op_not_a_pass():
    """Absent sl_ticks/tp_ticks must return NOT-classifiable — never 'not a flip, therefore
    fine'. The accumulator counts these separately (see the accumulator test below)."""
    for sl, tp in ((None, ES_TP), (ES_SL, None), (None, None)):
        got = ev.classify_bracket_flip(
            SEAT588_BT_ENTRY, SEAT588_BT_EXIT, SEAT588_LV_ENTRY, SEAT588_LV_EXIT,
            1.0, ES_TICK, sl, tp)
        assert got["classifiable"] is False
        assert got["flip"] is False


def test_non_bracket_exit_is_other_and_never_flips():
    """A session-close flatten resolves neither leg — OTHER on one side is never a flip, even
    when the other side hit a bracket."""
    got = ev.classify_bracket_flip(
        7419.0961, 7427.0961, 7419.5, 7421.0, 1.0, ES_TICK, ES_SL, ES_TP)
    assert got["bt_leg"] == "TP" and got["live_leg"] == "OTHER"
    assert got["flip"] is False


# ═══════════════════════════════════════════════════════════════════════════════
# 2. accumulate_window — counting, exclusion, and the flag-OFF no-op
# ═══════════════════════════════════════════════════════════════════════════════

def _seat588_like_window():
    """20 pairs: 18 clean same-leg TP round-trips (entry+exit deltas 0) + 2 real flips.

    matched=20 clears the #1178 tail floor so the tail guard is live, and the p95 (linear-
    interpolated, k = 0.95 x 19 = 18.05) lands on the two flips at indices 18/19 — the same
    shape as seat 588's real window, where 3 flips out of 73 drove exit p95 to 44.0."""
    pairs = [_pair("Buy", 1000.0 + i, SEAT588_BT_ENTRY, SEAT588_BT_ENTRY,
                   SEAT588_BT_EXIT, SEAT588_BT_EXIT) for i in range(18)]
    pairs.append(_pair("Buy", 2000.0, SEAT588_BT_ENTRY, SEAT588_LV_ENTRY,
                       SEAT588_BT_EXIT, SEAT588_LV_EXIT))
    pairs.append(_pair("Buy", 2100.0, SEAT588_BT_ENTRY, SEAT588_LV_ENTRY,
                       SEAT588_BT_EXIT, SEAT588_LV_EXIT))
    return pairs


def test_flip_counted_and_excluded_when_flag_on():
    acc = _run(_seat588_like_window(), exclusion=True)
    assert acc["bracket_flip_count"] == 2
    assert acc["bracket_flip_bt_tp_live_sl"] == 2
    assert acc["bracket_flip_bt_sl_live_tp"] == 0
    assert acc["bracket_flip_candidate_pairs"] == 20
    assert abs(acc["bracket_flip_rate"] - 0.10) < 1e-9
    assert acc["bracket_flip_direction_skew"] == 1.0
    assert acc["bracket_flip_unclassifiable_pairs"] == 0
    assert acc["bracket_flip_excluded"] is True
    # The flips are gone from the fill-delta accumulators (all 18 remaining pairs are clean)...
    assert acc["n_scored_pairs"] == 18
    assert abs(acc["exit_fill_delta_p95_ticks"]) < 1e-9
    assert abs(acc["exit_fill_delta_p95_ticks_raw"]) < 1e-9
    assert abs(acc["exit_fill_delta_p95_ticks_adj"]) < 1e-9
    # ...but it is still a MATCHED trade. Exclusion is about fill-delta evidence only.
    assert acc["matched"] == 20


def test_flag_off_leaves_accumulators_untouched_but_still_counts():
    acc = _run(_seat588_like_window(), exclusion=False)
    assert acc["bracket_flip_count"] == 2
    assert acc["bracket_flip_excluded"] is False
    # The flips are still scored — this is today's behaviour, byte-identical.
    assert acc["n_scored_pairs"] == 20
    assert acc["matched"] == 20
    # And they manufacture the ~63-tick tail that #1248 is about: sl+tp = 31+32.
    assert acc["exit_fill_delta_p95_ticks"] > 32.0


def test_exclusion_drops_the_tail_below_the_guard_threshold():
    """The load-bearing end-to-end claim: the same window fails the tail guard with the flip
    scored and passes it with the flip classified out — with the fills unchanged."""
    tail_threshold = ev.DEFAULT_FILL_DELTA_TAIL_MULT * ev.DEFAULT_MAX_FILL_DELTA_TICKS  # 32.0
    before = _run(_seat588_like_window(), exclusion=False)
    after = _run(_seat588_like_window(), exclusion=True)
    assert before["exit_fill_delta_p95_ticks"] > tail_threshold
    assert after["exit_fill_delta_p95_ticks"] < tail_threshold


def test_unclassifiable_pairs_are_counted_not_silently_passed():
    acc = _run(_seat588_like_window(), sl=None, tp=None, exclusion=True)
    assert acc["bracket_flip_unclassifiable_pairs"] == 20
    assert acc["bracket_flip_count"] == 0
    # No bracket geometry => the classifier is a no-op => the pair is still scored as today.
    assert acc["n_scored_pairs"] == 20
    assert acc["exit_fill_delta_p95_ticks"] > 32.0


def test_direction_split_records_both_directions():
    """One flip each way => skew 0.5 (perfectly symmetric = ordinary strategy variance)."""
    pairs = [_pair("Buy", 1000.0 + i, SEAT588_BT_ENTRY, SEAT588_BT_ENTRY,
                   SEAT588_BT_EXIT, SEAT588_BT_EXIT) for i in range(18)]
    # BT hit TP, live hit SL (the real seat-588 row).
    pairs.append(_pair("Buy", 2000.0, SEAT588_BT_ENTRY, SEAT588_LV_ENTRY,
                       SEAT588_BT_EXIT, SEAT588_LV_EXIT))
    # BT hit SL, live hit TP (the mirror).
    pairs.append(_pair("Buy", 2100.0, SEAT588_BT_ENTRY, SEAT588_BT_ENTRY,
                       SEAT588_BT_ENTRY - 7.75, SEAT588_BT_ENTRY + 8.0))
    acc = _run(pairs, exclusion=True)
    assert acc["bracket_flip_count"] == 2
    assert acc["bracket_flip_bt_tp_live_sl"] == 1
    assert acc["bracket_flip_bt_sl_live_tp"] == 1
    assert abs(acc["bracket_flip_direction_skew"] - 0.5) < 1e-9


# ═══════════════════════════════════════════════════════════════════════════════
# 3. decide_execution_verdict — reason strings and the asymmetry gate
# ═══════════════════════════════════════════════════════════════════════════════

def _verdict(**kw):
    base = dict(
        t0=0, t1=25, t2=0, matched=25, regimes=2, sessions=3, roll_intersected=False,
        pnl_gap=0.0, min_matched=10, t1_rate_threshold=0.0, min_regimes=1, min_sessions=1,
        coverage=1.0, coverage_min=0.0, unmatched_live=0, unmatched_live_rate_max=1.0,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=0.0, exit_fill_delta_p95_ticks=0.0,
    )
    base.update(kw)
    return ev.decide_execution_verdict(**base)


def test_flip_summary_rides_into_the_verified_reason_string():
    """A seat that graduates BECAUSE flips were excluded must say so on the line that
    graduates it, or the exclusion is an invisible loosening of a promotion gate."""
    status, reason = _verdict(bracket_flip_count=3, bracket_flip_rate=0.05,
                              bracket_flip_bt_tp_live_sl=2, bracket_flip_bt_sl_live_tp=1,
                              bracket_flip_direction_skew=0.667, bracket_flip_excluded=True)
    assert status == "execution_verified"
    assert "bracket_flips 3" in reason
    assert "TP->SL 2/SL->TP 1" in reason
    assert "excluded" in reason


def test_flip_summary_rides_into_the_tail_breach_reason_string():
    status, reason = _verdict(exit_fill_delta_p95_ticks=44.0,
                              bracket_flip_count=0, bracket_flip_rate=0.0)
    assert status == "exec_failed"
    assert "p95" in reason and "bracket_flips 0" in reason and "not excluded" in reason


def test_asymmetry_gate_is_inert_by_default():
    """No threshold => diagnostic only. #1246's labeled set has to supply the number; the
    default MUST NOT be an invented one."""
    assert ev.DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX is None
    status, _ = _verdict(bracket_flip_count=40, bracket_flip_rate=0.5,
                         bracket_flip_bt_tp_live_sl=40, bracket_flip_bt_sl_live_tp=0,
                         bracket_flip_direction_skew=1.0, bracket_flip_excluded=True)
    assert status == "execution_verified"


def test_asymmetry_gate_fails_a_one_sided_seat_once_calibrated():
    status, reason = _verdict(bracket_flip_count=40, bracket_flip_rate=0.5,
                              bracket_flip_bt_tp_live_sl=38, bracket_flip_bt_sl_live_tp=2,
                              bracket_flip_direction_skew=0.95, bracket_flip_excluded=True,
                              bracket_flip_asymmetry_max=0.8)
    assert status == "exec_failed"
    assert "direction skew" in reason
    assert "live hitting STOPS where backtest hits TARGETS" in reason


def test_asymmetry_gate_passes_a_symmetric_seat_once_calibrated():
    status, _ = _verdict(bracket_flip_count=40, bracket_flip_rate=0.5,
                         bracket_flip_bt_tp_live_sl=21, bracket_flip_bt_sl_live_tp=19,
                         bracket_flip_direction_skew=0.525, bracket_flip_excluded=True,
                         bracket_flip_asymmetry_max=0.8)
    assert status == "execution_verified"


def test_asymmetry_gate_respects_the_small_n_floor():
    """3 flips split 3-0 is skew 1.0 but is not evidence of anything."""
    status, _ = _verdict(bracket_flip_count=3, bracket_flip_rate=0.05,
                         bracket_flip_bt_tp_live_sl=3, bracket_flip_bt_sl_live_tp=0,
                         bracket_flip_direction_skew=1.0, bracket_flip_excluded=True,
                         bracket_flip_asymmetry_max=0.8)
    assert status == "execution_verified"


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Projection integrity — the gotcha that "cost a full #1244 run"
# ═══════════════════════════════════════════════════════════════════════════════

def test_every_flip_key_is_produced_by_the_accumulator():
    """Both downstream projections copy BRACKET_FLIP_RESULT_KEYS verbatim, so a key named there
    but never produced here would arrive as None at the print site and in the report."""
    acc = _run(_seat588_like_window(), exclusion=True)
    for key in ev.BRACKET_FLIP_RESULT_KEYS:
        assert key in acc, f"{key} declared in BRACKET_FLIP_RESULT_KEYS but not in the accumulator"
