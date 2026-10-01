"""Tests for the #761 Workstream A risk-gate model (A2 — replay live's logged gate events).

`apply_risk_gate_to_bt_entries` drops BT counterfactual entries that fall AFTER live's OWN
logged risk-gate event for a strategy, so the backtest declines the same trades live's risk
manager declined (D_RISK_GATE divergence -> A_MATCH). The tests pin the anti-masking
contract: suppression fires ONLY on positive logged evidence for that strategy, reduces only
the BT count, and is bounded by live's actual gate-fire timestamp (never speculative).
"""

from __future__ import annotations

import importlib.util
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest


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


def _live(hhmm, action="Buy"):
    """A live entry at 2026-06-22 HH:MM:SS UTC."""
    return {"opened_at": pd.Timestamp(f"2026-06-22 {hhmm}:00"), "action": action}


def _dt(hhmm):
    return datetime(2026, 6, 22, int(hhmm[:2]), int(hhmm[3:5]), 0)


def _parse_gate_logs(monkeypatch, lines):
    """Parse deterministic journal-shaped gate evidence without host access."""
    class _Result:
        returncode = 0
        stdout = lines
        stderr = ""

    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: _Result())
    monkeypatch.setattr(M, "_line_within_mt_day", lambda *_args: True)
    return M.parse_executor_logs("2026-06-22", target_date=date(2026, 6, 22))


ENTRIES = [_e("14:00"), _e("14:30"), _e("15:00"), _e("15:30"), _e("16:00")]


class _RowsResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _RiskEvidenceDb:
    def __init__(self, rows):
        self.rows = rows
        self.statement = ""
        self.params = None

    def execute(self, statement, params):
        self.statement = str(statement)
        self.params = params
        return _RowsResult(self.rows)


# ── #1195 persisted cross-day max-drawdown evidence ─────────────────────────
def test_persisted_prior_day_breach_is_forensic_not_a_current_day_veto():
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 21, 13, 47, 27))])
    log = {"risk_gate_cutoff_ts_by_strategy": {}}

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 278, log)
    category, explanation = M.classify_divergence(
        (278, "mr", "ES.v.0"), [], [], [], 1, log
    )
    category, _ = M._apply_historical_policy_veto_context(
        category,
        explanation,
        log["deprecated_policy_blocks_by_strategy"].get(278, {}),
        live_count=0,
    )

    assert added == 1
    assert log["historical_max_drawdown_strategy_ids"] == {278}
    assert log["deprecated_policy_block_timestamps_by_strategy"][278] == [
        datetime(2026, 6, 21, 13, 47, 27)
    ]
    assert log["deprecated_policy_blocks_by_strategy"].get(278, {}) == {}
    assert category == "A_MATCH"  # quiet prior-day carry-forward remains quiet
    assert out is ENTRIES and note is None


def test_persisted_prior_day_breach_preserves_configured_dll_risk_gate():
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 21, 13, 47, 27))])
    log = {
        "daily_loss_limit_strategy_ids": {278},
        "risk_gate_cutoff_ts_by_strategy": {278: _dt("14:30")},
    }

    M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)
    category, detail = M.classify_strategy_log_based(
        278, "mr", "ES.v.0", [], [], log
    )

    assert category == "UNKNOWN"
    assert "daily_loss_limit" in detail
    assert "backtest submission coverage is unavailable" in detail
    assert "HISTORICAL POLICY VETO" not in detail
    assert M._permissible_stop_assessment(
        (278, "mr", "ES.v.0"), [_e("15:00")], [], log, 1
    )[0] == "D_RISK_GATE"


def test_main_classification_seam_requires_timed_stop_before_retired_marker_is_excused():
    """A timestampless DLL marker cannot excuse a retired policy veto."""
    strategy = (278, "mr", "ES.v.0")
    log = {
        "daily_loss_limit_strategy_ids": {278},
        "deprecated_policy_blocks_by_strategy": {
            278: {"max_drawdown_circuit_breaker": 1},
        },
    }
    category, detail = M.classify_divergence(strategy, [], [], [], 1, log)
    assert category == "A_MATCH"

    category, detail = M._apply_historical_policy_veto_context(
        category,
        detail,
        log["deprecated_policy_blocks_by_strategy"][278],
        live_count=0,
        permissible_stop_established=M._strategy_had_risk_gate(strategy, log),
    )

    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "[HISTORICAL POLICY VETO]" in detail

    # Marker-only quiet days remain forensic Category I concerns.
    marker_only_category, _ = M._apply_historical_policy_veto_context(
        "A_MATCH",
        "No trades in BT or live (ok)",
        {"max_drawdown_circuit_breaker": 1},
        live_count=0,
    )
    assert marker_only_category == "I_SUPPRESSION_DIVERGENCE"


@pytest.mark.parametrize("at, expected", [
    ("14:00", "A_MATCH"),
    ("14:30", "A_MATCH"),
    ("15:00", "I_SUPPRESSION_DIVERGENCE"),
    ("18:00", "I_SUPPRESSION_DIVERGENCE"),
])
def test_main_seam_requires_actual_retired_receipt_inside_stop_window(monkeypatch, at, expected):
    strategy = (5, "mr", "ES.v.0")
    log = _parse_gate_logs(monkeypatch,
        f"2026-06-22 {at}:00 ERROR src.live.risk max_drawdown_hit_disabling strategy_id=5\n")
    log["operator_disable_windows_by_strategy"] = {5: [(_dt("14:00"), _dt("15:00"))]}
    category, detail = M.classify_divergence(strategy, [], [], [], 1, log)
    assert category == "A_MATCH"
    assert M._strategy_had_risk_gate(strategy, log)  # existence alone is insufficient
    category, detail = M._apply_historical_policy_veto_context(
        category, detail, log["deprecated_policy_blocks_by_strategy"][5], live_count=0,
        permissible_stop_established=M._historical_veto_receipts_covered_by_stop(strategy, log),
    )
    assert category == expected
    assert "HISTORICAL POLICY VETO" in detail


@pytest.mark.parametrize("case", ["untimed", "mixed", "other_seat", "missing_receipt", "null_timestamp"])
def test_incomplete_or_uncovered_retired_receipts_remain_loud(monkeypatch, case):
    line = "max_drawdown_hit_disabling strategy_id=5\n"
    log = _parse_gate_logs(monkeypatch,
        line if case == "untimed" else "2026-06-22 14:30:00 ERROR src.live.risk " + line)
    if case == "mixed":
        M._record_deprecated_policy_block(log, 5, "firm_floor_stale_snapshot",
            "2026-06-22 18:00:00 WARNING firm_floor_stale_snapshot strategy_id=5")
    if case == "missing_receipt":
        log["deprecated_policy_blocks_by_strategy"][5]["max_drawdown_circuit_breaker"] += 1
    seat = 6 if case == "other_seat" else 5
    log["operator_disable_windows_by_strategy"] = {seat: [(_dt("14:00"), _dt("15:00"))]}
    if case == "null_timestamp":
        log["operator_disable_windows_by_strategy"] = {5: [(None, None)]}
        log["current_policy_veto_receipts_by_strategy_reason"][5]["max_drawdown_circuit_breaker"] = [None]
    assert not M._historical_veto_receipts_covered_by_stop((5, "mr", "ES.v.0"), log)


