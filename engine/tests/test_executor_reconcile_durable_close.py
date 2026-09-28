"""Hermetic money-path regression tests for durable reconciliation closes (#1639)."""
from __future__ import annotations

import asyncio
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Keep this focused regression fully hermetic: the executor's production module
# imports broker/feed integrations at import time, but this test drives only its
# private reconciliation and close methods through stubs.
for _module in (
    "src.database.connection", "src.database.models", "src.tradovate.auth",
    "src.tradovate.client", "src.tradovate.contracts", "src.tradovate.data",
    "src.tradovate.trading", "src.tradovate.ibkr_feed", "src.crosstrade.auth",
    "src.crosstrade.client", "src.crosstrade.trading", "src.config",
):
    sys.modules.setdefault(_module, MagicMock())
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}
_utils_stub = MagicMock()
_utils_stub.__path__ = []
sys.modules.setdefault("src.utils", _utils_stub)
_calendar_stub = MagicMock()
_calendar_stub.CBOT_GRAIN_ROOTS = set()
sys.modules.setdefault("src.utils.trading_calendar", _calendar_stub)

from src.live import executor as ex_mod
from src.live.executor import StrategyExecutor, _EXIT_KIND_FLATTEN


class _Result:
    def __init__(self, row=None, rows=(), rowcount=1):
        self._row = row
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _Ledger:
    """Small transactional-looking DB stub for the executor's exact SQL paths."""

    def __init__(self, *, rows, verify=True, position_rowcount=1,
                 strategy_rowcount=1, superseded=False, probe_error=False,
                 verify_error=False):
        self.rows = rows
        self.verify = verify
        self.position_rowcount = position_rowcount
        self.strategy_rowcount = strategy_rowcount
        self.superseded = superseded
        self.probe_error = probe_error
        self.verify_error = verify_error
        self.strategy = {
            "current_position": 2, "daily_pnl": 0.0, "total_pnl": 0.0,
            "last_trade_date": date(2026, 9, 25),
        }
        self.position_updates = 0
        self.strategy_updates = 0

    def __enter__(self):
        self._rows_before_txn = [dict(row) for row in self.rows]
        self._strategy_before_txn = dict(self.strategy)
        return self

    def __exit__(self, exc_type, *_):
        if exc_type is not None:
            self.rows[:] = [dict(row) for row in self._rows_before_txn]
            self.strategy.clear()
            self.strategy.update(self._strategy_before_txn)
        return False

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = params or {}
        if "live_strategy_id = ANY(:strategy_ids)" in sql:
            if self.probe_error:
                raise RuntimeError("ledger probe unavailable")
            ids = set(params["strategy_ids"])
            return _Result(rows=[
                SimpleNamespace(id=r["id"], live_strategy_id=r["live_strategy_id"], quantity=r["quantity"])
                for r in self.rows if r["live_strategy_id"] in ids and r["closed_at"] is None
            ])
        if "SELECT id, quantity, avg_entry_price, opened_at, entry_v0_mark" in sql:
            row = next((r for r in self.rows if r["live_strategy_id"] == params["sid"] and r["closed_at"] is None), None)
            return _Result(None if row is None else SimpleNamespace(**row))
        if "UPDATE live_positions" in sql and "closed_at = NOW()" in sql:
            row = next((r for r in self.rows if r["id"] == params["id"] and r["closed_at"] is None), None)
            if row is None or self.position_rowcount != 1:
                return _Result(rowcount=0)
            row.update(closed_at="committed", realized_pnl=params["rpnl"], current_price=params["eprice"], unrealized_pnl=0)
            self.position_updates += 1
            return _Result(rowcount=1)
        if "UPDATE live_strategies" in sql:
            if "SET current_position = 0" in sql:
                assert "current_position = :old_pos" in sql
                assert params["old_pos"] == 2
            if self.strategy_rowcount != 1:
                return _Result(rowcount=0)
            self.strategy.update(
                current_position=params.get("pos", params.get("current_position", 0)),
                daily_pnl=params["dpnl"], total_pnl=params["tpnl"],
                last_trade_date=params["ltd"],
            )
            self.strategy_updates += 1
            return _Result(rowcount=1)
        if "SELECT ls.current_position, ls.daily_pnl, ls.total_pnl," in sql:
            if not self.superseded:
                return _Result()
            return _Result(SimpleNamespace(
                current_position=0, daily_pnl=75.0, total_pnl=125.0,
                last_trade_date=date(2026, 9, 28),
            ))
        if "SELECT 1 FROM live_positions AS lp" in sql:
            if self.verify_error:
                raise RuntimeError("verification read unavailable")
            row = next((r for r in self.rows if r["id"] == params["pos_id"]), None)
            matches = bool(row and row["closed_at"] and self.verify and self.strategy == {
                "current_position": 0, "daily_pnl": params["dpnl"], "total_pnl": params["tpnl"],
                "last_trade_date": params["ltd"],
            })
            return _Result((1,) if matches else None)
        return _Result()


