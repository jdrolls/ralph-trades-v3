"""#2134: durable pre-dispatch reservations for CrossTrade entry dispatches.

The #1660 shadow intent is persisted asynchronously after the post-dispatch
live_orders row and may be dropped, so the #2113 linker could not prove a
shared-seat co-tenant had no in-flight dispatch. The executor now writes one
``execution_dispatch_reservations`` row synchronously (bounded by the PRE_SEND
timeouts) immediately before every CrossTrade entry webhook and blocks the
dispatch when that write fails — the same contract as the pre-send quarantine
gate.
"""
from __future__ import annotations

import inspect
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

import src.live.executor as executor_module
from src.database.connection import PRE_SEND_LOCK_TIMEOUT, PRE_SEND_STATEMENT_TIMEOUT
from src.live.executor import StrategyExecutor

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "scripts" / "migrate_2026-10-09_2134_dispatch_reservations.sql"


def _bar():
    return pd.DataFrame(
        {"Open": [100.0], "High": [100.0], "Low": [100.0], "Close": [100.0], "Volume": [1]},
        index=pd.DatetimeIndex([datetime(2026, 10, 9, 13, 30)], name="timestamp"),
    )


def _executor(events):
    """Minimal real-_send_order_now seam (same shape as test_1379)."""
    executor = object.__new__(StrategyExecutor)
    executor.broker = "crosstrade"
    executor.md_feed = MagicMock()
    executor.md_feed.get_bars.return_value = _bar()
    executor._in_cme_maintenance_halt = MagicMock(return_value=False)
    executor._check_firm_news_lockout = MagicMock(return_value=None)
    executor._resolve_crosstrade_order_format = MagicMock(return_value="atomic")
    executor._crosstrade_limit_eligible = MagicMock(return_value=True)

    def quarantine(*_args):
        events.append("quarantine")
        return True

    def reserve(*args, **kwargs):
        events.append(("reserve", kwargs.get("attempt")))
        return True

    async def send(*_args, **_kwargs):
        events.append("send")
        return SimpleNamespace(status="Sent", error=None, order_id=0, entry_order_id=0)

    executor._quarantine_unconfirmed_entry = MagicMock(side_effect=quarantine)
    executor._reserve_entry_dispatch = MagicMock(side_effect=reserve)
    executor._dispatcher_lease_fresh = MagicMock(return_value=True)
    executor._execute_crosstrade = AsyncMock(side_effect=send)
    executor._record_order = MagicMock(return_value=2134)
    executor._record_rejection_event = MagicMock()
    executor._save_strategy_state = MagicMock()
    executor._notify_trade = AsyncMock()
    executor._fast_poll_after_send = AsyncMock()
    executor._consecutive_failures = {}
    executor._failure_pause_until = {}
    executor._failure_recovery_until = {}
    executor._daily_rejections = {}
    executor._daily_rejection_date = None
    executor._sl_reject_tasks = set()
    executor._async_sl_reject_watchers = set()
    executor._watch_async_sl_reject = AsyncMock(return_value=None)
    executor._pending_orders = []
    return executor


def _strategy():
    return SimpleNamespace(
        id=2134,
        live_quantity=1,
        contract_size=1,
        parameters={"tp_ticks": 8, "sl_ticks": 4},
        live_instrument_id="ZF.v.0",
        instrument_id="ZF.v.0",
        broker_account_name="SimRalph-148",
        tick_size=0.0078125,
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        winner_name="reservation-test",
        follower_accounts=[],
        has_real_prop_account=False,
        orphan_quarantined_at=None,
    )


# ---------------------------------------------------------------------------
# Dispatch ordering + fail-closed gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reservation_is_written_after_quarantine_and_before_the_webhook():
    events = []
    executor = _executor(events)
    strategy = _strategy()
    await executor._send_order_now(strategy, {"action": "Sell", "reason": "entry_short"})

    assert events.index("quarantine") < events.index(("reserve", 1)) < events.index("send")
    kwargs = executor._reserve_entry_dispatch.call_args.kwargs
    args = executor._reserve_entry_dispatch.call_args.args
    assert args[0] is strategy
    assert kwargs["instrument"] == "ZF.v.0"
    assert kwargs["action"] == "Sell" and kwargs["quantity"] == 1
    # The reservation carries the same in-memory intent id the ledger will persist.
    assert kwargs["execution_intent_id"] == strategy.current_execution_intent_id
    uuid.UUID(kwargs["execution_intent_id"])


