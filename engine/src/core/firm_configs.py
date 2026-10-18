"""
Multi-Firm Scoring System — V4.1.11

Post-discovery validation layer that scores existing Apex winners against
different prop firm rule sets (Tradeify, Bulenox, MFFU, Lucid). Apex remains
the core discovery engine; this module re-simulates winners under alternate
rules.

Key differences from Apex:
  - Tradeify: 40% consistency rule DURING eval, EOD drawdown, no daily loss limit
  - Bulenox:  40% consistency rule during PA (stricter than Apex 50%), EOD drawdown
  - MFFU:    No consistency rule at all, EOD drawdown, simplest rules
  - Lucid:   LucidFlex — 50% eval consistency, EOD drawdown, NO daily loss limit,
             90/10 split from dollar one, $0 activation fee

Architecture:
  - FirmConfig extends ApexAccountConfig with firm-specific fields
  - run_eval_sim_firm() wraps run_eval_sim_batch() + post-check consistency
  - run_pa_sim_firm() wraps run_pa_sim_batch() with firm-specific thresholds
  - score_winner_for_firm() is the top-level entry point for batch scoring
"""

from dataclasses import asdict, dataclass, field, replace
from datetime import time as _dtime, timedelta
from typing import Mapping, Optional

import numpy as np
import pandas as pd

from src.core.apex import (
    ApexAccountConfig,
    APEX_V4_ACCOUNTS,
    APEX_EVAL_ACCESS_DAYS,
    _bounded_start_indices,
    _horizon_result,
    run_eval_sim_batch,
    run_pa_sim_batch,
    run_equity_path_eval_batch,
    run_equity_path_pa_batch,
    run_pa_cash_lifecycle_batch,
    _unsupported_pa_cash_metrics,
    _equity_paths_for_simulation,
    _transaction_costs_for_eval,
    scale_trades_for_contract_size,
    calculate_market_edge,
    score_for_eval,
    score_for_pa,
    ApexPhaseSimulator,
    LEGACY_PA_PROXY_VERSION,
    apex_daily_loss_limit,
    canonical_apex_pa_lifecycle_contract,
)
from src.core.pa_lifecycle import (
    PALifecycleContract,
    PayoutRule,
    ScalingTier,
    SplitTier,
    economic_score,
)
from src.core.news_exposure import compute_news_exposure
from src.backtest.signal_align import align_signals_to_1m
from src.backtest.execution_profile import build_instrument_backtest_config
from src.utils.trading_calendar import (
    get_trading_session_calendar,
    apex_entry_window_contract,
    trading_session_contract,
    trading_session_ordinals,
)


# ==============================================================================
# Score versioning
# ==============================================================================
# Bump CURRENT_SCORE_VERSION when any FirmConfig field changes or when the
# scoring math changes. The nightly sweep re-scores rows where
# score_version < CURRENT_SCORE_VERSION.
CURRENT_SCORE_VERSION = 12
# #1899 is the first producer epoch that publishes corrected execution/cash
# economics.  Keep the identity explicit: consumers must not compare a legacy
# proxy score with a corrected lifecycle result merely because both are numeric.
FIRM_SCORE_EPOCH = "firm-score-corrected-economics-v2"
FIRM_ECONOMIC_EVALUATION_VERSION = "firm-economic-evaluation-v2"
FIRM_SIMULATION_CONTRACT_VERSION = "firm-simulation-v3-declared-equity-path"

# A firm name and account size do not identify payout rules.  These are the
# only product/program identities for which this repository currently has a
# complete, operator-approved lifecycle contract.  New products must be added
# deliberately with evidence and a new epoch; never infer them from a nearby
# account configuration.
CANONICAL_FIRM_LIFECYCLE_IDENTITIES = {
    "tradeify": {
        "product": "select",
        "plan": "flex-5-day-post-2026-09-01",
        "rules_effective_date": "2026-09-01",
    },
}

# Bulenox account/risk settings are retained for non-lifecycle operational
# checks, but the complete current Master payout lifecycle is not verified in
# this repository.  Keep this explicit so a caller cannot mistake the
# account-size dictionary (or old marketing notes) for economic evidence.
UNSUPPORTED_CANONICAL_LIFECYCLE_IDENTITIES = {
    "bulenox": (
        "Bulenox lifecycle economics unsupported: complete current Master "
        "product, payout, scaling, split, and effective-rule evidence is pending"
    ),
}


def firm_simulation_contract(
    firm_config: "FirmConfig",
    strategy_contracts: float = 1.0,
    lifecycle_contract: Optional[PALifecycleContract] = None,
) -> dict:
    """Return the versioned rule contract persisted with a firm score."""
    lifecycle_error = (
        "product, plan and effective rule identity were not supplied"
        if lifecycle_contract is None else None
    )
    lifecycle_payload = None
    if lifecycle_contract is not None:
        lifecycle_error = _lifecycle_contract_compatibility_error(
            firm_config, strategy_contracts, lifecycle_contract
        )
        if lifecycle_error is None:
            lifecycle_payload = asdict(lifecycle_contract)
            # ``frozenset`` is useful in the pure contract but not JSON-serializable.
            lifecycle_payload["payout"]["denied_ordinals"] = sorted(
                lifecycle_contract.payout.denied_ordinals
            )
    return {
        "score_epoch": FIRM_SCORE_EPOCH,
        "economic_evaluation_version": FIRM_ECONOMIC_EVALUATION_VERSION,
        "simulation_contract_version": FIRM_SIMULATION_CONTRACT_VERSION,
        "session_calendar": trading_session_contract(firm_config.session_calendar_id),
        "entry_window": apex_entry_window_contract(),
        "evaluation_expiry": {
            "version": "apex-eval-expiry-v1",
            "days": APEX_EVAL_ACCESS_DAYS,
            "counting": "calendar_days_inclusive",
        },
        "payout_qualifying_rule": {
            "version": "apex-pa-qualifying-day-v1",
            "days": int(firm_config.payout_qualifying_days),
            "identity": "trading_session_id",
            "minimum_profit": float(firm_config.payout_min_day_profit),
        },
        "cash_lifecycle": (
            {"supported": True, **lifecycle_payload}
            if lifecycle_payload is not None
            else {"supported": False, "unsupported_reason": lifecycle_error}
        ),
    }


# Rithmic RMS reject emitted when the account is not entitled to trade a product
# root, e.g. "Rejected at RMS - Product code not permissioned (ZB)". Issue #2200:
# strategy 1336 (ZB) was rejected on Bulenox BX-M103090050562 for 4 sessions.
RITHMIC_PRODUCT_NOT_PERMISSIONED = "Product code not permissioned"


# ==============================================================================
# FirmConfig — extends ApexAccountConfig with firm-specific fields
# ==============================================================================

@dataclass
class FirmConfig(ApexAccountConfig):
    """Configuration for a specific prop firm account size and type.

    Extends ApexAccountConfig so it can be passed directly to existing
    simulation functions that accept ApexAccountConfig fields.
    """
    firm_name: str = ""
    eval_consistency_threshold: float = 0.0   # 0.0 = no rule, 0.40 = 40% rule
    eval_consistency_equality_fails: bool = False  # True when exactly-at-threshold fails
    lock_drawdown_after: float = 0.0          # 0 = never lock, 100 = lock at start+$100
    pa_consistency_threshold: float = 0.0     # Separate from eval consistency
    max_accounts: int = 1
    activation_fee: float = 0.0
    suspended_instruments: set = field(default_factory=set)
    payout_split_first: float = 1.0           # 1.0 = 100% first payout
    payout_split_after: float = 0.9           # 0.9 = 90% thereafter
    payout_first_cap: float = 0.0             # Max first payout (0 = uncapped)
    # Pre-market gating — catches firm-specific rejections before market open
    near_expiry_buffer_days: int = 3          # Firm rejects contracts within N days of expiry
    requires_tradovate_live_data: bool = False  # Account needs Tradovate live-data agreement
    known_rejection_errors: tuple = field(default_factory=tuple)  # Exact NT error fragments to alert on
    # Deploy-gate (#599) config only; these are not simulation inputs.
    # Defaults are conservative/fail-closed. Per-firm verified values must be
    # populated later before any real non-RTH deploy. CURRENT_SCORE_VERSION is
    # deliberately not bumped because these do not affect simulation scoring.
    overnight_holds_allowed: bool = False
    mandatory_flat_time: Optional[str] = None  # "HH:MM" ET; None = unverified

    def __post_init__(self) -> None:
        get_trading_session_calendar(self.session_calendar_id)
        # #635 carry-over: validate mandatory_flat_time at CONSTRUCTION so a typo when
        # per-firm values are populated raises loudly here instead of silently degrading
        # to a fail-closed deploy-gate block. None stays permitted (unverified). Lazy
        # import keeps the deploy-gate module out of firm_configs' import-time graph.
        from src.core.session_deploy_gate import validate_mandatory_flat_time
        validate_mandatory_flat_time(self.mandatory_flat_time)


# ==============================================================================
# Firm Configurations — April 2026 rules
# ==============================================================================

TRADEIFY_SELECT_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="tradeify",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=4,             # 4 standard / 40 micros during eval
        pa_max_contracts=4,               # Progressive scaling in funded (starts lower)
        pa_scaling_start_contracts=2,     # Funded starts with reduced contracts
        safety_net_buffer=100,
        consistency_threshold=0.40,      # Used by PA sim (Apex field)
        eval_consistency_threshold=0.40,  # 40% rule during eval
        pa_consistency_threshold=0.0,     # Flex path — no PA consistency
        lock_drawdown_after=100,          # Lock once balance > start + $100
        payout_qualifying_days=5,
        payout_min_day_profit=100,
        activation_fee=0,
        max_accounts=5,
        suspended_instruments=set(),
        # NOTE: Cannot trade mini AND micro of same instrument simultaneously
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=1250,
        near_expiry_buffer_days=2,        # Tradeify accepted CL MAY 5 days pre-expiry today
        requires_tradovate_live_data=False,
    ),
    100000: FirmConfig(
        firm_name="tradeify",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=8,             # 8 standard / 80 micros during eval
        pa_max_contracts=8,
        pa_scaling_start_contracts=4,
        safety_net_buffer=100,
        consistency_threshold=0.40,
        eval_consistency_threshold=0.40,
        pa_consistency_threshold=0.0,
        lock_drawdown_after=100,
        payout_qualifying_days=5,
        payout_min_day_profit=200,
        activation_fee=0,
        max_accounts=5,
        suspended_instruments=set(),
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=2500,
    ),
}

