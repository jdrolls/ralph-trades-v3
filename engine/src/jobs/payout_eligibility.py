"""Daily funded-account payout eligibility and eval activation SLA monitor."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

import requests
from sqlalchemy import text

from src.core.firm_configs import FirmConfig, get_firm_config
from src.database.connection import get_db

log = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10
# The trading calendar this system keys every realized fill to.
ET = ZoneInfo("America/New_York")
ACTIVATION_SLA_DAYS = 2
BALANCE_STALE_DAYS = 2
RECENT_TRADING_DAYS = 7
MONEY_QUANTUM = Decimal("0.01")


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
    sim_account_id: Optional[int]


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


def money(value: Any) -> Optional[Decimal]:
    """Convert database/config numeric values without introducing float error."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def format_money(value: Decimal) -> str:
    return f"${value.quantize(MONEY_QUANTUM):,.2f}"


def format_percent(value: Decimal) -> str:
    # quantize, not normalize: normalize() renders Decimal("0.40") as 4E+1, so the
    # operator-facing message read "limit 4e+1%" instead of "limit 40%". Trailing
    # ".0" is then trimmed so a whole-number firm threshold reads "40%", while a
    # computed ratio keeps its tenth ("59.5%"). The '.' halts rstrip("0"), so a
    # value like 50.0 trims to "50" and never to "5".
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
    if updated_at is None:
        return True
    return (today - updated_at.date()).days > BALANCE_STALE_DAYS


def _floor(account: AccountSnapshot, cfg: FirmConfig) -> Optional[Decimal]:
    """Return the configured drawdown floor, never a database-rule-derived floor."""
    size = money(account.account_size)
    trailing = money(cfg.trailing_drawdown)
    if size is None or trailing is None:
        return None

    high_water_mark = account.high_water_mark if account.high_water_mark is not None else size
    lock_after = money(cfg.lock_drawdown_after) or Decimal("0")
    trailing_floor = high_water_mark - trailing
    locked = lock_after > 0 and high_water_mark >= size + trailing + lock_after
    return size + lock_after if locked else trailing_floor


def _project_weekdays(today: dt.date, shortfall: int) -> Optional[dt.date]:
    """Return the future weekday on which one qualifying day per weekday clears shortfall."""
    if shortfall <= 0:
        return today
    date = today
    remaining = shortfall
    while remaining:
        date += dt.timedelta(days=1)
        if date.weekday() < 5:
            remaining -= 1
    return date


