"""Tests for engine/scripts/analyze_bracket_placement_latency.py (issue #752, AC-5 follow-up).

Stdlib-only module (no pandas/numpy import), loaded by file path — immune to the sibling
sys.modules-pollution class that bites the heavy engine test files (matches
test_analyze_nt_bracket_placement.py). Drives the SAME pure functions main() uses.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_MOD_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "scripts"
    / "analyze_bracket_placement_latency.py"
)
_spec = importlib.util.spec_from_file_location("analyze_bracket_placement_latency", _MOD_PATH)
A = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = A  # register so dataclass introspection resolves the module
_spec.loader.exec_module(A)


def _order(order_id, state, epoch, *, otype="StopMarket", account="ACC1",
           instrument="MES 06-26", oco="oco1"):
    return {
        "order_id": order_id, "account": account, "instrument": instrument,
        "order_type": otype, "order_state": state, "oco_id": oco, "nt_time": epoch,
    }


def _fill(epoch, *, account="ACC1", instrument="MES 06-26"):
    return {"account": account, "instrument": instrument, "nt_time": epoch}


# ── core matching ──────────────────────────────────────────────────────────────

def test_basic_match_produces_gap():
    events = [_order("stop1", "Submitted", 1000.5)]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.coverage_gaps == []
    g = res.gaps[0]
    assert g.order_id == "stop1"
    assert g.gap_s == pytest.approx(0.5)
    assert g.instrument == "MES 06-26"


def test_earliest_placement_state_wins():
    # Same order emits Submitted then Accepted 0.2s later — earliest (Submitted) is the placement.
    events = [
        _order("stop1", "Accepted", 1000.7),
        _order("stop1", "Submitted", 1000.5),
    ]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.gaps[0].gap_s == pytest.approx(0.5)  # from Submitted, not Accepted


def test_non_stop_and_non_placement_states_ignored():
    events = [
        _order("entry1", "Filled", 1000.0, otype="Market"),   # entry, not a stop
        _order("stop1", "Working", 1000.6),                    # Working != placement state
        _order("stop1", "Submitted", 1000.5),                  # the real placement
    ]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.gaps[0].gap_s == pytest.approx(0.5)


def test_latest_preceding_fill_is_chosen():
    # Two fills before the stop: the LATER one (scale-in / the real entry-completion) wins.
    events = [_order("stop1", "Submitted", 1010.0)]
    fills = [_fill(1000.0), _fill(1009.5)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.gaps[0].gap_s == pytest.approx(0.5)  # 1010.0 - 1009.5, not - 1000.0


def test_fill_after_submit_never_matches():
    events = [_order("stop1", "Submitted", 1000.0)]
    fills = [_fill(1000.5)]  # fill is AFTER the stop submit
    res = A.compute_placement_gaps(events, fills)
    assert res.gaps == []
    assert len(res.coverage_gaps) == 1


# ── coverage-gap honesty (never silently drop) ───────────────────────────────────

def test_no_fill_on_key_is_coverage_gap():
    events = [_order("stop1", "Submitted", 1000.5)]
    res = A.compute_placement_gaps(events, fills=[])
    assert res.gaps == []
    assert len(res.coverage_gaps) == 1
    assert res.coverage_gaps[0].order_id == "stop1"


def test_fill_beyond_window_is_coverage_gap_not_gap():
    events = [_order("stop1", "Submitted", 1200.0)]
    fills = [_fill(1000.0)]  # 200s before — beyond the 120s default window
    res = A.compute_placement_gaps(events, fills, window_s=120.0)
    assert res.gaps == []
    assert len(res.coverage_gaps) == 1
    assert "window" in res.coverage_gaps[0].reason


def test_different_instrument_does_not_match():
    events = [_order("stop1", "Submitted", 1000.5, instrument="MNQ 06-26")]
    fills = [_fill(1000.0, instrument="MES 06-26")]  # wrong instrument
    res = A.compute_placement_gaps(events, fills)
    assert res.gaps == []
    assert len(res.coverage_gaps) == 1


def test_different_account_does_not_match():
    events = [_order("stop1", "Submitted", 1000.5, account="ACC2")]
    fills = [_fill(1000.0, account="ACC1")]
    res = A.compute_placement_gaps(events, fills)
    assert res.gaps == []
    assert len(res.coverage_gaps) == 1


# ── summary / percentile / render ────────────────────────────────────────────────

def test_percentile_linear_interpolation():
    assert A.percentile([], 50) is None
    assert A.percentile([5.0], 90) == 5.0
    assert A.percentile([0.0, 10.0], 50) == pytest.approx(5.0)
    assert A.percentile([0.0, 10.0, 20.0], 50) == pytest.approx(10.0)


def test_summarize_by_instrument_groups_and_converts_to_ms():
    gaps = [
        A.PlacementGap("MES 06-26", "ACC1", "s1", "o", 0.1, 0, 0),
        A.PlacementGap("MES 06-26", "ACC1", "s2", "o", 0.3, 0, 0),
        A.PlacementGap("MNQ 06-26", "ACC1", "s3", "o", 1.0, 0, 0),
    ]
    summary = A.summarize_by_instrument(gaps)
    assert summary["MES 06-26"]["n"] == 2
    assert summary["MES 06-26"]["max_ms"] == pytest.approx(300.0)
    assert summary["MNQ 06-26"]["n"] == 1
    assert summary["MNQ 06-26"]["p50_ms"] == pytest.approx(1000.0)


def test_render_report_surfaces_coverage_gaps():
    events = [
        _order("stop1", "Submitted", 1000.5),          # matches
        _order("stopX", "Submitted", 5000.0),          # no fill → coverage gap
    ]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    out = A.render_report(res)
    assert "PLACEMENT latency" in out
    assert "MES 06-26" in out
    assert "COVERAGE GAP" in out
    assert "stopX" in out


def test_render_report_empty_is_explicit_not_silent():
    res = A.compute_placement_gaps([], [])
    out = A.render_report(res)
    assert "no matched stop placements" in out


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
