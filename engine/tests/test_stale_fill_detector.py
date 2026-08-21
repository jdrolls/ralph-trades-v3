"""Regression tests for the #564 stale-fill round-trip detector + #570 v2.

Issue #564: on 2026-06-10 the NT sim-master GC feed froze ~14:02→15:01, so the
entry leg booked at a ~45pt-stale price while the exit booked at the real market.
This produced round-trips whose realized move dwarfs the strategy's own bracket
distance — physically impossible under correct fills — and booked a phantom
+$9k master P&L (live funded seat 243 alone: +$4,550).

Issue #570 (v2) refines the detector with four robustness changes:
  • M1 exit-kind gate  — the detector fires ONLY on a bracket (TP/SL) exit; a
    market flatten can legitimately exceed the bracket, so it is never flagged.
  • M3 frame-consistent — entry vs exit resolved into one frame via
    ``entry_v0_mark`` + ``exit_source`` so gold's ~25pt ``.v.0`` basis offset is
    not a spurious move; this lets the default mult drop 2.5 -> 1.5.
  • M2 absolute cap    — a second OR-gate on the per-contract dollar move catches
    wide-bracket phantoms (259-class) the ratio is too loose for.
  • M4 qty-weighted    — ``_lookup_broker_entry_fill_price`` averages multi-fill
    entries by quantity instead of taking the first partial.

Layers pinned here:
  1. ``_frame_consistent_move`` / ``_is_stale_fill_roundtrip`` — pure detector.
  2. ``_close_position`` integration — the orchestration (param read, exit-kind
     gate, loud ``🚨 stale_fill_suspect`` alarm, best-effort ``entry_suspect``
     MARK) that the pure helpers do not prove.
  3. ``_lookup_broker_entry_fill_price`` — the qty-weighted entry-fill average.

Literal data only (no module-constant imports for numeric fixtures) so the suite
is immune to a sibling test file that mocks pandas/numpy at import time.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.live.executor import (
    _EXIT_KIND_BRACKET,
    _EXIT_KIND_FLATTEN,
    _frame_consistent_move,
    _is_stale_fill_roundtrip,
    StrategyExecutor,
)

# GC tick size; DEFAULT_MULT mirrors config.ralph_stale_fill_move_mult's #570 default.
GC_TICK = 0.1
GC_PV = 100.0
DEFAULT_MULT = 1.5
DEFAULT_ABS_CAP = 2800.0


# ---------------------------------------------------------------------------
# M3 — _frame_consistent_move (entry/exit resolved into one frame)
# ---------------------------------------------------------------------------

def test_fc_move_broker_exit_is_real_frame_delta():
    # A broker (real traded-contract) exit is already in the entry's frame: no
    # basis adjustment, move == |exit - entry|, even when a v0 mark is present.
    assert _frame_consistent_move(4124.0, 4137.0, "broker", 4149.0) == 13.0


def test_fc_move_passed_v0_fallback_basis_removed():
    # NORMAL gold round-trip whose exit fell back to the .v.0 frame: entry real
    # 4124.0, .v.0 mark at entry 4149.0 (basis 25), exit booked at the .v.0 close
    # ~4149.0. Raw |exit-entry|=25 (spurious), but the basis-corrected term is ~0,
    # so the frame-consistent move is ~0 — NOT a real move.
    assert _frame_consistent_move(4124.0, 4149.0, "passed", 4149.0) == 0.0


def test_fc_move_passed_already_real_not_double_corrected():
    # 7523's "passed" price is already real-frame (from _compute_bracket_exit_price).
    # The min() must pick the real-frame delta (13), NOT the basis-corrected one
    # (~|13-25|=12... here exit=4137 real, basis=25 -> |4112-4124|=12). min(13,12)=12
    # — still small, so a clean TP is never flagged regardless of which frame the
    # passed price was actually in. (False-positive-proof either way.)
    assert _frame_consistent_move(4124.0, 4137.0, "passed", 4149.0) == 12.0


def test_fc_move_null_v0_mark_is_plain_delta():
    # Non-gold / pre-#461: NULL v0 mark -> basis 0 -> plain |exit - entry|.
    assert _frame_consistent_move(4169.60, 4124.10, "passed", None) == 45.5


def test_fc_move_true_phantom_survives_in_both_frames():
    # A genuine stale-entry phantom moves far in BOTH frames, so the min stays
    # large. Frozen-feed: entry real 4169.6, v0 mark also frozen ~4169.6 (basis 0),
    # exit real 4124.1 -> 45.5 in both -> 45.5.
    assert _frame_consistent_move(4169.60, 4124.10, "passed", 4169.60) == 45.5


# ---------------------------------------------------------------------------
# Pure detector — _is_stale_fill_roundtrip (ratio gate, default mult 1.5)
# ---------------------------------------------------------------------------

def test_strategy_243_live_funded_phantom_fires_at_default():
    # Real 15:01 event: donchian, entry 4169.60 (stale) -> exit 4124.10 (real).
    # bracket = max(139,63)*0.1 = 13.9; 1.5*13.9 = 20.85; move 45.5 > 20.85 -> fire.
    assert _is_stale_fill_roundtrip(
        4169.60, 4124.10, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is True


def test_gold_frame_mix_not_false_flagged_at_tight_mult():
    # FP-resistance (M3): a NORMAL gold round-trip whose exit fell back to the
    # .v.0 frame shows a spurious ~25pt RAW move, but the frame-consistent move is
    # ~0. At the tight 1.5 default this MUST NOT flag — the whole reason 2.5 could
    # drop to 1.5. entry real 4124, v0 mark 4149 (basis 25), exit .v.0 4149.
    assert _is_stale_fill_roundtrip(
        4124.0, 4149.0, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="passed", entry_v0_mark=4149.0, point_value=GC_PV,
    ) is False


def test_zero_move_not_flagged():
    assert _is_stale_fill_roundtrip(
        4169.60, 4169.60, 100, 52, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is False


def test_legitimate_within_bracket_not_flagged():
    # Donchian winner exiting near TP: move 13.0 < 1.5*13.9=20.85 -> not flagged.
    assert _is_stale_fill_roundtrip(
        4124.0, 4137.0, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is False


def test_boundary_straddle_at_applied_mult():
    # Pin the cutoff (mult*bracket). bracket=13.9, mult=1.5 -> cutoff 20.85.
    assert _is_stale_fill_roundtrip(
        4000.0, 4000.0 + 20.86, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is True
    assert _is_stale_fill_roundtrip(
        4000.0, 4000.0 + 20.84, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is False


def test_exact_cutoff_not_flagged():
    # Move exactly == mult*bracket must NOT flag (strict > only). Disable abs cap
    # to isolate the ratio gate.
    assert _is_stale_fill_roundtrip(
        4000.0, 4000.0 + 1.5 * 13.9, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV, abs_move_cap_usd=0.0,
    ) is False


def test_short_side_uses_abs_move():
    assert _is_stale_fill_roundtrip(
        4137.0, 4124.0, 139, 63, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is False


# ---------------------------------------------------------------------------
# M2 — absolute per-contract dollar cap (second OR-gate)
# ---------------------------------------------------------------------------

def test_259_wide_bracket_phantom_caught_by_abs_cap():
    # 259-class wide bracket: tp=250 ticks=25pt -> ratio threshold 1.5*25=37.5pt.
    # A 30pt (~$3k) phantom is UNDER the ratio (30 < 37.5) but the abs cap fires:
    # 30*100=$3000 > $2800 AND move 30 > bracket 25.
    assert _is_stale_fill_roundtrip(
        4169.60, 4169.60 - 30.0, 250, 22, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV, abs_move_cap_usd=DEFAULT_ABS_CAP,
    ) is True


def test_259_wide_bracket_phantom_missed_when_abs_cap_disabled():
    # Proves the abs cap is LOAD-BEARING: with the cap disabled (0), the same 30pt
    # phantom slips under the 37.5pt ratio threshold -> not flagged.
    assert _is_stale_fill_roundtrip(
        4169.60, 4169.60 - 30.0, 250, 22, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV, abs_move_cap_usd=0.0,
    ) is False


def test_legit_wide_bracket_tp_not_flagged_by_abs_cap():
    # A legit at-bracket exit on an even wider bracket (tp=400 ticks=40pt, move 40pt
    # == bracket): move_dollars 40*100=$4000 > cap, BUT move (40) is NOT > bracket
    # (40), so the abs cap does NOT fire. Guards against flagging deep-TP winners.
    assert _is_stale_fill_roundtrip(
        4000.0, 4040.0, 400, 22, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV, abs_move_cap_usd=DEFAULT_ABS_CAP,
    ) is False


def test_abs_cap_disabled_when_point_value_zero():
    # No point_value -> cannot dollarize the move -> abs cap inert (ratio only).
    assert _is_stale_fill_roundtrip(
        4169.60, 4169.60 - 30.0, 250, 22, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=0.0, abs_move_cap_usd=DEFAULT_ABS_CAP,
    ) is False


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

def test_bracketless_strategy_never_flagged():
    assert _is_stale_fill_roundtrip(
        4169.6, 4124.1, 0, 0, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV, abs_move_cap_usd=DEFAULT_ABS_CAP,
    ) is False


def test_non_positive_tick_size_guard():
    assert _is_stale_fill_roundtrip(
        4169.6, 4124.1, 139, 63, 0.0, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is False


def test_non_positive_mult_guard():
    assert _is_stale_fill_roundtrip(
        4169.6, 4124.1, 139, 63, GC_TICK, 0.0,
        exit_source="broker", point_value=GC_PV,
    ) is False


def test_none_ticks_treated_as_zero_bracket():
    assert _is_stale_fill_roundtrip(
        4169.6, 4124.1, None, None, GC_TICK, DEFAULT_MULT,
        exit_source="broker", point_value=GC_PV,
    ) is False


# ---------------------------------------------------------------------------
# _close_position integration — exit-kind gate + alarm + best-effort MARK
# ---------------------------------------------------------------------------

def _executor():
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
    fetch_count = 0

    def _fetchone():
        nonlocal fetch_count
        fetch_count += 1
        return pos if fetch_count == 1 else (1,)

    db.execute.return_value.fetchone.side_effect = _fetchone
    db.execute.return_value.rowcount = rowcount
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _phantom_pos():
    # entry_v0_mark None -> plain-delta path; the freeze case (45.5pt) still fires.
    return SimpleNamespace(
        id=4074, quantity=-1, avg_entry_price=4169.60, opened_at=None,
        entry_v0_mark=None,
    )


def test_close_position_bracket_phantom_marks_and_alarms(caplog):
    """The real 15:01 243 round-trip on a BRACKET exit drives _close_position
    end-to-end: a loud 🚨 stale_fill_suspect WARNING fires AND the best-effort
    suspect MARK is invoked with this position's id."""
    ex = _executor()
    strat = _gc_243_strategy()
    cm, _db = _close_mock_db(_phantom_pos())
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4124.10, "broker")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4124.10, _EXIT_KIND_BRACKET)
    assert "stale_fill_suspect" in caplog.text
    assert "strategy_id=243" in caplog.text
    mark.assert_called_once_with(243, 4074)


