"""#1523 — bracket-OUTCOME divergence wider than #1248's flip corner.

`classify_bracket_flip` documents its job as removing "live and backtest resolving opposite legs
of the same bracket" from a fill-PRICE gate, but its predicate requires BOTH sides in {TP, SL}.
Measured over the whole production bench (1,094 scored pairs, 2026-08-09) that corner is 30 pairs
while the population it misses is 322:

    bt_leg/live_leg    n     median exit delta   sign
    TP/TP            427            -0.00        10% negative
    SL/SL            109            -1.00        85% negative
    OTHER/OTHER      132            +0.19        49% negative
    OTHER/SL         293            -5.95       100% negative   <- missed
    OTHER/TP          29          -424.28       100% negative   <- missed
    TP/SL             25          +153.00         0% negative   <- flip
    SL/TP              5          -125.90       100% negative   <- flip

The asymmetry these tests pin is WHICH SIDE pinned the leg. With the anchored exit model the
delta is `bt_move - live_move`; when LIVE pins a leg its move is a constant, so the sign reports
where the BACKTEST landed and nothing about the live fill. When the BACKTEST pins the leg and
live does not, the same delta is a genuine measurement of the live exit — which is exactly how an
adverse stop fill presents — so those pairs must stay scored.

The fixtures below are the real production shape from seat 787 (NQ stoch_pop): live stop exits
cluster on the exact stop distance while the backtest's exit on the SAME trades always overshoots
it, which is the backtest's stop-fill model being pessimistic, not a live fill defect.

Run under the engine venv (execution_verify imports src.* lazily):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_execution_verify_bracket_divergence.py -q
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
    "ev_div", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

# ── Seat 787 shape: NQ, tick 0.25, stop 59 ticks (14.75 pts), target 100 ticks ────────────
NQ_TICK = 0.25
NQ_SL = 59.0
NQ_TP = 100.0
BAND = 8

ENTRY = 29500.0                       # both sides fill the entry exactly -> basis 0, entry delta 0
SL_EXIT_LONG = ENTRY - NQ_SL * NQ_TICK          # 29485.25 — live's stop, to the tick
TP_EXIT_LONG = ENTRY + NQ_TP * NQ_TICK          # 29525.00 — live's target, to the tick
# The backtest's stop exit on the SAME trade, 5.8 ticks BEYOND the stop (seat 787 measured
# -19.70..-15.50 against a live -15.00..-14.30). Outside the ±2t leg tolerance -> bt_leg OTHER.
BT_OVERSHOOT_EXIT_LONG = ENTRY - (NQ_SL + 5.8) * NQ_TICK


def _pair(action, t_bt, bt_entry, live_entry, bt_exit, live_exit):
    return {
        "bt_trade": {"action": action, "size": 1, "entry_price": bt_entry,
                     "exit_price": bt_exit, "entry_time_s": float(t_bt)},
        "live_trade": {"action": action, "size": 1, "entry_price": live_entry,
                       "exit_price": live_exit, "opened_at_s": float(t_bt) + 5.0},
    }


def _classify(bt_exit, live_exit, *, bt_entry=ENTRY, live_entry=ENTRY, direction=1.0):
    return ev.classify_bracket_flip(bt_entry, bt_exit, live_entry, live_exit,
                                    direction, NQ_TICK, NQ_SL, NQ_TP)


def _run(pairs, *, flip_exclusion=False, divergence_exclusion=False, min_matched=None):
    session = {
        "session_date": datetime.date(2026, 8, 6),
        "pairs": pairs,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "session_bars": [100.0, 101.0, 100.5, 102.0],
    }
    return ev.accumulate_window(
        sessions=[session],
        band_ticks=BAND,
        tick_size=NQ_TICK,
        timing_tol_secs=120,
        roll_intersected=False,
        min_matched=(len(pairs) if min_matched is None else min_matched),
        sl_ticks=NQ_SL,
        tp_ticks=NQ_TP,
        bracket_flip_exclusion=flip_exclusion,
        bracket_divergence_exclusion=divergence_exclusion,
    )


def _verdict(**overrides):
    """Same shape as #1393's helper — everything the verdict needs, gates otherwise inert."""
    values = dict(
        t0=0, t1=10, t2=0, matched=10, regimes=2, sessions=3,
        roll_intersected=False, pnl_gap=None, min_matched=10,
        t1_rate_threshold=0.9, min_regimes=2, min_sessions=3,
        median_entry_fill_delta_ticks=0.0,
        median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=0.0,
        exit_fill_delta_p95_ticks=0.0,
        fill_delta_median_min_matched=10,
    )
    values.update(overrides)
    return ev.decide_execution_verdict(**values)