class _Trader:
    def __init__(self, reads):
        self.reads = list(reads)
        self.calls: list[tuple[str | None, bool]] = []

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        # The cycle starts with one strict full snapshot, then a separate strict
        # account read confirms a broker-flat mismatch before any durable close.
        if not self.calls:
            assert account_name is None
        else:
            assert account_name == "SimCT-test"
        assert raise_on_degraded
        self.calls.append((account_name, raise_on_degraded))
        return self.reads.pop(0)


class _Strategy(SimpleNamespace):
    def __init__(self, position=2):
        super().__init__(
            id=7, current_position=position, daily_pnl=0.0, total_pnl=0.0,
            last_trade_date=date(2026, 9, 25),
            broker_account_name="SimCT-test", live_instrument_id="MES.v.0",
            instrument_id="MES.v.0", parameters={"tp_ticks": 4, "sl_ticks": 4},
            tick_size=0.25, point_value=5.0, follower_accounts=[],
        )


def _open_row(quantity=2):
    return {
        "id": 70, "live_strategy_id": 7, "quantity": quantity,
        "avg_entry_price": 100.0, "opened_at": None, "entry_v0_mark": None,
        "closed_at": None, "realized_pnl": None, "current_price": None,
        "unrealized_pnl": 0.0,
    }


def _executor(strategy, trader):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = [strategy]
    ex.ct_trader = trader
    ex._last_mismatch_alert_sent = {}
    ex.md_feed = MagicMock()
    bars = MagicMock()
    bars.empty = True
    ex.md_feed.get_bars.return_value = bars
    ex._had_recent_broker_fill = lambda *_: False
    ex._stamp_position_close_reason = lambda *_a, **_k: None
    ex._schedule_post_close_follower_check = lambda *_: None
    ex._record_rejection_event = lambda **_k: None
    async def _notify(*_a, **_k):
        return None
    ex._notify_reconcile_mismatch = _notify
    return ex


def _run_reconcile(ex, monkeypatch, ledger):
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    async def no_sleep(_):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)
    asyncio.run(ex._reconcile_positions())


def test_reconcile_full_snapshot_keeps_accounts_isolated():
    """One strict unfiltered read may contain many accounts, never cross-matched."""
    left = _Strategy(position=2)
    right = _Strategy(position=-3)
    right.id = 8
    right.broker_account_name = "SimCT-other"
    trader = _Trader([[
        SimpleNamespace(account_name="SimCT-test", instrument="MES SEP26", net_pos=2, avg_price=100.0),
        SimpleNamespace(account_name="SimCT-other", instrument="MES SEP26", net_pos=-3, avg_price=101.0),
    ]])
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = [left, right]
    ex.ct_trader = trader
    ex._last_mismatch_alert_sent = {}

    asyncio.run(ex._reconcile_positions())

    assert left.current_position == 2
    assert right.current_position == -3
    assert trader.calls == [(None, True)]


def test_reconcile_empty_bars_closes_only_from_matched_broker_fill(monkeypatch):
    strategy = _Strategy(position=2)
    ledger = _Ledger(rows=[_open_row()])
    ex = _executor(strategy, _Trader([[], []]))
    ex._lookup_broker_entry_fill_time = lambda *_a, **_k: None
    ex._resolve_exit_fill_price = lambda *_a, **_k: (105.0, "broker")
    ex._lookup_native_exit_fill_for_open_position = lambda *_a, **_k: 105.0
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 0
    assert strategy.daily_pnl == strategy.total_pnl == 50.0
    assert ledger.rows[0]["closed_at"] == "committed"
    assert ledger.rows[0]["current_price"] == 105.0
    assert ledger.strategy == {
        "current_position": 0, "daily_pnl": 50.0, "total_pnl": 50.0,
        "last_trade_date": date(2026, 9, 28),
    }


