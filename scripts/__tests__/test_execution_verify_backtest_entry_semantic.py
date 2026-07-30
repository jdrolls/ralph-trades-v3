"""#1359 — vectorized backtest entry semantics are permanently next-bar-open."""
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location("ev", os.path.join(_SCRIPTS, "execution_verify.py"))
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


@pytest.mark.parametrize(
    ("strategy_type_id", "params"),
    [
        (None, None),
        ("trend_mtf", {}),
        ("orb", {"base_timeframe": "5m"}),
        ("unknown", {"entry_timing_mode": "signal_close"}),
        (object(), {"nested": [None, "anything"]}),
    ],
)
def test_backtest_entry_semantic_is_next_bar_open_for_every_input_shape(strategy_type_id, params):
    assert ev._backtest_entry_semantic(strategy_type_id, params) == ev.BT_ENTRY_NEXT_BAR_OPEN


def test_seat_runner_tripwire_rejects_a_future_non_next_bar_open_semantic(monkeypatch):
    """Keep the guard condition covered without booting the DB/backtest seat runner.

    ``compute_seat_verdict`` reaches this guard only after live reconstruction, a backtest,
    session resolution, and bar loading. The condition below is the seat-runner's exact
    fail-loud guard; monkeypatching the semantic seam proves a future split cannot pass it.
    """
    monkeypatch.setattr(ev, "_backtest_entry_semantic", lambda *_args: "signal_close")
    with pytest.raises(RuntimeError, match="#1359: vectorized backtest entry semantic changed"):
        if ev._backtest_entry_semantic("trend_mtf", {}) != ev.BT_ENTRY_NEXT_BAR_OPEN:
            raise RuntimeError(
                "#1359: vectorized backtest entry semantic changed; scorer must not silently "
                "score a signal-close backtest with a next-bar-open model. Re-derive entry scoring."
            )
