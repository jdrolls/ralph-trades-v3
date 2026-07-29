"""#1323 — lag/anchor model selection follows the backtest, not executor dispatch."""
import datetime
import importlib.util
import os
import sys
import types

import pytest

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "ev", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def _install_config(monkeypatch, setting):
    """Install a minimal sibling-config stand-in; None means the setting is absent."""
    config = types.ModuleType("src.config")
    config.get_settings = lambda: object() if setting is None else types.SimpleNamespace(
        htf_entry_index_fix=setting
    )
    monkeypatch.setitem(sys.modules, "src.config", config)


def _run(entry_timing_mode, semantic="auto"):
    pair = {
        "bt_trade": {"action": "Buy", "size": 1, "entry_price": 100.0,
                     "exit_price": 101.0, "entry_time_s": 1000.0},
        "live_trade": {"action": "Buy", "size": 1, "entry_price": 100.0,
                       "exit_price": 101.0, "opened_at_s": 1005.0},
    }
    return ev.accumulate_window(
        [{"session_date": datetime.date(2026, 7, 15), "pairs": [pair],
          "unmatched_bt": 0, "unmatched_live": 0, "session_bars": [100.0, 101.0]}],
        8, 0.25, 120, False, min_matched=1, expected_lag_secs=60.0,
        lag_price_move_fn=lambda _start, _end: 0.0,
        entry_timing_mode=entry_timing_mode, lag_aware=True,
        backtest_entry_semantic=semantic, strategy_type_id="trend_mtf", params={},
    )


def test_flag_off_preserves_legacy_executor_label_selection(monkeypatch):
    _install_config(monkeypatch, False)
    assert _run("signal_close")["entry_model_selected"] == "lag_adjusted"
    assert _run("next_bar_open")["entry_model_selected"] == "raw"


def test_flag_on_selects_raw_for_a_signal_close_executor_seat(monkeypatch):
    _install_config(monkeypatch, True)
    assert _run("signal_close")["entry_model_selected"] == "raw"


@pytest.mark.parametrize("entry_timing_mode", ["signal_close", "next_bar_open", None, "junk"])
def test_flag_on_selection_is_invariant_to_executor_dispatch_label(monkeypatch, entry_timing_mode):
    _install_config(monkeypatch, True)
    assert _run(entry_timing_mode)["entry_model_selected"] == "raw"


def test_missing_config_setting_falls_back_to_legacy_without_raising(monkeypatch):
    # The sibling setting is absent: getattr raises AttributeError inside the defensive reader.
    _install_config(monkeypatch, None)
    assert _run("signal_close")["entry_model_selected"] == "lag_adjusted"
    assert _run("next_bar_open")["entry_model_selected"] == "raw"


def test_cli_overrides_force_their_paths_regardless_of_config(monkeypatch):
    _install_config(monkeypatch, True)
    assert _run("signal_close", "legacy")["entry_model_selected"] == "lag_adjusted"

    _install_config(monkeypatch, False)
    assert _run("signal_close", "next_bar_open")["entry_model_selected"] == "raw"

    assert ev._parse_args(["--backtest-entry-semantic", "legacy"]).backtest_entry_semantic == "legacy"
    assert (ev._parse_args(["--backtest-entry-semantic", "next_bar_open"])
            .backtest_entry_semantic == "next_bar_open")
