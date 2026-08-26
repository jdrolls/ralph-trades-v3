"""Regression coverage for listed-month selection in Tradovate fallback contracts."""
from datetime import datetime, timedelta

import pytest

from src.tradovate.contracts import get_front_month_symbol


@pytest.mark.parametrize(
    "ref, expected",
    [
        (datetime(2026, 1, 1), "ZSH6"),
        (datetime(2026, 3, 13), "ZSK6"),
        (datetime(2026, 3, 14), "ZSK6"),
        (datetime(2026, 8, 25), "ZSU6"),
        (datetime(2026, 8, 26), "ZSX6"),
        (datetime(2026, 9, 14), "ZSX6"),
        (datetime(2026, 11, 14), "ZSF7"),
    ],
)
def test_zs_uses_its_listed_month_cycle(ref, expected):
    assert get_front_month_symbol("ZS", reference_date=ref) == expected


def test_zs_never_uses_an_unlisted_fallback_month():
    valid_codes = {"F", "H", "K", "N", "Q", "U", "X"}
    ref = datetime(2026, 1, 1)
    end = datetime(2028, 1, 1)
    while ref < end:
        resolved = get_front_month_symbol("ZS", reference_date=ref)
        assert resolved[2] in valid_codes, f"{ref:%Y-%m-%d} -> {resolved}"
        ref += timedelta(days=1)
