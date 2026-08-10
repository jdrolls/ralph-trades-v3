"""Pure payout-eligibility tests, including real-account regression #1236."""
from __future__ import annotations

import ast
import datetime as dt
import inspect
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.core.firm_configs import get_firm_config
from src.jobs import payout_eligibility
from src.jobs.payout_eligibility import (
    AccountSnapshot,
    DailyPnl,
    EndOfDayBalance,
    PayoutRecord,
    PriorSnapshot,
    activation_sla_alert,
    classify_transition,
    compute_eligibility,
    derive_daily_pnl,
    build_telegram_message,
    chunk_message,
    format_percent,
    send_telegram,
    should_notify,
    telegram_length,
)

TODAY = dt.date(2026, 7, 23)


def account(**overrides: object) -> AccountSnapshot:
    values: dict[str, object] = {
        "id": 24, "firm": "bulenox", "account_name": "BX-24", "account_size": 50000,
        # Production has an obsolete DB value; rules still come from firm config.
        "drawdown_type": "trailing", "status": "pa_active", "current_balance": Decimal("62427.74"),
        "total_payouts": Decimal("1500"), "pa_activation_date": None,
        "first_payout_date": dt.date(2026, 6, 23), "eval_pass_date": None,
        "activation_cost": None, "balance_updated_at": dt.datetime(2026, 7, 23, tzinfo=dt.timezone.utc),
        "high_water_mark": Decimal("62427.74"),
    }
    values.update(overrides)
    return AccountSnapshot(**values)  # type: ignore[arg-type]


def account_24_eod() -> tuple[EndOfDayBalance, ...]:
    """Real funded-account EOD cash series, not sim-master fills.

    It begins when the funded account exists. The 06/23 raw cash decrease is
    the $1,500 payout plus $22.78 of trading gain.
    """
    rows = [
        ("2026-05-22", "49649.10"), ("2026-06-08", "50000.00"),
        ("2026-06-09", "56250.00"), ("2026-06-22", "55000.00"),
        ("2026-06-23", "53522.78"), ("2026-06-24", "54022.78"),
        ("2026-06-25", "54522.78"), ("2026-06-26", "55022.78"),
        ("2026-06-29", "55522.78"), ("2026-06-30", "56022.78"),
        ("2026-07-01", "56522.78"), ("2026-07-02", "57022.78"),
        ("2026-07-03", "57522.78"), ("2026-07-06", "58022.78"),
        ("2026-07-07", "58522.78"), ("2026-07-08", "59022.78"),
        ("2026-07-09", "62427.74"), ("2026-07-23", "62427.74"),
    ]
    return tuple(EndOfDayBalance(dt.date.fromisoformat(date), Decimal(cash)) for date, cash in rows)


def golden_daily_pnl() -> tuple[DailyPnl, ...]:
    return derive_daily_pnl(account_24_eod(), 50000, (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),))


def golden_result(**account_overrides: object):
    return compute_eligibility(account(**account_overrides), get_firm_config("bulenox", 50000),
        (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),), golden_daily_pnl(), TODAY)


def eligible_account_24_result() -> tuple[payout_eligibility.EligibilityResult, dt.date]:
    today = dt.date(2026, 8, 1)
    snapshot = account(current_balance=Decimal("67203.98"), high_water_mark=Decimal("67213.22"),
        balance_updated_at=dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc))
    payouts = (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),)
    daily = tuple(DailyPnl(dt.date(2026, 6, 23) + dt.timedelta(days=index), Decimal("1500")) for index in range(10))
    return compute_eligibility(snapshot, get_firm_config("bulenox", 50000), payouts, daily, today), today


def test_account_24_real_shape_reaches_eligible_and_critical_alert() -> None:
    result, today = eligible_account_24_result()
    assert result.verdict == "eligible"
    assert result.binding_constraint is None
    assert all(constraint.satisfied for constraint in result.constraints)
    transition = classify_transition(PriorSnapshot(today - dt.timedelta(days=1), "not_eligible", "consistency"), result)
    assert transition.newly_eligible is True
    assert payout_eligibility.route_eligibility([result], {24: transition}) == payout_eligibility.AlertRoute(
        payout_eligibility.ELIGIBILITY_ALERT_TYPE, "CRITICAL", "24")
    assert "🟢 PAYOUT ELIGIBLE" in build_telegram_message([result], [], {24: transition})


def test_compute_eligibility_flag_vocabulary_is_closed() -> None:
    tree = ast.parse(inspect.getsource(payout_eligibility.compute_eligibility))
    raised: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "append":
            continue
        if not isinstance(node.func.value, ast.Name) or node.func.value.id != "flags" or len(node.args) != 1:
            continue
        argument = node.args[0]
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            raised.add(argument.value)
        elif isinstance(argument, ast.Name):
            value = payout_eligibility.__dict__.get(argument.id)
            assert isinstance(value, str), f"{argument.id} must resolve to a module-level flag constant"
            raised.add(value)
        else:
            pytest.fail(f"flags.append argument must be a literal or named flag constant: {ast.dump(argument)}")
    assert raised == payout_eligibility.BLOCKING_FLAGS | payout_eligibility.INFORMATIONAL_FLAGS
    assert payout_eligibility.BLOCKING_FLAGS.isdisjoint(payout_eligibility.INFORMATIONAL_FLAGS)


@pytest.mark.parametrize(("db_value", "config_value", "expected"), [
    ("trailing", "eod", False), ("trailing", "intraday", False), ("eod", "eod", False),
    ("eod", "intraday", True), (None, "eod", False), ("eod", None, False),
    ("EOD", "INTRADAY", True), ("nonsense", "eod", False), ("eod", "nonsense", False),
])
def test_drawdown_types_conflict(db_value: str | None, config_value: str | None, expected: bool) -> None:
    assert payout_eligibility.drawdown_types_conflict(db_value, config_value) is expected


def test_account_24_real_shape_has_no_blocking_flags() -> None:
    result, _ = eligible_account_24_result()
    assert set(result.data_quality_flags) & payout_eligibility.BLOCKING_FLAGS == set()


def test_account_24_golden_screenshot_regression() -> None:
    result = golden_result()
    assert result.verdict == "not_eligible"
    assert result.binding_constraint == "consistency"
    assert result.max_day_date == dt.date(2026, 6, 9)
    assert result.max_day_profit == pytest.approx(Decimal("6250.00"), rel=0.01)
    assert result.total_profit == Decimal("12427.74")
    assert result.consistency_ratio == pytest.approx(6250 / 12427.74, rel=1e-4)
    assert "$3,197.26" in (result.binding_constraint_detail or "")
    assert result.buffer_above_floor == Decimal("12327.74")
    qualifying = next(item for item in result.constraints if item.key == "qualifying_days")
    assert result.qualifying_days == 12
    assert qualifying.satisfied is True
    assert {"activation_date_missing", "qualifying_days_proxy"} <= set(result.data_quality_flags)
    assert "drawdown_type_mismatch" not in result.data_quality_flags
    assert set(result.data_quality_flags) & payout_eligibility.BLOCKING_FLAGS == set()


