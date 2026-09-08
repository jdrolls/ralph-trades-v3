"""Regression tests for metric-contract persistence and degraded DSR signaling."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from src.core.session_metrics import calculate_session_metrics
from src.main import RalphEngine


class _FakeWinner:
    created = []

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        _FakeWinner.created.append(self)


def _engine() -> RalphEngine:
    engine = RalphEngine.__new__(RalphEngine)
    engine.mode = "eval"
    engine.settings = SimpleNamespace(ralph_dsr_gate_enabled=False)
    engine.check_duplicate_winner = MagicMock(return_value=False)
    return engine


def _result(metric_contract=None):
    metrics = calculate_session_metrics(
        pd.DataFrame([
            {"CloseTime": "2026-01-05T20:00:00Z", "Profit": 100.0},
            {"CloseTime": "2026-01-06T20:00:00Z", "Profit": -50.0},
            {"CloseTime": "2026-01-07T20:00:00Z", "Profit": 75.0},
            {"CloseTime": "2026-01-08T20:00:00Z", "Profit": -25.0},
        ]),
        evaluated_bars=pd.DataFrame(index=pd.to_datetime([
            "2026-01-05T20:00:00Z", "2026-01-06T20:00:00Z",
            "2026-01-07T20:00:00Z", "2026-01-08T20:00:00Z",
        ])),
        capital_denominator=50_000.0,
    )
    result = {
        "net_profit": 1000.0,
        "sharpe_ratio": metrics["sharpe"],
        "profit_factor": 1.8,
        "trades_per_tradeable_day": 2.0,
        "apex_potential_score": 50.0,
        "base_timeframe": "1m",
        "required_timeframes": ["1m"],
        "session_metrics": metrics,
    }
    if metric_contract is not None:
        result["metric_contract"] = metric_contract
    return result


def _save(metric_contract=None):
    db = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    _FakeWinner.created.clear()
    with patch("src.main.get_db", return_value=cm), patch(
        "src.main.Winner", _FakeWinner
    ), patch("src.main.generate_name", return_value="Hero"), patch(
        "src.main.get_settings",
        return_value=SimpleNamespace(ralph_realism_threshold=1.0),
    ), patch(
        "src.main.deflated_sharpe_ratio",
        return_value=SimpleNamespace(deflated_sharpe=0.5, eligible=True),
    ), patch("src.main.dsr_gate_verdict", return_value=None):
        ok = _engine().save_winner(
            "run-1", {"id": "trend", "symbol": "ES"},
            {"id": "ES.v.0", "symbol": "ES"}, {"contract_size": 1.0},
            _result(metric_contract), n_trials=100,
        )
    assert ok is True
    assert len(_FakeWinner.created) == 1
    return _FakeWinner.created[0]


def test_save_winner_persists_metric_version_and_legacy_null():
    assert _save({"metric_version": "session-return-v1"}).metric_version == "session-return-v1"
    assert _save().metric_version is None


def test_degraded_v5_paths_fail_closed_on_dsr_confidence():
    source = (Path(__file__).parents[1] / "src" / "main.py").read_text()
    start = source.index('log.warning("v5_evaluation_failed"')
    end = source.index("# 9. V5.0", start)
    degraded = source[start:end]
    assert degraded.count('result["dsr_confidence"] = 0.0') == 2
    assert 'result["dsr_confidence"] = 1.0' not in degraded
