"""#2103 — Category I / AUDIT_CAT_F_COUNT cover only seats enabled during the session.

2026-10-07: sids 94 and 348 (disabled since 2026-05-12 / 2026-07-01) raised
Category I + a HARD Telegram, and AUDIT_CAT_F_COUNT=53 counted bench and
disabled I rows when the real alerting count was 4.

Run under the engine venv:
    engine/.venv/bin/python -m pytest scripts/__tests__/test_2103_session_enablement.py -q
"""
import importlib.util
import os
import sys
from datetime import date, datetime
from unittest import mock

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "pma_2103", os.path.join(_SCRIPTS, "post_market_audit.py")
)
pma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pma)

# 2026-10-07 MT civil day expressed as naive UTC (MDT = UTC-6).
START = datetime(2026, 10, 7, 6, 0, 0)
END = datetime(2026, 10, 8, 6, 0, 0)


def _upd(sid, before, after, when):
    return (sid, "UPDATE", before, after, when)


# ── enablement history ───────────────────────────────────────────────────


def test_disabled_long_before_session_is_not_enabled():
    transitions = [_upd(94, "true", "false", datetime(2026, 5, 12, 15, 0))]
    enabled = pma.session_enabled_from_history(
        [94], {94: False}, transitions, START, END
    )
    assert enabled == set()


def test_disabled_mid_session_counts_as_enabled():
    transitions = [_upd(7, "true", "false", datetime(2026, 10, 7, 18, 0))]
    enabled = pma.session_enabled_from_history(
        [7], {7: False}, transitions, START, END
    )
    assert enabled == {7}


def test_in_window_enabled_before_state_overrides_disabled_prior_history():
    # Sol review: prior history says disabled, but an in-window row records
    # the seat as enabled immediately before it was disabled. Contradictory
    # evidence must stay alerting.
    transitions = [
        _upd(9, "true", "false", datetime(2026, 9, 1, 12, 0)),
        _upd(9, "true", "false", datetime(2026, 10, 7, 18, 0)),
    ]
    enabled = pma.session_enabled_from_history(
        [9], {9: False}, transitions, START, END
    )
    assert enabled == {9}


def test_in_window_unknown_before_state_is_fail_safe_enabled():
    transitions = [
        _upd(10, "true", "false", datetime(2026, 9, 1, 12, 0)),
        _upd(10, None, "false", datetime(2026, 10, 7, 18, 0)),
    ]
    enabled = pma.session_enabled_from_history(
        [10], {10: False}, transitions, START, END
    )
    assert enabled == {10}


def test_enabled_mid_session_counts_as_enabled():
    transitions = [
        _upd(8, "true", "false", datetime(2026, 9, 1, 12, 0)),
        _upd(8, "false", "true", datetime(2026, 10, 7, 20, 0)),
    ]
    enabled = pma.session_enabled_from_history(
        [8], {8: True}, transitions, START, END
    )
    assert enabled == {8}


def test_disabled_before_and_reenabled_after_session_is_not_enabled():
    transitions = [
        _upd(9, "true", "false", datetime(2026, 9, 1, 12, 0)),
        _upd(9, "false", "true", datetime(2026, 10, 8, 14, 0)),
    ]
    # Currently enabled, but it was off for the whole audited day.
    enabled = pma.session_enabled_from_history(
        [9], {9: True}, transitions, START, END
    )
    assert enabled == set()


def test_first_transition_after_session_supplies_opening_state():
    transitions = [_upd(10, "true", "false", datetime(2026, 10, 9, 14, 0))]
    enabled = pma.session_enabled_from_history(
        [10], {10: False}, transitions, START, END
    )
    assert enabled == {10}


def test_insert_inside_session_counts_as_enabled_when_inserted_enabled():
    transitions = [(11, "INSERT", None, "true", datetime(2026, 10, 7, 16, 0))]
    enabled = pma.session_enabled_from_history(
        [11], {11: True}, transitions, START, END
    )
    assert enabled == {11}


def test_no_history_falls_back_to_current_is_enabled():
    enabled = pma.session_enabled_from_history(
        [1, 2], {1: True, 2: False}, [], START, END
    )
    assert enabled == {1}


def test_unknown_state_is_treated_as_enabled():
    # Missing live_strategies row and no audit history → fail-safe enabled.
    # Unparseable after_state → fail-safe enabled.
    transitions = [_upd(4, "true", None, datetime(2026, 9, 1, 12, 0))]
    enabled = pma.session_enabled_from_history(
        [3, 4], {4: False}, transitions, START, END
    )
    assert enabled == {3, 4}


# ── fail-safe on query error ─────────────────────────────────────────────


class _BrokenSession:
    def execute(self, *args, **kwargs):
        raise RuntimeError("relation live_strategies_audit is locked")

    def close(self):
        self.closed = True


def test_query_error_keeps_every_seat_enabled_and_notes_it():
    strats = [(94,), (348,), (12,)]
    disabled, note = pma.resolve_disabled_all_session_ids(
        _BrokenSession, strats, date(2026, 10, 7), active_strategy_ids=set()
    )
    assert disabled == set()
    assert note is not None and "unavailable" in note


