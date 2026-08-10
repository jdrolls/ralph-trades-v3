"""Daily funded-account payout eligibility and activation-SLA monitoring."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import math
import os
import sys
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, ROUND_DOWN
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text

from src.core.firm_configs import FirmConfig, get_firm_config
from src.database.connection import get_db

log = logging.getLogger(__name__)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10
ET = ZoneInfo("America/New_York")
ACTIVATION_SLA_DAYS = 2
BALANCE_STALE_DAYS = 2
RECENT_TRADING_DAYS = 7
PROJECTION_HORIZON_DAYS = 260
STALL_LOOKBACK_TRADING_DAYS = 10
STALL_MIN_OBSERVED_DAYS = 3
MONEY_QUANTUM = Decimal("0.01")
ELIGIBILITY_ALERT_TYPE = "payout_eligibility_reached"
ELIGIBILITY_UNDETERMINED_ALERT_TYPE = "payout_eligibility_undetermined"
ELIGIBILITY_STATUS_ALERT_TYPE = "payout_eligibility_status"
ACTIVATION_ALERT_TYPE = "payout_activation_sla"
STALL_ALERT_TYPE = "payout_progress_stalled"
MONITORING_DROPPED_ALERT_TYPE = "payout_monitoring_dropped"
# `payout_received` is the post-withdrawal status; the whole economic model is repeat
# payouts (payout_ordinal, payout_split_after), so the account that just paid must stay
# under the monitor rather than leave it on first success.
MONITORED_STATUSES = ("pa_active", "funded", "payout_received")
QUERY_STATUSES = MONITORED_STATUSES + ("eval_passed",)
# An account may leave the eligibility monitor only for a declared terminal status.
# Anything else — including a status literal added to prop_farm_accounts_status_check
# after this line was written — is a silent loss of payout coverage and must alert.
# Intersect against a declared expected set; never subtract from an allowlist (#1407).
EXPECTED_EXIT_STATUSES = frozenset({"blown", "closed"})
COVERAGE_LOOKBACK_DAYS = 10
QUALIFYING_DAYS_PROXY_FLAG = "qualifying_days_proxy"
DRAWDOWN_TYPE_MISMATCH_FLAG = "drawdown_type_mismatch"
ACTIVATION_DATE_MISSING_FLAG = "activation_date_missing"
UNKNOWN_FIRM_CONFIG_FLAG = "unknown_firm_config"
MISSING_ACCOUNT_SIZE_FLAG = "missing_account_size"
MISSING_CURRENT_BALANCE_FLAG = "missing_current_balance"
STALE_BALANCE_FLAG = "stale_balance"
NO_POSITIVE_PROFIT_DENOMINATOR_FLAG = "no_positive_profit_denominator"
NO_FILL_DATA_FLAG = "no_fill_data"
INSUFFICIENT_CONSISTENCY_DATA_FLAG = "insufficient_consistency_data"
INSUFFICIENT_DRAWDOWN_DATA_FLAG = "insufficient_drawdown_data"
BALANCE_FROM_DB_FALLBACK_FLAG = "balance_from_db_fallback"
# Informational flags describe satisfied constraints (including activation-date and drawdown-type mismatches); blocking flags mean a required input was absent or untrustworthy.
INFORMATIONAL_FLAGS = frozenset({QUALIFYING_DAYS_PROXY_FLAG, DRAWDOWN_TYPE_MISMATCH_FLAG, ACTIVATION_DATE_MISSING_FLAG})
BLOCKING_FLAGS = frozenset({UNKNOWN_FIRM_CONFIG_FLAG, MISSING_ACCOUNT_SIZE_FLAG, MISSING_CURRENT_BALANCE_FLAG, STALE_BALANCE_FLAG,
    NO_POSITIVE_PROFIT_DENOMINATOR_FLAG, NO_FILL_DATA_FLAG, INSUFFICIENT_CONSISTENCY_DATA_FLAG, INSUFFICIENT_DRAWDOWN_DATA_FLAG,
    BALANCE_FROM_DB_FALLBACK_FLAG})


@dataclass(frozen=True)
class AccountSnapshot:
    id: int
    firm: str
    account_name: Optional[str]
    account_size: Optional[int]
    drawdown_type: Optional[str]
    status: str
    current_balance: Optional[Decimal]
    total_payouts: Optional[Decimal]
    pa_activation_date: Optional[dt.date]
    first_payout_date: Optional[dt.date]
    eval_pass_date: Optional[dt.date]
    activation_cost: Optional[Decimal]
    balance_updated_at: Optional[dt.datetime]
    high_water_mark: Optional[Decimal]


@dataclass(frozen=True)
class EndOfDayBalance:
    date: dt.date
    cash_value: Decimal


@dataclass(frozen=True)
class DailyPnl:
    date: dt.date
    pnl: Decimal


@dataclass(frozen=True)
class PayoutRecord:
    payout_date: dt.date
    amount: Decimal


@dataclass(frozen=True)
class Constraint:
    key: str
    satisfied: bool
    detail: str
    clears_rank: int
    evaluable: bool = True


@dataclass(frozen=True)
class EligibilityResult:
    account_id: int
    verdict: str
    withdrawable_amount: Optional[Decimal]
    payout_ordinal: int
    total_profit: Optional[Decimal]
    max_day_profit: Optional[Decimal]
    max_day_date: Optional[dt.date]
    consistency_ratio: Optional[float]
    consistency_threshold: Optional[float]
    qualifying_days: Optional[int]
    qualifying_days_required: Optional[int]
    buffer_above_floor: Optional[Decimal]
    binding_constraint: Optional[str]
    binding_constraint_detail: Optional[str]
    next_eligible_date: Optional[dt.date]
    constraints: tuple[Constraint, ...]
    data_quality_flags: tuple[str, ...]


@dataclass(frozen=True)
class PriorSnapshot:
    snapshot_date: dt.date
    verdict: str
    binding_constraint: Optional[str]


@dataclass(frozen=True)
class Transition:
    account_id: int
    prior: Optional[PriorSnapshot]
    current_verdict: str
    current_blocker: Optional[str]
    newly_eligible: bool
    changed: bool


@dataclass(frozen=True)
class AlertRoute:
    alert_type: str
    severity: str
    subject_id: str


@dataclass(frozen=True)
class DroppedAccount:
    account_id: int
    prior_snapshot_date: dt.date
    current_status: Optional[str]
    label: Optional[str]


def money(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def format_money(value: Decimal) -> str:
    return f"${value.quantize(MONEY_QUANTUM):,.2f}"


def format_percent(value: Decimal) -> str:
    pct = (value * Decimal("100")).quantize(Decimal("0.1"))
    return f"{f'{pct:f}'.rstrip('0').rstrip('.')}%"


def _date(value: Any) -> Optional[dt.date]:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    raise TypeError(f"Expected date/datetime/None, got {type(value).__name__}")


def _balance_is_stale(updated_at: Optional[dt.datetime], today: dt.date) -> bool:
    return updated_at is None or (today - updated_at.date()).days > BALANCE_STALE_DAYS


def _floor(account: AccountSnapshot, cfg: FirmConfig) -> Optional[Decimal]:
    size, trailing = money(account.account_size), money(cfg.trailing_drawdown)
    if size is None or trailing is None:
        return None
    hwm = account.high_water_mark if account.high_water_mark is not None else size
    lock_after = money(cfg.lock_drawdown_after) or Decimal("0")
    return size + lock_after if lock_after > 0 and hwm >= size + trailing + lock_after else hwm - trailing


def _project_weekdays(today: dt.date, shortfall: int) -> Optional[dt.date]:
    if shortfall <= 0:
        return today
    while shortfall:
        today += dt.timedelta(days=1)
        if today.weekday() < 5:
            shortfall -= 1
    return today


def drawdown_types_conflict(db_value: Optional[str], config_value: Optional[str]) -> bool:
    """Return whether known drawdown values contradict on the same axis.

    ``trailing`` records whether the drawdown trails and is orthogonal to
    config ``eod``/``intraday`` update timing. Only DB ``eod`` versus config
    ``intraday`` conflicts; absent or unrecognized values cannot conflict.
    """
    if db_value is None or config_value is None:
        return False
    db_type, config_type = db_value.lower(), config_value.lower()
    return db_type == "eod" and config_type == "intraday"


def derive_daily_pnl(
    eod_balances: Iterable[EndOfDayBalance], account_size: Optional[int], payouts: Iterable[PayoutRecord],
) -> tuple[DailyPnl, ...]:
    """Purely derive real-account daily P&L from ET EOD cash balances.

    The first EOD balance is seeded from account size; payout withdrawals are
    added back because they are not trading losses.
    """
    if account_size is None:
        return ()
    rows = tuple(sorted(eod_balances, key=lambda row: row.date))
    if any(left.date == right.date for left, right in zip(rows, rows[1:])):
        raise ValueError("EOD balance series contains duplicate dates")
    payouts_by_date: dict[dt.date, Decimal] = {}
    for payout in payouts:
        payouts_by_date[payout.payout_date] = payouts_by_date.get(payout.payout_date, Decimal("0")) + payout.amount
    previous = Decimal(account_size)
    result: list[DailyPnl] = []
    for row in rows:
        result.append(DailyPnl(row.date, row.cash_value - previous + payouts_by_date.get(row.date, Decimal("0"))))
        previous = row.cash_value
    return tuple(result)


def compute_eligibility(
    account: AccountSnapshot, firm_cfg: Optional[FirmConfig], payouts: Iterable[PayoutRecord],
    daily_pnl: Iterable[DailyPnl], today: dt.date, *, balance_from_db_fallback: bool = False,
) -> EligibilityResult:
    """Compute one account's payout state without IO or an implicit clock."""
    flags: list[str] = []
    if balance_from_db_fallback:
        flags.append(BALANCE_FROM_DB_FALLBACK_FLAG)
    constraints: list[Constraint] = []
    payout_rows, daily_rows = tuple(payouts), tuple(sorted(daily_pnl, key=lambda row: row.date))
    ordinal, balance, size = len(payout_rows) + 1, account.current_balance, money(account.account_size)
    if firm_cfg is None:
        flags.append(UNKNOWN_FIRM_CONFIG_FLAG)
        constraints.append(Constraint("firm_config", False, "cannot evaluate payout rules without a firm configuration", 0, False))
    elif drawdown_types_conflict(account.drawdown_type, firm_cfg.drawdown_type):
        flags.append(DRAWDOWN_TYPE_MISMATCH_FLAG)
    if size is None:
        flags.append(MISSING_ACCOUNT_SIZE_FLAG)
    if balance is None:
        flags.append(MISSING_CURRENT_BALANCE_FLAG)
    elif _balance_is_stale(account.balance_updated_at, today):
        flags.append(STALE_BALANCE_FLAG)

    max_row = max(daily_rows, key=lambda row: row.pnl, default=None)
    max_day_profit = max_row.pnl if max_row else None
    max_day_date = max_row.date if max_row else None
    fills_lifetime_profit = sum((row.pnl for row in daily_rows), Decimal("0"))
    total_profit: Optional[Decimal] = None
    if balance is not None and size is not None:
        # The firm's own consistency denominator, pinned to the 2026-07-23 Bulenox
        # account report in #1236: 6236.14 / (62427.74 - 50000) = 50.18% reproduces the
        # firm's displayed 50%, while adding the $1,500 payout back gives 44.78% and does
        # not. Prior payouts are therefore EXCLUDED here even though derive_daily_pnl()
        # deliberately adds them back — the daily series measures trading days, this
        # measures the profit the firm will price a withdrawal against.
        balance_profit = balance - size
        if balance_profit > 0:
            # The independently-derived fill series is a second opinion, but only ever a
            # downward one. It is on the payout-inclusive basis, so it may tighten the
            # firm's number and must never replace it.
            total_profit = min(balance_profit, fills_lifetime_profit) if fills_lifetime_profit > 0 else balance_profit
        else:
            # No firm-recognised profit. Letting the payout-inclusive series supply a
            # positive denominator here would publish a ratio the firm does not
            # recognise, and would suppress this flag — fail-open in exactly the
            # direction #1236 warned about.
            flags.append(NO_POSITIVE_PROFIT_DENOMINATOR_FLAG)

    ratio: Optional[float] = None
    threshold_float: Optional[float] = None
    qualifying_days: Optional[int] = None
    qualifying_required: Optional[int] = None
    qualifying_shortfall: Optional[int] = None
    qualifying_day_rate: Optional[float] = None
    buffer: Optional[Decimal] = None
    withdrawable: Optional[Decimal] = None
    if firm_cfg is not None:
        threshold = money(firm_cfg.pa_consistency_threshold) or Decimal("0")
        threshold_float = float(threshold)
        consistency_evaluable = threshold > 0 and bool(daily_rows) and max_day_profit is not None and total_profit is not None
        if threshold <= 0:
            constraints.append(Constraint("consistency", True, "firm has no PA consistency rule", 3))
        elif not daily_rows:
            flags.append(NO_FILL_DATA_FLAG)
            constraints.append(Constraint("consistency", False, "cannot evaluate consistency without realized fills", 3, False))
        elif not consistency_evaluable:
            flags.append(INSUFFICIENT_CONSISTENCY_DATA_FLAG)
            constraints.append(Constraint("consistency", False, "cannot evaluate consistency from available profit data", 3, False))
        else:
            assert max_day_profit is not None and max_day_date is not None and total_profit is not None
            actual_ratio = max_day_profit / total_profit
            ratio = float(actual_ratio)
            needed = max(Decimal("0"), (max_day_profit / threshold) - total_profit)
            constraints.append(Constraint("consistency", actual_ratio <= threshold,
                f"peak day {format_money(max_day_profit)} on {max_day_date.isoformat()} is {format_percent(actual_ratio)} of {format_money(total_profit)} total profit (limit {format_percent(threshold)}); needs {format_money(needed)} additional profit", 3))
            # EOD boundaries differ from the firm's Payout Trading Days boundary.
            flags.append(QUALIFYING_DAYS_PROXY_FLAG)

        qualifying_required = int(firm_cfg.payout_qualifying_days)
        minimum = money(firm_cfg.payout_min_day_profit) or Decimal("0")
        if not daily_rows:
            if NO_FILL_DATA_FLAG not in flags:
                flags.append(NO_FILL_DATA_FLAG)
            constraints.append(Constraint("qualifying_days", False, "cannot count qualifying days without realized fills", 1, False))
        else:
            cycle_start = max((row.payout_date for row in payout_rows), default=None) or account.pa_activation_date or daily_rows[0].date
            cycle_rows = tuple(row for row in daily_rows if cycle_start <= row.date <= today)
            qualifying_days = sum(1 for row in cycle_rows if row.pnl >= minimum)
            observed_trading_days = len(cycle_rows)
            qualifying_day_rate = qualifying_days / observed_trading_days if observed_trading_days > 0 else None
            qualifying_shortfall = max(0, qualifying_required - qualifying_days)
            # Our EOD boundary is not the firm's. On 2026-07-23 Bulenox reported 19
            # "Payout Trading Days" for account 24 while this count gave 6, so an
            # unsatisfied verdict here is deliberately conservative and must send the
            # operator to the firm's own figure rather than assert ours is the truth.
            constraints.append(Constraint("qualifying_days", qualifying_days >= qualifying_required,
                f"counted {qualifying_days} of {qualifying_required} qualifying days at >= {format_money(minimum)} "
                f"(needs {qualifying_shortfall} more) — our end-of-day boundary differs from the firm's, so check "
                f"the firm's own Payout Trading Days before treating this as the blocker", 1))

        floor, safety = _floor(account, firm_cfg), money(firm_cfg.safety_net_buffer) or Decimal("0")
        if balance is None or floor is None:
            flags.append(INSUFFICIENT_DRAWDOWN_DATA_FLAG)
            constraints.append(Constraint("drawdown_buffer", False, "cannot evaluate drawdown buffer without balance and account size", 2, False))
        else:
            buffer = balance - floor
            constraints.append(Constraint("drawdown_buffer", buffer > safety,
                f"buffer {format_money(buffer)} above floor; requires more than {format_money(safety)}", 2))
            if size is not None:
                cap = (money(firm_cfg.payout_first_cap) or Decimal("0")) if ordinal <= 3 else None
                split = money(firm_cfg.payout_split_first if ordinal <= 3 else firm_cfg.payout_split_after) or Decimal("0")
                gross = max(Decimal("0"), min(balance - size, balance - floor - safety))
                withdrawable = (min(gross, cap) if cap is not None and cap > 0 else gross) * split
                withdrawable = withdrawable.quantize(MONEY_QUANTUM, rounding=ROUND_DOWN)
        evidence = bool(payout_rows) or account.first_payout_date is not None
        missing = account.status in {"pa_active", "funded"} and account.pa_activation_date is None
        if missing and evidence:
            flags.append(ACTIVATION_DATE_MISSING_FLAG)
        constraints.append(Constraint("activation", not (missing and not evidence),
            "PA activation date is required before a withdrawal" if missing and not evidence else "PA activation recorded or evidenced by payout history", 4))

    unsatisfied = sorted((c for c in constraints if not c.satisfied and c.evaluable), key=lambda c: (-c.clears_rank, c.key))
    binding = unsatisfied[0] if unsatisfied else None
    blocking_flags = set(flags) & BLOCKING_FLAGS
    verdict = "not_eligible" if binding else "cannot_determine" if blocking_flags else "eligible"
    next_date = None
    if binding is not None and binding.key == "qualifying_days" and qualifying_shortfall is not None:
        last = max((row.date for row in daily_rows if row.date <= today), default=None)
        if last is not None and (today - last).days <= RECENT_TRADING_DAYS and qualifying_day_rate is not None and qualifying_day_rate > 0:
            needed = math.ceil(qualifying_shortfall / qualifying_day_rate)
            if needed <= PROJECTION_HORIZON_DAYS:
                next_date = _project_weekdays(today, needed)
    return EligibilityResult(account.id, verdict, withdrawable, ordinal, total_profit, max_day_profit, max_day_date, ratio,
        threshold_float, qualifying_days, qualifying_required, buffer, binding.key if binding else None,
        binding.detail if binding else None, next_date, tuple(constraints), tuple(sorted(set(flags))))