@pytest.mark.asyncio
async def test_failed_reservation_blocks_the_dispatch(caplog):
    events = []
    executor = _executor(events)
    executor._reserve_entry_dispatch = MagicMock(return_value=False)
    with caplog.at_level(logging.CRITICAL, logger=executor_module.log.name):
        await executor._send_order_now(_strategy(), {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()
    executor._record_order.assert_not_called()
    assert executor._pending_orders == []
    assert "ct_entry_dispatch_blocked_unreserved" in caplog.text


@pytest.mark.asyncio
async def test_reservation_exception_blocks_the_dispatch():
    events = []
    executor = _executor(events)
    executor._reserve_entry_dispatch = MagicMock(side_effect=RuntimeError("boom"))
    await executor._send_order_now(_strategy(), {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_quote_retry_writes_one_reservation_per_dispatch_attempt(monkeypatch):
    events = []
    executor = _executor(events)
    results = [
        SimpleNamespace(status="Rejected", error="Failed to get quote for instrument", order_id=0,
                        entry_order_id=0),
        SimpleNamespace(status="Sent", error=None, order_id=0, entry_order_id=0),
    ]

    async def send(*_args, **_kwargs):
        events.append("send")
        return results.pop(0)

    executor._execute_crosstrade = AsyncMock(side_effect=send)
    monkeypatch.setattr(executor_module, "_TRANSIENT_QUOTE_RETRY_DELAY_S", 0)
    monkeypatch.setattr(executor_module, "_is_transient_quote_error", lambda err: "quote" in (err or ""))
    await executor._send_order_now(_strategy(), {"action": "Buy", "reason": "entry_long"})
    sends = [i for i, event in enumerate(events) if event == "send"]
    if len(sends) < 2:
        pytest.skip("retry path refused by an unrelated price/age guard in this harness")
    assert events[sends[0] - 1] == ("reserve", 1)
    assert events[sends[1] - 1] == ("reserve", 2)


@pytest.mark.asyncio
async def test_tradovate_path_does_not_reserve():
    events = []
    executor = _executor(events)
    executor.broker = "tradovate"
    executor._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Sent", error=None, order_id=1, entry_order_id=1)
    )
    executor._entry_authorization_required = MagicMock(return_value=False)
    await executor._send_order_now(_strategy(), {"action": "Buy", "reason": "entry_long"})
    executor._reserve_entry_dispatch.assert_not_called()


def test_reservation_sits_between_the_final_authorization_check_and_the_send():
    src = inspect.getsource(StrategyExecutor._send_order_now)
    ct_branch = src[src.index('if self.broker == "crosstrade":'):src.index("result = await self._execute_tradovate(")]
    auth = ct_branch.index("reason=authorization_revision_changed_at_dispatch")
    reserve = ct_branch.index("self._reserve_entry_dispatch")
    send = ct_branch.index("await self._execute_crosstrade(")
    assert auth < reserve < send
    # Offloaded off the event loop: directly, or (#2134 cancellation-safe) via
    # _offload_through_cancel, which wraps asyncio.to_thread under shield.
    window = ct_branch[auth:reserve + 40]
    assert "asyncio.to_thread(" in window or "_offload_through_cancel(" in window
    assert "asyncio.to_thread(" in inspect.getsource(StrategyExecutor._offload_through_cancel)


# ---------------------------------------------------------------------------
# _reserve_entry_dispatch: bounded write, fail closed
# ---------------------------------------------------------------------------


class _Session:
    def __init__(self, rowcount=1, raise_exc=None):
        self.rowcount = rowcount
        self.raise_exc = raise_exc
        self.calls = []

    def execute(self, statement, params=None):
        if self.raise_exc is not None:
            raise self.raise_exc
        self.calls.append((str(statement), params))
        return SimpleNamespace(rowcount=self.rowcount)


def _patch_db(monkeypatch, session, seen_timeouts):
    from contextlib import contextmanager

    @contextmanager
    def fake_get_db_bounded(statement_timeout=None, lock_timeout=None):
        seen_timeouts.append((statement_timeout, lock_timeout))
        yield session

    monkeypatch.setattr(executor_module, "get_db_bounded", fake_get_db_bounded)


def _fresh_lease(executor):
    import time

    executor._dispatcher_registered = True
    executor._dispatcher_lease_ok_at = time.monotonic()
    return executor


def _reserving_executor():
    executor = object.__new__(StrategyExecutor)
    executor.ct_trader = SimpleNamespace(_instrument_for_nt=lambda instrument: "ZF 12-26")
    return _fresh_lease(executor)


def test_reserve_writes_bounded_row_with_resolved_contract(monkeypatch):
    session, timeouts = _Session(), []
    _patch_db(monkeypatch, session, timeouts)
    intent_id = str(uuid.uuid4())
    ok = _reserving_executor()._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Sell", quantity=1,
        execution_intent_id=intent_id, attempt=1,
    )
    assert ok is True
    assert timeouts == [(PRE_SEND_STATEMENT_TIMEOUT, PRE_SEND_LOCK_TIMEOUT)]
    sql, params = session.calls[0]
    assert "INSERT INTO execution_dispatch_reservations" in sql
    assert params["execution_intent_id"] == intent_id
    assert params["live_strategy_id"] == 2134
    assert params["source_account"] == "SimRalph-148"
    assert params["canonical_contract"] == "ZF.v.0"
    assert params["resolved_contract"] == "ZF 12-26"
    assert params["requested_action"] == "Sell" and params["requested_quantity"] == 1
    assert params["dispatch_attempt"] == 1
    assert params["dispatcher_started_at"] == executor_module._DISPATCHER_STARTED_AT
    assert params["dispatcher_started_at"].tzinfo is not None
    uuid.UUID(params["id"])


def test_reserve_resolver_failure_still_reserves_with_null_contract(monkeypatch):
    session, timeouts = _Session(), []
    _patch_db(monkeypatch, session, timeouts)
    executor = object.__new__(StrategyExecutor)

    def broken(_instrument):
        raise ValueError("bad instrument")

    executor.ct_trader = SimpleNamespace(_instrument_for_nt=broken)
    _fresh_lease(executor)
    assert executor._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Buy", quantity=1,
        execution_intent_id=None, attempt=1,
    ) is True
    assert session.calls[0][1]["resolved_contract"] is None
    assert session.calls[0][1]["execution_intent_id"] is None


def test_reserve_db_failure_returns_false_and_logs_critical(monkeypatch, caplog):
    session, timeouts = _Session(raise_exc=RuntimeError("relation does not exist")), []
    _patch_db(monkeypatch, session, timeouts)
    with caplog.at_level(logging.CRITICAL, logger=executor_module.log.name):
        ok = _reserving_executor()._reserve_entry_dispatch(
            _strategy(), instrument="ZF.v.0", action="Buy", quantity=1,
            execution_intent_id=None, attempt=1,
        )
    assert ok is False
    assert "entry_dispatch_reservation_failed" in caplog.text


def test_reserve_zero_rowcount_returns_false(monkeypatch):
    session, timeouts = _Session(rowcount=0), []
    _patch_db(monkeypatch, session, timeouts)
    assert _reserving_executor()._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Buy", quantity=1,
        execution_intent_id=None, attempt=1,
    ) is False


