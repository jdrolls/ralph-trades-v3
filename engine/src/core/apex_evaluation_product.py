"""Verified minimum product for purchased Apex evaluation selection (#1926).

This contract is intentionally separate from the legacy account defaults used
by live risk code. It describes the current 50K Tradovate intraday evaluation
and its corresponding funded lifecycle, verified against Apex on 2026-09-15.
Purchase/activation fees are supplied from the purchased plan, never inferred.
"""

from dataclasses import replace
import math

from src.core.apex import APEX_V4_ACCOUNTS, ApexAccountConfig
from src.core.pa_lifecycle import PALifecycleContract, PayoutRule, ScalingTier, SplitTier

EVALUATION_RULE_VERSION = "apex-50k-intraday-tradovate-eval-2026-09-15-v1"
FUNDED_RULE_VERSION = "apex-50k-intraday-pa-2026-09-15-v1"
EVALUATION_MODEL_VERSION = "apex-evaluation-cash-v1"
EVALUATION_OBJECTIVE = "purchased-eval:net_received_cash:v1"
EVALUATION_PRODUCT = "evaluation"
EVALUATION_PLAN = "50k-trailing-intraday"
RULE_SOURCES = (
    "https://apextraderfunding.com/help-center/evaluation-accounts-ea/intraday-trailing-drawdown-evaluations/",
    "https://apextraderfunding.com/help-center/intraday-trailing-drawdown-accounts/intraday-trailing-drawdown-explained/",
    "https://apextraderfunding.com/help-center/intraday-trailing-drawdown-accounts/intraday-trailing-drawdown-performance-accounts-pa/",
    "https://apextraderfunding.com/help-center/uncategorized/intraday-trailing-drawdown-payouts/",
    "https://apextraderfunding.com/help-center/additional-helpful-items/scaling-levels-pa-explained/",
    "https://apextraderfunding.com/help-center/billing/inactivity-policy-on-performance-accounts-pa/",
    "https://apextraderfunding.com/help-center/additional-helpful-items/payout-method-information/",
)


def purchased_apex_50k_contracts(
    strategy_contracts: float, *, platform: str,
) -> tuple[ApexAccountConfig, PALifecycleContract]:
    """Return explicit eval and PA rules at the strategy's mini-equivalent size.

The evaluation uses the full declared strategy size, capped at six minis. The
funded path scales that same strategy down to the permitted current tier.
Tradovate evaluations trail indefinitely; other platforms require another
verified evaluation contract and are not silently accepted here.
"""
    if platform != "tradovate":
        raise ValueError("this evaluation contract requires platform=tradovate")
    if isinstance(strategy_contracts, bool) or not math.isfinite(strategy_contracts) or not 0 < strategy_contracts <= 6:
        raise ValueError("evaluation strategy size must be in (0, 6] mini equivalents")
    evaluation = replace(
        APEX_V4_ACCOUNTS[50000], profit_target=3000.0,
        trailing_drawdown=2000.0, drawdown_type="intraday",
        daily_loss_limit=0.0, eval_max_contracts=6,
        payout_min_day_profit=200.0,
    )
    maximum_ratio = min(1.0, 4.0 / strategy_contracts)
    funded = PALifecycleContract(
        firm="apex", product="performance-account", plan="50k-intraday-trailing",
        account_size=50000.0, phase="funded", drawdown_mode="intraday",
        trailing_distance=2000.0, daily_loss_limit=1000.0,
        maximum_contract_ratio=maximum_ratio,
        starting_contract_ratio=min(1.0, 2.0 / strategy_contracts),
        scaling_trigger_balance=None,
        lock_trigger_balance=52100.0, locked_floor_balance=50100.0,
        post_payout_floor_balance=50100.0,
        payout=PayoutRule(
            qualifying_days=5, minimum_qualifying_profit=200.0,
            consistency_threshold=0.50, consistency_equality="blocked",
            minimum_gross=500.0, reserve_balance=52100.0,
            ordinal_caps=(1500.0, 2000.0, 2500.0, 2500.0, 3000.0, 3000.0),
            cap_after_schedule=None, split_tiers=(SplitTier(None, 1.0),),
            request_cadence_days=7, settlement_delay_days=11,
            settlement_calendar="us_banking_days",
            debit_timing="request", maximum_payouts=6,
        ),
        scaling_tiers=tuple(
            ScalingTier(balance, min(maximum_ratio, size / strategy_contracts), dll)
            for balance, size, dll in (
                (50000.0, 2.0, 1000.0), (51500.0, 3.0, 1000.0),
                (53000.0, 4.0, 2000.0), (56000.0, 4.0, 3000.0),
            )
        ),
        inactivity_window_days=30, inactivity_required_profit_days=2,
        inactivity_min_day_profit=50.0,
        rule_version=FUNDED_RULE_VERSION, effective_date="2026-03-01",
        session_calendar_id=evaluation.session_calendar_id,
        evidence=RULE_SOURCES + (
            "Model policy: activate the day after passing; use the conservative "
            "11-business-day end of the documented settlement range, excluding "
            "weekends and observed US federal banking holidays.",
        ),
    )
    funded.validate()
    return evaluation, funded