def progress_stall(
    account: AccountSnapshot, firm_cfg: Optional[FirmConfig], result: EligibilityResult,
    daily_pnl: Iterable[DailyPnl], today: dt.date,
) -> tuple[bool, Optional[int], int]:
    """Return (stalled, days_since_qualifying_day, observed_recent_days) for a funded account
    whose qualifying-day production has stopped."""
    if account.status not in set(MONITORED_STATUSES) or result.verdict == "eligible" or firm_cfg is None:
        return False, None, 0
    minimum = money(firm_cfg.payout_min_day_profit) or Decimal("0")
    rows = tuple(sorted((row for row in daily_pnl if row.date <= today), key=lambda row: row.date))
    recent = rows[-STALL_LOOKBACK_TRADING_DAYS:]
    qualifying_dates = [row.date for row in rows if row.pnl >= minimum]
    days_since_qualifying_day = (today - qualifying_dates[-1]).days if qualifying_dates else None
    if len(recent) < STALL_MIN_OBSERVED_DAYS:
        return False, days_since_qualifying_day, len(recent)
    return not any(row.pnl >= minimum for row in recent), days_since_qualifying_day, len(recent)


def activation_sla_alert(account: AccountSnapshot, firm_cfg: Optional[FirmConfig], today: dt.date, sla_days: int) -> Optional[str]:
    if account.status != "eval_passed" or account.pa_activation_date is not None or account.eval_pass_date is None:
        return None
    age = (today - account.eval_pass_date).days
    if age < sla_days:
        return None
    tier = "🚨 CRITICAL / stalled" if age >= 14 else "🔶 WARNING" if age >= 7 else "⚠️ NOTICE"
    cost = account.activation_cost if account.activation_cost is not None else money(firm_cfg.activation_fee) if firm_cfg else None
    if cost is None:
        cost_text, verb = "activation cost unknown — check firm dashboard", "activate"
    elif cost == 0:
        cost_text, verb = "no activation fee per firm config", "confirm activation for"
    else:
        cost_text, verb = f"activation cost {format_money(cost)}", "pay activation for"
    name = account.account_name or f"account #{account.id}"
    return f"{tier} — PA activation overdue ({age} days)\n{account.firm} {name}: {cost_text}.\nAction: open the {account.firm} dashboard on your phone, {verb} {name}, then record the PA activation date."