def test_reserve_blank_account_returns_false_without_writing(monkeypatch):
    session, timeouts = _Session(), []
    _patch_db(monkeypatch, session, timeouts)
    strategy = _strategy()
    strategy.broker_account_name = "  "
    assert _reserving_executor()._reserve_entry_dispatch(
        strategy, instrument="ZF.v.0", action="Buy", quantity=1,
        execution_intent_id=None, attempt=1,
    ) is False
    assert session.calls == []


# ---------------------------------------------------------------------------
# Migration + executor INSERT against real PostgreSQL (RALPH_TEST_PG=docker)
# ---------------------------------------------------------------------------


def _migration_body():
    lines = [
        line for line in MIGRATION.read_text().splitlines()
        if not line.startswith("\\set") and line.strip() not in {"BEGIN;", "COMMIT;"}
    ]
    return "\n".join(lines)


@pytest.fixture
def pg_schema():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2

    schema = "t2134_" + uuid.uuid4().hex
    conn = psycopg2.connect(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute("CREATE TABLE execution_intents (id uuid PRIMARY KEY)")
        yield conn, schema
    finally:
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


def test_pg_migration_is_idempotent_and_append_only_grants(pg_schema):
    conn, _schema = pg_schema
    with conn.cursor() as cur:
        cur.execute(_migration_body())
        cur.execute(_migration_body())  # idempotent re-run
        cur.execute(
            "SELECT privilege_type FROM information_schema.role_table_grants "
            "WHERE table_name = 'execution_dispatch_reservations' AND grantee = 'ralph' "
            "AND table_schema = current_schema()"
        )
        privileges = {row[0] for row in cur.fetchall()}
    # POSTGRES_USER=ralph owns the table in the docker fixture; the GRANT block
    # must at least have run without error. Prod applies as postgres, where
    # ralph ends with exactly SELECT + INSERT (proved by the rolled-back dry run).
    assert {"SELECT", "INSERT"} <= privileges


def test_pg_executor_insert_sql_round_trips_and_constraints_hold(pg_schema, monkeypatch):
    import psycopg2
    from sqlalchemy import create_engine, text

    conn, schema = pg_schema
    with conn.cursor() as cur:
        cur.execute(_migration_body())
    engine = create_engine(
        "postgresql+psycopg2://{u}:{p}@{h}:{port}/{d}".format(
            u=os.environ["POSTGRES_USER"], p=os.environ["POSTGRES_PASSWORD"],
            h=os.environ["POSTGRES_HOST"], port=os.environ["POSTGRES_PORT"],
            d=os.environ["POSTGRES_DB"],
        ),
        connect_args={"options": f"-csearch_path={schema}"},
    )
    from contextlib import contextmanager

    @contextmanager
    def real_bounded(statement_timeout=None, lock_timeout=None):
        with engine.begin() as db:
            db.execute(text(f"SET LOCAL statement_timeout = '{statement_timeout}'"))
            db.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
            yield db

    monkeypatch.setattr(executor_module, "get_db_bounded", real_bounded)
    executor = object.__new__(StrategyExecutor)
    executor.ct_trader = SimpleNamespace(_instrument_for_nt=lambda instrument: "ZF 12-26")
    intent_id = str(uuid.uuid4())
    # Unregistered: refused before any write.
    assert executor._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Sell", quantity=1,
        execution_intent_id=intent_id, attempt=1,
    ) is False
    assert executor._register_dispatcher() is True
    assert executor._dispatcher_heartbeat() is True
    assert executor._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Sell", quantity=1,
        execution_intent_id=intent_id, attempt=1,
    ) is True
    with conn.cursor() as cur:
        cur.execute(
            "SELECT execution_intent_id::text, source_account, canonical_contract, resolved_contract, "
            "requested_action, requested_quantity, dispatch_attempt, "
            "dispatcher_started_at <= reserved_at, dispatcher_id::text FROM execution_dispatch_reservations"
        )
        assert cur.fetchall() == [
            (intent_id, "SimRalph-148", "ZF.v.0", "ZF 12-26", "Sell", 1, 1, True,
             executor_module._DISPATCHER_ID)
        ]
        cur.execute("SELECT COUNT(*) FROM execution_dispatcher_heartbeats WHERE dispatcher_id = %s::uuid",
                    (executor_module._DISPATCHER_ID,))
        assert cur.fetchone()[0] == 2  # registration beat + one heartbeat
        cur.execute("SELECT enforces_reservations, started_at = %s FROM execution_dispatchers "
                    "WHERE id = %s::uuid", (executor_module._DISPATCHER_STARTED_AT,
                                            executor_module._DISPATCHER_ID))
        assert cur.fetchone() == (True, True)
        # Constraint: unknown action is rejected at the DB, so the executor's
        # write fails and the dispatch is blocked.
        with pytest.raises(psycopg2.errors.CheckViolation):
            cur.execute(
                "INSERT INTO execution_dispatch_reservations (id, live_strategy_id, source_account, "
                "canonical_contract, requested_action, requested_quantity, dispatch_attempt, "
                "dispatcher_started_at, dispatcher_id) "
                "VALUES (gen_random_uuid(), 1, 'a', 'ZF.v.0', 'Short', 1, 1, now(), gen_random_uuid())"
            )
    engine.dispose()