def test_live_activity_overrides_disabled_history():
    strats = [(94,), (348,)]
    with mock.patch.object(
        pma, "load_session_enabled_strategy_ids", return_value=set()
    ):
        disabled, note = pma.resolve_disabled_all_session_ids(
            lambda: mock.MagicMock(), strats, date(2026, 10, 7),
            active_strategy_ids={348},
        )
    assert disabled == {94}
    assert note is None


# ── Category I / HARD alert ──────────────────────────────────────────────


def _parity_record(sid, *, disabled=False, bench=False):
    return {
        "strategy_id": sid,
        "is_bench": bench,
        "disabled_all_session": disabled,
        "signals_emitted_today": 0,
        "signals_executed_today": 0,
        "backtest_signals_today": 6,
        "matched": 0,
        "emitted_but_not_executed": 0,
        "expected_but_not_emitted": 6,
        "suppression_gates_fired": {},
        "top_gate": None,
        "data_fresh": True,
        "data_freshness": "fresh",
        "data_fresh_reason": "ok",
        "explainable": False,
    }


def test_disabled_all_session_seat_yields_no_category_i_or_hard():
    lines, findings = pma.render_signal_parity(
        [_parity_record(94, disabled=True), _parity_record(348, disabled=True)]
    )
    assert findings == []
    text = "\n".join(lines)
    assert "94" in text and "348" in text  # still visible, informational
    assert "CATEGORY I" not in text
    with mock.patch.object(pma, "_resolve_telegram_creds") as creds:
        assert pma.send_hard_telegram_alert(findings, date(2026, 10, 7)) is False
        creds.assert_not_called()


def test_mid_session_disabled_seat_still_alerts():
    # A seat disabled mid-session is "enabled during session" → flag False.
    _lines, findings = pma.render_signal_parity(
        [_parity_record(94, disabled=True), _parity_record(7, disabled=False)]
    )
    assert [f["strategy_id"] for f in findings] == [7]
    assert findings[0]["subkind"] == "expected_but_not_emitted"


def test_compute_signal_parity_flags_disabled_all_session_rows():
    strats = [(94, "orb", "ES.v.0", "{}", "SimCT-Test"),
              (7, "orb", "ES.v.0", "{}", "SimCT-Test")]
    log_info = {"signal_emit_by_strategy": {}, "suppression_gates_by_strategy": {}}
    with mock.patch.object(
        pma, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = pma.compute_signal_parity(
            strats=strats, pos_map={}, log_info=log_info,
            bench_strategy_ids=set(), target_date=date(2026, 10, 7),
            run_backtests=True, bt_entry_counts={94: 6, 7: 6},
            disabled_all_session_ids={94},
        )
    by_sid = {r["strategy_id"]: r for r in records}
    assert by_sid[94]["disabled_all_session"] is True
    assert by_sid[7]["disabled_all_session"] is False
    _lines, findings = pma.render_signal_parity(records)
    assert [f["strategy_id"] for f in findings] == [7]


# ── AUDIT_CAT_F_COUNT cohorts ────────────────────────────────────────────


def _row(sid):
    return {"id": sid, "type": "orb", "instr": "ES", "account": "Sim",
            "explanation": "x", "live_count": 0, "live_trades": [],
            "bt_entries": None}


def test_cat_f_count_excludes_bench_and_disabled_rows():
    bench_ids = {500, 501}
    categories = {
        "I_SUPPRESSION_DIVERGENCE": [_row(500), _row(501), _row(94), _row(348)],
        "F_COPY_TRADE_PNL_DIVERGENCE": [_row(20), _row(21), _row(22), _row(23)],
        "A_MATCH": [_row(30)],
    }
    # Bench F rows were already pulled by extract_bench_fidelity_observations.
    prior_bench = [dict(_row(502), original_category="F_BUG_EXTRA_TRADES")]
    bench_obs, disabled_obs = pma.extract_inactive_finding_observations(
        categories, bench_ids, {94, 348}
    )
    rollup = pma.summarize_category_rollup(categories)
    assert rollup["findings"] == 4
    lines = pma.format_cat_f_count_lines(
        rollup["findings"], prior_bench + bench_obs, disabled_obs
    )
    assert lines == [
        "AUDIT_CAT_F_COUNT=4",
        "AUDIT_CAT_F_BENCH_COUNT=3",
        "AUDIT_CAT_F_DISABLED_COUNT=2",
    ]
    assert categories["I_SUPPRESSION_DIVERGENCE"] == []
    assert {o["id"] for o in disabled_obs} == {94, 348}
    assert all(o["original_category"] == "I_SUPPRESSION_DIVERGENCE"
               for o in disabled_obs)


def test_bench_wins_when_seat_is_both_bench_and_disabled():
    categories = {"I_SUPPRESSION_DIVERGENCE": [_row(500)]}
    bench_obs, disabled_obs = pma.extract_inactive_finding_observations(
        categories, {500}, {500}
    )
    assert [o["id"] for o in bench_obs] == [500]
    assert disabled_obs == []


def test_cat_f_count_line_still_matches_wrapper_regex():
    import re
    lines = pma.format_cat_f_count_lines(0, [], [])
    assert re.match(r"^AUDIT_CAT_F_COUNT=[0-9]+$", lines[0])
    assert sum(bool(re.match(r"^AUDIT_CAT_F_COUNT=", l)) for l in lines) == 1
