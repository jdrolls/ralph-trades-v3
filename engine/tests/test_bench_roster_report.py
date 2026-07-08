"""
Pure tests for scripts/bench_roster_report.py.

The report script's DB loaders are intentionally thin; these tests exercise the
classification and gap logic with dict fixtures only.
"""

import json
import os
import importlib.util


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "bench_roster_report.py")
_spec = importlib.util.spec_from_file_location("bench_roster_report_under_test", _MOD_PATH)
br = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(br)


KEY = "MNQ|micro|stop_breakout|tight|intraday_fast|RTH"
OTHER_KEY = "ES|standard|limit_revert|mid|intraday_slow|ASIA"


def _bench_row(**overrides):
    row = {
        "live_strategy_id": 101,
        "winner_id": "1",
        "bench_row_id": 201,
        "planning_key": KEY,
        "verification_pin": False,
        "has_open_position": False,
        "role": "bench",
        "is_enabled": True,
    }
    row.update(overrides)
    return row


def _historical_row(**overrides):
    row = {
        "live_strategy_id": 101,
        "winner_id": "1",
        "role": "bench",
        "is_enabled": True,
        "planning_key": KEY,
        "candidate_sufficient": True,
        "stale_status": False,
        "retry_recommended": False,
        "current_stored_status": "verifying",
        "recomputed_status": "execution_verified",
        "matched": 20,
        "t0": 0,
        "regimes": 2,
        "unmatched_live": 0,
    }
    row.update(overrides)
    return row


def test_classification_precedence_pin_over_investigate_and_retire_candidate():
    row = _bench_row(verification_pin=True)
    hist = _historical_row(stale_status=True, retry_recommended=True)
    classification, reason = br.classify_bench_row(row, hist, {KEY: ["1", "2"]}, 1)
    assert classification == "pin"
    assert reason == "pinned verification cohort seat — protected from rotation"


def test_investigate_fires_on_stale_status_only():
    hist = _historical_row(
        stale_status=True,
        retry_recommended=False,
        current_stored_status="execution_verified",
        recomputed_status="verifying",
    )
    classification, reason = br.classify_bench_row(_bench_row(), hist, {KEY: ["1"]}, 1)
    assert classification == "investigate"
    assert reason == "stale stored status (execution_verified) vs recomputed verifying"


def test_investigate_fires_on_retry_recommended_only():
    hist = _historical_row(
        stale_status=False,
        retry_recommended=True,
        current_stored_status="exec_failed",
        recomputed_status="execution_verified",
    )
    classification, reason = br.classify_bench_row(_bench_row(), hist, {KEY: ["1"]}, 1)
    assert classification == "investigate"
    assert reason == "retry recommended for stored status (exec_failed) vs recomputed execution_verified"


def test_investigate_fires_on_recomputed_failure_status_only():
    hist = _historical_row(
        stale_status=False,
        retry_recommended=False,
        recomputed_status="quarantined",
    )
    classification, reason = br.classify_bench_row(_bench_row(), hist, {KEY: ["1"]}, 1)
    assert classification == "investigate"
    assert reason == "recomputed status quarantined requires review"


def test_investigate_fires_on_unmatched_live_rate_only():
    hist = _historical_row(
        stale_status=False,
        retry_recommended=False,
        recomputed_status="execution_verified",
        matched=8,
        unmatched_live=13,
    )
    classification, reason = br.classify_bench_row(_bench_row(), hist, {KEY: ["1"]}, 1)
    assert classification == "investigate"
    assert reason == (
        "unmatched_live rate 62% (matched=8, unmatched_live=13) "
        "— contradictory evidence, needs review"
    )


def test_retire_candidate_requires_sufficient_sibling_and_drops_to_keep_without_it():
    row = _bench_row(winner_id="1")
    hist = _historical_row(winner_id="1")
    classification, reason = br.classify_bench_row(row, hist, {KEY: ["1", "2"]}, 1)
    assert classification == "retire_candidate"
    assert "already has 1 other execution-verified seat(s)" in reason

    classification, reason = br.classify_bench_row(row, hist, {KEY: ["1"]}, 1)
    assert classification == "keep"
    assert reason == (
        f"sole/primary evidence for category '{KEY}' — keep until >= 2 distinct seats are execution-verified"
    )


def test_open_position_override_keeps_otherwise_retire_eligible_row():
    row = _bench_row(winner_id="1", has_open_position=True)
    hist = _historical_row(winner_id="1")
    classification, reason = br.classify_bench_row(row, hist, {KEY: ["1", "2"]}, 1)
    assert classification == "keep"
    assert reason == "has an open position — cannot be rotated regardless of category coverage"


