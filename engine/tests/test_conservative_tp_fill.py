"""Regression tests for issue #494 (PRD §10 risk S8).

The shared `VectorizedBacktester` applied adverse volatility slippage to entries,
stop exits, and session/data-end exits, but filled take-profit exits at the EXACT
target with no slippage — making a "conservative" (pessimistic-tier) fill worst-case
only on the losing side. These tests pin the new `conservative_tp_fill` flag:

  * OFF (default for every existing caller) → TP fills at the exact target,
    byte-identical to prior behavior.
  * ON → a mere touch remains live until trade-through (or an open beyond the
    limit), then fills at the exact limit price; limit-price semantics are never
    violated. The flag touches ONLY take-profit fill/no-fill behavior.

These call `run_backtest_numba` directly with a hand-crafted volatility array so the
assertions are exact (no dependence on the internal 14-period ATR proxy).

Pollution-immune: several sibling engine tests stub ``sys.modules["pandas"]`` /
``["numpy"]`` with MagicMocks at import time. Drop any such stub (numpy before
pandas) before importing the module under test.
"""

from __future__ import annotations

import sys


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas"):  # numpy first — pandas imports it
    _drop_if_mocked(_m)

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from src.backtest.vectorized import (  # noqa: E402
    EXIT_SL,
    EXIT_TP,
    run_backtest_numba,
)

# Fixed model constants for exact arithmetic.
ETA = 0.1
VOL = 0.01          # impact = ETA * VOL = 0.001
IMPACT = ETA * VOL
POINT_VALUE = 20.0
FEE = 4.0
TICK = 0.25
TP_TICKS = 40       # tp_dist = 10.0
SL_TICKS = 20       # sl_dist = 5.0
TP_DIST = TP_TICKS * TICK
SL_DIST = SL_TICKS * TICK


def _arrays(n: int):
    """n bars, flat 100.0 OHLC, no session-close, constant volatility."""
    opens = np.full(n, 100.0, dtype=np.float64)
    highs = np.full(n, 100.0, dtype=np.float64)
    lows = np.full(n, 100.0, dtype=np.float64)
    closes = np.full(n, 100.0, dtype=np.float64)
    is_sc = np.zeros(n, dtype=np.bool_)
    vol = np.full(n, VOL, dtype=np.float64)
    return opens, highs, lows, closes, is_sc, vol


def _run(entry_long, entry_short, highs, lows, closes, conservative_tp_fill, is_sc=None):
    opens, _h, _l, _c, default_sc, vol = _arrays(len(highs))
    if is_sc is not None:
        default_sc = np.asarray(is_sc, dtype=np.bool_)
    el = np.asarray(entry_long, dtype=np.bool_)
    es = np.asarray(entry_short, dtype=np.bool_)
    sig_idx = np.where(el | es)[0].astype(np.int64)
    eta_mult = np.ones(len(highs), dtype=np.float64)
    return run_backtest_numba(
        opens, np.asarray(highs, dtype=np.float64), np.asarray(lows, dtype=np.float64),
        np.asarray(closes, dtype=np.float64), el, es, default_sc, default_sc, vol, sig_idx,
        TP_DIST, SL_DIST, POINT_VALUE, FEE, ETA, eta_mult, conservative_tp_fill,
    )