BULENOX_ACCOUNTS = {
    # 2026-04-23 VERIFIED via browser research against bulenox.com:
    # - Trailing DD is $2,500 (not $2,000 as previously coded)
    # - Tradovate is NOT supported (Rithmic R|TRADER + NinjaTrader 8 only)
    # - Reset fee $78, min payout $1,000, max first 3 payouts $1,500 each
    # - Algos require Bulenox management pre-approval (not enforceable in sim;
    #   flag for ops when purchasing accounts)
    # - 11 Master accounts max (unlimited Qualification accounts)
    50000: FirmConfig(
        firm_name="bulenox",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2500,           # 2026-04-23 DELTA: was 2000 — verified $2,500 trailing
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=6,
        pa_max_contracts=6,
        pa_scaling_start_contracts=6,
        safety_net_buffer=100,
        consistency_threshold=0.40,       # Apex field — used by PA sim
        eval_consistency_threshold=0.0,   # No eval consistency rule
        pa_consistency_threshold=0.40,    # Stricter than Apex 50%
        # 2026-05-29 (#404): was 0 ("never lock"), which trails the floor forever and
        # inflates PA blow rates. Live account BX-M103090050562 UI shows Auto Liquidate
        # = $50,100 (= start + $100, FIXED) and Safety Threshold Reserve = $52,600
        # (= start + trailing_dd + $100, the balance at which the floor locks). So the
        # $2,500 trailing DD LOCKS at start+$100 once balance reaches start+2500+100.
        # lock_drawdown_after is a $-above-start threshold: floor locks at start + 100.
        lock_drawdown_after=100,          # Lock floor at start + $100 ($50,100)
        payout_qualifying_days=10,
        payout_min_day_profit=100,
        activation_fee=148,
        max_accounts=11,
        suspended_instruments=set(),
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=1500,            # 2026-04-23 DELTA: was 2000 — verified $1,500 cap for first 3 payouts
        # #2200: Rithmic RMS product-entitlement reject (ZB on BX-M103090050562).
        known_rejection_errors=(RITHMIC_PRODUCT_NOT_PERMISSIONED,),
    ),
    100000: FirmConfig(
        firm_name="bulenox",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=10,
        pa_max_contracts=10,
        pa_scaling_start_contracts=10,
        safety_net_buffer=100,
        consistency_threshold=0.40,
        eval_consistency_threshold=0.0,
        pa_consistency_threshold=0.40,
        # 2026-05-29 (#404): same Bulenox trailing-DD-lock rule as the 50K — floor locks
        # at start + $100 once balance reaches start + trailing_dd + $100. Was 0 (trails
        # forever), inflating PA blow rates. 100K locked floor = $100,100.
        lock_drawdown_after=100,          # Lock floor at start + $100 ($100,100)
        payout_qualifying_days=10,
        payout_min_day_profit=200,
        activation_fee=248,
        max_accounts=11,
        suspended_instruments=set(),
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=4000,
        # #2200: Rithmic RMS product-entitlement reject (ZB on BX-M103090050562).
        known_rejection_errors=(RITHMIC_PRODUCT_NOT_PERMISSIONED,),
    ),
}

LUCIDFLEX_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="lucid",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2000,
        drawdown_type="eod",
        daily_loss_limit=0,               # Lucid's USP: NO daily loss limit (LucidFlex)
        eval_max_contracts=4,             # 4 minis / 40 micros
        pa_max_contracts=4,               # No documented PA scaling down on LucidFlex
        pa_scaling_start_contracts=4,
        safety_net_buffer=100,
        consistency_threshold=0.0,        # Apex field — not used (no PA consistency)
        eval_consistency_threshold=0.50,  # 50% rule in eval
        pa_consistency_threshold=0.0,     # Removed in funded
        lock_drawdown_after=100,          # Locks at MLL + $100
        payout_qualifying_days=5,
        payout_min_day_profit=150,
        activation_fee=0,                 # $0 activation — Lucid USP
        max_accounts=5,                   # 5 funded accounts across all Lucid products
        suspended_instruments=set(),
        payout_split_first=0.9,           # 90/10 from dollar one (no 100% first tier)
        payout_split_after=0.9,
        payout_first_cap=2000,            # 50% of profit up to $2,000 first payout
    ),
    100000: FirmConfig(
        firm_name="lucid",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=6,             # 6 minis / 60 micros
        pa_max_contracts=6,
        pa_scaling_start_contracts=6,
        safety_net_buffer=100,
        consistency_threshold=0.0,
        eval_consistency_threshold=0.50,
        pa_consistency_threshold=0.0,
        lock_drawdown_after=100,
        payout_qualifying_days=5,
        payout_min_day_profit=200,
        activation_fee=0,
        max_accounts=5,
        suspended_instruments=set(),
        payout_split_first=0.9,
        payout_split_after=0.9,
        payout_first_cap=2500,
    ),
}

# Updated 2026-04-19: switched from old "Core" plan modeling to actual Flex Plan 50K rules.
# Verified against MFFU help center articles (Flex Plan: 50% eval consistency, EOD drawdown,
# MLL locks at $100 after first payout, 80/20 split from dollar one, $5K per-cycle cap,
# $150 min-day profit for payout qualifying days, sim-funded contract scaling starts at 2 mini).
MFFU_CORE_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="mffu",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=5,
        pa_max_contracts=5,
        pa_scaling_start_contracts=2,     # Flex sim-funded starts at 2 mini below $1500 balance
        safety_net_buffer=100,
        consistency_threshold=0.0,        # PA phase has no consistency
        eval_consistency_threshold=0.50,  # Flex eval: 50% rule (no day > 50% of total profit)
        pa_consistency_threshold=0.0,
        lock_drawdown_after=100,          # MLL drops to $100 after first payout
        payout_qualifying_days=5,
        payout_min_day_profit=150,        # Flex requires $150/day to count toward 5 qualifying days
        activation_fee=0,
        max_accounts=10,
        suspended_instruments=set(),
        payout_split_first=0.8,           # Flex is 80/20 from dollar one (no 100% first tier)
        payout_split_after=0.8,
        payout_first_cap=5000,            # Flex per-cycle max payout $5,000
        near_expiry_buffer_days=3,        # Conservative default; not observed rejecting
        requires_tradovate_live_data=True,  # 2026-04-20: MFFU rejected MNQ pre-entitlement
        known_rejection_errors=("Real-time market data required to trade this contract",),
    ),
}


# ==============================================================================
# BluSky Premium — added 2026-04-23 (✅ SCALE-TO verdict)
# Source: blusky.pro/attention-prop-firm-traders/ + help.blusky.pro
# Automation: "Automated trading with bots are allowed" (explicit)
# Platforms: Tradovate + NinjaTrader + Rithmic
# Eval path → BluLive → Sim Funded → LIVE BROKERAGE (real broker) at 90/10
# Consistency rule: 30% eval ONLY inflates the target (does not fail) — we model
# it as Option B fail-at-0.30 (safer/more pessimistic estimate).
# ==============================================================================

BLUSKY_PREMIUM_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="blusky",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2000,
        drawdown_type="eod",               # EOD Trailing — does not trail intraday
        daily_loss_limit=1000,             # eval only; removed in BluLive/brokerage
        eval_max_contracts=4,
        pa_max_contracts=4,
        pa_scaling_start_contracts=4,
        safety_net_buffer=100,
        consistency_threshold=0.0,         # Apex-field; not used
        eval_consistency_threshold=0.30,   # Option B: model inflate-target as fail-at-30%
        pa_consistency_threshold=0.0,      # None once funded
        lock_drawdown_after=100,           # Typical trailing-DD lock once above start+$100
        payout_qualifying_days=1,          # Any day above starting balance qualifies
        payout_min_day_profit=0,           # No $ threshold on qualifying day
        activation_fee=0,                  # Premium path; Launch plan adds $99
        max_accounts=7,                    # 5 eval/BluLive + 2 Sim/Brokerage per household
        suspended_instruments=set(),
        payout_split_first=0.9,            # 90/10 from $1 (real brokerage path)
        payout_split_after=0.9,
        payout_first_cap=400,              # Max first payout on 50K
        near_expiry_buffer_days=3,
        requires_tradovate_live_data=False,
    ),
    100000: FirmConfig(
        firm_name="blusky",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3000,
        drawdown_type="eod",
        daily_loss_limit=2000,
        eval_max_contracts=8,
        pa_max_contracts=8,
        pa_scaling_start_contracts=8,
        safety_net_buffer=100,
        consistency_threshold=0.0,
        eval_consistency_threshold=0.30,
        pa_consistency_threshold=0.0,
        lock_drawdown_after=100,
        payout_qualifying_days=1,
        payout_min_day_profit=0,
        activation_fee=0,
        max_accounts=7,
        suspended_instruments=set(),
        payout_split_first=0.9,
        payout_split_after=0.9,
        payout_first_cap=800,
    ),
}


# ==============================================================================
# Goat Funded Futures — added 2026-04-23 (⚠️ CONDITIONAL verdict)
# Source: help.goatfundedfutures.com
# Automation: "Personal automated strategies and EAs are allowed, as long as
# they are consistent with your trading style..." (explicit)
# Platforms: Tradovate + NinjaTrader + DxFeed/CQG (Rithmic unconfirmed)
# Payout windows: twice/month (5th-8th, 20th-23rd). Min 2-minute hold.
# Firm stability: 2024 platform launch, $18M+ paid, futures product since 2025.
# ==============================================================================

GOAT_EOD_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="goat",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2000,
        drawdown_type="eod",
        daily_loss_limit=1250,             # Funded soft-breach threshold
        eval_max_contracts=5,
        pa_max_contracts=5,
        pa_scaling_start_contracts=5,
        safety_net_buffer=100,
        consistency_threshold=0.30,        # Apex-field; tighter than Apex default
        eval_consistency_threshold=0.50,   # 50% eval (≥50% day fails)
        eval_consistency_equality_fails=True,
        pa_consistency_threshold=0.30,     # 30% funded — stricter than most firms
        lock_drawdown_after=0,             # No documented DD lock
        payout_qualifying_days=7,          # 7 winning days per cycle
        payout_min_day_profit=100,         # ≥0.2% of account = $100 on 50K
        activation_fee=0,
        max_accounts=5,                    # 5 EOD + 3 Instant combinable
        suspended_instruments=set(),
        payout_split_first=1.0,            # 100% first $10K
        payout_split_after=0.9,
        payout_first_cap=10000,            # 100% split applies up to $10K lifetime
        near_expiry_buffer_days=3,
        requires_tradovate_live_data=False,
    ),
    100000: FirmConfig(
        firm_name="goat",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3000,
        drawdown_type="eod",
        daily_loss_limit=2500,
        eval_max_contracts=10,
        pa_max_contracts=10,
        pa_scaling_start_contracts=10,
        safety_net_buffer=100,
        consistency_threshold=0.30,
        eval_consistency_threshold=0.50,
        eval_consistency_equality_fails=True,
        pa_consistency_threshold=0.30,
        lock_drawdown_after=0,
        payout_qualifying_days=7,
        payout_min_day_profit=200,
        activation_fee=0,
        max_accounts=5,
        suspended_instruments=set(),
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=10000,
    ),
}


