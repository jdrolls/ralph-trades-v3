"""#1999: an Apex intraday trail includes unrealized equity peaks."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor


ACCOUNT = "APEX2573690000065"
CREATED = datetime(2026, 9, 17, 13, 8, 48)


def _strategy():
    return SimpleNamespace(
        id=1303,
        real_account_name=ACCOUNT,
        real_account_created_at=CREATED,
        real_account_size=50000,
        real_hwm=50000,
    )


def _executor():
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor._intraday_equity_cache = {}
    executor._snapshot_cache_ttl_s = 5.0
    return executor


def test_incident_equity_peak_blocks_next_source_entry():
    executor = _executor()
    now = datetime.utcnow()
    # Cash HWM was $50k; this broker equity peak lifted the firm floor to
    # $49,985.84. The latest equity breached it before the next copied order.
    executor._read_intraday_apex_equity = lambda *args: (49735.84, 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert state is None
    assert reason == "intraday_apex_floor_breached"


def test_healthy_equity_uses_observed_peak_over_cash_hwm():
    executor = _executor()
    now = datetime.utcnow()
    executor._read_intraday_apex_equity = lambda *args: (51385.84, 51985.84, now)
    state, reason = executor._intraday_apex_entry_state(_strategy(), now)
    assert reason is None
    assert state == (51385.84, 51985.84)


@pytest.mark.parametrize("snapshot", [None, (49735.84, 51985.84, datetime(2026, 9, 22))])
def test_missing_or_stale_equity_blocks_entry(snapshot):
    executor = _executor()
    executor._read_intraday_apex_equity = lambda *args: snapshot
    state, reason = executor._intraday_apex_entry_state(_strategy(), datetime.utcnow())
    assert state is None
    assert reason == "intraday_apex_equity_unavailable"


def test_intraday_snapshot_read_requires_lifetime_peak_and_current_equity():
    executor = _executor()
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        net_liquidation=49735.84,
        peak_equity=51985.84,
        observed_at=now,
        received_at=now,
    )
    observed = {}

    class DB:
        def execute(self, query, params):
            observed["sql"] = getattr(query, "_sql", str(query))
            observed["params"] = params
            return SimpleNamespace(fetchone=lambda: row)

    class Context:
        def __enter__(self):
            return DB()

        def __exit__(self, *_):
            return False

    with patch("src.live.executor.get_db", return_value=Context()):
        result = executor._read_intraday_apex_equity(ACCOUNT, CREATED)
    assert result == (49735.84, 51985.84, now)
    assert "nt_account_snapshots_all" in observed["sql"]
    assert "MAX(history.net_liquidation)" in observed["sql"]
    assert observed["params"] == {"acct": ACCOUNT, "since": CREATED}


def test_intraday_snapshot_read_fails_closed_without_peak():
    executor = _executor()
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        net_liquidation=49735.84,
        peak_equity=None,
        observed_at=now,
        received_at=now,
    )

    class DB:
        def execute(self, *_args, **_kwargs):
            return SimpleNamespace(fetchone=lambda: row)

    class Context:
        def __enter__(self):
            return DB()

        def __exit__(self, *_):
            return False

    with patch("src.live.executor.get_db", return_value=Context()):
        assert executor._read_intraday_apex_equity(ACCOUNT, CREATED) is None