def test_long_tp_optimistic_default_fills_exact_target():
    """Flag OFF (default): long TP fills at the exact target — prior behavior."""
    # entry at bar0 → fills at open[1]=100*(1+impact); TP spike at bar1.
    highs = [100.0, 200.0, 100.0, 100.0]
    lows = [100.0, 99.0, 100.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    (_ei, _xi, _dir, entry_px, exit_px, reasons, _p, _m, n) = _run(
        [True, False, False, False], [False] * 4, highs, lows, closes, False
    )
    assert n == 1
    assert reasons[0] == EXIT_TP
    entry = 100.0 * (1.0 + IMPACT)
    target = entry + TP_DIST
    assert exit_px[0] == pytest.approx(target, rel=0, abs=1e-9)


def test_long_tp_trade_through_fills_at_limit_not_below_it():
    """A traded-through long TP respects the resting sell-limit price."""
    highs = [100.0, 200.0, 100.0, 100.0]
    lows = [100.0, 99.0, 100.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    (_ei, _xi, _dir, entry_px, exit_px, reasons, profits, _m, n) = _run(
        [True, False, False, False], [False] * 4, highs, lows, closes, True
    )
    assert n == 1 and reasons[0] == EXIT_TP
    entry = 100.0 * (1.0 + IMPACT)
    target = entry + TP_DIST
    assert exit_px[0] == pytest.approx(target, abs=1e-9)
    assert profits[0] == pytest.approx((target - entry) * POINT_VALUE - FEE)


def test_short_tp_trade_through_fills_at_limit_not_above_it():
    """A traded-through short TP respects the resting buy-limit price."""
    # entry_short at bar0 → fills at open[1]=100*(1-impact); TP drop at bar1.
    highs = [100.0, 100.0, 100.0, 100.0]
    lows = [100.0, 50.0, 100.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    (_ei, _xi, _dir, entry_px, exit_px, reasons, _p, _m, n) = _run(
        [False] * 4, [True, False, False, False], highs, lows, closes, True
    )
    assert n == 1 and reasons[0] == EXIT_TP
    entry = 100.0 * (1.0 - IMPACT)
    target = entry - TP_DIST
    assert exit_px[0] == pytest.approx(target, abs=1e-9)


def test_touched_but_not_traded_through_tp_remains_live_until_next_exit():
    entry = 100.0 * (1.0 + IMPACT)
    target = entry + TP_DIST
    highs = [100.0, target, target * (1.0 + IMPACT) + 0.01, 100.0]
    lows = [100.0, 99.5, 99.5, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    result = _run(
        [True, False, False, False], [False] * 4, highs, lows, closes, True
    )
    assert result[8] == 1 and result[5][0] == EXIT_TP
    assert result[1][0] == 2  # bar 1 touch was rejected; bar 2 traded through
    assert result[4][0] == pytest.approx(target, abs=1e-9)


def test_short_tp_optimistic_default_fills_exact_target():
    """Flag OFF: short TP fills at the exact target."""
    highs = [100.0, 100.0, 100.0, 100.0]
    lows = [100.0, 50.0, 100.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    (_ei, _xi, _dir, entry_px, exit_px, reasons, _p, _m, n) = _run(
        [False] * 4, [True, False, False, False], highs, lows, closes, False
    )
    assert n == 1 and reasons[0] == EXIT_TP
    entry = 100.0 * (1.0 - IMPACT)
    target = entry - TP_DIST
    assert exit_px[0] == pytest.approx(target, abs=1e-9)


def test_flag_touches_only_tp_sl_exit_unchanged():
    """The flag must NOT alter non-TP exits — an SL exit is identical ON vs OFF."""
    # Long entry, then a stop-out at bar1 (low pierces the stop, no TP).
    highs = [100.0, 100.5, 100.0, 100.0]
    lows = [100.0, 50.0, 100.0, 100.0]      # deep low → SL hit
    closes = [100.0, 100.0, 100.0, 100.0]
    off = _run([True, False, False, False], [False] * 4, highs, lows, closes, False)
    on = _run([True, False, False, False], [False] * 4, highs, lows, closes, True)
    assert off[8] == 1 and on[8] == 1
    assert off[5][0] == EXIT_SL and on[5][0] == EXIT_SL
    # exit price, profit, mae all byte-identical when the exit is not a TP
    assert off[4][0] == on[4][0]            # exit_prices
    assert off[6][0] == on[6][0]            # profits
    assert off[7][0] == on[7][0]            # maes


def test_session_close_exit_unchanged_by_flag():
    """pr-test gap: a SESSION_CLOSE exit must be byte-identical ON vs OFF.

    Same `(1±impact)` shape as the TP branch → the most plausible spot for a
    future copy-paste regression. Long entry, no TP/SL, session-close at bar 1.
    """
    from src.backtest.vectorized import EXIT_SESSION_CLOSE
    highs = [100.0, 100.5, 100.0, 100.0]      # < target 110.1 → no TP
    lows = [100.0, 99.5, 100.0, 100.0]        # > stop 95.1 → no SL
    closes = [100.0, 100.0, 100.0, 100.0]
    sc = [False, True, False, False]          # session close at the in-position bar
    off = _run([True, False, False, False], [False] * 4, highs, lows, closes, False, is_sc=sc)
    on = _run([True, False, False, False], [False] * 4, highs, lows, closes, True, is_sc=sc)
    assert off[8] == 1 and on[8] == 1
    assert off[5][0] == EXIT_SESSION_CLOSE and on[5][0] == EXIT_SESSION_CLOSE
    assert off[4][0] == on[4][0]              # exit_prices identical
    assert off[6][0] == on[6][0]              # profits identical
    assert off[7][0] == on[7][0]              # maes identical


def test_data_end_exit_unchanged_by_flag():
    """pr-test gap: a DATA_END exit (position open at final bar) is flag-invariant."""
    from src.backtest.vectorized import EXIT_DATA_END
    # No TP/SL/session for the whole frame → position rides to the end → DATA_END.
    highs = [100.0, 100.5, 100.5, 100.5]      # < target → never TP
    lows = [100.0, 99.5, 99.5, 99.5]          # > stop → never SL
    closes = [100.0, 100.0, 100.0, 100.2]
    off = _run([True, False, False, False], [False] * 4, highs, lows, closes, False)
    on = _run([True, False, False, False], [False] * 4, highs, lows, closes, True)
    assert off[8] == 1 and on[8] == 1
    assert off[5][0] == EXIT_DATA_END and on[5][0] == EXIT_DATA_END
    assert off[4][0] == on[4][0]              # exit_prices identical
    assert off[6][0] == on[6][0]              # profits identical
    assert off[7][0] == on[7][0]              # maes identical


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
