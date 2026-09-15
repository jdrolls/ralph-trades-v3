"""Pure, versioned funded-account cash lifecycle simulation.

This module deliberately contains no database or network access.  It models the
owner's cash objective separately from account survival: a settled payout stays
received cash even if the account subsequently breaches its liquidation floor.

Trade ``terminal_profit`` and ``path_points`` are already net of the backtester's
transaction costs.  ``transaction_cost`` is provenance only and is never
subtracted here, preventing brokerage costs from being charged twice.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from functools import lru_cache
import math
from typing import Iterable, Literal, Mapping, Sequence

import numpy as np
from pandas.tseries.holiday import USFederalHolidayCalendar
from numba import njit


PA_LIFECYCLE_VERSION = "pa-cash-lifecycle-v1"
PA_RESULT_VERSION = "pa-cash-result-v1"
WITHDRAWAL_POLICY_VERSION = "earliest-valid-maximum-v1"


@lru_cache(maxsize=128)
def _bank_holidays(year: int) -> frozenset[int]:
    return frozenset(
        day.date().toordinal() for day in USFederalHolidayCalendar().holidays(
            start=f"{year}-01-01", end=f"{year}-12-31",
        )
    )


def payout_settlement_day(request_day: int, rule: PayoutRule) -> int:
    """Advance actual receipt time using the contract's declared day unit."""
    if rule.settlement_calendar == "calendar_days":
        return request_day + rule.settlement_delay_days
    remaining = rule.settlement_delay_days
    day = request_day
    while remaining:
        day += 1
        civil = date.fromordinal(day)
        if civil.weekday() < 5 and day not in _bank_holidays(civil.year):
            remaining -= 1
    return day


class LifecycleContractError(ValueError):
    """Raised when a rule bundle is incomplete or internally inconsistent."""


@dataclass(frozen=True)
class SplitTier:
    """Trader share for cumulative gross withdrawals up to ``gross_limit``.

    ``gross_limit=None`` is the unbounded final tier.  Limits are cumulative,
    not per-payout ordinals.
    """

    gross_limit: float | None
    trader_share: float


@dataclass(frozen=True)
class ScalingTier:
    """Next-session size and DLL selected from an EOD balance threshold."""

    minimum_balance: float
    contract_ratio: float
    daily_loss_limit: float


@dataclass(frozen=True)
class PayoutRule:
    qualifying_days: int
    minimum_qualifying_profit: float
    consistency_threshold: float | None
    consistency_equality: Literal["allowed", "blocked"]
    minimum_gross: float
    reserve_balance: float
    ordinal_caps: tuple[float | None, ...]
    cap_after_schedule: float | None
    split_tiers: tuple[SplitTier, ...]
    request_fraction: float = 1.0
    request_basis: Literal["available_above_reserve", "total_profit"] = (
        "available_above_reserve"
    )
    request_cadence_days: int = 0
    settlement_delay_days: int = 0
    settlement_calendar: Literal["calendar_days", "us_banking_days"] = "calendar_days"
    debit_timing: Literal["request", "settlement"] = "request"
    transfer_cost: float = 0.0
    maximum_payouts: int | None = None
    denied_ordinals: frozenset[int] = frozenset()
    pending_survives_failure: bool = False
    request_weekdays: tuple[int, ...] = ()
    request_monthday_windows: tuple[tuple[int, int], ...] = ()
    consistency_failure_policy: Literal["retain_until_payout"] = (
        "retain_until_payout"
    )


