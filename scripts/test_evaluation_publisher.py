"""Hermetic contract tests for the attended evaluation publisher."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
from src.core.evaluation_lifecycle import _classify_eval_start
from src.core.pa_lifecycle import TradePath


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("evaluation_publisher", ROOT / "scripts/evaluation_publisher.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["evaluation_publisher"] = MODULE
SPEC.loader.exec_module(MODULE)


def test_context_requires_activation_fee_and_verified_identity():
    with pytest.raises(ValueError, match="activation_fee"):
        MODULE.PurchaseContext.from_mapping({
            "platform": "tradovate", "economic_context": "purchased_untouched",
            "purchase_date": datetime.now(ZoneInfo("America/New_York")).date().isoformat(),
            "fee_plan": "no_activation_fee", "evaluation_fee": 20,
        })
    context = MODULE.PurchaseContext.from_mapping({
        "platform": "tradovate", "economic_context": "purchased_untouched",
            "purchase_date": datetime.now(ZoneInfo("America/New_York")).date().isoformat(),
        "fee_plan": "no_activation_fee", "evaluation_fee": 20, "activation_fee": 0,
    })
    assert context.evaluation_fee == 20


def test_context_rejects_unverified_platform_or_fee_inference():
    with pytest.raises(ValueError, match="Tradovate"):
        MODULE.PurchaseContext.from_mapping({
            "platform": "rithmic", "economic_context": "purchased_untouched",
            "purchase_date": datetime.now(ZoneInfo("America/New_York")).date().isoformat(),
            "fee_plan": "no_activation_fee", "evaluation_fee": 20, "activation_fee": 0,
        })


def test_inventory_is_full_and_exclusions_are_explicit():
    eligible, excluded = MODULE.classify_inventory([
        {"winner_id": "good", "winner_mode": "eval", "optimization_mode": "eval",
         "status": "active", "edge_status": "edge_validated", "edge_validated_at": "t",
         "parameters": {"tp_ticks": 1}, "dataset_hash": "h", "provenance": {"x": 1},
         "instrument_id": "MES", "strategy_type_id": "orb", "instrument_active": True},
        {"winner_id": "bad", "winner_mode": "eval", "optimization_mode": "pa",
         "status": "archived", "edge_status": None, "edge_validated_at": None,
         "parameters": {}, "dataset_hash": None, "provenance": None,
         "instrument_id": "MES", "strategy_type_id": "orb"},
        {"winner_id": "legacy", "winner_mode": "eval", "optimization_mode": "eval",
         "status": "archived", "edge_status": "edge_rejected", "edge_validated_at": None,
         "parameters": {"tp_ticks": 1}, "dataset_hash": "h", "provenance": {"x": 1},
         "instrument_id": "MES", "strategy_type_id": "orb", "instrument_active": True},
    ])
    assert [row["winner_id"] for row in eligible] == ["good", "legacy"]
    assert excluded[0]["winner_id"] == "bad"
    assert set(excluded[0]["reasons"]) == {
        "missing_or_invalid_winner_parameters",
        "run_mode_mismatch_or_missing",
    }
    assert "LIMIT" not in MODULE.inventory_query().upper()


def test_real_product_factory_and_cash_adapter_keep_purchased_context():
    evaluation, funded = purchased_apex_50k_contracts(1.0, platform="tradovate")
    paths = (TradePath(1, 3000.0, (-1.0, 3000.0), 1.0),)
    batch = evaluate_fresh_attempt_batch(
        paths, (0,), (True,), evaluation, paths, funded,
        evaluation_fee=20, activation_fee=0,
        evaluation_rule_version="test-rule", evidence=("test",),
        economic_context="purchased_untouched", funded_config=evaluation,
        cash_horizon_days=30, data_end_day=30,
    )
    assert batch.to_dict()["stage"] == "new_eval_attempt"
    assert batch.to_dict()["pass_count"] == 1


@pytest.mark.parametrize(
    ("terminal", "expected"),
    [(3000.0, "evaluation_passed"), (-3000.0, "evaluation_failed"), (100.0, "evaluation_expired")],
)
def test_real_eval_reference_replay_classifies_pass_fail_and_expiry(terminal, expected):
    evaluation, _funded = purchased_apex_50k_contracts(1.0, platform="tradovate")
    reason = _classify_eval_start(
        (TradePath(1, terminal, (-1.0, terminal), 1.0),), evaluation, 0, horizon_days=30
    )[2]
    assert reason == expected


def test_publisher_source_has_no_legacy_score_write_path():
    source = (ROOT / "scripts/evaluation_publisher.py").read_text()
    assert "INSERT INTO winner_firm_scores" not in source
    assert "UPDATE winners" not in source
    assert "UPDATE runs" not in source


def test_actual_corrected_backtest_drives_purchased_evaluation_cash(monkeypatch):
    import numpy as np
    import pandas as pd
    from src.backtest.vectorized import VectorizedBacktester
    from src.backtest.execution_profile import build_instrument_backtest_config
    from src.core.apex import ApexPhaseSimulator

    days = pd.date_range('2025-01-02', periods=180, freq='B', tz='UTC')
    times = pd.DatetimeIndex([day + pd.Timedelta(hours=15, minutes=minute)
                              for day in days for minute in range(4)])
    data = pd.DataFrame({'Open': 100., 'High': 130., 'Low': 100., 'Close': 100.,
                         'Volume': 10000.}, index=times)
    signals = pd.DataFrame({'entry_long': np.arange(len(times)) % 4 == 0,
                            'entry_short': False}, index=times)
    config = build_instrument_backtest_config('NQ', ApexPhaseSimulator.INSTRUMENT_CONFIG['NQ'],
                                              slippage_eta=0, historical_replay=False, fill_profile='baseline')
    backtester = VectorizedBacktester(config)
    trades = backtester.run(data, signals, tp_ticks=100, sl_ticks=100)
    assert len(trades) > 90
    # Last trade ends 90 days before source: inactivity is observable, not data censoring.
    cutoff = data.index[-1] + pd.Timedelta(days=90)
    params = {'tp_ticks': 100, 'sl_ticks': 100, 'contract_size': 1}
    replay = {'trades': trades, 'data_end_timestamp': cutoff,
              'dataset_provenance': {'dataset_hash': 'fixture-source', 'start': data.index[0].isoformat()},
              'backtest_execution_contract': backtester.execution_assumptions,
              'equity_path_contract': backtester.equity_path_contract,
              'strategy_contracts': 1., 'parameters': params}
    monkeypatch.setattr(MODULE, 'score_winner_all_firms_batched', lambda *args, **kwargs: {'__backtest__': replay})
    monkeypatch.setattr(MODULE, 'source_revision', lambda: 'fixture-commit')
    context = MODULE.PurchaseContext('tradovate', 'purchased_untouched', 'standard', 20., 99.)
    result = MODULE.replay_winner({'winner_id': 'fixture-winner', 'run_id': 'fixture-run',
                                  'strategy_type_id': 'orb', 'instrument_id': 'NQ',
                                  'parameters': params, 'winner_mode': 'eval'}, context)
    assert result['censored_count'] == 0
    assert result['cash_censored_count'] == 0
    assert len(result['lifecycle_starts']) == result['sample_count']
    assert result['mean_sunk_prop_costs'] == 20
    assert result['mean_trader_cash_received'] > 0
    assert result['first_payout_probability'] > 0
    assert result['data_end_timestamp'] == cutoff.isoformat()
    assert result['sample_count'] > 90
    from evaluation_publication_store import cash_columns
    columns = cash_columns(result)
    assert columns['activation_fees'] == pytest.approx(99 * result['pass_rate'])
    assert columns['evaluation_fees'] == 0
    assert columns['net_received_cash'] == pytest.approx(result['mean_net_cash'])


def test_purchase_date_reduces_remaining_evaluation_window_and_rejects_expiry():
    today = datetime.now(ZoneInfo("America/New_York")).date()
    context = {"platform": "tradovate", "economic_context": "purchased_untouched",
               "fee_plan": "standard", "evaluation_fee": 20, "activation_fee": 59,
               "purchase_date": (today - timedelta(days=1)).isoformat()}
    assert MODULE.PurchaseContext.from_mapping(context).evaluation_days_remaining == 29
    for age in (-1, 30, 31):
        with pytest.raises(ValueError, match="future-dated|expired"):
            MODULE.PurchaseContext.from_mapping({**context, "purchase_date": (today - timedelta(days=age)).isoformat()})
    with pytest.raises(ValueError, match="purchase_date"):
        MODULE.PurchaseContext.from_mapping({**context, "purchase_date": "yesterday"})


def test_source_revision_rejects_untracked_importable_code(monkeypatch, tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "fixture"], check=True)
    monkeypatch.setattr(MODULE, "ROOT", tmp_path)
    expected = MODULE.source_revision()
    (tmp_path / "engine").mkdir()
    (tmp_path / "engine" / "runtime.json").write_text("{}")
    assert MODULE.source_revision() == expected
    (tmp_path / "engine" / "injected.py").write_text("raise RuntimeError('unreviewed')")
    with pytest.raises(RuntimeError, match="untracked importable"):
        MODULE.source_revision()


def _context():
    return MODULE.PurchaseContext(
        "tradovate", "purchased_untouched", "standard", 20.0, 59.0
    )


def _winner(**params):
    return {
        "winner_id": "w-exclusion", "run_id": "r-exclusion",
        "strategy_type_id": "orb", "instrument_id": "NQ",
        "parameters": params, "winner_mode": "eval",
    }


def test_incompatible_contract_size_is_candidate_exclusion_before_backtest(monkeypatch):
    monkeypatch.setattr(
        MODULE, "score_winner_all_firms_batched",
        lambda *args, **kwargs: pytest.fail("invalid sizing must fail before data load"),
    )
    with pytest.raises(MODULE.CandidateExclusion, match="incompatible_contract_size"):
        MODULE.replay_winner(_winner(contract_size=999), _context())


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ({"__meta__": {"trade_count": 0}}, "no_backtest_trades"),
        ({("apex", 50000): {"error": "No instrument config for ZZ"}}, "missing_instrument_config"),
        ({("apex", 50000): {"error": "Unknown strategy: nope"}}, "unsupported_strategy"),
    ],
)
def test_known_candidate_replay_failures_are_typed_exclusions(monkeypatch, result, reason):
    monkeypatch.setattr(MODULE, "score_winner_all_firms_batched", lambda *args, **kwargs: result)
    with pytest.raises(MODULE.CandidateExclusion) as exc:
        MODULE.replay_winner(_winner(contract_size=1), _context())
    assert exc.value.reason == reason


def test_unexpected_backtest_failure_remains_fatal(monkeypatch):
    result = {(
        "apex", 50000
    ): {"error": "Backtest: feed has an incomplete gap"}}
    monkeypatch.setattr(MODULE, "score_winner_all_firms_batched", lambda *args, **kwargs: result)
    with pytest.raises(RuntimeError, match="Backtest: feed has an incomplete gap"):
        MODULE.replay_winner(_winner(contract_size=1), _context())


def test_replay_checkpoint_round_trips_and_rejects_identity_mismatch(tmp_path):
    checkpoint = tmp_path / "replay.checkpoint.json"
    MODULE.save_replay_checkpoint(
        checkpoint, source_revision="commit-a", inventory_manifest_hash="hash-a",
        inventory_count=2, replay_context_hash="context-a",
        completed={"winner-a": {"status": "excluded", "reasons": ["typed"]}},
    )
    loaded = MODULE.load_replay_checkpoint(
        checkpoint, source_revision="commit-a", inventory_manifest_hash="hash-a", inventory_count=2,
        replay_context_hash="context-a",
    )
    assert loaded["completed"]["winner-a"]["status"] == "excluded"
    with pytest.raises(MODULE.ReplayCheckpointError, match="identity"):
        MODULE.load_replay_checkpoint(
            checkpoint, source_revision="commit-b", inventory_manifest_hash="hash-a", inventory_count=2,
            replay_context_hash="context-a",
        )
    with pytest.raises(MODULE.ReplayCheckpointError, match="identity"):
        MODULE.load_replay_checkpoint(
            checkpoint, source_revision="commit-a", inventory_manifest_hash="hash-a", inventory_count=2,
            replay_context_hash="context-b",
        )
    checkpoint.write_text("[]")
    with pytest.raises(MODULE.ReplayCheckpointError, match="identity"):
        MODULE.load_replay_checkpoint(
            checkpoint, source_revision="commit-a", inventory_manifest_hash="hash-a", inventory_count=2,
            replay_context_hash="context-a",
        )


def test_missing_replay_checkpoint_starts_empty(tmp_path):
    assert MODULE.load_replay_checkpoint(
        tmp_path / "missing.json", source_revision="commit", inventory_manifest_hash="hash", inventory_count=0,
        replay_context_hash="context",
    ) == {"completed": {}}