def compute_eligibility(
    account: AccountSnapshot,
    firm_cfg: Optional[FirmConfig],
    payouts: Iterable[PayoutRecord],
    daily_pnl: Iterable[DailyPnl],
    today: dt.date,
) -> EligibilityResult:
    """Compute one account's payout state without IO or an implicit clock.

    Binding rank is explicit and deterministic: activation requires a manual
    dashboard action and ranks highest, then consistency (a dollar shortfall),
    drawdown buffer (capital must be restored), then qualifying-day count.
    """
    flags: list[str] = []
    constraints: list[Constraint] = []
    payout_rows = tuple(payouts)
    daily_rows = tuple(sorted(daily_pnl, key=lambda row: row.date))
    ordinal = len(payout_rows) + 1

    if firm_cfg is None:
        flags.append("unknown_firm_config")
        constraints.append(Constraint("firm_config", False, "cannot evaluate payout rules without a firm configuration", 0, False))
    elif account.drawdown_type is not None and account.drawdown_type.lower() != firm_cfg.drawdown_type.lower():
        # The DB column is an operational record, not a source of payout rules.
        flags.append("drawdown_type_mismatch")
    if account.account_size is None:
        flags.append("missing_account_size")
    if account.current_balance is None:
        flags.append("missing_current_balance")
    elif _balance_is_stale(account.balance_updated_at, today):
        flags.append("stale_balance")

    balance = account.current_balance
    size = money(account.account_size)
    total_payouts = account.total_payouts or Decimal("0")
    max_row = max(daily_rows, key=lambda row: row.pnl, default=None)
    max_day_profit = max_row.pnl if max_row is not None else None
    max_day_date = max_row.date if max_row is not None else None
    fills_lifetime_profit = sum((row.pnl for row in daily_rows), Decimal("0"))
    total_profit: Optional[Decimal] = None
    if balance is not None and size is not None:
        balance_profit = balance + total_payouts - size
        positives = [value for value in (balance_profit, fills_lifetime_profit) if value > 0]
        if positives:
            total_profit = min(positives)
        else:
            flags.append("no_positive_profit_denominator")

    ratio: Optional[float] = None
    threshold_float: Optional[float] = None
    qualifying_days: Optional[int] = None
    qualifying_required: Optional[int] = None
    qualifying_shortfall: Optional[int] = None
    buffer: Optional[Decimal] = None
    withdrawable: Optional[Decimal] = None

    if firm_cfg is not None:
        threshold = money(firm_cfg.pa_consistency_threshold) or Decimal("0")
        threshold_float = float(threshold)
        if threshold <= 0:
            constraints.append(Constraint("consistency", True, "firm has no PA consistency rule", 3))
        elif not daily_rows:
            flags.append("no_fill_data")
            constraints.append(Constraint("consistency", False, "cannot evaluate consistency without realized fills", 3, False))
        elif max_day_profit is None or total_profit is None:
            flags.append("insufficient_consistency_data")
            constraints.append(Constraint("consistency", False, "cannot evaluate consistency from available profit data", 3, False))
        else:
            actual_ratio = max_day_profit / total_profit
            ratio = float(actual_ratio)
            needed = max(Decimal("0"), (max_day_profit / threshold) - total_profit)
            violated = actual_ratio > threshold
            detail = (
                f"peak day {format_money(max_day_profit)} on {max_day_date.isoformat()} is "
                f"{format_percent(actual_ratio)} of {format_money(total_profit)} total profit "
                f"(limit {format_percent(threshold)}); needs {format_money(needed)} additional profit"
            )
            constraints.append(Constraint("consistency", not violated, detail, 3))

        qualifying_required = int(firm_cfg.payout_qualifying_days)
        min_day_profit = money(firm_cfg.payout_min_day_profit) or Decimal("0")
        if not daily_rows:
            if "no_fill_data" not in flags:
                flags.append("no_fill_data")
            constraints.append(Constraint("qualifying_days", False, "cannot count qualifying days without realized fills", 1, False))
        else:
            latest_payout = max((row.payout_date for row in payout_rows), default=None)
            cycle_start = latest_payout or account.pa_activation_date or daily_rows[0].date
            qualifying_days = sum(
                1 for row in daily_rows
                if cycle_start <= row.date <= today and row.pnl >= min_day_profit
            )
            qualifying_shortfall = max(0, qualifying_required - qualifying_days)
            constraints.append(
                Constraint(
                    "qualifying_days",
                    qualifying_days >= qualifying_required,
                    f"needs {qualifying_shortfall} more qualifying days at >= {format_money(min_day_profit)}",
                    1,
                )
            )

        floor = _floor(account, firm_cfg)
        safety_buffer = money(firm_cfg.safety_net_buffer) or Decimal("0")
        if balance is None or floor is None:
            flags.append("insufficient_drawdown_data")
            constraints.append(Constraint("drawdown_buffer", False, "cannot evaluate drawdown buffer without balance and account size", 2, False))
        else:
            buffer = balance - floor
            violated = buffer <= safety_buffer
            constraints.append(
                Constraint(
                    "drawdown_buffer",
                    not violated,
                    f"buffer {format_money(buffer)} above floor; requires more than {format_money(safety_buffer)}",
                    2,
                )
            )
            if size is not None:
                first_cap = money(firm_cfg.payout_first_cap) or Decimal("0")
                if ordinal <= 3 and first_cap > 0:
                    cap: Optional[Decimal] = first_cap
                    split = money(firm_cfg.payout_split_first) or Decimal("0")
                else:
                    cap = None
                    split = money(firm_cfg.payout_split_after) or Decimal("0")
                floor_headroom = balance - floor - safety_buffer
                gross = max(Decimal("0"), min(balance - size, floor_headroom))
                capped = min(gross, cap) if cap is not None else gross
                withdrawable = (capped * split).quantize(MONEY_QUANTUM, rounding=ROUND_DOWN)

        activation_evidence = bool(payout_rows) or account.first_payout_date is not None
        activation_missing = account.status in {"pa_active", "funded"} and account.pa_activation_date is None
        if activation_missing and activation_evidence:
            flags.append("activation_date_missing")
        constraints.append(
            Constraint(
                "activation",
                not (activation_missing and not activation_evidence),
                "PA activation date is required before a withdrawal" if activation_missing and not activation_evidence else "PA activation recorded or evidenced by payout history",
                4,
            )
        )

    unsatisfied = sorted(
        (constraint for constraint in constraints if not constraint.satisfied and constraint.evaluable),
        key=lambda constraint: (-constraint.clears_rank, constraint.key),
    )
    binding = unsatisfied[0] if unsatisfied else None
    if binding is not None:
        verdict = "not_eligible"
    elif flags:
        verdict = "cannot_determine"
    else:
        verdict = "eligible"

    next_eligible_date: Optional[dt.date] = None
    if binding is not None and binding.key == "qualifying_days" and qualifying_shortfall is not None:
        completed_dates = [row.date for row in daily_rows if row.date <= today]
        last_trade_date = max(completed_dates, default=None)
        if last_trade_date is not None and (today - last_trade_date).days <= RECENT_TRADING_DAYS:
            next_eligible_date = _project_weekdays(today, qualifying_shortfall)

    return EligibilityResult(
        account_id=account.id,
        verdict=verdict,
        withdrawable_amount=withdrawable,
        payout_ordinal=ordinal,
        total_profit=total_profit,
        max_day_profit=max_day_profit,
        max_day_date=max_day_date,
        consistency_ratio=ratio,
        consistency_threshold=threshold_float,
        qualifying_days=qualifying_days,
        qualifying_days_required=qualifying_required,
        buffer_above_floor=buffer,
        binding_constraint=binding.key if binding else None,
        binding_constraint_detail=binding.detail if binding else None,
        next_eligible_date=next_eligible_date,
        constraints=tuple(constraints),
        data_quality_flags=tuple(sorted(set(flags))),
    )


