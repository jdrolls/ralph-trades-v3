"""Offline analytical tests for the equity-path historical audit CLI."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest


SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "audit_equity_path_scores.py"
SPECIFICATION = importlib.util.spec_from_file_location("audit_equity_path_scores", SCRIPT_PATH)
assert SPECIFICATION is not None and SPECIFICATION.loader is not None
AUDIT = importlib.util.module_from_spec(SPECIFICATION)
sys.modules[SPECIFICATION.name] = AUDIT
SPECIFICATION.loader.exec_module(AUDIT)


def _bars(highs: list[float] | None = None, lows: list[float] | None = None) -> list[dict[str, object]]:
    high_values = highs or [102.0, 104.0, 104.0]
    low_values = lows or [99.0, 98.0, 102.0]
    return [
        {"timestamp": f"2026-01-01T00:0{index}:00Z", "open": 100.0 + index, "high": high,
         "low": low, "close": 101.0 + index, "volume": 1}
        for index, (high, low) in enumerate(zip(high_values, low_values, strict=True))
    ]


def _trade(candidate_id: str, mode: str, profit: float = 148.45, exit_price: float = 103.0, reason: str = "SESSION_CLOSE") -> dict[str, object]:
    return {
        "candidate_id": candidate_id,
        "mode": mode,
        "instrument_id": "ES.v.0",
        "strategy_type_id": "trend",
        "parameters": {"sl_ticks": 10, "tp_ticks": 20, "contract_size": 2},
        "trades": [{"EntryTime": "2026-01-01T00:00:00Z", "ExitTime": "2026-01-01T00:02:00Z",
                    "CloseTime": "2026-01-01T00:02:00Z", "Direction": "Long", "EntryPrice": 100.0,
                    "ExitPrice": exit_price, "Profit": profit, "ExitReason": reason}],
    }


def _export(candidates: list[dict[str, object]], bars: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "schema_version": 1,
        "source": "read-only historical export",
        "capital_denominator": 50000,
        "window_start": "2026-01-01T00:00:00Z",
        "window_end": "2026-01-01T00:03:00Z",
        "instruments": {"ES.v.0": {"symbol": "ES", "tick_size": 0.25, "point_value": 50}},
        "bars": {"ES.v.0": bars or _bars()},
        "candidates": candidates,
    }


def _audit(payload: dict[str, object]) -> dict[str, object]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return AUDIT.audit_export(payload, hashlib.sha256(raw).hexdigest())


def _baseline_fixture(tmp_path: Path) -> Path:
    source = '''import numpy as np

def run_eval_sim_batch(profits, dates, mae, starts, balance, target, trail, drawdown_type, daily_loss_limit):
    success = np.asarray([1.0 if profits[index] >= target else 0.0 for index in starts])
    return success, np.ones(len(starts)), profits[starts]

def run_pa_sim_batch(profits, dates, mae, starts, balance, trail, safety, maximum_ratio, start_ratio, consistency, qualifying, minimum, drawdown_type, daily_loss_limit):
    survived = np.ones(len(starts))
    return survived, np.zeros(len(starts)), np.abs(profits[starts]), np.zeros(len(starts))

def score_for_eval(result, market_edge):
    return result["pass_rate_90d"] * 100.0

def score_for_pa(result):
    return result["avg_total_extracted"]
'''
    path = tmp_path / "trusted_old_apex.py"
    path.write_text(source, encoding="utf-8")
    return path


def test_positive_path_is_eligible_and_exact_input_digest():
    payload = _export([_trade("positive", "eval")])
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    report = AUDIT.audit_export(payload, hashlib.sha256(raw).hexdigest())

    candidate = report["candidates"][0]
    assert report["input_sha256"] == hashlib.sha256(raw).hexdigest()
    assert candidate["eligible"] is True
    assert candidate["corrected"]["account_metrics"]["drawdown_type"] == "eod"
    assert candidate["source_counts"] == {"trades": 1, "bars": 3, "inferred_cost_trades": 1}


def test_both_touch_terminal_bar_is_explicitly_ambiguous():
    bars = _bars([102.0, 104.0, 105.0], [99.0, 98.0, 97.0])
    payload = _export([_trade("ambiguous", "eval", 248.45, 105.0, "TP")], bars)

    candidate = _audit(payload)["candidates"][0]
    assert candidate["eligible"] is False
    assert candidate["ambiguity_count"] == 1
    assert "ambiguous" in candidate["failure_reasons"][0]


@pytest.mark.parametrize(
    ("candidate", "bars"),
    [
        (_trade("negative-cost", "eval", 200.0, 103.0), _bars()),
        (_trade("missing-bars", "eval"), _bars()[:2]),
    ],
)
def test_malformed_cost_or_missing_bar_coverage_is_ineligible(candidate, bars):
    result = _audit(_export([candidate], bars))["candidates"][0]
    assert result["eligible"] is False
    assert result["failure_reasons"]


def test_baseline_hash_and_mode_rankings_are_isolated(tmp_path: Path):
    baseline_path = _baseline_fixture(tmp_path)
    baseline, baseline_info = AUDIT._load_baseline(str(baseline_path), "a" * 40)
    payload = _export([_trade("eval-only", "eval"), _trade("pa-only", "PA")])
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    report = AUDIT.audit_export(payload, hashlib.sha256(raw).hexdigest(), baseline, baseline_info)

    expected_hash = hashlib.sha256(baseline_path.read_bytes()).hexdigest()
    assert report["baseline"]["source_sha256"] == expected_hash
    assert report["comparison_complete"] is True
    evaluations, pa_candidates = report["candidates"]
    assert evaluations["legacy_comparison"]["old_rank"] == evaluations["legacy_comparison"]["new_rank"] == 1
    assert pa_candidates["legacy_comparison"]["old_rank"] == pa_candidates["legacy_comparison"]["new_rank"] == 1


def test_no_baseline_does_not_fabricate_comparison_or_ranks():
    report = _audit(_export([_trade("no-baseline", "PA")]))
    candidate = report["candidates"][0]

    assert candidate["legacy_comparison"]["available"] is False
    assert "old_rank" not in candidate["legacy_comparison"]
    assert report["ranking_changed"] is None
    assert report["comparison_complete"] is False


def test_exchange_closure_outside_held_trade_is_accepted():
    bars = _bars() + [{"timestamp": "2026-01-04T00:00:00Z", "open": 100.0, "high": 101.0,
                       "low": 99.0, "close": 100.0, "volume": 1}]
    payload = _export([_trade("closure", "eval")], bars)
    payload["window_end"] = "2026-01-04T00:01:00Z"

    assert _audit(payload)["candidates"][0]["eligible"] is True


def test_missing_minute_during_held_trade_is_rejected():
    bars = [_bars()[0], _bars()[2]]
    result = _audit(_export([_trade("held-gap", "eval")], bars))["candidates"][0]

    assert result["eligible"] is False
    assert "missing during a held trade" in result["failure_reasons"][0]


def test_terminal_data_end_extrema_contribute_gross_mae_without_cost_duplication():
    bars = _bars([102.0, 104.0, 104.0], [99.0, 98.0, 90.0])
    trade = _trade("terminal", "eval", reason="DATA_END")
    trade["parameters"] = {"sl_ticks": 100, "tp_ticks": 100, "contract_size": 2}
    trade_record = trade["trades"][0]

    path = AUDIT._trade_path(trade_record | {"_parameters": trade["parameters"]},
                             AUDIT._validate_bars(bars, AUDIT._timestamp("2026-01-01T00:00:00Z", "start"),
                                                  AUDIT._timestamp("2026-01-01T00:03:00Z", "end")), 0.25, 50.0)

    assert path.mae == pytest.approx(500.0)
    assert path.mae != pytest.approx(501.55)


def test_adverse_recorded_stop_fill_is_eligible():
    bars = _bars([102.0, 104.0, 103.0], [99.0, 98.0, 97.0])
    result = _audit(_export([_trade("adverse-stop", "eval", -151.55, 97.0, "SL")], bars))["candidates"][0]

    assert result["eligible"] is True


def test_selected_drawdown_type_applies_to_eval_and_pa_and_ignores_metadata_contract_size():
    evaluation = _trade("eval", "eval")
    first = _trade("pa-one", "PA")
    second = _trade("pa-many", "PA")
    second["parameters"] = {"sl_ticks": 10, "tp_ticks": 20, "contract_size": 99}
    payload = _export([evaluation, first, second])

    eod_report = AUDIT.audit_export(payload, "a" * 64, drawdown_type="eod")
    intraday_report = AUDIT.audit_export(payload, "a" * 64, drawdown_type="intraday")

    assert [item["corrected"]["account_metrics"]["drawdown_type"] for item in eod_report["candidates"]] == ["eod", "eod", "eod"]
    assert [item["corrected"]["account_metrics"]["drawdown_type"] for item in intraday_report["candidates"]] == ["intraday", "intraday", "intraday"]
    assert eod_report["candidates"][1]["corrected"]["account_metrics"] == eod_report["candidates"][2]["corrected"]["account_metrics"]
    assert eod_report["trade_basis_contract_size"] == 1.0


def test_optional_baseline_transaction_costs_are_exact_and_nonzero(tmp_path: Path):
    source = '''import numpy as np

def run_eval_sim_batch(profits, dates, mae, starts, balance, target, trail, drawdown_type, daily_loss_limit, transaction_costs=None):
    assert transaction_costs is not None
    assert transaction_costs.shape == (1,)
    assert transaction_costs[0] > 0.0
    assert np.allclose(transaction_costs, np.asarray([1.55]), rtol=0.0, atol=1e-10)
    return np.zeros(len(starts)), np.zeros(len(starts)), profits[starts]

def run_pa_sim_batch(profits, dates, mae, starts, balance, trail, safety, maximum_ratio, start_ratio, consistency, qualifying, minimum, drawdown_type, daily_loss_limit, transaction_costs=None):
    return np.ones(len(starts)), np.zeros(len(starts)), profits[starts], np.zeros(len(starts))

def score_for_eval(result, market_edge):
    return result["pass_rate_90d"]

def score_for_pa(result):
    return result["avg_total_extracted"]
'''
    baseline_path = tmp_path / "optional_cost_baseline.py"
    baseline_path.write_text(source, encoding="utf-8")
    baseline, baseline_info = AUDIT._load_baseline(str(baseline_path), "b" * 40)

    report = AUDIT.audit_export(_export([_trade("costs", "eval")]), "b" * 64, baseline, baseline_info)

    assert report["candidates"][0]["legacy_comparison"]["available"] is True


def test_score_change_without_rank_change_is_not_reported_as_ranking_change(tmp_path: Path):
    baseline_path = _baseline_fixture(tmp_path)
    baseline, baseline_info = AUDIT._load_baseline(str(baseline_path), "c" * 40)
    candidate = _trade("score-only", "eval", 3998.45, 180.0, "DATA_END")
    candidate["parameters"] = {"sl_ticks": 1000, "tp_ticks": 1000, "contract_size": 2}
    report = AUDIT.audit_export(_export([candidate], _bars([102.0, 104.0, 180.0], [99.0, 98.0, 102.0])), "c" * 64, baseline, baseline_info)

    assert report["comparison_complete"] is True
    assert report["ranking_changed"] is False
    assert report["ranking_changes"] == []
    assert len(report["changed_comparable_outcomes"]) == 1