@pytest.mark.parametrize("persisted, covered", [
    (_dt("14:30"), True), (_dt("18:00"), False),
])
def test_persisted_current_receipt_uses_same_temporal_stop_coverage(persisted, covered):
    log = {"operator_disable_windows_by_strategy": {278: [(_dt("14:00"), _dt("15:00"))]}}
    M.hydrate_persisted_max_drawdown_evidence(
        _RiskEvidenceDb([(278, persisted)]), date(2026, 6, 22), log
    )
    assert M._historical_veto_receipts_covered_by_stop((278, "mr", "ES.v.0"), log) is covered


def test_prior_day_forensics_do_not_poison_current_receipt_stop_coverage(monkeypatch):
    log = _parse_gate_logs(monkeypatch,
        "2026-06-22 14:30:00 WARNING firm_floor_stale_snapshot strategy_id=278\n")
    log["operator_disable_windows_by_strategy"] = {278: [(_dt("14:00"), _dt("15:00"))]}
    M.hydrate_persisted_max_drawdown_evidence(
        _RiskEvidenceDb([(278, datetime(2026, 6, 21, 14))]), date(2026, 6, 22), log
    )
    assert M._historical_veto_receipts_covered_by_stop((278, "mr", "ES.v.0"), log)


def test_persisted_only_same_day_breaker_adds_one_marker_but_never_filters_bt():
    # 05:59:59 UTC on June 23 is 23:59:59 MDT on the June 22 MT audit day.
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 23, 5, 59, 59))])
    log = {"risk_gate_cutoff_ts_by_strategy": {}}

    M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 278, log)
    category, detail = M._apply_historical_policy_veto_context(
        "A_MATCH",
        "No trades in BT or live (ok)",
        log["deprecated_policy_blocks_by_strategy"][278],
        live_count=0,
    )

    assert log["deprecated_policy_blocks_by_strategy"][278] == {
        "max_drawdown_circuit_breaker": 1
    }
    assert out is ENTRIES and note is None
    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "markers=1, not trades or submissions" in detail


def test_same_day_journal_and_persisted_breaker_remain_one_marker():
    sid = 278
    journal_timestamp = datetime(2026, 6, 22, 14, 0, 0)
    db = _RiskEvidenceDb([(sid, journal_timestamp)])
    log = {
        "deprecated_policy_blocks_by_strategy": {
            sid: {"max_drawdown_circuit_breaker": 1},
        },
        "deprecated_policy_block_timestamps_by_strategy": {sid: [journal_timestamp]},
        "journal_deprecated_policy_block_timestamps_by_strategy_reason": {
            sid: {"max_drawdown_circuit_breaker": [journal_timestamp]},
        },
    }

    M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)

    # The persisted row is retained as timestamp evidence, but it cannot add a
    # second marker for the same strategy/reason already seen in the journal.
    assert log["deprecated_policy_blocks_by_strategy"][sid] == {
        "max_drawdown_circuit_breaker": 1,
    }
    assert log["deprecated_policy_block_timestamps_by_strategy"][sid] == [
        journal_timestamp,
        journal_timestamp,
    ]


def test_persisted_breaker_does_not_collapse_journal_marker_multiplicity():
    sid = 278
    journal_timestamps = [
        datetime(2026, 6, 22, 14, 0, 0),
        datetime(2026, 6, 22, 14, 5, 0),
    ]
    db = _RiskEvidenceDb([(sid, journal_timestamps[0])])
    log = {
        "deprecated_policy_blocks_by_strategy": {
            sid: {"max_drawdown_circuit_breaker": 2},
        },
        "deprecated_policy_block_timestamps_by_strategy": {sid: journal_timestamps.copy()},
        "journal_deprecated_policy_block_timestamps_by_strategy_reason": {
            sid: {"max_drawdown_circuit_breaker": journal_timestamps.copy()},
        },
    }

    M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)

    assert log["deprecated_policy_blocks_by_strategy"][sid] == {
        "max_drawdown_circuit_breaker": 2,
    }


@pytest.mark.parametrize("persisted, expected_markers", [
    (datetime(2026, 6, 22, 14, 0, 0, 987654), 1),
    (datetime(2026, 6, 22, 14, 10), 2),
])
def test_persisted_breaker_deduplicates_only_matching_journal_second(persisted, expected_markers):
    journal = datetime(2026, 6, 22, 14)
    sid = 278
    log = {
        "deprecated_policy_blocks_by_strategy": {
            sid: {"max_drawdown_circuit_breaker": 1},
        },
        "journal_deprecated_policy_block_timestamps_by_strategy_reason": {
            sid: {"max_drawdown_circuit_breaker": [journal]},
        },
    }
    M.hydrate_persisted_max_drawdown_evidence(
        _RiskEvidenceDb([(sid, persisted)]), date(2026, 6, 22), log
    )
    assert log["deprecated_policy_blocks_by_strategy"][sid] == {
        "max_drawdown_circuit_breaker": expected_markers,
    }
    assert M.apply_risk_gate_to_bt_entries(ENTRIES, sid, log)[0] is ENTRIES


def test_audit_day_persisted_breaker_does_not_override_configured_dll_risk_gate():
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 22, 14, 0, 0))])
    log = {
        "daily_loss_limit_strategy_ids": {278},
        "risk_gate_cutoff_ts_by_strategy": {278: _dt("14:30")},
    }

    M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)
    category, detail = M.classify_strategy_log_based(
        278, "mr", "ES.v.0", [], [], log
    )

    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "daily_loss_limit" in detail
    assert "backtest submission coverage is unavailable" in detail
    assert "[HISTORICAL POLICY VETO]" in detail
    assert "markers=1, not trades or submissions" in detail


def test_persisted_query_requires_current_breach_and_excludes_future_events():
    db = _RiskEvidenceDb([])  # recovered/future rows are excluded by the SQL predicate
    log = {
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
    }

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)

    assert added == 0
    assert log["emergency_disabled_strategy_ids"] == set()
    assert "MIN(be.occurred_at)" in db.statement
    assert "last_live_entry" in db.statement
    assert "DISTINCT ON" not in db.statement
    assert "occurred_at DESC" not in db.statement
    assert "COALESCE(ls.total_pnl, 0) + COALESCE(ls.historical_pnl, 0)" in db.statement
    assert "<= -ls.max_drawdown" in db.statement
    assert "be.occurred_at <= :audit_end" in db.statement
    assert "'max_drawdown_hit_disabling_real'" in db.statement
    assert db.params["audit_end"].date() == date(2026, 6, 23)


