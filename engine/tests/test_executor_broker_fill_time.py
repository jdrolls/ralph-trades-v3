"""Issue #409 (Tier 1) — broker fill-time stamping.

`StrategyExecutor._lookup_broker_fill_time` returns the real NinjaTrader fill
timestamp (`nt_executions.nt_time`) for an entry, so `_update_order_fill` can
stamp `filled_at` with execution time instead of poll-detection time (NOW()).

These tests pin the three branches of the helper's logic:
  - matching execution        -> returns nt_time.isoformat()
  - no matching execution     -> returns "" (caller falls back to NOW())
  - missing account / action  -> returns "" without querying (safe fallback)

The "" fallback is what preserves the prior behavior when no broker execution
is matched, so the change can only improve fidelity, never block a fill.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.live.executor import StrategyExecutor


def _executor():
    # The helper uses only module-level get_db() + log; no instance state.
    # __new__ skips the heavy __init__ wiring.
    return StrategyExecutor.__new__(StrategyExecutor)


def _patched_db(fetchone_return):
    """A get_db() replacement whose context-manager db.execute().fetchone()
    returns the given value."""
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = fetchone_return
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm


def test_returns_broker_nt_time_iso_when_matched():
    ex = _executor()
    nt = datetime(2026, 5, 28, 12, 35, 1, tzinfo=timezone.utc)
    placed_at = datetime(2026, 5, 28, 12, 35, 4)  # poll detected ~3s later
    with patch("src.live.executor.get_db", return_value=_patched_db(SimpleNamespace(nt_time=nt))):
        out = ex._lookup_broker_fill_time("BX103090050562", "ES", "Buy", placed_at)
    assert out == nt.isoformat()


def test_returns_empty_when_no_matching_execution():
    ex = _executor()
    placed_at = datetime(2026, 5, 28, 12, 35, 4)
    with patch("src.live.executor.get_db", return_value=_patched_db(None)):
        out = ex._lookup_broker_fill_time("BX103090050562", "ES", "Sell", placed_at)
    assert out == ""


def test_returns_empty_without_querying_when_account_missing():
    ex = _executor()
    placed_at = datetime(2026, 5, 28, 12, 35, 4)
    # No patch needed: it must short-circuit before touching get_db().
    assert ex._lookup_broker_fill_time("", "ES", "Buy", placed_at) == ""
    assert ex._lookup_broker_fill_time("ACCT", "ES", "", placed_at) == ""