@dataclass(frozen=True)
class PALifecycleContract:
    firm: str
    product: str
    plan: str
    account_size: float
    phase: Literal["pa", "funded", "live"]
    drawdown_mode: Literal["intraday", "eod"]
    trailing_distance: float
    daily_loss_limit: float
    maximum_contract_ratio: float
    starting_contract_ratio: float
    scaling_trigger_balance: float | None
    lock_trigger_balance: float | None
    locked_floor_balance: float | None
    post_payout_floor_balance: float | None
    payout: PayoutRule
    rule_version: str
    effective_date: str
    evidence: tuple[str, ...]
    session_calendar_id: str
    scaling_tiers: tuple[ScalingTier, ...] = ()
    scaling_tiers_sticky: bool = False
    account_expiry_days: int | None = None
    inactivity_window_days: int | None = None
    inactivity_required_profit_days: int | None = None
    inactivity_min_day_profit: float | None = None
    lifecycle_version: str = PA_LIFECYCLE_VERSION
    withdrawal_policy_version: str = WITHDRAWAL_POLICY_VERSION

    def validate(self) -> None:
        """Fail loudly when a rule bundle could fabricate economic evidence."""

        identity = (self.firm, self.product, self.plan, self.rule_version,
                    self.effective_date)
        if any(not value.strip() for value in identity) or not self.evidence:
            raise LifecycleContractError(
                "firm/product/plan/rule version/effective date/evidence are required"
            )
        if self.phase not in {"pa", "funded", "live"}:
            raise LifecycleContractError("phase must be pa, funded, or live")
        if self.drawdown_mode not in {"intraday", "eod"}:
            raise LifecycleContractError("drawdown mode must be intraday or eod")
        if self.payout.consistency_equality not in {"allowed", "blocked"}:
            raise LifecycleContractError("consistency equality rule is invalid")
        if self.payout.request_basis not in {
            "available_above_reserve", "total_profit"
        }:
            raise LifecycleContractError("payout request basis is invalid")
        if self.payout.debit_timing not in {"request", "settlement"}:
            raise LifecycleContractError("payout debit timing is invalid")
        if self.payout.consistency_failure_policy != "retain_until_payout":
            raise LifecycleContractError(
                "unsupported consistency failure/reset policy"
            )
        if not self.session_calendar_id.strip():
            raise LifecycleContractError("session calendar identity is required")
        numbers = (
            self.account_size,
            self.trailing_distance,
            self.daily_loss_limit,
            self.maximum_contract_ratio,
            self.starting_contract_ratio,
            self.payout.minimum_qualifying_profit,
            self.payout.minimum_gross,
            self.payout.reserve_balance,
            self.payout.request_fraction,
            self.payout.transfer_cost,
        )
        if any(not math.isfinite(value) for value in numbers):
            raise LifecycleContractError("all numeric lifecycle rules must be finite")
        optional_balances = (
            self.scaling_trigger_balance,
            self.lock_trigger_balance,
            self.locked_floor_balance,
            self.post_payout_floor_balance,
        )
        if any(value is not None and not math.isfinite(value)
               for value in optional_balances):
            raise LifecycleContractError(
                "optional scaling, lock and post-payout balances must be finite"
            )
        if self.account_size <= 0 or self.trailing_distance <= 0:
            raise LifecycleContractError("account size and trailing distance must be positive")
        if self.daily_loss_limit < 0:
            raise LifecycleContractError("daily loss limit cannot be negative")
        if not 0 < self.starting_contract_ratio <= self.maximum_contract_ratio <= 1:
            raise LifecycleContractError("contract ratios must satisfy 0 < start <= max <= 1")
        previous_tier_balance = -math.inf
        for tier in self.scaling_tiers:
            if (not math.isfinite(tier.minimum_balance)
                    or tier.minimum_balance <= previous_tier_balance):
                raise LifecycleContractError("scaling tier balances must be finite and increasing")
            if (not math.isfinite(tier.contract_ratio)
                    or not 0 < tier.contract_ratio <= self.maximum_contract_ratio):
                raise LifecycleContractError("scaling tier ratios must be in (0, maximum]")
            if not math.isfinite(tier.daily_loss_limit) or tier.daily_loss_limit < 0:
                raise LifecycleContractError("scaling tier DLL must be finite and non-negative")
            previous_tier_balance = tier.minimum_balance
        if (self.lock_trigger_balance is None) != (self.locked_floor_balance is None):
            raise LifecycleContractError("drawdown lock trigger and floor must be supplied together")
        if self.lock_trigger_balance is not None:
            assert self.locked_floor_balance is not None
            if self.lock_trigger_balance <= self.account_size:
                raise LifecycleContractError("drawdown lock trigger must exceed starting balance")
            if self.locked_floor_balance <= self.account_size - self.trailing_distance:
                raise LifecycleContractError("locked floor must exceed initial liquidation floor")
        if (self.post_payout_floor_balance is not None
                and (not math.isfinite(self.post_payout_floor_balance)
                     or self.post_payout_floor_balance
                     <= self.account_size - self.trailing_distance)):
            raise LifecycleContractError(
                "post-payout floor must be finite and exceed the initial floor"
            )
        payout = self.payout
        if payout.qualifying_days <= 0 or payout.minimum_qualifying_profit < 0:
            raise LifecycleContractError("qualifying-day rules must be non-negative and non-zero")
        if payout.consistency_threshold is not None and not 0 < payout.consistency_threshold <= 1:
            raise LifecycleContractError("consistency threshold must be in (0, 1]")
        if payout.minimum_gross < 0 or payout.reserve_balance < 0:
            raise LifecycleContractError("payout minimum and reserve cannot be negative")
        if not 0 < payout.request_fraction <= 1:
            raise LifecycleContractError("request fraction must be in (0, 1]")
        if payout.request_cadence_days < 0 or payout.settlement_delay_days < 0:
            raise LifecycleContractError("payout timing cannot be negative")
        if payout.settlement_calendar not in {"calendar_days", "us_banking_days"}:
            raise LifecycleContractError("unsupported payout settlement calendar")
        if not isinstance(payout.settlement_delay_days, int) or isinstance(payout.settlement_delay_days, bool):
            raise LifecycleContractError("payout settlement delay must be an integer")
        if payout.transfer_cost < 0:
            raise LifecycleContractError("transfer cost cannot be negative")
        if payout.maximum_payouts is not None and payout.maximum_payouts <= 0:
            raise LifecycleContractError("maximum payouts must be positive")
        if any(day < 0 or day > 6 for day in payout.request_weekdays):
            raise LifecycleContractError("request weekdays must be in [0, 6]")
        if any(start < 1 or end > 31 or start > end
               for start, end in payout.request_monthday_windows):
            raise LifecycleContractError("request month-day windows must be within [1, 31]")
        if self.account_expiry_days is not None and self.account_expiry_days <= 0:
            raise LifecycleContractError("account expiry must be positive")
        inactivity = (
            self.inactivity_window_days,
            self.inactivity_required_profit_days,
            self.inactivity_min_day_profit,
        )
        if any(value is not None for value in inactivity):
            if any(value is None for value in inactivity):
                raise LifecycleContractError("all inactivity rule fields must be supplied together")
            assert self.inactivity_window_days is not None
            assert self.inactivity_required_profit_days is not None
            assert self.inactivity_min_day_profit is not None
            if (self.inactivity_window_days <= 0
                    or self.inactivity_required_profit_days <= 0
                    or not math.isfinite(self.inactivity_min_day_profit)
                    or self.inactivity_min_day_profit < 0):
                raise LifecycleContractError("inactivity rule fields are invalid")
        if any(cap is not None and (not math.isfinite(cap) or cap <= 0)
               for cap in payout.ordinal_caps):
            raise LifecycleContractError("payout caps must be positive finite values")
        if (payout.cap_after_schedule is not None
                and (not math.isfinite(payout.cap_after_schedule)
                     or payout.cap_after_schedule <= 0)):
            raise LifecycleContractError("post-schedule payout cap must be positive and finite")
        if any(ordinal <= 0 for ordinal in payout.denied_ordinals):
            raise LifecycleContractError("denied payout ordinals must be positive")
        if not payout.split_tiers or payout.split_tiers[-1].gross_limit is not None:
            raise LifecycleContractError("split schedule needs an unbounded final tier")
        prior_limit = 0.0
        for index, tier in enumerate(payout.split_tiers):
            if not math.isfinite(tier.trader_share) or not 0 <= tier.trader_share <= 1:
                raise LifecycleContractError("trader shares must be in [0, 1]")
            if tier.gross_limit is not None:
                if not math.isfinite(tier.gross_limit) or tier.gross_limit <= prior_limit:
                    raise LifecycleContractError("split limits must be finite and increasing")
                prior_limit = tier.gross_limit
            elif index != len(payout.split_tiers) - 1:
                raise LifecycleContractError("only the final split tier may be unbounded")


@dataclass(frozen=True)
class TradePath:
    session_day: int
    terminal_profit: float
    path_points: tuple[float, ...]
    transaction_cost: float = 0.0


@dataclass(frozen=True)
class PropCost:
    day: int
    kind: Literal["evaluation", "activation", "renewal", "reset", "payout", "other"]
    amount: float
    incremental: bool = True
    debit_account_equity: bool = False


@dataclass(frozen=True)
class EvaluationHandoff:
    """Explicit eval outcome used to start (or stop) a fresh cash attempt.

    The eval simulator supplies this transition.  The cash model never derives
    a PA result by multiplying independent eval and funded averages, and it
    never reuses trade rows before ``activation_day``.
    """

    purchase_day: int
    decision_day: int
    passed: bool
    evaluation_fee: float
    activation_fee: float
    activation_delay_days: int
    rule_version: str
    evidence: tuple[str, ...]
    failed_reason: Literal["evaluation_failed", "evaluation_expired"] = (
        "evaluation_failed"
    )
    economic_context: Literal["new_purchase", "purchased_untouched"] = "new_purchase"

    def validate(self) -> None:
        if self.economic_context not in {"new_purchase", "purchased_untouched"}:
            raise ValueError("unsupported evaluation economic context")
        if self.decision_day < self.purchase_day:
            raise ValueError("evaluation decision cannot precede purchase")
        if self.activation_delay_days < 0:
            raise ValueError("activation delay cannot be negative")
        if (not self.rule_version.strip() or not self.evidence
                or any(not math.isfinite(value) or value < 0
                       for value in (self.evaluation_fee, self.activation_fee))):
            raise ValueError("evaluation handoff requires valid costs and provenance")