def test_persisted_evidence_preserves_earlier_live_log_cutoff():
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 22, 15, 0))])
    earlier = datetime(2026, 6, 22, 14, 30)
    log = {
        "emergency_disabled_strategy_ids": {278},
        "risk_gate_cutoff_ts_by_strategy": {278: earlier},
    }

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 278, log)

    # The historical distinct maxDD ID is retained for forensics, but must not
    # move the earlier permissible cutoff or suppress the counterfactual.
    assert added == 1
    assert log["risk_gate_cutoff_ts_by_strategy"][278] == earlier
    assert out is ENTRIES and note is None


def test_latch_run_start_survives_duplicate_restart_breaker_event():
    # #1230: duplicate 07-23 breaker emission after an executor restart must not
    # advance the cutoff beyond an earlier same-session BT entry.
    db = _RiskEvidenceDb([(278, datetime(2026, 7, 21, 13, 47, 27))])
    log = {
        "historical_max_drawdown_strategy_ids": {278},
        "risk_gate_cutoff_ts_by_strategy": {278: datetime(2026, 7, 23, 13, 31, 11)},
    }
    entries = [
        {"time": pd.Timestamp("2026-07-23 13:31:00", tz="UTC"), "action": "Buy"},
    ]

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 7, 23), log)
    out, note = M.apply_risk_gate_to_bt_entries(entries, 278, log)

    assert added == 0
    assert "MIN(be.occurred_at)" in db.statement
    assert "be.occurred_at > (le.last_entry_at AT TIME ZONE 'UTC')" in db.statement
    assert "occurred_at DESC" not in db.statement
    # A historic breaker may be retained, but it cannot suppress this replay.
    assert log["risk_gate_cutoff_ts_by_strategy"][278] == datetime(2026, 7, 23, 13, 31, 11)
    assert out is entries and note is None


def test_breaker_event_before_a_later_live_entry_is_not_hydrated():
    # A later live entry proves the max-drawdown latch was released, so an earlier
    # breaker event supplies no positive evidence for suppression.
    db = _RiskEvidenceDb([])
    log = {
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
    }

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 7, 23), log)

    assert "be.occurred_at > (le.last_entry_at AT TIME ZONE 'UTC')" in db.statement
    assert added == 0
    assert log["emergency_disabled_strategy_ids"] == set()


# ── anti-masking: no evidence => never suppress ──────────────────────────────
def test_no_log_info_returns_unchanged():
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, None)
    assert out is ENTRIES and note is None


def test_strategy_with_no_gate_evidence_unchanged():
    log = {
        "daily_loss_limit_strategy_ids": {99},
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {99: _dt("14:30")},
        "risk_gate_softblock_span_by_strategy": {},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)  # sid 5 has NO evidence
    assert out is ENTRIES and note is None


def test_empty_entries_unchanged():
    log = {"daily_loss_limit_strategy_ids": {5}, "risk_gate_cutoff_ts_by_strategy": {5: _dt("14:30")}}
    out, note = M.apply_risk_gate_to_bt_entries([], 5, log)
    assert out == [] and note is None


# ── daily_loss_limit: drop entries strictly after the cutoff ─────────────────
def test_daily_loss_limit_suppresses_after_cutoff():
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("15:00")},
        "risk_gate_softblock_span_by_strategy": {},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    # 14:00, 14:30, 15:00 kept (<= cutoff); 15:30, 16:00 dropped.
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "14:30:00", "15:00:00"]
    assert "suppressed 2 BT entries" in note and "daily_loss_limit" in note


def test_post_gate_bt_entry_with_nearby_live_is_kept_not_masked():
    # Proximity guard: live re-entered AFTER the gate (pnl recovery), so the post-gate BT
    # entry at 15:30 must be KEPT (live took it) — only the truly-declined 16:00 is dropped.
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("15:00")},
        "risk_gate_softblock_span_by_strategy": {},
    }
    live = [_live("15:30")]
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log, live, timing_tolerance_secs=180)
    # 15:30 kept (live near); only 16:00 (no nearby live) dropped.
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "14:30:00", "15:00:00", "15:30:00"]
    assert "suppressed 1 BT entry" in note


def test_daily_loss_limit_boundary_entry_at_cutoff_is_kept():
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("16:00")},  # == last entry
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert len(out) == 5 and note is None  # nothing strictly after => unchanged


def test_daily_loss_limit_in_set_but_no_timestamp_does_not_suppress():
    # Anti-masking: cannot bound a mid-session cutoff without a timestamp => keep all.
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy": {},  # no ts captured
        "risk_gate_softblock_span_by_strategy": {},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert out is ENTRIES and note is None


# ── mixed permissible-stop cutoffs remain reason-specific ───────────────────
def test_earlier_dll_keeps_its_interval_before_later_lifecycle_stop(monkeypatch):
    """A later lifecycle stop cannot erase the already documented DLL interval."""
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
2026-06-22 16:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
""")
    entries = [_e("14:30"), _e("15:00"), _e("15:30")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), filtered, [], [], 1, log
    )

    assert log["risk_gate_cutoff_ts_by_strategy"][5] == _dt("14:00")
    assert log["risk_gate_cutoff_ts_by_strategy_reason"][5] == {
        "daily_loss_limit": _dt("14:00"), "lifecycle_stop": _dt("16:00"),
    }
    assert filtered == []
    assert "daily_loss_limit, in 14:00:00-16:00:00Z" in note
    assert category == "A_MATCH", detail
    assert M._permissible_gate_windows(log, 5) == [
        ("graduation_or_payout_lifecycle_stop", _dt("16:00"), None),
        ("daily_loss_limit", _dt("14:00"), _dt("16:00")),
    ]


def test_earlier_dll_and_later_operator_stop_preserve_post_release_gap(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
""")
    log["operator_disable_windows_by_strategy"] = {
        5: [(_dt("16:00"), _dt("17:00"))],
    }
    entries = [_e("13:00"), _e("13:30"), _e("14:30"), _e("16:30"), _e("17:30")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)

    assert filtered == [entries[0], entries[1], entries[4]]
    assert "suppressed 2 BT entries" in note
    assert "daily_loss_limit, in 14:00:00-16:00:00Z" in note
    assert "operator_disable, in 16:00:00-17:00:00Z" in note
    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), filtered, [], [], 1, log
    )
    assert category == "I_SUPPRESSION_DIVERGENCE", detail