def test_seeded_first_day_and_payout_add_back() -> None:
    daily = golden_daily_pnl()
    assert daily[0] == DailyPnl(dt.date(2026, 5, 22), Decimal("-350.90"))
    payout_day = next(row for row in daily if row.date == dt.date(2026, 6, 23))
    # Raw cash delta is -$1,477.22; adding back the $1,500 payout exposes gain.
    assert payout_day.pnl == Decimal("22.78")
    assert payout_day.pnl > 0


def test_pre_existence_days_are_absent_from_real_account_series() -> None:
    daily = golden_daily_pnl()
    # The old sim-master peak ($11,125 on 05/07) cannot enter this source.
    assert all(row.date >= dt.date(2026, 5, 22) for row in daily)
    assert all(row.date != dt.date(2026, 5, 7) for row in daily)
    assert max(daily, key=lambda row: row.pnl) == DailyPnl(dt.date(2026, 6, 9), Decimal("6250.00"))


def test_denominator_excludes_prior_payouts() -> None:
    result = golden_result()
    firm_wrong_ratio = 6250 / (62427.74 + 1500 - 50000)
    assert result.consistency_ratio == pytest.approx(6250 / (62427.74 - 50000), rel=1e-4)
    assert result.consistency_ratio != pytest.approx(firm_wrong_ratio, rel=1e-4)


# balance - account_size is the firm's denominator (#1236, pinned to the 07-23 report).
# derive_daily_pnl() adds prior payouts back, so the fill series sits on a different,
# payout-inclusive basis. It is not a second opinion about the firm's number and must not
# move it in EITHER direction, whatever it sums to.
@pytest.mark.parametrize(
    "balance, fills_total, expected_total_profit",
    [
        # Fill series LOWER than the firm's number: tightening it here would overstate the
        # consistency ratio and could withhold a withdrawal the firm would allow.
        (Decimal("62427.74"), Decimal("11000.00"), Decimal("12427.74")),
        # Fill series higher (the ordinary shape — a payout has been added back).
        (Decimal("62427.74"), Decimal("13927.74"), Decimal("12427.74")),
        # Fill series non-positive.
        (Decimal("62427.74"), Decimal("-500.00"), Decimal("12427.74")),
        # Firm profit exhausted, fill series positive ONLY because a $1,500 payout was
        # added back. The firm recognises no profit, so neither do we.
        (Decimal("50000.00"), Decimal("1500.00"), None),
        # Both non-positive.
        (Decimal("49000.00"), Decimal("-1000.00"), None),
    ],
)
def test_fill_series_never_moves_the_firm_denominator(
    balance: Decimal, fills_total: Decimal, expected_total_profit: Decimal | None
) -> None:
    daily = (DailyPnl(dt.date(2026, 7, 1), fills_total),)
    result = compute_eligibility(
        account(current_balance=balance, high_water_mark=balance), get_firm_config("bulenox", 50000),
        (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),), daily, TODAY)
    assert result.total_profit == expected_total_profit
    assert ("no_positive_profit_denominator" in result.data_quality_flags) is (expected_total_profit is None)


def test_fill_series_total_cannot_move_the_ratio_or_the_verdict() -> None:
    """Same account, same peak day, two very different fill-series totals.

    The firm prices consistency off balance - account_size, so the reported ratio and the
    verdict must be identical in both runs. A lower fill total tightening the denominator
    would report 54.55% instead of the firm's 48.28% and could withhold a withdrawal.
    """
    cfg = get_firm_config("bulenox", 50000)
    payouts = (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),)
    peak = DailyPnl(dt.date(2026, 7, 20), Decimal("6000"))

    def run(fills_total: Decimal):
        filler = (fills_total - peak.pnl) / 10
        daily = tuple(DailyPnl(dt.date(2026, 7, 1) + dt.timedelta(days=index), filler) for index in range(10))
        return compute_eligibility(account(current_balance=Decimal("62427.74"),
            high_water_mark=Decimal("62427.74")), cfg, payouts, daily + (peak,), TODAY)

    low, high = run(Decimal("11000.00")), run(Decimal("13927.74"))
    assert low.total_profit == high.total_profit == Decimal("12427.74")
    assert low.consistency_ratio == high.consistency_ratio == pytest.approx(6000 / 12427.74, rel=1e-9)
    assert low.consistency_ratio != pytest.approx(6000 / 11000, rel=1e-4)
    assert low.verdict == high.verdict
    assert low.binding_constraint == high.binding_constraint


def test_withdrawn_account_back_at_starting_size_publishes_no_ratio() -> None:
    """A funded account that withdrew $1,500 and gave the profit back has zero firm profit.

    The fill series still sums positive (the payout is added back), and letting it supply
    the denominator would publish a confident consistency ratio against profit the firm
    does not recognise — the fail-open direction #1236 warned about.
    """
    daily = tuple(DailyPnl(dt.date(2026, 7, day), Decimal("100")) for day in range(1, 16))
    result = compute_eligibility(
        account(current_balance=Decimal("50000.00"), high_water_mark=Decimal("50000.00")),
        get_firm_config("bulenox", 50000), (PayoutRecord(dt.date(2026, 6, 23), Decimal("1500")),),
        daily, TODAY)
    assert result.total_profit is None
    assert result.consistency_ratio is None
    assert result.verdict != "eligible"
    assert "no_positive_profit_denominator" in result.data_quality_flags
    assert set(result.data_quality_flags) & payout_eligibility.BLOCKING_FLAGS != set()