@dataclass(frozen=True)
class AttemptCashResult:
    perspective: Literal["fresh_evaluation", "pa_conditional", "continuation"]
    evaluation_rule_version: str
    evaluation_passed: bool
    activation_day: int | None
    terminal_reason: str
    data_censored: bool
    trader_cash_received: float
    incremental_prop_costs: float
    sunk_prop_costs: float
    net_cash: float
    lifecycle: PALifecycleResult | None
    ledger: tuple[LedgerEvent, ...]
    economic_context: Literal["new_purchase", "purchased_untouched"] = "new_purchase"

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class PendingPayout:
    ordinal: int
    request_day: int
    settlement_day: int
    gross: float
    gross_trader_share: float
    transfer_cost: float
    trader_cash: float


@dataclass(frozen=True)
class AccountStartState:
    balance: float
    peak_balance: float
    liquidation_floor: float
    phase: Literal["pa", "funded", "live"] = "pa"
    strategy_identity: str = "direct-fixed-path"
    payout_ordinal: int = 0
    cumulative_payout_requests: int = 0
    cumulative_gross_withdrawn: float = 0.0
    cumulative_trader_receipts: float = 0.0
    cumulative_prop_costs: float = 0.0
    cycle_profit: float = 0.0
    cycle_day_profits: tuple[float, ...] = ()
    activity_days: tuple[tuple[int, float], ...] = ()
    account_start_day: int | None = None
    last_payout_request_day: int | None = None
    pending_payout: PendingPayout | None = None


@dataclass(frozen=True)
class LedgerEvent:
    day: int
    kind: str
    account_equity_delta: float = 0.0
    gross_withdrawal: float = 0.0
    trader_cash_delta: float = 0.0
    transfer_cost_delta: float = 0.0
    prop_cost_delta: float = 0.0
    payout_ordinal: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class PALifecycleResult:
    result_version: str
    lifecycle_version: str
    rule_version: str
    withdrawal_policy_version: str
    session_calendar_id: str
    perspective: Literal["pa_conditional", "continuation"]
    firm: str
    product: str
    plan: str
    account_size: float
    phase: Literal["pa", "funded", "live"]
    strategy_identity: str
    supported: bool
    unsupported_reason: str | None
    terminal_reason: str
    terminal_outcome: Literal["open", "success", "failure", "censored", "unsupported"]
    account_terminal: bool
    data_censored: bool
    starting_state: AccountStartState
    starting_balance: float
    final_balance: float
    final_liquidation_floor: float
    gross_withdrawals: float
    trader_cash_received: float
    transfer_costs: float
    incremental_prop_costs: float
    sunk_prop_costs: float
    net_cash: float
    payout_request_count: int
    payout_count: int
    first_receipt_day: int | None
    repeat_receipt_days: tuple[int, ...]
    consistency_violations: int
    start_day: int | None
    last_observed_day: int | None
    horizon_end_day: int
    observation_horizon_days: int | None
    observation_unit: Literal["calendar_days"]
    elapsed_calendar_days: int | None
    first_receipt_elapsed_days: int | None
    ledger: tuple[LedgerEvent, ...]
    ending_state: AccountStartState

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def unsupported_result(reason: str, *, horizon_end_day: int = 0) -> PALifecycleResult:
    """Return a visible unsupported result instead of zero-dollar evidence."""

    state = AccountStartState(0.0, 0.0, 0.0)
    result = PALifecycleResult(
        result_version=PA_RESULT_VERSION,
        lifecycle_version=PA_LIFECYCLE_VERSION,
        rule_version="unknown",
        withdrawal_policy_version=WITHDRAWAL_POLICY_VERSION,
        session_calendar_id="unknown",
        perspective="pa_conditional",
        firm="unknown",
        product="unknown",
        plan="unknown",
        account_size=0.0,
        phase="pa",
        strategy_identity="unsupported",
        supported=False,
        unsupported_reason=reason,
        terminal_reason="unsupported",
        terminal_outcome="unsupported",
        account_terminal=False,
        data_censored=True,
        starting_state=state,
        starting_balance=0.0,
        final_balance=0.0,
        final_liquidation_floor=0.0,
        gross_withdrawals=0.0,
        trader_cash_received=0.0,
        transfer_costs=0.0,
        incremental_prop_costs=0.0,
        sunk_prop_costs=0.0,
        net_cash=0.0,
        payout_request_count=0,
        payout_count=0,
        first_receipt_day=None,
        repeat_receipt_days=(),
        consistency_violations=0,
        start_day=None,
        last_observed_day=None,
        horizon_end_day=horizon_end_day,
        observation_horizon_days=None,
        observation_unit="calendar_days",
        elapsed_calendar_days=None,
        first_receipt_elapsed_days=None,
        ledger=(),
        ending_state=state,
    )
    return result


def _split_receipt(gross: float, cumulative_before: float,
                   tiers: Sequence[SplitTier]) -> float:
    remaining = gross
    cursor = cumulative_before
    receipt = 0.0
    lower = 0.0
    for tier in tiers:
        upper = tier.gross_limit
        if upper is not None and cursor >= upper:
            lower = upper
            continue
        tier_room = remaining if upper is None else min(remaining, upper - max(cursor, lower))
        if tier_room > 0:
            receipt += tier_room * tier.trader_share
            remaining -= tier_room
            cursor += tier_room
        if remaining <= 1e-9:
            break
        if upper is not None:
            lower = upper
    return receipt


def _payout_cap(rule: PayoutRule, ordinal: int) -> float:
    if ordinal <= len(rule.ordinal_caps):
        cap = rule.ordinal_caps[ordinal - 1]
    else:
        cap = rule.cap_after_schedule
    return math.inf if cap is None else cap


def _consistent(day_profits: Sequence[float], cycle_profit: float,
                rule: PayoutRule) -> bool:
    if rule.consistency_threshold is None:
        return True
    if cycle_profit <= 0 or not day_profits:
        return False
    maximum = max(day_profits)
    boundary = cycle_profit * rule.consistency_threshold
    if rule.consistency_equality == "blocked":
        return maximum < boundary
    return maximum <= boundary


def _updated_floor(peak: float, current_floor: float,
                   contract: PALifecycleContract) -> float:
    candidate = peak - contract.trailing_distance
    if (contract.lock_trigger_balance is not None
            and contract.locked_floor_balance is not None
            and peak >= contract.lock_trigger_balance):
        candidate = min(candidate, contract.locked_floor_balance)
    return max(current_floor, candidate)


def _request_amount(balance: float, contract: PALifecycleContract,
                    ordinal: int) -> float:
    rule = contract.payout
    if rule.request_basis == "total_profit":
        basis = max(0.0, balance - contract.account_size)
    else:
        basis = max(0.0, balance - rule.reserve_balance)
    requested = min(basis * rule.request_fraction, _payout_cap(rule, ordinal))
    return requested if requested + 1e-9 >= rule.minimum_gross else 0.0


def _request_day_allowed(day: int, rule: PayoutRule) -> bool:
    calendar_day = date.fromordinal(day)
    if rule.request_weekdays and calendar_day.weekday() not in rule.request_weekdays:
        return False
    if (rule.request_monthday_windows
            and not any(start <= calendar_day.day <= end
                        for start, end in rule.request_monthday_windows)):
        return False
    return True


