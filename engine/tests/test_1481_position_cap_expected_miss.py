"""Issue #1481 — position-cap EXPECTED-MISS in the Category I signal-parity lane.

A `max_positions=1` seat cannot enter while it already holds a position, but the
signal-only backtest counterfactual has no such cap. Those signals reached
`compute_signal_parity` as `expected_but_not_emitted` with no suppression gate
(`top_gate=None`), which the #982 deterministic filing rule auto-files as a
Category I suppression-divergence tracker.

Receipts (2026-08-06, sid 803 orb/MYM 15m, `max_positions=1`, tracker #1481):
BT produced 10 entries, live emitted 6. Two of the four missing signals carried
an explicit `stale_signal_price_moved_reject` marker (#837). The other two —
bars 14:45 and 16:00 UTC, actionable at their bar closes 15:00 and 16:15 — fell
strictly inside live-held-position windows 14:45:28→15:13:33 and
15:47:10→17:18:47. The pre-existing `apply_position_window_to_bt_entries`
(#895/#1195) misses both: it compares the signal's START label (14:45 predates
the 14:45:28 open) and shields any entry within 3 base-tf bars of a live fill
(16:00 sits 12.8 min after the 15:47:10 open, inside the 45-min guard).

The suppression is a COUNT clamped to the residual gap the #586/#837
subtractions left, so it can never over-explain a gap, and it is never silent —
`render_signal_parity` prints a mandatory `#1481 position-cap EXPECTED-MISS`
line and the counts land in the JSONL sidecar.
"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import pytest


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = load_post_market_audit_module()


def _entry(hh: int, mm: int, action: str = "Sell") -> dict:
    return {"time": datetime(2026, 8, 6, hh, mm), "action": action}


def _position(o: tuple, c: tuple | None) -> dict:
    opened = datetime(2026, 8, 6, *o)
    closed = datetime(2026, 8, 6, *c) if c is not None else None
    return {"action": "Sell", "opened_at": opened, "closed_at": closed}


# The real 2026-08-06 sid-803 session, reproduced from ralph-live.
SID_803_BT_ENTRIES = [
    _entry(13, 45), _entry(14, 15), _entry(14, 30), _entry(14, 45), _entry(15, 0),
    _entry(15, 15), _entry(15, 30), _entry(16, 0), _entry(17, 15), _entry(19, 30),
]
SID_803_POSITIONS = [
    _position((14, 1, 9), (14, 40, 23)),
    _position((14, 45, 28), (15, 13, 33)),
    _position((15, 15, 52), (15, 36, 44)),
    _position((15, 47, 10), (17, 18, 47)),
    _position((17, 31, 36), (18, 5, 9)),
    _position((19, 46, 2), (19, 59, 24)),
]


def _strategy_tuple(sid: int, base_tf: str = "15m", max_positions: int = 1):
    """load_live_data shape through index [12] (max_positions)."""
    return (
        sid, "orb", "MYM.v.0", '{"base_timeframe": "%s", "sl_ticks": 50}' % base_tf,
        "SimCT-Bulenox-1", 1, 500, 2500, None, None, None, "live", max_positions,
    )


# ───────────────────────────────────────────────────────────────────────────
# _base_timeframe_of_strategy
# ───────────────────────────────────────────────────────────────────────────


class TestBaseTimeframeOfStrategy:
    def test_reads_json_params(self):
        assert MOD._base_timeframe_of_strategy(_strategy_tuple(803)) == "15m"

    def test_accepts_dict_params(self):
        s = (803, "orb", "MYM.v.0", {"base_timeframe": "5m"})
        assert MOD._base_timeframe_of_strategy(s) == "5m"

    @pytest.mark.parametrize(
        "params", ["not json", "{}", '{"base_timeframe": "7m"}', '{"base_timeframe": null}', None]
    )
    def test_unreadable_or_unknown_degrades_to_1m(self, params):
        assert MOD._base_timeframe_of_strategy((803, "orb", "MYM.v.0", params)) == "1m"

    def test_short_tuple_degrades_to_1m(self):
        """The parity unit fixtures use 5-tuples; index [3] may be absent."""
        assert MOD._base_timeframe_of_strategy((803, "orb")) == "1m"


# ───────────────────────────────────────────────────────────────────────────
# _count_position_cap_declines — the anti-masking contract
# ───────────────────────────────────────────────────────────────────────────


class TestCountPositionCapDeclines:
    def test_sid_803_2026_08_06_counts_the_two_bar_close_declines(self):
        """The receipt case: bars 14:45 and 16:00 are actionable at 15:00 and
        16:15, both strictly inside a live-held window.

        Bars 14:15 and 15:15 also land inside windows (their actionable 14:30 /
        15:30 fall in the 14:01-14:40 and 15:15:52-15:36:44 holds) — 4 observed
        declines total. The caller's residual clamp is what keeps that from
        over-explaining the gap; see the parity test below.
        """
        assert MOD._count_position_cap_declines(
            SID_803_BT_ENTRIES, SID_803_POSITIONS, "15m", 1
        ) == 4

    def test_signals_live_actually_took_are_not_counted(self):
        """Every bar live DID emit (13:45, 14:30, 15:00, 15:30, 17:15, 19:30)
        is actionable at/before its own position's open — never strictly inside
        a hold. 10 BT entries - 4 declines = the 6 live took."""
        declines = MOD._count_position_cap_declines(
            SID_803_BT_ENTRIES, SID_803_POSITIONS, "15m", 1
        )
        assert len(SID_803_BT_ENTRIES) - declines == 6

    def test_pyramiding_seat_is_a_no_op(self):
        for max_positions in (2, 5, None):
            assert MOD._count_position_cap_declines(
                SID_803_BT_ENTRIES, SID_803_POSITIONS, "15m", max_positions
            ) == 0

    def test_no_live_position_is_a_no_op(self):
        """Positive evidence only — a seat that never entered has no window to
        replay, so a total non-emission stays a Category I divergence."""
        assert MOD._count_position_cap_declines(SID_803_BT_ENTRIES, [], "15m", 1) == 0
        assert MOD._count_position_cap_declines(SID_803_BT_ENTRIES, None, "15m", 1) == 0

    def test_no_bt_entries_is_a_no_op(self):
        assert MOD._count_position_cap_declines([], SID_803_POSITIONS, "15m", 1) == 0
        assert MOD._count_position_cap_declines(None, SID_803_POSITIONS, "15m", 1) == 0

    def test_signal_actionable_after_the_exit_fill_still_surfaces(self):
        """ANTI-MASKING: live closed at 15:13:33 and never re-entered. A signal
        actionable at 15:15 is a real 'should have re-entered while flat' gap
        and MUST NOT be swallowed."""
        entries = [_entry(15, 0)]  # 15m bar → actionable 15:15
        positions = [_position((14, 45, 28), (15, 13, 33))]
        assert MOD._count_position_cap_declines(entries, positions, "15m", 1) == 0

    def test_boundary_at_open_and_at_close_are_kept(self):
        """Strict-inside only: actionable exactly AT opened_at or AT closed_at
        is not a position-cap decline."""
        positions = [_position((15, 0, 0), (16, 0, 0))]
        assert MOD._count_position_cap_declines([_entry(14, 45)], positions, "15m", 1) == 0
        assert MOD._count_position_cap_declines([_entry(15, 45)], positions, "15m", 1) == 0
        assert MOD._count_position_cap_declines([_entry(15, 30)], positions, "15m", 1) == 1

    def test_still_open_position_is_open_ended(self):
        """closed_at None = live held through the rest of the session."""
        positions = [_position((15, 0, 0), None)]
        assert MOD._count_position_cap_declines([_entry(15, 30)], positions, "15m", 1) == 1
        assert MOD._count_position_cap_declines([_entry(14, 30)], positions, "15m", 1) == 0

    def test_base_tf_shifts_the_actionable_boundary(self):
        """The whole #1481 correction is the bar-CLOSE offset. A 14:40 label is
        actionable at 14:41 on a 1m read — before the 14:45:28 open, so not a
        decline — but at 14:55 on the seat's real 15m, inside the hold."""
        entries = [_entry(14, 40)]
        positions = [_position((14, 45, 28), (15, 13, 33))]
        assert MOD._count_position_cap_declines(entries, positions, "1m", 1) == 0
        assert MOD._count_position_cap_declines(entries, positions, "15m", 1) == 1

    def test_malformed_rows_are_skipped_not_fatal(self):
        """A position row without opened_at (the short parity unit fixtures) and
        an entry without a time must degrade, never raise."""
        assert MOD._count_position_cap_declines(
            [{"action": "Sell"}], [{"action": "Buy"}], "15m", 1
        ) == 0
        assert MOD._count_position_cap_declines(
            SID_803_BT_ENTRIES, [{"action": "Buy"}], "15m", 1
        ) == 0