def test_withdrawn_profit_cannot_fire_a_green_alert_on_an_underwater_account() -> None:
    """The un-locked trailing regime -- where account 41 sits today (HWM $50,023.56).

    Peaked at $51,000, withdrew the full $1,000 of profit, then gave $500 back. Cash is
    now BELOW the starting balance and withdrawable is $0.00, but the fill series still
    sums to +$500 because the payout is added back. Sourcing the consistency denominator
    from that number satisfied every constraint and fired the 24/7 CRITICAL "request the
    withdrawal" alert against an account with nothing to withdraw.
    """
    payouts = (PayoutRecord(dt.date(2026, 6, 1), Decimal("1000")),)
    daily = tuple(DailyPnl(dt.date(2026, 6, 5) + dt.timedelta(days=index), Decimal("200")) for index in range(10))
    daily += (DailyPnl(dt.date(2026, 6, 20), Decimal("-1500")),)
    today = dt.date(2026, 6, 30)
    snapshot = account(id=41, account_name="BX-41", status="payout_received", current_balance=Decimal("49500"),
        total_payouts=Decimal("1000"), pa_activation_date=dt.date(2026, 5, 1),
        first_payout_date=dt.date(2026, 6, 1), high_water_mark=Decimal("51000"),
        balance_updated_at=dt.datetime(2026, 6, 30, tzinfo=dt.timezone.utc))
    result = compute_eligibility(snapshot, get_firm_config("bulenox", 50000), payouts, daily, today)

    assert result.withdrawable_amount == Decimal("0.00")
    assert result.verdict == "cannot_determine"
    assert result.total_profit is None
    assert "no_positive_profit_denominator" in result.data_quality_flags

    transition = classify_transition(PriorSnapshot(today - dt.timedelta(days=1), "not_eligible", "consistency"), result)
    assert transition.newly_eligible is False
    assert payout_eligibility.route_eligibility([result], {41: transition}) == payout_eligibility.AlertRoute(
        payout_eligibility.ELIGIBILITY_UNDETERMINED_ALERT_TYPE, "WARNING", "41")
    assert "🟢 PAYOUT ELIGIBLE" not in build_telegram_message([result], [], {41: transition})


def test_balance_fallback_is_flagged_but_proxy_is_not_a_hard_block() -> None:
    cfg = get_firm_config("bulenox", 50000)
    daily = tuple(DailyPnl(dt.date(2026, 6, day), Decimal("100")) for day in range(1, 11))
    result = compute_eligibility(account(current_balance=Decimal("60000"), total_payouts=Decimal("0"),
        drawdown_type="eod", pa_activation_date=dt.date(2026, 5, 1), high_water_mark=Decimal("60000"),
        first_payout_date=None), cfg, (), daily, dt.date(2026, 6, 10))
    assert "qualifying_days_proxy" in result.data_quality_flags
    assert result.verdict == "eligible"
    fallback = compute_eligibility(account(current_balance=Decimal("60000"), total_payouts=Decimal("0")), cfg, (), daily, TODAY,
        balance_from_db_fallback=True)
    assert "balance_from_db_fallback" in fallback.data_quality_flags


def test_unknown_firm_and_missing_fills_fail_closed() -> None:
    unknown = compute_eligibility(account(firm="unknown"), None, (), (), TODAY)
    no_fills = compute_eligibility(account(current_balance=Decimal("60000"), total_payouts=Decimal("0")),
        get_firm_config("bulenox", 50000), (), (), TODAY)
    assert unknown.verdict == no_fills.verdict == "cannot_determine"
    assert "unknown_firm_config" in unknown.data_quality_flags
    assert "no_fill_data" in no_fills.data_quality_flags


@pytest.mark.parametrize("payout_count, expected", [(0, Decimal("1500.00")), (1, Decimal("1500.00")), (2, Decimal("1500.00")), (3, Decimal("8820.00"))])
def test_payout_ordinal_cap_and_split(payout_count: int, expected: Decimal) -> None:
    payouts = tuple(PayoutRecord(dt.date(2026, 5, index + 1), Decimal("1")) for index in range(payout_count))
    daily = tuple(DailyPnl(dt.date(2026, 5, index + 1), Decimal("1000")) for index in range(10))
    result = compute_eligibility(account(current_balance=Decimal("60000"), total_payouts=Decimal("0"),
        high_water_mark=Decimal("60000")), get_firm_config("bulenox", 50000), payouts, daily, TODAY)
    assert result.payout_ordinal == payout_count + 1
    assert result.withdrawable_amount == expected


@pytest.mark.parametrize("firm", ["bulenox", "tradeify", "mffu"])
def test_result_thresholds_come_from_firm_config(firm: str) -> None:
    cfg = get_firm_config(firm, 50000)
    daily = tuple(DailyPnl(dt.date(2026, 5, index + 1), Decimal("1000")) for index in range(10))
    result = compute_eligibility(account(firm=firm, current_balance=Decimal("60000"), total_payouts=Decimal("0")), cfg, (), daily, TODAY)
    assert result.consistency_threshold == float(cfg.pa_consistency_threshold)
    assert result.qualifying_days_required == cfg.payout_qualifying_days


def test_qualifying_days_projects_next_eligible_weekday() -> None:
    today = dt.date(2026, 6, 26)
    daily = tuple(DailyPnl(date, Decimal("500")) for date in (
        dt.date(2026, 6, 16), dt.date(2026, 6, 17), dt.date(2026, 6, 18), dt.date(2026, 6, 19),
        dt.date(2026, 6, 22), dt.date(2026, 6, 23), dt.date(2026, 6, 24), dt.date(2026, 6, 25)))
    result = compute_eligibility(account(current_balance=Decimal("60000"), total_payouts=Decimal("0"),
        high_water_mark=Decimal("60000"), pa_activation_date=dt.date(2026, 5, 1)),
        get_firm_config("bulenox", 50000), (), daily, today)
    assert result.binding_constraint == "qualifying_days"
    assert result.next_eligible_date == dt.date(2026, 6, 30)


@pytest.mark.parametrize(("age_days", "tier"), [(14, "🚨 CRITICAL / stalled"), (2, "⚠️ NOTICE"), (8, "🔶 WARNING")])
def test_activation_sla_tiers(age_days: int, tier: str) -> None:
    today = dt.date(2026, 7, 23)
    snapshot = account(status="eval_passed", pa_activation_date=None, eval_pass_date=today - dt.timedelta(days=age_days), activation_cost=None)
    assert tier in (activation_sla_alert(snapshot, get_firm_config("bulenox", 50000), today, 2) or "")
    active = account(status="eval_passed", pa_activation_date=today, eval_pass_date=today - dt.timedelta(days=14))
    assert activation_sla_alert(active, get_firm_config("bulenox", 50000), today, 2) is None


def test_activation_cost_fallback_and_unknown_cost() -> None:
    today = dt.date(2026, 7, 23)
    snapshot = account(status="eval_passed", pa_activation_date=None, eval_pass_date=today - dt.timedelta(days=2), activation_cost=None)
    assert "$148.00" in (activation_sla_alert(snapshot, get_firm_config("bulenox", 50000), today, 2) or "")
    assert "activation cost unknown — check firm dashboard" in (activation_sla_alert(snapshot, None, today, 2) or "")