def test_dll_inside_bounded_lifecycle_stop_does_not_mask_released_entries(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
""")
    log["lifecycle_stop_windows_by_strategy"] = {
        5: [(_dt("13:00"), _dt("15:00"))],
    }
    entries = [_e("14:30"), _e("15:30")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)

    assert filtered == [entries[1]]
    assert "suppressed 1 BT entry" in note
    assert ("daily_loss_limit", _dt("14:00"), _dt("15:00")) in (
        M._permissible_gate_windows(log, 5)
    )


def test_parser_retains_new_dll_after_release_without_extending_old_hit(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
2026-06-22 16:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
""")
    log["operator_disable_windows_by_strategy"] = {
        5: [(_dt("13:00"), _dt("15:00"))],
    }
    entries = [_e("14:30"), _e("15:30"), _e("16:30")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)

    assert log["risk_gate_cutoff_ts_by_strategy_reason"][5]["daily_loss_limit"] == _dt("14:00")
    assert log["daily_loss_limit_hit_timestamps_by_strategy"][5] == [
        _dt("14:00"), _dt("16:00"),
    ]
    assert filtered == [entries[1]]
    assert "suppressed 2 BT entries" in note
    assert ("daily_loss_limit", _dt("16:00"), None) in M._permissible_gate_windows(log, 5)


def test_log_based_dll_release_cannot_excuse_later_retired_veto(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
2026-06-22 16:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 17:00:00 INFO src.live.executor eval_profit_take_released_below_target strategy_id=5
2026-06-22 18:00:00 ERROR src.live.risk max_drawdown_hit_disabling: strategy_id=5
""")

    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("18:30")], 5, log)
    category, detail = M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)

    assert filtered == [_e("18:30")]
    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "backtest submission coverage is unavailable" in detail
    assert "[HISTORICAL POLICY VETO]" in detail


@pytest.mark.parametrize("window_key", [
    "operator_disable_windows_by_strategy",
    "lifecycle_stop_windows_by_strategy",
    "graduation_disable_windows_by_strategy",
])
def test_log_based_mid_session_stop_does_not_claim_whole_day_coverage(window_key):
    log = {window_key: {5: [(_dt("16:00"), None)]}}
    category, detail = M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)
    assert category == "UNKNOWN"
    assert "no whole-session risk-gate attribution" in detail


def test_log_based_durable_session_stop_requires_no_contradictory_activity():
    log = {"operator_disable_windows_by_strategy": {5: [(None, None)]}}
    category, detail = M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)
    assert category == "D_RISK_GATE" and "throughout the audit session" in detail

    log["signal_emit_by_strategy"] = {5: 1}
    category, detail = M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)
    assert category == "UNKNOWN"
    assert "coverage is unavailable" in detail


def test_untimed_lifecycle_marker_cannot_create_session_start_window():
    log = {"lifecycle_stop_strategy_ids": {5}, "risk_gate_cutoff_ts_by_strategy": {}}
    assert M._permissible_gate_windows(log, 5) == []
    assert not M._strategy_had_risk_gate((5, "mr", "ES.v.0"), log)
    assert M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)[0] == "UNKNOWN"


def test_earlier_lifecycle_stop_still_filters_later_dll_entries(monkeypatch):
    """Reversed reasons retain the lifecycle cutoff rather than DLL ordering."""
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 16:00:00 INFO src.live.risk daily_loss_limit_hit strategy_id=5
""")
    entries = [_e("14:30"), _e("15:00"), _e("15:30")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)

    assert log["risk_gate_cutoff_ts_by_strategy_reason"][5] == {
        "lifecycle_stop": _dt("14:00"), "daily_loss_limit": _dt("16:00"),
    }
    assert filtered == []
    assert "graduation_or_payout_lifecycle_stop" in note
    assert "after 14:00:00Z" in note


def test_dll_after_operator_reactivation_keeps_both_stop_windows():
    log = {
        "operator_disable_windows_by_strategy": {5: [(_dt("14:00"), _dt("15:00"))]},
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy_reason": {5: {"daily_loss_limit": _dt("16:00")}},
    }
    entries = [_e("14:30"), _e("15:30"), _e("17:00")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    assert filtered == [entries[1]]
    assert "suppressed 2 BT entries" in note
    assert "operator_disable, in 14:00:00-15:00:00Z" in note
    assert "daily_loss_limit, after 16:00:00Z" in note
    category, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [entries[0], entries[2]], [], log, 1
    )
    assert category == "D_RISK_GATE"
    assert "independent permissible stop windows" in detail


def test_earlier_lifecycle_stop_is_not_hidden_by_later_operator_disable(monkeypatch):
    """Both evidenced stops count; the earlier lifecycle cutoff explains the gap."""
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 16:00:00 INFO src.live.executor strategy_disabled_by_operator strategy_id=5
""")
    entries = [_e("14:30"), _e("15:00"), _e("15:30")]

    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), filtered, [], [], 1, log
    )

    assert filtered == []
    assert "graduation_or_payout_lifecycle_stop" in note
    assert category == "A_MATCH", detail
    stop_category, stop_detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), entries, [], log, 1
    )
    assert stop_category == "D_RISK_GATE", stop_detail


def test_eval_settlement_release_restores_audit_submission_expectation(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 14:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
""")
    pending, released = _e("14:02"), [_e("15:00"), _e("15:30"), _e("16:00")]
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), _dt("14:05"))]
    filtered, note = M.apply_risk_gate_to_bt_entries([pending, *released], 5, log)
    assert filtered == released
    assert "14:00:00-14:05:00Z" in note
    category, detail = M.classify_divergence((5, "mr", "ES.v.0"), filtered, [], [], 1, log)
    assert category == "I_SUPPRESSION_DIVERGENCE", detail
    assert "outside every evidenced stop window" in detail
    category, detail = M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)
    assert category == "UNKNOWN", detail
    stop_category, stop_detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [pending], [], log, 1
    )
    assert stop_category == "D_RISK_GATE" and "until 14:05:00Z" in stop_detail


def test_eval_settlement_multiple_stop_release_episodes(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 14:01:00 INFO src.live.executor entry_deferred_dropped_eval_settlement_pending strategy_id=5
2026-06-22 14:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
2026-06-22 15:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 15:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
""")
    assert log["lifecycle_stop_windows_by_strategy"][5] == [
        (_dt("14:00"), _dt("14:05")), (_dt("15:00"), _dt("15:05")),
    ]
    between = _e("14:30")
    filtered, note = M.apply_risk_gate_to_bt_entries(
        [_e("14:02"), between, _e("15:02")], 5, log
    )
    assert filtered == [between]
    assert "suppressed 2 BT entries" in note


def test_durable_eval_release_bounds_a_missing_journal_release(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
""")

    class DB:
        def execute(self, query, params):
            assert "FROM eval_auto_transitions" in str(query)
            assert params["start"] < params["end_dt"]
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), _dt("14:00"),
                     "released_below_target", _dt("14:05"), None, 311)]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), _dt("14:05"))]
    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("14:02"), _e("15:00")], 5, log)
    assert filtered == [_e("15:00")]


