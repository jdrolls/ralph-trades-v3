"""Regression tests for issue #834 (H8) — realistic backtest fill/fee model.

The discovery backtester was optimistic on two exit tails and undercharged
commissions:

  * **SL never gapped through** — a stop-out always filled at
    ``stop*(1 ∓ impact)`` even when the bar OPENED far beyond the stop (a true
    overnight/session gap), so losses were tail-truncated and Apex trailing-DD
    survival was overstated.
  * **Fees ~⅓ of the true round-trip** — ``INSTRUMENT_CONFIG.fee`` is a PER-SIDE
    commission (apex.py: ES=1.55/side) but the P&L loop subtracted it ONCE per
    round-trip.

Both are now gated behind the ``realistic_fill`` master switch (default OFF →
byte-identical to prior behavior). These tests pin:

  * SL gap-through fills at the gapped open (worse) ON, at the stop OFF;
  * a non-gap stop-out is byte-identical ON vs OFF;
  * the master switch flips conservative_tp_fill / tod_slippage defaults;
  * the round-trip fee = 2× the per-side commission (+ optional exchange/NFA
    adder), and is verbatim when the switch is OFF.

Numba-direct calls use hand-crafted OHLC so the fill arithmetic is exact.

Pollution-immune: sibling engine tests stub ``sys.modules["pandas"]`` /
``["numpy"]`` with MagicMocks at import time; drop any such stub first.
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

import pandas as pd  # noqa: E402

from src.backtest.vectorized import (  # noqa: E402
    EXIT_SL,
    VectorizedBacktester,
    VectorizedBacktesterLegacy,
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


def _run(opens, highs, lows, closes, entry_long, entry_short, realistic_fill):
    """Call the numba core directly with fully hand-crafted OHLC arrays."""
    n = len(opens)
    opens = np.asarray(opens, dtype=np.float64)
    highs = np.asarray(highs, dtype=np.float64)
    lows = np.asarray(lows, dtype=np.float64)
    closes = np.asarray(closes, dtype=np.float64)
    is_sc = np.zeros(n, dtype=np.bool_)
    vol = np.full(n, VOL, dtype=np.float64)
    el = np.asarray(entry_long, dtype=np.bool_)
    es = np.asarray(entry_short, dtype=np.bool_)
    sig_idx = np.where(el | es)[0].astype(np.int64)
    eta_mult = np.ones(n, dtype=np.float64)
    return run_backtest_numba(
        opens, highs, lows, closes, el, es, is_sc, is_sc, vol, sig_idx,
        TP_DIST, SL_DIST, POINT_VALUE, FEE, ETA, eta_mult,
        False,            # conservative_tp_fill (isolate the SL path)
        realistic_fill,
    )


# ── SL gap-through ───────────────────────────────────────────────────────────

def test_long_sl_gap_through_fills_at_gapped_open():
    """Long: bar OPENS below the stop → realistic fill anchors to the gapped open."""
    # Entry at bar0 fills at opens[1]=100 → entry≈100.1, stop≈95.1.
    # bar1: no exit. bar2: opens at 90 (gaps through the ~95.1 stop), low 88.
    opens = [100.0, 100.0, 90.0, 100.0]
    highs = [100.0, 100.5, 100.0, 100.0]
    lows = [100.0, 99.5, 88.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    el = [True, False, False, False]

    off = _run(opens, highs, lows, closes, el, [False] * 4, realistic_fill=False)
    on = _run(opens, highs, lows, closes, el, [False] * 4, realistic_fill=True)
    assert off[8] == 1 and on[8] == 1
    assert off[5][0] == EXIT_SL and on[5][0] == EXIT_SL

    entry = 100.0 * (1.0 + IMPACT)
    stop = entry - SL_DIST
    # OFF: anchored to the stop.
    assert off[4][0] == pytest.approx(stop * (1.0 - IMPACT), abs=1e-9)
    # ON: anchored to the gapped open (90), which is far worse than the stop.
    assert on[4][0] == pytest.approx(90.0 * (1.0 - IMPACT), abs=1e-9)
    assert on[4][0] < off[4][0]              # worse fill
    assert on[6][0] < off[6][0]              # bigger realized loss (the tail we were truncating)
    # MAE tracks the true gapped excursion (to the bar low) under the switch,
    # while OFF stays anchored to sl_dist.
    assert off[7][0] == pytest.approx(SL_DIST * POINT_VALUE, abs=1e-9)
    assert on[7][0] == pytest.approx((entry - 88.0) * POINT_VALUE, abs=1e-6)
    assert on[7][0] > off[7][0]


def test_short_sl_gap_through_fills_at_gapped_open():
    """Short: bar OPENS above the stop → realistic fill anchors to the gapped open."""
    # entry_short at bar0 fills at opens[1]=100 → entry≈99.9, stop≈104.9.
    # bar1: no exit. bar2: opens at 115 (gaps up through the stop), high 120.
    opens = [100.0, 100.0, 115.0, 100.0]
    highs = [100.0, 100.5, 120.0, 100.0]
    lows = [100.0, 99.5, 100.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    es = [True, False, False, False]

    off = _run(opens, highs, lows, closes, [False] * 4, es, realistic_fill=False)
    on = _run(opens, highs, lows, closes, [False] * 4, es, realistic_fill=True)
    assert off[8] == 1 and on[8] == 1
    assert off[5][0] == EXIT_SL and on[5][0] == EXIT_SL

    entry = 100.0 * (1.0 - IMPACT)
    stop = entry + SL_DIST
    assert off[4][0] == pytest.approx(stop * (1.0 + IMPACT), abs=1e-9)
    assert on[4][0] == pytest.approx(115.0 * (1.0 + IMPACT), abs=1e-9)
    assert on[4][0] > off[4][0]              # short bought back higher = worse
    assert on[6][0] < off[6][0]              # bigger realized loss


def test_non_gap_sl_fill_and_profit_identical():
    """When the bar OPENS at/above the stop (no gap), the FILL and PROFIT are
    flag-invariant — the fill anchors to the stop regardless of the switch.

    (MAE is a separate axis: under the switch it tracks the true adverse
    excursion to the bar low, which is asserted below.)
    """
    # bar2 opens at 100 (above the ~95.1 stop) but the low pierces the stop → NOT a gap.
    opens = [100.0, 100.0, 100.0, 100.0]
    highs = [100.0, 100.5, 100.5, 100.0]
    lows = [100.0, 99.5, 90.0, 100.0]        # low pierces stop, open did not gap
    closes = [100.0, 100.0, 100.0, 100.0]
    el = [True, False, False, False]

    off = _run(opens, highs, lows, closes, el, [False] * 4, realistic_fill=False)
    on = _run(opens, highs, lows, closes, el, [False] * 4, realistic_fill=True)
    assert off[8] == 1 and on[8] == 1
    assert off[5][0] == EXIT_SL and on[5][0] == EXIT_SL
    entry = 100.0 * (1.0 + IMPACT)
    stop = entry - SL_DIST
    # Fill anchors to the stop (open did NOT gap) → identical price & profit ON vs OFF.
    assert on[4][0] == pytest.approx(stop * (1.0 - IMPACT), abs=1e-9)
    assert off[4][0] == on[4][0]             # exit price identical
    assert off[6][0] == on[6][0]             # profit identical
    # MAE: OFF anchors to sl_dist; ON tracks the true excursion to the low (90).
    assert off[7][0] == pytest.approx(SL_DIST * POINT_VALUE, abs=1e-9)
    assert on[7][0] == pytest.approx((entry - 90.0) * POINT_VALUE, abs=1e-6)


# ── Round-trip fee correction (__init__) ─────────────────────────────────────

def _cfg(**overrides):
    base = {"tick_size": 0.25, "point_value": 50.0, "fee": 1.55, "slippage_eta": 0.1}
    base.update(overrides)
    return base


def test_fee_verbatim_when_realistic_off():
    """OFF: fee used exactly as supplied (byte-identical to prior behavior)."""
    bt = VectorizedBacktester(_cfg())
    assert bt.fee == pytest.approx(1.55)
    assert bt.realistic_fill is False
    assert bt.conservative_tp_fill is False
    assert bt.tod_slippage is False


def test_fee_round_trip_doubles_per_side_when_realistic_on():
    """ON: per-side commission is charged on BOTH legs (≈2× the old undercharge)."""
    bt = VectorizedBacktester(_cfg(realistic_fill=True))
    assert bt.fee == pytest.approx(1.55 * 2.0)
    # master switch flips the sibling levers on by default
    assert bt.conservative_tp_fill is True
    assert bt.tod_slippage is True


def test_fee_exchange_nfa_adder_included_per_side():
    """ON: the optional exchange+NFA per-side adder is applied to both legs."""
    bt = VectorizedBacktester(_cfg(realistic_fill=True, fee_exchange_nfa_per_side=0.35))
    assert bt.fee == pytest.approx((1.55 + 0.35) * 2.0)


def test_master_switch_overridable():
    """Sibling levers remain individually overridable under the master switch."""
    bt = VectorizedBacktester(_cfg(realistic_fill=True, conservative_tp_fill=False))
    assert bt.realistic_fill is True
    assert bt.conservative_tp_fill is False   # explicit override wins
    assert bt.tod_slippage is True            # still defaulted from the master switch


def test_fee_4_0_fallback_default_not_doubled():
    """No `fee` key → the 4.0 fallback is round-trip already and must NOT double."""
    cfg = {"tick_size": 0.25, "point_value": 50.0, "realistic_fill": True}
    bt = VectorizedBacktester(cfg)
    assert bt.fee == pytest.approx(4.0)                       # not 8.0
    bt2 = VectorizedBacktester({**cfg, "fee_exchange_nfa_per_side": 0.5})
    assert bt2.fee == pytest.approx(4.0 + 0.5 * 2.0)          # adder still per-side ×2


# ── numba default-arg back-compat ────────────────────────────────────────────

def test_numba_default_arg_omitted_is_off():
    """Calling run_backtest_numba WITHOUT realistic_fill uses the OFF default."""
    # Long gap scenario, but omit the trailing arg → must fill at the stop (OFF).
    opens = np.array([100.0, 100.0, 90.0, 100.0], dtype=np.float64)
    highs = np.array([100.0, 100.5, 100.0, 100.0], dtype=np.float64)
    lows = np.array([100.0, 99.5, 88.0, 100.0], dtype=np.float64)
    closes = np.array([100.0, 100.0, 100.0, 100.0], dtype=np.float64)
    el = np.array([True, False, False, False], dtype=np.bool_)
    es = np.zeros(4, dtype=np.bool_)
    sig_idx = np.where(el | es)[0].astype(np.int64)
    vol = np.full(4, VOL, dtype=np.float64)
    eta_mult = np.ones(4, dtype=np.float64)
    res = run_backtest_numba(
        opens, highs, lows, closes, el, es, np.zeros(4, dtype=np.bool_), np.zeros(4, dtype=np.bool_), vol, sig_idx,
        TP_DIST, SL_DIST, POINT_VALUE, FEE, ETA, eta_mult, False,  # no realistic_fill
    )
    assert res[8] == 1 and res[5][0] == EXIT_SL
    entry = 100.0 * (1.0 + IMPACT)
    stop = entry - SL_DIST
    assert res[4][0] == pytest.approx(stop * (1.0 - IMPACT), abs=1e-9)  # stop, not the 90 gap


# ── Legacy fallback backtester parity ────────────────────────────────────────

def _legacy_df(opens, highs, lows, closes):
    # 10:00 ET (14:00 UTC), 1-min bars — well inside the session (no close exit).
    idx = pd.date_range("2025-06-02 14:00:00", periods=len(opens), freq="1min", tz="UTC")
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes}, index=idx
    )


def test_legacy_sl_gap_through_fills_worse_than_stop():
    """Legacy fallback: gap-through fills strictly worse ON than OFF (real-money code)."""
    opens = [100.0, 100.0, 90.0, 100.0]
    highs = [100.0, 100.5, 100.0, 100.0]
    lows = [100.0, 99.5, 88.0, 100.0]
    closes = [100.0, 100.0, 100.0, 100.0]
    data = _legacy_df(opens, highs, lows, closes)
    signals = pd.DataFrame(
        {
            "entry_long": [True, False, False, False],
            "entry_short": [False] * 4,
            "exit_long": [False] * 4,
            "exit_short": [False] * 4,
        },
        index=data.index,
    )
    base = {"tick_size": TICK, "point_value": POINT_VALUE, "fee": 1.55, "slippage_eta": ETA}
    off = VectorizedBacktesterLegacy(base).run(data, signals, tp_ticks=TP_TICKS, sl_ticks=SL_TICKS)
    on = VectorizedBacktesterLegacy({**base, "realistic_fill": True}).run(
        data, signals, tp_ticks=TP_TICKS, sl_ticks=SL_TICKS
    )
    assert len(off) == 1 and len(on) == 1
    assert off.iloc[0]["ExitReason"] == "SL" and on.iloc[0]["ExitReason"] == "SL"
    # ON anchors to the gapped open (90) → strictly worse fill and larger loss.
    assert on.iloc[0]["ExitPrice"] < off.iloc[0]["ExitPrice"]
    assert on.iloc[0]["Profit"] < off.iloc[0]["Profit"]
    # ON also charges the round-trip fee (1.55 per side ×2) vs OFF's single 1.55.
    assert VectorizedBacktesterLegacy({**base, "realistic_fill": True}).fee == pytest.approx(3.10)
    assert VectorizedBacktesterLegacy(base).fee == pytest.approx(1.55)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