def test_percent_formatting_is_operator_readable() -> None:
    assert format_percent(Decimal("0.40")) == "40%"
    assert format_percent(Decimal("0.5947931937480686")) == "59.5%"


def test_qualifying_days_detail_defers_to_the_firms_own_count() -> None:
    """Our EOD boundary is not the firm's.

    On 2026-07-23 Bulenox reported 19 Payout Trading Days for account 24 while
    this count gave 6. Blocking on our own number is the conservative direction,
    but the message must send the operator to the firm's figure rather than
    present ours as authoritative.
    """
    result = golden_result()
    constraint = next(item for item in result.constraints if item.key == "qualifying_days")
    assert "our end-of-day boundary differs from the firm's" in constraint.detail
    assert "Payout Trading Days" in constraint.detail
    # The proxy flag must never be the thing that degrades a verdict on its own.
    assert "qualifying_days_proxy" in result.data_quality_flags
    # Consistency still outranks it, so the operator sees the real blocker first.
    assert result.binding_constraint == "consistency"


def notification_result(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {"verdict": "eligible", "account_id": 24, "withdrawable_amount": Decimal("1500"), "binding_constraint_detail": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def transition_result(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {"verdict": "eligible", "account_id": 24, "withdrawable_amount": Decimal("1500"), "binding_constraint": None, "binding_constraint_detail": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_alerts_are_sent_when_no_funded_accounts_exist() -> None:
    assert should_notify([], ["🚨 alert"])
    assert build_telegram_message([], ["🚨 alert"]) == "🚨 alert"


def test_message_matches_the_legacy_single_account_format() -> None:
    result = notification_result(binding_constraint_detail="needs $10.00 additional profit")
    assert build_telegram_message([result], ["⚠️ alert"]) == "ELIGIBLE #24: withdrawable $1,500.00 — needs $10.00 additional profit\n⚠️ alert"


def test_transition_not_eligible_to_eligible_is_newly_eligible_and_changed() -> None:
    transition = classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "not_eligible", "consistency"), transition_result())
    assert transition.newly_eligible and transition.changed


def test_transition_eligible_to_eligible_is_not_newly_eligible_or_changed() -> None:
    transition = classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "eligible", None), transition_result())
    assert not transition.newly_eligible and not transition.changed


def test_transition_no_prior_eligible_is_newly_eligible_not_changed() -> None:
    transition = classify_transition(None, transition_result())
    assert transition.newly_eligible and not transition.changed


def test_transition_no_prior_not_eligible_is_not_newly_eligible_or_changed() -> None:
    transition = classify_transition(None, transition_result(verdict="not_eligible", binding_constraint="consistency"))
    assert not transition.newly_eligible and not transition.changed


def test_transition_same_verdict_with_changed_blocker_is_changed() -> None:
    transition = classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "not_eligible", "consistency"), transition_result(verdict="not_eligible", binding_constraint="drawdown_buffer"))
    assert transition.changed and not transition.newly_eligible


def test_empty_or_missing_transitions_preserve_legacy_message() -> None:
    results = [notification_result(), notification_result(account_id=25, verdict="not_eligible", withdrawable_amount=None, binding_constraint_detail="blocked")]
    alerts = ["⚠️ alert"]
    legacy = build_telegram_message(results, alerts)
    assert legacy == build_telegram_message(results, alerts, {}) == build_telegram_message(results, alerts, None)
    assert legacy == "ELIGIBLE #24: withdrawable $1,500.00\nNOT_ELIGIBLE #25: withdrawable unknown — blocked\n⚠️ alert"


def test_newly_eligible_transition_prepends_headline_and_preserves_body() -> None:
    result = transition_result()
    message = build_telegram_message([result], [], {24: classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "not_eligible", "consistency"), result)}, {24: "bulenox BX-M103090050562"})
    assert message.startswith("🟢 PAYOUT ELIGIBLE")
    assert "bulenox BX-M103090050562 (#24): withdrawable $1,500.00" in message
    assert message.count("Action: open the firm dashboard and request this payout now.") == 1
    assert "ELIGIBLE #24: withdrawable $1,500.00" in message


def test_newly_eligible_body_line_has_no_redundant_change_marker() -> None:
    result = transition_result()
    transition = classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "not_eligible", "consistency"), result)
    message = build_telegram_message([result], [], {result.account_id: transition})
    headline = "\n".join((
        "🟢 PAYOUT ELIGIBLE — request the withdrawal",
        "#24: withdrawable $1,500.00",
        "Action: open the firm dashboard and request this payout now.",
    ))
    assert message.startswith(headline + "\n\n")
    assert "[changed since" not in message
    assert message.removeprefix(headline + "\n\n") == build_telegram_message([result], [])


def test_newly_eligible_headline_without_label_uses_account_id() -> None:
    result = transition_result()
    message = build_telegram_message([result], [], {24: classify_transition(None, result)}, {})
    assert "#24: withdrawable $1,500.00" in message
    assert "\n#24: withdrawable $1,500.00" in message


def test_two_newly_eligible_headline_lines_are_sorted_with_one_action() -> None:
    first, second = transition_result(account_id=25), transition_result(account_id=24)
    message = build_telegram_message([first, second], [], {25: classify_transition(None, first), 24: classify_transition(None, second)}, {24: "firm B", 25: "firm A"})
    assert message.index("firm B (#24): withdrawable $1,500.00") < message.index("firm A (#25): withdrawable $1,500.00")
    assert message.count("Action: open the firm dashboard and request this payout now.") == 1


def test_changed_not_eligible_transition_adds_marker() -> None:
    result = transition_result(verdict="not_eligible", binding_constraint="drawdown_buffer")
    message = build_telegram_message([result], [], {24: classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "not_eligible", None), result)})
    assert "[changed since 2026-07-22: verdict not_eligible -> not_eligible; blocker none -> drawdown_buffer]" in message


def test_unchanged_transition_has_no_marker_and_preserves_line() -> None:
    result = transition_result(verdict="not_eligible", binding_constraint="consistency")
    transition = classify_transition(PriorSnapshot(dt.date(2026, 7, 22), "not_eligible", "consistency"), result)
    assert build_telegram_message([result], [], {24: transition}) == build_telegram_message([result], [])


def test_chunking_keeps_every_chunk_under_the_limit_and_preserves_lines() -> None:
    lines = [f"{index}:" + "x" * 900 for index in range(20)]
    chunks = chunk_message("\n".join(lines))
    assert all(telegram_length(chunk) <= 4096 for chunk in chunks)
    assert all(chunk for chunk in chunks)
    assert [line for chunk in chunks for line in chunk.splitlines()] == lines


