"""Map-key normalization guards for executor-facing IBKR instrument identities."""
from pathlib import Path

import pytest

pytest.importorskip("ib_async")

from src.tradovate.ibkr_feed import canonical_ibkr_instrument_id


EXECUTOR_PATH = Path(__file__).resolve().parent.parent / "src" / "live" / "executor.py"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ZS", "ZS.v.0"),
        ("ZS.v.0", "ZS.v.0"),
        ("6B", "6B"),
        ("6S", "6S"),
        ("NOT_A_PRODUCT", "NOT_A_PRODUCT"),
    ],
)
def test_canonical_ibkr_instrument_id_preserves_supported_and_unknown_keys(raw, expected):
    assert canonical_ibkr_instrument_id(raw) == expected


def test_executor_normalizes_the_db_instrument_at_live_strategy_hydration():
    text = EXECUTOR_PATH.read_text()
    assert "instrument_id=canonical_ibkr_instrument_id(row.instrument_id)" in text