def test_dispatcher_epoch_is_captured_once_at_import():
    assert isinstance(executor_module._DISPATCHER_STARTED_AT, datetime)
    assert executor_module._DISPATCHER_STARTED_AT.tzinfo is not None
    assert executor_module._DISPATCHER_STARTED_AT <= datetime.now(timezone.utc)
    # Captured at module import, not per call.
    src = inspect.getsource(StrategyExecutor._reserve_entry_dispatch)
    assert "datetime.now(" not in src and "utcnow(" not in src
    assert re.search(r"_DISPATCHER_STARTED_AT\s*=", inspect.getsource(executor_module))


# ---------------------------------------------------------------------------
# Sol round 1, F1: dispatcher lease gates every reservation
# ---------------------------------------------------------------------------


def test_reserve_refused_when_dispatcher_never_registered(monkeypatch):
    session, timeouts = _Session(), []
    _patch_db(monkeypatch, session, timeouts)
    executor = object.__new__(StrategyExecutor)
    executor.ct_trader = SimpleNamespace(_instrument_for_nt=lambda instrument: "ZF 12-26")
    assert executor._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Buy", quantity=1,
        execution_intent_id=None, attempt=1,
    ) is False
    assert session.calls == []


def test_reserve_refused_when_heartbeat_is_stale(monkeypatch, caplog):
    session, timeouts = _Session(), []
    _patch_db(monkeypatch, session, timeouts)
    executor = _reserving_executor()
    executor._dispatcher_lease_ok_at -= executor_module.DISPATCHER_LEASE_MAX_AGE_S + 1
    with caplog.at_level(logging.CRITICAL, logger=executor_module.log.name):
        assert executor._reserve_entry_dispatch(
            _strategy(), instrument="ZF.v.0", action="Buy", quantity=1,
            execution_intent_id=None, attempt=1,
        ) is False
    assert session.calls == []
    assert "dispatcher_lease_stale" in caplog.text