def activation_sla_alert(
    account: AccountSnapshot,
    firm_cfg: Optional[FirmConfig],
    today: dt.date,
    sla_days: int,
) -> Optional[str]:
    """Return a phone-actionable alert, or None when activation is not overdue."""
    if account.status != "eval_passed" or account.pa_activation_date is not None or account.eval_pass_date is None:
        return None
    age_days = (today - account.eval_pass_date).days
    if age_days < sla_days:
        return None
    if age_days >= 14:
        tier = "🚨 CRITICAL / stalled"
    elif age_days >= 7:
        tier = "🔶 WARNING"
    else:
        tier = "⚠️ NOTICE"
    cost = account.activation_cost
    if cost is None and firm_cfg is not None:
        cost = money(firm_cfg.activation_fee)
    # A bare "activation cost $0.00" reads like a broken field on a phone, so a zero
    # fee says so in words. Genuinely-missing cost stays explicit rather than guessed.
    if cost is None:
        cost_text = "activation cost unknown — check firm dashboard"
        verb = "activate"
    elif cost == 0:
        cost_text = "no activation fee per firm config"
        verb = "confirm activation for"
    else:
        cost_text = f"activation cost {format_money(cost)}"
        verb = "pay activation for"
    name = account.account_name or f"account #{account.id}"
    return (
        f"{tier} — PA activation overdue ({age_days} days)\n"
        f"{account.firm} {name}: {cost_text}.\n"
        f"Action: open the {account.firm} dashboard on your phone, {verb} {name}, then record the PA activation date."
    )


