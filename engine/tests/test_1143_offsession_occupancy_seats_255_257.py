"""#1143 regression guard — MNQ donchian seats 255/256/257 off-session-occupancy artifact.

Root cause (see docs/forward-testing/1143-mnq-donchian-unmatched-seats-255-257.md, #1089/#1141):
these long-stop donchian seats' backtest counterfactual opened OVERNIGHT (Globex) positions
and, on 1682-2500-tick stops, HELD them into RTH. While the counterfactual sat occupied in an
overnight trade the RTH-gated live seat was flat and took the legitimate in-session entry, which
then had no backtest counterpart and was mis-booked as `unmatched_live` ("overtrading"). The
pre-simulation entry mask (`edge_validate.mask_signals_to_entry_session`, wired into
`compute_seat_verdict` via `_resolve_live_session`) removes the off-session ENTRY — killing the
occupancy — while NEVER touching exits or in-session entries.

The mask PRIMITIVE (overnight-dropped, exit-preserved, boundary grace, entry-bar cutoff, raise
paths) is covered exhaustively by `test_1089_mask_*` in test_edge_validate.py. This file pins the
seat-level COMBINED invariant those primitives imply and that #1143 asks to be made traceable:
in one production-shape frame representing the seat scenario, the off-session-occupancy entry is
eliminated AND a genuinely-flat in-session extra entry is NOT suppressed (so real overtrading
still counts toward unmatched_live — the threshold is unchanged, nothing is masked away).

POLLUTION IMMUNITY: sibling test files install MagicMock pandas/numpy in sys.modules at import
time; the `real_pandas` fixture restores the real modules at call time. edge_validate.py is
stdlib-only at module top (heavy deps are lazy), so loading it by path here is safe.
"""

import os
import sys
import types
import importlib
import importlib.util

import pytest

# ── Load scripts/edge_validate.py by path (stdlib-only at module top → safe) ──
_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "edge_validate.py")
_spec = importlib.util.spec_from_file_location("edge_validate_under_test_1143", _MOD_PATH)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def _restore_real(mod_name):
    """Drop a non-ModuleType (MagicMock) sys.modules entry and re-import the real module."""
    existing = sys.modules.get(mod_name)
    if existing is not None and not isinstance(existing, types.ModuleType):
        del sys.modules[mod_name]
    importlib.import_module(mod_name)


@pytest.fixture
def real_pandas():
    try:
        _restore_real("numpy")
        _restore_real("pandas")
        import pandas as pd  # noqa
    except Exception:
        pytest.skip("pandas/numpy not importable in this environment")
    return pd


@pytest.fixture
def rth_session(real_pandas):
    """The real RTH SessionConfig (09:30-16:00 ET, Mon-Fri) the live executor uses — the same
    NULL->RTH default `_resolve_live_session` resolves for these seats."""
    _restore_real("src")
    mod = importlib.import_module("src.live.session")
    return mod.get_session_config(None, None, None)


def _utc_index(pd, day, et_hhmm):
    """Naive-UTC DatetimeIndex for a list of (hour, minute) ET wall-clock times on `day`."""
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    stamps = []
    for h, m in et_hhmm:
        et = _dt(day[0], day[1], day[2], h, m, tzinfo=ZoneInfo("America/New_York"))
        stamps.append(et.astimezone(ZoneInfo("UTC")).replace(tzinfo=None))
    return pd.DatetimeIndex(stamps)


def test_1143_seat_scenario_occupancy_removed_but_genuine_overtrading_preserved(
        real_pandas, rth_session):
    """The seat 255/256/257 unmatched-live invariant in one production-shape frame.

    2026-06-08 is a Monday. Three long entries model the seat scenario:
      * 03:00 ET — OVERNIGHT Globex entry: the off-session-occupancy source. The
        RTH-gated live seat can never take it; ungated it held into RTH and orphaned the
        live in-session entry into unmatched_live. MUST be masked out.
      * 10:15 ET — the legitimate in-session entry that pairs the live trade. MUST survive.
      * 14:30 ET — a genuinely-flat in-session extra entry (the "backtest FLAT" bucket / real
        overtrading). The mask MUST NOT suppress it, so it still counts toward unmatched_live.

    Exits are never gated: the 03:00 exit survives, because a position opened in-session must
    still close whenever the simulator exits it.
    """
    idx = _utc_index(real_pandas, (2026, 6, 8), [(3, 0), (10, 15), (14, 30)])
    signals = real_pandas.DataFrame(
        {
            "entry_long": [True, True, True],
            "entry_short": [False, False, False],
            "exit_long": [True, False, False],   # exits are NOT gated
            "exit_short": [False, False, False],
        },
        index=idx,
    )

    out = ev.mask_signals_to_entry_session(signals, idx, rth_session)

    entry_long = list(out["entry_long"])
    # Off-session occupancy entry eliminated; both in-session entries preserved.
    assert entry_long == [False, True, True]
    # The occupancy dimension, stated as the funnel diff: exactly the one off-session entry
    # is removed, and every in-session entry (the pair + the genuine extra) survives.
    assert entry_long.count(False) == 1          # off-session-blocked == 1 -> 0 occupancy
    assert entry_long[1:] == [True, True]         # anti-suppression: genuine overtrading kept

    # Exits untouched — a position opened in-session still exits.
    assert list(out["exit_long"]) == [True, False, False]
    assert list(out["exit_short"]) == [False, False, False]

    # The mask never fabricates a True signal, and never mutates the caller's frame.
    assert list(signals["entry_long"]) == [True, True, True]
