"""Hermetic money-path regression tests for durable reconciliation closes (#1639)."""
from __future__ import annotations

import asyncio
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_STUB_MODULE_NAMES = (
    "src.database.connection", "src.database.models", "src.tradovate.auth",
    "src.tradovate.client", "src.tradovate.contracts", "src.tradovate.data",
    "src.tradovate.trading", "src.tradovate.ibkr_feed", "src.crosstrade.auth",
    "src.crosstrade.client", "src.crosstrade.trading", "src.config",
    "src.utils", "src.utils.trading_calendar",
)
_PREEXISTING_STUB_MODULES = {
    name: sys.modules.get(name) for name in _STUB_MODULE_NAMES
}
_MISSING_CONFIG_ATTR = object()
_PREEXISTING_CONFIG_MODULE = _PREEXISTING_STUB_MODULES["src.config"]
_PREEXISTING_MINI_INSTRUMENT_MAP = (
    _PREEXISTING_CONFIG_MODULE.__dict__.get(
        "MINI_INSTRUMENT_MAP", _MISSING_CONFIG_ATTR,
    )
    if _PREEXISTING_CONFIG_MODULE is not None else _MISSING_CONFIG_ATTR
)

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


@pytest.fixture(scope="module", autouse=True)
def _restore_import_stubs_after_module():
    """Keep these hermetic imports local; don't poison later test modules."""
    yield
    if _PREEXISTING_CONFIG_MODULE is not None:
        if _PREEXISTING_MINI_INSTRUMENT_MAP is _MISSING_CONFIG_ATTR:
            _PREEXISTING_CONFIG_MODULE.__dict__.pop("MINI_INSTRUMENT_MAP", None)
        else:
            _PREEXISTING_CONFIG_MODULE.__dict__["MINI_INSTRUMENT_MAP"] = (
                _PREEXISTING_MINI_INSTRUMENT_MAP
            )
    for name, previous in _PREEXISTING_STUB_MODULES.items():
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous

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
            "orphan_quarantined_at": None,
            "orphan_recovery_suppressed": False,
        }
        self.statements = []
        self.executions = []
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
        self.statements.append(sql)
        params = params or {}
        self.executions.append((sql, dict(params)))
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
            if params.get("clear_close_intent"):
                self.strategy["orphan_quarantined_at"] = None
                self.strategy["orphan_recovery_suppressed"] = False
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
            matches = bool(
                row and row["closed_at"] and self.verify
                and self.strategy["current_position"] == 0
                and self.strategy["daily_pnl"] == params["dpnl"]
                and self.strategy["total_pnl"] == params["tpnl"]
                and self.strategy["last_trade_date"] == params["ltd"]
            )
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
    ex._send_telegram = AsyncMock(return_value=True)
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
    monkeypatch.setattr(ex_mod, "record_fire", lambda *_args, **_kwargs: None)
    async def no_sleep(_):
        return None
    monkeypatch.setattr(ex_mod.asyncio, "sleep", no_sleep)

    async def reconcile_and_flush_test_pages():
        await ex._reconcile_positions()
        # Production deliberately does not await page transport. Tests join
        # retained tasks explicitly so they verify delivery, not scheduling.
        pending = tuple(getattr(ex, "_ambiguous_reconcile_page_tasks", ()))
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(reconcile_and_flush_test_pages())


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


def test_reconcile_full_snapshot_duplicate_root_pages_and_preserves_ledger(monkeypatch):
    strategy = _Strategy(position=2)
    ledger = _Ledger(rows=[_open_row()])
    duplicates = [
        SimpleNamespace(account_name="SimCT-test", instrument="MES SEP26", net_pos=2, avg_price=100.0),
        SimpleNamespace(account_name="SimCT-test", instrument="MES DEC26", net_pos=2, avg_price=101.0),
    ]

    class _FullSnapshotTrader:
        async def get_positions(self, account_name=None, raise_on_degraded=False):
            assert account_name is None
            assert raise_on_degraded is True
            return duplicates

    ex = _executor(strategy, _FullSnapshotTrader())
    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 2
    assert strategy.daily_pnl == strategy.total_pnl == 0.0
    assert ledger.rows[0]["closed_at"] is None
    assert ledger.position_updates == ledger.strategy_updates == 0
    ex._send_telegram.assert_awaited_once()
    assert "Stage: full_snapshot" in ex._send_telegram.await_args.args[0]
    assert "no automatic close was sent" in ex._send_telegram.await_args.args[0]