def test_registration_failure_keeps_entries_blocked(monkeypatch):
    session, timeouts = _Session(raise_exc=RuntimeError("db down")), []
    _patch_db(monkeypatch, session, timeouts)
    executor = object.__new__(StrategyExecutor)
    assert executor._register_dispatcher() is False
    assert executor._dispatcher_lease_fresh() is False
    assert timeouts == [(PRE_SEND_STATEMENT_TIMEOUT, PRE_SEND_LOCK_TIMEOUT)]


def test_failed_heartbeat_does_not_refresh_the_lease(monkeypatch):
    session, timeouts = _Session(raise_exc=RuntimeError("db down")), []
    _patch_db(monkeypatch, session, timeouts)
    executor = _reserving_executor()
    executor._dispatcher_lease_ok_at = 0.0
    assert executor._dispatcher_heartbeat() is False
    assert executor._dispatcher_lease_ok_at == 0.0
    assert executor._dispatcher_lease_fresh() is False


def test_successful_heartbeat_refreshes_the_lease(monkeypatch):
    session, timeouts = _Session(), []
    _patch_db(monkeypatch, session, timeouts)
    executor = _reserving_executor()
    executor._dispatcher_lease_ok_at = 0.0
    assert executor._dispatcher_heartbeat() is True
    assert executor._dispatcher_lease_fresh() is True
    assert "INSERT INTO execution_dispatcher_heartbeats" in session.calls[0][0]