def progress_stall_alert(
    account: AccountSnapshot, days_since_qualifying_day: Optional[int], observed_recent_days: int,
    firm_cfg: FirmConfig,
) -> str:
    minimum = money(firm_cfg.payout_min_day_profit) or Decimal("0")
    name = account.account_name or f"account #{account.id}"
    last_qualifying = (
        f"last qualifying day {days_since_qualifying_day} days ago"
        if days_since_qualifying_day is not None else "no qualifying day on record"
    )
    return (
        f"🔶 WARNING — payout progress stalled\n"
        f"{account.firm} {name}: no qualifying day (>= {format_money(minimum)}) in the last "
        f"{observed_recent_days} observed trading days; {last_qualifying}.\n"
        "Action: this seat is not producing qualifying days; assign or enable a verified strategy on it, "
        "because the account cannot rebuild consistency while idle."
    )


ACCOUNTS_QUERY = text("""SELECT id, firm, account_name, account_size, drawdown_type, status, current_balance, total_payouts,
 pa_activation_date, first_payout_date, eval_pass_date, activation_cost, balance_updated_at, high_water_mark
 FROM prop_farm_accounts WHERE status = ANY(:statuses) AND (:account_id IS NULL OR id = :account_id) ORDER BY id""")
PAYOUTS_QUERY = text("SELECT payout_date, amount FROM prop_farm_payouts WHERE account_id = :account_id ORDER BY payout_date")
LATEST_BALANCE_QUERY = text("""SELECT cash_value, observed_at FROM nt_account_snapshots
 WHERE account_name = :account_name AND cash_value IS NOT NULL
 ORDER BY observed_at DESC NULLS LAST LIMIT 1""")