def _overshoot_pairs(n, t0=1786024200.0):
    """n copies of the production OTHER/SL shape: live stops out exactly, backtest overshoots."""
    return [_pair("Buy", t0 + 600.0 * i, ENTRY, ENTRY, BT_OVERSHOOT_EXIT_LONG, SL_EXIT_LONG)
            for i in range(n)]


# ═══════════════════════════════════════════════════════════════════════════════
# 1. The classifier — which side pinned the leg is the whole question
# ═══════════════════════════════════════════════════════════════════════════════

def test_backtest_overshoots_the_live_stop_is_divergent_not_a_flip():
    """The 293-pair production population: live pinned SL, the backtest resolved neither leg."""
    got = _classify(BT_OVERSHOOT_EXIT_LONG, SL_EXIT_LONG)
    assert got["classifiable"] is True
    assert got["bt_leg"] == "OTHER"
    assert got["live_leg"] == "SL"
    assert got["flip"] is False          # #1248's predicate cannot see this
    assert got["divergent"] is True      # #1523's can


def test_live_take_profit_against_a_non_bracket_backtest_exit_is_divergent():
    """The 29-pair OTHER/TP population: live rode to target, the backtest exited elsewhere."""
    got = _classify(ENTRY - 40.0, TP_EXIT_LONG)
    assert got["bt_leg"] == "OTHER" and got["live_leg"] == "TP"
    assert got["flip"] is False and got["divergent"] is True


def test_flip_is_a_subset_of_divergent():
    """bt hit TP, live hit SL. Still a flip, and necessarily also divergent."""
    got = _classify(TP_EXIT_LONG, SL_EXIT_LONG)
    assert got["bt_leg"] == "TP" and got["live_leg"] == "SL"
    assert got["flip"] is True
    assert got["divergent"] is True
    assert got["direction"] == "bt_tp_live_sl"


def test_same_leg_pairs_are_not_divergent():
    """TP/TP and SL/SL measure fill price against the SAME exit event — the gate's actual job."""
    both_tp = _classify(TP_EXIT_LONG, TP_EXIT_LONG + 0.25)   # 1 tick, inside the ±2t tolerance
    both_sl = _classify(SL_EXIT_LONG, SL_EXIT_LONG - 0.25)
    assert both_tp["live_leg"] == "TP" and both_tp["divergent"] is False
    assert both_sl["live_leg"] == "SL" and both_sl["divergent"] is False


def test_neither_side_pinned_a_leg_is_not_divergent():
    """OTHER/OTHER: no bracket leg resolved on either side, and the measured distribution is
    symmetric (median +0.19t, 49% negative). Nothing says the two exits fired on different
    triggers, so it stays scored."""
    got = _classify(ENTRY - 5.0, ENTRY - 5.5)
    assert got["bt_leg"] == "OTHER" and got["live_leg"] == "OTHER"
    assert got["divergent"] is False