def test_ambiguous_simralph_bench_position_still_pages(monkeypatch):
    strategy = _Strategy(position=2)
    strategy.broker_account_name = "SimRalph-4"
    ledger = _Ledger(rows=[_open_row()])
    duplicates = [
        SimpleNamespace(account_name="SimRalph-4", instrument="MES SEP26", net_pos=2, avg_price=100.0),
        SimpleNamespace(account_name="SimRalph-4", instrument="MES DEC26", net_pos=2, avg_price=101.0),
    ]

    class _FullSnapshotTrader:
        async def get_positions(self, account_name=None, raise_on_degraded=False):
            assert account_name is None
            assert raise_on_degraded is True
            return duplicates

    ex = _executor(strategy, _FullSnapshotTrader())
    _run_reconcile(ex, monkeypatch, ledger)

    ex._send_telegram.assert_awaited_once()
    assert "Account: SimRalph-4" in ex._send_telegram.await_args.args[0]
    assert strategy.current_position == 2
    assert ledger.rows[0]["closed_at"] is None


@pytest.mark.parametrize("raises", [False, True])
def test_ambiguous_page_failure_releases_dedupe_for_next_cycle(monkeypatch, caplog, raises):
    strategy = _Strategy(position=2)
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "record_fire", lambda *_args, **_kwargs: None)
    ex._send_telegram = AsyncMock(
        side_effect=RuntimeError("https://api.telegram.org/botsecret-token/sendMessage") if raises else None,
        return_value=None if raises else False,
    )

    async def schedule_and_drain():
        ex._schedule_ambiguous_reconcile_positions_page(
            strategy, "MES.v.0", "full_snapshot", 2,
        )
        pending = tuple(getattr(ex, "_ambiguous_reconcile_page_tasks", ()))
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(schedule_and_drain())
    assert strategy.id not in ex._last_ambiguous_reconcile_alert_sent
    assert "secret-token" not in caplog.text

    ex._send_telegram.side_effect = None
    ex._send_telegram.return_value = True
    asyncio.run(schedule_and_drain())
    assert ex._send_telegram.await_count == 2
    assert strategy.id in ex._last_ambiguous_reconcile_alert_sent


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
        "orphan_quarantined_at": None, "orphan_recovery_suppressed": False,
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


def test_reconcile_flat_reconfirm_with_duplicate_same_root_rows_preserves_ledger(monkeypatch):
    """A second snapshot with multiple same-root rows is ambiguous, never flat."""
    strategy = _Strategy(position=2)
    ledger = _Ledger(rows=[_open_row()])
    duplicate_rows = [
        SimpleNamespace(
            account_name="SimCT-test", instrument="MES SEP26", net_pos=0, avg_price=100.0,
        ),
        SimpleNamespace(
            account_name="SimCT-test", instrument="MES DEC26", net_pos=2, avg_price=101.0,
        ),
    ]
    ex = _executor(strategy, _Trader([[], duplicate_rows]))
    ex._lookup_native_exit_fill_for_open_position = lambda *_args, **_kwargs: 105.0

    _run_reconcile(ex, monkeypatch, ledger)

    assert strategy.current_position == 2
    assert strategy.daily_pnl == strategy.total_pnl == 0.0
    assert ledger.rows[0]["closed_at"] is None
    assert ledger.position_updates == ledger.strategy_updates == 0
    ex._send_telegram.assert_awaited_once()
    assert "Stage: flat_reconfirm" in ex._send_telegram.await_args.args[0]
    assert "Matching broker rows: 2" in ex._send_telegram.await_args.args[0]

    # Repeated ambiguity for the same strategy is bounded to one page per
    # five minutes even if a later reconciliation hits the other branch.
    async def repeated_ambiguity():
        ex._schedule_ambiguous_reconcile_positions_page(
            strategy, "MES.v.0", "full_snapshot", 2,
        )
        pending = tuple(getattr(ex, "_ambiguous_reconcile_page_tasks", ()))
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(repeated_ambiguity())
    ex._send_telegram.assert_awaited_once()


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