def test_keep_no_historical_evidence_yet():
    classification, reason = br.classify_bench_row(_bench_row(), None, {}, 1)
    assert classification == "keep"
    assert reason == f"no historical fill evidence yet — awaiting first fills for category '{KEY}'"


def test_keep_category_below_sufficiency_threshold():
    hist = _historical_row(candidate_sufficient=False, matched=7, t0=0, regimes=1)
    classification, reason = br.classify_bench_row(_bench_row(), hist, {}, 1)
    assert classification == "keep"
    assert reason == f"category '{KEY}' still below sufficiency threshold (matched=7, t0=0, regimes=1)"


def test_classify_inventory_rows_matches_historical_by_live_strategy_before_winner_fallback():
    inventory = [_bench_row(live_strategy_id=101, winner_id="1")]
    historical = [
        _historical_row(live_strategy_id=999, winner_id="1", candidate_sufficient=False, matched=1, regimes=0),
        _historical_row(live_strategy_id=101, winner_id="1", candidate_sufficient=True),
        _historical_row(live_strategy_id=202, winner_id="2", candidate_sufficient=True),
    ]
    records = br.classify_inventory_rows(inventory, historical, 1)
    assert records[0]["classification"] == "retire_candidate"
    assert records[0]["matched"] == 20


def test_compute_evidence_gaps_includes_insufficient_category_and_excludes_sufficient_category():
    historical = [
        _historical_row(planning_key=KEY, winner_id="1", candidate_sufficient=False),
        _historical_row(planning_key=OTHER_KEY, winner_id="3", candidate_sufficient=True),
    ]
    discovery = [
        {"winner_id": "10", "planning_key": KEY},
        {"winner_id": "11", "planning_key": KEY},
        {"winner_id": "12", "planning_key": KEY},
        {"winner_id": "3", "planning_key": OTHER_KEY},
    ]
    gaps = br.compute_evidence_gaps(historical, discovery, 1, 10, active_winner_ids={"10"})
    assert [gap["planning_key"] for gap in gaps] == [KEY]
    assert gaps[0]["discovery_volume"] == 3
    assert gaps[0]["current_sufficient_count"] == 0
    assert gaps[0]["candidate_winner_ids"] == ["11", "12"]
    assert "refresh_bench.ts rotate" in gaps[0]["recommended_action"]


def test_read_historical_report_filters_seat_records_without_subprocess(tmp_path, monkeypatch):
    def _forbidden_subprocess(*_args, **_kwargs):
        raise AssertionError("subprocess must not be invoked when a historical report is supplied")

    monkeypatch.setattr(br.subprocess, "run", _forbidden_subprocess)
    report = tmp_path / "historical.jsonl"
    rows = [
        {"record_type": "seat", "winner_id": "1", "matched": 20},
        {"record_type": "summary", "total": 1},
        {"record_type": "seat", "winner_id": "2", "matched": 0},
        {"record_type": "evidence_gap", "key": "ignored"},
    ]
    report.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    parsed = br.read_historical_report(str(report))
    assert parsed == [rows[0], rows[2]]


def test_normalize_inventory_row_planning_key_uses_timeframe_and_session_context():
    context = {
        "1": {"best_session": "RTH"},
        "2": {"best_session": "ASIA"},
    }
    base = br.normalize_inventory_row({
        "live_strategy_id": 1,
        "winner_id": "1",
        "contract_size": 0.5,
        "instrument_id": "MNQ.v.0",
        "strategy_type_id": "orb",
        "base_timeframe": "5m",
        "parameters": {"sl_ticks": 16, "slippage_tier": "standard"},
    }, context)
    slow = br.normalize_inventory_row({
        "live_strategy_id": 2,
        "winner_id": "1",
        "contract_size": 0.5,
        "instrument_id": "MNQ.v.0",
        "strategy_type_id": "orb",
        "base_timeframe": "30m",
        "parameters": {"sl_ticks": 16, "slippage_tier": "standard"},
    }, context)
    asia = br.normalize_inventory_row({
        "live_strategy_id": 3,
        "winner_id": "2",
        "contract_size": 0.5,
        "instrument_id": "MNQ.v.0",
        "strategy_type_id": "orb",
        "base_timeframe": "5m",
        "parameters": {"sl_ticks": 16, "slippage_tier": "standard"},
    }, context)
    assert base["planning_key"] != slow["planning_key"]
    assert base["planning_key"] != asia["planning_key"]