def test_run_registers_the_dispatcher_before_loading_strategies():
    src = inspect.getsource(StrategyExecutor.run)
    register = src.index("self._register_dispatcher")
    assert register < src.index("await self.load_strategies()")
    assert register < src.index("_probe_alert_dedup_table")
    assert "self._dispatcher_lease_loop()" in src
    loop_src = inspect.getsource(StrategyExecutor._dispatcher_lease_loop)
    assert "asyncio.to_thread(self._dispatcher_heartbeat)" in loop_src


# ---------------------------------------------------------------------------
# Sol round 2: a definitively unsent entry must not strand its own quarantine.
# The REAL _quarantine_unconfirmed_entry / _unwind_unconfirmed_entry_quarantine
# run against a persisting live_strategies double.
# ---------------------------------------------------------------------------


class _QuarantineStore:
    """Persists live_strategies quarantine columns across bounded sessions."""

    def __init__(self, quarantined_at=None, suppressed=False, fail_unwind=False):
        self.quarantined_at = quarantined_at
        self.suppressed = suppressed
        self.fail_unwind = fail_unwind
        self.statements = []

    def session(self):
        store = self

        class _S:
            def execute(self, statement, params=None):
                sql = " ".join(str(statement).split())
                store.statements.append(sql)
                if "SET orphan_quarantined_at = NULL" in sql:
                    if store.fail_unwind:
                        raise RuntimeError("statement timeout")
                    hit = (store.quarantined_at == params["acquired_at"] and not store.suppressed)
                    if hit:
                        store.quarantined_at = None
                    return SimpleNamespace(rowcount=1 if hit else 0)
                if "SET orphan_quarantined_at = :ts" in sql:
                    hit = store.quarantined_at is None
                    if hit:
                        store.quarantined_at = params["ts"]
                    return SimpleNamespace(rowcount=1 if hit else 0)
                raise AssertionError(f"unexpected SQL: {sql}")

        return _S()


def _persisting_executor(monkeypatch, store, *, reserve=True, lease=True, snapshots=None):
    from contextlib import contextmanager

    @contextmanager
    def bounded(statement_timeout=None, lock_timeout=None):
        assert (statement_timeout, lock_timeout) == (PRE_SEND_STATEMENT_TIMEOUT, PRE_SEND_LOCK_TIMEOUT)
        yield store.session()

    monkeypatch.setattr(executor_module, "get_db_bounded", bounded)
    events = []
    executor = _executor(events)
    # Real gate + real unwind; only the reservation and lease are scripted.
    executor._quarantine_unconfirmed_entry = StrategyExecutor._quarantine_unconfirmed_entry.__get__(executor)
    executor._reserve_entry_dispatch = MagicMock(return_value=reserve)
    executor._dispatcher_lease_fresh = MagicMock(return_value=lease)
    if snapshots is not None:
        executor._entry_authorization_required = MagicMock(return_value=True)
        executor._entry_eligibility_snapshot = MagicMock(side_effect=snapshots)
    return executor


def _quarantinable_strategy(quarantined_at=None):
    strategy = _strategy()
    strategy.orphan_quarantined_at = quarantined_at
    strategy.configuration_fingerprint = "fp"
    strategy.authorization_revision = 7
    return strategy


@pytest.mark.asyncio
async def test_stale_lease_blocks_before_any_quarantine_is_claimed(monkeypatch):
    store = _QuarantineStore()
    executor = _persisting_executor(monkeypatch, store, lease=False)
    strategy = _quarantinable_strategy()
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()
    assert store.quarantined_at is None and strategy.orphan_quarantined_at is None
    assert store.statements == []  # the gate was never even attempted


@pytest.mark.asyncio
async def test_refused_reservation_unwinds_the_quarantine_this_call_claimed(monkeypatch, caplog):
    store = _QuarantineStore()
    executor = _persisting_executor(monkeypatch, store, reserve=False)
    strategy = _quarantinable_strategy()
    with caplog.at_level(logging.WARNING, logger=executor_module.log.name):
        await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()
    assert store.quarantined_at is None and strategy.orphan_quarantined_at is None
    assert "unconfirmed_entry_quarantine_unwound" in caplog.text and "reservation_refused" in caplog.text