def test_lifetime_exit_lookup_accepts_delayed_fill_but_rejects_later_activity(monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    opened_at = now - timedelta(hours=4)
    exit_time = now - timedelta(hours=2)  # older than the ordinary and old 900s windows
    fill = SimpleNamespace(
        price=101.25, quantity=1, nt_time=exit_time,
        classification="pre_session_test", instrument="MES DEC26",
        order_id="native-close-1",
    )
    event = SimpleNamespace(
        order_id="native-close-1", order_action="Sell", quantity=1,
        nt_time=exit_time, instrument="MES DEC26",
    )
    entry_event = SimpleNamespace(
        order_id="native-entry-1", order_action="Buy", quantity=1,
        nt_time=opened_at + timedelta(milliseconds=250), instrument="MES DEC26",
    )

    def resolve(later_rows, entry_events=None):
        calls = []
        db = MagicMock()

        def execute(statement, params):
            sql = " ".join(str(statement).split())
            calls.append((sql, params))
            result = MagicMock()
            if "FROM nt_executions" in sql and "SELECT nt_time, instrument" not in sql:
                result.fetchall.return_value = [fill]
            elif "FROM nt_order_events" in sql:
                if params["order_id"] == "native-close-1":
                    result.fetchall.return_value = [event]
                else:
                    result.fetchall.return_value = list(entry_events or [])
            elif "SELECT nt_time, instrument, side" in sql:
                result.fetchall.return_value = later_rows
            else:
                pytest.fail(f"unexpected SQL in closure proof: {sql}")
            return result

        db.execute.side_effect = execute
        context = MagicMock()
        context.__enter__.return_value = db
        context.__exit__.return_value = False
        monkeypatch.setattr(ex_mod, "get_db", lambda: context)
        ex = StrategyExecutor.__new__(StrategyExecutor)
        ex._exit_attribution_collisions = set()
        price = ex._lookup_broker_exit_fill_price(
            "SimCT-test", "MES", 1, not_before=opened_at,
            max_lookback_seconds=None,
            expected_entry_price=100.0,
        )
        return price, calls

    original_entry = SimpleNamespace(
        nt_time=opened_at + timedelta(milliseconds=250), instrument="MES DEC26", side="Long",
        price=100.0, quantity=1, order_id="native-entry-1",
    )
    price, calls = resolve([original_entry], [entry_event])
    assert price == 101.25
    assert calls[0][1]["start_t"] == opened_at
    assert calls[0][1]["start_t"] < exit_time - timedelta(seconds=900)
    lifetime_query = next(params for sql, params in calls if "SELECT nt_time, instrument, side, price, quantity, order_id" in sql)
    assert lifetime_query["position_opened_at"] == opened_at - timedelta(seconds=2)
    entry_event_query = next(
        (sql, params) for sql, params in calls
        if "FROM nt_order_events" in sql and params["order_id"] == "native-entry-1"
    )
    assert entry_event_query[1]["account"] == "simct-test"
    assert "LOWER(BTRIM(account)) = LOWER(:account)" in entry_event_query[0]
    assert "order_id = :order_id" in entry_event_query[0]

    # The timestamp tolerance alone is insufficient: without the independently
    # matched account/root/order/action/quantity Filled event, refuse the proof.
    price, _calls = resolve([original_entry], [])
    assert price == 0.0
    wrong_entry_evidence = SimpleNamespace(
        order_id="native-entry-1", order_action="Buy", quantity=2,
        nt_time=entry_event.nt_time, instrument="MES DEC26",
    )
    price, _calls = resolve([original_entry], [wrong_entry_evidence])
    assert price == 0.0
    wrong_root_evidence = SimpleNamespace(
        order_id="native-entry-1", order_action="Buy", quantity=1,
        nt_time=entry_event.nt_time, instrument="MNQ DEC26",
    )
    price, _calls = resolve([original_entry], [wrong_root_evidence])
    assert price == 0.0

    later_fill = SimpleNamespace(
        nt_time=now - timedelta(minutes=10), instrument="MES DEC26", side="Long",
    )
    price, calls = resolve([later_fill])
    assert price == 0.0
    assert "nt_time >= :position_opened_at" in calls[-1][0]

    intervening_entry = SimpleNamespace(
        nt_time=now - timedelta(hours=3), instrument="MES DEC26", side="Long",
    )
    price, _calls = resolve([intervening_entry])
    assert price == 0.0


def test_native_reconcile_uses_position_lifetime_not_900_second_cap(monkeypatch):
    from datetime import datetime, timedelta, timezone

    opened_at = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(tzinfo=None)
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        id=21682, quantity=1, opened_at=opened_at, avg_entry_price=100.0,
        effective_account="SimCT-test", contract_symbol="MESU26",
    )
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(ex_mod, "get_db", lambda: context)
    ex = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(id=7, current_position=1, broker_account_name="SimCT-test")
    received = {}

    def lookup(account, symbol, quantity, **kwargs):
        received.update(account=account, symbol=symbol, quantity=quantity, **kwargs)
        return 100.0

    ex._lookup_broker_exit_fill_price = lookup
    assert ex._lookup_native_exit_fill_for_open_position(strategy, "MES.v.0") == 100.0
    assert received["not_before"] == opened_at
    assert received["max_lookback_seconds"] is None
    assert received["expected_entry_price"] == 100.0
    assert received["expected_strategy_id"] == strategy.id
    assert "avg_entry_price" in str(db.execute.call_args.args[0])
    assert received["symbol"] == "MES"