# ==============================================================================
# Trade Day EOD — added 2026-04-23 (⚠️ CONDITIONAL — CrossTrade bridge TBD)
# Source: tradeday.freshdesk.com + tradeday.com
# Automation: Own-built algos OK on supported platforms; "Algos and Bots
# purchased from a third party...are forbidden"; "We do not make platform
# APIs available" — CrossTrade webhook bridge needs written support approval.
# Platforms: Tradovate + NinjaTrader (CQG feed; Rithmic not available)
# Payout: Day-1 post-eval eligible; EOD type with DD freezing at starting balance.
# Consistency rule: 30% inflate-target (Option B → fail-at-30% pessimistic).
# ==============================================================================

TRADEDAY_EOD_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="tradeday",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=5,
        pa_max_contracts=5,
        pa_scaling_start_contracts=5,
        safety_net_buffer=100,
        consistency_threshold=0.0,
        eval_consistency_threshold=0.30,   # Option B: inflate-target modeled as fail-at-30%
        pa_consistency_threshold=0.0,      # None funded
        lock_drawdown_after=1,             # DD freezes at starting balance ($50K → DD floor $48K)
        payout_qualifying_days=5,          # 5 min trading days for eval; funded day-1
        payout_min_day_profit=0,
        activation_fee=0,                  # "No Activation Fee!" confirmed on homepage
        max_accounts=6,                    # 3 Funded Sim + 1 Funded Live + overhead
        suspended_instruments=set(),
        payout_split_first=0.8,            # 80% first $50K
        payout_split_after=0.9,             # 90% $50K-$100K; 95% $100K+ (simplified to 90)
        payout_first_cap=50000,            # Tiered split transitions at $50K
        near_expiry_buffer_days=3,
        requires_tradovate_live_data=False,
    ),
    100000: FirmConfig(
        firm_name="tradeday",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3000,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=10,
        pa_max_contracts=10,
        pa_scaling_start_contracts=10,
        safety_net_buffer=100,
        consistency_threshold=0.0,
        eval_consistency_threshold=0.30,
        pa_consistency_threshold=0.0,
        lock_drawdown_after=1,
        payout_qualifying_days=5,
        payout_min_day_profit=0,
        activation_fee=0,
        max_accounts=6,
        suspended_instruments=set(),
        payout_split_first=0.8,
        payout_split_after=0.9,
        payout_first_cap=50000,
    ),
}


# ==============================================================================
# Blue Guardian Standard 1-Step — added 2026-04-23 (⚠️ CONDITIONAL)
# Source: blueguardian.com/futures/ (powered by TradeDay LLC)
# Automation policy: Same as Trade Day (inherits TradeDay LLC governance)
# Platforms: Tradovate only (NinjaTrader NOT listed for BG futures; Rithmic ✗)
# Key delta vs peers: $2,500 DD (tighter than $2K standard), 3-mini contract cap
# Split: 100% of first $15,000 earned (best-in-class first-tier)
# Fit gated on Trade Day approval (same governing rules).
# ==============================================================================

BLUEGUARDIAN_STANDARD_ACCOUNTS = {
    50000: FirmConfig(
        firm_name="blueguardian",
        account_size=50000,
        profit_target=3000,
        trailing_drawdown=2500,            # Tighter than most ($2,500 vs $2,000)
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=3,              # 3 mini / 30 micro — tighter than peers
        pa_max_contracts=3,
        pa_scaling_start_contracts=3,
        safety_net_buffer=100,
        consistency_threshold=0.0,
        eval_consistency_threshold=0.30,   # TradeDay inherited 30% rule
        pa_consistency_threshold=0.0,
        lock_drawdown_after=1,             # TradeDay inherited freeze-at-starting-balance
        payout_qualifying_days=5,
        payout_min_day_profit=0,
        activation_fee=0,
        max_accounts=6,                    # TradeDay inherited (3 Funded Sim, 1 Live)
        suspended_instruments=set(),
        payout_split_first=1.0,            # 100% first $15K — BG's USP
        payout_split_after=0.9,
        payout_first_cap=15000,
        near_expiry_buffer_days=3,
        requires_tradovate_live_data=False,
    ),
    100000: FirmConfig(
        firm_name="blueguardian",
        account_size=100000,
        profit_target=6000,
        trailing_drawdown=3500,
        drawdown_type="eod",
        daily_loss_limit=0,
        eval_max_contracts=6,
        pa_max_contracts=6,
        pa_scaling_start_contracts=6,
        safety_net_buffer=100,
        consistency_threshold=0.0,
        eval_consistency_threshold=0.30,
        pa_consistency_threshold=0.0,
        lock_drawdown_after=1,
        payout_qualifying_days=5,
        payout_min_day_profit=0,
        activation_fee=0,
        max_accounts=6,
        suspended_instruments=set(),
        payout_split_first=1.0,
        payout_split_after=0.9,
        payout_first_cap=15000,
    ),
}


# ==============================================================================
# Unified lookup
# ==============================================================================

ALL_FIRM_CONFIGS = {
    "tradeify": TRADEIFY_SELECT_ACCOUNTS,
    "bulenox": BULENOX_ACCOUNTS,
    "mffu": MFFU_CORE_ACCOUNTS,
    "lucid": LUCIDFLEX_ACCOUNTS,
    "blusky": BLUSKY_PREMIUM_ACCOUNTS,
    "goat": GOAT_EOD_ACCOUNTS,
    "tradeday": TRADEDAY_EOD_ACCOUNTS,
    "blueguardian": BLUEGUARDIAN_STANDARD_ACCOUNTS,
}


# Apex is the native discovery target — deliberately NOT a member of
# ALL_FIRM_CONFIGS (the alternate-firm scoring set). Adding it there would make
# the nightly firm-score sweep re-score winners against Apex as if it were a
# comparison firm, duplicating the native ApexPhaseSimulator scoring. But the
# live real-balance drawdown gate (#387) resolves configs through
# get_firm_config(), so Apex needs a FirmConfig view too. Derive it from the
# canonical APEX_V4_ACCOUNTS so the trailing-drawdown values can never drift
# from the native Apex source of truth (engine/src/core/apex.py).
APEX_ACCOUNTS = {
    size: FirmConfig(firm_name="apex", **asdict(cfg))
    for size, cfg in APEX_V4_ACCOUNTS.items()
}


def pa_lifecycle_contract_for_firm(
    firm_config: FirmConfig,
    strategy_contracts: float = 1.0,
    *,
    product: Optional[str] = None,
    plan: Optional[str] = None,
    rules_effective_date: Optional[str] = None,
) -> tuple[Optional[PALifecycleContract], Optional[str]]:
    """Resolve only product/rule bundles supported by current evidence.

    A firm name plus account size is not universally sufficient.  The existing
    dictionaries identify Tradeify Select Flex and the operator-verified
    Bulenox Master products, so those can be modeled.  Other historical firm
    rows remain explicit ``unsupported`` results until their plan/effective
    agreement is represented; they must not become zero-dollar evidence.
    """
    if not product or not plan or not rules_effective_date:
        return None, (
            "product, plan and effective rule identity are required; "
            "firm name plus account size is ambiguous"
        )

    size = int(firm_config.account_size)
    effective_contracts = max(float(strategy_contracts), 0.1)
    maximum_ratio = min(1.0, firm_config.pa_max_contracts / effective_contracts)
    starting_ratio = min(maximum_ratio, firm_config.pa_scaling_start_contracts / effective_contracts)
    lock_trigger = size + float(firm_config.trailing_drawdown) + 100.0
    locked_floor = size + float(firm_config.lock_drawdown_after)

    if (firm_config.firm_name == "tradeify" and size in {50000, 100000}
            and product == "select" and plan == "flex-5-day-post-2026-09-01"
            and rules_effective_date == "2026-09-01"):
        # Select Flex rules effective for purchases after 2026-09-01.  This is
        # intentionally a different identity from Select Daily or older Select.
        minimum_day = {50000: 150.0, 100000: 200.0}[size]
        payout_cap = {50000: 2500.0, 100000: 3500.0}[size]
        tier_rows = {
            50000: ((50000.0, 2.0), (51500.0, 3.0), (52000.0, 4.0)),
            100000: ((100000.0, 4.0), (102000.0, 6.0), (103000.0, 8.0)),
        }[size]
        scaling_tiers = tuple(
            ScalingTier(balance, min(maximum_ratio, contracts / effective_contracts), 0.0)
            for balance, contracts in tier_rows
        )
        return PALifecycleContract(
            firm="tradeify", product="select", plan="flex-5-day-post-2026-09-01",
            account_size=float(size), phase="funded", drawdown_mode="eod",
            trailing_distance=float(firm_config.trailing_drawdown),
            daily_loss_limit=0.0, maximum_contract_ratio=maximum_ratio,
            starting_contract_ratio=starting_ratio,
            scaling_trigger_balance=None, lock_trigger_balance=lock_trigger,
            locked_floor_balance=locked_floor, post_payout_floor_balance=locked_floor,
            payout=PayoutRule(
                qualifying_days=5, minimum_qualifying_profit=minimum_day,
                consistency_threshold=None, consistency_equality="allowed",
                minimum_gross=250.0, reserve_balance=locked_floor,
                ordinal_caps=(payout_cap,), cap_after_schedule=payout_cap,
                split_tiers=(SplitTier(None, 0.90),), request_fraction=0.50,
                request_basis="total_profit", settlement_delay_days=2,
                debit_timing="settlement",
            ),
            rule_version="tradeify-select-flex-2026-09-01-v1",
            effective_date="2026-09-01",
            session_calendar_id=firm_config.session_calendar_id,
            scaling_tiers=scaling_tiers,
            scaling_tiers_sticky=True,
            evidence=(
                "https://help.tradeify.co/en/articles/12853966-select-flex-and-select-daily-payout-policies",
                "settlement-delay=2 is a labeled 24-48h immediate-approval scenario",
            ),
        ), None

    return None, (
        f"unsupported lifecycle rules for firm={firm_config.firm_name!r}, "
        f"size={size}, product={product!r}, plan={plan!r}, "
        f"effective_date={rules_effective_date!r}"
    )