def test_a_single_oversized_line_is_split_not_dropped() -> None:
    line = "x" * 10_000
    chunks = chunk_message(line)
    assert "".join(chunks) == line
    assert all(telegram_length(chunk) <= 4096 for chunk in chunks)


def test_telegram_length_counts_utf16_code_units() -> None:
    emoji = "🚨" * 2_049
    assert len(emoji) == 2_049
    assert telegram_length(emoji) == 4_098
    assert len(chunk_message(emoji)) > 1


def test_send_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setitem(payout_eligibility.sys.modules, "notify", SimpleNamespace(notify=lambda *args, **kwargs: False))
    assert send_telegram("message", False) is False


def test_missing_credentials_is_a_failure_but_explicit_optout_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_CHAT_ID", "")
    assert send_telegram("message", False) is False
    assert send_telegram("message", True) is True


def test_all_chunks_are_posted_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_CHAT_ID", "chat")
    message = "\n".join(("a" * 4096, "b" * 4096, "c" * 4096))
    posted: list[str] = []
    monkeypatch.setitem(payout_eligibility.sys.modules, "notify",
        SimpleNamespace(notify=lambda *args, **kwargs: posted.append(args[3]) or True))
    assert send_telegram(message, False) is True
    assert posted == ["a" * 4096, "b" * 4096, "c" * 4096]
    assert all(telegram_length(chunk) <= 4096 for chunk in posted)
    # A refused chunk stops the send rather than pressing on with a partial message.
    posted.clear()
    def failing(*args: object, **kwargs: object) -> bool:
        posted.append(args[3])  # type: ignore[arg-type]
        return len(posted) == 1
    monkeypatch.setitem(payout_eligibility.sys.modules, "notify", SimpleNamespace(notify=failing))
    assert send_telegram(message, False) is False
    assert posted == ["a" * 4096, "b" * 4096]


def test_route_eligibility_empty_results_is_none() -> None:
    assert payout_eligibility.route_eligibility([], None) is None


def test_route_eligibility_not_eligible_is_status_info() -> None:
    route = payout_eligibility.route_eligibility([notification_result(verdict="not_eligible")], None)
    assert route == payout_eligibility.AlertRoute(payout_eligibility.ELIGIBILITY_STATUS_ALERT_TYPE, "INFO", "24")
    assert route.alert_type != payout_eligibility.ELIGIBILITY_ALERT_TYPE


def test_route_eligibility_eligible_is_critical() -> None:
    assert payout_eligibility.route_eligibility([notification_result()], None) == payout_eligibility.AlertRoute(
        payout_eligibility.ELIGIBILITY_ALERT_TYPE, "CRITICAL", "24")


def test_cannot_determine_routes_warning_with_scoped_subject_and_headline() -> None:
    ordinary = notification_result(account_id=24, verdict="not_eligible")
    undetermined = notification_result(account_id=25, verdict="cannot_determine", data_quality_flags=(
        payout_eligibility.NO_FILL_DATA_FLAG, payout_eligibility.ACTIVATION_DATE_MISSING_FLAG))
    another_undetermined = notification_result(account_id=26, verdict="cannot_determine", data_quality_flags=(payout_eligibility.STALE_BALANCE_FLAG,))
    route = payout_eligibility.route_eligibility([ordinary, another_undetermined, undetermined], None)
    assert route == payout_eligibility.AlertRoute(payout_eligibility.ELIGIBILITY_UNDETERMINED_ALERT_TYPE, "WARNING", "25,26")
    message = build_telegram_message([ordinary, undetermined], [], None, {25: "bulenox BX-25"})
    assert "🟡 CANNOT DETERMINE — payout eligibility is unknown" in message
    assert "bulenox BX-25 (#25): blocked by no_fill_data" in message
    assert "Action: resolve the data gap above; eligibility cannot be answered until it clears." in message
    eligible = transition_result(account_id=27)
    assert payout_eligibility.route_eligibility([undetermined, eligible], None) == payout_eligibility.AlertRoute(
        payout_eligibility.ELIGIBILITY_ALERT_TYPE, "CRITICAL", "27")
    mixed_message = build_telegram_message([undetermined, eligible], [], {27: classify_transition(None, eligible)})
    assert "🟢 PAYOUT ELIGIBLE" in mixed_message
    assert "🟡 CANNOT DETERMINE" not in mixed_message


def test_not_eligible_steady_state_message_is_byte_identical() -> None:
    results = [notification_result(account_id=25, verdict="not_eligible", withdrawable_amount=None,
        binding_constraint_detail="blocked by consistency"), notification_result(account_id=24, verdict="not_eligible",
        withdrawable_amount=Decimal("10"), binding_constraint_detail=None)]
    assert build_telegram_message(results, ["⚠️ alert"]) == (
        "NOT_ELIGIBLE #25: withdrawable unknown — blocked by consistency\n"
        "NOT_ELIGIBLE #24: withdrawable $10.00\n⚠️ alert")


def test_route_eligibility_prefers_newly_eligible_account() -> None:
    result = transition_result()
    transition = classify_transition(PriorSnapshot(TODAY - dt.timedelta(days=1), "not_eligible", "consistency"), result)
    route = payout_eligibility.route_eligibility([notification_result()], {24: transition})
    assert route is not None and route.subject_id == "24"


def test_route_eligibility_only_newly_eligible_accounts_are_subjects() -> None:
    first, second = transition_result(account_id=24), transition_result(account_id=25)
    transitions = {
        24: classify_transition(PriorSnapshot(TODAY - dt.timedelta(days=1), "eligible", None), first),
        25: classify_transition(PriorSnapshot(TODAY - dt.timedelta(days=1), "not_eligible", "consistency"), second),
    }
    route = payout_eligibility.route_eligibility([notification_result(account_id=24), notification_result(account_id=25)], transitions)
    assert route is not None and route.subject_id == "25"


def test_route_eligibility_missing_history_escalates() -> None:
    other = transition_result(account_id=25)
    route = payout_eligibility.route_eligibility([notification_result()], {
        25: classify_transition(PriorSnapshot(TODAY - dt.timedelta(days=1), "not_eligible", "consistency"), other),
    })
    assert route == payout_eligibility.AlertRoute(payout_eligibility.ELIGIBILITY_ALERT_TYPE, "CRITICAL", "24")


def test_route_activation_uses_alert_tier_and_account_subjects() -> None:
    assert payout_eligibility.route_activation([]) is None
    assert payout_eligibility.route_activation(["🚨 CRITICAL / stalled"], [25, 24, 25]) == payout_eligibility.AlertRoute(
        payout_eligibility.ACTIVATION_ALERT_TYPE, "CRITICAL", "24,25")
    assert payout_eligibility.route_activation(["🔶 WARNING"], [24]) == payout_eligibility.AlertRoute(
        payout_eligibility.ACTIVATION_ALERT_TYPE, "WARNING", "24")