@pytest.mark.parametrize(
    "position_account,position_instrument,strategy_account,instrument",
    [
        ("", "MESU26", "SimCT-test", "MES.v.0"),
        ("   ", "MESU26", "SimCT-test", "MES.v.0"),
        ("SimCT-other", "MESU26", "SimCT-test", "MES.v.0"),
        ("SimCT-test", "", "SimCT-test", "MES.v.0"),
        ("SimCT-test", "MNQU26", "SimCT-test", "MES.v.0"),
    ],
)
def test_native_reconcile_requires_position_account_and_contract_identity(
    monkeypatch, position_account, position_instrument, strategy_account, instrument,
):
    from datetime import datetime, timezone

    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=datetime.now(timezone.utc), avg_entry_price=100.0,
        effective_account=position_account, contract_symbol=position_instrument,
    )
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(ex_mod, "get_db", lambda: context)
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._lookup_broker_exit_fill_price = MagicMock(return_value=101.0)
    strategy = SimpleNamespace(id=7, current_position=1, broker_account_name=strategy_account)

    assert ex._lookup_native_exit_fill_for_open_position(strategy, instrument) == 0.0
    ex._lookup_broker_exit_fill_price.assert_not_called()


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


def test_daily_reset_refuses_stale_strategy_state(monkeypatch):
    today = date(2026, 9, 28)
    strategy = _Strategy(position=2)
    strategy.daily_pnl = -10.0
    ex = _executor(strategy, _Trader([]))
    ex.risk = SimpleNamespace(reset_daily=MagicMock())

    class StaleLedger:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, _params):
            if "GROUP BY live_strategy_id" in str(statement):
                return _Result(rows=[])
            if "SELECT current_position, total_pnl, daily_pnl" in str(statement):
                return _Result(row=None)
            if "SELECT COALESCE(SUM(realized_pnl)" in str(statement):
                return _Result(row=SimpleNamespace(daily_pnl=0.0, closed_count=0))
            assert "current_position = :old_position" in str(statement)
            return _Result(rowcount=0)

    monkeypatch.setattr(ex_mod, "get_db", StaleLedger)
    with pytest.raises(RuntimeError, match="disappeared"):
        ex._reset_daily_state(today)

    assert strategy.current_position == 2
    assert strategy.daily_pnl == -10.0
    ex.risk.reset_daily.assert_not_called()