def test_close_position_flatten_phantom_does_not_alarm(caplog):
    """M1 exit-kind gate: the SAME physically-large round-trip on a FLATTEN exit
    must NOT alarm and must NOT mark — a market flatten can legitimately exceed
    the bracket, so flagging it is alarm-fatigue noise."""
    ex = _executor()
    strat = _gc_243_strategy()
    cm, _db = _close_mock_db(_phantom_pos())
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4124.10, "broker")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4124.10, _EXIT_KIND_FLATTEN)
    assert "stale_fill_suspect" not in caplog.text
    mark.assert_not_called()


def test_close_position_default_exit_kind_is_flatten_fails_safe(caplog):
    """Omitting exit_kind defaults to flatten -> a new/unclassified caller cannot
    raise a spurious phantom alarm (the M1 fail-safe default)."""
    ex = _executor()
    strat = _gc_243_strategy()
    cm, _db = _close_mock_db(_phantom_pos())
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4124.10, "broker")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4124.10)  # no exit_kind
    assert "stale_fill_suspect" not in caplog.text
    mark.assert_not_called()


def test_close_position_gold_frame_mix_bracket_not_flagged(caplog):
    """M3 end-to-end: a normal gold BRACKET round-trip whose exit fell back to the
    .v.0 frame (passed) must NOT alarm at the tight 1.5 default — the frame-
    consistent compare removes the ~25pt basis offset."""
    ex = _executor()
    strat = _gc_243_strategy()
    pos = SimpleNamespace(
        id=4076, quantity=-1, avg_entry_price=4124.0, opened_at=None,
        entry_v0_mark=4149.0,  # basis 25
    )
    cm, _db = _close_mock_db(pos)
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4149.0, "passed")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4149.0, _EXIT_KIND_BRACKET)
    assert "stale_fill_suspect" not in caplog.text
    mark.assert_not_called()