def _scaling_limits(balance: float, contract: PALifecycleContract) -> tuple[float, float]:
    if not contract.scaling_tiers:
        ratio = contract.starting_contract_ratio
        if (contract.scaling_trigger_balance is not None
                and balance >= contract.scaling_trigger_balance):
            ratio = contract.maximum_contract_ratio
        return ratio, contract.daily_loss_limit
    selected = contract.scaling_tiers[0]
    for tier in contract.scaling_tiers:
        if balance + 1e-9 < tier.minimum_balance:
            break
        selected = tier
    return selected.contract_ratio, selected.daily_loss_limit


def _evaluate_trade_path_reference(
    path_points: Sequence[float],
    balance: float,
    peak: float,
    floor: float,
    ratio: float,
    session_pnl: float,
    daily_loss_limit: float,
    intraday: bool,
    trailing_distance: float,
    lock_trigger: float,
    locked_floor: float,
) -> tuple[int, float, float, float]:
    """Readable intratrade transition: code 0=close, 1=floor, 2=DLL."""

    for path_pnl in path_points:
        scaled = path_pnl * ratio
        equity = balance + scaled
        if equity <= floor:
            return 1, scaled, peak, floor
        if daily_loss_limit > 0 and session_pnl + scaled <= -daily_loss_limit:
            return 2, scaled, peak, floor
        if intraday and equity > peak:
            peak = equity
            candidate = peak - trailing_distance
            if not math.isnan(lock_trigger) and peak >= lock_trigger:
                candidate = min(candidate, locked_floor)
            floor = max(floor, candidate)
    return 0, 0.0, peak, floor


@njit(cache=True)
def _evaluate_trade_path_optimized(
    path_points,
    balance,
    peak,
    floor,
    ratio,
    session_pnl,
    daily_loss_limit,
    intraday,
    trailing_distance,
    lock_trigger,
    locked_floor,
):
    """Numba hot-path equivalent of ``_evaluate_trade_path_reference``."""

    for path_index in range(len(path_points)):
        scaled = path_points[path_index] * ratio
        equity = balance + scaled
        if equity <= floor:
            return 1, scaled, peak, floor
        if daily_loss_limit > 0.0 and session_pnl + scaled <= -daily_loss_limit:
            return 2, scaled, peak, floor
        if intraday and equity > peak:
            peak = equity
            candidate = peak - trailing_distance
            if not math.isnan(lock_trigger) and peak >= lock_trigger:
                candidate = min(candidate, locked_floor)
            floor = max(floor, candidate)
    return 0, 0.0, peak, floor