def canonical_pa_lifecycle_contract_for_firm(
    firm_config: FirmConfig,
    strategy_contracts: float = 1.0,
) -> tuple[Optional[PALifecycleContract], Optional[str]]:
    """Resolve the one current, explicitly supported product for a firm.

    This helper is intentionally stricter than the lower-level resolver: the
    producer cannot accept a caller-provided product label and accidentally
    turn an unverified historical plan into current economic evidence.  Firms
    without a canonical identity remain unsupported and are recorded as such.
    """
    if firm_config.firm_name == "apex":
        # APEX_ACCOUNTS deliberately mirrors the native intraday discovery
        # configs.  The current purchase product selected for this economic
        # epoch is explicitly EOD; create that product-specific view rather
        # than mutating the shared live-risk source or treating it as
        # unsupported.
        try:
            daily_loss_limit = apex_daily_loss_limit(
                int(firm_config.account_size), "eod"
            )
        except (TypeError, ValueError) as error:
            return None, str(error)
        eod_config = replace(
            firm_config,
            drawdown_type="eod",
            daily_loss_limit=daily_loss_limit,
        )
        return canonical_apex_pa_lifecycle_contract(eod_config, strategy_contracts)
    identity = CANONICAL_FIRM_LIFECYCLE_IDENTITIES.get(firm_config.firm_name)
    if identity is None:
        if firm_config.firm_name in UNSUPPORTED_CANONICAL_LIFECYCLE_IDENTITIES:
            return None, UNSUPPORTED_CANONICAL_LIFECYCLE_IDENTITIES[firm_config.firm_name]
        return None, (
            f"no canonical lifecycle product is supported for firm="
            f"{firm_config.firm_name!r}"
        )
    return pa_lifecycle_contract_for_firm(
        firm_config,
        strategy_contracts,
        product=identity["product"],
        plan=identity["plan"],
        rules_effective_date=identity["rules_effective_date"],
    )


def _lifecycle_contract_compatibility_error(
    firm_config: FirmConfig,
    strategy_contracts: float,
    lifecycle_contract: PALifecycleContract,
) -> Optional[str]:
    """Fail closed unless a supplied contract is the exact supported bundle."""
    try:
        lifecycle_contract.validate()
    except (TypeError, ValueError) as error:
        return f"invalid lifecycle contract: {error}"
    if firm_config.firm_name == "apex":
        # Apex's current purchase product is intentionally resolved by the
        # canonical EOD adapter above; the generic alternate-firm resolver has
        # no Apex branch.  Re-resolve that exact canonical bundle here so its
        # own compatibility check does not reject every valid Apex lifecycle.
        resolved, error = canonical_pa_lifecycle_contract_for_firm(
            firm_config, strategy_contracts
        )
    else:
        resolved, error = pa_lifecycle_contract_for_firm(
            firm_config,
            strategy_contracts,
            product=lifecycle_contract.product,
            plan=lifecycle_contract.plan,
            rules_effective_date=lifecycle_contract.effective_date,
        )
    if error is not None or resolved is None:
        return error or "lifecycle contract is unsupported for this firm account"
    if resolved != lifecycle_contract:
        return (
            "lifecycle contract does not match the supported firm/account/rule "
            "bundle and strategy sizing"
        )
    return None


# ==============================================================================
# #2178: declared per-firm "flat by" deadline, ET wall clock. In faithful mode
# a seat's session window is entry-only and its forced exit is
# min(16:59 ET backtest close, flat_by_et) for every prop firm the seat's
# non-terminal prop_farm_accounts rows belong to (session.firm_flatten_at). A
# firm NOT listed here keeps the legacy session_end flatten — only add a value
# with a source and a date. Each value is one minute BEFORE the firm's stated
# close/auto-flatten so the executor's 1-minute flatten window ends at it.
FIRM_FLAT_BY_ET: dict[str, _dtime] = {
    # Apex: flat by 4:59 PM ET (the rule vectorized.session_close_mask models).
    # Source: Apex EOD rule, repo backtest close; checked 2026-10-10.
    "apex": _dtime(16, 59),
    # Bulenox: flat by 3:59 PM CT = 4:59 PM ET. Source: Bulenox rules (owner
    # prop-firm check for #2178); checked 2026-10-10.
    "bulenox": _dtime(16, 59),
    # Tradeify: sources conflict — 4:59 PM ET (Tradeify blog) vs 4:45 PM ET
    # (Propvator). Conservative 4:45 PM ET close -> 16:44. Checked 2026-10-10.
    "tradeify": _dtime(16, 44),
    # Goat Funded Futures: auto-flattens at 3:55 PM CT = 4:55 PM ET -> 16:54.
    # Source: Goat rules (owner check for #2178); checked 2026-10-10.
    "goat": _dtime(16, 54),
    # Lucid (LucidFlex): "Session end 4:45pm ET — all positions must close".
    # Source: docs/prop-farming/03-FIRM-COMPARISON.md (added 2026-04-17) -> 16:44.
    "lucid": _dtime(16, 44),
    # Not declared (no sourced close): mffu, blusky, tradeday, blueguardian.
}


# Pre-market rules — used by PreMarketCheck skill to catch firm-specific
# rejections before market open. Apex is NOT in the firm-scoring system
# (it's the native discovery target) so its pre-market rules live here.
# ==============================================================================

PROP_FIRM_PREMARKET_RULES = {
    "apex": {
        "near_expiry_buffer_days": 7,      # 2026-04-20: Apex rejected CL MAY 5 days pre-expiry
        "requires_tradovate_live_data": False,  # Apex uses Tradovate but data is firm-included
        "known_rejection_errors": (
            "Liquidation only contract is about to be expired",
        ),
        "account_prefix": "APEX",
        # Real: APEX-257369-54, APEX2573690000054.
        "account_prefixes": ("APEX",),
    },
    "tradeify": {
        "near_expiry_buffer_days": 2,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (),
        "account_prefix": "TDFYSL",
        # Real: TDFYSL50820595056.
        "account_prefixes": ("TDFYSL",),
    },
    "mffu": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": True,
        "known_rejection_errors": (
            "Real-time market data required to trade this contract",
        ),
        "account_prefix": "MFFUEVFLX",
        # Real: MFFUEVFLX582687001.
        "account_prefixes": ("MFFUEVFLX",),
    },
    "bulenox": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (
            # #2200: "Rejected at RMS - Product code not permissioned (ZB)".
            RITHMIC_PRODUCT_NOT_PERMISSIONED,
        ),
        # #2200: BLXEVFLX matched no real account. Real names are
        # BX-M103090050562 / BX-M103090070163 (Master) and BX103090-09 (eval);
        # BLXEVFLX is kept for any legacy row still carrying that form.
        "account_prefix": "BX-M",
        "account_prefixes": ("BX-M", "BX103090", "BLXEVFLX"),
    },
    "lucid": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (),
        "account_prefix": "LCDEVFLX",
        "account_prefixes": ("LCDEVFLX", "LUCID"),
    },
    # Added 2026-04-23: 4 new firms from Power Trading Group video research
    "blusky": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (),
        "account_prefix": "BLSKY",        # Placeholder — verify actual prefix post-purchase
        "account_prefixes": ("BLSKY",),
    },
    "goat": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (),
        # #2200: GFF matched no real account. Real name is GFTEEODJONATHAN25354
        # (Goat Funded Trader EOD); GFF kept for any legacy form.
        "account_prefix": "GFT",
        "account_prefixes": ("GFT", "GFF"),
    },
    "tradeday": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (),
        "account_prefix": "TRDAY",         # Placeholder — verify actual prefix post-purchase
        "account_prefixes": ("TRDAY",),
    },
    "blueguardian": {
        "near_expiry_buffer_days": 3,
        "requires_tradovate_live_data": False,
        "known_rejection_errors": (),
        "account_prefix": "BLGRD",         # Placeholder — verify actual prefix post-purchase
        "account_prefixes": ("BLGRD",),
    },
}


def _premarket_prefixes(rules: dict) -> tuple[str, ...]:
    prefixes = tuple(rules.get("account_prefixes") or ())
    legacy = rules.get("account_prefix") or ""
    if legacy and legacy not in prefixes:
        prefixes = prefixes + (legacy,)
    return tuple(p for p in prefixes if p)


def get_premarket_rules_for_firm(firm: Optional[str]) -> Optional[dict]:
    """Return the pre-market rule set for a firm key (e.g. ``prop_farm_accounts.firm``).

    Matching is case-insensitive on the stripped key. Returns None for an unknown
    or empty firm.
    """
    if not isinstance(firm, str):
        return None
    key = firm.strip().lower()
    rules = PROP_FIRM_PREMARKET_RULES.get(key)
    if rules is None:
        return None
    return {**rules, "firm_name": key}


def get_premarket_rules_for_account(
    account_name: Optional[str], firm: Optional[str] = None
) -> Optional[dict]:
    """Map a prop-firm account to its pre-market rule set.

    Resolution order (#2200):
      1. ``firm`` -- when the caller knows the firm identity (``prop_farm_accounts.firm``)
         and it is a configured firm, that wins; account names are not authoritative.
      2. Account-name prefix -- case-insensitive ``startswith`` against every firm's
         ``account_prefixes`` (plus the legacy single ``account_prefix``). The longest
         matching prefix wins so a shorter prefix never shadows a more specific one.

    Returns None if neither resolves (e.g. SimRalph-* sim accounts). The returned dict
    carries ``firm_name`` plus the firm's rules, as before.
    """
    by_firm = get_premarket_rules_for_firm(firm)
    if by_firm is not None:
        return by_firm
    if not isinstance(account_name, str):
        return None
    name = account_name.strip().upper()
    if not name:
        return None
    best: Optional[tuple[int, str]] = None
    for firm_key, rules in PROP_FIRM_PREMARKET_RULES.items():
        for prefix in _premarket_prefixes(rules):
            if name.startswith(prefix.upper()) and (best is None or len(prefix) > best[0]):
                best = (len(prefix), firm_key)
    if best is None:
        return None
    return {**PROP_FIRM_PREMARKET_RULES[best[1]], "firm_name": best[1]}


def is_known_rejection_error(error_text: Optional[str], firm: Optional[str] = None) -> bool:
    """True when ``error_text`` contains a configured known rejection fragment.

    Case-insensitive substring match, so the full NT/Rithmic text (e.g.
    ``"Rejected at RMS - Product code not permissioned (ZB)"``) matches the stored
    fragment. With ``firm`` the check is limited to that firm's tuple; an unknown
    firm returns False. Without ``firm`` every firm's tuple is consulted.
    """
    if not isinstance(error_text, str) or not error_text.strip():
        return False
    haystack = error_text.lower()
    if firm is not None:
        rules = get_premarket_rules_for_firm(firm)
        candidates = [rules] if rules is not None else []
    else:
        candidates = list(PROP_FIRM_PREMARKET_RULES.values())
    return any(
        frag and frag.lower() in haystack
        for rules in candidates
        for frag in rules.get("known_rejection_errors", ())
    )