def test_close_position_clean_roundtrip_no_alarm_no_mark(caplog):
    ex = _executor()
    strat = _gc_243_strategy()
    pos = SimpleNamespace(
        id=4075, quantity=-1, avg_entry_price=4124.0, opened_at=None, entry_v0_mark=None,
    )
    cm, _db = _close_mock_db(pos)
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4137.0, "broker")), \
         patch.object(ex, "_mark_position_suspect") as mark, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4137.0, _EXIT_KIND_BRACKET)
    assert "stale_fill_suspect" not in caplog.text
    mark.assert_not_called()


def test_mark_position_suspect_swallows_missing_column(caplog):
    """Deploy-order safety: a missing entry_suspect column must be swallowed
    (logged stale_fill_suspect_mark_failed) and never propagate."""
    ex = _executor()
    cm = MagicMock()
    cm.__enter__.return_value.execute.side_effect = RuntimeError("UndefinedColumn: entry_suspect")
    cm.__exit__.return_value = False
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm):
        ex._mark_position_suspect(243, 4074)  # must NOT raise
    assert "stale_fill_suspect_mark_failed" in caplog.text


def test_close_position_phantom_completes_close_when_mark_fails(caplog):
    """End-to-end deploy-order safety: even when the suspect MARK raises, the
    close already completed — P&L folded, state saved, alarm logged."""
    ex = _executor()
    strat = _gc_243_strategy()
    cm, _db = _close_mock_db(_phantom_pos())
    with caplog.at_level(logging.WARNING, logger="src.live.executor"), \
         patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4124.10, "broker")), \
         patch.object(ex, "_mark_position_suspect", side_effect=RuntimeError("UndefinedColumn")), \
         patch.object(ex, "_save_strategy_state") as save:
        try:
            ex._close_position(strat, 4124.10, _EXIT_KIND_BRACKET)
        except RuntimeError:
            pass
    assert abs(strat.total_pnl - 4550.0) < 1e-6  # (4124.10 - 4169.60) * -1 * 100
    # The close now persists position + strategy state in one critical transaction;
    # a separate helper write is intentionally not part of the durable receipt.
    save.assert_not_called()
    assert "stale_fill_suspect" in caplog.text


