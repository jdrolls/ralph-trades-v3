"""Regression tests for the issue #312 signal-emission parity dimension.

Coverage targets (#315 HIGH 5-7, pr-test-analyzer):
  1. compute_signal_parity arithmetic across all three buckets
     (matched, emitted_but_not_executed, expected_but_not_emitted).
  2. HARD-alert gate fires iff expected_but_not_emitted > 0 AND
     data_freshness == 'fresh' AND not bench.
  3. parse_executor_logs recognises EACH of the 12 real suppression
     markers AND the list-format startup_no_daily_loss_limit line.
  4. Telegram dispatch through the shared notify() seam — exercises
     placeholder-cred refusal plus accepted, rejected, and raised delivery paths.

Tests load the script module via importlib (same pattern as
test_post_market_audit_classifier.py) since scripts/ is not a package.
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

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


# ────────────────────────────────────────────────────────────────────────
# Fixture helpers
# ────────────────────────────────────────────────────────────────────────


def _strategy_tuple(sid: int, instrument: str = "ES.v.0"):
    """Match the load_live_data shape: (id, type, instrument, params_json,
    account, ...). compute_signal_parity reads index [0] (sid) and the
    `_is_data_fresh_for_strategy` helper reads [2] (instrument)."""
    return (sid, "orb", instrument, "{}", "SimCT-Test")


def _pos_map_with(sid: int, n: int) -> dict:
    return {sid: [{"action": "Buy"}] * n}


@pytest.mark.parametrize("window_key", [
    "operator_disable_windows_by_strategy",
    "lifecycle_stop_windows_by_strategy",
    "graduation_disable_windows_by_strategy",
])
def test_stop_filtered_counterfactual_feeds_parity_and_keeps_released_gap(window_key):
    """Exercise the audit caller's stop replay -> parity -> rendered finding seam."""
    mod = load_post_market_audit_module()
    sid = 2022
    start, end = datetime(2026, 6, 22, 14), datetime(2026, 6, 22, 15)
    covered = [{"time": start + timedelta(minutes=m), "action": "Buy"}
               for m in (10, 20, 30)]
    released = {"time": end + timedelta(minutes=30), "action": "Buy"}
    log = {window_key: {sid: [(start, end)]}}

    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        for entries, expected_gap in ((covered, 0), (covered + [released], 1)):
            filtered, _ = mod.apply_risk_gate_to_bt_entries(entries, sid, log)
            records = mod.compute_signal_parity(
                [_strategy_tuple(sid)], {}, log, set(), date(2026, 6, 22), True,
                bt_entry_counts={sid: len(filtered)}, bt_entry_map={sid: filtered},
            )
            _, findings = mod.render_signal_parity(records)
            assert records[0]["expected_but_not_emitted"] == expected_gap
            hard = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
            assert len(hard) == expected_gap


@pytest.mark.parametrize("window_key", [
    "operator_disable_windows_by_strategy",
    "lifecycle_stop_windows_by_strategy",
    "graduation_disable_windows_by_strategy",
])
@pytest.mark.parametrize("release_minute, covered", [(50, False), (60, False), (61, True)])
def test_stop_replay_and_parity_use_configured_bar_close(window_key, release_minute, covered):
    mod = load_post_market_audit_module()
    sid = 2022
    strategy = (sid, "orb", "ES.v.0", json.dumps({"base_timeframe": "15m"}), "SimCT-Test")
    start = datetime(2026, 6, 22, 14)
    end = start + timedelta(minutes=release_minute)
    labels = (45,) if covered else (45, 60, 75)
    entries = [{"time": start + timedelta(minutes=minute), "action": "Buy"} for minute in labels]
    log = {window_key: {sid: [(start, end)]}}
    filtered, _ = mod.apply_risk_gate_to_bt_entries(entries, sid, log, base_timeframe="15m")
    assert filtered == ([] if covered else entries)
    assessment, _ = mod._permissible_stop_assessment(strategy, entries, [], log, 1)
    assert assessment == ("D_RISK_GATE" if covered else None)
    category, _ = mod.classify_divergence(strategy, filtered, [], [], 1, log)
    assert category == ("A_MATCH" if covered else "I_SUPPRESSION_DIVERGENCE")
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            [strategy], {}, log, set(), date(2026, 6, 22), True,
            bt_entry_counts={sid: len(filtered)}, bt_entry_map={sid: filtered},
        )
    _, findings = mod.render_signal_parity(records)
    hard = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
    assert len(hard) == (0 if covered else 1)
    if not covered:
        assert hard[0]["count"] == 3


def test_stop_replay_keeps_actual_fill_at_actionable_close():
    mod = load_post_market_audit_module()
    entries = [{"time": datetime(2026, 6, 22, 14, 45), "action": "Buy"}]
    log = {"operator_disable_windows_by_strategy": {2022: [(None, None)]}}
    live = [{"opened_at": datetime(2026, 6, 22, 15), "action": "Buy"}]
    assert mod.apply_risk_gate_to_bt_entries(entries, 2022, log, live, base_timeframe="15m")[0] == entries


@pytest.mark.parametrize("window_key", [
    "operator_disable_windows_by_strategy",
    "lifecycle_stop_windows_by_strategy",
    "graduation_disable_windows_by_strategy",
])
def test_single_signal_after_stop_release_reaches_hard_parity(window_key):
    mod = load_post_market_audit_module()
    sid = 2022
    strategy = (sid, "orb", "ES.v.0", {"base_timeframe": "15m"})
    entries = [{"time": datetime(2026, 6, 22, 14, 45), "action": "Buy"}]
    log = {window_key: {sid: [(datetime(2026, 6, 22, 14), datetime(2026, 6, 22, 14, 50))]}}
    filtered, _ = mod.apply_risk_gate_to_bt_entries(entries, sid, log, base_timeframe="15m")
    assert filtered == entries
    assert mod._permissible_stop_assessment(strategy, entries, [], log, 1)[0] is None
    # The legacy small-count variance label may remain, but this signal cannot
    # become a quiet match or a stop attribution and must reach the HARD lane.
    assert mod.classify_divergence(strategy, filtered, [], [], 1, log)[0] not in {"A_MATCH", "D_RISK_GATE"}
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            [strategy], {}, log, set(), date(2026, 6, 22), True,
            bt_entry_counts={sid: 1}, bt_entry_map={sid: filtered},
        )
    hard = [f for f in mod.render_signal_parity(records)[1] if f.get("subkind") == "expected_but_not_emitted"]
    assert len(hard) == 1 and hard[0]["count"] == 1


def test_signal_closing_at_operator_stop_start_is_covered():
    mod = load_post_market_audit_module()
    strategy = (2022, "orb", "ES.v.0", {"base_timeframe": "15m"})
    entries = [{"time": datetime(2026, 6, 22, 14, 45), "action": "Buy"}]
    log = {"operator_disable_windows_by_strategy": {2022: [(datetime(2026, 6, 22, 15), None)]}}
    assert mod.apply_risk_gate_to_bt_entries(entries, 2022, log, base_timeframe="15m")[0] == []
    assert mod._permissible_stop_assessment(strategy, entries, [], log, 1)[0] == "D_RISK_GATE"


@pytest.mark.parametrize("params", ["{malformed", {"base_timeframe": "unknown"}])
def test_stop_replay_cannot_infer_unknown_configured_timeframe(params):
    mod = load_post_market_audit_module()
    entries = [{"time": datetime(2026, 6, 22, 14, 45), "action": "Buy"}]
    log = {"operator_disable_windows_by_strategy": {2022: [(None, None)]}}
    assert mod.apply_risk_gate_to_bt_entries(entries, 2022, log, base_timeframe="unknown")[0] == entries
    assert mod._permissible_stop_assessment((2022, "orb", "ES.v.0", params), entries, [], log, 1)[0] is None


@pytest.mark.parametrize("timed", [True, False])
def test_unrealized_dll_flatten_receipts_cannot_demote_earlier_submission_gaps(monkeypatch, timed):
    mod = load_post_market_audit_module()
    sid = 2022
    lines = "\n".join(
        (f"2026-06-22 16:{minute:02d}:00 WARNING src.live.executor " if timed else "")
        + f"daily_loss_limit_unrealized_hit: strategy_id={sid} — flattening"
        for minute in (0, 5, 10)
    )
    result = mock.Mock(returncode=0, stdout=lines, stderr="")
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(mod, "_line_within_mt_day", lambda *_args: True)
    log = mod.parse_executor_logs("2026-06-22", target_date=date(2026, 6, 22))
    entries = [{"time": datetime(2026, 6, 22, hour, minute), "action": "Buy"}
               for hour, minute in ((14, 0), (14, 30), (15, 0))]
    filtered, _ = mod.apply_risk_gate_to_bt_entries(entries, sid, log)
    assert filtered == entries
    assert mod.classify_divergence((_strategy_tuple(sid)), filtered, [], [], 1, log)[0] == "I_SUPPRESSION_DIVERGENCE"
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            [_strategy_tuple(sid)], {}, log, set(), date(2026, 6, 22), True,
            bt_entry_counts={sid: len(filtered)}, bt_entry_map={sid: filtered},
        )
    assert records[0]["suppression_gates_fired"] == {"daily_loss_limit": 3}
    assert records[0]["expected_gap_explainable"] is False
    _, findings = mod.render_signal_parity(records)
    hard = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
    assert len(hard) == 1 and hard[0]["count"] == 3
    assert not any(f.get("kind") == "I_DEMOTED_RISK_GATE" for f in findings)


def test_timed_configured_dll_stop_is_replayed_before_parity(monkeypatch):
    mod = load_post_market_audit_module()
    sid = 2022
    result = mock.Mock(returncode=0, stdout=(
        "2026-06-22 14:00:00 WARNING src.live.risk daily_loss_limit_hit strategy_id=2022"
    ), stderr="")
    monkeypatch.setattr("subprocess.run", lambda *_args, **_kwargs: result)
    log = mod.parse_executor_logs("2026-06-22", target_date=date(2026, 6, 22))
    entries = [{"time": datetime(2026, 6, 22, 15, minute), "action": "Buy"}
               for minute in (0, 10, 20)]
    filtered, _ = mod.apply_risk_gate_to_bt_entries(entries, sid, log)
    assert filtered == []
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            [_strategy_tuple(sid)], {}, log, set(), date(2026, 6, 22), True,
            bt_entry_counts={sid: len(filtered)}, bt_entry_map={sid: filtered},
        )
    assert records[0]["expected_but_not_emitted"] == 0
    assert not mod.render_signal_parity(records)[1]


@pytest.mark.parametrize("bucket", ["expected_but_not_emitted", "emitted_but_not_executed"])
def test_legacy_dll_explainable_boolean_cannot_hide_unmatched_submissions(bucket):
    mod = load_post_market_audit_module()
    rec = _expected_gap_record(2022, {"daily_loss_limit": 3}, "daily_loss_limit")
    rec.update({"expected_gap_explainable": True, "emitted_gap_explainable": True,
                "explainable": True, "expected_but_not_emitted": 0,
                "emitted_but_not_executed": 0})
    rec[bucket] = 3
    _, findings = mod.render_signal_parity([rec])
    hard = [f for f in findings if f.get("subkind") == bucket]
    assert len(hard) == 1 and hard[0]["count"] == 3
    assert not any(f.get("kind") == "I_DEMOTED_RISK_GATE" for f in findings)


def _redirect_signal_parity_jsonl(tmp_path, monkeypatch) -> Path:
    jsonl_dir = tmp_path / "live" / "ralph-trades-v3" / "logs"
    jsonl_dir.mkdir(parents=True)
    real_expanduser = os.path.expanduser

    def _patched_expanduser(p):
        if "live/ralph" in p:
            return str(jsonl_dir)
        return real_expanduser(p)

    monkeypatch.setattr("os.path.expanduser", _patched_expanduser)
    return jsonl_dir / "signal_parity.jsonl"


# ────────────────────────────────────────────────────────────────────────
# HIGH 5: compute_signal_parity buckets + arithmetic
# ────────────────────────────────────────────────────────────────────────


def test_compute_signal_parity_buckets_all_three():
    """Single strategy: 5 emitted, 3 executed, 7 backtest signals →
        matched = 3
        emitted_but_not_executed = 5 - 3 = 2
        expected_but_not_emitted = 7 - 5 = 2

    Exercises ALL three buckets in one record. Critical for #312 because
    the V4.1.24 silent-suppression case showed up specifically when
    expected_but_not_emitted > 0 but emitted_but_not_executed == 0
    (i.e. the suppression happens BEFORE emission).
    """
    mod = load_post_market_audit_module()

    strats = [_strategy_tuple(101)]
    pos_map = _pos_map_with(101, 3)
    log_info = {
        "signal_emit_by_strategy": {101: 5},
        "suppression_gates_by_strategy": {},
    }

    # Mock the freshness probe so test is hermetic (no parquet fs access).
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=strats,
            pos_map=pos_map,
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 5, 19),
            run_backtests=True,
            bt_entry_counts={101: 7},
        )

    assert len(records) == 1
    r = records[0]
    assert r["matched"] == 3
    assert r["emitted_but_not_executed"] == 2
    assert r["expected_but_not_emitted"] == 2
    assert r["signals_emitted_today"] == 5
    assert r["signals_executed_today"] == 3
    assert r["backtest_signals_today"] == 7


def test_compute_signal_parity_bucket_clamped_at_zero():
    """When live executor restart carried a stale signal across the
    watermark, executed CAN exceed emitted. max(...,0) clamp must hold.
    Otherwise emitted_but_not_executed reports as a negative number and
    confuses the printed table.
    """
    mod = load_post_market_audit_module()

    strats = [_strategy_tuple(102)]
    pos_map = _pos_map_with(102, 5)  # 5 executed
    log_info = {
        "signal_emit_by_strategy": {102: 2},  # 2 emitted (rare but real)
        "suppression_gates_by_strategy": {},
    }

    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=strats,
            pos_map=pos_map,
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 5, 19),
            run_backtests=False,
            bt_entry_counts=None,
        )

    r = records[0]
    assert r["emitted_but_not_executed"] == 0  # clamped, not negative
    assert r["expected_but_not_emitted"] == 0  # bt is None → 0


# ────────────────────────────────────────────────────────────────────────
# HIGH 6: HARD-alert gating via explainable-derivation
# ────────────────────────────────────────────────────────────────────────


def test_render_signal_parity_hard_finding_on_fresh_unemitted():
    """HARD alert path: expected_but_not_emitted >= 1, data_fresh=True,
    non-bench. Should produce ONE I_SUPPRESSION_DIVERGENCE finding with
    subkind=expected_but_not_emitted.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 200,
            "is_bench": False,
            "signals_emitted_today": 2,
            "signals_executed_today": 2,
            "backtest_signals_today": 5,
            "matched": 2,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 3,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    assert len(findings) == 1
    assert findings[0]["subkind"] == "expected_but_not_emitted"
    assert findings[0]["count"] == 3
    assert findings[0]["strategy_id"] == 200


def test_render_signal_parity_no_hard_when_data_stale():
    """When data_fresh is False (the legacy bool — tri-state 'stale' or
    'unknown' both collapse to False here), expected_but_not_emitted
    must NOT generate a Category I finding. Category G covers the data
    layer; a separate HARD alert would be a false-positive.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 201,
            "is_bench": False,
            "signals_emitted_today": 0,
            "signals_executed_today": 0,
            "backtest_signals_today": 5,
            "matched": 0,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 5,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": False,
            "data_freshness": "stale",
            "data_fresh_reason": "BT_DATA_STALE:ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    # No expected_but_not_emitted finding — gate held.
    assert not any(
        f["subkind"] == "expected_but_not_emitted" for f in findings
    )


def test_1988_degraded_exact_source_overrides_fresh_fallback_and_closes_hard_gate():
    """A fresh fallback parquet is not proof of executor-input fidelity.

    Production #1988 had fresh daily/cache bars but an exact live source that
    failed ``capture_before_bar_completed``. The degraded source must make
    parity authority unknown, keep the residual visible, and prevent a false
    Category-I HARD finding.
    """
    mod = load_post_market_audit_module()
    sid = 1264
    reason = (
        "exact live-bar source unattested while daily/cache was selected: "
        "capture_before_bar_completed"
    )

    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map=_pos_map_with(sid, 1),
            log_info={
                "signal_emit_by_strategy": {sid: 1},
                "suppression_gates_by_strategy": {},
            },
            bench_strategy_ids=set(),
            target_date=date(2026, 9, 21),
            run_backtests=True,
            bt_entry_counts={sid: 6},
            source_degradation_by_strategy={sid: reason},
        )

    assert records[0]["expected_but_not_emitted"] == 5
    assert records[0]["data_fresh"] is False
    assert records[0]["data_freshness"] == "unknown"
    assert reason in records[0]["data_fresh_reason"]

    lines, findings = mod.render_signal_parity(records)
    assert findings == []
    assert any("source freshness/authority unavailable" in line for line in lines)
    assert any("1264" in line for line in lines)


