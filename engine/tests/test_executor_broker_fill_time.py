"""Issue #2042 — broker fill-time stamping requires exact order attribution.

`StrategyExecutor._lookup_broker_fill_time` returns the real NinjaTrader fill
timestamp (`nt_executions.nt_time`) for an entry, so `_update_order_fill` can
stamp `filled_at` with execution time instead of poll-detection time (NOW()).

No timestamp is returned from a nearby same-side execution or without the
exact reconciler live_order link. Callers retain the pending order on "".
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from src.live.executor import StrategyExecutor


def _executor():
    # The helper uses only module-level get_db() + log; no instance state.
    # __new__ skips the heavy __init__ wiring.
    return StrategyExecutor.__new__(StrategyExecutor)


def test_returns_broker_nt_time_iso_when_matched():
    ex = _executor()
    nt = datetime(2026, 5, 28, 12, 35, 1, tzinfo=timezone.utc)
    placed_at = datetime(2026, 5, 28, 12, 35, 4)  # poll detected ~3s later
    ex._lookup_bound_entry_fills = MagicMock(return_value={"status": "matched", "nt_time": nt})
    out = ex._lookup_broker_fill_time(
        "BX103090050562", "ES", "Buy", placed_at,
        order_db_id=17, expected_quantity=1, expected_strategy_id=42,
    )
    assert out == nt.isoformat()
    ex._lookup_bound_entry_fills.assert_called_once_with(
        17, "BX103090050562", "ES", "Buy", 1, 42,
    )


def test_returns_empty_when_no_matching_execution():
    ex = _executor()
    placed_at = datetime(2026, 5, 28, 12, 35, 4)
    ex._lookup_bound_entry_fills = MagicMock(return_value={"status": "unmatched"})
    out = ex._lookup_broker_fill_time(
        "BX103090050562", "ES", "Sell", placed_at,
        order_db_id=17, expected_quantity=1, expected_strategy_id=42,
    )
    assert out == ""


def test_returns_empty_without_querying_when_account_missing():
    ex = _executor()
    placed_at = datetime(2026, 5, 28, 12, 35, 4)
    ex._lookup_bound_entry_fills = MagicMock()
    # Missing account or action short-circuits before evidence lookup.
    assert ex._lookup_broker_fill_time("", "ES", "Buy", placed_at) == ""
    assert ex._lookup_broker_fill_time("ACCT", "ES", "", placed_at) == ""
    assert ex._lookup_broker_fill_time("ACCT", "ES", "Buy", placed_at) == ""
    ex._lookup_bound_entry_fills.assert_not_called()