def test_build_notifications_separates_eligibility_and_activation() -> None:
    result = notification_result(binding_constraint_detail="verdict detail")
    notifications = payout_eligibility.build_notifications([result], ["PA activation overdue"])
    assert len(notifications) == 2
    assert notifications[0][0].alert_type == payout_eligibility.ELIGIBILITY_ALERT_TYPE
    assert "PA activation overdue" not in notifications[0][1]
    assert "ELIGIBLE #24" not in notifications[1][1]
    assert "verdict detail" not in notifications[1][1]


def test_build_notifications_without_alerts_preserves_eligibility_body() -> None:
    results = [notification_result()]
    notifications = payout_eligibility.build_notifications(results, [])
    assert len(notifications) == 1
    assert notifications[0][1] == build_telegram_message(results, [])


def test_send_telegram_passes_route_to_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setattr(payout_eligibility, "TELEGRAM_CHAT_ID", "chat")
    calls: list[tuple[object, ...]] = []
    monkeypatch.setitem(payout_eligibility.sys.modules, "notify", SimpleNamespace(notify=lambda *args, **kwargs: calls.append(args) or True))
    route = payout_eligibility.AlertRoute("custom", "WARNING", "24")
    assert send_telegram("message", False, route)
    assert calls[-1][:3] == ("custom", "24", "WARNING")
    assert send_telegram("message", False)
    assert calls[-1][:3] == (payout_eligibility.ELIGIBILITY_STATUS_ALERT_TYPE, "-", "INFO")


class FakeQueryResult:
    def __init__(self, rows: list[dict[str, object]] | None = None) -> None:
        self.rows = [SimpleNamespace(_mapping=row) for row in rows or []]

    def fetchall(self) -> list[SimpleNamespace]:
        return self.rows

    def fetchone(self) -> None:
        return None


class FakePayoutSession:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    def __enter__(self) -> "FakePayoutSession":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        return None

    def execute(self, statement: object, params: object) -> FakeQueryResult:
        if statement is payout_eligibility.ACCOUNTS_QUERY:
            return FakeQueryResult(self.rows)
        return FakeQueryResult()

    def commit(self) -> None:
        return None


def monitored_account_row(status: str) -> dict[str, object]:
    return {
        "id": 24, "firm": "bulenox", "account_name": "BX-24", "account_size": 50000,
        "drawdown_type": "trailing", "status": status, "current_balance": Decimal("50000"),
        "total_payouts": Decimal("0"), "pa_activation_date": None, "first_payout_date": None,
        "eval_pass_date": None, "activation_cost": None, "balance_updated_at": None,
        "high_water_mark": Decimal("50000"),
    }


def run_args(account_id: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(account_id=account_id, dry_run=True, json=False, no_telegram=True, sla_days=2)


def test_run_empty_unfiltered_monitored_set_is_an_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakePayoutSession([]))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args()) == 1
    assert "the payout producer has no subject" in caplog.text
    assert "rows=0" in caplog.text


def test_run_eval_passed_only_unfiltered_set_is_an_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakePayoutSession([monitored_account_row("eval_passed")]))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args()) == 1
    assert "the payout producer has no subject" in caplog.text
    assert "rows=1" in caplog.text


def test_run_active_account_does_not_fire_empty_monitored_set_guard(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakePayoutSession([monitored_account_row("pa_active")]))
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args()) == 0
    assert "the payout producer has no subject" not in caplog.text


def test_run_account_id_eval_passed_does_not_fire_empty_monitored_set_guard(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakePayoutSession([monitored_account_row("eval_passed")]))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args(account_id=24)) == 0
    assert "the payout producer has no subject" not in caplog.text


def payout_progress_account(**overrides: object) -> AccountSnapshot:
    return account(
        current_balance=Decimal("60000"), total_payouts=Decimal("0"),
        drawdown_type="eod", pa_activation_date=dt.date(2026, 7, 1),
        first_payout_date=None, high_water_mark=Decimal("60000"), **overrides,
    )


def test_zero_qualifying_rate_yields_no_projected_date() -> None:
    today = dt.date(2026, 7, 30)
    daily = tuple(DailyPnl(today - dt.timedelta(days=offset), Decimal("0")) for offset in range(3))
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    assert result.qualifying_days == 0
    assert result.binding_constraint == "qualifying_days"
    assert result.next_eligible_date is None


def test_projection_no_longer_recedes_one_day_per_run() -> None:
    """Account 41 persisted 2026-08-11, 08-12, 08-13, and 08-14 on 07-28 through 07-31."""
    today_values = tuple(dt.date(2026, 7, day) for day in range(28, 32))
    results = []
    for today in today_values:
        daily = tuple(DailyPnl(today - dt.timedelta(days=offset), Decimal("0")) for offset in range(3))
        results.append(compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today))
    assert all(result.next_eligible_date is None for result in results)
    assert [result.next_eligible_date for result in results] != [
        dt.date(2026, 8, 11), dt.date(2026, 8, 12), dt.date(2026, 8, 13), dt.date(2026, 8, 14),
    ]


def test_partial_qualifying_rate_stretches_the_projection() -> None:
    today = dt.date(2026, 7, 31)
    daily = tuple(
        DailyPnl(today - dt.timedelta(days=7 - offset), Decimal("100") if offset % 2 == 0 else Decimal("0"))
        for offset in range(8)
    )
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    shortfall = 10 - (result.qualifying_days or 0)
    assert result.next_eligible_date is not None
    assert result.next_eligible_date > payout_eligibility._project_weekdays(today, shortfall)


def test_projection_beyond_horizon_is_none() -> None:
    today = dt.date(2026, 7, 31)
    daily = tuple(
        DailyPnl(today - dt.timedelta(days=29 - offset), Decimal("100") if offset == 0 else Decimal("99"))
        for offset in range(30)
    )
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    assert result.binding_constraint == "qualifying_days"
    assert result.next_eligible_date is None


def test_stall_fires_when_production_stops() -> None:
    today = dt.date(2026, 7, 31)
    daily = (DailyPnl(dt.date(2026, 7, 17), Decimal("100")),) + tuple(
        DailyPnl(dt.date(2026, 7, day), Decimal("0"))
        for day in (20, 21, 22, 23, 24, 27, 28, 29, 30, 31)
    )
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    stalled, days_since_qualifying_day, observed_recent_days = payout_eligibility.progress_stall(
        payout_progress_account(), get_firm_config("bulenox", 50000), result, daily, today,
    )
    assert stalled is True
    assert days_since_qualifying_day == 14
    assert observed_recent_days == payout_eligibility.STALL_LOOKBACK_TRADING_DAYS


