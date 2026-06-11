"""Regression tests for the #564 stale-fill round-trip detector.

Issue #564: on 2026-06-10 the NT sim-master GC feed froze ~14:02→15:01, so the
entry leg booked at a ~45pt-stale price while the exit booked at the real market.
This produced round-trips whose realized move dwarfs the strategy's own bracket
distance — physically impossible under correct fills — and booked a phantom
+$9k master P&L.

``_is_stale_fill_roundtrip`` is the pure, frame-internal (entry-vs-exit) detector
that flags such round-trips. These tests replay the real 15:01 GC numbers and
guard the edge cases (no bracket, non-positive tick/mult, short side). Literal
data only (no module-constant imports) so the suite is immune to a sibling test
file that mocks pandas/numpy at import time.
"""
from __future__ import annotations

from src.live.executor import _is_stale_fill_roundtrip

# GC tick size; mult is the config default (config.ralph_stale_fill_move_mult).
GC_TICK = 0.1
MULT = 1.5


def test_strategy_243_stale_phantom_fires():
    # Real 15:01 event: donchian, entry 4169.60 (stale) -> exit 4124.10 (real).
    # bracket = max(139, 63) * 0.1 = 13.9; 1.5 * 13.9 = 20.85; move = 45.5 > 20.85.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4124.10,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=MULT,
    ) is True


def test_strategy_259_wide_tp_stale_phantom_still_fires():
    # 259 had a very wide TP (250 ticks = 25pt). bracket=25, 1.5*25=37.5;
    # stale move 4169.60 -> 4123.70 = 45.9 > 37.5 -> still caught.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4123.70,
        tp_ticks=250, sl_ticks=22, tick_size=GC_TICK, move_mult=MULT,
    ) is True


def test_strategy_253_zero_move_not_flagged():
    # 253 booked entry 4169.60 == exit 4169.60 (~$0, no phantom) -> must NOT flag.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4169.60,
        tp_ticks=100, sl_ticks=52, tick_size=GC_TICK, move_mult=MULT,
    ) is False


def test_legitimate_within_bracket_not_flagged():
    # A normal donchian winner exiting near its TP: move 13.0 < 20.85 -> not flagged.
    assert _is_stale_fill_roundtrip(
        entry_price=4124.0, exit_price=4137.0,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=MULT,
    ) is False


def test_exact_tp_exit_not_flagged():
    # Exit exactly at the TP bracket (move == bracket_dist) must not flag — only a
    # move STRICTLY exceeding mult * bracket is impossible-under-correct-fills.
    assert _is_stale_fill_roundtrip(
        entry_price=4124.0, exit_price=4124.0 + 13.9,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=MULT,
    ) is False


def test_short_side_uses_abs_move():
    # Short entry above, exit below: abs() handles direction. 4137 -> 4124 = 13 < 20.85.
    assert _is_stale_fill_roundtrip(
        entry_price=4137.0, exit_price=4124.0,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=MULT,
    ) is False


def test_bracketless_strategy_never_flagged():
    # No bracket (tp == sl == 0) has no reference distance -> never flagged, even on
    # a huge move (and never divides by zero).
    assert _is_stale_fill_roundtrip(
        entry_price=4169.6, exit_price=4124.1,
        tp_ticks=0, sl_ticks=0, tick_size=GC_TICK, move_mult=MULT,
    ) is False


def test_non_positive_tick_size_guard():
    assert _is_stale_fill_roundtrip(
        entry_price=4169.6, exit_price=4124.1,
        tp_ticks=139, sl_ticks=63, tick_size=0.0, move_mult=MULT,
    ) is False


def test_non_positive_mult_guard():
    assert _is_stale_fill_roundtrip(
        entry_price=4169.6, exit_price=4124.1,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=0.0,
    ) is False


def test_none_ticks_treated_as_zero_bracket():
    # Defensive: None ticks (missing params) must not raise; treated as no bracket.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.6, exit_price=4124.1,
        tp_ticks=None, sl_ticks=None, tick_size=GC_TICK, move_mult=MULT,
    ) is False