def test_render_signal_parity_bench_excluded():
    """Bench cohort (forward-test paper trades) must NEVER produce
    Category I findings, even when expected_but_not_emitted > 0.
    Per Forward-Test Pipeline F6 / Audit.md Step 2.5.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 999,
            "is_bench": True,
            "signals_emitted_today": 1,
            "signals_executed_today": 0,
            "backtest_signals_today": 4,
            "matched": 0,
            "emitted_but_not_executed": 1,
            "expected_but_not_emitted": 3,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    assert findings == [], "Bench strategy must not produce Category I findings"


# ────────────────────────────────────────────────────────────────────────
# Issue #384: execution cross-check suppresses the emission-counter artifact
# ────────────────────────────────────────────────────────────────────────


def test_render_signal_parity_suppresses_when_executed_near_backtest():
    """Issue #384 — false-positive Category I HARD alert.

    Real production signature: the `signals_emitted_today` counter reads 0
    (broken telemetry) but the strategy EXECUTED near its backtest count.
    This is sid 189 from the 2026-05-27 recurrence: emit=0, exec=7, BT=8.
    The fill is ground truth — the strategy demonstrably emitted and acted on
    its signals. The audit must NOT raise a Category I HARD alert; the only
    thing reading zero is the counter, not the trading path.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 189,
            "is_bench": False,
            "signals_emitted_today": 0,      # broken counter
            "signals_executed_today": 7,     # actual broker fills (ground truth)
            "backtest_signals_today": 8,     # within timing-drift band of 7
            "matched": 7,
            "emitted_but_not_executed": 0,   # max(0 - 7, 0) clamps to 0
            "expected_but_not_emitted": 8,   # max(8 - 0, 0) — the broken read
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    lines, findings = mod.render_signal_parity(records)
    assert not any(
        f["subkind"] == "expected_but_not_emitted" for f in findings
    ), "executed-near-backtest strategy must NOT raise Category I (counter artifact)"
    # And the suppression must be observable in the operator-facing output.
    assert any("#384 suppressed Category I" in ln for ln in lines)


def test_render_signal_parity_still_alerts_when_not_executed():
    """Issue #384 anti-criterion — the cross-check must NOT mask a REAL
    non-emission. BT signals exist, emitter read 0, AND the strategy executed
    nothing. This is the genuine V4.1.24 silent-suppression signature the
    HARD alert was built for, so the finding MUST still fire.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 190,
            "is_bench": False,
            "signals_emitted_today": 0,
            "signals_executed_today": 0,     # nothing reached the broker
            "backtest_signals_today": 4,
            "matched": 0,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 4,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    expected = [
        f for f in findings if f["subkind"] == "expected_but_not_emitted"
    ]
    assert len(expected) == 1, "real non-emission (0 fills) must still raise Category I"
    assert expected[0]["strategy_id"] == 190
    assert expected[0]["count"] == 4


def test_render_signal_parity_still_alerts_when_execution_far_below_backtest():
    """Partial-execution boundary: BT=8 but only 1 fill reached the broker
    (sid 227 from the tracker had exec=1 vs BT=3 — within band — but a wider
    miss must still page). abs(8 - 1) = 7 > tolerance, so the strategy did
    NOT execute its signals and the alert MUST fire.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 191,
            "is_bench": False,
            "signals_emitted_today": 0,
            "signals_executed_today": 1,     # far below backtest
            "backtest_signals_today": 8,
            "matched": 1,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 8,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    assert any(
        f["subkind"] == "expected_but_not_emitted" and f["strategy_id"] == 191
        for f in findings
    ), "execution far below backtest must still raise Category I"


# ────────────────────────────────────────────────────────────────────────
# HIGH 5: parse_executor_logs marker recognition
# ────────────────────────────────────────────────────────────────────────


_MARKER_FIXTURE = """\
2026-05-19 14:30:01,123 INFO src.live.executor signal_emit: strategy_id=10 instrument=ES.v.0 action=Buy
2026-05-19 14:31:02,456 INFO src.live.executor sl_bar_overlap_observed: strategy_id=10 instrument=ES.v.0 action=Buy bar=2026-05-19T14:31:00Z
2026-05-19 14:35:00,000 INFO src.live.executor bulenox_news_lockout_suppressed strategy_id=11 follower=BX-M103090052061 window=14:30-14:45
2026-05-19 14:40:00,000 INFO src.live.executor zero_quantity: strategy_id=12 contract_size=0.0 — skipping
2026-05-19 14:45:00,000 INFO src.live.executor failure_pause_activated: strategy_id=13 instrument=ES.v.0 failures=3 paused_until=2026-05-19T15:00:00Z
2026-05-19 14:50:00,000 INFO src.live.executor daily_loss_limit_unrealized_hit: strategy_id=14 unrealized=-500
2026-05-19 14:50:01,000 INFO src.live.risk 🚨 firm_floor_config_missing: strategy_id=19 firm=tradeify account_size=50000 hwm=52000.0 — real NULL-DLL seat missing firm-floor config; BLOCKING (fail-closed).
2026-05-19 14:50:02,000 INFO src.live.risk 🚨 firm_floor_no_snapshot: strategy_id=20 firm=tradeify — no fresh nt_account_snapshots broker truth for a real NULL-DLL seat; BLOCKING new entries (fail-closed).
2026-05-19 14:50:03,000 INFO src.live.risk 🚨 firm_floor_stale_snapshot: strategy_id=21 firm=tradeify snapshot_stale=True — stale/unknown-freshness broker snapshot for a real NULL-DLL seat; BLOCKING (fail-closed).
2026-05-19 14:50:04,000 INFO src.live.risk 🚨 firm_floor_config_error: strategy_id=22 firm=tradeify account_size=50000 — firm-config lookup failed; BLOCKING (fail-closed): boom
2026-05-19 14:50:05,000 INFO src.live.risk 🚨 firm_floor_snapshot_breaker: strategy_id=23 firm=tradeify snapshot_balance=50500.00 floor=50000.00 distance=500.00 buffer=2.00x worst_case=500.00 required=1000.00 — real NULL-DLL seat at/near firm trailing floor on FRESH broker truth; BLOCKING new entries.
2026-05-19 13:00:00,000 INFO src.live.executor startup_no_daily_loss_limit: strategy_ids=[15, 16, 17] — daily_loss_limit is NULL or ≤0, no DLL check will run
2026-05-19 14:55:00,000 DEBUG src.live.executor entry_price_estimate_failed: strategy_id=18 err=NoQuoteAvailable
"""


def _patch_journalctl_fixture(monkeypatch, mod, fixture: str):
    def _fake_run(*_a, **_kw):
        class _R:
            returncode = 0
            stdout = fixture
            stderr = ""
        return _R()

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(mod, "_line_within_mt_day", lambda *a, **kw: True)


def test_parse_executor_logs_all_twelve_real_markers(monkeypatch):
    """Fixture exercises every gate the audit knows about. After parse
    each marker should land in suppression_gates_by_strategy under the
    correct gate key. Regression guard against a phantom (e.g.
    entry_skipped) sneaking back in.
    """
    mod = load_post_market_audit_module()
    _patch_journalctl_fixture(monkeypatch, mod, _MARKER_FIXTURE)

    patterns = mod.parse_executor_logs("2026-05-19", target_date=date(2026, 5, 19))
    gates = patterns["suppression_gates_by_strategy"]

    assert patterns["signal_emit_by_strategy"][10] == 1
    assert gates[10]["sl_bar_overlap"] == 1
    assert gates[11]["news_lockout"] == 1
    assert gates[12]["zero_quantity"] == 1
    assert gates[13]["failure_pause"] == 1
    assert gates[14]["daily_loss_limit"] == 1
    assert gates[19]["firm_floor_config_missing"] == 1
    assert gates[20]["firm_floor_no_snapshot"] == 1
    assert gates[21]["firm_floor_stale_snapshot"] == 1
    assert gates[22]["firm_floor_config_error"] == 1
    assert gates[23]["firm_floor_snapshot_breaker"] == 1
    # startup_no_daily_loss_limit emits a strategy_ids=[a,b,c] list —
    # parser must distribute the count across all three IDs.
    assert gates[15]["startup_no_daily_loss_limit"] == 1
    assert gates[16]["startup_no_daily_loss_limit"] == 1
    assert gates[17]["startup_no_daily_loss_limit"] == 1
    assert gates[18]["entry_price_estimate_failed"] == 1


def test_parse_executor_logs_captures_firm_floor_stale_snapshot(monkeypatch):
    mod = load_post_market_audit_module()

    _patch_journalctl_fixture(
        monkeypatch,
        mod,
        "2026-07-08 15:21:00,000 INFO src.live.risk 🚨 firm_floor_stale_snapshot: "
        "strategy_id=364 firm=tradeify snapshot_stale=True — stale/unknown-freshness "
        "broker snapshot for a real NULL-DLL seat; BLOCKING (fail-closed).\n",
    )

    patterns = mod.parse_executor_logs("2026-07-08", target_date=date(2026, 7, 8))

    assert patterns["suppression_gates_by_strategy"][364]["firm_floor_stale_snapshot"] == 1


def test_parse_executor_logs_rejects_phantom_entry_skipped(monkeypatch):
    """A log line containing literal `entry_skipped` should NOT be
    routed to any gate bucket — the marker was removed in #315 BLOCKER 1.
    Regression test against the phantom re-appearing.
    """
    mod = load_post_market_audit_module()
    _patch_journalctl_fixture(
        monkeypatch,
        mod,
        "2026-05-19 14:30:01 INFO src.live.executor entry_skipped: strategy_id=99 reason=fake\n",
    )

    patterns = mod.parse_executor_logs("2026-05-19", target_date=date(2026, 5, 19))
    # 99 should NOT appear in any gate bucket — the line is unmatched.
    assert 99 not in patterns["suppression_gates_by_strategy"], (
        "entry_skipped marker is a phantom and should NEVER match"
    )


def test_2022_incident_1315_historical_firm_floor_blocks_stay_policy_failure(monkeypatch):
    """15 NG signals blocked by the retired breaker are forensic markers, not trades or a risk-gate demotion."""
    mod = load_post_market_audit_module()
    sid = 1315
    blocks = "".join(
        "2026-10-01 14:00:00,000 WARNING src.live.risk "
        "firm_floor_snapshot_breaker: strategy_id=1315 instrument=NG.v.0 BLOCKING\n"
        for _ in range(15)
    )
    diagnostics = "".join(
        "2026-10-01 14:00:01,000 INFO src.live.risk "
        f"firm_floor_distance_observed: strategy_id={sid} instrument=NG.v.0\n"
        for _ in range(12)
    )
    _patch_journalctl_fixture(monkeypatch, mod, blocks + diagnostics)

    patterns = mod.parse_executor_logs("2026-10-01", target_date=date(2026, 10, 1))
    gates = patterns["suppression_gates_by_strategy"][sid]
    assert gates == {"firm_floor_snapshot_breaker": 15}
    assert sum(gates.values()) == 15
    assert sum(gates.values()) != 27
    assert patterns["signal_emit_by_strategy"].get(sid, 0) == 0
    assert patterns["order_rejected_by_strategy"].get(sid, 0) == 0
    assert patterns["deprecated_policy_blocks_by_strategy"][sid] == {
        "firm_floor_snapshot_breaker": 15
    }

    category, detail = mod.classify_strategy_log_based(
        sid, "orb", "NG.v.0", [], [], patterns
    )
    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "historical discretionary policy-veto" in detail

    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(sid, "NG.v.0")], {}, patterns, set(),
            date(2026, 10, 1), True, {sid: 15},
        )[0]
    lines, findings = mod.render_signal_parity([record])
    assert record["expected_gap_explainable"] is False
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert any(
        f["kind"] == "I_SUPPRESSION_DIVERGENCE"
        and f["subkind"] == "expected_but_not_emitted"
        and f["count"] == 15
        for f in findings
    )
    assert not any("#949 demoted Category I" in line for line in lines)


def test_2022_parse_historical_max_drawdown_real_marker_but_not_observed_variant(monkeypatch):
    mod = load_post_market_audit_module()
    sid = 1317
    fixture = (
        "2026-10-01 14:00:00,000 WARNING src.live.risk "
        "max_drawdown_hit_disabling_real: strategy_id=1317 instrument=NG.v.0\n"
        "2026-10-01 14:01:00,000 INFO src.live.risk "
        "max_drawdown_hit_disabling_observed: strategy_id=1317 instrument=NG.v.0\n"
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)

    patterns = mod.parse_executor_logs("2026-10-01", target_date=date(2026, 10, 1))

    assert patterns["max_drawdown_hit"] == [fixture.splitlines()[0]]
    assert patterns["deprecated_policy_blocks_by_strategy"][sid] == {
        "max_drawdown_circuit_breaker": 1
    }


def test_2022_observational_risk_logs_are_not_historical_vetoes(monkeypatch):
    mod = load_post_market_audit_module()
    sid = 1316
    fixture = "".join(
        f"2026-10-01 14:00:0{index},000 INFO src.live.risk {marker}: "
        f"strategy_id={sid} instrument=NG.v.0\n"
        for index, marker in enumerate((
            "firm_floor_distance_observed",
            "real_balance_telemetry_missing",
            "intraday_apex_telemetry_diagnostic",
        ), start=1)
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)

    patterns = mod.parse_executor_logs("2026-10-01", target_date=date(2026, 10, 1))
    assert sid not in patterns["suppression_gates_by_strategy"]
    assert sid not in patterns["deprecated_policy_blocks_by_strategy"]


def test_2022_live_suspect_fill_with_historical_veto_stays_data_source():
    """A real stale-fill diagnosis must not be overwritten by old veto telemetry."""
    mod = load_post_market_audit_module()
    sid = 2022
    category, detail = mod.classify_strategy_log_based(
        sid,
        "orb",
        "NG.v.0",
        [{"pnl": 12.5, "duration_secs": 60, "entry_suspect": True}],
        [],
        {"deprecated_policy_blocks_by_strategy": {sid: {"firm_floor_snapshot_breaker": 1}}},
    )

    assert category == "B_DATA_SOURCE"
    assert "entry_suspect" in detail
    assert "[HISTORICAL POLICY VETO]" in detail
    assert "markers=1, not trades or submissions" in detail
    assert "no trades" not in detail


def test_2022_zero_live_historical_veto_is_suppression_divergence():
    """A retired veto cannot explain an otherwise unexplained no-fill day."""
    mod = load_post_market_audit_module()
    sid = 2023
    category, detail = mod.classify_strategy_log_based(
        sid,
        "orb",
        "NG.v.0",
        [],
        [],
        {"deprecated_policy_blocks_by_strategy": {sid: {"firm_floor_snapshot_breaker": 2}}},
    )

    assert category == "I_SUPPRESSION_DIVERGENCE"
    assert "markers=2, not trades or submissions" in detail


def test_2022_broker_rejection_evidence_remains_separate_from_historical_veto():
    """Historical markers add context but cannot replace broker-rejection evidence."""
    mod = load_post_market_audit_module()
    sid = 2024
    category, detail = mod._apply_historical_policy_veto_context(
        "G_EXECUTION_OUTCOME_DEGRADED",
        "[attempted_confirmed_no_fill] broker receipt retained",
        {"firm_floor_snapshot_breaker": 1},
        live_count=0,
        broker_rejection_count=1,
    )

    assert category == "G_EXECUTION_OUTCOME_DEGRADED"
    assert "broker receipt retained" in detail
    assert "Broker rejection evidence remains separate: 1 order(s)." in detail


@pytest.mark.parametrize(
    "marker",
    [
        "firm_floor_no_snapshot_observed",
        "firm_floor_config_error_observed",
        "firm_floor_telemetry_snapshot_missing",
        "firm_floor_telemetry_config_error",
    ],
)
def test_2022_observed_firm_floor_variants_do_not_parse_as_retired_vetoes(monkeypatch, marker):
    mod = load_post_market_audit_module()
    sid = 2025
    _patch_journalctl_fixture(
        monkeypatch,
        mod,
        f"2026-10-01 14:00:00,000 INFO src.live.risk {marker}: strategy_id={sid}\n",
    )

    patterns = mod.parse_executor_logs("2026-10-01", target_date=date(2026, 10, 1))
    assert sid not in patterns["suppression_gates_by_strategy"]
    assert sid not in patterns["deprecated_policy_blocks_by_strategy"]


# ────────────────────────────────────────────────────────────────────────
# HIGH 7: Telegram notification seam
# ────────────────────────────────────────────────────────────────────────


def _capture_notify(calls, outcome=True):
    """Return a notify() fake that records the audit's actual dispatch boundary."""
    def _fake_notify(alert_type, subject_id, severity, text_body, **kwargs):
        calls.append((alert_type, subject_id, severity, text_body, kwargs))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return _fake_notify


def test_send_hard_telegram_alert_refuses_placeholder_creds(monkeypatch, capsys):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "your_bot_token_here")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls))

    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    assert mod.send_hard_telegram_alert(findings, date(2026, 5, 19)) is False
    assert calls == []
    err = capsys.readouterr().err
    assert "placeholder" in err.lower() or "your_" in err.lower()


def test_send_hard_telegram_alert_dispatches_through_notify(monkeypatch):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls, outcome=True))

    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    assert mod.send_hard_telegram_alert(
        findings, date(2026, 5, 19), transport=object()
    ) is True
    assert calls == [(
        "post_market_audit_signal_parity_hard", "2026-05-19", "CRITICAL",
        "⚠️ HARD — POST-MARKET AUDIT — 2026-05-19\n"
        "Strategy 1: live engine missed 1 signal(s) backtest saw. x",
        {"source": "scripts/post_market_audit.py", "parse_mode": None, "timeout": 15},
    )]


def test_send_hard_telegram_alert_returns_false_and_logs_generic_notify_failure(monkeypatch, capsys):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls, outcome=False))
    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    assert mod.send_hard_telegram_alert(findings, date(2026, 5, 19)) is False
    assert len(calls) == 1
    error = capsys.readouterr().err
    assert "notifier delivery failed" in error
    assert "post_market_audit_signal_parity_hard" in error
    assert "shared notify()" in error
    assert "HTTP" not in error


def test_send_hard_telegram_alert_returns_false_and_logs_notify_exception(monkeypatch, capsys):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(
        mod, "notify", _capture_notify(calls, outcome=RuntimeError("notify unavailable"))
    )
    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    assert mod.send_hard_telegram_alert(findings, date(2026, 5, 19)) is False
    assert len(calls) == 1
    assert "POST failed: notify unavailable" in capsys.readouterr().err


def test_send_hard_telegram_alert_no_findings_returns_false(monkeypatch):
    """No HARD finding must not invoke the notify boundary."""
    mod = load_post_market_audit_module()
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls))
    assert mod.send_hard_telegram_alert([], date(2026, 5, 19)) is False
    assert calls == []


