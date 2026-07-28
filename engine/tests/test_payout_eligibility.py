"""Pure payout-eligibility tests, including real-account regression #1236."""
from __future__ import annotations

import datetime as dt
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
    activation_sla_alert,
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
    assert {"activation_date_missing", "drawdown_type_mismatch", "qualifying_days_proxy"} <= set(result.data_quality_flags)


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


def test_alerts_are_sent_when_no_funded_accounts_exist() -> None:
    assert should_notify([], ["🚨 alert"])
    assert build_telegram_message([], ["🚨 alert"]) == "🚨 alert"


def test_message_matches_the_legacy_single_account_format() -> None:
    result = notification_result(binding_constraint_detail="needs $10.00 additional profit")
    assert build_telegram_message([result], ["⚠️ alert"]) == "ELIGIBLE #24: withdrawable $1,500.00 — needs $10.00 additional profit\n⚠️ alert"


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
    response = SimpleNamespace(status_code=400, text="bad request")
    monkeypatch.setattr(payout_eligibility.requests, "post", lambda *args, **kwargs: response)
    assert send_telegram("message", False) is False
    def raise_post(*args: object, **kwargs: object) -> None: raise requests_error
    requests_error = RuntimeError("network down")
    monkeypatch.setattr(payout_eligibility.requests, "post", raise_post)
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
    def post(*args: object, **kwargs: object) -> SimpleNamespace:
        payload = kwargs["json"]  # type: ignore[index]
        posted.append(payload["text"])  # type: ignore[index]
        return SimpleNamespace(status_code=200, text="ok")
    monkeypatch.setattr(payout_eligibility.requests, "post", post)
    assert send_telegram(message, False) is True
    assert posted == ["a" * 4096, "b" * 4096, "c" * 4096]
    assert all(telegram_length(payload) <= 4096 for payload in posted)
    responses = iter((SimpleNamespace(status_code=200, text="ok"), SimpleNamespace(status_code=400, text="bad request")))
    posted.clear()
    monkeypatch.setattr(payout_eligibility.requests, "post", lambda *args, **kwargs: (posted.append(kwargs["json"]["text"]) or next(responses)))
    assert send_telegram(message, False) is False
    assert posted == ["a" * 4096, "b" * 4096]