def simulate_pa_lifecycle(
    trades: Iterable[TradePath],
    contract: PALifecycleContract,
    *,
    horizon_end_day: int,
    start_state: AccountStartState | None = None,
    prop_costs: Iterable[PropCost] = (),
    require_data_through_horizon: bool = True,
    strategy_identity: str = "direct-fixed-path",
    perspective: Literal["pa_conditional", "continuation"] | None = None,
    _path_evaluator=None,
) -> PALifecycleResult:
    """Run one deterministic funded-account lifecycle over ordered trade paths.

    Payout requests use the versioned earliest-valid-maximum policy.  Denials are
    deterministic fixture inputs in the rule bundle; no uncalibrated receipt
    probability is invented.
    """

    contract.validate()
    path_evaluator = _path_evaluator or _evaluate_trade_path_reference
    trade_rows = tuple(trades)
    cost_rows = tuple(sorted(prop_costs, key=lambda row: row.day))
    if any(right.session_day < left.session_day for left, right in zip(trade_rows, trade_rows[1:])):
        raise ValueError("trade paths must be ordered by session_day")
    if any(not row.path_points for row in trade_rows):
        raise ValueError("every trade requires at least one chronological path point")
    for row in trade_rows:
        values = (row.terminal_profit, row.transaction_cost, *row.path_points)
        if any(not math.isfinite(value) for value in values) or row.transaction_cost < 0:
            raise ValueError("trade path values must be finite and transaction cost non-negative")
        if not math.isclose(row.path_points[-1], row.terminal_profit, abs_tol=1e-9):
            raise ValueError("trade path terminal point must equal terminal_profit")
    if any(not math.isfinite(row.amount) or row.amount < 0 for row in cost_rows):
        raise ValueError("prop costs must be finite and non-negative")

    initial_floor = contract.account_size - contract.trailing_distance
    resolved_perspective = perspective or (
        "continuation" if start_state is not None else "pa_conditional"
    )
    if resolved_perspective not in {"pa_conditional", "continuation"}:
        raise ValueError("lifecycle perspective must be pa_conditional or continuation")
    if resolved_perspective == "continuation" and start_state is None:
        raise ValueError("continuation perspective requires a starting state")
    state = start_state or AccountStartState(
        contract.account_size, contract.account_size, initial_floor,
        phase=contract.phase, strategy_identity=strategy_identity,
    )
    if state.phase != contract.phase:
        raise ValueError("starting state phase must match the lifecycle contract")
    if not state.strategy_identity.strip():
        raise ValueError("starting state requires a fixed strategy identity")
    if state.balance <= state.liquidation_floor:
        raise ValueError("starting balance must be above the liquidation floor")
    minimum_state_floor = _updated_floor(
        state.peak_balance, initial_floor, contract
    )
    if state.liquidation_floor + 1e-9 < minimum_state_floor:
        raise ValueError(
            "starting liquidation floor is below the contract-implied floor"
        )
    if resolved_perspective == "pa_conditional" and start_state is not None and (
        state.payout_ordinal != 0
        or state.cumulative_payout_requests != 0
        or state.cumulative_gross_withdrawn != 0
        or state.cumulative_trader_receipts != 0
        or state.cumulative_prop_costs != 0
        or state.pending_payout is not None
    ):
        raise ValueError("PA-conditional starting state cannot contain prior economics")
    state_numbers = (
        state.balance, state.peak_balance, state.liquidation_floor,
        state.cumulative_gross_withdrawn, state.cumulative_trader_receipts,
        state.cumulative_prop_costs, state.cycle_profit, *state.cycle_day_profits,
        *(profit for _, profit in state.activity_days),
    )
    if any(not math.isfinite(value) for value in state_numbers):
        raise ValueError("starting state numeric values must be finite")
    if (state.payout_ordinal < 0 or state.cumulative_payout_requests < 0
            or state.cumulative_payout_requests < state.payout_ordinal
            or state.cumulative_gross_withdrawn < 0
            or state.cumulative_trader_receipts < 0 or state.cumulative_prop_costs < 0):
        raise ValueError("starting state cumulative values cannot be negative")
    if state.peak_balance + 1e-9 < state.balance:
        raise ValueError("starting peak balance cannot be below current balance")
    if state.cumulative_trader_receipts > state.cumulative_gross_withdrawn + 1e-9:
        raise ValueError("starting receipts cannot exceed cumulative gross withdrawals")
    if not math.isclose(
        state.cycle_profit, sum(state.cycle_day_profits),
        rel_tol=0.0, abs_tol=1e-8,
    ):
        raise ValueError("starting cycle profit must reconcile to day profits")
    if any(right[0] < left[0]
           for left, right in zip(state.activity_days, state.activity_days[1:])):
        raise ValueError("starting activity days must be chronological")
    if state.pending_payout is not None:
        pending = state.pending_payout
        pending_values = (
            pending.gross,
            pending.gross_trader_share,
            pending.transfer_cost,
            pending.trader_cash,
        )
        pending_arithmetic_invalid = (
            pending.gross_trader_share > pending.gross + 1e-9
            or pending.transfer_cost > pending.gross_trader_share + 1e-9
            or not math.isclose(
                pending.trader_cash,
                pending.gross_trader_share - pending.transfer_cost,
                rel_tol=0.0,
                abs_tol=1e-9,
            )
            or (
                contract.payout.debit_timing == "request"
                and state.cumulative_gross_withdrawn + 1e-9 < pending.gross
            )
        )
        if (pending.ordinal <= 0
                or pending.ordinal != state.payout_ordinal
                or pending.settlement_day < pending.request_day
                or pending_arithmetic_invalid
                or any(not math.isfinite(value) or value < 0 for value in pending_values)):
            raise ValueError("starting pending payout is inconsistent with account state")
    balance, peak, floor = state.balance, state.peak_balance, state.liquidation_floor
    cumulative_gross = state.cumulative_gross_withdrawn
    receipts = state.cumulative_trader_receipts
    starting_receipts = receipts
    incremental_costs = 0.0
    sunk_costs = state.cumulative_prop_costs
    payout_ordinal = state.payout_ordinal
    payout_requests = state.cumulative_payout_requests
    cycle_profit = state.cycle_profit
    day_profits = list(state.cycle_day_profits)
    activity_days = list(state.activity_days)
    qualifying_days = sum(
        profit + 1e-9 >= contract.payout.minimum_qualifying_profit
        for profit in day_profits
    )
    last_request_day = state.last_payout_request_day
    ledger: list[LedgerEvent] = []
    pending = state.pending_payout
    first_receipt: int | None = None
    repeat_receipts: list[int] = []
    settled_count = 0
    transfer_costs = 0.0
    violations = 0
    terminal_reason = "horizon_end"
    account_terminal = False
    terminal_day: int | None = None
    scaling_balance = peak if contract.scaling_tiers_sticky else balance
    ratio, active_daily_loss_limit = _scaling_limits(scaling_balance, contract)
    current_session: int | None = None
    session_pnl = 0.0
    session_paused = False
    observed_days = tuple(
        row.session_day for row in trade_rows if row.session_day <= horizon_end_day
    )
    last_observed = observed_days[-1] if observed_days else None

    def settle_due(day: int, *, allow_terminal_transition: bool = True) -> None:
        nonlocal pending, receipts, first_receipt, terminal_reason, account_terminal
        nonlocal terminal_day
        nonlocal settled_count, transfer_costs
        nonlocal balance, cumulative_gross
        if pending is None or pending.settlement_day > day:
            return
        if contract.payout.debit_timing == "settlement":
            balance -= pending.gross
            cumulative_gross += pending.gross
            ledger.append(LedgerEvent(
                pending.settlement_day, "payout_equity_debit",
                account_equity_delta=-pending.gross,
                gross_withdrawal=pending.gross,
                payout_ordinal=pending.ordinal,
            ))
            if balance <= floor and allow_terminal_transition:
                terminal_reason = "post_payout_floor_breach"
                account_terminal = True
                terminal_day = pending.settlement_day
        receipts += pending.trader_cash
        transfer_costs += pending.transfer_cost
        settled_count += 1
        ledger.append(LedgerEvent(
            pending.settlement_day, "payout_settled", trader_cash_delta=pending.trader_cash,
            transfer_cost_delta=pending.transfer_cost,
            payout_ordinal=pending.ordinal,
            detail=f"gross_trader_share={pending.gross_trader_share:g}",
        ))
        if first_receipt is None:
            first_receipt = pending.settlement_day
        else:
            repeat_receipts.append(pending.settlement_day)
        if (not account_terminal and contract.payout.maximum_payouts is not None
                and pending.ordinal >= contract.payout.maximum_payouts):
            terminal_reason = "maximum_payouts_reached"
            account_terminal = True
            terminal_day = pending.settlement_day
        pending = None

    def maybe_request(day: int) -> None:
        nonlocal pending, balance, cumulative_gross, payout_ordinal, payout_requests
        nonlocal cycle_profit, qualifying_days, day_profits, last_request_day, floor
        if pending is not None or account_terminal:
            return
        rule = contract.payout
        ordinal = payout_ordinal + 1
        if rule.maximum_payouts is not None and ordinal > rule.maximum_payouts:
            return
        if qualifying_days < rule.qualifying_days or cycle_profit <= 0:
            return
        if last_request_day is not None and day - last_request_day < rule.request_cadence_days:
            return
        if not _request_day_allowed(day, rule):
            return
        if not _consistent(day_profits, cycle_profit, rule):
            return
        gross = _request_amount(balance, contract, ordinal)
        if gross <= 0:
            return
        payout_requests += 1
        if ordinal in rule.denied_ordinals:
            ledger.append(LedgerEvent(day, "payout_denied", payout_ordinal=ordinal,
                                      detail="deterministic contract/fixture denial"))
            last_request_day = day
            return
        gross_trader_share = _split_receipt(gross, cumulative_gross, rule.split_tiers)
        applied_transfer_cost = min(rule.transfer_cost, gross_trader_share)
        trader_cash = gross_trader_share - applied_transfer_cost
        if rule.debit_timing == "request":
            balance -= gross
            ledger.append(LedgerEvent(day, "payout_requested",
                                      account_equity_delta=-gross,
                                      gross_withdrawal=gross,
                                      payout_ordinal=ordinal))
        else:
            ledger.append(LedgerEvent(day, "payout_requested",
                                      payout_ordinal=ordinal,
                                      detail=f"equity debit of {gross:g} deferred until settlement"))
        if contract.post_payout_floor_balance is not None:
            floor = max(floor, contract.post_payout_floor_balance)
        pending = PendingPayout(
            ordinal, day, payout_settlement_day(day, rule), gross,
            gross_trader_share, applied_transfer_cost, trader_cash,
        )
        payout_ordinal = ordinal
        if rule.debit_timing == "request":
            cumulative_gross += gross
        last_request_day = day
        cycle_profit = 0.0
        qualifying_days = 0
        day_profits = []
        if rule.settlement_delay_days == 0:
            settle_due(day)

    def close_session(day: int) -> None:
        nonlocal cycle_profit, qualifying_days, day_profits, floor, ratio
        nonlocal active_daily_loss_limit
        day_profits.append(session_pnl)
        activity_days.append((day, session_pnl))
        cycle_profit += session_pnl
        if session_pnl + 1e-9 >= contract.payout.minimum_qualifying_profit:
            qualifying_days += 1
        if contract.drawdown_mode == "eod":
            floor = _updated_floor(peak, floor, contract)
        scaling_balance = peak if contract.scaling_tiers_sticky else balance
        ratio, active_daily_loss_limit = _scaling_limits(scaling_balance, contract)
        if (qualifying_days >= contract.payout.qualifying_days
                and not _consistent(day_profits, cycle_profit, contract.payout)):
            nonlocal violations
            violations += 1
        maybe_request(day)

    cost_index = 0
    start_day = (
        state.account_start_day
        if state.account_start_day is not None
        else (observed_days[0] if observed_days else None)
    )

    def calendar_terminal(day: int) -> tuple[str, int] | None:
        if start_day is None:
            return None
        if (contract.account_expiry_days is not None
                and day - start_day + 1 > contract.account_expiry_days):
            return "expired", start_day + contract.account_expiry_days - 1
        if (contract.inactivity_window_days is not None
                and day - start_day >= contract.inactivity_window_days):
            assert contract.inactivity_required_profit_days is not None
            assert contract.inactivity_min_day_profit is not None
            lower = day - contract.inactivity_window_days
            qualifying = sum(
                pnl + 1e-9 >= contract.inactivity_min_day_profit
                for observed_day, pnl in activity_days
                if lower < observed_day <= day
            )
            if qualifying < contract.inactivity_required_profit_days:
                return "inactivity", day
        return None

    def apply_costs_through(day: int) -> None:
        nonlocal cost_index, incremental_costs, sunk_costs, balance
        nonlocal terminal_reason, account_terminal, terminal_day
        while cost_index < len(cost_rows) and cost_rows[cost_index].day <= day:
            cost = cost_rows[cost_index]
            if cost.incremental:
                incremental_costs += cost.amount
            else:
                sunk_costs += cost.amount
            if cost.debit_account_equity:
                balance -= cost.amount
            ledger.append(LedgerEvent(
                cost.day,
                f"cost_{cost.kind}",
                account_equity_delta=-cost.amount if cost.debit_account_equity else 0.0,
                prop_cost_delta=cost.amount,
                detail="incremental" if cost.incremental else "sunk",
            ))
            cost_index += 1
            if balance <= floor:
                terminal_reason = "cost_floor_breach"
                account_terminal = True
                terminal_day = cost.day
                return

    def process_calendar_day(day: int) -> None:
        nonlocal terminal_reason, account_terminal, terminal_day
        # Calendar termination is effective before any event on a later day.
        # In particular, a payout cannot become cash after the account's final
        # valid day unless the contract explicitly says pending payouts survive
        # termination (handled once below after the terminal event is recorded).
        calendar_end = calendar_terminal(day)
        if calendar_end is not None:
            terminal_reason, terminal_day = calendar_end
            account_terminal = True
            ledger.append(LedgerEvent(
                terminal_day,
                "account_expired" if terminal_reason == "expired" else "inactivity_terminated",
            ))
            return
        settle_due(day)
        if account_terminal:
            return
        apply_costs_through(day)
        if account_terminal:
            return
        maybe_request(day)
        if balance <= floor:
            terminal_reason = "post_payout_floor_breach"
            account_terminal = True
            terminal_day = day

    def process_calendar_range(first_day: int, last_day: int) -> None:
        for event_day in range(first_day, last_day + 1):
            process_calendar_day(event_day)
            if account_terminal:
                return

    for trade in trade_rows:
        if trade.session_day > horizon_end_day or account_terminal:
            break
        if current_session is None:
            process_calendar_day(trade.session_day)
            if account_terminal:
                break
            current_session = trade.session_day
        elif trade.session_day != current_session:
            close_session(current_session)
            if balance <= floor:
                terminal_reason, account_terminal = "post_payout_floor_breach", True
                terminal_day = current_session
                break
            process_calendar_range(current_session + 1, trade.session_day)
            if account_terminal:
                break
            current_session = trade.session_day
            session_pnl = 0.0
            session_paused = False
        if session_paused:
            continue
        evaluator_points = (
            np.asarray(trade.path_points, dtype=np.float64)
            if path_evaluator is _evaluate_trade_path_optimized
            else trade.path_points
        )
        event_code, event_delta, peak, floor = path_evaluator(
            evaluator_points,
            balance,
            peak,
            floor,
            ratio,
            session_pnl,
            active_daily_loss_limit,
            contract.drawdown_mode == "intraday",
            contract.trailing_distance,
            (
                float(contract.lock_trigger_balance)
                if contract.lock_trigger_balance is not None else math.nan
            ),
            (
                float(contract.locked_floor_balance)
                if contract.locked_floor_balance is not None else math.nan
            ),
        )
        if event_code == 1:
            balance += event_delta
            ledger.append(LedgerEvent(
                trade.session_day,
                "liquidation",
                account_equity_delta=event_delta,
                detail="drawdown floor touched",
            ))
            terminal_reason, account_terminal = "drawdown_breach", True
            terminal_day = trade.session_day
            break
        if event_code == 2:
            balance += event_delta
            session_pnl += event_delta
            session_paused = True
            ledger.append(LedgerEvent(
                trade.session_day,
                "daily_loss_liquidation",
                account_equity_delta=event_delta,
            ))
            continue
        terminal = trade.terminal_profit * ratio
        balance += terminal
        session_pnl += terminal
        peak = max(peak, balance)
        ledger.append(LedgerEvent(trade.session_day, "trade_close",
                                  account_equity_delta=terminal,
                                  detail=f"transaction_cost_provenance={trade.transaction_cost:g}"))
        if balance <= floor:
            terminal_reason, account_terminal = "drawdown_breach", True
            terminal_day = trade.session_day
            break

    if not account_terminal and current_session is not None:
        close_session(current_session)
        if balance <= floor:
            terminal_reason, account_terminal = "post_payout_floor_breach", True
            terminal_day = current_session

    if not account_terminal and current_session is not None:
        process_calendar_range(current_session + 1, horizon_end_day)
    elif not account_terminal:
        first_calendar_day = min(
            (row.day for row in cost_rows),
            default=horizon_end_day,
        )
        process_calendar_range(first_calendar_day, horizon_end_day)

    if account_terminal and pending is not None and contract.payout.pending_survives_failure:
        settle_due(horizon_end_day, allow_terminal_transition=False)
    elif account_terminal and pending is not None:
        ledger.append(LedgerEvent(
            terminal_day if terminal_day is not None else horizon_end_day,
            "payout_canceled",
            payout_ordinal=pending.ordinal,
            detail="account terminated before settlement",
        ))
        pending = None

    data_censored = bool(
        require_data_through_horizon
        and (last_observed is None or last_observed < horizon_end_day)
        and not account_terminal
    )
    if data_censored:
        terminal_reason = "missing_follow_up_data"
    ending = AccountStartState(
        balance=balance,
        peak_balance=peak,
        liquidation_floor=floor,
        phase=contract.phase,
        strategy_identity=state.strategy_identity,
        payout_ordinal=payout_ordinal,
        cumulative_payout_requests=payout_requests,
        cumulative_gross_withdrawn=cumulative_gross,
        cumulative_trader_receipts=receipts,
        cumulative_prop_costs=sunk_costs + incremental_costs,
        cycle_profit=cycle_profit,
        cycle_day_profits=tuple(day_profits),
        activity_days=tuple(activity_days),
        account_start_day=start_day,
        last_payout_request_day=last_request_day,
        pending_payout=pending,
    )
    result = PALifecycleResult(
        result_version=PA_RESULT_VERSION,
        lifecycle_version=contract.lifecycle_version,
        rule_version=contract.rule_version,
        withdrawal_policy_version=contract.withdrawal_policy_version,
        session_calendar_id=contract.session_calendar_id,
        perspective=resolved_perspective,
        firm=contract.firm,
        product=contract.product,
        plan=contract.plan,
        account_size=contract.account_size,
        phase=contract.phase,
        strategy_identity=state.strategy_identity,
        supported=True,
        unsupported_reason=None,
        terminal_reason=terminal_reason,
        terminal_outcome=(
            "censored" if data_censored
            else "success" if terminal_reason == "maximum_payouts_reached"
            else "failure" if account_terminal
            else "open"
        ),
        account_terminal=account_terminal,
        data_censored=data_censored,
        starting_state=state,
        starting_balance=state.balance,
        final_balance=balance,
        final_liquidation_floor=floor,
        gross_withdrawals=cumulative_gross - state.cumulative_gross_withdrawn,
        trader_cash_received=receipts - starting_receipts,
        transfer_costs=transfer_costs,
        incremental_prop_costs=incremental_costs,
        sunk_prop_costs=sunk_costs,
        net_cash=(receipts - starting_receipts) - incremental_costs,
        payout_request_count=payout_requests - state.cumulative_payout_requests,
        payout_count=settled_count,
        first_receipt_day=first_receipt,
        repeat_receipt_days=tuple(repeat_receipts),
        consistency_violations=violations,
        start_day=start_day,
        last_observed_day=last_observed,
        horizon_end_day=horizon_end_day,
        observation_horizon_days=(
            horizon_end_day - start_day + 1 if start_day is not None else None
        ),
        observation_unit="calendar_days",
        elapsed_calendar_days=(
            (terminal_day if terminal_day is not None else horizon_end_day) - start_day + 1
            if start_day is not None else None
        ),
        first_receipt_elapsed_days=(
            first_receipt - start_day + 1
            if first_receipt is not None and start_day is not None else None
        ),
        ledger=tuple(ledger),
        ending_state=ending,
    )
    validate_lifecycle_conservation(result)
    return result