# ---------------------------------------------------------------------------
# M4 — quantity-weighted entry-fill average (_lookup_broker_entry_fill_price)
# ---------------------------------------------------------------------------

def _lookup_db(rows):
    """rows: list of fetchone() return values, one per db.execute() call.
    Call 1 = the earliest-fill anchor lookup; call 2 = the order_id-anchored
    quantity-weighted aggregate (#570 Forge CRITICAL-A two-step shape)."""
    db = MagicMock()
    results = []
    for r in rows:
        res = MagicMock()
        res.fetchone.return_value = r
        results.append(res)
    db.execute.side_effect = results
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def test_entry_fill_quantity_weighted_average():
    ex = _executor()
    # Anchor fill order_id O1 @4100; this order's partials: 4100 x1, 4120 x3 ->
    # weighted (4100 + 12360)/4 = 4115.0
    first = SimpleNamespace(order_id="O1", price=4100.0)
    agg = SimpleNamespace(pq=16460.0, q=4, avg_price=4110.0, n=2)
    cm, _db = _lookup_db([first, agg])
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_broker_entry_fill_price("SimCT-Apex3", "GC", "Buy", _now())
    assert abs(price - 4115.0) < 1e-9


def test_entry_fill_aggregate_is_anchored_to_order_id():
    """Forge CRITICAL-A: the weighted aggregate MUST be parameterized with the
    earliest fill's order_id, so a prior/next trip's fill in the ±120s window
    cannot contaminate the booked entry price."""
    ex = _executor()
    first = SimpleNamespace(order_id="ORD-XYZ", price=4100.0)
    agg = SimpleNamespace(pq=16460.0, q=4, avg_price=4110.0, n=2)
    cm, db = _lookup_db([first, agg])
    with patch("src.live.executor.get_db", return_value=cm):
        ex._lookup_broker_entry_fill_price("SimCT-Apex3", "GC", "Buy", _now())
    # Second execute() is the aggregate; its bound params must carry the anchor.
    assert db.execute.call_count == 2
    agg_params = db.execute.call_args_list[1].args[1]
    assert agg_params["order_id"] == "ORD-XYZ"