def test_stall_does_not_fire_on_a_producing_account() -> None:
    today = dt.date(2026, 7, 31)
    daily = tuple(DailyPnl(today - dt.timedelta(days=offset), Decimal("100") if offset == 0 else Decimal("0")) for offset in range(3))
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    stalled, _, _ = payout_eligibility.progress_stall(payout_progress_account(), get_firm_config("bulenox", 50000), result, daily, today)
    assert stalled is False


def test_stall_does_not_fire_below_min_observed_days() -> None:
    today = dt.date(2026, 7, 31)
    daily = tuple(DailyPnl(today - dt.timedelta(days=offset), Decimal("0")) for offset in range(2))
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    stalled, _, observed_recent_days = payout_eligibility.progress_stall(payout_progress_account(), get_firm_config("bulenox", 50000), result, daily, today)
    assert stalled is False
    assert observed_recent_days == 2


def test_stall_never_fires_on_an_eligible_account() -> None:
    daily = (DailyPnl(dt.date(2026, 7, 31), Decimal("0")),) * 3
    stalled, _, _ = payout_eligibility.progress_stall(
        payout_progress_account(), get_firm_config("bulenox", 50000), SimpleNamespace(verdict="eligible"), daily, dt.date(2026, 7, 31),
    )
    assert stalled is False


def test_never_qualified_account_reports_no_qualifying_day_on_record() -> None:
    today = dt.date(2026, 7, 31)
    daily = tuple(DailyPnl(today - dt.timedelta(days=offset), Decimal("0")) for offset in range(3))
    result = compute_eligibility(payout_progress_account(), get_firm_config("bulenox", 50000), (), daily, today)
    stalled, days_since_qualifying_day, observed_recent_days = payout_eligibility.progress_stall(
        payout_progress_account(), get_firm_config("bulenox", 50000), result, daily, today,
    )
    message = payout_eligibility.progress_stall_alert(
        payout_progress_account(), days_since_qualifying_day, observed_recent_days, get_firm_config("bulenox", 50000),
    )
    assert stalled is True
    assert days_since_qualifying_day is None
    assert "no qualifying day on record" in message
    assert "None days" not in message


def test_route_stall_is_warning_with_account_subjects() -> None:
    assert payout_eligibility.route_stall([]) is None
    assert payout_eligibility.route_stall(["stalled"], [25, 24, 25]) == payout_eligibility.AlertRoute(
        payout_eligibility.STALL_ALERT_TYPE, "WARNING", "24,25",
    )


def test_build_notifications_appends_stall_as_a_third_notification() -> None:
    result = notification_result()
    notifications = payout_eligibility.build_notifications(
        [result], ["activation"], stall_alerts=["stalled"], stall_account_ids=[24],
    )
    assert [route.alert_type for route, _ in notifications] == [
        payout_eligibility.ELIGIBILITY_ALERT_TYPE,
        payout_eligibility.ACTIVATION_ALERT_TYPE,
        payout_eligibility.STALL_ALERT_TYPE,
    ]
    assert len(payout_eligibility.build_notifications([result], ["activation"])) == 2


def dropped_account(account_id: int = 24, status: str | None = "pa_pending", label: str | None = "bulenox BX-24") -> payout_eligibility.DroppedAccount:
    return payout_eligibility.DroppedAccount(account_id, dt.date(2026, 8, 3), status, label)


def test_payout_received_is_a_monitored_query_status() -> None:
    assert "payout_received" in payout_eligibility.MONITORED_STATUSES
    assert payout_eligibility.QUERY_STATUSES == payout_eligibility.MONITORED_STATUSES + ("eval_passed",)
    assert "ANY(:statuses)" in payout_eligibility.ACCOUNTS_QUERY.text


def test_monitored_statuses_are_all_allowed_by_the_live_status_constraint() -> None:
    """Every monitored/terminal literal must exist in prop_farm_accounts_status_check."""
    allowed = {"eval", "eval_passed", "pa_pending", "pa_active", "funded", "blown", "payout_received", "closed"}
    assert set(payout_eligibility.QUERY_STATUSES) <= allowed
    assert payout_eligibility.EXPECTED_EXIT_STATUSES <= allowed
    assert not (set(payout_eligibility.MONITORED_STATUSES) & payout_eligibility.EXPECTED_EXIT_STATUSES)


def test_detect_dropped_accounts_flags_nonterminal_exit_from_plain_dict() -> None:
    dropped = payout_eligibility.detect_dropped_accounts([{
        "account_id": 24, "snapshot_date": dt.date(2026, 8, 3), "status": "pa_pending", "firm": "bulenox", "account_name": "BX-24",
    }], set())
    assert dropped == (dropped_account(),)


@pytest.mark.parametrize("status", ["blown", "closed"])
def test_detect_dropped_accounts_allows_declared_terminal_exits(status: str) -> None:
    dropped = payout_eligibility.detect_dropped_accounts([{
        "account_id": 24, "snapshot_date": dt.date(2026, 8, 3), "status": status, "firm": "bulenox", "account_name": "BX-24",
    }], set())
    assert dropped == ()


def test_detect_dropped_accounts_fails_closed_for_unknown_status() -> None:
    dropped = payout_eligibility.detect_dropped_accounts([{
        "account_id": 24, "snapshot_date": dt.date(2026, 8, 3), "status": "some_future_status", "firm": "bulenox", "account_name": "BX-24",
    }], set())
    assert dropped == (dropped_account(status="some_future_status"),)


def test_detect_dropped_accounts_flags_deleted_account_row() -> None:
    dropped = payout_eligibility.detect_dropped_accounts([{
        "account_id": 24, "snapshot_date": dt.date(2026, 8, 3), "status": None, "firm": None, "account_name": None,
    }], set())
    assert dropped == (dropped_account(status=None, label=None),)


def test_detect_dropped_accounts_ignores_evaluated_account_regardless_of_status() -> None:
    dropped = payout_eligibility.detect_dropped_accounts([SimpleNamespace(
        account_id=24, snapshot_date=dt.date(2026, 8, 3), status="some_future_status", firm="bulenox", account_name="BX-24",
    )], {24})
    assert dropped == ()


