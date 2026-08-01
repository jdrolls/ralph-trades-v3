"""Regression tests for #598 time-of-day slippage multipliers.

These tests need numpy/pandas/numba and are intended for the real engine venv.
They call the numba kernel directly so expected fill arithmetic is exact.

Pollution-immune: several sibling engine tests stub ``sys.modules["pandas"]`` /
``["numpy"]`` with MagicMocks at import time. Drop any such stub (numpy before
pandas) before importing the module under test.
"""

from __future__ import annotations

import os
import sys


sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _drop_if_mocked(prefix: str) -> None:
    """Drop MagicMock-contaminated sys.modules entries under `prefix` (real ModuleType
    entries are KEPT) so imports resolve to the REAL modules. Handles per-submodule mocks
    (e.g. a sibling stubbing `src.live.session`), not just the top-level name."""
    import types as _types
    for key in [k for k in list(sys.modules) if k == prefix or k.startswith(prefix + ".")]:
        if not isinstance(sys.modules[key], _types.ModuleType):
            sys.modules.pop(key, None)


# numpy/pandas are stubbed by some siblings; src.live.session / src.backtest.vectorized by
# others. Drop ONLY the modules THIS test imports — NOT a blanket `src.*` wipe, which would
# also evict the polluter's own `src.config` mock (never re-imported) and break its tests.
for _m in ("numpy", "pandas", "src.live.session", "src.backtest.vectorized"):
    _drop_if_mocked(_m)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from src.backtest.vectorized import (  # noqa: E402
    EXIT_TP,
    build_eta_mult,
    run_backtest_numba,
)
from src.live.session import (  # noqa: E402
    session_slippage_multiplier,
)


ETA = 0.1
VOL = 0.01
POINT_VALUE = 20.0
FEE = 4.0
TP_DIST = 10.0
SL_DIST = 5.0


def _arrays(n: int):
    opens = np.full(n, 100.0, dtype=np.float64)
    highs = np.full(n, 100.0, dtype=np.float64)
    lows = np.full(n, 100.0, dtype=np.float64)
    closes = np.full(n, 100.0, dtype=np.float64)
    entry_long = np.zeros(n, dtype=np.bool_)
    entry_short = np.zeros(n, dtype=np.bool_)
    is_session_close = np.zeros(n, dtype=np.bool_)
    volatility = np.full(n, VOL, dtype=np.float64)
    return opens, highs, lows, closes, entry_long, entry_short, is_session_close, volatility


def _run_long_tp(eta_mult):
    n = len(eta_mult)
    (
        opens,
        highs,
        lows,
        closes,
        entry_long,
        entry_short,
        is_session_close,
        volatility,
    ) = _arrays(n)
    entry_long[0] = True
    highs[1] = 200.0
    lows[1] = 99.0
    signal_indices = np.where(entry_long | entry_short)[0].astype(np.int64)
    return run_backtest_numba(
        opens,
        highs,
        lows,
        closes,
        entry_long,
        entry_short,
        is_session_close,
        is_session_close,
        volatility,
        signal_indices,
        TP_DIST,
        SL_DIST,
        POINT_VALUE,
        FEE,
        ETA,
        np.asarray(eta_mult, dtype=np.float64),
        True,
    )


def test_eta_mult_ones_is_byte_identical_for_direct_kernel_call():
    first = _run_long_tp(np.ones(4, dtype=np.float64))
    second = _run_long_tp(np.full(4, 1.0, dtype=np.float64))

    assert first[8] == second[8] == 1
    assert first[5][0] == second[5][0] == EXIT_TP
    assert first[3][0] == second[3][0]
    assert first[4][0] == second[4][0]
    assert first[6][0] == second[6][0]
    assert first[7][0] == second[7][0]

    entry = 100.0 * (1.0 + ETA * 1.0 * VOL)
    target = entry + TP_DIST
    assert first[3][0] == pytest.approx(entry, rel=0, abs=1e-9)
    assert first[4][0] == pytest.approx(target * (1.0 - ETA * 1.0 * VOL), rel=0, abs=1e-9)


def test_eta_mult_doubles_conservative_long_tp_exit_slippage():
    ones = _run_long_tp(np.ones(4, dtype=np.float64))
    doubled_exit = _run_long_tp(np.array([1.0, 2.0, 1.0, 1.0], dtype=np.float64))

    assert ones[8] == doubled_exit[8] == 1
    assert ones[5][0] == doubled_exit[5][0] == EXIT_TP
    assert ones[3][0] == doubled_exit[3][0]

    entry = 100.0 * (1.0 + ETA * 1.0 * VOL)
    target = entry + TP_DIST
    assert ones[4][0] == pytest.approx(target * (1.0 - ETA * 1.0 * VOL), rel=0, abs=1e-9)
    assert doubled_exit[4][0] == pytest.approx(
        target * (1.0 - ETA * 2.0 * VOL), rel=0, abs=1e-9
    )


def test_vectorized_band_assignment_matches_scalar_helper():
    """The numpy ``build_eta_mult`` helper (#607 — the single source of truth used by
    production ``run()``) agrees with the scalar ``session_slippage_multiplier`` across one
    bar in each band. Consumes the SHARED helper instead of re-implementing the loop, so it
    can no longer drift from production silently."""
    times_et = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-06-01 10:00", tz="America/New_York"),
            pd.Timestamp("2026-06-01 16:30", tz="America/New_York"),
            pd.Timestamp("2026-06-01 20:00", tz="America/New_York"),
            pd.Timestamp("2026-06-02 02:00", tz="America/New_York"),
            pd.Timestamp("2026-06-02 04:00", tz="America/New_York"),
        ]
    )

    eta_mult = build_eta_mult(times_et, "ES")

    scalar = np.asarray(
        [session_slippage_multiplier(ts.to_pydatetime(), "ES") for ts in times_et],
        dtype=np.float64,
    )
    np.testing.assert_array_equal(eta_mult, scalar)