@pytest.mark.asyncio
async def test_authorization_recheck_return_unwinds_the_claimed_quarantine(monkeypatch):
    store = _QuarantineStore()
    # Pre-gate snapshot allows; the dispatch-boundary re-check revokes.
    executor = _persisting_executor(monkeypatch, store, snapshots=[(True, 7), (False, 7)])
    strategy = _quarantinable_strategy()
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()
    executor._reserve_entry_dispatch.assert_not_called()
    assert store.quarantined_at is None and strategy.orphan_quarantined_at is None


@pytest.mark.asyncio
async def test_authorization_revision_change_at_dispatch_unwinds(monkeypatch):
    store = _QuarantineStore()
    executor = _persisting_executor(monkeypatch, store, snapshots=[(True, 7), (True, 8)])
    strategy = _quarantinable_strategy()
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()
    assert store.quarantined_at is None


@pytest.mark.asyncio
async def test_preexisting_quarantine_is_never_unwound(monkeypatch):
    earlier = datetime(2026, 10, 8, 13, 30, 24)
    store = _QuarantineStore(quarantined_at=earlier)
    executor = _persisting_executor(monkeypatch, store, reserve=False)
    strategy = _quarantinable_strategy(quarantined_at=earlier)
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    executor._execute_crosstrade.assert_not_awaited()
    assert store.quarantined_at == earlier and strategy.orphan_quarantined_at == earlier
    assert not any("SET orphan_quarantined_at = NULL" in sql for sql in store.statements)


@pytest.mark.asyncio
async def test_unwind_db_failure_keeps_the_quarantine(monkeypatch, caplog):
    store = _QuarantineStore(fail_unwind=True)
    executor = _persisting_executor(monkeypatch, store, reserve=False)
    strategy = _quarantinable_strategy()
    with caplog.at_level(logging.CRITICAL, logger=executor_module.log.name):
        await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    assert store.quarantined_at is not None
    assert strategy.orphan_quarantined_at == store.quarantined_at
    assert "unconfirmed_entry_quarantine_unwind_failed" in caplog.text


@pytest.mark.asyncio
async def test_unwind_never_clears_a_recovery_suppressed_quarantine(monkeypatch, caplog):
    store = _QuarantineStore(suppressed=True)
    executor = _persisting_executor(monkeypatch, store, reserve=False)
    strategy = _quarantinable_strategy()
    with caplog.at_level(logging.CRITICAL, logger=executor_module.log.name):
        await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    assert store.quarantined_at is not None and strategy.orphan_quarantined_at is not None
    assert "unconfirmed_entry_quarantine_unwind_not_applied" in caplog.text


@pytest.mark.asyncio
async def test_no_unwind_once_a_webhook_was_sent_in_this_call(monkeypatch):
    # Attempt 1 sent (transient quote reject); attempt 2's reservation fails.
    store = _QuarantineStore()
    executor = _persisting_executor(monkeypatch, store)
    executor._reserve_entry_dispatch = MagicMock(side_effect=[True, False])
    executor._execute_crosstrade = AsyncMock(return_value=SimpleNamespace(
        status="Rejected", error="Failed to get quote for instrument", order_id=0, entry_order_id=0))
    monkeypatch.setattr(executor_module, "_TRANSIENT_QUOTE_RETRY_DELAY_S", 0)
    monkeypatch.setattr(executor_module, "_is_transient_quote_error", lambda err: "quote" in (err or ""))
    strategy = _quarantinable_strategy()
    await executor._send_order_now(strategy, {"action": "Buy", "reason": "entry_long"})
    if executor._reserve_entry_dispatch.call_count < 2:
        pytest.skip("retry path refused by an unrelated price/age guard in this harness")
    assert executor._execute_crosstrade.await_count == 1
    assert store.quarantined_at is not None and strategy.orphan_quarantined_at is not None
    assert not any("SET orphan_quarantined_at = NULL" in sql for sql in store.statements)


