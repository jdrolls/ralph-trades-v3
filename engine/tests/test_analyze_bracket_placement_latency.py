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


def test_non_stop_order_type_ignored():
    # A Market entry (Filled) and a TP Limit leg are NOT protective stops — the
    # order_type filter must exclude both so only the StopMarket leg is measured.
    events = [
        _order("entry1", "Filled", 1000.0, otype="Market"),   # entry
        _order("tp1", "Submitted", 1000.4, otype="Limit"),    # profit-target leg
        _order("stop1", "Submitted", 1000.5, otype="StopMarket"),
    ]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.gaps[0].order_id == "stop1"
    assert res.gaps[0].gap_s == pytest.approx(0.5)
    assert res.stop_orders_seen == 1  # only the StopMarket counts as a stop leg


def test_working_is_a_placement_state():
    # A local NT stop may reach Working without a distinct Submitted/Accepted in
    # the event stream — Working must still count as placement (else silent no-op).
    events = [_order("stop1", "Working", 1000.5)]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.gaps[0].gap_s == pytest.approx(0.5)


def test_earliest_across_placement_states_wins_non_coincidentally():
    # Working fires EARLIER than Submitted here — if the earliest-of logic were
    # wrong (e.g. only honored Submitted) the gap would be 0.5 not 0.3. The
    # ordering is deliberately anti-coincidental.
    events = [
        _order("stop1", "Submitted", 1000.5),
        _order("stop1", "Working", 1000.3),
    ]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert res.gaps[0].gap_s == pytest.approx(0.3)


def test_stop_present_but_no_placement_state_is_a_diagnostic_not_silent():
    # Stop-type order exists but only ever in Cancelled — NOT a placement state.
    # Must not silently vanish: no gap, but the diagnostic counters flag it.
    events = [_order("stop1", "Cancelled", 1000.5)]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert res.gaps == []
    assert res.coverage_gaps == []
    assert res.stop_orders_seen == 1
    assert res.stops_in_placement_state == 0
    out = A.render_report(res)
    assert "0 of 1 reached a placement state" in out
    assert "never reached a placement state" in out


def test_partial_mix_surfaces_unplaced_legs():
    # One stop placed (produces a gap) + one stop-type order that never reaches a
    # placement state. The un-placed leg must NOT be silently omitted just because
    # the summary is non-empty — the footer shows "1 of 2" and warns.
    events = [
        _order("stop_ok", "Submitted", 1000.5),
        _order("stop_bad", "Cancelled", 1000.5),  # stop-type, never placed
    ]
    fills = [_fill(1000.0)]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 1
    assert res.stop_orders_seen == 2
    assert res.stops_in_placement_state == 1
    out = A.render_report(res)
    assert "1 of 2 reached a placement state" in out
    assert "never reached a placement state" in out


def test_recycled_order_id_on_different_account_does_not_collide():
    # Same order_id "12345" on two accounts — keyed on (account, order_id), both
    # measured independently (a bare-order_id key would collapse them to one).
    events = [
        _order("12345", "Submitted", 1000.5, account="ACC1"),
        _order("12345", "Submitted", 2000.7, account="ACC2"),
    ]
    fills = [_fill(1000.0, account="ACC1"), _fill(2000.0, account="ACC2")]
    res = A.compute_placement_gaps(events, fills)
    assert len(res.gaps) == 2
    gaps_by_acct = {g.account: g.gap_s for g in res.gaps}
    assert gaps_by_acct["ACC1"] == pytest.approx(0.5)
    assert gaps_by_acct["ACC2"] == pytest.approx(0.7)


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


# ── DB query builder (placeholder/arg alignment — the untested real-consumer path) ──

def _placeholder_count(sql):
    return sql.count("%s")


def test_build_queries_no_filters_placeholder_alignment():
    stop_sql, stop_args, fill_sql, fill_args = A._build_queries(None, None, 120.0)
    # stop query always binds ANY(order_types), ANY(states) → exactly 2 placeholders.
    assert _placeholder_count(stop_sql) == len(stop_args) == 2
    assert stop_args[0] == list(A.STOP_ORDER_TYPES)
    assert stop_args[1] == list(A.PLACEMENT_STATES)
    # no since/account → fill query has no WHERE, no placeholders/args.
    assert _placeholder_count(fill_sql) == len(fill_args) == 0
    assert "WHERE" not in fill_sql


def test_build_queries_since_and_account_alignment():
    stop_sql, stop_args, fill_sql, fill_args = A._build_queries("2026-07-03", "ACC1", 90.0)
    # stop: ANY, ANY, since, account = 4 placeholders / 4 args.
    assert _placeholder_count(stop_sql) == len(stop_args) == 4
    # fill: since interval uses TWO %s (%s::timestamptz - (%s||' seconds')) + account = 3.
    assert _placeholder_count(fill_sql) == len(fill_args) == 3
    assert fill_args == ["2026-07-03", "90.0", "ACC1"]
    assert "nt_order_events" in stop_sql and "nt_executions" in fill_sql


def test_build_queries_since_only_alignment():
    stop_sql, stop_args, fill_sql, fill_args = A._build_queries("2026-07-03", None, 120.0)
    assert _placeholder_count(stop_sql) == len(stop_args) == 3
    assert _placeholder_count(fill_sql) == len(fill_args) == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
