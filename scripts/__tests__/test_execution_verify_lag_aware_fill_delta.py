"""#1166 — lag-aware entry + anchor-aware exit fill-delta model in accumulate_window.

The #835 gate demoted signal_close momentum seats for drift that is (a) the physically
unavoidable signal-compute + order round-trip lag on the entry, and (b) the mechanical
inheritance of that drift by NT ATM brackets anchored to the actual fill on the exit.
These tests pin the adjusted model: lag-explained entry drift scores ~0 while genuine
adverse drift beyond the lag still breaches; bracket-inherited exit drift scores ~0
while genuine exit divergence (the seat-193 shape) still breaches; and every fail-safe
path (missing bars, next_bar_open, feature off) degrades to the RAW deltas exactly.

Run under the engine venv (execution_verify imports src.* lazily):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_execution_verify_lag_aware_fill_delta.py -q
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

TICK = 0.25
BAND = 8
# Long signals stamped before this epoch, shorts after — lets a fake lag fn key direction
# off the BT timestamp alone (the fn signature is (t0_s, t1_s), price-blind by design).
_SPLIT = 1500.0


def _pair(action, t_bt, bt_entry, live_entry, bt_exit, live_exit, exit_model="bracket"):
    return {
        "bt_trade": {"action": action, "size": 1, "entry_price": bt_entry,
                     "exit_price": bt_exit, "entry_time_s": float(t_bt)},
        "live_trade": {"action": action, "size": 1, "entry_price": live_entry,
                       "exit_price": live_exit, "opened_at_s": float(t_bt) + 5.0,
                       # #1247: these fixtures model ATM bracket exits unless explicitly
                       # overridden to a flatten/signal exit below.
                       "exit_model": exit_model},
    }


def _run(pairs, fn=None, mode="signal_close", lag_aware=True):
    session = {
        "session_date": datetime.date(2026, 7, 15),
        "pairs": pairs,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "session_bars": [100.0, 101.0, 100.5, 102.0],
    }
    return ev.accumulate_window(
        [session], BAND, TICK, 120, False,
        min_matched=len(pairs), expected_lag_secs=900.0,
        lag_price_move_fn=fn, entry_timing_mode=mode, lag_aware=lag_aware,
        # #1323: these are #1166's regression tests — they assert the LEGACY
        # entry_timing_mode-selected lag model, which still exists behind the
        # htf_entry_index_fix flag. Pin the selection source explicitly so the
        # suite keeps testing the model it was written for rather than
        # inheriting whichever way the rollout flag happens to be set.
        backtest_entry_semantic="legacy",
    )


def _directional_lag_fn(move):
    # Market moved +move for the (early-stamped) longs, -move for the (late-stamped) shorts.
    return lambda t0, t1: move if t0 < _SPLIT else -move


def _pure_lag_pairs(extra_adverse=0.0, live_exit_shift=None, exit_model="bracket"):
    """2 long + 2 short, each entering 10 ticks (2.5) worse in its own direction — the
    direction-mixed shape that defeats the per-session basis correction (basis medians
    to 0.0) exactly as on the real seat. Exits default to bracket-anchored (shifted by
    the full entry drift); live_exit_shift overrides for absolute-exit fixtures."""
    drift = 2.5 + extra_adverse
    shift_l = drift if live_exit_shift is None else live_exit_shift
    shift_s = -drift if live_exit_shift is None else -live_exit_shift
    return [
        _pair("Buy", 1000.0, 100.0, 100.0 + drift, 110.0, 110.0 + shift_l, exit_model),
        _pair("Buy", 1100.0, 100.0, 100.0 + drift, 110.0, 110.0 + shift_l, exit_model),
        _pair("Sell", 2000.0, 100.0, 100.0 - drift, 90.0, 90.0 + shift_s, exit_model),
        _pair("Sell", 2100.0, 100.0, 100.0 - drift, 90.0, 90.0 + shift_s, exit_model),
    ]


def test_pure_lag_entry_and_bracket_exit_pass_adjusted_breach_raw():
    acc = _run(_pure_lag_pairs(), fn=_directional_lag_fn(2.5))
    # Raw model: +10t adverse entry, -10t "favorable" bracket-inherited exit — both breach ±8.
    assert abs(acc["median_entry_fill_delta_ticks_raw"] - 10.0) < 1e-9
    assert abs(acc["median_exit_fill_delta_ticks_raw"] - (-10.0)) < 1e-9
    # Adjusted model: lag explains the entry, anchoring explains the exit — both ~0.
    assert abs(acc["median_entry_fill_delta_ticks"]) < 1e-9
    assert abs(acc["median_exit_fill_delta_ticks"]) < 1e-9


def test_genuine_adverse_entry_beyond_lag_still_breaches():
    # 2.5 of lag + 2.5 of genuinely adverse fill = raw +20t; lag explains half -> +10t > band.
    acc = _run(_pure_lag_pairs(extra_adverse=2.5), fn=_directional_lag_fn(2.5))
    assert abs(acc["median_entry_fill_delta_ticks_raw"] - 20.0) < 1e-9
    assert acc["median_entry_fill_delta_ticks"] > BAND


def test_absolute_exit_not_fabricated_into_breach():
    # Flatten-style exit: live exits at the SAME price as BT despite the lag-drifted entry.
    # The anchored reference alone would fabricate a +10t exit divergence; min-|delta| keeps 0.
    acc = _run(_pure_lag_pairs(live_exit_shift=0.0, exit_model="absolute"),
               fn=_directional_lag_fn(2.5))
    assert abs(acc["median_exit_fill_delta_ticks_raw"]) < 1e-9
    assert abs(acc["median_exit_fill_delta_ticks"]) < 1e-9


def test_seat_193_shape_clean_entry_divergent_exit_still_breaches():
    # Entry clean (market flat over the lag window, live fills at the modeled price -> lag
    # move 0) -> both exit models coincide -> genuine +68t adverse exit survives adjustment.
    pairs = [
        _pair("Buy", 1000.0, 100.0, 100.0, 110.0, 110.0 - 17.0),
        _pair("Buy", 1100.0, 100.0, 100.0, 110.0, 110.0 - 17.0),
        _pair("Sell", 2000.0, 100.0, 100.0, 90.0, 90.0 + 17.0),
        _pair("Sell", 2100.0, 100.0, 100.0, 90.0, 90.0 + 17.0),
    ]
    acc = _run(pairs, fn=lambda t0, t1: 0.0)
    assert abs(acc["median_exit_fill_delta_ticks_raw"] - 68.0) < 1e-9
    assert abs(acc["median_exit_fill_delta_ticks"] - 68.0) < 1e-9
    assert abs(acc["median_entry_fill_delta_ticks"]) < 1e-9


def test_off_market_fill_is_flagged_not_excused():
    # A live entry at the ORIGINAL signal price while the market genuinely moved 2.5 during
    # the lag window means the fill was off-market (bad data or impossible fill) — the
    # adjusted model scores it as a -10t divergence rather than calling it clean. Intended:
    # the adjustment models attainable reality; it never certifies fills reality can't produce.
    pairs = [
        _pair("Buy", 1000.0, 100.0, 100.0, 110.0, 110.0),
        _pair("Buy", 1100.0, 100.0, 100.0, 110.0, 110.0),
        _pair("Sell", 2000.0, 100.0, 100.0, 90.0, 90.0),
        _pair("Sell", 2100.0, 100.0, 100.0, 90.0, 90.0),
    ]
    acc = _run(pairs, fn=_directional_lag_fn(2.5))
    assert abs(acc["median_entry_fill_delta_ticks_raw"]) < 1e-9
    assert abs(acc["median_entry_fill_delta_ticks"] - (-10.0)) < 1e-9


def test_missing_bars_degrade_entry_to_raw_never_looser():
    # No lag fn (bars unavailable): the entry leg falls back to RAW (+10t breach preserved).
    # The anchor-aware exit needs no bars and still resolves the bracket inheritance.
    acc = _run(_pure_lag_pairs(), fn=None)
    assert abs(acc["median_entry_fill_delta_ticks"] - 10.0) < 1e-9
    assert acc["median_entry_fill_delta_ticks"] == acc["median_entry_fill_delta_ticks_raw"]
    assert abs(acc["median_exit_fill_delta_ticks"]) < 1e-9


def test_next_bar_open_mode_is_raw_path():
    acc = _run(_pure_lag_pairs(), fn=_directional_lag_fn(2.5), mode="next_bar_open")
    assert acc["median_entry_fill_delta_ticks"] == acc["median_entry_fill_delta_ticks_raw"]
    assert acc["median_exit_fill_delta_ticks"] == acc["median_exit_fill_delta_ticks_raw"]


def test_lag_aware_off_is_raw_path():
    acc = _run(_pure_lag_pairs(), fn=_directional_lag_fn(2.5), lag_aware=False)
    assert acc["median_entry_fill_delta_ticks"] == acc["median_entry_fill_delta_ticks_raw"]
    assert acc["median_exit_fill_delta_ticks"] == acc["median_exit_fill_delta_ticks_raw"]


def test_deterministic():
    a = _run(_pure_lag_pairs(), fn=_directional_lag_fn(2.5))
    b = _run(_pure_lag_pairs(), fn=_directional_lag_fn(2.5))
    assert a == b


def test_verdict_gates_on_adjusted_and_reason_shows_raw():
    # Gate consumes the ADJUSTED median; a breach reason renders "(raw X)" for auditability.
    status, reason = ev.decide_execution_verdict(
        0, 4, 0, 4, 2, 3, False, None, 4, 0.5, 2, 3,
        live_pnl=10.0, bt_pnl=5.0,
        median_entry_fill_delta_ticks=10.0, median_exit_fill_delta_ticks=0.0,
        median_entry_fill_delta_ticks_raw=20.0, median_exit_fill_delta_ticks_raw=-10.0,
    )
    assert status == "exec_failed"
    assert "raw +20.00t" in reason

    status_ok, _ = ev.decide_execution_verdict(
        0, 4, 0, 4, 2, 3, False, None, 4, 0.5, 2, 3,
        live_pnl=10.0, bt_pnl=5.0,
        median_entry_fill_delta_ticks=0.0, median_exit_fill_delta_ticks=0.0,
        median_entry_fill_delta_ticks_raw=10.0, median_exit_fill_delta_ticks_raw=-10.0,
    )
    assert status_ok != "exec_failed"


def test_lag_price_move_interpolation_and_fail_safes():
    points = [(1060.0, 100.0), (1120.0, 101.0), (1180.0, 100.5)]
    # Mid-interval linear interpolation: 1090 is halfway 1060->1120 -> 100.5; move from 100.0.
    assert abs(ev._lag_price_move(points, 1060.0, 1090.0) - 0.5) < 1e-9
    # Outside the series (either endpoint) -> 0.0, never extrapolated.
    assert ev._lag_price_move(points, 900.0, 1090.0) == 0.0
    assert ev._lag_price_move(points, 1090.0, 5000.0) == 0.0
    assert ev._lag_price_move(None, 1060.0, 1090.0) == 0.0
    assert ev._lag_price_move(points, float("nan"), 1090.0) == 0.0