ACCOUNTS_QUERY = text("""
    SELECT id, firm, account_name, account_size, drawdown_type, status,
           current_balance, total_payouts, pa_activation_date, first_payout_date, eval_pass_date,
           activation_cost, balance_updated_at, high_water_mark, sim_account_id
      FROM prop_farm_accounts
     WHERE status IN ('pa_active', 'funded', 'eval_passed')
       AND (:account_id IS NULL OR id = :account_id)
     ORDER BY id
""")
PAYOUTS_QUERY = text("""
    SELECT payout_date, amount FROM prop_farm_payouts
     WHERE account_id = :account_id ORDER BY payout_date
""")
DAILY_PNL_QUERY = text("""
    SELECT (p.closed_at AT TIME ZONE 'UTC' AT TIME ZONE 'America/New_York')::date AS d,
           SUM(p.realized_pnl) AS day_pnl
      FROM live_positions p
      JOIN live_strategies ls ON ls.id = p.live_strategy_id
     WHERE ls.sim_account_id = :sim_account_id AND p.closed_at IS NOT NULL
     GROUP BY 1 ORDER BY 1
""")
UPSERT_QUERY = text("""
    INSERT INTO payout_eligibility_snapshots (
      account_id, snapshot_date, verdict, withdrawable_amount, payout_ordinal,
      total_profit, max_day_profit, max_day_date, consistency_ratio,
      consistency_threshold, qualifying_days, qualifying_days_required,
      buffer_above_floor, binding_constraint, binding_constraint_detail,
      next_eligible_date, data_quality_flags
    ) VALUES (
      :account_id, :snapshot_date, :verdict, :withdrawable_amount, :payout_ordinal,
      :total_profit, :max_day_profit, :max_day_date, :consistency_ratio,
      :consistency_threshold, :qualifying_days, :qualifying_days_required,
      :buffer_above_floor, :binding_constraint, :binding_constraint_detail,
      :next_eligible_date, :data_quality_flags
    ) ON CONFLICT (account_id, snapshot_date) DO UPDATE SET
      verdict = EXCLUDED.verdict, withdrawable_amount = EXCLUDED.withdrawable_amount,
      payout_ordinal = EXCLUDED.payout_ordinal, total_profit = EXCLUDED.total_profit,
      max_day_profit = EXCLUDED.max_day_profit, max_day_date = EXCLUDED.max_day_date,
      consistency_ratio = EXCLUDED.consistency_ratio, consistency_threshold = EXCLUDED.consistency_threshold,
      qualifying_days = EXCLUDED.qualifying_days, qualifying_days_required = EXCLUDED.qualifying_days_required,
      buffer_above_floor = EXCLUDED.buffer_above_floor, binding_constraint = EXCLUDED.binding_constraint,
      binding_constraint_detail = EXCLUDED.binding_constraint_detail,
      next_eligible_date = EXCLUDED.next_eligible_date, data_quality_flags = EXCLUDED.data_quality_flags,
      computed_at = NOW()
""")


def snapshot_from_row(row: dict[str, Any]) -> AccountSnapshot:
    updated = row["balance_updated_at"]
    if updated is not None and not isinstance(updated, dt.datetime):
        raise TypeError("balance_updated_at must be datetime")
    return AccountSnapshot(
        id=int(row["id"]), firm=str(row["firm"]), account_name=row["account_name"],
        account_size=int(row["account_size"]) if row["account_size"] is not None else None,
        drawdown_type=row["drawdown_type"], status=str(row["status"]),
        current_balance=money(row["current_balance"]), total_payouts=money(row["total_payouts"]),
        pa_activation_date=_date(row["pa_activation_date"]), first_payout_date=_date(row["first_payout_date"]),
        eval_pass_date=_date(row["eval_pass_date"]), activation_cost=money(row["activation_cost"]),
        balance_updated_at=updated, high_water_mark=money(row["high_water_mark"]),
        sim_account_id=int(row["sim_account_id"]) if row["sim_account_id"] is not None else None,
    )


def result_params(result: EligibilityResult, today: dt.date) -> dict[str, Any]:
    values = asdict(result)
    values.pop("constraints")
    values["snapshot_date"] = today
    values["data_quality_flags"] = list(result.data_quality_flags)
    return values


def json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    raise TypeError(f"Not JSON serializable: {type(value).__name__}")


