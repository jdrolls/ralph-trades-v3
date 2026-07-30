"""#1247/#1359 — evidence-backed exit reference selection."""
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
                       "exit_price": live_exit, "opened_at_s": 1001.0,
                       "exit_model": exit_model},
    }


def _inherited_exit_pairs(exit_models):
    return [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, exit_models[0]),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, exit_models[1]),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, exit_models[2]),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, exit_models[3]),
    ]


def _run(pairs, *, evidence_based=True):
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
        evidence_based=evidence_based,
    )


def test_bracket_dominant_seat_uses_anchored_exit_reference():
    result = _run(_inherited_exit_pairs(["bracket", "bracket", "bracket", "absolute"]))
    assert result["exit_model_selected"] == "bracket"
    assert result["median_exit_fill_delta_ticks"] == result["median_exit_fill_delta_ticks_adj"] == 0.0
    assert (result["n_exit_bracket"], result["n_exit_flatten"], result["n_exit_unresolved"]) == (3, 1, 0)


def test_unresolved_exit_identity_falls_back_fail_closed_to_raw_reference():
    result = _run(_inherited_exit_pairs([None] * 4))
    assert result["exit_model_selected"] == "absolute"
    assert result["median_exit_fill_delta_ticks"] == result["median_exit_fill_delta_ticks_raw"] == -10.0
    assert result["median_exit_fill_delta_ticks_adj"] == 0.0


def test_exit_evidence_tie_falls_to_absolute_reference():
    result = _run(_inherited_exit_pairs(["bracket", "bracket", "absolute", "absolute"]))
    assert result["exit_model_selected"] == "absolute"
    assert result["median_exit_fill_delta_ticks"] == result["median_exit_fill_delta_ticks_raw"]


def test_rollback_uses_legacy_exit_mixture_only():
    result = _run(_inherited_exit_pairs(["bracket"] * 4), evidence_based=False)
    assert result["exit_model_selected"] == "mixture"
    assert result["median_exit_fill_delta_ticks"] == 0.0


def test_resolve_exit_model_predicate():
    first = {"stop_order_id": "stop", "take_profit_order_id": "tp"}
    assert ev._resolve_exit_model(first, [{"fill_order_id": "stop"}]) == "bracket"
    assert ev._resolve_exit_model(first, [{"fill_order_id": "flatten"}]) == "absolute"
    assert ev._resolve_exit_model({}, [{}]) == "unresolved"