EOD_BALANCES_QUERY = text("""WITH eod AS (
 SELECT DISTINCT ON ((observed_at AT TIME ZONE 'America/New_York')::date)
 (observed_at AT TIME ZONE 'America/New_York')::date AS d, cash_value
 FROM nt_account_snapshots WHERE account_name = :account_name AND cash_value IS NOT NULL
 ORDER BY 1, observed_at DESC
) SELECT d, cash_value FROM eod ORDER BY d""")
# Strictly earlier means a same-day re-run re-fires an eligible alert instead of suppressing it.
PRIOR_SNAPSHOT_QUERY = text("""SELECT snapshot_date, verdict, binding_constraint
 FROM payout_eligibility_snapshots
 WHERE account_id = :account_id AND snapshot_date < :today
 ORDER BY snapshot_date DESC LIMIT 1""")
# Who was evaluated recently, and what is their status now? A LEFT JOIN so an account
# row deleted outright still surfaces (status NULL) instead of vanishing with its history.
PRIOR_MONITORED_QUERY = text("""WITH latest AS (
 SELECT account_id, MAX(snapshot_date) AS snapshot_date FROM payout_eligibility_snapshots
 WHERE snapshot_date < :today GROUP BY account_id
) SELECT l.account_id, l.snapshot_date, pfa.status, pfa.firm, pfa.account_name
 FROM latest l LEFT JOIN prop_farm_accounts pfa ON pfa.id = l.account_id
 WHERE l.snapshot_date >= :since ORDER BY l.account_id""")