def days_until_contract_expiry(base_symbol: str, mmyy: str, ref_date=None) -> int:
    """Approximate days until the given contract expires.

    Expiry conventions (approximate — intentionally conservative for alerts):
      - Quarterly (ES/NQ/YM/RTY indices, currencies, bonds): ~14th of delivery month
      - Bimonthly gold (GC/MGC): ~14th of delivery month
      - Silver (SI/SIL): ~25th of month BEFORE delivery month
      - Monthly (CL, MCL, NG, etc.): ~25th of month BEFORE delivery month
    """
    from datetime import datetime, date as _date
    if ref_date is None:
        ref_date = datetime.utcnow().date()
    elif isinstance(ref_date, datetime):
        ref_date = ref_date.date()

    mm, yy = mmyy.split("-")
    delivery_month = int(mm)
    delivery_year = 2000 + int(yy)

    _QUARTERLY_SET = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "NKD",
                      "ZN", "ZB", "ZF", "ZT", "UB", "SR3", "PA", "HE", "LE", "GF",
                      "6A", "6B", "6C", "6E", "6J", "6S", "6N", "6M",
                      "M6A", "M6B", "M6E"}
    _BIMONTHLY_SET = {"GC", "MGC"}

    if base_symbol in _QUARTERLY_SET or base_symbol in _BIMONTHLY_SET:
        expiry = _date(delivery_year, delivery_month, 14)
    else:
        # Monthly: expires ~25th of PRIOR month
        if delivery_month == 1:
            expiry = _date(delivery_year - 1, 12, 25)
        else:
            expiry = _date(delivery_year, delivery_month - 1, 25)

    return (expiry - ref_date).days


def get_firm_config(firm: str, account_size: int) -> FirmConfig:
    """Get firm config by name and account size.

    Apex resolves from APEX_ACCOUNTS (derived from the native APEX_V4_ACCOUNTS);
    every other firm resolves from ALL_FIRM_CONFIGS. Apex is kept out of
    ALL_FIRM_CONFIGS so the alternate-firm scoring sweep does not treat the
    native discovery target as a comparison firm.

    Raises KeyError if firm or account_size not found.
    """
    firm_lower = firm.lower()
    accounts = APEX_ACCOUNTS if firm_lower == "apex" else ALL_FIRM_CONFIGS.get(firm_lower)
    if accounts is None:
        available = list(ALL_FIRM_CONFIGS.keys()) + ["apex"]
        raise KeyError(f"Unknown firm: {firm!r}. Available: {available}")
    if account_size not in accounts:
        raise KeyError(
            f"No {firm} config for account_size={account_size}. "
            f"Available: {list(accounts.keys())}"
        )
    return accounts[account_size]


def get_profit_target(firm: str, account_size: int) -> Optional[float]:
    """Canonical per-(firm, account_size) profit target, or None if unknown.

    Single source of truth for `prop_farm_accounts.profit_target_amount`. The
    TS mirror (api/src/lib/firm-rules.ts FIRM_PROFIT_TARGET, #356) exists only
    because the API layer can't import Python; this is the authoritative value.

    Resolves Apex through APEX_ACCOUNTS (derived from native APEX_V4_ACCOUNTS)
    and every other firm through ALL_FIRM_CONFIGS, reusing get_firm_config() so
    the target can never drift from the FirmConfig.profit_target it scores
    against. Returns None (rather than raising) for unknown firm/size so callers
    that want to skip gracefully can — get_firm_config() still raises KeyError
    for callers that need the strict contract.

    Issue #401: eval_threshold_monitor and the NULL-backfill script derive the
    target from here when a row was deployed via the direct-SQL path (which
    skips the API auto-populate), closing the trading-safety gap where a NULL
    target made an eval account un-passable.
    """
    try:
        return float(get_firm_config(firm, account_size).profit_target)
    except (KeyError, AttributeError):
        return None


# ==============================================================================
# Firm-specific eval simulation wrapper
# ==============================================================================

def _check_eval_consistency(
    profits: np.ndarray,
    dates: np.ndarray,
    successes: np.ndarray,
    start_indices: np.ndarray,
    target_profit: float,
    consistency_threshold: float,
    equality_fails: bool = False,
) -> np.ndarray:
    """Post-check consistency rule on successful eval sims.

    For each successful sim, reconstruct daily P&L and verify no single day
    contributed more than consistency_threshold of total profit.

    Returns adjusted successes array (1.0 or 0.0 per sim).
    """
    if consistency_threshold <= 0:
        return successes  # No consistency rule

    adjusted = successes.copy()
    n_trades = len(profits)

    for s in range(len(start_indices)):
        if successes[s] <= 0:
            continue  # Already failed

        start_idx = start_indices[s]
        # Reconstruct daily P&L until profit target hit
        daily_pnl = {}
        cumulative = 0.0

        for i in range(start_idx, n_trades):
            d = int(dates[i])
            pnl = float(profits[i])
            cumulative += pnl

            if d not in daily_pnl:
                daily_pnl[d] = 0.0
            daily_pnl[d] += pnl

            if cumulative >= target_profit:
                break

        if cumulative <= 0:
            adjusted[s] = 0.0
            continue

        # Check: no single day > threshold of total profit
        max_day = max(daily_pnl.values()) if daily_pnl else 0.0
        threshold = cumulative * consistency_threshold
        if max_day > threshold or (equality_fails and max_day >= threshold):
            adjusted[s] = 0.0

    return adjusted


def _equity_path_contract_from_backtester(bt) -> dict[str, str]:
    """Return the independent identity expected on paths emitted by ``bt``."""
    return dict(bt.equity_path_contract)


def run_eval_sim_firm(
    trades_df: pd.DataFrame,
    instrument: str,
    firm_config: FirmConfig,
    lookback_days: int = 90,
    expected_equity_path_contract: Optional[Mapping[str, str]] = None,
) -> dict:
    """Run eval simulation with firm-specific rules.

    Wraps the existing Numba run_eval_sim_batch() and applies:
    - Firm's drawdown_type (EOD for all non-Apex firms)
    - Eval consistency threshold post-check (Tradeify 40%)

    Returns dict matching _run_eval_simulation output format.
    """
    if trades_df is None or trades_df.empty or len(trades_df) < 10:
        return {
            "pass_rate": 0.0, "avg_days_to_pass": 0.0, "passes_eval": False,
            "equity_path_verified": False,
            **_horizon_result(0, APEX_EVAL_ACCESS_DAYS),
        }

    df = trades_df.copy()
    df["CloseTime"] = pd.to_datetime(df["CloseTime"], utc=True)
    df = df.sort_values("CloseTime", kind="stable")
    df["DateInt"] = trading_session_ordinals(
        df["CloseTime"], calendar_id=firm_config.session_calendar_id
    )

    if "MAE" not in df.columns:
        df["MAE"] = df["Profit"].apply(lambda x: abs(x) if x < 0 else 0.0)

    end_date = df["CloseTime"].max()
    start_limit = end_date - timedelta(days=lookback_days)
    sim_data = df[df["CloseTime"] >= (start_limit - timedelta(days=30))]

    if sim_data.empty:
        return {
            "pass_rate": 0.0, "avg_days_to_pass": 0.0, "passes_eval": False,
            **_horizon_result(0, APEX_EVAL_ACCESS_DAYS),
        }

    unique_dates = sim_data[sim_data["CloseTime"] >= start_limit]["DateInt"].unique()
    if len(unique_dates) == 0:
        return {
            "pass_rate": 0.0, "avg_days_to_pass": 0.0, "passes_eval": False,
            **_horizon_result(0, APEX_EVAL_ACCESS_DAYS),
        }

    start_indices, censored_count, complete_mask = _bounded_start_indices(
        sim_data["DateInt"].values.astype(np.int64),
        unique_dates.astype(np.int64),
        int(sim_data["DateInt"].max()),
        APEX_EVAL_ACCESS_DAYS,
    )

    profits_arr = sim_data["Profit"].values.astype(np.float64)
    dates_arr = sim_data["DateInt"].values.astype(np.int64)
    mae_arr = sim_data["MAE"].values.astype(np.float64)
    transaction_costs = _transaction_costs_for_eval(sim_data)
    path_values, path_offsets, paths_verified = _equity_paths_for_simulation(
        sim_data, expected_equity_path_contract
    )
    if not paths_verified or transaction_costs is None:
        return {
            "pass_rate": 0.0, "avg_days_to_pass": 0.0, "passes_eval": False,
            "equity_path_verified": False,
            **_horizon_result(censored_count, APEX_EVAL_ACCESS_DAYS),
        }

    dd_type = 0 if firm_config.drawdown_type == "intraday" else 1

    successes, durations, _ = run_equity_path_eval_batch(
        profits_arr, dates_arr, mae_arr, start_indices,
        float(firm_config.account_size),
        firm_config.profit_target,
        firm_config.trailing_drawdown,
        dd_type,
        firm_config.daily_loss_limit,
        transaction_costs,
        path_values,
        path_offsets,
        APEX_EVAL_ACCESS_DAYS,
    )

    # Post-check: eval consistency rule (e.g., Tradeify 40%)
    if firm_config.eval_consistency_threshold > 0:
        successes = _check_eval_consistency(
            profits_arr, dates_arr, successes, start_indices,
            firm_config.profit_target,
            firm_config.eval_consistency_threshold,
            firm_config.eval_consistency_equality_fails,
        )

    passes = int(np.sum(successes[complete_mask]))
    count = int(np.sum(complete_mask))
    pass_rate = passes / count if count > 0 else 0.0

    avg_days = 0.0
    if passes > 0:
        passed_mask = (successes > 0) & complete_mask
        avg_days = float(np.mean(durations[passed_mask]))

    return {
        "pass_rate": pass_rate,
        "avg_days_to_pass": avg_days,
        "passes_eval": pass_rate >= 0.50,
        "equity_path_verified": True,
        "observation_days": APEX_EVAL_ACCESS_DAYS,
        "complete_count": count,
        "censored_count": censored_count,
        "expiry_days": APEX_EVAL_ACCESS_DAYS,
    }


# ==============================================================================
# Firm-specific PA simulation wrapper
# ==============================================================================