def simulate_pa_lifecycle_optimized(
    trades: Iterable[TradePath],
    contract: PALifecycleContract,
    *,
    horizon_end_day: int,
    start_state: AccountStartState | None = None,
    prop_costs: Iterable[PropCost] = (),
    require_data_through_horizon: bool = True,
    strategy_identity: str = "direct-fixed-path",
    perspective: Literal["pa_conditional", "continuation"] | None = None,
) -> PALifecycleResult:
    """Run the same ledger model with the intratrade point loop compiled."""

    return simulate_pa_lifecycle(
        trades,
        contract,
        horizon_end_day=horizon_end_day,
        start_state=start_state,
        prop_costs=prop_costs,
        require_data_through_horizon=require_data_through_horizon,
        strategy_identity=strategy_identity,
        perspective=perspective,
        _path_evaluator=_evaluate_trade_path_optimized,
    )


def validate_lifecycle_conservation(result: PALifecycleResult) -> None:
    """Raise if a supported event ledger creates or loses cash/equity."""

    if not result.supported:
        return
    equity_delta = sum(event.account_equity_delta for event in result.ledger)
    gross_debits = sum(event.gross_withdrawal for event in result.ledger)
    cash_receipts = sum(event.trader_cash_delta for event in result.ledger)
    transfer_costs = sum(event.transfer_cost_delta for event in result.ledger)
    checks = (
        (result.starting_balance + equity_delta, result.final_balance, "account equity"),
        (gross_debits, result.gross_withdrawals, "gross withdrawals"),
        (cash_receipts, result.trader_cash_received, "trader receipts"),
        (transfer_costs, result.transfer_costs, "transfer costs"),
        (
            result.trader_cash_received - result.incremental_prop_costs,
            result.net_cash,
            "net cash",
        ),
    )
    for ledger_value, reported_value, label in checks:
        if not math.isclose(ledger_value, reported_value, rel_tol=0.0, abs_tol=1e-8):
            raise RuntimeError(
                f"lifecycle conservation failure for {label}: "
                f"ledger={ledger_value}, reported={reported_value}"
            )