def test_logged_eval_release_bounds_stale_open_durable_hold(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 14:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
""")

    class DB:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), _dt("14:00"),
                     "pending", None, None, 311)]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), _dt("14:05"))]
    entries = [_e("14:02"), _e("15:00")]
    filtered, _ = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    assert filtered == [entries[1]]


def test_release_only_journal_bounds_prior_day_stale_eval_hold(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 15:00:00 WARNING src.live.executor eval_profit_take_released_below_target transition_id=311 strategy_id=5
""")

    class DB:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), datetime(2026, 6, 21, 23),
                     "awaiting_settlement", None, None, 311)]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(None, _dt("15:00"))]
    before, after = _e("14:00"), _e("16:00")
    assert M.apply_risk_gate_to_bt_entries([before, after], 5, log)[0] == [after]
    assert M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [after], [], log, 1
    )[0] != "D_RISK_GATE"
    assert M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)[0] == "UNKNOWN"


def test_eval_release_matches_transition_across_siblings_and_new_assignments(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 15:00:00 WARNING src.live.executor eval_profit_take_released_below_target transition_id=311 strategy_id=5
""")
    prior = datetime(2026, 6, 21, 23)
    created = datetime(2026, 6, 21, 10)

    class DB:
        def execute(self, query, params):
            assert "eat.passed_at, eat.id" in str(query)
            return self

        def fetchall(self):
            return [
                (5, created, prior, "awaiting_settlement", None, None, 311),
                (5, created, _dt("16:00"), "pending", None, None, 312),
                (6, created, prior, "awaiting_settlement", None, None, 311),
                (7, _dt("16:00"), prior, "awaiting_settlement", None, None, 311),
                (8, created, prior, "awaiting_settlement", None, None, 313),
            ]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"] == {
        5: [(None, _dt("15:00")), (_dt("16:00"), None)],
        6: [(None, _dt("15:00"))],
        8: [(None, None)],
    }
    gap, later_hold = _e("15:30"), _e("16:30")
    assert M.apply_risk_gate_to_bt_entries([gap, later_hold], 5, log)[0] == [gap]
    assert M.apply_risk_gate_to_bt_entries([gap], 6, log)[0] == [gap]
    assert M.apply_risk_gate_to_bt_entries([later_hold], 7, log)[0] == [later_hold]
    assert M.apply_risk_gate_to_bt_entries([later_hold], 8, log)[0] == []


def test_unrelated_identified_release_cannot_close_same_strategy_hold(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement transition_id=312 strategy_id=5
2026-06-22 14:30:00 INFO src.live.executor entry_deferred_dropped_eval_settlement_pending strategy_id=5
2026-06-22 15:00:00 WARNING src.live.executor eval_profit_take_released_below_target transition_id=311 strategy_id=5
""")
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), None)]

    class DB:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), _dt("14:00"),
                     "awaiting_settlement", None, None, 312)]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), None)]
    assert M.apply_risk_gate_to_bt_entries([_e("16:00")], 5, log)[0] == []


def test_later_bounded_journal_hold_survives_unrelated_durable_episode(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 14:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
2026-06-22 15:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 15:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
""")

    class DB:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), _dt("14:00"),
                     "released_below_target", _dt("14:05"), None, 311)]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [
        (_dt("14:00"), _dt("14:05")), (_dt("15:00"), _dt("15:05"))
    ]
    entries = [_e("14:02"), _e("14:30"), _e("15:02"), _e("16:00")]
    assert M.apply_risk_gate_to_bt_entries(entries, 5, log)[0] == [entries[1], entries[3]]


def test_malformed_eval_row_preserves_unrelated_bounded_stop(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 14:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=6
""")

    class DB:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [(6, datetime(2026, 6, 21, 10), _dt("14:00"),
                     "released_below_target", None, None, 311)]

    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"] == {
        5: [(_dt("14:00"), _dt("14:05"))]
    }
    assert M.apply_risk_gate_to_bt_entries([_e("14:02")], 5, log)[0] == []
    assert M.apply_risk_gate_to_bt_entries([_e("15:00")], 6, log)[0] == [_e("15:00")]


def test_durable_prior_day_eval_hold_ends_at_same_day_release():
    class DB:
        def execute(self, query, params):
            assert "FROM eval_auto_transitions" in str(query)
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), datetime(2026, 6, 21, 23),
                     "released_below_target", _dt("15:00"), None, 311)]

    log = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(None, _dt("15:00"))]
    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("14:00"), _e("15:30")], 5, log)
    assert filtered == [_e("15:30")]


def test_durable_eval_hold_projects_to_account_siblings_and_respects_creation():
    class DB:
        def execute(self, query, params):
            sql = str(query)
            assert "ls.sim_account_id = eat.sim_account_id" in sql
            assert "ls.created_at AT TIME ZONE 'UTC'" in sql
            return self

        def fetchall(self):
            return [
                (5, datetime(2026, 6, 21, 10), _dt("14:00"),
                 "released_below_target", _dt("15:00"), None, 311),
                (6, datetime(2026, 6, 21, 10), _dt("14:00"),
                 "released_below_target", _dt("15:00"), None, 311),
                (7, _dt("14:15"), _dt("14:00"),
                 "released_below_target", _dt("15:00"), None, 311),
            ]

    log = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), _dt("15:00"))]
    assert log["lifecycle_stop_windows_by_strategy"][6] == [(_dt("14:00"), _dt("15:00"))]
    assert log["lifecycle_stop_windows_by_strategy"][7] == [(_dt("14:15"), _dt("15:00"))]
    during = [_e("14:10"), _e("14:20"), _e("14:30")]
    filtered, note = M.apply_risk_gate_to_bt_entries(during, 6, log)
    assert filtered == [] and "suppressed 3 BT entries" in note
    category, detail = M._permissible_stop_assessment(
        (6, "mr", "ES.v.0"), during, [], log, 1
    )
    assert category == "D_RISK_GATE" and "until 15:00:00Z" in detail
    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("14:10"), _e("14:20")], 7, log)
    assert filtered == [_e("14:10")]
    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("14:30"), _e("15:30")], 6, log)
    assert filtered == [_e("15:30")]


def test_passed_eval_does_not_suppress_later_authorized_assignment():
    class DB:
        def execute(self, query, params):
            sql = str(query)
            assert "eat.passed_at" in sql
            assert "ls.created_at AT TIME ZONE 'UTC'" in sql
            return self

        def fetchall(self):
            return [
                (5, datetime(2026, 9, 24, 10), datetime(2026, 9, 25, 14),
                 "passed", datetime(2026, 9, 25, 15), datetime(2026, 9, 25, 15), 311),
                (6, datetime(2026, 9, 28, 10), datetime(2026, 9, 25, 14),
                 "passed", datetime(2026, 9, 25, 15), datetime(2026, 9, 25, 15), 311),
            ]

    log = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 9, 29), log)
    assert log["lifecycle_stop_windows_by_strategy"] == {}
    graduation_day = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 9, 25), graduation_day)
    assert graduation_day["lifecycle_stop_windows_by_strategy"][5] == [
        (datetime(2026, 9, 25, 14), datetime(2026, 9, 25, 15))
    ]
    assert 6 not in graduation_day["lifecycle_stop_windows_by_strategy"]


