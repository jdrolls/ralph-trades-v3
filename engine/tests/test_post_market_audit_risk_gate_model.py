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
def test_persisted_prior_day_breach_filters_next_day_entries():
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 21, 13, 47, 27))])
    log = {
        "emergency_disabled_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
    }

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 278, log)

    assert added == 1
    assert log["emergency_disabled_strategy_ids"] == {278}
    assert out == []
    assert "emergency_disable" in note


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
    assert db.params["audit_end"].date() == date(2026, 6, 23)


def test_persisted_evidence_preserves_earlier_live_log_cutoff():
    db = _RiskEvidenceDb([(278, datetime(2026, 6, 22, 15, 0))])
    earlier = datetime(2026, 6, 22, 14, 30)
    log = {
        "emergency_disabled_strategy_ids": {278},
        "risk_gate_cutoff_ts_by_strategy": {278: earlier},
    }

    added = M.hydrate_persisted_max_drawdown_evidence(db, date(2026, 6, 22), log)

    assert added == 0
    assert log["risk_gate_cutoff_ts_by_strategy"][278] == earlier


def test_latch_run_start_survives_duplicate_restart_breaker_event():
    # #1230: duplicate 07-23 breaker emission after an executor restart must not
    # advance the cutoff beyond an earlier same-session BT entry.
    db = _RiskEvidenceDb([(278, datetime(2026, 7, 21, 13, 47, 27))])
    log = {
        "emergency_disabled_strategy_ids": {278},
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
    assert log["risk_gate_cutoff_ts_by_strategy"][278] == datetime(2026, 7, 21, 13, 47, 27)
    assert out == []
    assert "emergency_disable" in note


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


# ── emergency_disable ────────────────────────────────────────────────────────
def test_emergency_disable_with_timestamp_suppresses_after():
    log = {
        "emergency_disabled_strategy_ids": {5},
        "daily_loss_limit_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {5: _dt("14:30")},
        "risk_gate_softblock_span_by_strategy": {},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "14:30:00"]
    assert "emergency_disable" in note


def test_emergency_disable_without_timestamp_drops_all_session_wide():
    log = {
        "emergency_disabled_strategy_ids": {5},
        "risk_gate_cutoff_ts_by_strategy": {},  # disabled, no parseable ts
        "risk_gate_softblock_span_by_strategy": {},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert out == [] and "session-wide" in note


# ── soft-block span (#581) ───────────────────────────────────────────────────
def test_softblock_span_suppresses_from_first_marker():
    log = {
        "emergency_disabled_strategy_ids": set(),
        "daily_loss_limit_strategy_ids": set(),
        "risk_gate_cutoff_ts_by_strategy": {},
        "risk_gate_softblock_span_by_strategy": {5: [_dt("15:00"), _dt("16:00")]},
    }
    out, note = M.apply_risk_gate_to_bt_entries(ENTRIES, 5, log)
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "14:30:00", "15:00:00"]
    assert "soft-block" in note


def test_softblock_is_bounded_post_span_entry_is_kept_not_masked():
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
    # window (14:30, 15:00]: only 15:00 suppressed. 14:00/14:30 before; 15:30/16:00 AFTER span end -> kept.
    assert [str(e["time"].time()) for e in out] == ["14:00:00", "14:30:00", "15:30:00", "16:00:00"]
    assert "in 14:30:00-15:00:00Z" in note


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