def test_send_daily_signal_parity_summary_body_includes_chronic_suffix(monkeypatch):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls))

    records = [{
        "strategy_id": 969, "is_bench": False,
        "matched": 0, "signals_emitted_today": 0,
        "backtest_signals_today": 3, "signals_executed_today": 0,
        "suppression_gates_fired": {"firm_floor_stale_snapshot": 3},
        "firm_floor_blocks": [{
            "reason": "firm_floor_stale_snapshot",
            "count": 3,
            "span_secs": 3600.0,
            "chronic": True,
        }],
    }]

    assert mod.send_daily_signal_parity_summary(records, date(2026, 7, 8)) is True
    assert len(calls) == 1
    alert_type, subject_id, severity, text, kwargs = calls[0]
    assert alert_type == "post_market_audit_daily_signal_parity_summary"
    assert subject_id == "2026-07-08"
    assert severity == "DIGEST"
    assert kwargs == {
        "source": "scripts/post_market_audit.py", "parse_mode": None, "timeout": 15,
    }
    assert "POST-MARKET AUDIT — 2026-07-08" in text
    assert "🎯 Signal parity: 0/0/3" in text
    assert "firm-floor chronic: 1 strategy/reason" in text
    assert "longest sid=969" in text
    assert "reason=firm_floor_stale_snapshot" in text
    assert "duration=3600s" in text


@pytest.mark.parametrize("config_gate", ["firm_floor_config_missing", "firm_floor_config_error"])
def test_969_daily_summary_and_transport_skip_loud_config_record_chronic_suffix(
    monkeypatch, config_gate
):
    """A row with loud firm-floor config evidence must not also add a lower
    urgency chronic suffix, but unrelated clean chronic rows remain eligible."""
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls))

    noisy_loud_config = {
        "strategy_id": 96901, "is_bench": False,
        "matched": 0, "signals_emitted_today": 0,
        "backtest_signals_today": 3, "signals_executed_today": 0,
        "suppression_gates_fired": {
            "firm_floor_stale_snapshot": 3,
            config_gate: 1,
        },
        "firm_floor_blocks": [{
            "reason": "firm_floor_stale_snapshot",
            "count": 3,
            "span_secs": 7200.0,
            "chronic": True,
        }],
    }
    clean_chronic = {
        "strategy_id": 96902, "is_bench": False,
        "matched": 0, "signals_emitted_today": 0,
        "backtest_signals_today": 2, "signals_executed_today": 0,
        "suppression_gates_fired": {"firm_floor_stale_snapshot": 2},
        "firm_floor_blocks": [{
            "reason": "firm_floor_stale_snapshot",
            "count": 2,
            "span_secs": 3600.0,
            "chronic": True,
        }],
    }
    records = [noisy_loud_config, clean_chronic]

    line = mod.build_daily_signal_parity_summary_line(records)
    assert "firm-floor chronic: 1 strategy/reason" in line
    assert "sid=96902" in line
    assert "duration=3600s" in line
    assert "sid=96901" not in line
    assert "duration=7200s" not in line

    assert mod.send_daily_signal_parity_summary(records, date(2026, 7, 8)) is True
    assert len(calls) == 1
    alert_type, subject_id, severity, text, kwargs = calls[0]
    assert alert_type == "post_market_audit_daily_signal_parity_summary"
    assert subject_id == "2026-07-08"
    assert severity == "DIGEST"
    assert kwargs == {
        "source": "scripts/post_market_audit.py", "parse_mode": None, "timeout": 15,
    }
    assert "firm-floor chronic: 1 strategy/reason" in text
    assert "sid=96902" in text
    assert "duration=3600s" in text
    assert "sid=96901" not in text
    assert "duration=7200s" not in text


# ────────────────────────────────────────────────────────────────────────
# Issue #581: session-long risk-gate soft-block demotes Category I → D_RISK_GATE
# ────────────────────────────────────────────────────────────────────────


def _record_with_softblock(softblock: dict | None, executed: int = 0):
    """Build an expected_but_not_emitted-shaped record (fresh, non-bench,
    BT signals exist, the engine emitted/executed nothing) with a #581
    risk_gate_softblock summary attached."""
    return {
        "strategy_id": 278,
        "is_bench": False,
        "signals_emitted_today": 0,
        "signals_executed_today": executed,
        "backtest_signals_today": 3,
        "matched": executed,
        "emitted_but_not_executed": 0,
        "expected_but_not_emitted": 3,
        "suppression_gates_fired": {},
        "top_gate": None,
        "data_fresh": True,
        "data_freshness": "fresh",
        "data_fresh_reason": "ok",
        "explainable": False,
        "risk_gate_softblock": softblock,
    }


def _expected_gap_record(strategy_id: int, gates: dict, top_gate: str | None):
    return {
        "strategy_id": strategy_id,
        "is_bench": False,
        "signals_emitted_today": 0,
        "signals_executed_today": 0,
        "backtest_signals_today": 3,
        "matched": 0,
        "emitted_but_not_executed": 0,
        "expected_but_not_emitted": 3,
        "suppression_gates_fired": gates,
        "top_gate": top_gate,
        "data_fresh": True,
        "data_freshness": "fresh",
        "data_fresh_reason": "ok",
        "explainable": False,
        "expected_gap_explainable": False,
    }


def test_render_signal_parity_startup_no_dll_marker_remains_category_i_with_forensics():
    """A missing-DLL diagnostic cannot explain a missing submission."""
    mod = load_post_market_audit_module()
    rec = _expected_gap_record(
        353,
        {"startup_no_daily_loss_limit": 3},
        "startup_no_daily_loss_limit",
    )
    # Legacy callers may carry stale explainable booleans; renderer must use
    # the current permissible-gate policy rather than trust them.
    rec["explainable"] = True
    rec["expected_gap_explainable"] = True

    lines, findings = mod.render_signal_parity([rec])

    hard = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
    assert len(hard) == 1
    assert hard[0]["strategy_id"] == 353
    assert hard[0]["top_gate"] is None
    assert "[FORENSIC STARTUP MARKER] startup_no_daily_loss_limit=3" in hard[0]["detail"]
    assert "not a permitted entry stop" in hard[0]["detail"]
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("#949 demoted Category I" in line for line in lines)


def test_render_signal_parity_legacy_true_with_insufficient_permissible_count_stays_category_i():
    """A stale boolean cannot spend one news-lockout receipt on two misses."""
    mod = load_post_market_audit_module()
    rec = _expected_gap_record(362, {"news_lockout": 1}, "news_lockout")
    rec["expected_but_not_emitted"] = 2
    rec["backtest_signals_today"] = 2
    rec["explainable"] = True
    rec["expected_gap_explainable"] = True

    _lines, findings = mod.render_signal_parity([rec])

    assert any(
        f["kind"] == "I_SUPPRESSION_DIVERGENCE"
        and f["subkind"] == "expected_but_not_emitted"
        and f["strategy_id"] == 362
        for f in findings
    )
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)


def test_render_signal_parity_legacy_true_with_sufficient_permissible_count_demotes():
    """Legacy records remain demotable only when gate receipts cover the gap."""
    mod = load_post_market_audit_module()
    rec = _expected_gap_record(361, {"news_lockout": 3}, "news_lockout")
    rec["signals_emitted_today"] = 1
    rec["backtest_signals_today"] = 3
    rec["emitted_but_not_executed"] = 1
    rec["expected_but_not_emitted"] = 2
    rec["explainable"] = True
    rec["expected_gap_explainable"] = True

    _lines, findings = mod.render_signal_parity([rec])

    assert not any(
        f["kind"] == "I_SUPPRESSION_DIVERGENCE"
        and f["subkind"] == "expected_but_not_emitted"
        for f in findings
    )
    demoted = [f for f in findings if f["kind"] == "I_DEMOTED_RISK_GATE"]
    assert len(demoted) == 1
    assert demoted[0]["top_gate"] == "news_lockout"


def test_render_signal_parity_expected_gap_no_top_gate_remains_category_i():
    """Issue #949 anti-mask: strategy 363 has no covering top_gate, so it stays
    a hard expected_but_not_emitted Category I finding."""
    mod = load_post_market_audit_module()
    rec = _expected_gap_record(363, {}, None)

    _lines, findings = mod.render_signal_parity([rec])

    hard = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
    assert len(hard) == 1
    assert hard[0]["strategy_id"] == 363
    assert hard[0]["kind"] == "I_SUPPRESSION_DIVERGENCE"
    assert hard[0]["top_gate"] is None
    assert hard[0]["gates"] == {}
    assert "Loud firm-floor config failure" not in hard[0]["detail"]
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)


def test_compute_signal_parity_startup_no_dll_marker_does_not_explain_gap():
    """A no-DLL diagnostic is not positive evidence of a permitted stop."""
    mod = load_post_market_audit_module()
    log_info = {
        "signal_emit_by_strategy": {353: 0},
        "suppression_gates_by_strategy": {353: {"startup_no_daily_loss_limit": 3}},
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(353)],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 5, 19),
            run_backtests=True,
            bt_entry_counts={353: 3},
        )

    assert records[0]["expected_but_not_emitted"] == 3
    assert records[0]["expected_gap_explainable"] is False
    # Keep the diagnostic attribution for forensics without treating it as a
    # permissible lifecycle stop.
    assert records[0]["top_gate"] == "startup_no_daily_loss_limit"


def test_compute_signal_parity_keeps_firm_floor_expected_gap_unexplained():
    mod = load_post_market_audit_module()
    log_info = {
        "signal_emit_by_strategy": {364: 0},
        "suppression_gates_by_strategy": {364: {"firm_floor_stale_snapshot": 9}},
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(364, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={364: 9},
        )

    assert records[0]["expected_but_not_emitted"] == 9
    assert records[0]["expected_gap_explainable"] is False
    assert records[0]["top_gate"] == "firm_floor_stale_snapshot"


def test_compute_signal_parity_firm_floor_config_missing_stays_category_i():
    """#965 review: firm_floor_config_missing/firm_floor_config_error are
    operational MISCONFIGURATIONS on a real seat, not protective blocks like
    the three snapshot-freshness markers — they must NOT be in
    EXPLAINABLE_GATES, or the post-market audit's only visibility into a
    broken deployment (missing firm-floor config on a real NULL-DLL seat)
    gets silently demoted to "explained" and never surfaces.
    """
    mod = load_post_market_audit_module()
    assert "firm_floor_config_missing" not in mod.EXPLAINABLE_GATES
    assert "firm_floor_config_error" not in mod.EXPLAINABLE_GATES
    # Still tracked for top_gate attribution/observability.
    assert "firm_floor_config_missing" in mod.SUPPRESSION_GATE_ORDER
    assert "firm_floor_config_error" in mod.SUPPRESSION_GATE_ORDER

    log_info = {
        "signal_emit_by_strategy": {364: 0},
        "suppression_gates_by_strategy": {364: {"firm_floor_config_missing": 9}},
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(364, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={364: 9},
        )

    assert records[0]["expected_but_not_emitted"] == 9
    # Gate hits exist (for top_gate observability) but must NOT explain the gap.
    assert records[0]["expected_gap_explainable"] is False
    assert records[0]["top_gate"] == "firm_floor_config_missing"


def test_compute_signal_parity_does_not_double_count_gate_hits_across_gap_kinds():
    """One gate-hit pool cannot fully explain both emitted and expected gaps."""
    mod = load_post_market_audit_module()
    log_info = {
        "signal_emit_by_strategy": {354: 1},
        "suppression_gates_by_strategy": {354: {"startup_no_daily_loss_limit": 3}},
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(354)],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 5, 19),
            run_backtests=True,
            bt_entry_counts={354: 4},
        )

    assert records[0]["emitted_but_not_executed"] == 1
    assert records[0]["expected_but_not_emitted"] == 3
    assert records[0]["emitted_gap_explainable"] is False
    assert records[0]["expected_gap_explainable"] is False


def test_render_signal_parity_historical_softblock_remains_category_i():
    """A historic maxDD soft-block cannot demote a missing submission."""
    mod = load_post_market_audit_module()
    rec = _record_with_softblock({
        "reason": "max_drawdown_real_balance_unloaded",
        "count": 76,
        "persistent": True,
        "span_secs": 21600.0,
        "session_covering": True,
    })
    lines, findings = mod.render_signal_parity([rec])

    hard = [f for f in findings if f["subkind"] == "expected_but_not_emitted"]
    assert len(hard) == 1
    assert hard[0]["strategy_id"] == 278
    assert hard[0]["top_gate"] is None
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("#581 demoted Category I" in line for line in lines)


def test_render_signal_parity_historical_softblock_span_is_observational():
    """The span remains visible metadata but cannot demote Category I."""
    mod = load_post_market_audit_module()
    rec = _record_with_softblock({
        "reason": "max_drawdown_real_balance_unloaded",
        "count": 5,
        "persistent": False,
        "span_secs": 2400.0,  # 40 min > 1800s floor
        "session_covering": True,
    })
    _lines, findings = mod.render_signal_parity([rec])
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert any(f["subkind"] == "expected_but_not_emitted" for f in findings)


def test_render_signal_parity_no_demote_when_seat_executed():
    """Anti-mask: if the seat DID execute (executed > 0, far below backtest so
    it is still a Category I candidate) the soft-block did NOT cover the
    window — a real partial divergence must still raise Category I, never be
    masked as D_RISK_GATE."""
    mod = load_post_market_audit_module()
    rec = _record_with_softblock(
        {
            "reason": "max_drawdown_real_balance_unloaded",
            "count": 76,
            "persistent": True,
            "span_secs": 21600.0,
            "session_covering": True,
        },
        executed=1,  # one fill reached the broker
    )
    # Widen BT so abs(8-1)=7 > tolerance → a genuine Category I candidate
    # (not a #384 counter-artifact suppression), isolating the executed>0 path.
    rec["backtest_signals_today"] = 8
    rec["expected_but_not_emitted"] = 8
    _lines, findings = mod.render_signal_parity([rec])
    assert any(
        f["subkind"] == "expected_but_not_emitted" for f in findings
    ), "executed > 0 must NOT be demoted — partial divergence is real Category I"
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)


def test_render_signal_parity_no_demote_transient_softblock():
    """A transient soft-block (not session-covering) must NOT demote — only a
    gate that ate the session dissolves into D_RISK_GATE. Guards against
    masking a genuine feed/eval divergence behind a brief startup block."""
    mod = load_post_market_audit_module()
    rec = _record_with_softblock({
        "reason": "max_drawdown_real_balance_unloaded",
        "count": 1,
        "persistent": False,
        "span_secs": 0.0,
        "session_covering": False,
    })
    _lines, findings = mod.render_signal_parity([rec])
    assert any(
        f["subkind"] == "expected_but_not_emitted" for f in findings
    ), "transient (non-covering) soft-block must still raise Category I"
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)


def test_render_signal_parity_no_demote_without_softblock_field():
    """Backward-compat: a record with no risk_gate_softblock (older callers /
    no soft-block evidence) raises a real Category I finding, unchanged."""
    mod = load_post_market_audit_module()
    rec = _record_with_softblock(None)
    del rec["risk_gate_softblock"]  # field entirely absent
    _lines, findings = mod.render_signal_parity([rec])
    assert any(f["subkind"] == "expected_but_not_emitted" for f in findings)


def test_compute_signal_parity_attaches_risk_gate_softblock():
    """compute_signal_parity must summarise per-strategy soft-block evidence
    into the record. session_covering is SPAN-based (>= floor); the one-shot
    `persistent` marker does NOT latch coverage on its own (Forge HIGH, #711) —
    a persistent marker with a sub-floor span is NOT session_covering."""
    mod = load_post_market_audit_module()

    first = datetime(2026, 6, 11, 14, 30, 0)
    last = datetime(2026, 6, 11, 15, 15, 0)  # 45 min span
    log_info = {
        "signal_emit_by_strategy": {278: 0, 279: 0, 280: 0, 281: 0},
        "suppression_gates_by_strategy": {},
        "risk_gate_softblock_by_strategy": {
            278: {"max_drawdown_real_balance_unloaded": 76},
            279: {"max_drawdown_real_balance_unloaded": 5},
            280: {"max_drawdown_real_balance_unloaded": 1},
            281: {"max_drawdown_real_balance_unloaded": 2},
        },
        # 278 + 281 hit the one-shot persistent escalation.
        "risk_gate_softblock_persistent_strategy_ids": {278, 281},
        "risk_gate_softblock_span_by_strategy": {
            278: [first, last],                            # 45min span
            279: [first, last],                            # 45min span
            280: [first, first],                           # zero span
            281: [first, datetime(2026, 6, 11, 14, 35, 0)],  # 5min span only
        },
    }
    strats = [
        _strategy_tuple(278), _strategy_tuple(279),
        _strategy_tuple(280), _strategy_tuple(281),
    ]
    pos_map = {}
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=strats, pos_map=pos_map, log_info=log_info,
            bench_strategy_ids=set(), target_date=date(2026, 6, 11),
            run_backtests=True,
            bt_entry_counts={278: 3, 279: 3, 280: 3, 281: 3},
        )
    by_sid = {r["strategy_id"]: r for r in records}
    # 278 — persistent + 45min span → covering
    assert by_sid[278]["risk_gate_softblock"]["persistent"] is True
    assert by_sid[278]["risk_gate_softblock"]["session_covering"] is True
    assert by_sid[278]["risk_gate_softblock"]["reason"] == "max_drawdown_real_balance_unloaded"
    # 279 — span 45min > 30min floor → covering (not persistent)
    assert by_sid[279]["risk_gate_softblock"]["persistent"] is False
    assert by_sid[279]["risk_gate_softblock"]["session_covering"] is True
    # 280 — single block, zero span, not persistent → NOT covering
    assert by_sid[280]["risk_gate_softblock"]["session_covering"] is False
    # 281 — persistent BUT only a 5min span → NOT covering. Proves the one-shot
    # persistent marker cannot latch coverage without a corroborating span.
    assert by_sid[281]["risk_gate_softblock"]["persistent"] is True
    assert by_sid[281]["risk_gate_softblock"]["session_covering"] is False