def test_route_monitoring_dropped_is_warning_with_sorted_subjects() -> None:
    dropped = (dropped_account(25), dropped_account(24))
    assert payout_eligibility.route_monitoring_dropped(dropped) == payout_eligibility.AlertRoute(
        payout_eligibility.MONITORING_DROPPED_ALERT_TYPE, "WARNING", "24,25")
    assert payout_eligibility.route_monitoring_dropped(()) is None


def test_monitoring_dropped_alert_names_account_date_and_status() -> None:
    assert payout_eligibility.monitoring_dropped_alert(()) is None
    message = payout_eligibility.monitoring_dropped_alert((dropped_account(),))
    assert message is not None
    assert "bulenox BX-24 (#24)" in message
    assert "last evaluated 2026-08-03" in message
    assert "status now 'pa_pending'" in message
    assert "#25: last evaluated 2026-08-03, account removed from prop_farm_accounts" in (
        payout_eligibility.monitoring_dropped_alert((dropped_account(25, None, None),)) or "")


def test_should_notify_with_only_monitoring_drop() -> None:
    assert should_notify([], [], None, (dropped_account(),))
    assert not should_notify([], [], None, ())
    assert not should_notify([], [])


def test_build_notifications_separates_monitoring_drops_and_removes_empty_classes() -> None:
    results, alerts, dropped = [notification_result()], ["PA activation overdue"], (dropped_account(),)
    notifications = payout_eligibility.build_notifications(
        results, alerts, stall_alerts=["stalled"], stall_account_ids=[24], dropped=dropped,
    )
    assert [route.alert_type for route, _ in notifications] == [
        payout_eligibility.ELIGIBILITY_ALERT_TYPE, payout_eligibility.ACTIVATION_ALERT_TYPE,
        payout_eligibility.STALL_ALERT_TYPE, payout_eligibility.MONITORING_DROPPED_ALERT_TYPE,
    ]
    assert len(payout_eligibility.build_notifications(results, alerts, dropped=dropped)) == 3
    assert len(payout_eligibility.build_notifications(results, alerts)) == 2
    assert len(payout_eligibility.build_notifications([], alerts)) == 1
    assert payout_eligibility.build_notifications([], []) == []


def test_build_notifications_with_empty_drops_preserves_steady_state_output() -> None:
    results, alerts = [notification_result()], ["PA activation overdue"]
    legacy = payout_eligibility.build_notifications(results, alerts, stall_alerts=["stalled"], stall_account_ids=[24])
    assert payout_eligibility.build_notifications(
        results, alerts, stall_alerts=["stalled"], stall_account_ids=[24], dropped=(),
    ) == legacy


def test_stall_fires_on_a_retained_payout_received_account() -> None:
    """Retention is only real if the retained account is still stall-checked."""
    today = dt.date(2026, 7, 31)
    daily = tuple(DailyPnl(today - dt.timedelta(days=offset), Decimal("0")) for offset in range(3))
    seat = payout_progress_account(status="payout_received")
    result = compute_eligibility(seat, get_firm_config("bulenox", 50000), (), daily, today)
    stalled, _, _ = payout_eligibility.progress_stall(seat, get_firm_config("bulenox", 50000), result, daily, today)
    assert stalled is True


class FakeCoverageSession(FakePayoutSession):
    """FakePayoutSession that also answers (or fails) the coverage-read query."""

    def __init__(self, rows: list[dict[str, object]], coverage: list[dict[str, object]] | None = None, coverage_raises: bool = False) -> None:
        super().__init__(rows)
        self.coverage, self.coverage_raises = coverage or [], coverage_raises

    def execute(self, statement: object, params: object) -> FakeQueryResult:
        if statement is payout_eligibility.PRIOR_MONITORED_QUERY:
            if self.coverage_raises:
                raise RuntimeError("coverage read blew up")
            return FakeQueryResult(self.coverage)
        return super().execute(statement, params)


def coverage_row(account_id: int = 41, status: str | None = "pa_pending") -> dict[str, object]:
    return {"account_id": account_id, "snapshot_date": dt.date(2026, 8, 3), "status": status,
            "firm": "bulenox", "account_name": f"BX-{account_id}"}


def test_run_failed_coverage_read_is_a_job_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A coverage read that fails must not let the run claim full coverage silently."""
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakeCoverageSession([monitored_account_row("pa_active")], coverage_raises=True))
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args()) == 1
    assert "monitoring_coverage_read_failed" in caplog.text


def test_run_reports_an_account_that_left_the_monitor(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Account 41 had a snapshot yesterday and is absent today — that must be loud, not silent."""
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakeCoverageSession([monitored_account_row("pa_active")], coverage=[coverage_row(41)]))
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    assert payout_eligibility.run(run_args()) == 0
    assert "PAYOUT MONITORING DROPPED" in capsys.readouterr().out


def test_run_does_not_report_a_still_evaluated_account(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakeCoverageSession([monitored_account_row("pa_active")], coverage=[coverage_row(24)]))
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    assert payout_eligibility.run(run_args()) == 0
    assert "PAYOUT MONITORING DROPPED" not in capsys.readouterr().out


def test_run_targeted_account_id_skips_the_coverage_read(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A deliberately narrow --account-id run must not look like a coverage loss."""
    session = FakeCoverageSession([monitored_account_row("pa_active")], coverage_raises=True)
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: session)
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args(account_id=24)) == 0
    assert "monitoring_coverage_read_failed" not in caplog.text


def test_run_binds_the_monitored_statuses_into_the_accounts_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """The status list must reach the query as a bind param, not stay a module constant."""
    session = FakeCoverageSession([monitored_account_row("payout_received")])
    captured: list[object] = []
    original = session.execute

    def spy(statement: object, params: object) -> FakeQueryResult:
        if statement is payout_eligibility.ACCOUNTS_QUERY:
            captured.append(params)
        return original(statement, params)

    session.execute = spy  # type: ignore[method-assign]
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: session)
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    assert payout_eligibility.run(run_args()) == 0
    assert captured == [{"account_id": None, "statuses": list(payout_eligibility.QUERY_STATUSES)}]


def test_run_payout_received_account_is_still_evaluated(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> None:
    """The account that just paid out must remain a monitored subject, not vanish."""
    monkeypatch.setattr(payout_eligibility, "get_db", lambda: FakeCoverageSession([monitored_account_row("payout_received")]))
    monkeypatch.setattr(payout_eligibility, "compute_eligibility", lambda account, *args, **kwargs: SimpleNamespace(
        account_id=account.id, verdict="not_eligible", withdrawable_amount=None, binding_constraint=None))
    with caplog.at_level("ERROR"):
        assert payout_eligibility.run(run_args()) == 0
    assert "the payout producer has no subject" not in caplog.text
    assert "#24: not_eligible" in capsys.readouterr().out