def test_adverse_live_stop_fill_is_NOT_divergent():
    """THE protection this narrowing must not drop. The backtest stopped out exactly; the live
    stop filled 10 ticks WORSE. live_leg is OTHER only because the slippage pushed it outside the
    leg tolerance — but here the BACKTEST is the constant, so the delta is a real measurement of
    the live exit. Excluding it would blind the gate to adverse stop slippage, which is the one
    thing it exists to catch."""
    got = _classify(SL_EXIT_LONG, SL_EXIT_LONG - 10.0 * NQ_TICK)
    assert got["bt_leg"] == "SL" and got["live_leg"] == "OTHER"
    assert got["divergent"] is False


def test_short_side_uses_trade_direction():
    """A SHORT whose live side pinned the stop and whose backtest overshot it. Moves are signed
    in the TRADE's direction, so the divergence verdict must invert with bt_dir too."""
    got = _classify(ENTRY + (NQ_SL + 5.8) * NQ_TICK, ENTRY + NQ_SL * NQ_TICK, direction=-1.0)
    assert got["bt_leg"] == "OTHER" and got["live_leg"] == "SL"
    assert got["divergent"] is True


def test_unclassifiable_pair_is_never_divergent():
    """No bracket geometry -> not classifiable -> `divergent` must be False, never a silent
    exclusion of a pair the classifier could not judge."""
    got = ev.classify_bracket_flip(ENTRY, SL_EXIT_LONG, ENTRY, SL_EXIT_LONG,
                                   1.0, NQ_TICK, None, None)
    assert got["classifiable"] is False
    assert got["divergent"] is False
    assert got["flip"] is False


def test_divergence_is_frame_and_basis_independent():
    """Shifting BOTH live legs by an arbitrary frame offset must not change the verdict — each
    side's move is computed inside its own frame, so basis/contract-month offsets cancel."""
    base = _classify(BT_OVERSHOOT_EXIT_LONG, SL_EXIT_LONG)
    shifted = ev.classify_bracket_flip(
        ENTRY, BT_OVERSHOOT_EXIT_LONG, ENTRY + 137.25, SL_EXIT_LONG + 137.25,
        1.0, NQ_TICK, NQ_SL, NQ_TP)
    assert base["divergent"] is True and shifted["divergent"] is True
    assert base["live_leg"] == shifted["live_leg"] == "SL"


# ═══════════════════════════════════════════════════════════════════════════════
# 2. The accumulator — counted on both paths, excluded only behind its own flag
# ═══════════════════════════════════════════════════════════════════════════════

def test_divergence_counted_but_scored_when_both_flags_are_off():
    """Default production path. The counts must be recorded so one nightly cycle measures the
    class, and every pair must still reach the accumulators byte-identically to before."""
    acc = _run(_overshoot_pairs(10))
    assert acc["bracket_divergent_count"] == 10
    assert acc["bracket_divergent_live_leg_only"] == 10
    assert acc["bracket_flip_count"] == 0
    assert acc["bracket_divergent_rate"] == 1.0
    assert acc["bracket_divergence_excluded"] is False
    assert acc["n_scored_pairs"] == 10                      # nothing removed
    # -5.8 ticks: favourable, and the exact production median shape (-5.95 over 293 pairs).
    assert acc["median_exit_fill_delta_ticks"] < -5.0


def test_divergence_exclusion_removes_them_from_every_accumulator():
    """With the flag ON the divergent pairs leave all six delta lists, and the counts survive."""
    acc = _run(_overshoot_pairs(10), divergence_exclusion=True, min_matched=10)
    assert acc["bracket_divergent_count"] == 10             # still measured
    assert acc["bracket_divergence_excluded"] is True
    assert acc["n_scored_pairs"] == 0
    assert acc["median_exit_fill_delta_ticks"] is None
    assert acc["median_exit_fill_delta_ticks_raw"] is None
    assert acc["median_exit_fill_delta_ticks_adj"] is None
    assert acc["entry_fill_delta_p95_ticks"] is None
    assert acc["exit_fill_delta_p95_ticks"] is None
    # The pairs remain REAL matched trades — only their fill-delta evidence is dropped.
    assert acc["matched"] == 10