def test_route_demoted_risk_gate_dedupes_against_base_classification():
    """#581 MEDIUM (Forge): a 0-trade seat is already in D_RISK_GATE from the
    base classifier; routing the demoted finding must ENRICH that row, not add a
    second (which would double-count D_RISK_GATE roll-ups)."""
    mod = load_post_market_audit_module()
    from collections import defaultdict

    categories = defaultdict(list)
    # Base classifier already placed seat 278 in D_RISK_GATE.
    categories["D_RISK_GATE"].append({
        "id": 278, "type": "orb", "instr": "ES.v.0", "account": "SimCT-Test",
        "bt_count": 3, "live_count": 0, "live_pnl": 0.0, "rejections": 0,
        "explanation": "no trades — max_positions or session gate",
        "bt_entries": None, "live_trades": [],
    })
    finding = {
        "kind": "I_DEMOTED_RISK_GATE", "strategy_id": 278,
        "subkind": "demoted_to_risk_gate", "count": 3,
        "top_gate": "max_drawdown_real_balance_unloaded",
    }
    mod.route_demoted_risk_gate(categories, _strategy_tuple(278), finding)

    # Exactly ONE D_RISK_GATE row for seat 278 — no double-count.
    rows = [r for r in categories["D_RISK_GATE"] if r["id"] == 278]
    assert len(rows) == 1
    # Enriched with the specific gate reason (#581 "name the gate" goal).
    assert "max_drawdown_real_balance_unloaded" in rows[0]["explanation"]
    assert "no trades" in rows[0]["explanation"]  # base note preserved


def test_route_demoted_risk_gate_appends_when_absent():
    """When the seat is NOT already in D_RISK_GATE, route appends a fresh row."""
    mod = load_post_market_audit_module()
    from collections import defaultdict

    categories = defaultdict(list)
    finding = {
        "kind": "I_DEMOTED_RISK_GATE", "strategy_id": 300,
        "subkind": "demoted_to_risk_gate", "count": 4,
        "top_gate": "startup_no_daily_loss_limit",
    }
    mod.route_demoted_risk_gate(categories, _strategy_tuple(300), finding)
    rows = categories["D_RISK_GATE"]
    assert len(rows) == 1
    assert rows[0]["id"] == 300
    explanation = rows[0]["explanation"]
    assert "startup_no_daily_loss_limit" in explanation
    assert "covered the expected gap/session" in explanation
    assert "#949/#581" in explanation
    assert "soft-block" not in explanation
    assert "(#581)" not in explanation


_SOFTBLOCK_FIXTURE = """\
2026-05-19 14:30:00,000 WARNING src.live.risk max_drawdown_real_balance_unloaded: strategy_id=278 effective_total=-100.00 max_drawdown=-2000 — real account balance not yet loaded; soft-blocking (NOT disabling) until it loads
2026-05-19 14:40:00,000 WARNING src.live.risk max_drawdown_real_balance_unloaded: strategy_id=278 effective_total=-100.00 max_drawdown=-2000 — real account balance not yet loaded; soft-blocking (NOT disabling) until it loads
2026-05-19 14:50:00,000 ERROR src.live.risk 🚨 max_drawdown_real_balance_unloaded_persistent: strategy_id=278 unmeasurable_for=1200s max_drawdown=-2000 — real balance never loaded; seat soft-blocked the whole gap. Check the balance-refresh pipeline.
"""


def test_parse_executor_logs_captures_risk_gate_softblock(monkeypatch):
    """parse_executor_logs must capture per-strategy soft-block markers: count
    the base warnings + the persistent escalation, record the persistent set,
    and bound the first→last span. The persistent line CONTAINS the base
    substring, so it must be matched first (not swallowed by the base branch)."""
    mod = load_post_market_audit_module()

    def _fake_run(*_a, **_kw):
        class _R:
            returncode = 0
            stdout = _SOFTBLOCK_FIXTURE
            stderr = ""
        return _R()

    # Drive the parser off the fixture regardless of host journalctl.
    # `subprocess` is imported locally inside parse_executor_logs, so patch
    # the real module's `run` (the local import binds the same module object).
    monkeypatch.setattr("subprocess.run", _fake_run)
    # Bypass the MT-day line filter so the fixture lines are all considered.
    monkeypatch.setattr(mod, "_line_within_mt_day", lambda *a, **kw: True)

    patterns = mod.parse_executor_logs("2026-05-19", target_date=date(2026, 5, 19))

    sb = patterns["risk_gate_softblock_by_strategy"]
    # 2 base warnings + 1 persistent = 3 markers for strategy 278.
    assert sb[278]["max_drawdown_real_balance_unloaded"] == 3
    assert 278 in patterns["risk_gate_softblock_persistent_strategy_ids"]
    span = patterns["risk_gate_softblock_span_by_strategy"][278]
    # 14:30:00 → 14:50:00 = 1200s span.
    assert (span[1] - span[0]).total_seconds() == 1200.0


# ────────────────────────────────────────────────────────────────────────
# Issue #969 / #2022: chronic firm-floor telemetry. A protective firm-floor
# reason with a same-reason span ≥ 1800s earns chronic forensic metadata and
# an operator-visible summary suffix, but never explains a missing submission
# or demotes Category I. Config markers remain loud Category I too.
# ────────────────────────────────────────────────────────────────────────


def _ff_line(ts: str, sid: int, reason: str) -> str:
    """Journalctl-shaped firm-floor marker matching `_LOG_TIMESTAMP_RE`."""
    return (
        f"{ts},000 INFO src.live.risk 🚨 {reason}: "
        f"strategy_id={sid} firm=tradeify — broker snapshot issue; BLOCKING.\n"
    )


def test_969_parse_firm_floor_span_uses_real_mt_day_filter(monkeypatch):
    """Production parser path: do not patch `_line_within_mt_day`.

    2026-07-08 in America/Denver is MDT, so the MT civil day maps to the
    UTC log window 2026-07-08 06:00:00 through 2026-07-09 05:59:59.xxx.
    Only the exact start and end-second boundary markers should contribute.
    """
    mod = load_post_market_audit_module()
    sid = 96908
    target = date(2026, 7, 8)
    utc_start, utc_end = mod._mt_business_day_utc_range(target)
    start_s = utc_start.strftime("%Y-%m-%d %H:%M:%S")
    end_s = utc_end.strftime("%Y-%m-%d %H:%M:%S")
    just_before = (utc_start - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
    just_after = (utc_end + timedelta(microseconds=1)).strftime("%Y-%m-%d %H:%M:%S")

    assert start_s == "2026-07-08 06:00:00"
    assert end_s == "2026-07-09 05:59:59"
    assert just_before == "2026-07-08 05:59:59"
    assert just_after == "2026-07-09 06:00:00"

    fixture = (
        _ff_line(just_before, sid, "firm_floor_stale_snapshot")
        + _ff_line(start_s, sid, "firm_floor_stale_snapshot")
        + _ff_line(end_s, sid, "firm_floor_stale_snapshot")
        + _ff_line(just_after, sid, "firm_floor_stale_snapshot")
    )

    def _fake_run(*_a, **_kw):
        class _R:
            returncode = 0
            stdout = fixture
            stderr = ""
        return _R()

    monkeypatch.setattr("subprocess.run", _fake_run)

    patterns = mod.parse_executor_logs("2026-07-08", target_date=target)

    gates = patterns["suppression_gates_by_strategy"][sid]
    assert gates["firm_floor_stale_snapshot"] == 2
    span = patterns["firm_floor_span_by_strategy_reason"][
        (sid, "firm_floor_stale_snapshot")
    ]
    assert span[0] == datetime(2026, 7, 8, 6, 0, 0)
    assert span[1] == datetime(2026, 7, 9, 5, 59, 59)
    assert (span[1] - span[0]).total_seconds() == 86399.0


def _record(sid, gates, *, ff_blocks=None, bench=False, explainable=None):
    """Mirror parity records without crediting retired gate counts as coverage."""
    expected_but_not = max(sum(gates.values()), 0)
    permitted_gate_hits = sum(
        int(gates.get(name, 0)) for name in ("news_lockout", "daily_loss_limit")
    )
    expected_gap_explainable = (
        expected_but_not >= 1 and permitted_gate_hits >= expected_but_not
    )
    return {
        "strategy_id": sid,
        "is_bench": bench,
        "signals_emitted_today": 0,
        "signals_executed_today": 0,
        "backtest_signals_today": 3,
        "matched": 0,
        "emitted_but_not_executed": 0,
        "expected_but_not_emitted": expected_but_not,
        "suppression_gates_fired": gates,
        "top_gate": next(iter(gates), None),
        "data_fresh": True,
        "data_freshness": "fresh",
        "data_fresh_reason": "ok",
        "explainable": explainable if explainable is not None else expected_gap_explainable,
        "expected_gap_explainable": expected_gap_explainable,
        "firm_floor_blocks": ff_blocks or [],
    }


def test_969_parse_captures_per_reason_span(monkeypatch):
    """#969 — _record_firm_floor_span captures earliest/latest per
    (sid, reason) and never mixes reasons. stale_snapshot@364 spans
    15:21→15:40 (1140s); no_snapshot@364 is independent (0s)."""
    mod = load_post_market_audit_module()
    fixture = (
        _ff_line("2026-07-08 15:21:00", 364, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:40:00", 364, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:21:30", 364, "firm_floor_no_snapshot")
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)
    patterns = mod.parse_executor_logs("2026-07-08", target_date=date(2026, 7, 8))
    spans = patterns["firm_floor_span_by_strategy_reason"]
    assert (spans[(364, "firm_floor_stale_snapshot")][1]
            - spans[(364, "firm_floor_stale_snapshot")][0]).total_seconds() == 1140.0
    assert (spans[(364, "firm_floor_no_snapshot")][1]
            - spans[(364, "firm_floor_no_snapshot")][0]).total_seconds() == 0.0
    assert (364, "firm_floor_snapshot_breaker") not in spans
    gates = patterns["suppression_gates_by_strategy"][364]
    assert gates["firm_floor_stale_snapshot"] == 2
    assert gates["firm_floor_no_snapshot"] == 1


def test_969_parse_firm_floor_span_preserves_earliest_latest_out_of_order(monkeypatch):
    """#969 — journal lines can arrive non-chronologically; the parser must
    preserve the true earliest/latest timestamps for the same firm-floor
    reason rather than trusting arrival order."""
    mod = load_post_market_audit_module()
    fixture = (
        _ff_line("2026-07-08 15:40:00", 364, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:21:00", 364, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:30:00", 364, "firm_floor_stale_snapshot")
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)
    patterns = mod.parse_executor_logs("2026-07-08", target_date=date(2026, 7, 8))

    span = patterns["firm_floor_span_by_strategy_reason"][
        (364, "firm_floor_stale_snapshot")
    ]
    assert span[0] == datetime(2026, 7, 8, 15, 21, 0)
    assert span[1] == datetime(2026, 7, 8, 15, 40, 0)
    assert (span[1] - span[0]).total_seconds() == 1140.0
    assert (
        patterns["suppression_gates_by_strategy"][364]
        ["firm_floor_stale_snapshot"]
        == 3
    )


def test_969_record_firm_floor_span_ignores_timeless_input():
    """#969 — direct timeless helper input cannot bound a firm-floor span."""
    mod = load_post_market_audit_module()
    patterns = {"firm_floor_span_by_strategy_reason": {}}
    mod._record_firm_floor_span(
        patterns, 400, "firm_floor_no_snapshot",
        "src.live.risk 🚨 firm_floor_no_snapshot: strategy_id=400 — BLOCKING",
    )
    assert patterns["firm_floor_span_by_strategy_reason"] == {}
    assert mod._line_within_mt_day(
        "src.live.risk 🚨 firm_floor_no_snapshot: strategy_id=400 — BLOCKING",
        datetime(2026, 7, 8, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 9, 5, 59, tzinfo=timezone.utc),
    ) is False

    mod._record_firm_floor_span(
        patterns, 400, "firm_floor_no_snapshot",
        "2026-07-08 15:21:00,000 INFO src.live.risk 🚨 "
        "firm_floor_no_snapshot: strategy_id=400 — BLOCKING",
    )
    span = patterns["firm_floor_span_by_strategy_reason"][
        (400, "firm_floor_no_snapshot")
    ]
    assert (span[1] - span[0]).total_seconds() == 0.0


@pytest.mark.parametrize(
    "span_secs, expected_chronic",
    [
        (1799.9, False),  # just under floor
        (1800.0, True),  # exact floor
        (3600.0, True),  # well above floor
    ],
)
def test_2022_firm_floor_chronic_threshold_via_compute(span_secs, expected_chronic):
    """#969 — pin the 1800s threshold via compute_signal_parity. A
    firm_floor span at 1799.9s is transient; ≥ 1800s is chronic. Driving
    through compute_signal_parity (not hand-built ff_blocks) ensures the
    chronic flag on the record is what render_signal_parity actually
    consults."""
    mod = load_post_market_audit_module()
    sid = 364
    log_info = {
        "signal_emit_by_strategy": {sid: 0},
        "suppression_gates_by_strategy": {sid: {"firm_floor_stale_snapshot": 9}},
        "firm_floor_span_by_strategy_reason": {
            (sid, "firm_floor_stale_snapshot"): [
                datetime(2026, 7, 8, 14, 30, 0),
                datetime(2026, 7, 8, 14, 30, 0) + timedelta(seconds=span_secs),
            ]
        },
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={sid: 9},
        )
    ff = records[0]["firm_floor_blocks"]
    assert len(ff) == 1
    assert ff[0]["chronic"] is expected_chronic
    # Duration remains observational; historical marker counts never demote.
    _lines, findings = mod.render_signal_parity(records)
    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)


@pytest.mark.parametrize(
    "reason",
    [
        "firm_floor_no_snapshot",
        "firm_floor_snapshot_breaker",
        "firm_floor_stale_snapshot",
    ],
)
def test_2022_all_protective_firm_floor_reasons_remain_category_i_with_chronic_forensics(reason):
    mod = load_post_market_audit_module()
    sid = 974
    log_info = {
        "signal_emit_by_strategy": {sid: 0},
        "suppression_gates_by_strategy": {sid: {reason: 3}},
        "firm_floor_span_by_strategy_reason": {
            (sid, reason): [
                datetime(2026, 7, 8, 14, 30, 0),
                datetime(2026, 7, 8, 15, 30, 0),
            ]
        },
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={sid: 3},
        )

    assert records[0]["firm_floor_blocks"][0]["reason"] == reason
    _lines, findings = mod.render_signal_parity(records)
    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)