def test_build_eta_mult_agrees_with_scalar_at_every_band_boundary():
    """The shared ``build_eta_mult`` helper and the scalar ``session_slippage_multiplier``
    must agree at EVERY band edge — both [start,end) start-inclusive end-exclusive, both
    wrap-aware. Exercises each band's open/close minute plus the wrap minute (00:00). A
    boundary-handling drift between the two implementations would show up here even if the
    band-spanning sweep above passes."""
    # Edge minutes: each band's inclusive start and the exclusive end (= next band's start),
    # plus midnight which sits inside the wrap band.
    edge_times = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-06-01 09:30", tz="America/New_York"),  # RTH start (incl)
            pd.Timestamp("2026-06-01 15:59", tz="America/New_York"),  # last RTH minute
            pd.Timestamp("2026-06-01 16:00", tz="America/New_York"),  # post-cash start (incl)
            pd.Timestamp("2026-06-01 17:59", tz="America/New_York"),  # last post-cash minute
            pd.Timestamp("2026-06-01 18:00", tz="America/New_York"),  # overnight start (incl)
            pd.Timestamp("2026-06-02 00:00", tz="America/New_York"),  # midnight, inside wrap
            pd.Timestamp("2026-06-02 02:59", tz="America/New_York"),  # last overnight minute
            pd.Timestamp("2026-06-02 03:00", tz="America/New_York"),  # London start (incl)
            pd.Timestamp("2026-06-02 09:29", tz="America/New_York"),  # last London minute
        ]
    )

    vec = build_eta_mult(edge_times)  # no symbol -> base bands
    scalar = np.asarray(
        [session_slippage_multiplier(ts.to_pydatetime()) for ts in edge_times],
        dtype=np.float64,
    )
    np.testing.assert_array_equal(vec, scalar)


def test_production_run_applies_tod_multiplier_end_to_end():
    """Drive the REAL VectorizedBacktester.run (NOT a re-implementation): an RTH entry
    (mult 1.0) is byte-identical ON vs OFF, and an ASIA overnight entry (mult 2.5) gets
    exactly session_slippage_multiplier()-x more adverse entry slippage. Pins the
    production eta_mult BUILD — including the naive-UTC→ET branch that runs in prod (#590)
    and the `symbol` plumbing — to the scalar source of truth. Closes the "production
    build never exercised end-to-end" gap the #606 verifier stack flagged (the inline
    drift-guard test re-implements the loop and cannot catch a `vectorized.py` drift)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.backtest.vectorized import VectorizedBacktester

    # naive-UTC index = the production shape (#590). June = EDT (UTC-4):
    #   14:00 UTC -> 10:00 ET  (RTH band, 1.0x)
    #   06:00 UTC -> 02:00 ET  (ASIA band, 2.5x; in 00:00-02:59 ET so is_session_close is
    #                           False and the entry is NOT skipped by the 16:59 flatten).
    idx = pd.DatetimeIndex(
        [
            "2026-06-01 14:00", "2026-06-01 14:01",   # RTH trade: signal bar, fill bar
            "2026-06-02 06:00", "2026-06-02 06:01",   # ASIA trade: signal bar, fill bar
        ]
    )
    data = pd.DataFrame(
        {
            "Open":  [100.0, 100.0, 100.0, 100.0],
            "High":  [101.0, 200.0, 101.0, 200.0],   # signal bars: H-L range -> nonzero vol; fill bars hit TP
            "Low":   [99.0, 99.0, 99.0, 99.0],
            "Close": [100.0, 100.0, 100.0, 100.0],
        },
        index=idx,
    )
    signals = pd.DataFrame(
        {
            "entry_long":  [True, False, True, False],
            "entry_short": [False, False, False, False],
        },
        index=idx,
    )
    cfg = {"tick_size": 0.25, "point_value": POINT_VALUE, "fee": FEE,
           "slippage_eta": ETA, "conservative_tp_fill": True, "symbol": "NQ"}

    off = VectorizedBacktester({**cfg}).run(data, signals, tp_ticks=4, sl_ticks=8)
    on = VectorizedBacktester({**cfg, "tod_slippage": True}).run(data, signals, tp_ticks=4, sl_ticks=8)

    off = off.sort_values("EntryTime").reset_index(drop=True)
    on = on.sort_values("EntryTime").reset_index(drop=True)
    assert len(off) == len(on) == 2

    # RTH entry (mult 1.0): the production ON path is byte-identical to OFF.
    assert on.loc[0, "EntryPrice"] == off.loc[0, "EntryPrice"]

    # ASIA entry (mult 2.5): long entry = open*(1 + eta*mult*vol), so (entry-open) scales
    # linearly with mult; the ON/OFF ratio equals the scalar helper's multiplier, exactly.
    open_px = 100.0
    impact_off = off.loc[1, "EntryPrice"] - open_px
    impact_on = on.loc[1, "EntryPrice"] - open_px
    assert impact_off > 0.0
    asia_et = datetime(2026, 6, 2, 2, 0, tzinfo=ZoneInfo("America/New_York"))
    expected_mult = session_slippage_multiplier(asia_et)  # 2.5
    assert expected_mult == 2.5
    assert impact_on / impact_off == pytest.approx(expected_mult, rel=1e-9)