def test_flip_exclusion_alone_still_removes_only_flips():
    """Regression guard on the #1248 lever: --bracket-flip-exclusion must keep its exact prior
    meaning. Six OTHER/SL pairs plus one true flip; the flip flag may remove only the flip."""
    pairs = _overshoot_pairs(6) + [
        _pair("Buy", 1786031000.0, ENTRY, ENTRY, TP_EXIT_LONG, SL_EXIT_LONG)]
    acc = _run(pairs, flip_exclusion=True, min_matched=7)
    assert acc["bracket_flip_count"] == 1
    assert acc["bracket_divergent_count"] == 7              # flips are a subset
    assert acc["bracket_divergent_live_leg_only"] == 6
    assert acc["n_scored_pairs"] == 6                       # only the flip left
    assert acc["bracket_divergence_excluded"] is False


def test_divergence_exclusion_subsumes_the_flip_exclusion():
    """Divergent ⊇ flip, so the wider flag removes the flip too — with the flip flag off."""
    pairs = _overshoot_pairs(6) + [
        _pair("Buy", 1786031000.0, ENTRY, ENTRY, TP_EXIT_LONG, SL_EXIT_LONG)]
    acc = _run(pairs, divergence_exclusion=True, min_matched=7)
    assert acc["bracket_flip_count"] == 1
    assert acc["n_scored_pairs"] == 0


def test_adverse_live_stop_fills_survive_the_exclusion():
    """The differential this narrowing has to pass: a seat whose live stops fill 10 ticks WORSE
    than the modeled stop must still be measured — and still breach — with the flag ON."""
    pairs = [_pair("Buy", 1786024200.0 + 600.0 * i, ENTRY, ENTRY,
                   SL_EXIT_LONG, SL_EXIT_LONG - 10.0 * NQ_TICK) for i in range(10)]
    acc = _run(pairs, divergence_exclusion=True, min_matched=10)
    assert acc["bracket_divergent_count"] == 0
    assert acc["n_scored_pairs"] == 10                      # nothing was excluded
    assert acc["median_exit_fill_delta_ticks"] == 10.0      # +10t adverse, above the 8t band
    status, reason = _verdict(
        t1=acc["t1"], t2=acc["t2"], matched=acc["matched"],
        median_exit_fill_delta_ticks=acc["median_exit_fill_delta_ticks"],
        median_entry_fill_delta_ticks=acc["median_entry_fill_delta_ticks"])
    assert status == "exec_failed"
    assert "adverse" in reason


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Reporting — the count reaches the reason string on both paths
# ═══════════════════════════════════════════════════════════════════════════════

def test_reason_string_carries_the_divergence_summary():
    status, reason = _verdict(
        median_exit_fill_delta_ticks=-12.0,
        bracket_flip_count=0,
        bracket_divergent_count=7,
        bracket_divergent_rate=0.7,
        bracket_divergent_live_leg_only=7,
        bracket_divergence_excluded=False)
    assert status == "exec_failed"
    assert "bracket_divergent 7" in reason
    assert "rate 0.700" in reason
    assert "live_leg_only 7" in reason
    # A reader triaging a favourable breach needs the divergence count in the SAME sentence.
    assert "favorable" in reason


def test_divergence_summary_distinguishes_zero_from_unmeasured():
    """Rendered even at zero, exactly like the flip summary — "measured, none found" must not
    read the same as "not measured"."""
    _, reason = _verdict(median_exit_fill_delta_ticks=-12.0)
    assert "bracket_divergent 0; not excluded" in reason


def test_result_keys_are_projected_to_the_fleet_line():
    """Both #1248 projections copy BRACKET_FLIP_RESULT_KEYS in a loop, so the new keys must be
    in that tuple or they arrive as None downstream — the gotcha that "cost a full #1244 run"."""
    for key in ("bracket_divergent_count", "bracket_divergent_rate",
                "bracket_divergent_live_leg_only", "bracket_divergence_excluded"):
        assert key in ev.BRACKET_FLIP_RESULT_KEYS