def test_daily_reset_reloads_concurrent_state_and_retries_cas_once(monkeypatch):
    today = date(2026, 9, 28)
    strategy = _Strategy(position=2)
    strategy.daily_pnl = -10.0
    ex = _executor(strategy, _Trader([]))
    ex.risk = SimpleNamespace(reset_daily=MagicMock())
    reset_params = []

    class ConcurrentLedger:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, params):
            sql = str(statement)
            if "GROUP BY live_strategy_id" in sql:
                return _Result(rows=[])
            if "SELECT COALESCE(SUM(realized_pnl)" in sql:
                return _Result(row=SimpleNamespace(daily_pnl=-40.0, closed_count=1))
            if "SELECT current_position, total_pnl, daily_pnl" in sql:
                return _Result(row=SimpleNamespace(
                    current_position=0, total_pnl=-800.0, daily_pnl=-370.0,
                    last_trade_date=date(2026, 9, 27),
                ))
            reset_params.append(dict(params))
            return _Result(rowcount=0 if len(reset_params) == 1 else 1)

    monkeypatch.setattr(ex_mod, "get_db", ConcurrentLedger)
    ex._reset_daily_state(today)

    assert len(reset_params) == 2
    assert reset_params[0]["old_position"] == 2
    assert reset_params[1]["old_position"] == 0
    assert reset_params[1]["old_total_pnl"] == -800.0
    assert reset_params[1]["old_daily_pnl"] == -370.0
    assert reset_params[1]["daily_pnl"] == -40.0
    assert strategy.last_trade_date == today
    assert strategy.current_position == 0
    assert strategy.total_pnl == -800.0
    assert strategy.daily_pnl == -40.0
    ex.risk.reset_daily.assert_called_once_with()


def test_daily_reset_does_not_publish_refreshed_memory_if_later_cas_rolls_back(monkeypatch):
    today = date(2026, 9, 28)
    first = _Strategy(position=2)
    first.total_pnl = 12.0
    first.daily_pnl = -3.0
    second = _Strategy(position=1)
    second.id = 8
    ex = _executor(first, _Trader([]))
    ex.strategies.append(second)
    ex.risk = SimpleNamespace(reset_daily=MagicMock())
    update_calls = 0

    class RollingBackLedger:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, *_args):
            return False

        def execute(self, statement, params):
            nonlocal update_calls
            sql = str(statement)
            if "GROUP BY live_strategy_id" in sql:
                return _Result(rows=[])
            if "SELECT COALESCE(SUM(realized_pnl)" in sql:
                return _Result(row=SimpleNamespace(daily_pnl=-20.0, closed_count=1))
            if "SELECT current_position, total_pnl, daily_pnl" in sql:
                sid = params["id"]
                return _Result(row=SimpleNamespace(
                    current_position=0, total_pnl=100.0 + sid,
                    daily_pnl=-50.0, last_trade_date=date(2026, 9, 27),
                ))
            update_calls += 1
            # Strategy 7 succeeds on retry; strategy 8 fails both CAS attempts.
            if params["id"] == 7:
                return _Result(rowcount=1 if update_calls == 2 else 0)
            return _Result(rowcount=0)

    monkeypatch.setattr(ex_mod, "get_db", RollingBackLedger)
    with pytest.raises(RuntimeError, match="changed repeatedly"):
        ex._reset_daily_state(today)

    # The first update's reloaded state was never committed because the later
    # strategy CAS failed, so it must not leak into the in-memory object.
    assert first.current_position == 2
    assert first.total_pnl == 12.0
    assert first.daily_pnl == -3.0
    ex.risk.reset_daily.assert_not_called()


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


