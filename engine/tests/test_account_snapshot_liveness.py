"""Regression coverage for the account-snapshot liveness monitor (#1063)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


_MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "account_snapshot_liveness.py"
_SPEC = importlib.util.spec_from_file_location("account_snapshot_liveness", _MONITOR)
assert _SPEC is not None and _SPEC.loader is not None
monitor = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = monitor
_SPEC.loader.exec_module(monitor)


class _Result:
    def fetchall(self) -> list[object]:
        return []


class _Db:
    def __init__(self) -> None:
        self.statement: object | None = None
        self.params: dict[str, object] | None = None

    def execute(self, statement: object, params: dict[str, object]) -> _Result:
        self.statement = statement
        self.params = params
        return _Result()


def test_snapshot_monitor_excludes_pre_pa_statuses_from_query() -> None:
    db = _Db()

    assert monitor.load_active_account_snapshots(db, None) == []

    assert db.params == {
        "account_name": None,
        "copy_trading_statuses": ["eval", "pa_active", "funded", "payout_received"],
    }
    assert "pfa.status = ANY(:copy_trading_statuses)" in str(db.statement)
    assert "eval_passed" not in monitor._COPY_TRADING_STATUSES
    assert "pa_pending" not in monitor._COPY_TRADING_STATUSES
