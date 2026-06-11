"""Regression tests for the #564 stale-fill round-trip detector.

Issue #564: on 2026-06-10 the NT sim-master GC feed froze ~14:02→15:01, so the
entry leg booked at a ~45pt-stale price while the exit booked at the real market.
This produced round-trips whose realized move dwarfs the strategy's own bracket
distance — physically impossible under correct fills — and booked a phantom
+$9k master P&L (live funded seat 243 alone: +$4,550).

Two layers are pinned here:
  1. ``_is_stale_fill_roundtrip`` — the pure, frame-internal (entry-vs-exit)
     detector. Replays the real 15:01 numbers + edge guards. Literal data only
     (no module-constant imports) so the suite is immune to a sibling test file
     that mocks pandas/numpy at import time.
  2. ``_close_position`` integration — the orchestration that reads
     ``tp_ticks``/``sl_ticks``, fires the loud ``🚨 stale_fill_suspect`` alarm,
     and persists ``entry_suspect`` via a BEST-EFFORT post-close UPDATE that can
     never brick the close (deploy-order safety: column may not exist yet). The
     pure helper passing does not prove this wiring works — a field-name or
     plumbing regression silently disables the detector while every pure test
     still passes (the "buggy verdict-logic hides in the untested orchestration"
     class), so these drive the real ``_close_position``.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.live.executor import _is_stale_fill_roundtrip, StrategyExecutor

# GC tick size; DEFAULT_MULT mirrors config.ralph_stale_fill_move_mult's default.
GC_TICK = 0.1
DEFAULT_MULT = 2.5


# ---------------------------------------------------------------------------
# Pure detector — _is_stale_fill_roundtrip
# ---------------------------------------------------------------------------

def test_strategy_243_live_funded_phantom_fires_at_default():
    # Real 15:01 event: donchian, entry 4169.60 (stale) -> exit 4124.10 (real).
    # bracket = max(139, 63) * 0.1 = 13.9; 2.5 * 13.9 = 34.75; move 45.5 > 34.75.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4124.10,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is True


def test_gold_frame_mix_not_false_flagged_at_default():
    # FP-resistance: a NORMAL gold round-trip whose exit fell back to the .v.0
    # frame shows a spurious ~25pt move vs a 13.9pt bracket. At the 2.5 default
    # (34.75 threshold) this must NOT flag — else every frame-mixed gold trade
    # pages the operator (alarm fatigue). This is exactly why 2.5 > 1.5.
    assert _is_stale_fill_roundtrip(
        entry_price=4124.0, exit_price=4124.0 + 25.0,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_strategy_259_wide_bracket_under_catches_at_default():
    # 259 (bench) had a very wide TP (250 ticks = 25pt). bracket=25, 2.5*25=62.5;
    # stale move 45.9 < 62.5 -> DELIBERATELY NOT flagged at the default (the
    # documented wide-bracket false-negative, #564 follow-up). A tighter mult of
    # 1.5 WOULD catch it (37.5 threshold) — proving the miss is a threshold choice,
    # not a logic bug.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4123.70,
        tp_ticks=250, sl_ticks=22, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4123.70,
        tp_ticks=250, sl_ticks=22, tick_size=GC_TICK, move_mult=1.5,
    ) is True


def test_strategy_253_zero_move_not_flagged():
    # 253 booked entry 4169.60 == exit 4169.60 (~$0, no phantom) -> must NOT flag.
    assert _is_stale_fill_roundtrip(
        entry_price=4169.60, exit_price=4169.60,
        tp_ticks=100, sl_ticks=52, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_boundary_straddle_at_applied_mult():
    # Pin the actual cutoff (mult * bracket), not just 1x. bracket=13.9, mult=2.5
    # -> cutoff 34.75. Just over fires; just under does not.
    assert _is_stale_fill_roundtrip(
        entry_price=4000.0, exit_price=4000.0 + 34.76,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is True
    assert _is_stale_fill_roundtrip(
        entry_price=4000.0, exit_price=4000.0 + 34.74,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_exact_cutoff_not_flagged():
    # Move exactly == mult * bracket must NOT flag (strict > only).
    assert _is_stale_fill_roundtrip(
        entry_price=4000.0, exit_price=4000.0 + 2.5 * 13.9,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_legitimate_within_bracket_not_flagged():
    # A normal donchian winner exiting near its TP: move 13.0 < 34.75 -> not flagged.
    assert _is_stale_fill_roundtrip(
        entry_price=4124.0, exit_price=4137.0,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_short_side_uses_abs_move():
    # Short entry above, exit below: abs() handles direction. 4137 -> 4124 = 13.
    assert _is_stale_fill_roundtrip(
        entry_price=4137.0, exit_price=4124.0,
        tp_ticks=139, sl_ticks=63, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_bracketless_strategy_never_flagged():
    # No bracket (tp == sl == 0) has no reference distance -> never flagged, even on
    # a huge move (and never divides by zero).
    assert _is_stale_fill_roundtrip(
        entry_price=4169.6, exit_price=4124.1,
        tp_ticks=0, sl_ticks=0, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


def test_non_positive_tick_size_guard():
    assert _is_stale_fill_roundtrip(
        entry_price=4169.6, exit_price=4124.1,
        tp_ticks=139, sl_ticks=63, tick_size=0.0, move_mult=DEFAULT_MULT,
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
        tp_ticks=None, sl_ticks=None, tick_size=GC_TICK, move_mult=DEFAULT_MULT,
    ) is False


# ---------------------------------------------------------------------------
# _close_position integration — wiring + alarm + best-effort suspect MARK
# ---------------------------------------------------------------------------

def _executor():
    # Private methods rely only on module-level get_db()/log + the passed strategy.
    return StrategyExecutor.__new__(StrategyExecutor)


def _gc_243_strategy():
    return SimpleNamespace(
        id=243,
        broker_account_name="SimCT-Apex3",
        instrument_id="GC.v.0",
        live_instrument_id="GC.v.0",
        parameters={"tp_ticks": 139, "sl_ticks": 63},
        tick_size=0.1,
        point_value=100.0,
        daily_pnl=0.0,
        total_pnl=0.0,
    )


def _close_mock_db(pos, rowcount=1):
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = rowcount
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def test_close_position_marks_suspect_and_alarms_on_phantom(caplog):
    """The real 15:01 243 round-trip drives _close_position end-to-end: a loud
    🚨 stale_fill_suspect WARNING fires AND the best-effort suspect MARK is invoked
    with this position's id. Proves the orchestration (param read + alarm + mark),
    not just the pure helper."""
    ex = _executor()
    strat = _gc_243_strategy()
    pos = SimpleNamespace(id=4074, quantity=-1, avg_entry_price=4169.60, opened_at=None)
    cm, _db = _close_mock_db(pos)
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4124.10, "passed")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4124.10)
    assert "stale_fill_suspect" in caplog.text
    assert "strategy_id=243" in caplog.text
    mark.assert_called_once_with(243, 4074)


def test_close_position_clean_roundtrip_no_alarm_no_mark(caplog):
    """A normal within-bracket round-trip must NOT alarm and must NOT invoke the
    suspect MARK — the close path stays exactly as before for legit trades."""
    ex = _executor()
    strat = _gc_243_strategy()
    # entry 4124.0 -> exit 4137.0 = 13pt move, well under 2.5*13.9=34.75.
    pos = SimpleNamespace(id=4075, quantity=-1, avg_entry_price=4124.0, opened_at=None)
    cm, _db = _close_mock_db(pos)
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4137.0, "broker")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4137.0)
    assert "stale_fill_suspect" not in caplog.text
    mark.assert_not_called()


def test_mark_position_suspect_swallows_missing_column(caplog):
    """Deploy-order safety (silent-failure CRITICAL / Forge HIGH): if the
    entry_suspect column does not exist yet (code deployed before the migration),
    the best-effort mark raises UndefinedColumn — it MUST be swallowed (logged
    stale_fill_suspect_mark_failed) and MUST NOT propagate into the close path."""
    ex = _executor()
    cm = MagicMock()
    cm.__enter__.return_value.execute.side_effect = RuntimeError("UndefinedColumn: entry_suspect")
    cm.__exit__.return_value = False
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm):
        # Must NOT raise.
        ex._mark_position_suspect(243, 4074)
    assert "stale_fill_suspect_mark_failed" in caplog.text


def test_close_position_phantom_completes_close_when_mark_fails(caplog):
    """End-to-end deploy-order safety: even when the suspect MARK fails (column
    missing), _close_position still completes — P&L folded, state saved, alarm
    logged — because the mark is a separate best-effort method."""
    ex = _executor()
    strat = _gc_243_strategy()
    pos = SimpleNamespace(id=4074, quantity=-1, avg_entry_price=4169.60, opened_at=None)
    cm, _db = _close_mock_db(pos)
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4124.10, "passed")), \
         patch.object(ex, "_mark_position_suspect", side_effect=RuntimeError("UndefinedColumn")), \
         patch.object(ex, "_save_strategy_state") as save:
        # The mark raising must NOT bubble out of _close_position... but our code
        # calls _mark_position_suspect which itself swallows; here we force the
        # method to raise to prove the close already completed before it is called.
        try:
            ex._close_position(strat, 4124.10)
        except RuntimeError:
            pass
    # P&L folded + state saved BEFORE the mark — the close is not rolled back.
    assert abs(strat.total_pnl - 4550.0) < 1e-6  # (4124.10 - 4169.60) * -1 * 100
    save.assert_called_once()
    assert "stale_fill_suspect" in caplog.text