def test_close_position_preserves_latch_when_verified_token_is_from_another_attempt(monkeypatch):
    strategy = _Strategy(position=2)
    strategy.orphan_quarantined_at = "claim-time"
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = "current-claim"
    strategy._close_intent_verified_claimed_at = "stale-prior-claim"
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ledger.strategy["orphan_quarantined_at"] = "claim-time"
    ledger.strategy["orphan_recovery_suppressed"] = True
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(strategy, 0.0, _EXIT_KIND_FLATTEN) is True

    assert strategy.current_position == 0
    assert strategy.orphan_quarantined_at == "claim-time"
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True
    assert strategy._close_intent_claimed_at == "current-claim"
    strategy_update = next(sql for sql in ledger.statements if "SET current_position = 0" in sql)
    assert "orphan_recovery_suppressed = CASE" in strategy_update
    assert "orphan_quarantined_at = CASE" in strategy_update
    assert ledger.strategy["orphan_recovery_suppressed"] is True
    assert ledger.strategy["orphan_quarantined_at"] == "claim-time"
    update_params = next(
        params for sql, params in ledger.executions if "SET current_position = 0" in sql
    )
    assert update_params["clear_close_intent"] is False


def test_verified_closeposition_receipt_clears_only_its_latch(monkeypatch):
    strategy = _Strategy(position=2)
    claim_time = date(2026, 9, 28)
    strategy.orphan_quarantined_at = claim_time
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim_time
    strategy._close_intent_verified_claimed_at = claim_time
    strategy._session_close_verified_exit_price = 104.0
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ledger.strategy["orphan_quarantined_at"] = claim_time
    ledger.strategy["orphan_recovery_suppressed"] = True
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(
        strategy, 104.0, _EXIT_KIND_FLATTEN, verified_exit_fill_price=104.0,
    ) is True

    assert strategy.current_position == 0
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert not hasattr(strategy, "_session_close_recovery_suppressed")
    assert ledger.strategy["orphan_quarantined_at"] is None
    assert ledger.strategy["orphan_recovery_suppressed"] is False
    assert not hasattr(strategy, "_close_intent_claimed_at")
    strategy_update = next(sql for sql in ledger.statements if "SET current_position = 0" in sql)
    assert "orphan_quarantined_at = :close_intent_claimed_at" in strategy_update
    update_params = next(
        params for sql, params in ledger.executions if "SET current_position = 0" in sql
    )
    assert update_params["clear_close_intent"] is True
    assert update_params["close_intent_claimed_at"] == claim_time
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None


def test_close_intent_proof_is_consumed_when_fill_price_does_not_match(monkeypatch):
    exit_kind = _EXIT_KIND_FLATTEN
    booked_price = 104.25
    strategy = _Strategy(position=2)
    claim_time = date(2026, 9, 28)
    strategy.orphan_quarantined_at = claim_time
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim_time
    strategy._close_intent_verified_claimed_at = claim_time
    strategy._session_close_verified_exit_price = 104.0
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ledger.strategy["orphan_quarantined_at"] = claim_time
    ledger.strategy["orphan_recovery_suppressed"] = True
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (booked_price, "broker")

    assert ex._close_position(
        strategy, booked_price, exit_kind, verified_exit_fill_price=booked_price,
    ) is True

    assert strategy.orphan_recovery_suppressed is True
    assert strategy.orphan_quarantined_at == claim_time
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None