# ───────────────────────────────────────────────────────────────────────────
# compute_signal_parity — the residual clamp
# ───────────────────────────────────────────────────────────────────────────


def _parity(strats, pos_map, log_info, bt_entry_counts, bt_entry_map):
    with mock.patch.object(MOD, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        return MOD.compute_signal_parity(
            strats=strats,
            pos_map=pos_map,
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 8, 6),
            run_backtests=True,
            bt_entry_counts=bt_entry_counts,
            bt_entry_map=bt_entry_map,
        )


class TestComputeSignalParityPositionCap:
    def test_sid_803_2026_08_06_clears_category_i(self):
        """End-to-end on the tracker's own data: raw gap 4, minus 1 late-bucket
        (#586) and 2 stale-move rejects (#837) leaves 1, which the position-cap
        subtraction explains. Reported expect_gap → 0."""
        log_info = {
            "signal_emit_by_strategy": {803: 6},
            "late_bucket_skip_by_strategy": {803: 1},
            "stale_signal_move_reject_by_strategy": {803: 2},
        }
        records = _parity(
            [_strategy_tuple(803)],
            {803: SID_803_POSITIONS},
            log_info,
            {803: 10},
            {803: SID_803_BT_ENTRIES},
        )
        r = records[0]
        assert r["expected_but_not_emitted_raw"] == 4
        assert r["late_bucket_skips"] == 1
        assert r["stale_move_rejects"] == 2
        assert r["position_cap_declines"] == 4       # observed
        assert r["position_cap_applied"] == 1        # clamped to the residual
        assert r["expected_but_not_emitted"] == 0

        _lines, findings = MOD.render_signal_parity(records)
        assert [f for f in findings if f["subkind"] == "expected_but_not_emitted"] == []

    def test_attribution_line_is_mandatory(self):
        """Never silent — the demotion must be visible in the printed artifact,
        carrying both the applied subtraction and the observed decline count."""
        log_info = {
            "signal_emit_by_strategy": {803: 6},
            "late_bucket_skip_by_strategy": {803: 1},
            "stale_signal_move_reject_by_strategy": {803: 2},
        }
        records = _parity(
            [_strategy_tuple(803)], {803: SID_803_POSITIONS}, log_info,
            {803: 10}, {803: SID_803_BT_ENTRIES},
        )
        lines, _findings = MOD.render_signal_parity(records)
        attribution = [ln for ln in lines if "#1481 position-cap EXPECTED-MISS" in ln]
        assert len(attribution) == 1
        assert "id=803" in attribution[0]
        assert "-poscap=1" in attribution[0]
        assert "4 position-cap decline(s) observed" in attribution[0]

    def test_subtraction_never_exceeds_the_residual_gap(self):
        """The clamp: 4 observed declines cannot drive a raw gap of 1 negative,
        and cannot borrow against another seat's gap."""
        records = _parity(
            [_strategy_tuple(803)], {803: SID_803_POSITIONS},
            {"signal_emit_by_strategy": {803: 9}}, {803: 10},
            {803: SID_803_BT_ENTRIES},
        )
        r = records[0]
        assert r["expected_but_not_emitted_raw"] == 1
        assert r["position_cap_declines"] == 4
        assert r["position_cap_applied"] == 1
        assert r["expected_but_not_emitted"] == 0

    def test_unexplained_gap_still_files_category_i(self):
        """ANTI-MASKING end-to-end: a seat whose missing signals are all
        actionable while live was FLAT keeps its Category I finding.

        BT=6 vs executed=1 also clears the #384 exec-drift band (tolerance 2),
        so the finding is gated only by this change's arithmetic.
        """
        entries = [
            _entry(13, 45), _entry(18, 0), _entry(18, 15), _entry(18, 30),
            _entry(18, 45), _entry(19, 0),
        ]
        positions = [_position((14, 1, 9), (14, 40, 23))]
        records = _parity(
            [_strategy_tuple(804)], {804: positions},
            {"signal_emit_by_strategy": {804: 1}}, {804: 6}, {804: entries},
        )
        r = records[0]
        assert r["position_cap_declines"] == 0
        assert r["position_cap_applied"] == 0
        assert r["expected_but_not_emitted"] == 5
        _lines, findings = MOD.render_signal_parity(records)
        assert [f["subkind"] for f in findings] == ["expected_but_not_emitted"]
        assert findings[0]["count"] == 5

    def test_partial_cover_leaves_the_remainder_visible(self):
        """Position-cap declines against a larger gap demote exactly those
        signals; the rest still file Category I."""
        entries = [
            _entry(13, 45), _entry(14, 15), _entry(18, 0), _entry(18, 15),
            _entry(18, 30), _entry(18, 45),
        ]
        positions = [_position((14, 1, 9), (14, 40, 23))]  # covers 14:15 → 14:30
        records = _parity(
            [_strategy_tuple(805)], {805: positions},
            {"signal_emit_by_strategy": {805: 1}}, {805: 6}, {805: entries},
        )
        r = records[0]
        assert r["expected_but_not_emitted_raw"] == 5
        assert r["position_cap_declines"] == 1
        assert r["position_cap_applied"] == 1
        assert r["expected_but_not_emitted"] == 4
        _lines, findings = MOD.render_signal_parity(records)
        assert findings[0]["subkind"] == "expected_but_not_emitted"
        assert findings[0]["count"] == 4

    def test_absent_bt_entry_map_is_byte_identical_to_the_old_behaviour(self):
        """Every existing caller that passes no map (and the --run-backtests=off
        path) must be unchanged: no map → no declines → old arithmetic."""
        log_info = {
            "signal_emit_by_strategy": {803: 6},
            "stale_signal_move_reject_by_strategy": {803: 2},
        }
        records = _parity(
            [_strategy_tuple(803)], {803: SID_803_POSITIONS}, log_info, {803: 10}, None
        )
        r = records[0]
        assert r["position_cap_declines"] == 0
        assert r["position_cap_applied"] == 0
        assert r["expected_but_not_emitted"] == 2  # raw 4 - stale 2

    def test_pyramiding_seat_keeps_its_finding(self):
        """max_positions > 1 seats are byte-identical to before the change."""
        log_info = {"signal_emit_by_strategy": {803: 6}}
        records = _parity(
            [_strategy_tuple(803, max_positions=3)], {803: SID_803_POSITIONS},
            log_info, {803: 10}, {803: SID_803_BT_ENTRIES},
        )
        r = records[0]
        assert r["position_cap_applied"] == 0
        assert r["expected_but_not_emitted"] == 4