UPSERT_QUERY = text("""INSERT INTO payout_eligibility_snapshots (account_id, snapshot_date, verdict, withdrawable_amount, payout_ordinal, total_profit, max_day_profit, max_day_date, consistency_ratio, consistency_threshold, qualifying_days, qualifying_days_required, buffer_above_floor, binding_constraint, binding_constraint_detail, next_eligible_date, data_quality_flags) VALUES (:account_id, :snapshot_date, :verdict, :withdrawable_amount, :payout_ordinal, :total_profit, :max_day_profit, :max_day_date, :consistency_ratio, :consistency_threshold, :qualifying_days, :qualifying_days_required, :buffer_above_floor, :binding_constraint, :binding_constraint_detail, :next_eligible_date, :data_quality_flags) ON CONFLICT (account_id, snapshot_date) DO UPDATE SET verdict=EXCLUDED.verdict, withdrawable_amount=EXCLUDED.withdrawable_amount, payout_ordinal=EXCLUDED.payout_ordinal, total_profit=EXCLUDED.total_profit, max_day_profit=EXCLUDED.max_day_profit, max_day_date=EXCLUDED.max_day_date, consistency_ratio=EXCLUDED.consistency_ratio, consistency_threshold=EXCLUDED.consistency_threshold, qualifying_days=EXCLUDED.qualifying_days, qualifying_days_required=EXCLUDED.qualifying_days_required, buffer_above_floor=EXCLUDED.buffer_above_floor, binding_constraint=EXCLUDED.binding_constraint, binding_constraint_detail=EXCLUDED.binding_constraint_detail, next_eligible_date=EXCLUDED.next_eligible_date, data_quality_flags=EXCLUDED.data_quality_flags, computed_at=NOW()""")


def snapshot_from_row(row: dict[str, Any]) -> AccountSnapshot:
    updated = row["balance_updated_at"]
    if updated is not None and not isinstance(updated, dt.datetime):
        raise TypeError("balance_updated_at must be datetime")
    return AccountSnapshot(int(row["id"]), str(row["firm"]), row["account_name"], int(row["account_size"]) if row["account_size"] is not None else None,
        row["drawdown_type"], str(row["status"]), money(row["current_balance"]), money(row["total_payouts"]), _date(row["pa_activation_date"]),
        _date(row["first_payout_date"]), _date(row["eval_pass_date"]), money(row["activation_cost"]), updated, money(row["high_water_mark"]))


def result_params(result: EligibilityResult, today: dt.date) -> dict[str, Any]:
    values = asdict(result); values.pop("constraints"); values["snapshot_date"] = today; values["data_quality_flags"] = list(result.data_quality_flags); return values


def classify_transition(prior: Optional[PriorSnapshot], result: EligibilityResult) -> Transition:
    newly_eligible = result.verdict == "eligible" and (prior is None or prior.verdict != "eligible")
    changed = prior is not None and (prior.verdict != result.verdict or prior.binding_constraint != result.binding_constraint)
    return Transition(result.account_id, prior, result.verdict, result.binding_constraint, newly_eligible, changed)


def json_default(value: Any) -> Any:
    if isinstance(value, Decimal): return str(value)
    if isinstance(value, (dt.date, dt.datetime)): return value.isoformat()
    raise TypeError(f"Not JSON serializable: {type(value).__name__}")


TELEGRAM_MAX_CHARS = 4096  # Telegram sendMessage limit, in UTF-16 code units


def _dropped_row_value(row: Any, key: str) -> Any:
    mapping = getattr(row, "_mapping", row)
    try: return mapping[key]
    except TypeError: return getattr(row, key)