def test_entry_fill_single_fill_unchanged():
    ex = _executor()
    first = SimpleNamespace(order_id="O1", price=4480.0)
    agg = SimpleNamespace(pq=4480.0, q=1, avg_price=4480.0, n=1)
    cm, _db = _lookup_db([first, agg])
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_broker_entry_fill_price("SimCT-Apex3", "GC", "Buy", _now())
    assert abs(price - 4480.0) < 1e-9


def test_entry_fill_null_order_id_falls_back_to_single_fill():
    """No order_id to anchor a partial cluster -> single earliest fill (old LIMIT 1
    behaviour), never the contaminating unanchored aggregate."""
    ex = _executor()
    first = SimpleNamespace(order_id=None, price=4475.0)
    cm, db = _lookup_db([first])  # only the anchor query runs
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_broker_entry_fill_price("SimCT-Apex3", "GC", "Buy", _now())
    assert abs(price - 4475.0) < 1e-9
    assert db.execute.call_count == 1  # no aggregate query when unanchored


def test_entry_fill_falls_back_to_avg_when_quantities_zero():
    ex = _executor()
    first = SimpleNamespace(order_id="O1", price=4490.0)
    agg = SimpleNamespace(pq=0.0, q=0, avg_price=4490.0, n=2)
    cm, _db = _lookup_db([first, agg])
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_broker_entry_fill_price("SimCT-Apex3", "GC", "Buy", _now())
    assert abs(price - 4490.0) < 1e-9


def test_entry_fill_no_rows_returns_zero():
    ex = _executor()
    cm, _db = _lookup_db([None])
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_broker_entry_fill_price("SimCT-Apex3", "GC", "Buy", _now())
    assert price == 0.0


def test_entry_fill_blank_account_returns_zero():
    ex = _executor()
    assert ex._lookup_broker_entry_fill_price("", "GC", "Buy", _now()) == 0.0