def test_2022_chronic_firm_floor_render_warns_with_category_i():
    """Chronic firm-floor evidence remains forensic and Category I."""
    mod = load_post_market_audit_module()
    rec = _record(
        364,
        {"firm_floor_stale_snapshot": 3},
        ff_blocks=[{
            "reason": "firm_floor_stale_snapshot",
            "count": 3,
            "span_secs": 3600.0,
            "chronic": True,
        }],
    )
    lines, findings = mod.render_signal_parity([rec])
    hard = [f for f in findings if f.get("kind") == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    # Chronic duration remains report metadata, never a demotion reason.
    assert rec["firm_floor_blocks"][0]["span_secs"] == 3600.0
    assert rec["firm_floor_blocks"][0]["chronic"] is True
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("#949 demoted Category I" in line for line in lines)


@pytest.mark.parametrize(
    "gates, chronic_reason",
    [
        (
            {"firm_floor_snapshot_breaker": 1, "firm_floor_stale_snapshot": 3},
            "firm_floor_stale_snapshot",
        ),
        (
            {"daily_loss_limit": 1, "firm_floor_stale_snapshot": 2},
            "firm_floor_stale_snapshot",
        ),
    ],
)
def test_2022_mixed_permissible_and_forensic_gates_preserve_chronic_metadata(
    gates, chronic_reason
):
    mod = load_post_market_audit_module()
    rec = _record(
        974,
        gates,
        ff_blocks=[{
            "reason": chronic_reason,
            "count": gates[chronic_reason],
            "span_secs": 3600.0,
            "chronic": True,
        }],
    )
    if gates.get("firm_floor_snapshot_breaker") == 1:
        rec["expected_but_not_emitted"] = 3
    # Retired floor counts are forensic only. In the DLL+floor case, one
    # permitted DLL hit leaves two of the three expected signals unexplained.
    assert rec["expected_but_not_emitted"] == 3
    assert rec["expected_gap_explainable"] is False
    lines, findings = mod.render_signal_parity([rec])

    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    assert rec["firm_floor_blocks"][0]["reason"] == chronic_reason
    assert rec["firm_floor_blocks"][0]["span_secs"] == 3600.0
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("#949 demoted Category I" in line for line in lines)


def test_2022_mixed_unrelated_gate_keeps_category_i_with_chronic_metadata():
    mod = load_post_market_audit_module()
    rec = _record(
        969,
        {"startup_no_daily_loss_limit": 5, "firm_floor_stale_snapshot": 1},
        ff_blocks=[{
            "reason": "firm_floor_stale_snapshot",
            "count": 1,
            "span_secs": 3600.0,
            "chronic": True,
        }],
    )

    lines, findings = mod.render_signal_parity([rec])

    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    assert rec["firm_floor_blocks"][0]["reason"] == "firm_floor_stale_snapshot"
    assert rec["firm_floor_blocks"][0]["span_secs"] == 3600.0
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("#949 demoted Category I" in line for line in lines)


def test_2022_transient_firm_floor_render_stays_category_i():
    """A sub-threshold span remains Category I without chronic metadata."""
    mod = load_post_market_audit_module()
    rec = _record(
        364,
        {"firm_floor_stale_snapshot": 3},
        ff_blocks=[{
            "reason": "firm_floor_stale_snapshot",
            "count": 3,
            "span_secs": 1200.0,
            "chronic": False,
        }],
    )
    lines, findings = mod.render_signal_parity([rec])
    assert any(f.get("subkind") == "expected_but_not_emitted" for f in findings)
    assert rec["firm_floor_blocks"][0]["span_secs"] == 1200.0
    assert rec["firm_floor_blocks"][0]["chronic"] is False
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("#949 demoted Category I" in line for line in lines)


def test_969_daily_summary_chronic_names_block_and_transient_is_clean():
    """#969 — chronic block(s) cause the daily summary to append a suffix
    naming strategy/reason/duration. Transient (sub-threshold) records
    keep the pre-#969 output shape: the chronic suffix is absent so the
    line is byte-identical to the no-firm-floor reference for the same
    suppression-gate state. The clean (no-firm-floor) case itself is
    also byte-identical to the transient case (no chronic noise)."""
    mod = load_post_market_audit_module()
    transient = [{
        "strategy_id": 100, "is_bench": False,
        "matched": 2, "signals_emitted_today": 2,
        "backtest_signals_today": 5, "signals_executed_today": 2,
        "emitted_but_not_executed": 0, "expected_but_not_emitted": 3,
        "suppression_gates_fired": {"firm_floor_stale_snapshot": 3},
        "firm_floor_blocks": [{
            "reason": "firm_floor_stale_snapshot", "count": 3,
            "span_secs": 1200.0, "chronic": False,
        }],
    }]
    clean = [dict(transient[0], firm_floor_blocks=[])]
    chronic = [dict(
        transient[0],
        firm_floor_blocks=[{
            "reason": "firm_floor_stale_snapshot", "count": 3,
            "span_secs": 3600.0, "chronic": True,
        }],
    )]

    line_clean = mod.build_daily_signal_parity_summary_line(clean)
    line_transient = mod.build_daily_signal_parity_summary_line(transient)
    line_chronic = mod.build_daily_signal_parity_summary_line(chronic)

    # Transient is byte-identical to clean (no chronic noise).
    assert line_transient == line_clean
    assert "firm-floor chronic" not in line_transient
    # Chronic names the strategy/reason/duration.
    assert line_chronic.startswith(line_transient)
    assert "firm-floor chronic: 1 strategy/reason" in line_chronic
    assert "sid=100" in line_chronic
    assert "reason=firm_floor_stale_snapshot" in line_chronic
    assert "duration=3600s" in line_chronic


@pytest.mark.parametrize("config_gate", ["firm_floor_config_missing", "firm_floor_config_error"])
def test_969_config_loud_stays_category_i(config_gate):
    """#969 — config_missing / config_error are NOT in FIRM_FLOOR_PROTECTIVE_GATES
    and stay loud Category I. The render layer produces a hard
    I_SUPPRESSION_DIVERGENCE finding and no chronic warning, even when
    a count-covered gap points at the config gate."""
    mod = load_post_market_audit_module()
    assert config_gate not in mod.FIRM_FLOOR_PROTECTIVE_GATES
    log_info = {
        "signal_emit_by_strategy": {364: 0},
        "suppression_gates_by_strategy": {364: {config_gate: 3}},
        "firm_floor_span_by_strategy_reason": {
            (364, config_gate): [
                datetime(2026, 7, 8, 14, 30, 0),
                datetime(2026, 7, 8, 15, 30, 0),
            ]
        },
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(364, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={364: 3},
        )
    assert records[0]["expected_gap_explainable"] is False
    assert records[0]["firm_floor_blocks"] == []
    lines, findings = mod.render_signal_parity(records)
    hard = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
    assert len(hard) == 1
    assert hard[0]["kind"] == "I_SUPPRESSION_DIVERGENCE"
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("⚠ #969 chronic firm-floor" in ln for ln in lines)


def test_969_emitted_gap_mixed_protective_and_loud_config_attribution():
    """Emitted-but-not-executed hard findings use count-dominant loud config
    attribution when a config failure prevents explainable demotion."""
    mod = load_post_market_audit_module()
    sid = 96910
    log_info = {
        "signal_emit_by_strategy": {sid: 3},
        "suppression_gates_by_strategy": {
            sid: {
                "firm_floor_stale_snapshot": 3,
                "firm_floor_config_missing": 1,
                "firm_floor_config_error": 2,
            },
        },
        "firm_floor_span_by_strategy_reason": {
            (sid, "firm_floor_stale_snapshot"): [
                datetime(2026, 7, 8, 14, 30, 0),
                datetime(2026, 7, 8, 15, 30, 0),
            ],
        },
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=False,
        )

    assert records[0]["emitted_but_not_executed"] == 3
    assert records[0]["emitted_gap_explainable"] is False
    assert records[0]["loud_config_gate_fired"] is True
    assert records[0]["top_gate"] == "firm_floor_stale_snapshot"

    _lines, findings = mod.render_signal_parity(records)

    hard = [
        f for f in findings
        if f["kind"] == "I_SUPPRESSION_DIVERGENCE"
        and f["subkind"] == "emitted_but_not_executed"
    ]
    assert len(hard) == 1
    assert hard[0]["top_gate"] == "firm_floor_config_error"
    assert hard[0]["gates"] == {
        "firm_floor_stale_snapshot": 3,
        "firm_floor_config_missing": 1,
        "firm_floor_config_error": 2,
    }
    assert "Top gate: firm_floor_config_error." in hard[0]["detail"]
    assert "Loud firm-floor config failure `firm_floor_config_error`" in hard[0]["detail"]
    assert "record top_gate remains `firm_floor_stale_snapshot`" in hard[0]["detail"]
    assert "firm-floor markers are not permitted entry stops" in hard[0]["detail"]


@pytest.mark.parametrize("config_gate", ["firm_floor_config_missing", "firm_floor_config_error"])
def test_969_config_loud_mixed_with_protective_counts_stays_category_i(config_gate):
    """#969 review: config_missing/config_error stay loud even when
    protective firm-floor counts would otherwise cover the expected gap."""
    mod = load_post_market_audit_module()
    sid = 969
    other_config_gate = (
        "firm_floor_config_error"
        if config_gate == "firm_floor_config_missing"
        else "firm_floor_config_missing"
    )
    log_info = {
        "signal_emit_by_strategy": {sid: 0},
        "suppression_gates_by_strategy": {
            sid: {
                "firm_floor_stale_snapshot": 3,
                config_gate: 2,
                other_config_gate: 1,
            },
        },
        "firm_floor_span_by_strategy_reason": {
            (sid, "firm_floor_stale_snapshot"): [
                datetime(2026, 7, 8, 14, 30, 0),
                datetime(2026, 7, 8, 15, 30, 0),
            ],
            (sid, config_gate): [
                datetime(2026, 7, 8, 14, 30, 0),
                datetime(2026, 7, 8, 15, 30, 0),
            ],
        },
    }
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={sid: 3},
        )

    assert records[0]["expected_but_not_emitted"] == 3
    assert records[0]["loud_config_gate_fired"] is True
    assert records[0]["expected_gap_explainable"] is False
    assert records[0]["firm_floor_blocks"] == [{
        "reason": "firm_floor_stale_snapshot",
        "count": 3,
        "span_secs": 3600.0,
        "chronic": True,
    }]
    assert records[0]["top_gate"] == "firm_floor_stale_snapshot"

    lines, findings = mod.render_signal_parity(records)
    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    assert hard[0]["top_gate"] == config_gate
    assert hard[0]["gates"] == {
        "firm_floor_stale_snapshot": 3,
        config_gate: 2,
        other_config_gate: 1,
    }
    assert f"Loud firm-floor config failure `{config_gate}`" in hard[0]["detail"]
    assert "record top_gate remains `firm_floor_stale_snapshot`" in hard[0]["detail"]
    assert "firm-floor markers are not permitted entry stops" in hard[0]["detail"]
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("⚠ #969 chronic firm-floor" in ln for ln in lines)


@pytest.mark.parametrize("config_gate", ["firm_floor_config_missing", "firm_floor_config_error"])
def test_969_render_legacy_mixed_config_record_stays_category_i(config_gate):
    """Render fallback must not trust legacy explainable=True when a loud
    firm-floor config gate is present beside chronic protective metadata."""
    mod = load_post_market_audit_module()
    rec = _record(
        970,
        {"firm_floor_stale_snapshot": 3, config_gate: 1},
        ff_blocks=[{
            "reason": "firm_floor_stale_snapshot",
            "count": 3,
            "span_secs": 3600.0,
            "chronic": True,
        }],
        explainable=True,
    )
    rec["expected_but_not_emitted"] = 3
    rec["backtest_signals_today"] = 3

    lines, findings = mod.render_signal_parity([rec])

    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "expected_but_not_emitted"
    assert not any(f["kind"] == "I_DEMOTED_RISK_GATE" for f in findings)
    assert not any("⚠ #969 chronic firm-floor" in ln for ln in lines)


def test_route_legacy_demoted_risk_gate_dedupes_and_enriches():
    """The generic legacy demotion router still deduplicates its input."""
    from collections import defaultdict
    mod = load_post_market_audit_module()
    categories = defaultdict(list)
    categories["D_RISK_GATE"].append({
        "id": 364, "type": "orb", "instr": "MGC.v.0", "account": "SimCT-Test",
        "bt_count": 3, "live_count": 0, "live_pnl": 0.0, "rejections": 0,
        "explanation": "no trades — max_positions or session gate",
        "bt_entries": None, "live_trades": [],
    })
    finding = {
        "kind": "I_DEMOTED_RISK_GATE", "strategy_id": 364,
        "subkind": "chronic_firm_floor_gate", "count": 3,
        "top_gate": "firm_floor_stale_snapshot",
        "firm_floor_chronic": True, "firm_floor_span_secs": 3600.0,
        "firm_floor_reason": "firm_floor_stale_snapshot",
    }
    mod.route_demoted_risk_gate(categories, _strategy_tuple(364, "MGC.v.0"), finding)
    rows = [r for r in categories["D_RISK_GATE"] if r["id"] == 364]
    assert len(rows) == 1
    assert "firm_floor_stale_snapshot" in rows[0]["explanation"]
    assert "span=3600.0s" in rows[0]["explanation"]
    assert "count=3" in rows[0]["explanation"]
    assert "representative gate" in rows[0]["explanation"]
    assert "#969" in rows[0]["explanation"]
    assert "#581" not in rows[0]["explanation"]
    assert "no trades" in rows[0]["explanation"]


def test_route_legacy_demoted_risk_gate_preserves_chronic_contributor_context():
    from collections import defaultdict
    mod = load_post_market_audit_module()
    categories = defaultdict(list)
    finding = {
        "kind": "I_DEMOTED_RISK_GATE", "strategy_id": 365,
        "subkind": "demoted_to_risk_gate", "count": 5,
        "top_gate": "startup_no_daily_loss_limit",
        "firm_floor_chronic": True, "firm_floor_span_secs": 3600.0,
        "firm_floor_reason": "firm_floor_stale_snapshot",
        "firm_floor_count": 1,
    }

    mod.route_demoted_risk_gate(categories, _strategy_tuple(365, "MGC.v.0"), finding)

    explanation = categories["D_RISK_GATE"][0]["explanation"]
    assert "firm_floor_stale_snapshot" in explanation
    assert "span=3600.0s" in explanation
    assert "count=1" in explanation
    assert "separate chronic contributor" in explanation
    assert "top_gate=`startup_no_daily_loss_limit`" in explanation
    assert "#969" in explanation
    assert "#581" not in explanation


def test_jsonl_preserves_legacy_demoted_chronic_metadata(tmp_path, monkeypatch):
    """The sidecar preserves legacy demotion metadata without invoking it."""
    mod = load_post_market_audit_module()
    expected_jsonl = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    records = [{
        "strategy_id": 364, "is_bench": False,
        "matched": 0, "signals_emitted_today": 0,
        "backtest_signals_today": 3, "signals_executed_today": 0,
        "emitted_but_not_executed": 0, "expected_but_not_emitted": 3,
        "suppression_gates_fired": {"firm_floor_stale_snapshot": 3},
        "expected_but_not_emitted_raw": 3, "late_bucket_skips": 0,
        "stale_move_rejects": 0,
        "data_freshness": "fresh", "data_fresh_reason": "ok",
        "firm_floor_blocks": [{
            "reason": "firm_floor_stale_snapshot",
            "count": 3,
            "span_secs": 3600.0,
            "chronic": True,
        }],
    }]
    demoted_findings = [{
        "kind": "I_DEMOTED_RISK_GATE", "strategy_id": 364,
        "subkind": "chronic_firm_floor_gate", "count": 3,
        "top_gate": "firm_floor_stale_snapshot",
        "gates": {"firm_floor_stale_snapshot": 3},
        "firm_floor_chronic": True, "firm_floor_span_secs": 3600.0,
        "firm_floor_reason": "firm_floor_stale_snapshot",
        "detail": "test detail",
    }]
    out = mod.write_signal_parity_jsonl(
        records, [], date(2026, 7, 8), demoted_findings=demoted_findings,
    )
    assert Path(out) == expected_jsonl
    payload = json.loads(expected_jsonl.read_text().splitlines()[-1])
    drg = payload["demoted_to_risk_gate"]
    assert len(drg) == 1
    assert drg[0]["subkind"] == "chronic_firm_floor_gate"
    assert drg[0]["firm_floor_chronic"] is True
    assert drg[0]["firm_floor_span_secs"] == 3600.0
    assert drg[0]["firm_floor_reason"] == "firm_floor_stale_snapshot"
    assert payload["category_i_findings"] == []
    assert payload["signal_parity"][0]["firm_floor_blocks"] == records[0]["firm_floor_blocks"]


def test_974_jsonl_log_mode_preserves_firm_floor_blocks(tmp_path, monkeypatch):
    mod = load_post_market_audit_module()
    _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    records = [{
        "strategy_id": 974, "is_bench": False, "matched": 0,
        "signals_emitted_today": 0, "backtest_signals_today": None,
        "signals_executed_today": 0, "emitted_but_not_executed": 0,
        "expected_but_not_emitted": 0, "expected_but_not_emitted_raw": 0,
        "late_bucket_skips": 0, "stale_move_rejects": 0,
        "suppression_gates_fired": {"firm_floor_stale_snapshot": 2},
        "data_freshness": "fresh", "data_fresh_reason": "ok",
        "firm_floor_blocks": [{
            "reason": "firm_floor_stale_snapshot",
            "count": 2,
            "span_secs": 3600.0,
            "chronic": True,
        }],
    }]

    out = mod.write_signal_parity_jsonl(records, [], date(2026, 7, 8))
    payload = json.loads(Path(out).read_text().splitlines()[-1])

    assert payload["demoted_to_risk_gate"] == []
    assert payload["category_i_findings"] == []
    assert payload["signal_parity"][0]["backtest_signals_today"] is None
    assert payload["signal_parity"][0]["firm_floor_blocks"] == records[0]["firm_floor_blocks"]


def test_974_fixture_parse_compute_render_summary_jsonl(tmp_path, monkeypatch):
    mod = load_post_market_audit_module()
    sid = 974
    fixture = (
        _ff_line("2026-07-08 14:30:00", sid, "firm_floor_snapshot_breaker")
        + _ff_line("2026-07-08 14:31:00", sid, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:00:00", sid, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:31:00", sid, "firm_floor_stale_snapshot")
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        log_info = mod.parse_executor_logs("2026-07-08", target_date=date(2026, 7, 8))
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 7, 8),
            run_backtests=True,
            bt_entry_counts={sid: 4},
        )
    lines, findings = mod.render_signal_parity(records)
    true_category_i = [
        f for f in findings if f.get("kind") == "I_SUPPRESSION_DIVERGENCE"
    ]
    demoted = [f for f in findings if f["kind"] == "I_DEMOTED_RISK_GATE"]
    summary = mod.build_daily_signal_parity_summary_line(records)

    _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    out = mod.write_signal_parity_jsonl(
        records, true_category_i, date(2026, 7, 8), demoted_findings=demoted
    )
    payload = json.loads(Path(out).read_text().splitlines()[-1])

    assert len(true_category_i) == 1
    assert true_category_i[0]["subkind"] == "expected_but_not_emitted"
    assert demoted == []
    assert not any("aggregate explainable gates covered" in line for line in lines)
    assert "firm-floor chronic" in summary
    assert payload["category_i_findings"] == true_category_i
    assert payload["signal_parity"][0]["firm_floor_blocks"] == records[0]["firm_floor_blocks"]
    assert payload["demoted_to_risk_gate"] == []


