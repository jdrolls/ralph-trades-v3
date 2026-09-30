"""Issue #521 regression coverage for _create_position phantom-insert-race coordination.

The executor now opens a position under a single transaction that FIRST takes the
``pg_advisory_xact_lock(1163218053)`` — the shared single-writer key
begin_grandfather_verification() / promote_live_strategy() hold — then:
  * on a still-enabled seat → INSERT as before (no alert),
  * on a seat found DISABLED under the lock → STILL book the real fill (never
    silently drop a broker fill) but log CRITICAL + schedule an operator alert,
  * on an existing open position → return early (dup guard, now under the lock).

The SQL-level serialization itself is proven deterministically in
scripts/__tests__/migrate_ft_verification_pipeline.test.sh (#521-A / #521-B);
this file pins the Python control-flow the executor change relies on.
"""

import sys
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.live.executor import StrategyExecutor


@pytest.fixture(autouse=True)
def _identity_sqlalchemy_text(monkeypatch):
    """Pollution-immunity: a sibling (test_bar_export_alert.py) does
    ``sys.modules.setdefault("sqlalchemy", MagicMock())`` at import, so under suite
    collection _create_position's lazy ``from sqlalchemy import text`` would return a
    MagicMock and ``str(text(sql))`` would be unusable (the same stub that breaks the
    pre-existing test_entry_fill_validation.py under that order). Pin ``text`` to an
    identity so _FakeDB sees the raw SQL string regardless of collection order or
    whether real sqlalchemy is installed. _create_position only needs ``text``."""
    monkeypatch.setitem(sys.modules, "sqlalchemy", SimpleNamespace(text=lambda s: s))


# Pollution-immune fakes (graduated sibling-pollution gotcha): a sibling test
# stubs sys.modules["pandas"]=MagicMock() at import, so a real DataFrame fixture
# would become a MagicMock under suite collection. _create_position only touches
# bars.empty and bars.iloc[-1]["Close"], so fake exactly that.
class _FakeIloc:
    def __init__(self, close):
        self._close = close

    def __getitem__(self, idx):
        return {"Close": self._close}


class _FakeBars:
    def __init__(self, close):
        self.empty = close is None
        self.iloc = _FakeIloc(close)


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeDB:
    """Records every executed statement and answers the two SELECTs by SQL shape.

    is_enabled=None models a vanished seat row (is_enabled SELECT fetchone() -> None).
    """

    def __init__(self, is_enabled, existing_position):
        self.is_enabled = is_enabled
        self.existing_position = existing_position
        self.statements = []  # list of (sql, params)

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append((sql, params))
        if "is_enabled FROM live_strategies" in sql:
            row = None if self.is_enabled is None else (self.is_enabled,)
            return _FakeResult(row)
        if "FROM live_positions" in sql:
            return _FakeResult(
                SimpleNamespace(id=1, quantity=1) if self.existing_position else None
            )
        return _FakeResult(None)  # pg_advisory_xact_lock / the INSERT

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    # convenience
    def inserted(self):
        return any("INSERT INTO live_positions" in s for s, _ in self.statements)

    def first_sql(self):
        return self.statements[0][0] if self.statements else ""


def _executor():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.md_feed = MagicMock()
    ex.md_feed.get_bars.return_value = _FakeBars(None)  # no .v.0 mark -> entry_v0_mark NULL
    ex._strategy_names = {}
    ex.strategies = []
    ex._notify_grandfather_race = MagicMock()
    return ex


def _strategy():
    return SimpleNamespace(
        id=243,
        instrument_id="GC.v.0",
        contract_symbol=None,
        broker_account_name="SimCT-Apex-3",
        strategy_type_id="donchian",
    )


def _order():
    return {"quantity": 1, "action": "Buy"}


def test_enabled_seat_books_without_alert():
    ex = _executor()
    fake = _FakeDB(is_enabled=True, existing_position=False)
    with patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future") as ef:
        ex._create_position(_strategy(), _order(), 4480.0)
    assert "pg_advisory_xact_lock" in fake.first_sql(), "must take the shared advisory lock first"
    assert fake.inserted(), "an enabled seat must book the position"
    ef.assert_not_called()
    ex._notify_grandfather_race.assert_not_called()


def test_disabled_seat_books_real_fill_and_alerts(caplog):
    ex = _executor()
    fake = _FakeDB(is_enabled=False, existing_position=False)
    with caplog.at_level(logging.CRITICAL), \
            patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future") as ef:
        ex._create_position(_strategy(), _order(), 4480.0)
    # the broker fill is REAL — it must still be recorded, never silently dropped
    assert fake.inserted(), "a real fill must be booked even on a disabled seat"
    # ...but loudly surfaced for operator reconciliation
    ex._notify_grandfather_race.assert_called_once()
    ef.assert_called_once()
    assert any("grandfather_verification_race" in r.message for r in caplog.records), \
        "a CRITICAL grandfather_verification_race log must fire on a disabled-seat booking"


def test_vanished_seat_row_treated_as_disabled():
    ex = _executor()
    fake = _FakeDB(is_enabled=None, existing_position=False)  # is_enabled SELECT -> None (row gone)
    with patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future") as ef:
        ex._create_position(_strategy(), _order(), 4480.0)
    assert fake.inserted(), "a vanished seat row still books the real fill"
    ex._notify_grandfather_race.assert_called_once()
    ef.assert_called_once()


def test_existing_open_position_returns_early_under_lock():
    ex = _executor()
    fake = _FakeDB(is_enabled=True, existing_position=True)
    with patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future") as ef:
        ex._create_position(_strategy(), _order(), 4480.0)
    assert not fake.inserted(), "dup guard must skip the INSERT when an open position exists"
    # advisory lock happened before the dup-check (still one atomic txn)
    assert "pg_advisory_xact_lock" in fake.first_sql()
    ef.assert_not_called()


def test_sell_quantity_is_negated_in_insert():
    ex = _executor()
    fake = _FakeDB(is_enabled=True, existing_position=False)
    with patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future"):
        ex._create_position(_strategy(), {"quantity": 2, "action": "Sell"}, 4480.0)
    insert = [(s, p) for s, p in fake.statements if "INSERT INTO live_positions" in s]
    assert insert, "expected an INSERT"
    assert insert[0][1]["qty"] == -2, "Sell must book a negative quantity"


def test_position_insert_snapshots_effective_account():
    ex = _executor()
    fake = _FakeDB(is_enabled=True, existing_position=False)
    with patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future"):
        ex._create_position(_strategy(), _order(), 4480.0)
    insert = [(s, p) for s, p in fake.statements if "INSERT INTO live_positions" in s]
    assert len(insert) == 1
    assert insert[0][1]["effective_account"] == "SimCT-Apex-3"


def test_position_opened_at_uses_exact_native_fill_time_in_utc():
    ex = _executor()
    fake = _FakeDB(is_enabled=True, existing_position=False)
    native_time = datetime(2026, 9, 30, 18, 45, 12, 345678, tzinfo=timezone.utc)
    with patch("src.live.executor.get_db", return_value=fake), \
            patch("asyncio.ensure_future"):
        ex._create_position(
            _strategy(), _order(), 4480.0, native_time.isoformat(),
        )
    insert = [(s, p) for s, p in fake.statements if "INSERT INTO live_positions" in s]
    assert len(insert) == 1
    assert insert[0][1]["opened_at"] == datetime(2026, 9, 30, 18, 45, 12, 345678)
