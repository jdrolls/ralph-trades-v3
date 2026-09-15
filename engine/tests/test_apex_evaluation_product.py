from dataclasses import replace
from datetime import date

import pytest

from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.pa_lifecycle import TradePath, payout_settlement_day, simulate_pa_lifecycle


def test_intraday_product_separates_eval_and_funded_loss_rules():
    evaluation, funded = purchased_apex_50k_contracts(1.0, platform="tradovate")
    assert evaluation.daily_loss_limit == 0
    assert evaluation.profit_target == 3000
    assert evaluation.eval_max_contracts == 6
    assert funded.payout.minimum_qualifying_profit == 200
    # Funded DLL pauses the session, preventing a second losing trade.
    result = simulate_pa_lifecycle(
        [TradePath(1, -1200, (0, -1000, -1200), 0),
         TradePath(1, -900, (0, -900), 0)],
        funded, horizon_end_day=1,
    )
    assert result.final_balance == 49000
    assert result.terminal_outcome != "failure"


def test_funded_scaling_and_intraday_lock_do_not_become_eval_rules():
    _, funded = purchased_apex_50k_contracts(6.0, platform="tradovate")
    assert funded.starting_contract_ratio == pytest.approx(2 / 6)
    assert funded.maximum_contract_ratio == pytest.approx(4 / 6)
    _, one = purchased_apex_50k_contracts(1.0, platform="tradovate")
    result = simulate_pa_lifecycle(
        [TradePath(1, 3000, (0, 3000), 0)], one, horizon_end_day=1,
    )
    assert result.final_liquidation_floor == 50100


def test_receipt_delay_uses_business_days_including_bank_holidays():
    _, funded = purchased_apex_50k_contracts(1.0, platform="tradovate")
    request = date(2026, 9, 4).toordinal()
    assert date.fromordinal(payout_settlement_day(request, funded.payout)) == date(2026, 9, 22)
    assert payout_settlement_day(request, replace(funded.payout, settlement_calendar="calendar_days")) == request + 11


@pytest.mark.parametrize("size", [0, -1, 7, float("nan"), float("inf"), True])
def test_invalid_sizing_is_unavailable(size):
    with pytest.raises(ValueError):
        purchased_apex_50k_contracts(size, platform="tradovate")


def test_other_platform_cannot_inherit_tradovate_evaluation_rules():
    with pytest.raises(ValueError, match="platform"):
        purchased_apex_50k_contracts(1, platform="rithmic")
