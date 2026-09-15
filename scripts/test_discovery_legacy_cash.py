import pytest
from discovery_legacy_cash import prior_legacy_cash_baseline
from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.pa_lifecycle import TradePath


def test_rejects_future_paths_and_wrong_drawdown_contract():
    config, _ = purchased_apex_50k_contracts(1, platform="tradovate")
    with pytest.raises(ValueError, match="strictly before"):
        prior_legacy_cash_baseline((TradePath(100, 1, (-1, 1), 1),), config, 100, "NQ", 1)
    eod = config.__class__(**{**config.__dict__, "drawdown_type": "eod"})
    with pytest.raises(ValueError, match="intraday"):
        prior_legacy_cash_baseline((), eod, 200, "NQ", 1)


def test_reports_missing_complete_prior_horizon_without_future_input():
    config, _ = purchased_apex_50k_contracts(1, platform="tradovate")
    result = prior_legacy_cash_baseline((TradePath(100, 1, (-1, 1), 1),), config, 150, "NQ", 1)
    assert result["status"] == "unavailable"
    assert result["fee_scenario"]["quote_status"] == "modeled_counterfactual"


def test_uses_one_start_per_trade_bearing_session_not_each_trade():
    config, _ = purchased_apex_50k_contracts(1, platform="tradovate")
    paths = (TradePath(100, 1, (-1, 1), 1), TradePath(100, 2, (-1, 2), 1), TradePath(120, 3, (-1, 3), 1))
    result = prior_legacy_cash_baseline(paths, config, 250, "NQ", 1)
    assert result["sample_count"] == 2