@pytest.mark.parametrize("prior_day", [False, True])
def test_reconciled_eval_hold_ends_when_disabled_seats_resume(prior_day):
    day_before = datetime(2026, 6, 21, 23)
    triggered = day_before if prior_day else _dt("14:00")
    passed = day_before if prior_day else _dt("15:00")

    class DB:
        def execute(self, query, params):
            assert "eat.state IN ('passed', 'reconciled_below_target')" in str(query)
            return self

        def fetchall(self):
            return [(5, datetime(2026, 6, 21, 10), triggered,
                     "reconciled_below_target", _dt("16:00"), passed, 311)]

    log = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_eval_lifecycle_evidence(DB(), date(2026, 6, 22), log)
    if prior_day:
        assert 5 not in log["lifecycle_stop_windows_by_strategy"]
    else:
        assert log["lifecycle_stop_windows_by_strategy"][5] == [
            (_dt("14:00"), _dt("15:00"))
        ]

    class GraduationDB:
        def execute(self, query, params):
            assert "unnest(eat.disabled_strategy_ids)" in str(query)
            return self

        def fetchall(self):
            return [(5, passed, "reconciled_below_target", _dt("16:00"), None)]

    M.hydrate_graduation_disable_evidence(GraduationDB(), date(2026, 6, 22), log)
    assert log["graduation_disable_windows_by_strategy"][5] == [
        (None if prior_day else _dt("15:00"), _dt("16:00"))
    ]
    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("15:30"), _e("16:30")], 5, log)
    assert filtered == [_e("16:30")]


def test_graduated_seat_stop_is_bounded_by_reconcile_or_authorized_reactivation():
    class DB:
        def execute(self, query, params):
            sql = str(query)
            assert "unnest(eat.disabled_strategy_ids)" in sql
            assert "live_strategy_operator_events" in sql
            assert "live_strategies_audit" in sql
            return self

        def fetchall(self):
            return [
                (5, _dt("15:00"), "passed", None, None),
                (6, _dt("15:00"), "reconciled_below_target", _dt("16:00"), None),
                (7, _dt("15:00"), "passed", None, _dt("16:00")),
            ]

    log = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_graduation_disable_evidence(DB(), date(2026, 6, 22), log)
    assert log["graduation_disable_windows_by_strategy"] == {
        5: [(_dt("15:00"), None)],
        6: [(_dt("15:00"), _dt("16:00"))],
        7: [(_dt("15:00"), _dt("16:00"))],
    }
    assert 9 not in log["graduation_disable_windows_by_strategy"]
    for sid in (6, 7):
        filtered, _ = M.apply_risk_gate_to_bt_entries([_e("15:30"), _e("16:30")], sid, log)
        assert filtered == [_e("16:30")]
    filtered, _ = M.apply_risk_gate_to_bt_entries([_e("15:30"), _e("16:30")], 5, log)
    assert filtered == []


def test_malformed_graduation_row_does_not_erase_another_seat_stop():
    class DB:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [
                (5, _dt("14:00"), "passed", None, None),
                (6, _dt("14:00"), "reconciled_below_target", None, None),
            ]

    log = {}
    M.hydrate_graduation_disable_evidence(DB(), date(2026, 6, 22), log)
    assert log["graduation_disable_windows_by_strategy"] == {5: [(_dt("14:00"), None)]}
    assert M.apply_risk_gate_to_bt_entries([_e("15:00")], 5, log)[0] == []
    assert M.apply_risk_gate_to_bt_entries([_e("15:00")], 6, log)[0] == [_e("15:00")]


@pytest.mark.parametrize("prior_day", [False, True])
def test_legacy_reenable_bounds_graduation_disable_without_operator_event(prior_day):
    passed = datetime(2026, 6, 21, 20) if prior_day else _dt("14:00")
    enabled = datetime(2026, 6, 21, 22) if prior_day else _dt("15:00")

    class DB:
        def execute(self, query, params):
            sql = str(query)
            assert "FROM live_strategies_audit a" in sql
            assert "a.before_state->>'is_enabled' = 'false'" in sql
            assert "a.after_state->>'is_enabled' = 'true'" in sql
            assert "a.changed_at > (eat.passed_at AT TIME ZONE 'UTC')" in sql
            return self

        def fetchall(self):
            # The legacy API supplied no operator activation event. The SQL
            # returns the earliest durable row-audit reactivation instead.
            return [(5, passed, "passed", None, enabled)]

    log = {"lifecycle_stop_windows_by_strategy": {}}
    M.hydrate_graduation_disable_evidence(DB(), date(2026, 6, 22), log)
    later = [_e("16:00")]
    assert M.apply_risk_gate_to_bt_entries(later, 5, log)[0] == later
    category, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), later, [], log, 1
    )
    assert category is None, detail
    assert M.classify_strategy_log_based(5, "mr", "ES.v.0", [], [], log)[0] != "D_RISK_GATE"
    if prior_day:
        assert log["graduation_disable_windows_by_strategy"] == {}
    else:
        assert log["graduation_disable_windows_by_strategy"][5] == [(passed, enabled)]


def test_failed_operator_query_does_not_abort_lifecycle_evidence_read():
    class Session:
        def __init__(self, fail, graduation=False):
            self.fail = fail
            self.graduation = graduation
            self.closed = False

        def execute(self, query, params):
            if self.fail:
                assert "FROM live_strategy_operator_events" in str(query)
                raise RuntimeError("statement timeout; transaction is aborted")
            assert "FROM eval_auto_transitions" in str(query)
            if self.graduation:
                assert "unnest(eat.disabled_strategy_ids)" in str(query)
            return self

        def fetchall(self):
            if self.graduation:
                return []
            return [(5, datetime(2026, 6, 21, 10), _dt("14:00"),
                     "released_below_target", _dt("14:05"), None, 311)]

        def close(self):
            self.closed = True

    sessions = [Session(True), Session(False), Session(False, graduation=True)]
    pending = sessions.copy()
    log = {"lifecycle_stop_windows_by_strategy": {}, "lifecycle_stop_strategy_ids": set()}
    M.hydrate_permissible_stop_evidence(
        lambda: pending.pop(0), date(2026, 6, 22), log
    )
    assert not pending and all(session.closed for session in sessions)
    assert log["operator_disable_windows_by_strategy"] == {}
    assert log["lifecycle_stop_windows_by_strategy"][5] == [(_dt("14:00"), _dt("14:05"))]