def test_verified_close_intent_receipt_clears_when_async_fill_poll_books_bracket_exit(
    monkeypatch,
):
    strategy = _Strategy(position=2)
    claim_time = date(2026, 9, 28)
    strategy.orphan_quarantined_at = claim_time
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim_time
    # Set only after `_flatten_with_verify` proves the exact native fill/order,
    # strict broker-flat snapshots, and no same-account working orders.
    strategy._close_intent_verified_claimed_at = claim_time
    strategy._session_close_verified_exit_price = 104.0
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ledger.strategy["orphan_quarantined_at"] = claim_time
    ledger.strategy["orphan_recovery_suppressed"] = True
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(
        strategy, 104.0, "bracket", verified_exit_fill_price=104.0,
    ) is True

    assert strategy.current_position == 0
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert not hasattr(strategy, "_session_close_recovery_suppressed")
    assert not hasattr(strategy, "_close_intent_claimed_at")
    update_params = next(
        params for sql, params in ledger.executions if "SET current_position = 0" in sql
    )
    assert update_params["clear_close_intent"] is True
    assert update_params["close_intent_claimed_at"] == claim_time


def test_unrelated_bracket_exit_cannot_clear_ambiguous_close_latch(monkeypatch):
    strategy = _Strategy(position=2)
    claim_time = date(2026, 9, 28)
    strategy.orphan_quarantined_at = claim_time
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim_time
    # A bracket fill alone is not the strict flatten verifier receipt.
    strategy._session_close_verified_exit_price = 104.0
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()])
    ledger.strategy["orphan_quarantined_at"] = claim_time
    ledger.strategy["orphan_recovery_suppressed"] = True
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(
        strategy, 104.0, "bracket", verified_exit_fill_price=104.0,
    ) is True

    assert strategy.orphan_quarantined_at == claim_time
    assert strategy.orphan_recovery_suppressed is True
    update_params = next(
        params for sql, params in ledger.executions if "SET current_position = 0" in sql
    )
    assert update_params["clear_close_intent"] is False


def test_failed_ledger_commit_consumes_close_proof_and_keeps_latch(monkeypatch):
    strategy = _Strategy(position=2)
    claim_time = date(2026, 9, 28)
    strategy.orphan_quarantined_at = claim_time
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    strategy._close_intent_claimed_at = claim_time
    strategy._close_intent_verified_claimed_at = claim_time
    strategy._session_close_verified_exit_price = 104.0
    monkeypatch.setattr(ex_mod, "_current_et_trade_date", lambda: date(2026, 9, 28))
    ledger = _Ledger(rows=[_open_row()], strategy_rowcount=0)
    ledger.strategy["orphan_quarantined_at"] = claim_time
    ledger.strategy["orphan_recovery_suppressed"] = True
    ex = _executor(strategy, _Trader([]))
    monkeypatch.setattr(ex_mod, "get_db", lambda: ledger)
    ex._resolve_exit_fill_price = lambda *_a, **_k: (104.0, "broker")

    assert ex._close_position(
        strategy, 104.0, _EXIT_KIND_FLATTEN, verified_exit_fill_price=104.0,
    ) is False

    assert strategy.current_position == 2
    assert strategy.orphan_recovery_suppressed is True
    assert strategy.orphan_quarantined_at == claim_time
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None


def test_flat_snapshot_alone_cannot_clear_suppressed_close_intent(monkeypatch):
    strategy = _Strategy(position=0)
    strategy.orphan_quarantined_at = "claim-time"
    strategy.orphan_recovery_suppressed = True
    strategy._session_close_recovery_suppressed = True
    ex = _executor(strategy, _Trader([]))
    with monkeypatch.context() as patcher:
        patcher.setattr(ex_mod, "get_db_bounded", lambda **_kwargs: pytest.fail("must not clear latch"))
        assert ex._clear_close_intent_if_no_open_ledger(strategy) is False
    assert strategy.orphan_quarantined_at == "claim-time"
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True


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