@pytest.mark.parametrize("config_gate", ["firm_floor_config_missing", "firm_floor_config_error"])
def test_969_fixture_loud_config_parse_compute_render_jsonl_telegram(
    tmp_path, monkeypatch, config_gate
):
    """Production-shaped flow for loud firm-floor config evidence.

    Protective firm-floor markers are chronic and would otherwise cover the
    expected gap, but a config_missing/config_error marker is a deployment
    problem. It must stay a true Category I finding all the way through
    render, JSONL, and HARD Telegram dispatch.
    """
    mod = load_post_market_audit_module()
    sid = 96999
    target = date(2026, 7, 8)
    fixture = (
        _ff_line("2026-07-08 14:30:00", sid, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:00:00", sid, config_gate)
        + _ff_line("2026-07-08 15:00:00", sid, "firm_floor_stale_snapshot")
        + _ff_line("2026-07-08 15:30:00", sid, "firm_floor_stale_snapshot")
    )

    def _fake_run(*_a, **_kw):
        class _R:
            returncode = 0
            stdout = fixture
            stderr = ""
        return _R()

    monkeypatch.setattr("subprocess.run", _fake_run)
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        log_info = mod.parse_executor_logs("2026-07-08", target_date=target)
        records = mod.compute_signal_parity(
            strats=[_strategy_tuple(sid, "MGC.v.0")],
            pos_map={},
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=target,
            run_backtests=True,
            bt_entry_counts={sid: 3},
        )

    assert records[0]["top_gate"] == "firm_floor_stale_snapshot"
    assert records[0]["loud_config_gate_fired"] is True
    assert records[0]["expected_gap_explainable"] is False
    assert records[0]["suppression_gates_fired"] == {
        "firm_floor_stale_snapshot": 3,
        config_gate: 1,
    }
    assert records[0]["firm_floor_blocks"] == [{
        "reason": "firm_floor_stale_snapshot",
        "count": 3,
        "span_secs": 3600.0,
        "chronic": True,
    }]

    lines, findings = mod.render_signal_parity(records)
    true_category_i = [
        f for f in findings if f.get("kind") == "I_SUPPRESSION_DIVERGENCE"
    ]
    demoted = [f for f in findings if f.get("kind") == "I_DEMOTED_RISK_GATE"]

    assert len(true_category_i) == 1
    hard = true_category_i[0]
    assert hard["subkind"] == "expected_but_not_emitted"
    assert hard["top_gate"] == config_gate
    assert hard["gates"] == {
        "firm_floor_stale_snapshot": 3,
        config_gate: 1,
    }
    assert f"Loud firm-floor config failure `{config_gate}`" in hard["detail"]
    assert "record top_gate remains `firm_floor_stale_snapshot`" in hard["detail"]
    assert "firm-floor markers are not permitted entry stops" in hard["detail"]
    assert demoted == []
    assert any("CATEGORY I" in ln for ln in lines)
    assert not any("chronic firm-floor" in ln for ln in lines)

    expected_jsonl = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    out = mod.write_signal_parity_jsonl(records, true_category_i, target)
    assert Path(out) == expected_jsonl
    payload = json.loads(expected_jsonl.read_text().splitlines()[-1])
    assert payload["category_i_findings"] == true_category_i
    assert payload["demoted_to_risk_gate"] == []
    assert payload["category_i_findings"][0]["top_gate"] == config_gate
    assert payload["category_i_findings"][0]["gates"] == hard["gates"]
    assert payload["category_i_findings"][0]["detail"] == hard["detail"]

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls))

    assert mod.send_hard_telegram_alert(true_category_i, target) is True
    assert len(calls) == 1
    alert_type, subject_id, severity, text, kwargs = calls[0]
    assert alert_type == "post_market_audit_signal_parity_hard"
    assert subject_id == target.isoformat()
    assert severity == "CRITICAL"
    assert kwargs == {
        "source": "scripts/post_market_audit.py", "parse_mode": None, "timeout": 15,
    }
    assert f"Strategy {sid}: live engine missed 3 signal(s)" in text
    assert f"Loud firm-floor config failure `{config_gate}`" in text
    assert "record top_gate remains `firm_floor_stale_snapshot`" in text
    assert "firm-floor markers are not permitted entry stops" in text


def _compute_1308_record(mod, emitted, executed, rejections=1, gates=None):
    log_info = {
        "signal_emit_by_strategy": {407: emitted},
        "suppression_gates_by_strategy": {407: gates or {}},
        "order_rejected_by_strategy": {407: rejections},
        "order_rejected_reasons_by_strategy": {407: ["Failed to quote instrument MNQ SEP26"]},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        return mod.compute_signal_parity(
            [_strategy_tuple(407, "MNQ.v.0")], _pos_map_with(407, executed),
            log_info, set(), date(2026, 7, 28), False,
        )[0]


def test_1308_parse_executor_logs_attributes_rejection(monkeypatch):
    mod = load_post_market_audit_module()
    fixture = (
        "2026-07-28 14:00:07,590 ERROR src.live.executor: order_rejected: "
        "strategy_id=407 instrument=MNQ.v.0 error=Failed to quote instrument MNQ SEP26\n"
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)
    patterns = mod.parse_executor_logs("2026-07-28", target_date=date(2026, 7, 28))
    assert patterns["order_rejected_by_strategy"][407] == 1
    assert "Failed to quote instrument MNQ SEP26" in patterns["order_rejected_reasons_by_strategy"][407]
    assert patterns["order_rejected"] == [fixture.strip()]


def test_1308_parse_executor_logs_rejection_parse_miss_is_loud(monkeypatch, capsys):
    mod = load_post_market_audit_module()
    _patch_journalctl_fixture(monkeypatch, mod, "ERROR order_rejected: error=quote failure\n")
    patterns = mod.parse_executor_logs("2026-07-28", target_date=date(2026, 7, 28))
    assert "order_rejected_parse_miss" in capsys.readouterr().err
    assert not patterns["order_rejected_by_strategy"]


def test_1308_persisted_rejection_fills_missing_journal_evidence():
    mod = load_post_market_audit_module()
    log_info = {
        "order_rejected_by_strategy": {},
        "order_rejected_reasons_by_strategy": {},
    }
    mod.merge_persisted_order_rejections(
        log_info,
        [(407, "Rejected", "You're not allowed to place orders", None,
          None, None, None, None, None, "decision-a", True)],
    )
    assert log_info["order_rejected_by_strategy"][407] == 1
    assert log_info["order_rejected_reasons_by_strategy"][407] == [
        "You're not allowed to place orders"
    ]


def test_1308_persisted_and_journal_rejection_are_not_double_counted():
    mod = load_post_market_audit_module()
    log_info = {
        "order_rejected_by_strategy": {407: 1},
        "order_rejected_reasons_by_strategy": {407: ["journal rejection"]},
    }
    mod.merge_persisted_order_rejections(
        log_info,
        [(407, "Rejected", "persisted rejection", None,
          None, None, None, None, None, "decision-a", True),
         (407, "Rejected", "persisted rejection", None,
          None, None, None, None, None, "decision-b", True)],
    )
    assert log_info["order_rejected_by_strategy"][407] == 2
    assert log_info["order_rejected_reasons_by_strategy"][407] == [
        "journal rejection", "persisted rejection"
    ]


def test_2004_rejected_retry_that_later_filled_cannot_cover_emitted_gap():
    mod = load_post_market_audit_module()
    log_info = {
        "order_rejected_by_strategy": {},
        "order_rejected_reasons_by_strategy": {},
    }
    mod.merge_persisted_order_rejections(log_info, [
        (407, "Rejected", "transient quote", None,
         None, None, None, None, None, "decision-a", False),
        (407, "Filled", None, None,
         None, None, None, None, None, "decision-a", False),
    ])
    assert not log_info["order_rejected_by_strategy"]
    assert not log_info["order_rejected_reasons_by_strategy"]


def test_1308_persisted_rejection_only_demotes_emitted_gap_not_expected_gap():
    mod = load_post_market_audit_module()
    log_info = {
        "signal_emit_by_strategy": {407: 5},
        "suppression_gates_by_strategy": {407: {}},
        "order_rejected_by_strategy": {},
        "order_rejected_reasons_by_strategy": {},
    }
    mod.merge_persisted_order_rejections(
        log_info,
        [(407, "Rejected", "You're not allowed to place orders", None,
          None, None, None, None, None, "decision-a", True)],
    )
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(407, "MNQ.v.0")], _pos_map_with(407, 4),
            log_info, set(), date(2026, 7, 28), True, {407: 7},
        )[0]
    assert record["emitted_but_not_executed"] == 1
    assert record["expected_but_not_emitted"] == 2
    # The actual rejection remains emitted-gap attribution only; it cannot
    # explain the separate expected gap or demote either Category-I finding.
    assert record["emitted_gap_broker_rejected"] is True
    assert record["expected_gap_explainable"] is False


def test_2004_route_halt_markers_cover_exact_unemitted_bars():
    mod = load_post_market_audit_module()
    sid = 803
    strategy = (sid, "orb", "MYM.v.0", '{"base_timeframe":"15m"}', "SimCT-Bulenox-1")
    entries = [
        {"time": datetime(2026, 9, 22, 14, 15), "action": "Sell"},
        {"time": datetime(2026, 9, 22, 15, 30), "action": "Sell"},
    ]
    log_info = {
        "entry_gate_block_markers_by_strategy": {sid: [
            (datetime(2026, 9, 22, 14, 30, 5), "copy_episode_route_halted"),
            (datetime(2026, 9, 22, 15, 45, 5), "copy_episode_route_halted"),
        ]},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [strategy], {}, log_info, set(), date(2026, 9, 22), True,
            {sid: 2}, {sid: entries},
        )[0]
    assert record["expected_but_not_emitted_raw"] == 2
    assert record["expected_but_not_emitted"] == 0
    assert record["entry_gate_expected_misses"] == {"copy_episode_route_halted": 2}
    lines, findings = mod.render_signal_parity([record])
    assert any("copy_episode_route_halted=2" in line for line in lines)
    assert not findings


def test_2004_gate_attribution_keeps_uncovered_expected_gap():
    mod = load_post_market_audit_module()
    sid = 1264
    strategy = (sid, "micro_scalp", "MGC.v.0", '{"base_timeframe":"5m"}', "SimCT-Goat-1")
    entries = [
        {"time": datetime(2026, 9, 22, 13, 30), "action": "Buy"},
        {"time": datetime(2026, 9, 22, 13, 40), "action": "Buy"},
        {"time": datetime(2026, 9, 22, 16, 0), "action": "Sell"},
    ]
    log_info = {
        "signal_emit_by_strategy": {sid: 1},
        "signal_emit_bar_events_by_strategy": {
            sid: {(datetime(2026, 9, 22, 13, 30), "Buy")}
        },
        "entry_gate_block_markers_by_strategy": {sid: [
            (datetime(2026, 9, 22, 13, 35, 5), "orphan_quarantined"),
            (datetime(2026, 9, 22, 13, 45, 5), "orphan_quarantined"),
        ]},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [strategy], {}, log_info, set(), date(2026, 9, 22), True,
            {sid: 3}, {sid: entries},
        )[0]
    assert record["expected_but_not_emitted_raw"] == 2
    assert record["entry_gate_expected_misses"] == {"orphan_quarantined": 1}
    assert record["expected_but_not_emitted"] == 1
    _, findings = mod.render_signal_parity([record])
    assert any(f.get("subkind") == "expected_but_not_emitted" for f in findings)


def test_2004_entry_gate_parser_requires_strategy_reason_and_timestamp(monkeypatch):
    mod = load_post_market_audit_module()
    fixture = (
        "2026-09-22 13:35:05,000 INFO signal_emit: strategy_id=1264 "
        "bar_time=2026-09-22 13:30:00 action=Buy lookback=2\n"
        "2026-09-22 14:30:05,000 INFO entry_gate_blocked: "
        "strategy_id=803 reason=copy_episode_route_halted\n"
        "2026-09-22 14:30:06,000 INFO entry_gate_blocked: "
        "strategy_id=803 reason=copy_episode_topology_unverified\n"
        "malformed entry_gate_blocked: strategy_id=803 reason=warmup_position\n"
    )
    _patch_journalctl_fixture(monkeypatch, mod, fixture)
    parsed = mod.parse_executor_logs("2026-09-22", target_date=date(2026, 9, 22))
    assert parsed["entry_gate_block_markers_by_strategy"][803] == [
        (datetime(2026, 9, 22, 14, 30, 5), "copy_episode_route_halted"),
        (datetime(2026, 9, 22, 14, 30, 6), "copy_episode_topology_unverified"),
    ]
    assert parsed["signal_emit_bar_events_by_strategy"][1264] == {
        (datetime(2026, 9, 22, 13, 30), "Buy")
    }


def test_2004_loud_topology_gate_cannot_hide_expected_gap():
    mod = load_post_market_audit_module()
    sid = 803
    strategy = (sid, "orb", "MYM.v.0", '{"base_timeframe":"15m"}', "SimCT-Bulenox-1")
    entries = [{"time": datetime(2026, 9, 22, 14, 15), "action": "Sell"}]
    log_info = {"entry_gate_block_markers_by_strategy": {sid: [
        (datetime(2026, 9, 22, 14, 30, 5), "copy_episode_topology_unverified"),
    ]}}
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [strategy], {}, log_info, set(), date(2026, 9, 22), True,
            {sid: 1}, {sid: entries},
        )[0]
    assert record["entry_gate_expected_misses"] == {}
    assert record["expected_but_not_emitted"] == 1


def test_2004_direction_mismatch_cannot_be_counted_as_gate_miss():
    mod = load_post_market_audit_module()
    sid = 803
    strategy = (sid, "orb", "MYM.v.0", '{"base_timeframe":"15m"}', "SimCT-Bulenox-1")
    entries = [
        {"time": datetime(2026, 9, 22, 14, 15), "action": "Sell"},
        {"time": datetime(2026, 9, 22, 15, 30), "action": "Sell"},
    ]
    log_info = {
        "signal_emit_by_strategy": {sid: 1},
        "signal_emit_bar_events_by_strategy": {sid: {
            (datetime(2026, 9, 22, 14, 15), "Buy"),
        }},
        "entry_gate_block_markers_by_strategy": {sid: [
            (datetime(2026, 9, 22, 14, 30, 5), "copy_episode_route_halted"),
        ]},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [strategy], {}, log_info, set(), date(2026, 9, 22), True,
            {sid: 2}, {sid: entries},
        )[0]
    assert record["entry_gate_expected_misses"] == {}
    assert record["expected_but_not_emitted"] == 1


@pytest.mark.parametrize("base_tf,labels,marker", [
    ("1m", [datetime(2026, 9, 22, 10, 0), datetime(2026, 9, 22, 10, 1)],
     datetime(2026, 9, 22, 10, 2, 5)),
    ("2m", [datetime(2026, 9, 22, 10, 0), datetime(2026, 9, 22, 10, 2)],
     datetime(2026, 9, 22, 10, 4)),
])
def test_2004_one_gate_marker_cannot_cover_adjacent_bars(base_tf, labels, marker):
    mod = load_post_market_audit_module()
    entries = [{"time": label, "action": "Buy"} for label in labels]
    misses = mod._entry_gate_expected_misses(
        entries, set(), [(marker, "orphan_quarantined")], base_tf,
    )
    assert misses == {"orphan_quarantined": 1}


def test_1308_compute_fully_covered_rejection_preserves_gate_fields():
    r = _compute_1308_record(load_post_market_audit_module(), 5, 4)
    assert r["emitted_but_not_executed"] == 1
    assert r["broker_rejections"] == 1
    assert r["emitted_gap_broker_rejected"] is True
    assert r["explainable"] is False
    assert r["emitted_gap_explainable"] is False


def test_1308_render_fully_covered_rejection_stays_loud_with_attribution():
    mod = load_post_market_audit_module()
    lines, findings = mod.render_signal_parity([_compute_1308_record(mod, 5, 4)])
    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert len(hard) == 1
    assert hard[0]["subkind"] == "emitted_but_not_executed"
    assert "Broker rejected 1 order(s): Failed to quote instrument MNQ SEP26." in hard[0]["detail"]
    assert "#1308 broker-rejection attribution" in "\n".join(lines)
    assert any("id=407" in line and "Failed to quote instrument MNQ SEP26" in line for line in lines)


def test_1308_partial_rejection_cover_remains_category_i():
    mod = load_post_market_audit_module()
    r = _compute_1308_record(mod, 6, 4)
    _lines, findings = mod.render_signal_parity([r])
    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert r["emitted_gap_broker_rejected"] is False
    assert len(hard) == 1
    assert "Broker rejected 1 order(s): Failed to quote instrument MNQ SEP26." in hard[0]["detail"]


def test_1308_loud_config_gate_prevents_rejection_demotion():
    mod = load_post_market_audit_module()
    config_gate = next(iter(mod.FIRM_FLOOR_LOUD_CONFIG_GATES))
    r = _compute_1308_record(mod, 5, 4, gates={config_gate: 1})
    _lines, findings = mod.render_signal_parity([r])
    # A real broker rejection remains attributed even when a separate loud
    # policy failure exists; neither path is permitted to demote the finding.
    assert r["emitted_gap_broker_rejected"] is True
    assert any(f["kind"] == "I_SUPPRESSION_DIVERGENCE" for f in findings)


# ────────────────────────────────────────────────────────────────────────
# Issue #1503 — UNKNOWN webhook outcome proven fill-less is a transport
# miss, not a suppression divergence.
#
# Grounded in the real 2026-08-07 session: a CrossTrade webhook outage
# produced `order_outcome_unknown` (#1379 ReadTimeout) for sid 561 (1) and
# sid 755 (2); each was then resolved by `ct_fill_discarded` after the full
# recovery ladder (CT /positions → nt_executions fast-SL pair →
# nt_executions entry-only) found no broker fill. No suppression gate fired,
# so the residual emit gaps reached Category I with top_gate=unknown and the
# #982 filing rule auto-filed tracker #1503.
# ────────────────────────────────────────────────────────────────────────

_UNKNOWN_REASON = "Webhook timed out after 15.0s (ReadTimeout)"

# Verbatim shape of the 2026-08-07 markers (journalctl `-o short-iso` strips
# the syslog prefix the parser's timestamp regex skips).
_1503_FIXTURE = (
    "2026-08-07 14:02:11,397 CRITICAL src.live.executor: order_outcome_unknown: "
    "strategy_id=755 instrument=PL.v.0 error=Webhook timed out after 15.0s "
    "(ReadTimeout) — outcome UNKNOWN, order may have reached the broker — NOT a "
    "rejection; registering pending order for fill reconciliation (no resend)\n"
    "2026-08-07 14:04:06,643 INFO src.live.executor: ct_fill_discarded: "
    "strategy_id=755 instrument=PL.v.0 — no CT position after 60s\n"
    "2026-08-07 14:08:07,354 CRITICAL src.live.executor: order_outcome_unknown: "
    "strategy_id=755 instrument=PL.v.0 error=Webhook timed out after 15.0s "
    "(ReadTimeout) — outcome UNKNOWN, order may have reached the broker — NOT a "
    "rejection; registering pending order for fill reconciliation (no resend)\n"
    "2026-08-07 14:09:35,717 INFO src.live.executor: ct_fill_discarded: "
    "strategy_id=755 instrument=PL.v.0 — no CT position after 60s\n"
)


def _ev(hh, mm, ss=0):
    return datetime(2026, 8, 7, hh, mm, ss)