def test_failed_eval_read_keeps_bounded_journal_and_drops_open_marker(monkeypatch):
    log = _parse_gate_logs(monkeypatch, """\
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=5
2026-06-22 14:05:00 WARNING src.live.executor eval_profit_take_released_below_target strategy_id=5
2026-06-22 14:00:00 INFO src.live.executor eval_profit_take_flattened_awaiting_settlement strategy_id=6
""")

    class DB:
        def __init__(self, index):
            self.index = index

        def execute(self, query, params):
            if self.index == 1:
                raise RuntimeError("eval transition ledger unavailable")
            return self

        def fetchall(self):
            return []

        def close(self):
            pass

    pending = iter(DB(i) for i in range(3))
    M.hydrate_permissible_stop_evidence(lambda: next(pending), date(2026, 6, 22), log)
    assert log["lifecycle_stop_windows_by_strategy"] == {
        5: [(_dt("14:00"), _dt("14:05"))]
    }
    assert M.apply_risk_gate_to_bt_entries([_e("14:02")], 5, log)[0] == []
    assert M.apply_risk_gate_to_bt_entries([_e("15:00")], 6, log)[0] == [_e("15:00")]


def test_failed_operator_ledger_read_cannot_turn_journal_marker_into_session_stop():
    class Session:
        def __init__(self, name):
            self.name = name

        def execute(self, query, params):
            if self.name == "operator":
                raise RuntimeError("operator ledger unavailable")
            return self

        def fetchall(self):
            return []

        def close(self):
            pass

    sessions = iter(Session(name) for name in ("operator", "eval", "graduation"))
    log = {
        "operator_disabled_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy_reason": {
            5: {"operator_disable": _dt("14:00")}
        },
    }
    M.hydrate_permissible_stop_evidence(
        lambda: next(sessions), date(2026, 6, 22), log
    )
    entries = [_e("15:00")]
    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    category, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), entries, [], log, 1
    )
    log_category, _ = M.classify_strategy_log_based(
        5, "mr", "ES.v.0", [], [], log
    )
    assert log["operator_disable_windows_by_strategy"] == {}
    assert filtered == entries and note is None
    assert category is None and detail is None
    assert log_category != "D_RISK_GATE"


@pytest.mark.parametrize("activation_action", ["activate_normal", "activate_direct"])
def test_durable_operator_disable_window_ends_at_reactivation(activation_action):
    class DB:
        def execute(self, query, params):
            assert "live_strategy_operator_events" in str(query)
            assert "live_strategies_audit" in str(query)
            assert "'activate_direct'" in str(query)
            assert params["start"] < datetime(2026, 6, 22, 14, 0, tzinfo=params["start"].tzinfo)
            return self

        def fetchall(self):
            return [
                (5, "disable", _dt("14:00")),
                (5, activation_action, _dt("15:00")),
            ]

    log = {}
    M.hydrate_operator_disable_evidence(DB(), date(2026, 6, 22), log)
    assert log["operator_disabled_strategy_ids"] == {5}
    assert log["operator_disable_windows_by_strategy"][5] == [
        (_dt("14:00"), _dt("15:00"))
    ]
    entries = [_e("13:30"), _e("14:30"), _e("15:30")]
    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    assert filtered == [entries[0], entries[2]]
    assert "operator_disable" in note
    category, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [entries[1]], [], log, 1
    )
    assert category == "D_RISK_GATE", detail
    category, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [entries[2]], [], log, 1
    )
    assert category is None and "outside every evidenced stop window" in detail
    suspect_after_reactivation = [{
        "opened_at": _dt("16:00"), "pnl": 0, "duration_secs": 30,
        "entry_suspect": True,
    }]
    category, detail = M.classify_strategy_log_based(
        5, "mr", "ES.v.0", suspect_after_reactivation, [], log
    )
    assert category == "B_DATA_SOURCE" and "entry_suspect" in detail


@pytest.mark.parametrize("prior_day", [False, True])
def test_legacy_reenable_audit_transition_closes_unpaired_disable(prior_day):
    """A legacy enable omitted the operator event before its producer was fixed."""
    disable = datetime(2026, 6, 21, 21, 0) if prior_day else _dt("14:00")
    enabled = datetime(2026, 6, 21, 22, 0) if prior_day else _dt("15:00")

    class DB:
        def execute(self, query, params):
            sql = str(query)
            assert "FROM live_strategies_audit a" in sql
            assert "a.before_state->>'is_enabled' = 'false'" in sql
            assert "a.after_state->>'is_enabled' = 'true'" in sql
            assert "a.changed_columns @> ARRAY['is_enabled']::text[]" in sql
            assert params["end_utc_naive"].tzinfo is None
            return self

        def fetchall(self):
            # The SQL's action_history includes the operator disable and the
            # row-level audit enable even though the operator ledger has no
            # matching activation event. Before session start the query returns
            # only the latest opening action per assignment.
            return ([(5, "activate_normal", enabled)] if prior_day else
                    [(5, "disable", disable), (5, "activate_normal", enabled)])

    log = {}
    M.hydrate_operator_disable_evidence(DB(), date(2026, 6, 22), log)
    entries = [_e("14:30"), _e("16:00")]
    filtered, _ = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    if prior_day:
        assert log["operator_disable_windows_by_strategy"] == {}
        assert filtered == entries
    else:
        assert log["operator_disable_windows_by_strategy"][5] == [(disable, enabled)]
        assert filtered == [entries[1]]
    category, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [entries[1]], [], log, 1
    )
    assert category is None
    if not prior_day:
        assert "outside every evidenced stop window" in detail


def test_prior_day_disable_is_bounded_by_current_day_reactivation():
    class DB:
        def execute(self, query, params):
            sql = str(query)
            assert "DISTINCT ON (live_strategy_id)" in sql
            assert "created_at < :start" in sql
            assert params["start"] < params["end_dt"]
            return self

        def fetchall(self):
            return [
                (5, "disable", datetime(2026, 6, 21, 23, 0)),
                (5, "activate_normal", _dt("15:00")),
            ]

    log = {}
    M.hydrate_operator_disable_evidence(DB(), date(2026, 6, 22), log)
    assert log["operator_disable_windows_by_strategy"][5] == [(None, _dt("15:00"))]
    entries = [_e("14:00"), _e("15:30")]
    filtered, note = M.apply_risk_gate_to_bt_entries(entries, 5, log)
    assert filtered == [entries[1]]
    assert "from session start until 15:00:00Z" in note
    before, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [entries[0]], [], log, 1
    )
    assert before == "D_RISK_GATE" and "until 15:00:00Z" in detail
    after, detail = M._permissible_stop_assessment(
        (5, "mr", "ES.v.0"), [entries[1]], [], log, 1
    )
    assert after is None and "outside every evidenced stop window" in detail


