"""#1359 — exit anchoring remains active without an entry-lag feature flag."""
import datetime
import importlib.util
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location("ev", os.path.join(_SCRIPTS, "execution_verify.py"))
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

TICK = 0.25
BAND = 8


def _pair(action, bt_entry, live_entry, bt_exit, live_exit, exit_model):
    return {
        "bt_trade": {"action": action, "size": 1, "entry_price": bt_entry,
                     "exit_price": bt_exit, "entry_time_s": 1000.0},
        "live_trade": {"action": action, "size": 1, "entry_price": live_entry,
                       "exit_price": live_exit, "opened_at_s": 1005.0,
                       "exit_model": exit_model},
    }


def _inherited_pairs(exit_model):
    return [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, exit_model),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, exit_model),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, exit_model),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, exit_model),
    ]


def _run(pairs):
    return ev.accumulate_window(
        sessions=[{
            "session_date": datetime.date(2026, 7, 15), "pairs": pairs,
            "unmatched_bt": 0, "unmatched_live": 0, "session_bars": [100.0, 101.0],
        }],
        band_ticks=BAND,
        tick_size=TICK,
        timing_tol_secs=120,
        roll_intersected=False,
        min_matched=len(pairs),
    )


def test_resolved_bracket_exit_uses_anchored_reference_without_any_flag():
    acc = _run(_inherited_pairs("bracket"))
    assert acc["median_exit_fill_delta_ticks_raw"] == -10.0
    assert acc["median_exit_fill_delta_ticks_adj"] == 0.0
    assert acc["median_exit_fill_delta_ticks"] == 0.0
    assert acc["exit_model_selected"] == "bracket"


def test_absolute_exit_falls_back_to_raw_reference_without_any_flag():
    acc = _run(_inherited_pairs("absolute"))
    assert acc["exit_model_selected"] == "absolute"
    assert acc["median_exit_fill_delta_ticks"] == acc["median_exit_fill_delta_ticks_raw"] == -10.0


def test_unresolved_exit_identity_fails_closed_to_absolute_without_any_flag():
    acc = _run(_inherited_pairs(None))
    assert acc["exit_model_selected"] == "absolute"
    assert acc["median_exit_fill_delta_ticks"] == acc["median_exit_fill_delta_ticks_raw"]