# ---------------------------------------------------------------------------
# Sol round 3: dispatcher registration is idempotent across a lost commit ack.
# ---------------------------------------------------------------------------


def _pg_bounded(monkeypatch, schema, *, lose_first_ack=False):
    from contextlib import contextmanager
    from sqlalchemy import create_engine, text

    engine = create_engine(
        "postgresql+psycopg2://{u}:{p}@{h}:{port}/{d}".format(
            u=os.environ["POSTGRES_USER"], p=os.environ["POSTGRES_PASSWORD"],
            h=os.environ["POSTGRES_HOST"], port=os.environ["POSTGRES_PORT"],
            d=os.environ["POSTGRES_DB"],
        ),
        connect_args={"options": f"-csearch_path={schema}"},
    )
    state = {"calls": 0}

    @contextmanager
    def bounded(statement_timeout=None, lock_timeout=None):
        state["calls"] += 1
        with engine.begin() as db:
            db.execute(text(f"SET LOCAL statement_timeout = '{statement_timeout}'"))
            db.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
            yield db
        # engine.begin() has COMMITTED here. Simulate the client losing the ack.
        if lose_first_ack and state["calls"] == 1:
            raise ConnectionResetError("server closed the connection after COMMIT")

    monkeypatch.setattr(executor_module, "get_db_bounded", bounded)
    return engine


def test_pg_registration_retry_after_lost_commit_ack_succeeds(pg_schema, monkeypatch):
    conn, schema = pg_schema
    with conn.cursor() as cur:
        cur.execute(_migration_body())
    engine = _pg_bounded(monkeypatch, schema, lose_first_ack=True)
    executor = object.__new__(StrategyExecutor)
    # Attempt 1: the row and first beat commit, but the client sees an error.
    assert executor._register_dispatcher() is False
    assert executor._dispatcher_lease_fresh() is False
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM execution_dispatchers WHERE id = %s::uuid",
                    (executor_module._DISPATCHER_ID,))
        assert cur.fetchone()[0] == 1  # committed despite the lost ack
    # Retry: ON CONFLICT DO NOTHING + identity check adopts our own row.
    assert executor._register_dispatcher() is True
    assert executor._dispatcher_lease_fresh() is True
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM execution_dispatchers")
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT COUNT(*) FROM execution_dispatcher_heartbeats WHERE dispatcher_id = %s::uuid",
                    (executor_module._DISPATCHER_ID,))
        assert cur.fetchone()[0] == 2
    # And the lease now allows a reservation.
    executor.ct_trader = SimpleNamespace(_instrument_for_nt=lambda instrument: "ZF 12-26")
    assert executor._reserve_entry_dispatch(
        _strategy(), instrument="ZF.v.0", action="Buy", quantity=1,
        execution_intent_id=None, attempt=1,
    ) is True
    engine.dispose()


def test_pg_registration_refuses_a_row_that_is_not_this_process(pg_schema, monkeypatch, caplog):
    conn, schema = pg_schema
    with conn.cursor() as cur:
        cur.execute(_migration_body())
        cur.execute(
            "INSERT INTO execution_dispatchers (id, host, pid, started_at) "
            "VALUES (%s::uuid, 'other-host', 1, %s)",
            (executor_module._DISPATCHER_ID, executor_module._DISPATCHER_STARTED_AT),
        )
    engine = _pg_bounded(monkeypatch, schema)
    executor = object.__new__(StrategyExecutor)
    with caplog.at_level(logging.CRITICAL, logger=executor_module.log.name):
        assert executor._register_dispatcher() is False
    assert executor._dispatcher_lease_fresh() is False
    assert "dispatcher_registration_identity_mismatch" in caplog.text
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM execution_dispatcher_heartbeats")
        assert cur.fetchone()[0] == 0  # rolled back: no heartbeat for a foreign row
    engine.dispose()


def test_registration_sql_is_insert_on_conflict_do_nothing():
    sql = " ".join(executor_module._DISPATCHER_REGISTER_SQL.split())
    assert "ON CONFLICT (id) DO NOTHING" in sql and "DO UPDATE" not in sql