# ── classify_divergence permissible-stop evidence ────────────────────────────
def test_timestamped_dll_classifies_only_missing_entries_after_the_gate():
    entries = [_e("14:00"), _e("14:30"), _e("15:00")]
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("13:45")},
    }

    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), entries, [], [], 1, log
    )

    assert category == "D_RISK_GATE"
    assert "daily_loss_limit at 13:45:00Z precedes all 3 unmatched BT submission(s)" in detail


def test_timestampless_dll_remains_category_i_without_denying_logged_evidence():
    entries = [_e("14:00"), _e("14:30"), _e("15:00")]
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy": {},
    }

    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), entries, [], [], 1, log
    )

    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "daily_loss_limit was positively logged, but its timestamp is unavailable" in detail
    assert "no permissible DLL/lifecycle stop established" not in detail


def test_log_based_timestampless_dll_is_evidence_gap_not_stop():
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy_reason": {5: {}},
    }
    category, detail = M.classify_strategy_log_based(
        5, "mr", "ES.v.0", [], [], log
    )
    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "timestamp is unavailable" in detail
    assert not M._strategy_had_risk_gate((5, "mr", "ES.v.0"), log)


def test_timestamped_stop_keeps_pre_stop_missing_submission_loud():
    entries = [_e("14:00"), _e("14:30"), _e("15:00")]
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("14:30")},
    }

    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), entries, [], [], 1, log
    )

    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "2 unmatched BT submission(s) occurred outside every evidenced stop window" in detail


@pytest.mark.parametrize(
    ("stop_key", "expected_detail"),
    [
        ("operator_disabled_strategy_ids", "explicit operator disable"),
        ("lifecycle_stop_strategy_ids", "configured graduation/payout lifecycle stop"),
    ],
)
def test_logged_session_wide_operator_or_lifecycle_stop_is_risk_gate(stop_key, expected_detail):
    entries = [_e("14:00"), _e("14:30"), _e("15:00")]
    log = {stop_key: {5}, "risk_gate_cutoff_ts_by_strategy": {}}
    if stop_key == "operator_disabled_strategy_ids":
        log["operator_disable_windows_by_strategy"] = {5: [(None, None)]}
    else:
        log["lifecycle_stop_windows_by_strategy"] = {5: [(None, None)]}

    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), entries, [], [], 1, log
    )

    assert category == "D_RISK_GATE"
    assert f"{expected_detail} positively logged as a session-wide entry stop" in detail


def test_no_permissible_stop_keeps_missing_submissions_unexplained():
    entries = [_e("14:00"), _e("14:30"), _e("15:00")]

    category, detail = M.classify_divergence(
        (5, "mr", "ES.v.0"), entries, [], [], 1, {}
    )

    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "no permissible DLL/lifecycle stop established" in detail


# ── emergency_disable ────────────────────────────────────────────────────────
def test_explicit_operator_disable_with_timestamp_suppresses_after():
    log = {
        "operator_disabled_strategy_ids": {5},
        "operator_disable_windows_by_strategy": {5: [(_dt("14:30"), None)]},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "14:30:00"]
    assert "operator_disable" in note


def test_explicit_operator_disable_without_timestamp_drops_all_session_wide():
    log = {
        "operator_disabled_strategy_ids": {5},
        "operator_disable_windows_by_strategy": {5: [(None, None)]},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert out == [] and "session-wide" in note


# ── soft-block span (#581) ───────────────────────────────────────────────────
def test_deprecated_softblock_span_never_suppresses_counterfactual_entries():
    log = {
        "emergency_disabled_strategy_ids": set(),
        "daily_loss_limit_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
        "risk_gate_softblock_span_by_strategy": {5: [_dt("15:00"), _dt("16:00")]},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    # maxDD unloaded-balance markers remain forensic telemetry, not a veto.
    assert out is ENTRIES and note is None


def test_deprecated_softblock_span_cannot_explain_any_missing_entry():
    # A #581 soft-block is a BOUNDED window [first_ts, last_ts]. Live resumes trading AFTER
    # last_ts, so a missed BT signal past the span END must be KEPT (not suppressed) — else
    # it would collapse into a false A_MATCH (Forge re-verify CRITICAL).
    log = {
        "emergency_disabled_strategy_ids": set(),
        "daily_loss_limit_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
        "risk_gate_softblock_span_by_strategy": {5: [_dt("14:30"), _dt("15:00")]},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert out is ENTRIES and note is None


def test_softblock_post_span_missed_signal_is_not_masked_into_a_match():
    # End-to-end: a BT signal AFTER the soft-block ended, with NO live trade, must surface as
    # a divergence (live missed it) — never A_MATCH(0==0) via wrongful suppression.
    log = {
        "emergency_disabled_strategy_ids": set(),
        "daily_loss_limit_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
        "risk_gate_softblock_span_by_strategy": {5: [_dt("14:00"), _dt("14:30")]},
    }
    bt = [_e("15:00")]  # signal AFTER the span ended
    entries, _ = M.apply_risk_gate_to_bt_entries(bt, 5, log, [], timing_tolerance_secs=180)
    assert len(entries) == 1  # NOT suppressed (post-span)
    cat, _ = M.classify_divergence((5, "mr", "ES.v.0"), entries, [], [], 1, log)
    assert cat != "A_MATCH"


# ── _record_risk_gate_cutoff: earliest wins, timeless lines ignored ──────────
def test_record_cutoff_keeps_earliest():
    patterns = {"risk_gate_cutoff_ts_by_strategy": {}}
    M._record_risk_gate_cutoff(patterns, 5, "2026-06-22 15:30:00 daily_loss_limit_hit strategy_id=5")
    M._record_risk_gate_cutoff(patterns, 5, "2026-06-22 14:30:00 daily_loss_limit_hit strategy_id=5")
    assert patterns["risk_gate_cutoff_ts_by_strategy"][5] == _dt("14:30")


def test_record_cutoff_ignores_line_without_timestamp():
    patterns = {"risk_gate_cutoff_ts_by_strategy": {}}
    M._record_risk_gate_cutoff(patterns, 5, "daily_loss_limit_hit strategy_id=5 (no leading ts)")
    assert 5 not in patterns["risk_gate_cutoff_ts_by_strategy"]


def test_suppression_cannot_turn_missed_pre_gate_and_phantom_post_gate_into_match():
    log = {
        "daily_loss_limit_strategy_ids": {5},
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("15:00")},
        "risk_gate_softblock_span_by_strategy": {},
    }
    entries, note = M.apply_risk_gate_to_bt_entries([_e("14:30"), _e("15:30")], 5, log)

    cat, explanation = M.classify_divergence((5, "mr", "ES.v.0"), entries, [_live("15:30")], [], 1, log)

    assert note is not None
    assert cat != "A_MATCH", explanation
