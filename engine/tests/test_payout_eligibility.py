"""Pure payout-eligibility computation tests (issues #1225 and #1227)."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from src.core.firm_configs import get_firm_config
from src.jobs.payout_eligibility import (
    AccountSnapshot,
    DailyPnl,
    PayoutRecord,
    activation_sla_alert,
    compute_eligibility,
    format_percent,
)

TODAY = dt.date(2026, 6, 25)


def account(**overrides: object) -> AccountSnapshot:
    values: dict[str, object] = {
        "id": 24,
        "firm": "bulenox",
        "account_name": "BX-24",
        "account_size": 50000,
        # Production has an obsolete DB value; payout rules come from the config.
        "drawdown_type": "trailing",
        "status": "pa_active",
        "current_balance": Decimal("67203.98"),
        "total_payouts": Decimal("1500"),
        "pa_activation_date": None,
        "first_payout_date": dt.date(2026, 6, 23),
        "eval_pass_date": None,
        "activation_cost": None,
        "balance_updated_at": dt.datetime(2026, 6, 24, tzinfo=dt.timezone.utc),
        "high_water_mark": Decimal("67213.22"),
        "sim_account_id": 1,
    }
    values.update(overrides)
    return AccountSnapshot(**values)  # type: ignore[arg-type]


def golden_fills() -> tuple[DailyPnl, ...]:
    # Account 24's $37,940 realized-fill total is spread across 22 trading days.
    # Its actual peak remains $11,125 on 2026-05-07, not a synthetic larger day.
    dates = (
        dt.date(2026, 5, 8), dt.date(2026, 5, 11), dt.date(2026, 5, 12),
        dt.date(2026, 5, 13), dt.date(2026, 5, 14), dt.date(2026, 5, 15),
        dt.date(2026, 5, 18), dt.date(2026, 5, 19), dt.date(2026, 5, 20),
        dt.date(2026, 5, 21), dt.date(2026, 5, 22), dt.date(2026, 5, 25),
        dt.date(2026, 5, 26), dt.date(2026, 5, 27), dt.date(2026, 5, 28),
        dt.date(2026, 5, 29), dt.date(2026, 6, 1), dt.date(2026, 6, 2),
        dt.date(2026, 6, 3), dt.date(2026, 6, 4), dt.date(2026, 6, 5),
    )
    # 20 × $1,276 + $1,295 = $26,815; plus the peak makes $37,940.
    return (DailyPnl(dt.date(2026, 5, 7), Decimal("11125")),) + tuple(
        DailyPnl(date, Decimal("1295") if index == len(dates) - 1 else Decimal("1276"))
        for index, date in enumerate(dates)
    )


def golden_result(**account_overrides: object):
    return compute_eligibility(
        account(**account_overrides),
        get_firm_config("bulenox", 50000),
        (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),),
        golden_fills(),
        TODAY,
    )


def test_account_24_golden_consistency_block_details_shortfall() -> None:
    result = golden_result()
    assert result.verdict == "not_eligible"
    assert result.binding_constraint == "consistency"
    assert "40%" in (result.binding_constraint_detail or "")
    assert "$9,108.52" in (result.binding_constraint_detail or "")
    assert result.buffer_above_floor == Decimal("17103.98")
    assert {"activation_date_missing", "drawdown_type_mismatch"} <= set(result.data_quality_flags)


def test_conservative_denominator_uses_smaller_balance_profit() -> None:
    result = golden_result()
    assert result.max_day_profit == Decimal("11125")
    assert result.max_day_date == dt.date(2026, 5, 7)
    assert result.consistency_ratio == pytest.approx(11125 / 18703.98, rel=1e-4)
    assert result.consistency_ratio != pytest.approx(11125 / 37940, rel=1e-4)


def test_definitive_block_beats_stale_balance_degradation() -> None:
    result = golden_result(balance_updated_at=dt.datetime(2026, 5, 1, tzinfo=dt.timezone.utc))
    assert result.verdict == "not_eligible"
    assert result.binding_constraint == "consistency"
    assert "stale_balance" in result.data_quality_flags


def test_unknown_firm_and_missing_fills_fail_closed() -> None:
    unknown = compute_eligibility(account(firm="unknown"), None, (), (), TODAY)
    no_fills = compute_eligibility(
        account(current_balance=Decimal("60000"), total_payouts=Decimal("0")),
        get_firm_config("bulenox", 50000), (), (), TODAY,
    )
    assert unknown.verdict == "cannot_determine"
    assert no_fills.verdict == "cannot_determine"
    assert "unknown_firm_config" in unknown.data_quality_flags
    assert "no_fill_data" in no_fills.data_quality_flags
    assert unknown.verdict != "eligible"
    assert no_fills.verdict != "eligible"


def test_unevaluable_constraints_are_not_reported_satisfied() -> None:
    result = compute_eligibility(
        account(current_balance=Decimal("60000"), total_payouts=Decimal("0")),
        get_firm_config("bulenox", 50000), (), (), TODAY,
    )
    unevaluable = [constraint for constraint in result.constraints if not constraint.evaluable]
    assert unevaluable
    assert all(constraint.satisfied is False for constraint in unevaluable)
    assert result.verdict == "cannot_determine"


# Ordinals 1-3 are capped at Bulenox's $1,500 first-cap and paid at split_first (1.0).
# Ordinal 4 is uncapped and paid at split_after (0.9), but the drawdown floor still
# binds first: with the floor locked at $50,100 and a $100 safety buffer, a $60,000
# balance can only release $9,800 of its $10,000 profit, so 0.9 * 9,800 = $8,820 --
# NOT 0.9 * 10,000. Withdrawing more would push the account under its own floor.
@pytest.mark.parametrize("payout_count, expected", [(0, Decimal("1500.00")), (1, Decimal("1500.00")), (2, Decimal("1500.00")), (3, Decimal("8820.00"))])
def test_payout_ordinal_cap_and_split(payout_count: int, expected: Decimal) -> None:
    payouts = tuple(PayoutRecord(dt.date(2026, 5, index + 1), Decimal("1")) for index in range(payout_count))
    fills = tuple(DailyPnl(dt.date(2026, 5, index + 1), Decimal("1000")) for index in range(10))
    result = compute_eligibility(
        account(current_balance=Decimal("60000"), total_payouts=Decimal("0")),
        get_firm_config("bulenox", 50000), payouts, fills, TODAY,
    )
    assert result.payout_ordinal == payout_count + 1
    assert result.withdrawable_amount == expected


@pytest.mark.parametrize("firm", ["bulenox", "tradeify", "mffu"])
def test_result_thresholds_come_from_firm_config(firm: str) -> None:
    cfg = get_firm_config(firm, 50000)
    fills = tuple(DailyPnl(dt.date(2026, 5, index + 1), Decimal("1000")) for index in range(10))
    result = compute_eligibility(
        account(firm=firm, current_balance=Decimal("60000"), total_payouts=Decimal("0")), cfg, (), fills, TODAY,
    )
    assert result.consistency_threshold == float(cfg.pa_consistency_threshold)
    assert result.qualifying_days_required == cfg.payout_qualifying_days


def test_qualifying_days_use_fill_series_not_strategy_rollup() -> None:
    cfg = get_firm_config("bulenox", 50000)
    fills = tuple(DailyPnl(dt.date(2026, 5, index + 1), Decimal("100")) for index in range(9))
    result = compute_eligibility(account(current_balance=Decimal("60000")), cfg, (), fills, TODAY)
    assert result.qualifying_days == 9
    constraint = next(item for item in result.constraints if item.key == "qualifying_days")
    assert constraint.satisfied is False


def test_qualifying_days_projects_next_eligible_weekday() -> None:
    today = dt.date(2026, 6, 26)  # Friday
    fills = tuple(
        DailyPnl(date, Decimal("500"))
        for date in (
            dt.date(2026, 6, 16), dt.date(2026, 6, 17), dt.date(2026, 6, 18),
            dt.date(2026, 6, 19), dt.date(2026, 6, 22), dt.date(2026, 6, 23),
            dt.date(2026, 6, 24), dt.date(2026, 6, 25),
        )
    )
    result = compute_eligibility(
        account(
            current_balance=Decimal("60000"), total_payouts=Decimal("0"),
            high_water_mark=Decimal("60000"), pa_activation_date=dt.date(2026, 5, 1),
        ),
        get_firm_config("bulenox", 50000), (), fills, today,
    )
    assert result.binding_constraint == "qualifying_days"
    assert result.next_eligible_date == dt.date(2026, 6, 30)  # skips weekend


@pytest.mark.parametrize(
    ("age_days", "expected_tier"),
    [(14, "🚨 CRITICAL / stalled"), (2, "⚠️ NOTICE"), (8, "🔶 WARNING")],
)
def test_activation_sla_tiers(age_days: int, expected_tier: str) -> None:
    today = dt.date(2026, 7, 23)
    snapshot = account(
        status="eval_passed", pa_activation_date=None,
        eval_pass_date=today - dt.timedelta(days=age_days), activation_cost=None,
    )
    message = activation_sla_alert(snapshot, get_firm_config("bulenox", 50000), today, 2)
    assert message is not None
    assert expected_tier in message
    assert f"({age_days} days)" in message
    active = account(status="eval_passed", pa_activation_date=today, eval_pass_date=today - dt.timedelta(days=14))
    assert activation_sla_alert(active, get_firm_config("bulenox", 50000), today, 2) is None


def test_activation_cost_fallback_and_unknown_cost() -> None:
    today = dt.date(2026, 7, 23)
    snapshot = account(status="eval_passed", pa_activation_date=None, eval_pass_date=today - dt.timedelta(days=2), activation_cost=None)
    fallback = activation_sla_alert(snapshot, get_firm_config("bulenox", 50000), today, 2)
    unknown = activation_sla_alert(snapshot, None, today, 2)
    assert "$148.00" in (fallback or "")
    assert "activation cost unknown — check firm dashboard" in (unknown or "")
    # An unknown cost must never carry a fabricated dollar figure.
    assert "$" not in (unknown or "")


def test_zero_activation_fee_reads_as_words_not_zero_dollars() -> None:
    """Goat EOD accounts have activation_fee=0; '$0.00' reads as a broken field."""
    today = dt.date(2026, 7, 23)
    snapshot = account(
        firm="goat", account_name="GFTEEODJONATHAN10653", status="eval_passed",
        pa_activation_date=None, eval_pass_date=today - dt.timedelta(days=14),
        activation_cost=None,
    )
    message = activation_sla_alert(snapshot, get_firm_config("goat", 50000), today, 2) or ""
    assert "no activation fee per firm config" in message
    assert "$0.00" not in message
    assert "pay activation" not in message


def test_percent_formatting_is_operator_readable() -> None:
    """normalize() rendered Decimal('0.40') as '4e+1%' in the operator's Telegram line."""
    assert format_percent(Decimal("0.40")) == "40%"
    assert format_percent(Decimal("0.5947931937480686")) == "59.5%"
    assert format_percent(Decimal("0.50")) == "50%"
    assert format_percent(Decimal("0.30")) == "30%"