def _compute_1503_record(
    mod,
    emitted,
    executed,
    *,
    sid=755,
    unknowns=None,
    discards=None,
    gates=None,
):
    """Build one parity record with #1503 transport evidence attached."""
    log_info = {
        "signal_emit_by_strategy": {sid: emitted},
        "suppression_gates_by_strategy": {sid: gates or {}},
        "order_outcome_unknown_events_by_strategy": {
            sid: [(ts, _UNKNOWN_REASON) for ts in (unknowns or [])]
        },
        "ct_fill_discarded_events_by_strategy": {sid: list(discards or [])},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        return mod.compute_signal_parity(
            [_strategy_tuple(sid, "PL.v.0")], _pos_map_with(sid, executed),
            log_info, set(), date(2026, 8, 7), False,
        )[0]


def _sid_755_covered(mod, emitted=5, executed=3):
    """The real 2026-08-07 sid-755 shape: 5 emitted, 3 filled, 2 proven fill-less."""
    return _compute_1503_record(
        mod, emitted, executed,
        unknowns=[_ev(14, 2, 11), _ev(14, 8, 7)],
        discards=[_ev(14, 4, 6), _ev(14, 9, 35)],
    )


def test_1503_parse_executor_logs_pairs_unknown_outcome_with_discard(monkeypatch):
    mod = load_post_market_audit_module()
    _patch_journalctl_fixture(monkeypatch, mod, _1503_FIXTURE)
    patterns = mod.parse_executor_logs("2026-08-07", target_date=date(2026, 8, 7))

    unknowns = patterns["order_outcome_unknown_events_by_strategy"][755]
    discards = patterns["ct_fill_discarded_events_by_strategy"][755]
    assert [ts for ts, _ in unknowns] == [_ev(14, 2, 11), _ev(14, 8, 7)]
    assert [r for _, r in unknowns] == [_UNKNOWN_REASON, _UNKNOWN_REASON]
    assert discards == [_ev(14, 4, 6), _ev(14, 9, 35)]
    # The pre-#1503 aggregate counter must keep working.
    assert patterns["ct_fill_discarded"] == 2
    # An UNKNOWN outcome is NOT a rejection (#1379) — it must not leak into
    # the #1308 broker-rejection lane.
    assert not patterns["order_rejected_by_strategy"]


def test_1503_unknown_outcome_parse_miss_is_loud(monkeypatch, capsys):
    mod = load_post_market_audit_module()
    _patch_journalctl_fixture(
        monkeypatch, mod,
        "CRITICAL src.live.executor: order_outcome_unknown: error=timeout\n",
    )
    patterns = mod.parse_executor_logs("2026-08-07", target_date=date(2026, 8, 7))
    assert "order_outcome_unknown_parse_miss" in capsys.readouterr().err
    assert not patterns["order_outcome_unknown_events_by_strategy"]


def test_1503_ct_fill_discarded_parse_miss_is_loud(monkeypatch, capsys):
    """A timeless discard cannot be paired — surface it, never bank a zero."""
    mod = load_post_market_audit_module()
    _patch_journalctl_fixture(
        monkeypatch, mod,
        "INFO src.live.executor: ct_fill_discarded: instrument=PL.v.0 — no CT position after 60s\n",
    )
    patterns = mod.parse_executor_logs("2026-08-07", target_date=date(2026, 8, 7))
    assert "ct_fill_discarded_parse_miss" in capsys.readouterr().err
    assert not patterns["ct_fill_discarded_events_by_strategy"]
    assert patterns["ct_fill_discarded"] == 1  # aggregate counter still fires


def test_1503_compute_fully_covered_preserves_gap_and_gate_fields():
    r = _sid_755_covered(load_post_market_audit_module())
    assert r["emitted_but_not_executed"] == 2          # gap number untouched
    assert r["order_outcome_unknown"] == 2
    assert r["order_outcome_unknown_discarded"] == 2
    assert r["emitted_gap_outcome_unknown"] is True
    assert r["explainable"] is False                   # gate lane untouched
    assert r["emitted_gap_explainable"] is False


def test_1503_render_fully_covered_demotes_with_attribution():
    mod = load_post_market_audit_module()
    lines, findings = mod.render_signal_parity([_sid_755_covered(mod)])
    assert not any(f["kind"] == "I_SUPPRESSION_DIVERGENCE" for f in findings)
    attribution = [line for line in lines if "#1503 unknown-outcome attribution" in line]
    assert len(attribution) == 1
    assert "id=755" in attribution[0]
    assert "emit_gap=2" in attribution[0]
    assert "proven-no-fill=2" in attribution[0]
    assert _UNKNOWN_REASON in attribution[0]
    assert "fully-covered gap demoted from Category I" in attribution[0]
    # The demoted row must stay visible in the per-strategy table.
    assert any("[unknown-outcome]" in line for line in lines)


def test_1503_sid_561_real_session_shape_demotes():
    """2026-08-07 sid 561: 2 emitted, 1 filled, 1 UNKNOWN proven fill-less."""
    mod = load_post_market_audit_module()
    r = _compute_1503_record(
        mod, 2, 1, sid=561, unknowns=[_ev(14, 2, 26)], discards=[_ev(14, 4, 26)],
    )
    _lines, findings = mod.render_signal_parity([r])
    assert r["emitted_but_not_executed"] == 1
    assert r["order_outcome_unknown_discarded"] == 1
    assert not any(f["kind"] == "I_SUPPRESSION_DIVERGENCE" for f in findings)


def test_1503_partial_cover_remains_category_i():
    """One proven fill-less order cannot explain a gap of two."""
    mod = load_post_market_audit_module()
    r = _compute_1503_record(
        mod, 5, 3, unknowns=[_ev(14, 2, 11)], discards=[_ev(14, 4, 6)],
    )
    lines, findings = mod.render_signal_parity([r])
    hard = [f for f in findings if f["kind"] == "I_SUPPRESSION_DIVERGENCE"]
    assert r["emitted_gap_outcome_unknown"] is False
    assert len(hard) == 1
    assert "1 order(s) returned an UNKNOWN webhook outcome" in hard[0]["detail"]
    assert "1 proven fill-less" in hard[0]["detail"]
    assert any("partial coverage; Category I remains eligible" in line for line in lines)


def test_1503_loud_config_gate_prevents_demotion():
    mod = load_post_market_audit_module()
    config_gate = next(iter(mod.FIRM_FLOOR_LOUD_CONFIG_GATES))
    r = _sid_755_covered(mod)
    r_gated = _compute_1503_record(
        mod, 5, 3,
        unknowns=[_ev(14, 2, 11), _ev(14, 8, 7)],
        discards=[_ev(14, 4, 6), _ev(14, 9, 35)],
        gates={config_gate: 1},
    )
    assert r["emitted_gap_outcome_unknown"] is True
    assert r_gated["emitted_gap_outcome_unknown"] is False
    _lines, findings = mod.render_signal_parity([r_gated])
    assert any(f["kind"] == "I_SUPPRESSION_DIVERGENCE" for f in findings)


# ── Anti-masking: what must STILL reach Category I ──────────────────────


def test_1503_unpaired_discard_never_attributes():
    """CT acked, NT silently refused (V4.1.16 phantom class) — a discard with
    no preceding UNKNOWN outcome is a REAL divergence and must keep filing."""
    mod = load_post_market_audit_module()
    r = _compute_1503_record(mod, 5, 3, unknowns=[], discards=[_ev(14, 4, 6), _ev(14, 9, 35)])
    _lines, findings = mod.render_signal_parity([r])
    assert r["order_outcome_unknown_discarded"] == 0
    assert r["emitted_gap_outcome_unknown"] is False
    assert any(f["kind"] == "I_SUPPRESSION_DIVERGENCE" for f in findings)


def test_1503_discard_before_its_unknown_never_pairs():
    mod = load_post_market_audit_module()
    r = _compute_1503_record(
        mod, 2, 1, unknowns=[_ev(14, 8, 7)], discards=[_ev(14, 4, 6)],
    )
    assert r["order_outcome_unknown_discarded"] == 0
    assert r["emitted_gap_outcome_unknown"] is False


def test_1503_discard_outside_pairing_window_never_pairs():
    mod = load_post_market_audit_module()
    window = mod.UNKNOWN_OUTCOME_DISCARD_PAIR_WINDOW_SECONDS
    inside = _compute_1503_record(
        mod, 2, 1,
        unknowns=[_ev(14, 2, 11)],
        discards=[_ev(14, 2, 11) + timedelta(seconds=window)],
    )
    outside = _compute_1503_record(
        mod, 2, 1,
        unknowns=[_ev(14, 2, 11)],
        discards=[_ev(14, 2, 11) + timedelta(seconds=window + 1)],
    )
    assert inside["order_outcome_unknown_discarded"] == 1
    assert outside["order_outcome_unknown_discarded"] == 0
    assert outside["emitted_gap_outcome_unknown"] is False


def test_1503_each_discard_is_consumed_at_most_once():
    """Two UNKNOWN outcomes, one discard → only one order is proven fill-less."""
    mod = load_post_market_audit_module()
    r = _compute_1503_record(
        mod, 5, 3,
        unknowns=[_ev(14, 2, 11), _ev(14, 2, 30)],
        discards=[_ev(14, 4, 6)],
    )
    assert r["order_outcome_unknown"] == 2
    assert r["order_outcome_unknown_discarded"] == 1
    assert r["emitted_gap_outcome_unknown"] is False


def test_1503_no_gap_never_synthesises_an_attribution_demotion():
    mod = load_post_market_audit_module()
    r = _compute_1503_record(
        mod, 3, 3, unknowns=[_ev(14, 2, 11)], discards=[_ev(14, 4, 6)],
    )
    assert r["emitted_but_not_executed"] == 0
    assert r["emitted_gap_outcome_unknown"] is False


def test_1503_jsonl_sidecar_carries_the_attribution(tmp_path, monkeypatch):
    mod = load_post_market_audit_module()
    path = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    r = _sid_755_covered(mod)
    _lines, findings = mod.render_signal_parity([r])
    assert mod.write_signal_parity_jsonl([r], findings, date(2026, 8, 7))
    row = json.loads(path.read_text().strip())["signal_parity"][0]
    assert row["order_outcome_unknown"] == 2
    assert row["order_outcome_unknown_discarded"] == 2
    assert row["emitted_gap_outcome_unknown"] is True
    assert row["emitted_but_not_executed"] == 2


# ────────────────────────────────────────────────────────────────────────
# #2022: historical discretionary vetoes remain Category I forensic detail.
# They cannot be spent as a current stop or broker-rejection explanation.
# ────────────────────────────────────────────────────────────────────────


def test_2022_same_day_historical_veto_reaches_emitted_and_expected_jsonl_telegram(
    tmp_path, monkeypatch
):
    mod = load_post_market_audit_module()
    sid = 20221
    vetoes = {
        "firm_floor_snapshot_breaker": 15,
        "max_drawdown_circuit_breaker": 1,
    }
    log_info = {
        "signal_emit_by_strategy": {sid: 2},
        "suppression_gates_by_strategy": {sid: {}},
        "deprecated_policy_blocks_by_strategy": {sid: vetoes},
        "order_rejected_by_strategy": {sid: 1},
        "order_rejected_reasons_by_strategy": {sid: ["broker receipt"]},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(sid, "NG.v.0")], _pos_map_with(sid, 1), log_info,
            set(), date(2026, 10, 1), True, {sid: 5},
        )[0]

    assert record["emitted_but_not_executed"] == 1
    assert record["expected_but_not_emitted"] == 3
    assert record["historical_policy_vetoes"] == vetoes
    lines, findings = mod.render_signal_parity([record])
    hard = {finding["subkind"]: finding for finding in findings}
    assert set(hard) == {"emitted_but_not_executed", "expected_but_not_emitted"}
    for finding in hard.values():
        assert finding["kind"] == "I_SUPPRESSION_DIVERGENCE"
        assert "firm_floor_snapshot_breaker=15" in finding["detail"]
        assert "max_drawdown_circuit_breaker=1" in finding["detail"]
        assert "historical Ralph policy-veto" in finding["detail"]
        assert "not proof of broker rejection" in finding["detail"]
    assert "Broker rejected 1 order(s): broker receipt." in hard["emitted_but_not_executed"]["detail"]
    assert any("CATEGORY I" in line for line in lines)

    path = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    mod.write_signal_parity_jsonl([record], list(hard.values()), date(2026, 10, 1))
    payload = json.loads(path.read_text().strip())
    assert payload["signal_parity"][0]["historical_policy_vetoes"] == vetoes
    assert payload["category_i_findings"] == list(hard.values())

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []
    monkeypatch.setattr(mod, "notify", _capture_notify(calls))
    assert mod.send_hard_telegram_alert(list(hard.values()), date(2026, 10, 1)) is True
    assert "historical Ralph policy-veto" in calls[0][3]
    assert "not proof of broker rejection" in calls[0][3]


def test_2022_prior_day_historical_maxdd_id_does_not_create_current_parity_detail():
    mod = load_post_market_audit_module()
    sid = 20222
    # A retained historical ID alone represents a prior persisted row. Only the
    # same-day deprecated-policy counter is eligible for current audit detail.
    log_info = {
        "signal_emit_by_strategy": {sid: 0},
        "suppression_gates_by_strategy": {sid: {}},
        "historical_max_drawdown_strategy_ids": {sid},
        "deprecated_policy_blocks_by_strategy": {},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(sid, "NG.v.0")], {}, log_info, set(),
            date(2026, 10, 2), True, {sid: 2},
        )[0]
    _lines, findings = mod.render_signal_parity([record])
    assert record["historical_policy_vetoes"] == {}
    assert len(findings) == 1
    assert "HISTORICAL RALPH POLICY VETO" not in findings[0]["detail"]


def test_2022_historical_maxdd_operator_label_is_not_live_disable_claim():
    mod = load_post_market_audit_module()
    line = mod._format_historical_maxdd_policy_marker_strategies({9, 3})
    assert line.startswith("Historical maxDD policy-marker strategies: [3, 9]")
    assert "diagnostic-only" in line
    assert "not a live disable" in line
    assert "Emergency-disabled" not in line
# Issue #2013 — bounded halt attribution.  These tests use only the supplied
# fixture and a fake SELECT result: no database transport is opened.
# ────────────────────────────────────────────────────────────────────────


def _2013_record(mod, strategy, entries, markers, interval_evidence=None):
    sid = strategy[0]
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        return mod.compute_signal_parity(
            [tuple(strategy)], {},
            {
                "signal_emit_by_strategy": {sid: 0},
                "signal_emit_bar_events_by_strategy": {sid: set()},
                "entry_gate_block_markers_by_strategy": {sid: [tuple(x) for x in markers]},
            },
            set(), date(2026, 9, 23), True,
            {sid: len(entries)}, {sid: entries},
            halt_interval_evidence_by_strategy={sid: interval_evidence or {"intervals": []}},
        )[0]


def test_2013_fixture_exact_baseline_observation_and_legacy_fail_closed(tmp_path, monkeypatch):
    mod = load_post_market_audit_module()
    fixture = json.loads((Path(__file__).parent / "fixtures" / "issue_2013_halt_evidence.json").read_text())
    baseline = fixture["cases"]["route_1308_baseline"]
    legacy = fixture["cases"]["legacy_1311"]

    baseline_record = _2013_record(
        mod, baseline["strategy"], baseline["entries"], baseline["markers"],
    )
    assert baseline_record["entry_gate_expected_misses"] == {"copy_episode_route_halted": 1}
    assert baseline_record["expected_but_not_emitted"] == baseline["expected_residual"]

    class _Rows:
        def __init__(self, row): self.row = row
        def fetchall(self): return [self.row]
    class _Db:
        def execute(self, statement, params):
            assert "SELECT" in str(statement)
            assert "follower_copy_episodes" in str(statement)
            assert params["source_account"] == "SimCT-Bulenox-3"
            return _Rows(fixture["cases"]["route_1308_durable_interval"]["db_row"])

    evidence = mod.load_durable_route_halt_interval_evidence(
        _Db(), tuple(baseline["strategy"]), fixture["audit_cutoff"],
    )
    positive = _2013_record(
        mod, baseline["strategy"], baseline["entries"], baseline["markers"], evidence,
    )
    # A matching current durable row is observed but cannot establish that this
    # strategy stayed bound to this route with containment enabled at later bars.
    assert positive["entry_gate_expected_misses"] == {"copy_episode_route_halted": 1}
    assert positive["expected_but_not_emitted"] == baseline["expected_residual"]
    assert evidence["intervals"] == []
    assert evidence["observed"]["proof_status"] == "observed_candidate_not_applied"
    assert evidence["withholding_reason"] == "historical_route_or_policy_continuity_unproven"

    legacy_record = _2013_record(
        mod, legacy["strategy"], legacy["entries"], legacy["markers"],
        {"intervals": [], "withholding_reason": "legacy_interval_attribution_unavailable: journal identity cannot prove reload/config continuity"},
    )
    assert legacy_record["entry_gate_expected_misses"] == {"copy_leg_halted": 6}
    assert legacy_record["expected_but_not_emitted"] == legacy["expected_residual"]
    assert any(
        receipt.get("withholding_reason") == "legacy_lifecycle_continuity_unproven"
        for receipt in legacy_record["entry_gate_attribution_receipts"]
    )

    path = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    mod.write_signal_parity_jsonl([legacy_record], [], date(2026, 9, 23))
    persisted = json.loads(path.read_text().strip())["signal_parity"][0]
    assert persisted["entry_gate_expected_misses"] == {"copy_leg_halted": 6}
    assert persisted["entry_gate_candidate_misses"] == {"copy_leg_halted": 6}
    assert any(not receipt["applied"] for receipt in persisted["entry_gate_attribution_receipts"])