def simulate_fresh_attempt(
    evaluation: EvaluationHandoff,
    funded_trades: Iterable[TradePath],
    funded_contract: PALifecycleContract,
    *,
    horizon_end_day: int,
    additional_costs: Iterable[PropCost] = (),
    require_data_through_horizon: bool = True,
    funded_strategy_identity: str = "fresh-attempt-fixed-funded-path",
) -> AttemptCashResult:
    """Account for a fresh eval purchase through an explicit PA handoff.

    Evaluation trading mechanics remain owned by the existing eval simulator;
    its dated outcome enters here as a typed handoff.  This function owns the
    chronological cash transition, conditional activation charge, activation
    delay, and funded lifecycle that follows.
    """

    evaluation.validate()
    funded_contract.validate()
    extra = tuple(additional_costs)
    if any(not math.isfinite(cost.amount) or cost.amount < 0 for cost in extra):
        raise ValueError("additional attempt costs must be finite and non-negative")
    evaluation_cost = PropCost(
        evaluation.purchase_day, "evaluation", evaluation.evaluation_fee,
        incremental=evaluation.economic_context == "new_purchase",
    )
    if not evaluation.passed:
        incurred = tuple(
            cost for cost in (evaluation_cost, *extra)
            if cost.day <= evaluation.decision_day
        )
        ledger = tuple(LedgerEvent(
            cost.day,
            f"cost_{cost.kind}",
            prop_cost_delta=cost.amount,
            detail="incremental" if cost.incremental else "sunk",
        ) for cost in incurred)
        incremental = sum(cost.amount for cost in incurred if cost.incremental)
        sunk = sum(cost.amount for cost in incurred if not cost.incremental)
        return AttemptCashResult(
            perspective="fresh_evaluation",
            economic_context=evaluation.economic_context,
            evaluation_rule_version=evaluation.rule_version,
            evaluation_passed=False,
            activation_day=None,
            terminal_reason=evaluation.failed_reason,
            data_censored=False,
            trader_cash_received=0.0,
            incremental_prop_costs=incremental,
            sunk_prop_costs=sunk,
            net_cash=-incremental,
            lifecycle=None,
            ledger=ledger,
        )

    activation_day = evaluation.decision_day + evaluation.activation_delay_days
    rows = tuple(funded_trades)
    if any(row.session_day < activation_day for row in rows):
        raise ValueError("funded trade path precedes the declared activation handoff")
    activation_cost = PropCost(
        activation_day, "activation", evaluation.activation_fee
    )
    initial_floor = funded_contract.account_size - funded_contract.trailing_distance
    lifecycle = simulate_pa_lifecycle(
        rows,
        funded_contract,
        horizon_end_day=horizon_end_day,
        start_state=AccountStartState(
            balance=funded_contract.account_size,
            peak_balance=funded_contract.account_size,
            liquidation_floor=initial_floor,
            phase=funded_contract.phase,
            strategy_identity=funded_strategy_identity,
            account_start_day=activation_day,
        ),
        perspective="pa_conditional",
        prop_costs=(evaluation_cost, activation_cost, *extra),
        require_data_through_horizon=require_data_through_horizon,
    )
    return AttemptCashResult(
        perspective="fresh_evaluation",
        economic_context=evaluation.economic_context,
        evaluation_rule_version=evaluation.rule_version,
        evaluation_passed=True,
        activation_day=activation_day,
        terminal_reason=lifecycle.terminal_reason,
        data_censored=lifecycle.data_censored,
        trader_cash_received=lifecycle.trader_cash_received,
        incremental_prop_costs=lifecycle.incremental_prop_costs,
        sunk_prop_costs=lifecycle.sunk_prop_costs,
        net_cash=lifecycle.net_cash,
        lifecycle=lifecycle,
        ledger=lifecycle.ledger,
    )


