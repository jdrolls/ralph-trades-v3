"""Focused execution-verify regression coverage for the current fill models.

The entry lag model was removed in #1359. These tests retain the boundary contracts that
remain live: raw ENTRY scoring, evidence-backed EXIT anchoring, and the next-bar semantic
tripwire.
"""
import datetime
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "execution_verify.py")
_spec = importlib.util.spec_from_file_location("execution_verify_under_test", _MOD_PATH)
xv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(xv)


def _pair(action, bt_entry, live_entry, bt_exit, live_exit, exit_model):
    return {
        "bt_trade": {
            "action": action,
            "size": 1,
            "entry_price": bt_entry,
            "exit_price": bt_exit,
            "entry_time_s": 1000.0,
        },
        "live_trade": {
            "action": action,
            "size": 1,
            "entry_price": live_entry,
            "exit_price": live_exit,
            "opened_at_s": 1005.0,
            "exit_model": exit_model,
        },
    }


def _accumulate(pairs):
    return xv.accumulate_window(
        sessions=[{
            "session_date": datetime.date(2026, 7, 15),
            "pairs": pairs,
            "unmatched_bt": 0,
            "unmatched_live": 0,
            "session_bars": [100.0, 101.0],
        }],
        band_ticks=8,
        tick_size=0.25,
        timing_tol_secs=120,
        roll_intersected=False,
        min_matched=len(pairs),
    )


def test_entry_delta_is_raw_even_when_entry_drift_is_nonzero():
    pairs = [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
    ]
    acc = _accumulate(pairs)
    assert acc["median_entry_fill_delta_ticks"] == acc["median_entry_fill_delta_ticks_raw"] == 10.0


def test_bracket_exit_is_anchored_without_an_entry_model_flag():
    pairs = [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
    ]
    acc = _accumulate(pairs)
    assert acc["exit_model_selected"] == "bracket"
    assert acc["median_exit_fill_delta_ticks_raw"] == -10.0
    assert acc["median_exit_fill_delta_ticks_adj"] == 0.0
    assert acc["median_exit_fill_delta_ticks"] == 0.0


def test_unresolved_exit_identity_fails_closed_to_absolute_reference():
    pairs = [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, None),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, None),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, None),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, None),
    ]
    acc = _accumulate(pairs)
    assert acc["exit_model_selected"] == "absolute"
    assert acc["median_exit_fill_delta_ticks"] == acc["median_exit_fill_delta_ticks_raw"]


@pytest.mark.parametrize("params", [None, {}, {"base_timeframe": "5m"}])
def test_backtest_semantic_tripwire_seam_is_next_bar_open(params):
    assert xv._backtest_entry_semantic("trend_mtf", params) == xv.BT_ENTRY_NEXT_BAR_OPEN