@pytest.mark.parametrize(("mutation", "expected_reason"), [
    ("current_source", "current_route_identity_mismatch"),
    ("wrong_source", "durable_halt_historical_binding_mismatch"),
    ("wrong_follower", "historical_route_or_policy_continuity_unproven"),
    ("wrong_contract", "durable_halt_historical_binding_mismatch"),
    ("wrong_generation", "durable_halt_historical_binding_mismatch"),
    ("halt_after_close", "durable_halt_activation_lifetime_invalid"),
    ("rearm_at_close", "durable_halt_activation_lifetime_invalid"),
    ("malformed", "durable_halt_evidence_malformed"),
])
def test_2013_durable_reader_fails_closed_for_bad_binding_or_lifetime(mutation, expected_reason):
    mod = load_post_market_audit_module()
    row = [
        "SimCT-Bulenox-3", "BX103090-09", "CL.v.0", "trade", "2026-09-22T19:00:00Z",
        "2026-09-23T03:49:38Z", None, "follower_exited_while_source_open",
        "SimCT-Bulenox-3", "BX103090-09", "CL.v.0", "trade", "2026-09-22T19:00:00Z",
        "follower_early_exit", "follower_exited_while_source_open",
    ]
    if mutation == "current_source": row[0] = "other"
    elif mutation == "wrong_source": row[8] = "other"
    elif mutation == "wrong_follower": row[1] = row[9] = "other"
    elif mutation == "wrong_contract": row[10] = "ES.v.0"
    elif mutation == "wrong_generation": row[11] = "other-trade"
    elif mutation == "halt_after_close": row[5] = "2026-09-24T00:00:00Z"
    elif mutation == "rearm_at_close": row[6] = "2026-09-23T03:49:38Z"
    elif mutation == "malformed": row[5] = "not-a-time"

    class _Rows:
        def fetchall(self): return [row]
    class _Db:
        def execute(self, *_args): return _Rows()
    result = mod.load_durable_route_halt_interval_evidence(
        _Db(), (1308, "bb_squeeze", "CL.v.0", "{}", "SimCT-Bulenox-3"),
        "2026-09-23T21:05:07Z",
    )
    assert result["intervals"] == []
    assert result["withholding_reason"] == expected_reason


def test_2013_reader_error_and_rearm_gap_remain_loud():
    mod = load_post_market_audit_module()

    class _BrokenDb:
        def execute(self, *_args): raise RuntimeError("schema unavailable")

    unavailable = mod.load_durable_route_halt_interval_evidence(
        _BrokenDb(), _strategy_tuple(1308, "CL.v.0"), "2026-09-23T21:05:07Z",
    )
    assert unavailable["intervals"] == []
    assert "unavailable" in unavailable["withholding_reason"]

    # A historical activation that was rearmed before the actionable close
    # cannot be extended through the later marker or an imagined re-halt.
    receipts = mod._entry_gate_bar_attributions(
        [{"time": "2026-09-23T14:00:00Z", "action": "Buy"}], set(),
        [(datetime(2026, 9, 23, 13, 59), "copy_episode_route_halted")], "1m",
        {"intervals": [{
            "reason": "copy_episode_route_halted",
            "start": "2026-09-23T12:00:00Z", "end": "2026-09-23T14:01:00Z",
        }]},
    )
    assert receipts[0]["candidate"] is False
    assert receipts[0]["withholding_reason"] == "historical_route_or_policy_continuity_unproven"


def test_2013_interval_boundaries_and_mixed_exclusions_do_not_overcredit():
    mod = load_post_market_audit_module()
    entries = [
        {"time": "2026-09-23T10:00:00Z", "action": "Buy"},
        {"time": "2026-09-23T10:01:00Z", "action": "Sell"},
        {"time": "2026-09-23T10:02:00Z", "action": "Buy"},
        {"time": "2026-09-23T10:02:00Z", "action": "Sell"},  # duplicate bar
    ]
    evidence = {"intervals": [{
        "reason": "copy_episode_route_halted",
        "start": "2026-09-23T10:01:00Z", "end": "2026-09-23T10:02:00Z",
        "proof_kind": "durable_halt_interval",
    }]}
    # Marker presence and a current durable lifetime do not establish historical
    # route/policy continuity, so neither can widen exact marker coverage.
    record = _2013_record(
        mod, _strategy_tuple(2013, "CL.v.0"), entries,
        [("2026-09-23T09:59:00Z", "copy_episode_route_halted")], evidence,
    )
    assert record["entry_gate_expected_misses"] == {}
    # The duplicate remains loud in the raw BT count; no durable observation can
    # receive an interval credit.
    assert record["expected_but_not_emitted"] == 4
    assert len([r for r in record["entry_gate_attribution_receipts"] if r["bar_label"]]) == 3

    # Even a covering marker cannot hide a residual with incomplete emit identity.
    mixed = mod.compute_signal_parity(
        [_strategy_tuple(2014, "CL.v.0")], {},
        {"signal_emit_by_strategy": {2014: 1}, "signal_emit_bar_events_by_strategy": {2014: set()},
         "entry_gate_block_markers_by_strategy": {2014: [(datetime(2026, 9, 23, 10, 1, 10), "copy_episode_route_halted")]}},
        set(), date(2026, 9, 23), True, {2014: 2}, {2014: entries[:2]},
        halt_interval_evidence_by_strategy={2014: evidence},
    )[0]
    assert mixed["expected_but_not_emitted"] == 1
    assert mixed["entry_gate_expected_misses"] == {}
    assert mixed["entry_gate_candidate_misses"] == {"copy_episode_route_halted": 1}
    assert mixed["entry_gate_attribution_receipts"][0]["withholding_reason"] == "incomplete_emitted_identity"


def test_2013_structured_journal_identity_is_receipted_but_not_interval_proof(monkeypatch):
    mod = load_post_market_audit_module()
    realtime = int(datetime(2026, 9, 23, 14, tzinfo=timezone.utc).timestamp() * 1_000_000)
    structured = json.dumps({
        "MESSAGE": "INFO entry_gate_blocked: strategy_id=1311 reason=copy_leg_halted",
        "__REALTIME_TIMESTAMP": str(realtime),
        "_BOOT_ID": "boot-a", "_PID": "1359254", "_SYSTEMD_INVOCATION_ID": "invoke-a",
    })

    def _fake_run(*_args, **_kwargs):
        class _R:
            returncode = 0
            stdout = structured + "\n"
            stderr = ""
        return _R()

    monkeypatch.setattr("subprocess.run", _fake_run)
    parsed = mod.parse_executor_logs("2026-09-23", target_date=date(2026, 9, 23))
    receipt = parsed["entry_gate_marker_receipts_by_strategy"][1311][0]
    assert receipt["journal_identity"] == {
        "boot_id": "boot-a", "pid": "1359254", "invocation_id": "invoke-a",
    }
    # Identity is retained for audit but does not yield a copy-leg interval.
    assert mod._entry_gate_bar_attributions(
        [{"time": "2026-09-23T14:00:00Z", "action": "Buy"}], set(),
        [(datetime(2026, 9, 23, 13, 59), "copy_leg_halted")], "1m",
        {"intervals": []},
    )[0]["candidate"] is False


def test_2013_sqlalchemy_sqlite_mapping_aliases_clamp_and_observation():
    """Exercise the real Row mapping, not a tuple stand-in (#2013)."""
    sqlalchemy = pytest.importorskip("sqlalchemy")
    engine = sqlalchemy.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(sqlalchemy.text("""
            CREATE TABLE follower_copy_route_halts (
                source_account TEXT, follower_account TEXT, canonical_contract TEXT,
                source_trade_id TEXT, source_entry_at DATETIME, halted_at DATETIME,
                rearmed_at DATETIME, reason TEXT)
        """))
        conn.execute(sqlalchemy.text("""
            CREATE TABLE follower_copy_episodes (
                source_account TEXT, follower_account TEXT, canonical_contract TEXT,
                source_trade_id TEXT, source_entry_at TEXT, state TEXT,
                causal_classification TEXT)
        """))
        params = {
            "source": "SimCT-Bulenox-3", "follower": "BX103090-09",
            "contract": "CL.v.0", "trade": "trade-1", "entry": datetime(2026, 9, 22, 19),
            "halted": datetime(2026, 9, 23, 3, 49, 38), "rearmed": datetime(2026, 9, 23, 20),
        }
        conn.execute(sqlalchemy.text("""
            INSERT INTO follower_copy_route_halts VALUES
            (:source, :follower, :contract, :trade, :entry, :halted, :rearmed,
             'follower_exited_while_source_open')
        """), params)
        conn.execute(sqlalchemy.text("""
            INSERT INTO follower_copy_episodes VALUES
            (:source, :follower, :contract, :trade, :entry, 'follower_early_exit',
             'follower_exited_while_source_open')
        """), params)
        mod = load_post_market_audit_module()
        result = mod.load_durable_route_halt_interval_evidence(
            conn, (1308, "bb_squeeze", "CL.v.0", "{}", "SimCT-Bulenox-3"),
            "2026-09-23T21:05:07Z",
        )
        assert result["intervals"] == []
        assert result["observed"]["route_identity"]["follower_account"] == "BX103090-09"
        # Candidate end is clamped to min(rearm, explicit audit cutoff).
        assert result["observed"]["halt_lifetime"]["end"] == "2026-09-23T20:00:00"
        assert result["observed_as_of"].endswith("+00:00")

        # A real SQL Row with a mismatched episode identity must fail closed;
        # this specifically exercises the explicitly aliased episode columns.
        conn.execute(sqlalchemy.text("UPDATE follower_copy_episodes SET follower_account='other'"))
        negative = mod.load_durable_route_halt_interval_evidence(
            conn, (1308, "bb_squeeze", "CL.v.0", "{}", "SimCT-Bulenox-3"),
            "2026-09-23T21:05:07Z",
        )
        assert negative["intervals"] == []
        assert negative["withholding_reason"] == "durable_halt_historical_binding_unavailable"


def test_2013_exact_marker_differential_and_evidence_gap_rendering(tmp_path, monkeypatch):
    mod = load_post_market_audit_module()
    entries = [
        {"time": "2026-09-23T10:00:00Z", "action": "Buy"},
        {"time": "2026-09-23T10:02:00Z", "action": "Sell"},
    ]
    observation = {
        "intervals": [], "observed_as_of": "2026-09-23T21:05:07+00:00",
        "observed": {"proof_status": "observed_candidate_not_applied", "route_identity": {"follower_account": "F"}},
        "withholding_reason": "historical_route_or_policy_continuity_unproven",
    }
    # Positive exact coverage demotes both bars; removing one exact marker leaves
    # a real residual even with observed durable context.
    exact = _2013_record(mod, _strategy_tuple(20130, "CL.v.0"), entries,
                         [("2026-09-23T10:01:10Z", "copy_episode_route_halted"),
                          ("2026-09-23T10:03:10Z", "copy_episode_route_halted")], observation)
    assert exact["expected_but_not_emitted"] == 0
    partial = _2013_record(mod, _strategy_tuple(20131, "CL.v.0"), entries,
                           [("2026-09-23T10:01:10Z", "copy_episode_route_halted")], observation)
    assert partial["expected_but_not_emitted"] == 1
    unresolved = [r for r in partial["entry_gate_attribution_receipts"] if not r["applied"]][0]
    assert unresolved["withholding_reason"] == "historical_route_or_policy_continuity_unproven"
    assert unresolved["nearest_gate_markers"]["before"] is not None
    lines, findings = mod.render_signal_parity([partial])
    assert any("gate-evidence coverage insufficient" in line for line in lines)
    assert findings[0]["subkind"] == "expected_but_not_emitted"
    assert "Verified protective gate marker" in findings[0]["detail"]

    path = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    mod.write_signal_parity_jsonl([partial], findings, date(2026, 9, 23))
    persisted = json.loads(path.read_text().strip())["signal_parity"][0]
    assert persisted["entry_gate_halt_evidence"]["observed_as_of"].endswith("+00:00")
    assert persisted["entry_gate_attribution_receipts"][1]["observed_halt"]["proof_status"] == "observed_candidate_not_applied"


@pytest.mark.parametrize("emitted_event", [
    (pd.NaT, "Buy"),
    ("not-a-timestamp", "Buy"),
    ("2026-09-23T10:00:00Z",),
])
def test_2013_invalid_emitted_identity_withholds_all_entry_gate_credit(emitted_event):
    """An emitted count without every parsable bar identity cannot pick a BT bar."""
    mod = load_post_market_audit_module()
    sid = 2013
    entries = [
        {"time": "2026-09-23T10:00:00Z", "action": "Buy"},
        {"time": "2026-09-23T10:05:00Z", "action": "Buy"},
    ]
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(sid, "CL.v.0")], {},
            {
                "signal_emit_by_strategy": {sid: 1},
                "signal_emit_bar_events_by_strategy": {sid: [emitted_event]},
                "entry_gate_block_markers_by_strategy": {sid: [
                    (datetime(2026, 9, 23, 10, 1, 10), "copy_episode_route_halted"),
                ]},
            },
            set(), date(2026, 9, 23), True, {sid: 2}, {sid: entries},
        )[0]

    assert record["expected_but_not_emitted_raw"] == 1
    assert record["expected_but_not_emitted"] == 1
    assert record["entry_gate_expected_misses"] == {}
    assert any(
        receipt.get("withholding_reason") == "incomplete_emitted_identity"
        for receipt in record["entry_gate_attribution_receipts"]
    )


def test_2013_valid_emitted_identity_excludes_its_bar_and_allows_exact_other_bar_credit():
    mod = load_post_market_audit_module()
    sid = 2014
    entries = [
        {"time": "2026-09-23T10:00:00Z", "action": "Buy"},
        {"time": "2026-09-23T10:05:00Z", "action": "Buy"},
    ]
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(sid, "CL.v.0")], {},
            {
                "signal_emit_by_strategy": {sid: 1},
                # Label exclusion is action-agnostic: an opposite emitted action
                # still proves this BT bar was emitted, not gate-suppressed.
                "signal_emit_bar_events_by_strategy": {
                    sid: {(datetime(2026, 9, 23, 10, 0), "Sell")}
                },
                "entry_gate_block_markers_by_strategy": {sid: [
                    (datetime(2026, 9, 23, 10, 1, 10), "copy_episode_route_halted"),
                    (datetime(2026, 9, 23, 10, 6, 10), "copy_episode_route_halted"),
                ]},
            },
            set(), date(2026, 9, 23), True, {sid: 2}, {sid: entries},
        )[0]

    assert record["expected_but_not_emitted_raw"] == 1
    assert record["expected_but_not_emitted"] == 0
    assert record["entry_gate_expected_misses"] == {"copy_episode_route_halted": 1}
    assert record["entry_gate_attribution_receipts"][0]["withholding_reason"] == "emitted_bar_excluded"


def test_2013_structured_marker_identity_survives_parse_compute_and_jsonl(tmp_path, monkeypatch):
    mod = load_post_market_audit_module()
    sid = 2015
    realtime = int(datetime(2026, 9, 23, 10, 6, 10, tzinfo=timezone.utc).timestamp() * 1_000_000)
    journal_line = json.dumps({
        "MESSAGE": (
            "INFO entry_gate_blocked: strategy_id=2015 "
            "reason=copy_episode_route_halted"
        ),
        "__REALTIME_TIMESTAMP": str(realtime),
        "_BOOT_ID": "boot-2015", "_PID": "2015", "_SYSTEMD_INVOCATION_ID": "invoke-2015",
    })
    other_strategy_line = json.dumps({
        "MESSAGE": (
            "INFO entry_gate_blocked: strategy_id=2016 "
            "reason=copy_episode_route_halted"
        ),
        "__REALTIME_TIMESTAMP": str(realtime),
        "_BOOT_ID": "boot-2016", "_PID": "2016", "_SYSTEMD_INVOCATION_ID": "invoke-2016",
    })

    def _fake_run(*_args, **_kwargs):
        class _Result:
            returncode = 0
            stdout = journal_line + "\n" + other_strategy_line + "\n"
            stderr = ""
        return _Result()

    monkeypatch.setattr("subprocess.run", _fake_run)
    parsed = mod.parse_executor_logs("2026-09-23", target_date=date(2026, 9, 23))
    entries = [
        {"time": "2026-09-23T10:00:00Z", "action": "Buy"},
        {"time": "2026-09-23T10:05:00Z", "action": "Buy"},
    ]
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        record = mod.compute_signal_parity(
            [_strategy_tuple(sid, "CL.v.0")], {},
            {
                **parsed,
                "signal_emit_by_strategy": {sid: 1},
                "signal_emit_bar_events_by_strategy": {
                    sid: {(datetime(2026, 9, 23, 10, 0), "Buy")}
                },
            },
            set(), date(2026, 9, 23), True, {sid: 2}, {sid: entries},
        )[0]
    assert record["expected_but_not_emitted"] == 0

    path = _redirect_signal_parity_jsonl(tmp_path, monkeypatch)
    assert mod.write_signal_parity_jsonl([record], [], date(2026, 9, 23))
    persisted = json.loads(path.read_text().strip())["signal_parity"][0]
    receipt = next(
        item for item in persisted["entry_gate_attribution_receipts"]
        if item["bar_label"] == "2026-09-23T10:05:00"
    )
    assert receipt["entry_gate_marker_receipts"]["exact"] == [{
        "marker_at": "2026-09-23T10:06:10",
        "reason": "copy_episode_route_halted",
        "journal_identity": {
            "boot_id": "boot-2015", "pid": "2015", "invocation_id": "invoke-2015",
        },
    }]
    assert persisted["expected_but_not_emitted"] == 0
    assert persisted["expected_but_not_emitted_raw"] == 1


@pytest.mark.parametrize("cutoff", ["2026-09-23T21:05:07", pd.NaT, 123])
def test_2013_reader_rejects_naive_nat_and_wrong_type_cutoff(cutoff):
    mod = load_post_market_audit_module()
    result = mod.load_durable_route_halt_interval_evidence(
        object(), (1308, "bb_squeeze", "CL.v.0", "{}", "SimCT-Bulenox-3"), cutoff,
    )
    assert result["intervals"] == []
    assert result["withholding_reason"] == "durable_halt_identity_or_cutoff_unavailable"