def test_reconcile_empty_bars_without_matched_fill_preserves_retry_state(monkeypatch):
    strategy = _Strategy(position=2)
    ledger = _Ledger(rows=[_open_row()])
    ex = _executor(strategy, _Trader([[], []]))
    ex._lookup_broker_entry_fill_time = lambda *_a, **_k: None
    ex._resolve_exit_fill_price = lambda *_a, **_k: (0.0, "broker")

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 2
    assert strategy.daily_pnl == strategy.total_pnl == 0.0
    assert ledger.rows[0]["closed_at"] is None


def test_runtime_flat_with_one_open_ledger_row_self_heals(monkeypatch):
    strategy = _Strategy(position=0)
    ledger = _Ledger(rows=[_open_row(quantity=2)])
    ex = _executor(strategy, _Trader([[SimpleNamespace(
        account_name="SimCT-test", instrument="MES SEP26", net_pos=2, avg_price=100.0,
    )]]))

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 2
    assert ledger.strategy["current_position"] == 2
    assert ledger.rows[0]["closed_at"] is None


def test_runtime_flat_with_multiple_open_ledger_rows_fails_closed(monkeypatch):
    strategy = _Strategy(position=0)
    ledger = _Ledger(rows=[_open_row(2), {**_open_row(-2), "id": 71}])
    ex = _executor(strategy, _Trader([[]]))

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 0
    assert all(row["closed_at"] is None for row in ledger.rows)
    assert ledger.strategy_updates == 0


def test_close_zero_row_or_failed_verification_never_mutates_runtime(monkeypatch):
    for ledger in (_Ledger(rows=[_open_row()], position_rowcount=0), _Ledger(rows=[_open_row()], verify=False)):
        strategy = _Strategy(position=2)
        ex = _executor(strategy, _Trader([]))
        monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
        ex._resolve_exit_fill_price = lambda *_a, **_k: (105.0, "broker")

        assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is False
        assert strategy.current_position == 2
        assert strategy.daily_pnl == strategy.total_pnl == 0.0


def test_et_daily_reconciliation_uses_dst_aware_utc_bounds():
    # One ET day straddling spring-forward is 23 UTC hours; a fixed -5/-4 hour
    # conversion would either lose or double-count a close at the boundary.
    start, end = ex_mod._et_day_utc_bounds(date(2026, 3, 8))
    assert start.isoformat() == "2026-03-08T05:00:00"
    assert end.isoformat() == "2026-03-09T04:00:00"


def test_close_stamps_et_close_date_for_overnight_position(monkeypatch):
    strategy = _Strategy(position=2)
    # Model an entry on Friday and a broker-confirmed close on Monday without
    # any new Monday entry changing last_trade_date first.
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is True
    assert strategy.last_trade_date == date(2026, 9, 28)
    assert ledger.strategy["last_trade_date"] == date(2026, 9, 28)
    # Friday's stale daily bucket is not carried into Monday's ET close date.
    assert strategy.daily_pnl == 40.0


def test_daily_reset_retains_realized_closes_already_booked_today(monkeypatch):
    today = date(2026, 9, 28)
    strategy = _Strategy(position=0)
    strategy.daily_pnl = -10.0
    strategy.entries_today = 8
    strategy._last_entry_bar_time = object()
    strategy._last_evaluated_bar_time = object()
    ex = _executor(strategy, _Trader([]))
    updates = []

    class ResetLedger:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, params):
            if "GROUP BY live_strategy_id" in str(statement):
                assert params["day_start_utc"].isoformat() == "2026-09-28T04:00:00"
                assert params["next_day_start_utc"].isoformat() == "2026-09-29T04:00:00"
                return _Result(rows=[SimpleNamespace(live_strategy_id=7, daily_pnl=-35.5, closed_count=2)])
            assert "SET daily_pnl" in str(statement)
            assert "SET current_position" not in str(statement)
            updates.append(params)
            return _Result(rowcount=1)

    monkeypatch.setattr(ex_mod, "get_db", ResetLedger)
    ex.risk = SimpleNamespace(reset_daily=MagicMock())
    ex._reset_daily_state(today)

    assert strategy.daily_pnl == -35.5
    assert strategy.last_trade_date == today
    assert strategy.entries_today == 0
    assert strategy._last_entry_bar_time is None
    assert strategy._last_evaluated_bar_time is None
    assert len(updates) == 1
    assert updates[0]["old_position"] == 0
    assert updates[0]["daily_pnl"] == -35.5
    ex.risk.reset_daily.assert_called_once_with()


