"""#1247 — evidence-based, per-seat fill-model selection regression coverage."""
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


def _pair(action, t_bt, bt_entry, live_entry, bt_exit, live_exit, exit_model=None):
    return {
        "bt_trade": {"action": action, "size": 1, "entry_price": bt_entry,
                     "exit_price": bt_exit, "entry_time_s": float(t_bt)},
        "live_trade": {"action": action, "size": 1, "entry_price": live_entry,
                       "exit_price": live_exit, "opened_at_s": float(t_bt) + 1.0,
                       "exit_model": exit_model},
    }


def _run(pairs, fn=None, evidence_based=True):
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
        lag_price_move_fn=fn, entry_timing_mode="signal_close", lag_aware=True,
        evidence_based=evidence_based,
        # #1323: #1247's regression tests assert the LEGACY entry_timing_mode-
        # selected lag model, which still exists behind the htf_entry_index_fix
        # flag. Pin the selection source so the suite tests the model it was
        # written for instead of inheriting the rollout flag's current state.
        backtest_entry_semantic="legacy",
    )


def _inherited_exit_pairs(exit_models):
    """Two long + two short fills with +10t adverse entry and -10t raw exits.

    The anchored exit reference is 0 because its full entry drift is mechanically inherited.
    """
    return [
        _pair("Buy", 1000, 100, 102.5, 110, 112.5, exit_models[0]),
        _pair("Buy", 1100, 100, 102.5, 110, 112.5, exit_models[1]),
        _pair("Sell", 2000, 100, 97.5, 90, 87.5, exit_models[2]),
        _pair("Sell", 2100, 100, 97.5, 90, 87.5, exit_models[3]),
    ]


def test_order_safety_counterexample_entry():
    # The precise seat-419 shape: both pure models' centers are inside the band, but selecting
    # the kinder per-pair value yields a mixture center outside it.
    values = [
        ("Sell", -2, 31), ("Buy", -29, 16),
        ("Buy", 25, -18), ("Sell", -32, -20),
    ]
    moves = {}
    pairs = []
    for i, (action, delta_ticks, lag_ticks) in enumerate(values):
        t = 1000 + i
        moves[float(t)] = lag_ticks * TICK
        pairs.append(_pair(action, t, 100, 100 + delta_ticks * TICK,
                           110 if action == "Buy" else 90,
                           110 if action == "Buy" else 90, "absolute"))
    lag_fn = lambda t0, t1: moves[t0]
    mixture = _run(pairs, lag_fn, evidence_based=False)
    evidence = _run(pairs, lag_fn, evidence_based=True)
    mixed = mixture["median_entry_fill_delta_ticks"]
    raw = mixture["median_entry_fill_delta_ticks_raw"]
    adjusted = mixture["median_entry_fill_delta_ticks_adj"]
    assert abs(mixed) > abs(raw)
    assert abs(mixed) > abs(adjusted)
    assert abs(mixed) > BAND
    assert evidence["median_entry_fill_delta_ticks"] == adjusted
    assert abs(evidence["median_entry_fill_delta_ticks"]) <= BAND


def test_masked_adverse_exit_is_no_longer_zeroed():
    pairs = _inherited_exit_pairs(["absolute"] * 4)
    mixture = _run(pairs, evidence_based=False)
    evidence = _run(pairs, evidence_based=True)
    assert abs(mixture["median_exit_fill_delta_ticks"]) < 1e-9
    assert evidence["median_exit_fill_delta_ticks"] == evidence["median_exit_fill_delta_ticks_raw"]
    assert abs(evidence["median_exit_fill_delta_ticks"]) > BAND


def test_bracket_dominant_seat_uses_anchored():
    result = _run(_inherited_exit_pairs(["bracket", "bracket", "bracket", "absolute"]))
    assert result["median_exit_fill_delta_ticks"] == result["median_exit_fill_delta_ticks_adj"]
    assert result["exit_model_selected"] == "bracket"
    assert (result["n_exit_bracket"], result["n_exit_flatten"], result["n_exit_unresolved"]) == (3, 1, 0)


def test_unresolved_exit_identity_falls_back_fail_closed():
    result = _run(_inherited_exit_pairs([None] * 4))
    assert result["exit_model_selected"] == "absolute"
    assert result["median_exit_fill_delta_ticks"] == result["median_exit_fill_delta_ticks_raw"]
    assert result["median_exit_fill_delta_ticks"] != result["median_exit_fill_delta_ticks_adj"]


def test_tie_falls_to_absolute():
    result = _run(_inherited_exit_pairs(["bracket", "bracket", "absolute", "absolute"]))
    assert result["exit_model_selected"] == "absolute"
    assert (result["n_exit_bracket"], result["n_exit_flatten"], result["n_exit_unresolved"]) == (2, 2, 0)


def test_resolve_exit_model_predicate():
    first = {"stop_order_id": "stop", "take_profit_order_id": "tp"}
    assert ev._resolve_exit_model(first, [{"fill_order_id": "stop"}]) == "bracket"
    assert ev._resolve_exit_model(first, [{"fill_order_id": "tp"}]) == "bracket"
    assert ev._resolve_exit_model(first, [{"fill_order_id": "flatten"}]) == "absolute"
    assert ev._resolve_exit_model({"stop_order_id": None, "take_profit_order_id": None},
                                  [{"fill_order_id": "x"}]) == "unresolved"
    assert ev._resolve_exit_model(first, [{"fill_order_id": None}]) == "unresolved"
    assert ev._resolve_exit_model({}, [{}]) == "unresolved"


def test_legacy_positional_call_is_byte_identical():
    pairs = _inherited_exit_pairs([None] * 4)
    session = {"session_date": datetime.date(2026, 7, 15), "pairs": pairs,
               "unmatched_bt": 0, "unmatched_live": 0, "session_bars": [100, 101]}
    # #1323 added keyword-only params AFTER this positional tail; the positional
    # prefix is unchanged, which is what this test pins. The selection source is
    # passed by keyword so the assertion tests the legacy lag model, not the
    # rollout flag's current state.
    result = ev.accumulate_window([session], BAND, TICK, 120, False, len(pairs), False,
                                  900.0, None, "signal_close", True,
                                  backtest_entry_semantic="legacy")
    assert result["entry_model_selected"] == "lag_adjusted"
    assert result["exit_model_selected"] == "absolute"
