"""Regression coverage for the account-snapshot liveness monitor (#1063),
extended for #1846 (executor-follower scope predicate + resolve cooldown).
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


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


def test_snapshot_monitor_scope_predicate_targets_executor_enabled_followers() -> None:
    """#1846: the query must restrict monitoring to seats with an active
    executor copy-trade path — the same enable predicate as the executor's
    ``_load_enabled_strategies`` followers join. Manual-trade evals (no sim
    linkage / no enabled live-strategy row) must be excluded at the SQL level.
    """
    db = _Db()

    assert monitor.load_active_account_snapshots(db, None) == []

    sql = str(db.statement)
    # The scope predicate fragments, verbatim.
    assert "EXISTS" in sql
    assert "ls.sim_account_id = pfa.sim_account_id" in sql
    assert "ls.role = 'live'" in sql
    assert "ls.is_enabled = TRUE" in sql
    assert "execution_verified" in sql
    assert "grandfathered" in sql
    assert "sa.is_active = TRUE" in sql
    # Ordering: status filter → scope predicate → optional account clause.
    assert sql.index("pfa.status = ANY(:copy_trading_statuses)") < sql.index("EXISTS")


def test_resolve_path_cooldown_acks_dedup_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1846: the resolve path must cooldown-ack (not DELETE) the dedup row so
    an account flapping around the stale boundary cannot page unboundedly.
    """
    now_utc = datetime(2026, 9, 10, 14, 0, tzinfo=timezone.utc)
    fresh_account = monitor.AccountSnapshot(
        account_name="APEX2573690000062",
        firm="Apex",
        received_at=now_utc,
    )

    class _FreshDb:
        def execute(self, statement: object, params: dict[str, object]) -> object:
            class _Row:
                account_name = fresh_account.account_name
                firm = fresh_account.firm
                received_at = fresh_account.received_at

            class _Result:
                def fetchall(self) -> list[object]:
                    return [_Row()]

            return _Result()

    ack_calls: list[dict[str, object]] = []

    def _fake_acknowledge_sync(alert_type: str, subject_id: str, **kwargs: object) -> None:
        ack_calls.append(
            {"alert_type": alert_type, "subject_id": subject_id, **kwargs}
        )

    fake_dedup = SimpleNamespace(
        classify_fire_sync=lambda *a, **kw: "suppressed",
        record_fire_sync=lambda *a, **kw: None,
        list_open_subjects_sync=lambda alert_type: [fresh_account.account_name],
        acknowledge_sync=_fake_acknowledge_sync,
    )

    from contextlib import contextmanager

    @contextmanager
    def _fake_get_db():
        yield _FreshDb()

    monkeypatch.setitem(sys.modules, "src.database.connection", SimpleNamespace(get_db=_fake_get_db))
    monkeypatch.setitem(sys.modules, "src.live._alert_dedup", fake_dedup)

    _, payload = monitor.run(
        stale_minutes=90,
        reminder_minutes=240,
        dry_run=False,
        account_name=None,
        now_utc=now_utc,
    )

    assert payload["resolved"] == [fresh_account.account_name]
    assert ack_calls == [
        {
            "alert_type": "account-snapshot-liveness",
            "subject_id": fresh_account.account_name,
            "cooldown_minutes": 240,
        }
    ]
