"""Tests for the #895 max_positions / position-holding model (follow-up to #761 Workstream A).

`apply_position_window_to_bt_entries` drops signal-only BT re-entries that fall STRICTLY INSIDE
a window where live PROVABLY held an open position (live_positions entry/exit fills), so a
grid_scalp seat whose BT emits at every grid level (BT>>live) collapses to A_MATCH instead of
C_FLAT_GATE — the issue's cosmetic count-to-~0 goal, WITHOUT re-simulating strategy state.

The tests pin the anti-masking contract (post_market_audit.py:509 — "never mask a real bug"):
positive-evidence-only, strict-inside (a BT entry AT/AFTER live's exit fill still surfaces),
proximity-guarded, BT-count-only, and the A_MATCH pairing tightening so a manufactured count
coincidence can't be false-labelled a match.
"""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pandas as pd


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = load_post_market_audit_module()


def _e(hhmm, action="Buy"):
    """A BT entry at 2026-06-22 HH:MM:SS UTC."""
    return {"time": pd.Timestamp(f"2026-06-22 {hhmm}:00", tz="UTC"), "action": action}


def _live(open_hhmm, close_hhmm=None, action="Buy"):
    """A live round-trip: opened_at + (optional) closed_at at 2026-06-22 HH:MM UTC-naive."""
    return {
        "opened_at": pd.Timestamp(f"2026-06-22 {open_hhmm}:00"),
        "closed_at": (pd.Timestamp(f"2026-06-22 {close_hhmm}:00") if close_hhmm else None),
        "action": action,
    }


# ── _position_window_applies gate: single-position seats only (anti-masking) ──
def test_gate_applies_for_single_position_divergence():
    # #1195: positive held-window evidence applies below the old grid-only 10x ratio.
    assert M._position_window_applies(1, 6, 1) is True
    assert M._position_window_applies(1, 154, 1) is True


def test_gate_skips_pyramiding_seat_max_positions_gt_1():
    # max_positions > 1 could legitimately stack a concurrent position -> suppressing an
    # in-window BT re-entry would mask a "live under-stacked" divergence (Forge+Engineer MED).
    assert M._position_window_applies(2, 154, 1) is False


def test_gate_skips_uncapped_seat_max_positions_none():
    # max_positions None = no cap (faithful execution) -> live COULD re-enter; a 154-vs-1 gap
    # is then a genuine divergence, not a position-hold artifact -> never suppress.
    assert M._position_window_applies(None, 154, 1) is False


def test_gate_skips_when_bt_does_not_exceed_live():
    assert M._position_window_applies(1, 1, 1) is False
    assert M._position_window_applies(1, 3, 3) is False


def test_gate_skips_zero_live():
    assert M._position_window_applies(1, 154, 0) is False


# ── positive-evidence-only: no live position => never suppress ───────────────
def test_no_live_trades_returns_unchanged():
    entries = [_e("14:00"), _e("14:30")]
    out, note = M.apply_position_window_to_bt_entries(entries, [], timing_tolerance_secs=180)
    assert out is entries and note is None


def test_empty_entries_unchanged():
    out, note = M.apply_position_window_to_bt_entries([], [_live("14:00", "15:00")])
    assert out == [] and note is None


def test_live_with_no_closed_at_and_no_open_windows_edge():
    # A live trade whose opened_at is un-parseable is skipped -> no windows -> unchanged.
    bad = [{"opened_at": None, "closed_at": None, "action": "Buy"}]
    entries = [_e("14:00")]
    out, note = M.apply_position_window_to_bt_entries(entries, bad, timing_tolerance_secs=180)
    assert out is entries and note is None


# ── grid collapse: the core #895 behaviour ───────────────────────────────────
def test_grid_reentries_inside_held_window_are_suppressed():
    # Live held one position 14:00 -> 16:00. BT (signal-only) fired at every 30m grid level.
    live = [_live("14:00", "16:00")]
    bt = [_e("14:00"), _e("14:30"), _e("15:00"), _e("15:30"), _e("16:00")]
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    # 14:00 kept (boundary == opened_at, also proximity to live entry). 14:30/15:00/15:30
    # strictly inside -> suppressed. 16:00 kept (boundary == closed_at, not strictly inside).
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "16:00:00"]
    assert "suppressed 3 BT re-entries" in note and "max_positions model" in note


def test_sid_561_shape_does_not_raise_expected_not_emitted(monkeypatch):
    # #1195 live evidence: one M2K position opened with the first signal and remained
    # held through five later signal-only BT entries. The positive held window reduces
    # BT=6 to BT=1 before signal parity, so no Category I finding remains.
    live = [_live("14:55", None)]
    bt = [
        _e("14:55"), _e("15:00"), _e("16:55"),
        _e("17:40"), _e("18:15"), _e("19:15"),
    ]
    assert M._position_window_applies(1, len(bt), len(live)) is True
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    assert len(out) == 1
    assert "suppressed 5 BT re-entries" in note

    monkeypatch.setattr(M, "_is_data_fresh_for_strategy", lambda *_: ("fresh", "ok"))
    records = M.compute_signal_parity(
        strats=[(561,)],
        pos_map={561: live},
        log_info={"signal_emit_by_strategy": {561: 1}},
        bench_strategy_ids=set(),
        target_date=date(2026, 6, 22),
        run_backtests=True,
        bt_entry_counts={561: len(out)},
    )
    _, findings = M.render_signal_parity(records)
    assert records[0]["expected_but_not_emitted"] == 0
    assert findings == []