def detect_dropped_accounts(prior_rows: Iterable[Any], evaluated_ids: set[int]) -> tuple[DroppedAccount, ...]:
    """Report recently-evaluated accounts that are absent from today's monitored set.

    Silence requires the account's current status to be an explicitly declared
    terminal exit; every other absence — an unrecognized status literal, a deleted
    row — is loud by construction rather than by enumeration.
    """
    dropped: list[DroppedAccount] = []
    for row in prior_rows:
        account_id = int(_dropped_row_value(row, "account_id"))
        status = _dropped_row_value(row, "status")
        if account_id in evaluated_ids or status in EXPECTED_EXIT_STATUSES: continue
        snapshot_date = _date(_dropped_row_value(row, "snapshot_date"))
        if snapshot_date is None: raise TypeError("prior snapshot_date must be date")
        firm, account_name = _dropped_row_value(row, "firm"), _dropped_row_value(row, "account_name")
        label = f"{firm} {account_name}" if firm and account_name else firm or None
        dropped.append(DroppedAccount(account_id, snapshot_date, status, label))
    return tuple(sorted(dropped, key=lambda account: account.account_id))


def monitoring_dropped_alert(dropped: Iterable[DroppedAccount]) -> Optional[str]:
    accounts = tuple(sorted(dropped, key=lambda account: account.account_id))
    if not accounts: return None
    lines = ["🟠 PAYOUT MONITORING DROPPED — an account left the eligibility monitor"]
    for account in accounts:
        name = f"{account.label} (#{account.account_id})" if account.label else f"#{account.account_id}"
        status = "account removed from prop_farm_accounts" if account.current_status is None else f"status now '{account.current_status}'"
        lines.append(f"{name}: last evaluated {account.prior_snapshot_date.isoformat()}, {status}")
    lines.append("Action: confirm this is intended — if the account is still funded it is no longer being checked for payout eligibility.")
    return "\n".join(lines)


def route_monitoring_dropped(dropped: Iterable[DroppedAccount]) -> Optional[AlertRoute]:
    accounts = tuple(sorted(dropped, key=lambda account: account.account_id))
    if not accounts: return None
    return AlertRoute(MONITORING_DROPPED_ALERT_TYPE, "WARNING", ",".join(str(account.account_id) for account in accounts))


def should_notify(
    results: list[EligibilityResult], alerts: list[str], stall_alerts: Optional[list[str]] = None,
    dropped: Iterable[DroppedAccount] = (),
) -> bool:
    """Notify on any funded-account result, SLA alert, stall alert, or coverage drop."""
    return bool(results or alerts or stall_alerts or tuple(dropped))


def route_eligibility(results: list[EligibilityResult], transitions: Optional[dict[int, Transition]]) -> Optional[AlertRoute]:
    if not results:
        return None
    eligible = sorted(result.account_id for result in results if result.verdict == "eligible")
    if eligible:
        newly_eligible = [account_id for account_id in eligible if not transitions or (transition := transitions.get(account_id)) is None or transition.newly_eligible]
        subject_ids = newly_eligible or eligible
        return AlertRoute(ELIGIBILITY_ALERT_TYPE, "CRITICAL", ",".join(str(account_id) for account_id in subject_ids))
    undetermined = sorted(result.account_id for result in results if result.verdict == "cannot_determine")
    if undetermined:
        return AlertRoute(ELIGIBILITY_UNDETERMINED_ALERT_TYPE, "WARNING", ",".join(str(account_id) for account_id in undetermined))
    return AlertRoute(ELIGIBILITY_STATUS_ALERT_TYPE, "INFO", ",".join(str(result.account_id) for result in sorted(results, key=lambda result: result.account_id)))


def route_activation(alerts: list[str], account_ids: Optional[list[int]] = None) -> Optional[AlertRoute]:
    if not alerts:
        return None
    severity = "CRITICAL" if any("CRITICAL / stalled" in alert for alert in alerts) else "WARNING"
    subject_id = ",".join(str(account_id) for account_id in sorted(set(account_ids or []))) or "-"
    return AlertRoute(ACTIVATION_ALERT_TYPE, severity, subject_id)


def route_stall(alerts: list[str], account_ids: Optional[list[int]] = None) -> Optional[AlertRoute]:
    if not alerts:
        return None
    subject_id = ",".join(str(account_id) for account_id in sorted(set(account_ids or []))) or "-"
    return AlertRoute(STALL_ALERT_TYPE, "WARNING", subject_id)


def build_notifications(
    results: list[EligibilityResult], alerts: list[str], transitions: Optional[dict[int, Transition]] = None,
    labels: Optional[dict[int, str]] = None, sla_account_ids: Optional[list[int]] = None,
    stall_alerts: Optional[list[str]] = None, stall_account_ids: Optional[list[int]] = None,
    dropped: Optional[Iterable[DroppedAccount]] = None,
) -> list[tuple[AlertRoute, str]]:
    notifications: list[tuple[AlertRoute, str]] = []
    eligibility_route = route_eligibility(results, transitions)
    eligibility_body = build_telegram_message(results, [], transitions, labels)
    if eligibility_route is not None and eligibility_body:
        notifications.append((eligibility_route, eligibility_body))
    activation_route = route_activation(alerts, sla_account_ids or [])
    activation_body = "\n".join(alerts)
    if activation_route is not None and activation_body:
        notifications.append((activation_route, activation_body))
    stalled = stall_alerts or []
    stall_route = route_stall(stalled, stall_account_ids or [])
    stall_body = "\n".join(stalled)
    if stall_route is not None and stall_body:
        notifications.append((stall_route, stall_body))
    dropped_rows = tuple(dropped or ())
    dropped_route = route_monitoring_dropped(dropped_rows)
    dropped_body = monitoring_dropped_alert(dropped_rows)
    if dropped_route is not None and dropped_body:
        notifications.append((dropped_route, dropped_body))
    return notifications