def test_lifetime_exit_lookup_requires_one_filled_native_order(monkeypatch):
    from datetime import datetime, timezone

    opened_at = datetime(2026, 9, 25, 18, 0, tzinfo=timezone.utc)
    fill_time = datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc)
    fill = SimpleNamespace(
        price=30733.75, quantity=1, nt_time=fill_time,
        classification="pre_session_test", instrument="NQ DEC26",
        order_id="native-close-1", has_filled_order_event=True,
    )
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = [fill]
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(ex_mod, "get_db", lambda: context)
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._exit_attribution_collisions = set()

    price = ex._lookup_broker_exit_fill_price(
        "SimRalph-4", "NQ", 1, not_before=opened_at,
        max_lookback_seconds=None,
    )

    assert price == 30733.75
    sql = str(db.execute.call_args.args[0])
    params = db.execute.call_args.args[1]
    assert "nt_order_events" in sql and "order_state" in sql
    assert "LIMIT 50" not in sql
    assert params["start_t"] == opened_at
    assert params["event_action"] == "sell"
    assert params["expected_quantity"] == 1


@pytest.mark.parametrize("rows", [
    [SimpleNamespace(
        price=30733.75, quantity=1, nt_time=date(2026, 9, 28),
        classification="pre_session_test", instrument="NQ DEC26",
        order_id="native-close-1", has_filled_order_event=False,
    )],
    [
        SimpleNamespace(
            price=30733.75, quantity=1, nt_time=date(2026, 9, 28),
            classification="pre_session_test", instrument="NQ DEC26",
            order_id="native-close-1", has_filled_order_event=True,
        ),
        SimpleNamespace(
            price=30733.50, quantity=1, nt_time=date(2026, 9, 28),
            classification="matched_order", instrument="NQ DEC26",
            order_id="other-close-2", has_filled_order_event=True,
        ),
    ],
])
def test_lifetime_exit_lookup_defers_without_unique_filled_order(rows, monkeypatch):
    from datetime import datetime, timezone

    db = MagicMock()
    db.execute.return_value.fetchall.return_value = rows
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(ex_mod, "get_db", lambda: context)
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._exit_attribution_collisions = set()

    price = ex._lookup_broker_exit_fill_price(
        "SimRalph-4", "NQ", 2, not_before=datetime(2026, 9, 25, tzinfo=timezone.utc),
        max_lookback_seconds=None,
    )
    assert price == 0.0


def test_successful_close_is_paired_verified_and_returns_true(monkeypatch):
    strategy = _Strategy(position=2)
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is True
    assert strategy.current_position == 0
    assert strategy.daily_pnl == strategy.total_pnl == 40.0
    assert strategy.last_trade_date == date(2026, 9, 28)
    assert ledger.position_updates == ledger.strategy_updates == 1


def test_strategy_optimistic_guard_rolls_back_position_and_runtime(monkeypatch):
    strategy = _Strategy(position=2)
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()], strategy_rowcount=0)
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is False
    assert ledger.rows[0]["closed_at"] is None
    assert strategy.current_position == 2
    assert strategy.daily_pnl == strategy.total_pnl == 0.0


def test_superseded_receipt_publishes_authoritative_flat_pnl(monkeypatch):
    strategy = _Strategy(position=2)
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()], verify=False, superseded=True)
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is True
    assert strategy.current_position == 0
    assert strategy.daily_pnl == 75.0
    assert strategy.total_pnl == 125.0
    assert strategy.last_trade_date == date(2026, 9, 28)


def test_verification_exception_recovers_from_authoritative_flat_state(monkeypatch):
    strategy = _Strategy(position=2)
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()], verify_error=True, superseded=True)
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is True
    assert strategy.current_position == 0
    assert strategy.daily_pnl == 75.0
    assert strategy.total_pnl == 125.0


def test_failed_open_ledger_probe_defers_flat_equality(monkeypatch):
    strategy = _Strategy(position=0)
    ledger = _Ledger(rows=[_open_row()], probe_error=True)
    ex = _executor(strategy, _Trader([[]]))

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 0
    assert ledger.strategy_updates == 0
    assert ledger.rows[0]["closed_at"] is None


def test_zero_quantity_open_ledger_row_fails_closed(monkeypatch):
    strategy = _Strategy(position=0)
    ledger = _Ledger(rows=[_open_row(quantity=0)])
    ex = _executor(strategy, _Trader([[]]))

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 0
    assert ledger.strategy_updates == 0
    assert ledger.rows[0]["closed_at"] is None