def test_grid_scalp_shape_collapses_to_a_match():
    # End-to-end: BT=15 grid signals, live=1 held position all session. After the position-
    # window model the surviving BT pairs with live's 1 trade -> A_MATCH (count 0 divergence).
    live = [_live("14:00", "16:30")]
    bt = [_e(f"14:{m:02d}") for m in range(0, 60, 4)]  # 15 grid entries 14:00..14:56
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    assert note is not None and len(out) == 1  # only the 14:00 boundary/paired entry survives
    cat, expl = M.classify_divergence(
        (7, "grid_scalp", "MES.v.0"), out, live, [], 1, None, position_window_suppressed=True
    )
    assert cat == "A_MATCH", expl


# ── masking regression: post-exit re-entry MUST still surface ────────────────
def test_bt_entry_after_live_exit_is_kept_not_masked():
    # Live held 14:00 -> 15:00 then exited. A BT signal at 15:30 (AFTER the exit fill) is a
    # "live should have re-entered but didn't" candidate -> MUST be kept (strict-inside only).
    live = [_live("14:00", "15:00")]
    bt = [_e("14:00"), _e("14:30"), _e("15:30")]
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    # 14:30 (inside) suppressed; 14:00 (boundary) + 15:30 (post-exit) kept.
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "15:30:00"]
    assert "suppressed 1 BT re-entry" in note


def test_post_exit_missed_reentry_surfaces_as_divergence_not_a_match():
    # THE #895 masking-regression acceptance: live fails to re-enter AFTER its logged position
    # closed. The post-exit BT signal survives suppression AND classify does not mask it.
    live = [_live("14:00", "14:30")]           # one held round-trip, closed at 14:30
    bt = [_e("14:00"), _e("14:10"), _e("15:00")]  # 14:10 in-position; 15:00 is the missed re-entry
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    assert note is not None
    # LOAD-BEARING assertion: the post-exit signal survives suppression (the masking regression).
    assert any(str(e["time"].time()) == "15:00:00" for e in out)  # post-exit signal survived
    cat, expl = M.classify_divergence(
        (8, "grid_scalp", "MES.v.0"), out, live, [], 1, None, position_window_suppressed=True
    )
    # Corroborating (NOT the tightening's load-bearing test — bt=2 vs live=1 never reaches the
    # A_MATCH branch; the A_MATCH pairing tightening is proven by
    # test_suppression_cannot_manufacture_a_false_a_match, mutation-confirmed). Here we only
    # confirm the surviving post-exit divergence is not swallowed into A_MATCH.
    assert cat != "A_MATCH", expl


# ── proximity guard: a BT entry with a nearby live trade is kept ─────────────
def test_reentry_with_nearby_live_trade_is_kept():
    # Live re-entered a SECOND position at 15:00 (within the first's window). The BT entry at
    # 15:00 has a nearby live trade -> KEPT (real pairing, not a position-cap decline).
    live = [_live("14:00", "16:00"), _live("15:00", "15:20")]
    bt = [_e("14:00"), _e("14:30"), _e("15:00"), _e("15:45")]
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=120)
    kept_times = [str(e["time"].time()) for e in out]
    assert "15:00:00" in kept_times          # proximity to the 15:00 live entry -> kept
    assert "14:30:00" not in kept_times       # inside window, no nearby live -> suppressed
    assert "15:45:00" not in kept_times       # inside window, no nearby live -> suppressed


# ── strict-inside boundaries ─────────────────────────────────────────────────
def test_boundary_entries_at_open_and_close_are_kept():
    live = [_live("14:00", "15:00")]
    bt = [_e("14:00"), _e("15:00")]  # exactly at opened_at and at closed_at
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=0)
    assert len(out) == 2 and note is None  # neither is strictly inside -> nothing suppressed


# ── open-ended window (closed_at None => still holding) ──────────────────────
def test_open_position_suppresses_reentries_to_session_end():
    # Position still open at audit time (closed_at None): live held from 14:00 onward and could
    # not re-enter, so every later grid signal is suppressed (open-ended window).
    live = [_live("14:00", None)]
    bt = [_e("14:00"), _e("14:30"), _e("15:00"), _e("16:00")]
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    assert [str(e["time"].time()) for e in out] == ["14:00:00"]
    assert "suppressed 3 BT re-entries" in note


# ── A_MATCH anti-masking tightening (manufactured coincidence) ───────────────
def test_suppression_cannot_manufacture_a_false_a_match():
    # A missed PRE-window BT signal (13:00, before live opened) + a phantom-ish single live
    # trade could reduce to count 1==1. With position_window_suppressed=True the A_MATCH branch
    # requires the surviving BT to actually PAIR — the un-pairing 13:00 signal falls through.
    live = [_live("14:00", "15:00")]
    bt = [_e("13:00"), _e("14:30")]  # 13:00 pre-window (kept, unpaired); 14:30 inside (suppressed)
    out, note = M.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=60)
    assert note is not None and len(out) == 1  # only 13:00 survives, and it does NOT pair
    cat, expl = M.classify_divergence(
        (9, "grid_scalp", "MES.v.0"), out, live, [], 1, None, position_window_suppressed=True
    )
    assert cat != "A_MATCH", expl


def test_default_flag_off_is_byte_identical_count_only_a_match():
    # With position_window_suppressed defaulting False, a clean count+direction match is A_MATCH
    # on count alone (no pairing tightening) — proves the new param is opt-in and non-regressive.
    live = [_live("14:00", "15:00")]
    bt = [_e("13:00")]  # count 1==1, same direction, but does NOT pair within tolerance
    cat, _ = M.classify_divergence((9, "grid_scalp", "MES.v.0"), bt, live, [], 1, None)
    assert cat == "A_MATCH"  # count-only path unchanged when the flag is off