def build_telegram_message(
    results: list[EligibilityResult], alerts: list[str], transitions: Optional[dict[int, Transition]] = None,
    labels: Optional[dict[int, str]] = None,
) -> str:
    """Build the operator-facing payout and activation-SLA notification text."""
    if not transitions:
        message = "\n".join(f"{r.verdict.upper()} #{r.account_id}: withdrawable {format_money(r.withdrawable_amount) if r.withdrawable_amount is not None else 'unknown'}" + (f" — {r.binding_constraint_detail}" if r.binding_constraint_detail else "") for r in results)
        newly_eligible: list[tuple[int, EligibilityResult]] = []
    else:
        message = "\n".join(
            f"{r.verdict.upper()} #{r.account_id}: withdrawable {format_money(r.withdrawable_amount) if r.withdrawable_amount is not None else 'unknown'}" +
            (f" — {r.binding_constraint_detail}" if r.binding_constraint_detail else "") +
            (f" [changed since {transition.prior.snapshot_date.isoformat()}: verdict {transition.prior.verdict} -> {transition.current_verdict}; blocker {transition.prior.binding_constraint or 'none'} -> {transition.current_blocker or 'none'}]" if (transition := transitions.get(r.account_id)) and transition.changed and not transition.newly_eligible and transition.prior is not None else "")
            for r in results)
        newly_eligible = [(account_id, next(r for r in results if r.account_id == account_id)) for account_id, transition in sorted(transitions.items()) if transition.newly_eligible]
    body = message + ("\n" if message else "") + "\n".join(alerts) if alerts else message
    if newly_eligible:
        headline = ["🟢 PAYOUT ELIGIBLE — request the withdrawal"]
        for account_id, result in newly_eligible:
            label = labels.get(account_id) if labels else None
            name = f"{label} (#{account_id})" if label else f"#{account_id}"
            headline.append(f"{name}: withdrawable {format_money(result.withdrawable_amount) if result.withdrawable_amount is not None else 'unknown'}")
        headline.append("Action: open the firm dashboard and request this payout now.")
        return "\n".join(headline) + "\n\n" + body
    undetermined = sorted((result for result in results if result.verdict == "cannot_determine"), key=lambda result: result.account_id)
    if not undetermined:
        return body
    headline = ["🟡 CANNOT DETERMINE — payout eligibility is unknown"]
    for result in undetermined:
        label = labels.get(result.account_id) if labels else None
        name = f"{label} (#{result.account_id})" if label else f"#{result.account_id}"
        blockers = ",".join(sorted(set(result.data_quality_flags) & BLOCKING_FLAGS))
        headline.append(f"{name}: blocked by {blockers}")
    headline.append("Action: resolve the data gap above; eligibility cannot be answered until it clears.")
    return "\n".join(headline) + "\n\n" + body


def telegram_length(text: str) -> int:
    """Return the Telegram message length in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def chunk_message(text: str, limit: int = TELEGRAM_MAX_CHARS) -> list[str]:
    """Split text on lines, hard-splitting only lines that exceed Telegram's limit."""
    if not text: return []
    if limit <= 0: raise ValueError("limit must be positive")
    chunks: list[str] = []; current = ""
    def append_piece(piece: str) -> None:
        nonlocal current
        if current: chunks.append(current)
        current = piece
    for line in text.split("\n"):
        if telegram_length(line) <= limit:
            candidate = f"{current}\n{line}" if current else line
            if telegram_length(candidate) <= limit: current = candidate
            else: append_piece(line)
            continue
        if current: chunks.append(current); current = ""
        piece = ""
        for char in line:
            if telegram_length(char) > limit: raise ValueError("limit cannot contain one Unicode character")
            if telegram_length(piece + char) > limit: chunks.append(piece); piece = char
            else: piece += char
        if piece: chunks.append(piece)
    if current: chunks.append(current)
    return chunks


def send_telegram(message: str, no_telegram: bool, route: Optional[AlertRoute] = None) -> bool:
    if no_telegram:
        return True
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("telegram_not_configured: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
        return False

    scripts_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../../scripts")
    )
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from notify import notify

    route = route or AlertRoute(ELIGIBILITY_STATUS_ALERT_TYPE, "INFO", "-")
    for chunk in chunk_message(message):
        if not notify(
            route.alert_type,
            route.subject_id,
            route.severity,
            chunk,
            source="engine/src/jobs/payout_eligibility.py",
            parse_mode=None,
            timeout=TELEGRAM_HTTP_TIMEOUT,
        ):
            return False
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compute prop-farm payout eligibility.")
    parser.add_argument("--dry-run", action="store_true"); parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--json", action="store_true"); parser.add_argument("--account-id", type=int)
    parser.add_argument("--sla-days", type=int, default=ACTIVATION_SLA_DAYS)
    args = parser.parse_args()
    if args.sla_days < 0: parser.error("--sla-days must be non-negative")
    return args