def send_telegram(message: str, no_telegram: bool) -> None:
    if no_telegram:
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("telegram_skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=TELEGRAM_HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            log.error("telegram_send_non_200: status=%d body=%s", resp.status_code, resp.text[:300])
    except Exception as exc:
        log.warning("telegram_send_exception: %s", exc)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compute prop-farm payout eligibility.")
    parser.add_argument("--dry-run", action="store_true", help="Compute and print without DB writes or Telegram.")
    parser.add_argument("--no-telegram", action="store_true", help="Do not send the daily summary.")
    parser.add_argument("--json", action="store_true", help="Emit complete machine-readable results on stdout.")
    parser.add_argument("--account-id", type=int, help="Restrict scan to one prop_farm_accounts id.")
    parser.add_argument("--sla-days", type=int, default=ACTIVATION_SLA_DAYS, help="Activation SLA days (default: %(default)s).")
    args = parser.parse_args()
    if args.sla_days < 0:
        parser.error("--sla-days must be non-negative")
    return args


def run(args: argparse.Namespace) -> int:
    # ET, not UTC. Per-day realized P&L is bucketed by America/New_York date, and the
    # timer fires at 14:00 UTC -- but a UTC "today" would roll a day early for any
    # evening run, mis-dating the snapshot and inflating the activation-SLA age by one
    # day against the same ET calendar the fills are keyed to.
    today = dt.datetime.now(ET).date()
    results: list[EligibilityResult] = []
    alerts: list[str] = []
    errors = 0
    try:
        with get_db() as session:
            rows = [dict(row._mapping) for row in session.execute(ACCOUNTS_QUERY, {"account_id": args.account_id}).fetchall()]
            for row in rows:
                account = snapshot_from_row(row)
                try:
                    try:
                        cfg: Optional[FirmConfig] = get_firm_config(account.firm, account.account_size) if account.account_size is not None else None
                    except KeyError:
                        cfg = None
                        log.warning("unknown_firm_config: account_id=%s firm=%s size=%s", account.id, account.firm, account.account_size)
                    if account.status in {"pa_active", "funded"}:
                        payout_rows = tuple(PayoutRecord(_date(item._mapping["payout_date"]), money(item._mapping["amount"]) or Decimal("0")) for item in session.execute(PAYOUTS_QUERY, {"account_id": account.id}).fetchall())
                        daily_rows = () if account.sim_account_id is None else tuple(
                            DailyPnl(_date(item._mapping["d"]), money(item._mapping["day_pnl"]) or Decimal("0"))
                            for item in session.execute(DAILY_PNL_QUERY, {"sim_account_id": account.sim_account_id}).fetchall()
                        )
                        result = compute_eligibility(account, cfg, payout_rows, daily_rows, today)
                        results.append(result)
                        if not args.dry_run:
                            session.execute(UPSERT_QUERY, result_params(result, today))
                    alert = activation_sla_alert(account, cfg, today, args.sla_days)
                    if alert is not None:
                        alerts.append(alert)
                except Exception as exc:
                    errors += 1
                    log.exception("account_compute_failed: account_id=%s error=%s", account.id, exc)
            if not args.dry_run:
                session.commit()
    except Exception as exc:
        log.exception("payout_eligibility_fatal_error: %s", exc)
        return 1

    if args.json:
        print(json.dumps({"snapshot_date": today, "results": [asdict(item) for item in results], "activation_sla_alerts": alerts}, default=json_default))
    else:
        for result in results:
            amount = format_money(result.withdrawable_amount) if result.withdrawable_amount is not None else "unknown"
            print(f"#{result.account_id}: {result.verdict}; withdrawable {amount}; blocker {result.binding_constraint or 'none'}")
        for alert in alerts:
            print(alert)
    telegram_lines = [
        f"{result.verdict.upper()} #{result.account_id}: withdrawable {format_money(result.withdrawable_amount) if result.withdrawable_amount is not None else 'unknown'}" +
        (f" — {result.binding_constraint_detail}" if result.binding_constraint_detail else "")
        for result in results
    ] + alerts
    if telegram_lines and not args.dry_run:
        send_telegram("\n".join(telegram_lines), args.no_telegram)
    log.info("payout_eligibility_complete: accounts=%d sla_alerts=%d errors=%d", len(results), len(alerts), errors)
    return 0 if errors == 0 else 1


def main() -> int:
    return run(parse_args())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    sys.exit(main())
