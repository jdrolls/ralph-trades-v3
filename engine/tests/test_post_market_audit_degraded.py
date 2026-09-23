"""Regression tests for post_market_audit degraded-data verdict semantics."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stale_item(strategy_id: int, instr: str = "ES.v.0") -> dict:
    return {
        "id": strategy_id,
        "type": "orb",
        "instr": instr,
        "explanation": (
            "BT_DATA_STALE: last bar 2026-05-11 15:00:00+00:00 "
            "is 5.0h before session close (2026-05-11 20:00:00+00:00)"
        ),
    }


def test_all_data_quality_strategies_downgrades_to_partial() -> None:
    audit = load_post_market_audit_module()
    categories = {"G_DATA_QUALITY": [stale_item(i) for i in range(1, 18)]}

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=17, run_backtests=True)

    assert degraded["degraded"] is True
    assert degraded["severity"] == "all"
    assert degraded["blocked_count"] == 17
    assert degraded["enabled_strategy_count"] == 17
    assert degraded["stale_items"][0]["last_bar"] == "2026-05-11 15:00:00+00:00"
    assert degraded["stale_items"][0]["session_close"] == "2026-05-11 20:00:00+00:00"


def test_most_data_quality_strategies_downgrades_to_partial() -> None:
    audit = load_post_market_audit_module()
    categories = {"G_DATA_QUALITY": [stale_item(i) for i in range(1, 9)]}

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=10, run_backtests=True)

    assert degraded["degraded"] is True
    assert degraded["severity"] == "most"
    assert degraded["coverage_pct"] == 80.0


def test_sparse_data_quality_does_not_downgrade_whole_audit() -> None:
    audit = load_post_market_audit_module()
    categories = {"G_DATA_QUALITY": [stale_item(1), stale_item(2)]}

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=10, run_backtests=True)

    assert degraded["degraded"] is False
    assert degraded["blocked_count"] == 2


def test_log_based_mode_does_not_claim_backtest_degradation() -> None:
    audit = load_post_market_audit_module()
    categories = {"G_DATA_QUALITY": [stale_item(i) for i in range(1, 18)]}

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=17, run_backtests=False)

    assert degraded["degraded"] is False
    assert degraded["blocked_count"] == 0


def test_degraded_output_prints_markers_and_stale_timestamp_table(capsys) -> None:
    audit = load_post_market_audit_module()
    degradation = audit.compute_audit_degradation(
        {"G_DATA_QUALITY": [stale_item(i, instr="NQ.v.0") for i in range(1, 4)]},
        enabled_strategy_count=3,
        run_backtests=True,
    )

    audit.print_audit_degradation(degradation)
    out = capsys.readouterr().out

    assert "AUDIT DEGRADED — BACKTEST SIGNAL-FIDELITY LAYER BLOCKED" in out
    assert "AUDIT_DATA_DEGRADED=true" in out
    assert "AUDIT_VERDICT=PARTIAL" in out
    assert "STALE DAILY-BAR MAX TIMESTAMPS" in out
    assert "2026-05-11 15:00:00+00:00" in out


def test_degraded_recommendation_prevents_false_clean_all_clear() -> None:
    audit = load_post_market_audit_module()
    degradation = audit.compute_audit_degradation(
        {"G_DATA_QUALITY": [stale_item(i) for i in range(1, 18)]},
        enabled_strategy_count=17,
        run_backtests=True,
    )

    rec = audit.audit_degradation_recommendation(degradation)

    assert rec is not None
    assert rec.startswith("AUDIT-DEGRADED:")
    assert "treat this run as PARTIAL" in rec
    assert "No actionable issues found" not in rec


def test_mirror_telemetry_absence_is_counted_separately_from_signal_degradation() -> None:
    audit = load_post_market_audit_module()
    categories = {
        "G_DATA_QUALITY_DEGRADED": [
            {"degraded_cause": "mirror_telemetry_absent"},
            {"degraded_cause": "mirror_telemetry_absent"},
        ],
    }

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=10, run_backtests=True)

    assert degraded["degraded_signal_count"] == 0
    assert degraded["mirror_telemetry_absent_count"] == 2
    assert degraded["enabled_strategy_count"] == 10
    assert degraded["degraded"] is False


def test_mixed_degraded_items_split_signal_and_mirror_telemetry_counts() -> None:
    audit = load_post_market_audit_module()
    categories = {
        "G_DATA_QUALITY_DEGRADED": [
            {"degraded_cause": "mirror_telemetry_absent"},
            {"id": 2},
            {"id": 3},
            {"degraded_cause": "mirror_telemetry_absent"},
        ],
    }

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=10, run_backtests=True)

    assert degraded["degraded_signal_count"] == 2
    assert degraded["mirror_telemetry_absent_count"] == 2
    assert (
        degraded["degraded_signal_count"] + degraded["mirror_telemetry_absent_count"]
        == len(categories["G_DATA_QUALITY_DEGRADED"])
    )


def test_non_telemetry_degraded_items_keep_prior_degradation_semantics() -> None:
    audit = load_post_market_audit_module()
    categories = {"G_DATA_QUALITY_DEGRADED": [{"id": 1}, {"id": 2}]}

    degraded = audit.compute_audit_degradation(categories, enabled_strategy_count=10, run_backtests=True)

    assert degraded == {
        "degraded": False,
        "blocked_count": 0,
        "degraded_signal_count": 2,
        "mirror_telemetry_absent_count": 0,
        "mirror_account_terminal_count": 0,
        "mirror_entry_execution_missing_count": 0,
        "enabled_strategy_count": 10,
        "coverage_pct": 0.0,
        "severity": None,
        "stale_items": [],
    }


def test_mirror_telemetry_absence_prints_copy_trade_line_not_stale_bars(capsys) -> None:
    audit = load_post_market_audit_module()
    degradation = audit.compute_audit_degradation(
        {"G_DATA_QUALITY_DEGRADED": [{"degraded_cause": "mirror_telemetry_absent"}]},
        enabled_strategy_count=10,
        run_backtests=True,
    )

    audit.print_audit_degradation(degradation)
    out = capsys.readouterr().out

    assert "copy-trade parity unverifiable" in out
    assert "mirror execution telemetry absent for the session" in out
    assert "prior-session bars" not in out


def test_mirror_telemetry_absence_recommends_copy_trade_investigation() -> None:
    audit = load_post_market_audit_module()
    degradation = audit.compute_audit_degradation(
        {"G_DATA_QUALITY_DEGRADED": [{"degraded_cause": "mirror_telemetry_absent"}]},
        enabled_strategy_count=10,
        run_backtests=True,
    )

    rec = audit.audit_degradation_recommendation(degradation)

    assert rec is not None
    assert rec.startswith("AUDIT-DEGRADED-COPY-TRADE:")
    assert "follower execution stream is absent" in rec


def test_missing_entry_execution_is_its_own_degradation_bucket_and_forces_partial(capsys) -> None:
    audit = load_post_market_audit_module()
    categories = {
        "G_DATA_QUALITY_DEGRADED": [
            {"degraded_cause": "mirror_entry_execution_missing"},
        ],
    }

    degradation = audit.compute_audit_degradation(
        categories, enabled_strategy_count=10, run_backtests=True,
    )
    assert degradation["degraded_signal_count"] == 0
    assert degradation["mirror_entry_execution_missing_count"] == 1
    audit.print_audit_degradation(degradation)
    output = capsys.readouterr().out
    assert "entry execution telemetry is missing" in output
    assert "AUDIT_COPY_TRADE_ENTRY_EXECUTION_TELEMETRY_DEGRADED=true" in output
    assert "AUDIT_VERDICT=PARTIAL" in output
    assert "today's IBKR bars stale" not in output

    recommendation = audit.audit_degradation_recommendation(degradation)
    assert recommendation is not None
    assert recommendation.startswith("AUDIT-DEGRADED-COPY-TRADE-ENTRY-TELEMETRY:")
    assert "mirror P&L is unattestable" in recommendation


def test_missing_entry_execution_forces_partial_in_log_based_mode(capsys) -> None:
    audit = load_post_market_audit_module()
    degradation = audit.compute_audit_degradation(
        {"G_DATA_QUALITY_DEGRADED": [{"degraded_cause": "mirror_entry_execution_missing"}]},
        enabled_strategy_count=10,
        run_backtests=False,
    )
    audit.print_audit_degradation(degradation)
    output = capsys.readouterr().out
    assert "AUDIT_VERDICT=PARTIAL" in output