def run(args: argparse.Namespace) -> int:
    today, results, alerts, errors = dt.datetime.now(ET).date(), [], [], 0
    sla_account_ids: list[int] = []
    stall_alerts: list[str] = []
    stall_account_ids: list[int] = []
    dropped: tuple[DroppedAccount, ...] = ()
    transitions: dict[int, Transition] = {}; labels: dict[int, str] = {}
    try:
        with get_db() as session:
            rows = [dict(row._mapping) for row in session.execute(ACCOUNTS_QUERY, {"account_id": args.account_id, "statuses": list(QUERY_STATUSES)}).fetchall()]
            monitored = [row for row in rows if row["status"] in set(MONITORED_STATUSES)]
            if args.account_id is None and not monitored:
                errors += 1; log.error("payout_eligibility_no_monitored_accounts: rows=%d matched the account query but none are %s — the payout producer has no subject; a zero-account run would otherwise notify nothing and exit 0", len(rows), "/".join(MONITORED_STATUSES))
            for row in rows:
                account = snapshot_from_row(row)
                try:
                    try: cfg = get_firm_config(account.firm, account.account_size) if account.account_size is not None else None
                    except KeyError: cfg = None; log.warning("unknown_firm_config: account_id=%s", account.id)
                    if account.status in set(MONITORED_STATUSES):
                        payouts = tuple(PayoutRecord(_date(item._mapping["payout_date"]), money(item._mapping["amount"]) or Decimal("0")) for item in session.execute(PAYOUTS_QUERY, {"account_id": account.id}).fetchall())
                        latest = session.execute(LATEST_BALANCE_QUERY, {"account_name": account.account_name}).fetchone() if account.account_name else None
                        fallback = latest is None
                        if latest is not None:
                            latest_map = latest._mapping
                            observed = latest_map["observed_at"]
                            if observed is not None and not isinstance(observed, dt.datetime): raise TypeError("snapshot observed_at must be datetime")
                            account = replace(account, current_balance=money(latest_map["cash_value"]), balance_updated_at=observed)
                        eod = tuple(EndOfDayBalance(_date(item._mapping["d"]), money(item._mapping["cash_value"]) or Decimal("0")) for item in session.execute(EOD_BALANCES_QUERY, {"account_name": account.account_name}).fetchall()) if account.account_name else ()
                        daily_pnl = derive_daily_pnl(eod, account.account_size, payouts)
                        result = compute_eligibility(account, cfg, payouts, daily_pnl, today, balance_from_db_fallback=fallback)
                        results.append(result)
                        stalled, days_since_qualifying_day, observed_recent_days = progress_stall(
                            account, cfg, result, daily_pnl, today,
                        )
                        if stalled:
                            assert cfg is not None
                            stall_alerts.append(progress_stall_alert(
                                account, days_since_qualifying_day, observed_recent_days, cfg,
                            ))
                            stall_account_ids.append(account.id)
                        # A failed history read must alert rather than suppress a withdrawal opportunity.
                        prior = None
                        try:
                            prior_row = session.execute(PRIOR_SNAPSHOT_QUERY, {"account_id": account.id, "today": today}).fetchone()
                            if prior_row is not None:
                                prior_map = prior_row._mapping; prior_date = _date(prior_map["snapshot_date"])
                                if prior_date is None: raise TypeError("prior snapshot_date must be date")
                                prior = PriorSnapshot(prior_date, str(prior_map["verdict"]), prior_map["binding_constraint"])
                        except Exception:
                            errors += 1; log.exception("prior_snapshot_read_failed: account_id=%s", account.id)
                        transitions[account.id] = classify_transition(prior, result)
                        labels[account.id] = f"{account.firm} {account.account_name}" if account.account_name else account.firm
                        if not args.dry_run: session.execute(UPSERT_QUERY, result_params(result, today))
                    alert = activation_sla_alert(account, cfg, today, args.sla_days)
                    if alert is not None: alerts.append(alert); sla_account_ids.append(account.id)
                except Exception as exc:
                    errors += 1; log.exception("account_compute_failed: account_id=%s error=%s", account.id, exc)
            if args.account_id is None:
                try:
                    prior_rows = session.execute(PRIOR_MONITORED_QUERY, {"today": today, "since": today - dt.timedelta(days=COVERAGE_LOOKBACK_DAYS)}).fetchall()
                    # A detected drop carries its own WARNING alert; it must not also
                    # increment errors, or #1386's ExecStopPost observer double-alerts
                    # the same condition at CRITICAL. A failed READ is a real error.
                    dropped = detect_dropped_accounts(prior_rows, {result.account_id for result in results})
                except Exception:
                    errors += 1; log.exception("monitoring_coverage_read_failed")
            if not args.dry_run: session.commit()
    except Exception as exc:
        log.exception("payout_eligibility_fatal_error: %s", exc); return 1
    if args.json: print(json.dumps({"snapshot_date": today, "results": [asdict(item) for item in results], "activation_sla_alerts": alerts, "progress_stall_alerts": stall_alerts, "monitoring_dropped": [asdict(item) for item in dropped]}, default=json_default))
    else:
        for result in results: print(f"#{result.account_id}: {result.verdict}; withdrawable {format_money(result.withdrawable_amount) if result.withdrawable_amount is not None else 'unknown'}; blocker {result.binding_constraint or 'none'}")
        for alert in alerts: print(alert)
        for alert in stall_alerts: print(alert)
        for account in dropped:
            name = f"{account.label} (#{account.account_id})" if account.label else f"#{account.account_id}"
            status = "account removed from prop_farm_accounts" if account.current_status is None else f"status now '{account.current_status}'"
            print(f"PAYOUT MONITORING DROPPED {name}: last evaluated {account.prior_snapshot_date.isoformat()}, {status}")
    if should_notify(results, alerts, stall_alerts, dropped) and not args.dry_run:
        for route, body in build_notifications(results, alerts, transitions, labels, sla_account_ids, stall_alerts, stall_account_ids, dropped):
            if not send_telegram(body, args.no_telegram, route):
                errors += 1
                log.error("payout_eligibility_notification_failed: alert_type=%s results=%d alerts=%d stalls=%d drops=%d", route.alert_type, len(results), len(alerts), len(stall_alerts), len(dropped))
    log.info("payout_eligibility_complete: accounts=%d sla_alerts=%d dropped=%d errors=%d", len(results), len(alerts), len(dropped), errors)
    return 0 if errors == 0 else 1


def main() -> int: return run(parse_args())

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    sys.exit(main())