def run_pa_sim_firm(
    trades_df: pd.DataFrame,
    instrument: str,
    firm_config: FirmConfig,
    strategy_contracts: float = 1.0,
    lookback_days: int = 90,
    lifecycle_contract: Optional[PALifecycleContract] = None,
    lifecycle_strategy_identity: Optional[str] = None,
    expected_equity_path_contract: Optional[Mapping[str, str]] = None,
) -> dict:
    """Run PA simulation with firm-specific rules.

    Uses the firm's pa_consistency_threshold instead of the Apex default.
    For locked drawdown firms (Tradeify), the EOD drawdown is actually MORE
    favorable than Apex intraday — so Apex scores are a conservative lower bound.

    Returns dict matching _run_pa_simulation output format.
    """
    lifecycle_error = None
    if lifecycle_contract is None:
        lifecycle_error = (
            "product, plan and effective rule contract were not supplied"
        )
    elif not lifecycle_strategy_identity:
        lifecycle_error = "fixed strategy identity was not supplied"
        lifecycle_contract = None
    else:
        lifecycle_error = _lifecycle_contract_compatibility_error(
            firm_config, strategy_contracts, lifecycle_contract
        )
        if lifecycle_error is not None:
            lifecycle_contract = None
    unavailable_cash = _unsupported_pa_cash_metrics(
        lifecycle_error or "cash lifecycle unavailable before validated trade input"
    )

    if trades_df is None or trades_df.empty or len(trades_df) < 10:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0,
            "cash_lifecycle": unavailable_cash,
            "cash_lifecycle_starts": (),
            "pa_economic_score": None,
            **_horizon_result(0, lookback_days),
        }

    df = trades_df.copy()
    df["CloseTime"] = pd.to_datetime(df["CloseTime"], utc=True)
    df = df.sort_values("CloseTime", kind="stable")
    df["DateInt"] = trading_session_ordinals(
        df["CloseTime"], calendar_id=firm_config.session_calendar_id
    )

    if "MAE" not in df.columns:
        df["MAE"] = df["Profit"].apply(lambda x: abs(x) if x < 0 else 0.0)

    end_date = df["CloseTime"].max()
    start_limit = end_date - timedelta(days=lookback_days)
    sim_data = df[df["CloseTime"] >= (start_limit - timedelta(days=30))]

    if sim_data.empty:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0,
            "cash_lifecycle": unavailable_cash,
            "cash_lifecycle_starts": (),
            "pa_economic_score": None,
            **_horizon_result(0, lookback_days),
        }

    unique_dates = sim_data[sim_data["CloseTime"] >= start_limit]["DateInt"].unique()
    if len(unique_dates) == 0:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0,
            "cash_lifecycle": unavailable_cash,
            "cash_lifecycle_starts": (),
            "pa_economic_score": None,
            **_horizon_result(0, lookback_days),
        }

    start_indices, censored_count, complete_mask = _bounded_start_indices(
        sim_data["DateInt"].values.astype(np.int64),
        unique_dates.astype(np.int64),
        int(sim_data["DateInt"].max()),
        lookback_days,
    )

    profits_arr = sim_data["Profit"].values.astype(np.float64)
    dates_arr = sim_data["DateInt"].values.astype(np.int64)
    mae_arr = sim_data["MAE"].values.astype(np.float64)
    transaction_costs = _transaction_costs_for_eval(sim_data)
    path_values, path_offsets, paths_verified = _equity_paths_for_simulation(
        sim_data, expected_equity_path_contract
    )
    if not paths_verified or transaction_costs is None:
        return {
            "survival_rate": 0.0, "avg_payout_cycles": 0.0,
            "avg_total_extracted": 0.0, "consistency_violation_rate": 0.0,
            "pa_score": 0.0, "equity_path_verified": False,
            "cash_lifecycle": _unsupported_pa_cash_metrics("unverified equity-path data"),
            "cash_lifecycle_starts": (),
            "pa_economic_score": None,
            **_horizon_result(censored_count, lookback_days),
        }

    # Contract scaling ratios
    pa_max = firm_config.pa_max_contracts
    pa_start = firm_config.pa_scaling_start_contracts
    effective_contracts = max(strategy_contracts, 0.1)
    max_ratio = min(1.0, pa_max / effective_contracts)
    start_ratio = min(max_ratio, pa_start / effective_contracts)

    safety_net = float(
        firm_config.account_size - firm_config.trailing_drawdown
        + firm_config.safety_net_buffer
    )
    dd_type = 0 if firm_config.drawdown_type == "intraday" else 1

    # Use the firm's PA consistency threshold
    pa_consistency = firm_config.pa_consistency_threshold
    if pa_consistency <= 0:
        # No consistency rule — use 1.0 so the check never triggers
        pa_consistency = 1.0

    survived_arr, cycles_arr, extracted_arr, violations_arr = run_equity_path_pa_batch(
        profits_arr, dates_arr, mae_arr, start_indices,
        float(firm_config.account_size),
        firm_config.trailing_drawdown,
        safety_net,
        max_ratio,
        start_ratio,
        pa_consistency,
        firm_config.payout_qualifying_days,
        firm_config.payout_min_day_profit,
        dd_type,
        firm_config.daily_loss_limit,
        transaction_costs,
        path_values,
        path_offsets,
        lookback_days,
    )

    count = int(np.sum(complete_mask))
    survival_rate = float(np.sum(survived_arr[complete_mask])) / count if count > 0 else 0.0
    avg_cycles = float(np.mean(cycles_arr[complete_mask])) if count > 0 else 0.0
    avg_extracted = float(np.mean(extracted_arr[complete_mask])) if count > 0 else 0.0

    total_violations = float(np.sum(violations_arr[complete_mask]))
    total_cycles_attempted = float(np.sum(cycles_arr[complete_mask])) + total_violations
    violation_rate = (
        total_violations / total_cycles_attempted
        if total_cycles_attempted > 0
        else 0.0
    )

    # PA composite score (same formula as Apex for comparability)
    survival_score = survival_rate * 50
    cycle_score = min(30, avg_cycles * 10)
    consistency_score = max(0, 20 * (1.0 - violation_rate))
    pa_score = survival_score + cycle_score + consistency_score

    if lifecycle_contract is None:
        cash_lifecycle = unavailable_cash
        cash_lifecycle_starts = ()
        pa_economic_score = None
    else:
        cash_lifecycle, cash_lifecycle_starts = run_pa_cash_lifecycle_batch(
            profits_arr, dates_arr, mae_arr, start_indices[complete_mask],
            transaction_costs, path_values, path_offsets, lifecycle_contract,
            follow_up_days=lookback_days,
            complete_horizons_verified=True,
            strategy_identity=lifecycle_strategy_identity,
        )
        cash_lifecycle_starts = tuple(
            result.to_dict() for result in cash_lifecycle_starts
        )
        pa_economic_score = (
            economic_score(cash_lifecycle)
            if cash_lifecycle.get("supported") is True
            else None
        )

    return {
        "survival_rate": survival_rate,
        "avg_payout_cycles": avg_cycles,
        "avg_total_extracted": avg_extracted,
        "consistency_violation_rate": violation_rate,
        "pa_score": pa_score,
        "cash_lifecycle": cash_lifecycle,
        "cash_lifecycle_starts": cash_lifecycle_starts,
        "pa_economic_score": pa_economic_score,
        "legacy_proxy_version": LEGACY_PA_PROXY_VERSION,
        "equity_path_verified": True,
        "observation_days": lookback_days,
        "complete_count": count,
        "censored_count": censored_count,
    }


# ==============================================================================
# Contract compatibility check
# ==============================================================================

def check_contract_compatibility(
    instrument_id: str,
    contract_size: float,
    firm_config: FirmConfig,
) -> bool:
    """Check if a winner's contract size is compatible with a firm's limits.

    Returns True if the strategy can trade within the firm's contract limits.
    Also checks suspended instruments.
    """
    base_symbol = instrument_id.split(".")[0]

    # Check suspended instruments
    if base_symbol in firm_config.suspended_instruments:
        return False

    # Contract size must be <= firm's eval max contracts
    if contract_size > firm_config.eval_max_contracts:
        return False

    return True


# ==============================================================================
# Top-level scoring entry point
# ==============================================================================