def aggregate_lifecycle_results(results: Sequence[PALifecycleResult]) -> dict[str, object]:
    """Aggregate unconditional, horizon-bounded cash outcomes."""

    supported = [result for result in results if result.supported and not result.data_censored]
    unsupported = len(results) - len(supported)
    if not supported:
        return {
            "result_version": PA_RESULT_VERSION,
            "supported": False,
            "complete_count": 0,
            "censored_or_unsupported_count": unsupported,
            "unsupported_reason": "no complete supported lifecycle starts",
        }
    identities = {
        (result.lifecycle_version, result.rule_version,
         result.withdrawal_policy_version, result.firm, result.product, result.plan,
         result.account_size, result.phase, result.strategy_identity,
         result.session_calendar_id, result.perspective,
         result.observation_horizon_days)
        for result in supported
    }
    if len(identities) != 1:
        raise ValueError("cannot aggregate lifecycle results from mixed model identities")
    total = len(supported)
    cash = tuple(result.trader_cash_received for result in supported)
    costs = tuple(result.incremental_prop_costs for result in supported)
    net = tuple(result.net_cash for result in supported)
    return {
        "result_version": PA_RESULT_VERSION,
        "lifecycle_version": supported[0].lifecycle_version,
        "rule_version": supported[0].rule_version,
        "withdrawal_policy_version": supported[0].withdrawal_policy_version,
        "session_calendar_id": supported[0].session_calendar_id,
        "perspective": supported[0].perspective,
        "firm": supported[0].firm,
        "product": supported[0].product,
        "plan": supported[0].plan,
        "account_size": supported[0].account_size,
        "phase": supported[0].phase,
        "strategy_identity": supported[0].strategy_identity,
        "observation_horizon_days": supported[0].observation_horizon_days,
        "supported": True,
        "complete_count": total,
        "censored_or_unsupported_count": unsupported,
        "mean_gross_withdrawals": sum(r.gross_withdrawals for r in supported) / total,
        "mean_received_cash": sum(cash) / total,
        "mean_transfer_costs": sum(r.transfer_costs for r in supported) / total,
        "mean_incremental_prop_costs": sum(costs) / total,
        "mean_net_cash": sum(net) / total,
        "receipt_probability": sum(value > 0 for value in cash) / total,
        "failure_probability": sum(
            r.terminal_outcome == "failure" for r in supported
        ) / total,
        "successful_terminal_probability": sum(
            r.terminal_outcome == "success" for r in supported
        ) / total,
        "terminal_cause_counts": {
            cause: sum(result.terminal_reason == cause for result in supported)
            for cause in sorted({result.terminal_reason for result in supported})
        },
        "mean_payout_count": sum(r.payout_count for r in supported) / total,
        "received_cash_distribution": cash,
        "incremental_prop_cost_distribution": costs,
        "net_cash_distribution": net,
        "first_receipt_days": tuple(
            r.first_receipt_day for r in supported if r.first_receipt_day is not None
        ),
        "time_to_first_receipt_days": tuple(
            r.first_receipt_elapsed_days
            for r in supported if r.first_receipt_elapsed_days is not None
        ),
        "observation_unit": "calendar_days",
    }


def lifecycle_result_from_dict(payload: Mapping[str, object]) -> PALifecycleResult:
    """Rehydrate a serialized result without discarding ledger provenance."""

    if payload.get("result_version") != PA_RESULT_VERSION:
        raise ValueError(f"unsupported lifecycle result version {payload.get('result_version')!r}")
    values = dict(payload)
    try:
        raw_ledger = values["ledger"]
        raw_starting_state = values["starting_state"]
        raw_state = values["ending_state"]
        if (not isinstance(raw_ledger, (list, tuple))
                or not isinstance(raw_starting_state, Mapping)
                or not isinstance(raw_state, Mapping)):
            raise TypeError
        values["ledger"] = tuple(
            event if isinstance(event, LedgerEvent) else LedgerEvent(**event)
            for event in raw_ledger
        )
        def restore_state(raw: Mapping[str, object]) -> AccountStartState:
            state_values = dict(raw)
            state_values["cycle_day_profits"] = tuple(
                state_values.get("cycle_day_profits", ())
            )
            state_values["activity_days"] = tuple(
                tuple(record) for record in state_values.get("activity_days", ())
            )
            raw_pending = state_values.get("pending_payout")
            if raw_pending is not None and not isinstance(raw_pending, PendingPayout):
                if not isinstance(raw_pending, Mapping):
                    raise TypeError
                state_values["pending_payout"] = PendingPayout(**raw_pending)
            return AccountStartState(**state_values)

        values["starting_state"] = restore_state(raw_starting_state)
        values["ending_state"] = restore_state(raw_state)
        values["repeat_receipt_days"] = tuple(values.get("repeat_receipt_days", ()))
        return PALifecycleResult(**values)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("malformed lifecycle result payload") from error


def economic_score(result: Mapping[str, object] | PALifecycleResult) -> float:
    """Return unconditional mean net received cash with no survival multiplier."""

    if isinstance(result, PALifecycleResult):
        if (not result.supported or result.data_censored
                or result.observation_horizon_days is None):
            raise ValueError("unsupported or censored lifecycle result has no economic score")
        return result.net_cash
    if result.get("supported") is not True:
        raise ValueError("unsupported lifecycle aggregate has no economic score")
    required_identity = (
        "result_version", "lifecycle_version", "rule_version",
        "withdrawal_policy_version", "session_calendar_id", "perspective",
        "firm", "product", "plan", "phase", "strategy_identity",
    )
    if result.get("result_version") != PA_RESULT_VERSION or any(
        not isinstance(result.get(field_name), str) or not result.get(field_name)
        for field_name in required_identity[1:]
    ):
        raise ValueError("economic score requires complete lifecycle model identity")
    account_size = result.get("account_size")
    if (isinstance(account_size, bool) or not isinstance(account_size, (int, float))
            or not math.isfinite(account_size) or account_size <= 0):
        raise ValueError("economic score requires a valid account size identity")
    horizon_days = result.get("observation_horizon_days")
    if (isinstance(horizon_days, bool) or not isinstance(horizon_days, int)
            or horizon_days <= 0):
        raise ValueError("economic score requires a positive observation horizon")
    value = result.get("mean_net_cash")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("mean_net_cash must be a finite number")
    return float(value)