def score_winner_for_firm(
    winner_id: str,
    firm: str,
    account_size: int,
    db_session,
    *,
    lifecycle_contract: Optional[PALifecycleContract] = None,
) -> dict:
    """Score a winner against a specific firm's rules.

    Loads the winner's parameters and strategy, generates trades via backtest,
    then runs eval and PA simulations with firm-specific configs.

    Args:
        winner_id: UUID of the winner
        firm: Firm name ("tradeify", "bulenox", "mffu")
        account_size: Account size (50000, 100000)
        db_session: SQLAlchemy session

    Returns:
        Dict with eval and PA results, or error info.
    """
    from sqlalchemy import text
    from src.data.loader import DataLoader
    from src.strategies import get_strategy
    from src.backtest.vectorized import VectorizedBacktester
    from src.config import SLIPPAGE_TIERS

    firm_config = get_firm_config(firm, account_size)

    # Load winner from DB
    row = db_session.execute(
        text("""
            SELECT w.strategy_type_id, w.instrument_id, w.parameters,
                   w.apex_potential_score, w.winner_mode
            FROM winners w
            WHERE w.id = :wid
        """),
        {"wid": winner_id},
    ).fetchone()

    if row is None:
        return {"error": f"Winner {winner_id} not found"}

    strategy_type_id = row[0]
    instrument_id = row[1]
    params = row[2] if isinstance(row[2], dict) else {}
    apex_score = float(row[3] or 0)
    winner_mode = row[4] or "eval"

    base_symbol = instrument_id.split(".")[0]

    # Contract compatibility check
    contract_size = float(params.get("contract_size", 1.0))
    lifecycle_strategy_identity = (
        f"winner:{winner_id};strategy:{strategy_type_id};contracts:{contract_size:g}"
    )
    if lifecycle_contract is None:
        lifecycle_contract, _lifecycle_error = canonical_pa_lifecycle_contract_for_firm(
            firm_config, contract_size
        )
    compatible = check_contract_compatibility(instrument_id, contract_size, firm_config)

    if not compatible:
        return {
            "error": None,
            "contract_compatible": False,
            "eval_pass_rate": 0.0,
            "eval_avg_days": 0.0,
            "eval_score": 0.0,
            "pa_survival_rate": 0.0,
            "pa_avg_cycles": 0.0,
            "pa_avg_extracted": 0.0,
            "pa_score": 0.0,
            "pa_violation_rate": 0.0,
            "pa_economic_score": None,
            "pa_cash_lifecycle": _unsupported_pa_cash_metrics(
                "contract-incompatible strategy size or instrument"
            ),
            "pa_cash_lifecycle_starts": (),
            "apex_score": apex_score,
            "winner_mode": winner_mode,
            "news_safe": None,
            "news_pct_pnl": None,
            "news_n_trades_in_lockout": None,
            "session_calendar_contract": trading_session_contract(firm_config.session_calendar_id),
            "simulation_contract": firm_simulation_contract(
                firm_config, contract_size, lifecycle_contract
            ),
        }

    # Get instrument config for backtesting
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base_symbol, {})
    if not apex_cfg:
        return {"error": f"No instrument config for {base_symbol}"}

    inst_config = build_instrument_backtest_config(
        base_symbol,
        apex_cfg,
        slippage_eta=SLIPPAGE_TIERS.get("standard", 0.1),
        # #1899 producer cutover: use the corrected round-trip cost model and
        # explicit baseline fill contract.  ``historical_replay`` is reserved
        # for reproducing old score artifacts and must never label new cash
        # economics.
        historical_replay=False,
        fill_profile="baseline",
    )

    # Load strategy and data
    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return {"error": str(e)}

    loader = DataLoader()
    params_copy = params.copy()
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(base_symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(base_symbol)
            data = df_1m
    except Exception as e:
        return {"error": f"Data load: {e}"}

    if df_1m.empty:
        return {"error": f"No data for {base_symbol}"}

    # Issue #767: capture the actual max bar timestamp of the data used in THIS
    # scoring run so the writer can keep winner_firm_scores.data_end_timestamp
    # fresh on every rescore (FindStrategy's freshness gate reads this column).
    data_end_timestamp = df_1m.index.max()
    requested_timeframes = tfs if (is_mtf or base_tf != "1m") else ["1m"]
    dataset_provenance = loader.get_dataset_provenance(
        base_symbol, frame=df_1m, timeframes=requested_timeframes
    )
    if not str(dataset_provenance.get("dataset_hash") or "").strip():
        raise RuntimeError("dataset provenance is missing its immutable dataset_hash")

    # Generate signals
    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        return {"error": f"Signal gen: {e}"}

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    # Run backtest
    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(
            df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        return {"error": f"Backtest: {e}"}

    if trades_df is None or trades_df.empty:
        news_exposure = (
            compute_news_exposure(trades_df, firm)
            if firm == "bulenox"
            else None
        )
        return {
            "error": None,
            "contract_compatible": compatible,
            "eval_pass_rate": 0.0,
            "eval_avg_days": 0.0,
            "eval_score": 0.0,
            "pa_survival_rate": 0.0,
            "pa_avg_cycles": 0.0,
            "pa_avg_extracted": 0.0,
            "pa_score": 0.0,
            "pa_violation_rate": 0.0,
            "pa_economic_score": None,
            "pa_cash_lifecycle": _unsupported_pa_cash_metrics("no backtest trades"),
            "pa_cash_lifecycle_starts": (),
            "apex_score": apex_score,
            "winner_mode": winner_mode,
            "data_end_timestamp": data_end_timestamp,
            "news_safe": (
                bool(news_exposure["news_safe"]) if news_exposure is not None else None
            ),
            "news_pct_pnl": (
                float(news_exposure["pct_pnl_in_lockout"])
                if news_exposure is not None else None
            ),
            "news_n_trades_in_lockout": (
                int(news_exposure["n_trades_in_lockout"])
                if news_exposure is not None else None
            ),
            "session_calendar_contract": trading_session_contract(firm_config.session_calendar_id),
            "simulation_contract": firm_simulation_contract(
                firm_config, contract_size, lifecycle_contract
            ),
            "backtest_execution_contract": getattr(bt, "execution_assumptions", None),
        }

    if contract_size != 1.0:
        try:
            trades_df = scale_trades_for_contract_size(trades_df, contract_size, instrument_id)
        except (TypeError, ValueError) as error:
            return {"error": f"Contract scaling: {error}"}

    expected_equity_path_contract = _equity_path_contract_from_backtester(bt)

    # Run firm-specific eval simulation
    eval_result = run_eval_sim_firm(
        trades_df, instrument_id, firm_config, lookback_days=90,
        expected_equity_path_contract=expected_equity_path_contract,
    )

    # Run firm-specific PA simulation
    pa_kwargs = {
        "strategy_contracts": contract_size,
        "lookback_days": 90,
        "expected_equity_path_contract": expected_equity_path_contract,
    }
    if lifecycle_contract is not None:
        pa_kwargs.update({
            "lifecycle_contract": lifecycle_contract,
            "lifecycle_strategy_identity": lifecycle_strategy_identity,
        })
    pa_result = run_pa_sim_firm(
        trades_df, instrument_id, firm_config, **pa_kwargs,
    )

    if not eval_result.get("equity_path_verified", False) or not pa_result.get("equity_path_verified", False):
        return {
            "error": "Ineligible equity-path data",
            "contract_compatible": compatible,
            "apex_score": apex_score,
            "winner_mode": winner_mode,
            "data_end_timestamp": data_end_timestamp,
            "session_calendar_contract": trading_session_contract(firm_config.session_calendar_id),
            "simulation_contract": firm_simulation_contract(
                firm_config, contract_size, lifecycle_contract
            ),
            "backtest_execution_contract": getattr(bt, "execution_assumptions", None),
        }

    # Compute market edge for eval scoring
    market_edge = calculate_market_edge(
        trades_df,
        evaluated_bars=df_1m,
        capital_denominator=float(firm_config.account_size),
        session_calendar_id=firm_config.session_calendar_id,
    )
    news_exposure = compute_news_exposure(trades_df, firm) if firm == "bulenox" else None

    # Compute scores using the standard scoring functions
    eval_score = score_for_eval(
        {"pass_rate_90d": eval_result["pass_rate"], "avg_days_to_pass": eval_result["avg_days_to_pass"]},
        market_edge,
    )
    # Preserve the historical bounded PA score for existing analytics.  The
    # corrected cash objective is published separately as pa_economic_score and
    # winner_economic_evaluations; changing this column to dollar units would
    # silently corrupt every legacy consumer that still assumes a 0-100 score.
    pa_score_val = score_for_pa(
        {
            "survival_rate_90d": pa_result["survival_rate"],
            "avg_total_extracted": pa_result["avg_total_extracted"],
            "avg_payout_cycles": pa_result["avg_payout_cycles"],
            "consistency_violation_rate": pa_result["consistency_violation_rate"],
        },
    )

    return {
        "error": None,
        "contract_compatible": compatible,
        "eval_pass_rate": eval_result["pass_rate"],
        "eval_avg_days": eval_result["avg_days_to_pass"],
        "eval_score": eval_score,
        "pa_survival_rate": pa_result["survival_rate"],
        "pa_avg_cycles": pa_result["avg_payout_cycles"],
        "pa_avg_extracted": pa_result["avg_total_extracted"],
        "pa_score": pa_score_val,
        "pa_violation_rate": pa_result["consistency_violation_rate"],
        # New versioned economics remain separate from pa_avg_extracted and the
        # persisted legacy score until #1899 performs the epoch migration.
        "pa_economic_score": pa_result.get("pa_economic_score"),
        "pa_cash_lifecycle": pa_result.get(
            "cash_lifecycle",
            _unsupported_pa_cash_metrics("legacy PA adapter result"),
        ),
        "pa_cash_lifecycle_starts": pa_result.get("cash_lifecycle_starts", ()),
        "apex_score": apex_score,
        "winner_mode": winner_mode,
        "data_end_timestamp": data_end_timestamp,
        "news_safe": (
            bool(news_exposure["news_safe"]) if news_exposure is not None else None
        ),
        "news_pct_pnl": (
            float(news_exposure["pct_pnl_in_lockout"])
            if news_exposure is not None else None
        ),
        "news_n_trades_in_lockout": (
            int(news_exposure["n_trades_in_lockout"])
            if news_exposure is not None else None
        ),
        "session_calendar_contract": trading_session_contract(firm_config.session_calendar_id),
        "simulation_contract": firm_simulation_contract(
            firm_config, contract_size, lifecycle_contract
        ),
        "backtest_execution_contract": bt.execution_assumptions,
        "dataset_provenance": dataset_provenance,
        "strategy_contracts": contract_size,
        "score_epoch": FIRM_SCORE_EPOCH,
        "economic_evaluation_version": FIRM_ECONOMIC_EVALUATION_VERSION,
    }


# ==============================================================================
# Batched scoring — share data load + backtest across firms × account sizes
# ==============================================================================

def score_winner_all_firms_batched(
    winner_id: str,
    firm_size_pairs: list,  # [(firm, account_size), ...]
    winner_row,
    *,
    lifecycle_contracts: Optional[
        Mapping[tuple[str, int], PALifecycleContract]
    ] = None,
    backtest_only: bool = False,
    data_loader=None,
) -> dict:
    """Score a winner against many (firm, account_size) pairs with a shared
    backtest. The expensive work (data load, signal generation, backtest) runs
    once; per-pair work is just the eval/PA Numba sims.

    Returns: {(firm, account_size): result_dict}, plus a special key
    "__meta__": {"data_end_timestamp": Timestamp, "trade_count": int,
    "backtest_execution_contract": dict, "dataset_provenance": dict}.

    ``backtest_only`` returns the corrected, scaled trade paths and exact
    provenance under ``__backtest__`` before any firm scoring. The attended
    evaluation publisher uses this pure replay path without updating PA scores.
    """
    from src.data.loader import DataLoader
    from src.strategies import get_strategy
    from src.backtest.vectorized import VectorizedBacktester
    from src.config import SLIPPAGE_TIERS

    results = {}

    # Resolve firm configs up front so an unknown firm errors immediately
    configs = {}
    for firm, size in firm_size_pairs:
        try:
            configs[(firm, size)] = get_firm_config(firm, size)
        except KeyError as e:
            results[(firm, size)] = {"error": str(e)}
    valid_pairs = [p for p in firm_size_pairs if p in configs]
    if not valid_pairs:
        return results

    if winner_row is None:
        for p in valid_pairs:
            results[p] = {"error": f"Winner {winner_id} not found"}
        return results

    strategy_type_id = winner_row[0]
    instrument_id = winner_row[1]
    params = winner_row[2] if isinstance(winner_row[2], dict) else {}
    apex_score = float(winner_row[3] or 0)
    winner_mode = winner_row[4] or "eval"
    base_symbol = instrument_id.split(".")[0]
    contract_size = float(params.get("contract_size", 1.0))
    lifecycle_strategy_identity = (
        f"winner:{winner_id};strategy:{strategy_type_id};contracts:{contract_size:g}"
    )
    lifecycle_contracts = lifecycle_contracts or {}

    # Instrument config for backtester
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base_symbol, {})
    if not apex_cfg:
        for p in valid_pairs:
            results[p] = {"error": f"No instrument config for {base_symbol}"}
        return results

    inst_config = build_instrument_backtest_config(
        base_symbol,
        apex_cfg,
        slippage_eta=SLIPPAGE_TIERS.get("standard", 0.1),
        # Corrected producer epoch; historical replay is only for old artifact
        # reproduction and cannot support new lifecycle economics.
        historical_replay=False,
        fill_profile="baseline",
    )

    # Load strategy
    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        for p in valid_pairs:
            results[p] = {"error": str(e)}
        return results

    # Load data + backtest ONCE
    loader = data_loader or DataLoader()
    params_copy = params.copy()
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1
    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(base_symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(base_symbol)
            data = df_1m
    except Exception as e:
        for p in valid_pairs:
            results[p] = {"error": f"Data load: {e}"}
        return results

    if df_1m is None or df_1m.empty:
        for p in valid_pairs:
            results[p] = {"error": f"No data for {base_symbol}"}
        return results

    data_end_timestamp = df_1m.index.max()
    requested_timeframes = tfs if (is_mtf or base_tf != "1m") else ["1m"]
    dataset_provenance = loader.get_dataset_provenance(
        base_symbol, frame=df_1m, timeframes=requested_timeframes
    )
    if not str(dataset_provenance.get("dataset_hash") or "").strip():
        raise RuntimeError("dataset provenance is missing its immutable dataset_hash")
    calendar_contracts = {
        f"{firm}:{size}": trading_session_contract(
            configs[(firm, size)].session_calendar_id
        )
        for firm, size in valid_pairs
    }
    calendar_ids = {
        contract["calendar_id"] for contract in calendar_contracts.values()
    }

    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        for p in valid_pairs:
            results[p] = {"error": f"Signal gen: {e}"}
        return results

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))
    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(
            df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        for p in valid_pairs:
            results[p] = {"error": f"Backtest: {e}"}
        return results

    if trades_df is None or trades_df.empty:
        empty = {
            "error": None,
            "contract_compatible": True,
            "eval_pass_rate": 0.0, "eval_avg_days": 0.0, "eval_score": 0.0,
            "pa_survival_rate": 0.0, "pa_avg_cycles": 0.0,
            "pa_avg_extracted": 0.0, "pa_score": 0.0,
            "pa_violation_rate": 0.0,
            "pa_economic_score": None,
            "pa_cash_lifecycle": _unsupported_pa_cash_metrics("no backtest trades"),
            "pa_cash_lifecycle_starts": (),
            "apex_score": apex_score, "winner_mode": winner_mode,
        }
        for p in valid_pairs:
            firm = p[0]
            exposure = compute_news_exposure(trades_df, firm) if firm == "bulenox" else None
            results[p] = {
                **empty,
                "session_calendar_contract": trading_session_contract(
                    configs[p].session_calendar_id
                ),
                "simulation_contract": firm_simulation_contract(
                    configs[p], contract_size, lifecycle_contracts.get(p)
                ),
                "news_safe": (
                    bool(exposure["news_safe"]) if exposure is not None else None
                ),
                "news_pct_pnl": (
                    float(exposure["pct_pnl_in_lockout"])
                    if exposure is not None else None
                ),
                "news_n_trades_in_lockout": (
                    int(exposure["n_trades_in_lockout"])
                    if exposure is not None else None
                ),
            }
        results["__meta__"] = {
            "data_end_timestamp": data_end_timestamp,
            "trade_count": 0,
            "session_calendar_contract": (
                next(iter(calendar_contracts.values()))
                if len(calendar_ids) == 1 and calendar_contracts
                else None
            ),
            "session_calendar_contracts": calendar_contracts,
            "backtest_execution_contract": getattr(bt, "execution_assumptions", None),
        }
        return results

    if contract_size != 1.0:
        try:
            trades_df = scale_trades_for_contract_size(trades_df, contract_size, instrument_id)
        except (TypeError, ValueError) as error:
            for pair in valid_pairs:
                results[pair] = {"error": f"Contract scaling: {error}"}
            return results

    expected_equity_path_contract = _equity_path_contract_from_backtester(bt)

    if backtest_only:
        return {"__backtest__": {
            "trades": trades_df,
            "market_bar_index": df_1m.index,
            "market_session_days": {
                calendar: sorted(set(int(day) for day in trading_session_ordinals(df_1m.index, calendar)))
                for calendar in {configs[pair].session_calendar_id for pair in valid_pairs}
            },
            "data_end_timestamp": data_end_timestamp,
            "dataset_provenance": dataset_provenance,
            "backtest_execution_contract": bt.execution_assumptions,
            "equity_path_contract": expected_equity_path_contract,
            "strategy_contracts": contract_size,
            "winner_mode": winner_mode,
            "parameters": params,
        }}

    # Market-edge metrics are calendar-dependent. Keep the selected session
    # calendar in the cache key so future firm/product calendars cannot reuse
    # a result computed under a different session boundary.
    market_edges_by_account_size = {}
    bulenox_exposure = compute_news_exposure(trades_df, "bulenox")

    # Per (firm, size): check compatibility, then run eval + PA sims
    for (firm, size) in valid_pairs:
        firm_config = configs[(firm, size)]
        lifecycle_contract = lifecycle_contracts.get((firm, size))
        session_calendar_contract = trading_session_contract(
            firm_config.session_calendar_id
        )
        simulation_contract = firm_simulation_contract(
            firm_config, contract_size, lifecycle_contract
        )
        compatible = check_contract_compatibility(instrument_id, contract_size, firm_config)
        news_safe = None
        news_pct_pnl = None
        news_n_trades_in_lockout = None
        if firm == "bulenox":
            news_safe = bool(bulenox_exposure["news_safe"])
            news_pct_pnl = float(bulenox_exposure["pct_pnl_in_lockout"])
            news_n_trades_in_lockout = int(
                bulenox_exposure["n_trades_in_lockout"]
            )

        if not compatible:
            results[(firm, size)] = {
                "error": None,
                "contract_compatible": False,
                "eval_pass_rate": 0.0, "eval_avg_days": 0.0, "eval_score": 0.0,
                "pa_survival_rate": 0.0, "pa_avg_cycles": 0.0,
                "pa_avg_extracted": 0.0, "pa_score": 0.0,
                "pa_violation_rate": 0.0,
                "pa_economic_score": None,
                "pa_cash_lifecycle": _unsupported_pa_cash_metrics(
                    "contract-incompatible strategy size or instrument"
                ),
                "pa_cash_lifecycle_starts": (),
                "apex_score": apex_score, "winner_mode": winner_mode,
                "news_safe": news_safe,
                "news_pct_pnl": news_pct_pnl,
                "news_n_trades_in_lockout": news_n_trades_in_lockout,
                "session_calendar_contract": session_calendar_contract,
                "simulation_contract": simulation_contract,
            }
            continue

        try:
            market_edge_key = (
                firm_config.account_size,
                firm_config.session_calendar_id,
            )
            market_edge = market_edges_by_account_size.get(market_edge_key)
            if market_edge is None:
                market_edge = calculate_market_edge(
                    trades_df,
                    evaluated_bars=df_1m,
                    capital_denominator=float(firm_config.account_size),
                    session_calendar_id=firm_config.session_calendar_id,
                )
                market_edges_by_account_size[market_edge_key] = market_edge
            eval_result = run_eval_sim_firm(
                trades_df,
                instrument_id,
                firm_config,
                lookback_days=90,
                expected_equity_path_contract=expected_equity_path_contract,
            )
            pa_kwargs = {
                "strategy_contracts": contract_size,
                "lookback_days": 90,
                "expected_equity_path_contract": expected_equity_path_contract,
            }
            if lifecycle_contract is not None:
                pa_kwargs.update({
                    "lifecycle_contract": lifecycle_contract,
                    "lifecycle_strategy_identity": lifecycle_strategy_identity,
                })
            pa_result = run_pa_sim_firm(
                trades_df, instrument_id, firm_config, **pa_kwargs,
            )
            if not eval_result.get("equity_path_verified", False) or not pa_result.get("equity_path_verified", False):
                results[(firm, size)] = {
                    "error": "Ineligible equity-path data",
                    "contract_compatible": True,
                    "apex_score": apex_score,
                    "winner_mode": winner_mode,
                    "session_calendar_contract": session_calendar_contract,
                    "simulation_contract": simulation_contract,
                }
                continue
            eval_score = score_for_eval(
                {"pass_rate_90d": eval_result["pass_rate"],
                 "avg_days_to_pass": eval_result["avg_days_to_pass"]},
                market_edge,
            )
            # Keep pa_score as the legacy bounded analytic.  Corrected
            # unconditional cash is independently versioned and persisted by
            # the producer; purchase consumers must read that contract.
            pa_score_val = score_for_pa(
                {
                    "survival_rate_90d": pa_result["survival_rate"],
                    "avg_total_extracted": pa_result["avg_total_extracted"],
                    "avg_payout_cycles": pa_result["avg_payout_cycles"],
                    "consistency_violation_rate": pa_result["consistency_violation_rate"],
                },
            )
            results[(firm, size)] = {
                "error": None,
                "contract_compatible": True,
                "eval_pass_rate": eval_result["pass_rate"],
                "eval_avg_days": eval_result["avg_days_to_pass"],
                "eval_score": eval_score,
                "pa_survival_rate": pa_result["survival_rate"],
                "pa_avg_cycles": pa_result["avg_payout_cycles"],
                "pa_avg_extracted": pa_result["avg_total_extracted"],
                "pa_score": pa_score_val,
                "pa_violation_rate": pa_result["consistency_violation_rate"],
                "pa_economic_score": pa_result.get("pa_economic_score"),
                "pa_cash_lifecycle": pa_result.get(
                    "cash_lifecycle",
                    _unsupported_pa_cash_metrics("legacy PA adapter result"),
                ),
                "pa_cash_lifecycle_starts": pa_result.get(
                    "cash_lifecycle_starts", ()
                ),
                "apex_score": apex_score,
                "winner_mode": winner_mode,
                "news_safe": news_safe,
                "news_pct_pnl": news_pct_pnl,
                "news_n_trades_in_lockout": news_n_trades_in_lockout,
                "session_calendar_contract": session_calendar_contract,
                "simulation_contract": simulation_contract,
                "backtest_execution_contract": bt.execution_assumptions,
                "score_epoch": FIRM_SCORE_EPOCH,
                "economic_evaluation_version": FIRM_ECONOMIC_EVALUATION_VERSION,
            }
        except Exception as e:
            results[(firm, size)] = {"error": f"Sim: {e}"}

    results["__meta__"] = {
        "data_end_timestamp": data_end_timestamp,
        "trade_count": int(len(trades_df)),
        # A scalar is retained for homogeneous callers. Mixed-calendar batches
        # must consume the per-pair map instead of silently trusting pair[0].
        "session_calendar_contract": (
            next(iter(calendar_contracts.values()))
            if len(calendar_ids) == 1 and calendar_contracts
            else None
        ),
        "session_calendar_contracts": calendar_contracts,
        "backtest_execution_contract": bt.execution_assumptions,
        "dataset_provenance": dataset_provenance,
    }
    return results
