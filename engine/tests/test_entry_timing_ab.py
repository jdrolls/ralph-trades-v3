"""V4.1.44 / issue #313 — entry_timing_mode A/B harness.

Covers the executor-side branching introduced in fix/313-entry-timing-ab:

  - mode='signal_close' (DEFAULT) still submits the broker call synchronously
    inside execute_signal (V4.1.43 behavior preserved verbatim).
  - mode='next_bar_open' registers a pending entry in
    _pending_next_bar_entries and DOES NOT call the broker from
    execute_signal.
  - _process_pending_next_bar_entries fires the deferred dispatch ONLY when
    md_feed.get_bars() returns a bar whose index timestamp is strictly later
    than the registered signal bar's close.
  - Timeout path: a stuck pending entry is dropped after
    base_timeframe * 1.5 seconds with the entry_deferred_timed_out log marker
    and NO fallback to signal_close (the signal is silently dropped — but
    the log is the contract surface).
  - LiveStrategy.entry_timing_mode defaults to 'signal_close' for any
    in-memory construction (mirrors the DB migration default).

The test scaffolding mirrors test_executor_sl_bar_overlap_fidelity.py: build
a SimpleNamespace strategy, build a StrategyExecutor via __new__, mock the
broker dispatcher / md_feed / persistence hooks.
"""
from __future__ import annotations

import logging
import time as _time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

pytest.importorskip("ib_async")

from src.live.executor import LiveStrategy, StrategyExecutor  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_strategy(
    *,
    mode: str = "signal_close",
    base_tf: str = "1m",
) -> SimpleNamespace:
    """Build a SimpleNamespace strategy that quacks like LiveStrategy enough
    for the execute_signal / _process_pending_next_bar_entries paths.
    """
    return SimpleNamespace(
        id=313,
        winner_name="Issue313Tester",
        strategy_type_id="donchian",
        instrument_id="MES.v.0",
        live_instrument_id=None,
        broker_account_name="SimCT-Apex-1",
        follower_accounts=[],
        follower_firms=[],
        tick_size=0.25,
        contract_size=1,
        live_quantity=None,
        parameters={"sl_ticks": 8, "tp_ticks": 30, "base_timeframe": base_tf},
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
        _last_entry_bar_time=None,
        entry_timing_mode=mode,
        has_real_prop_account=False,
        orphan_quarantined_at=None,
    )


def _make_executor() -> StrategyExecutor:
    """Build a StrategyExecutor instance bypassing __init__, populating only
    the attributes the code-under-test touches. Mirrors the pattern in
    test_executor_sl_bar_overlap_fidelity.py.
    """
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = []
    ex._pending_next_bar_entries = {}
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._failure_recovery_until = {}
    ex._daily_rejections = {}
    ex._daily_rejection_date = None
    ex._pending_orders = []
    ex._suppressed_today = []

    bar_df = pd.DataFrame(
        [{"Open": 5000.0, "High": 5002.0, "Low": 4999.0, "Close": 5001.0}]
    )
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=bar_df))

    ex._execute_crosstrade = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=42)
    )
    ex._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=0)
    )
    ex._check_firm_news_lockout = MagicMock(return_value=None)
    ex._save_strategy_state = MagicMock(return_value=None)
    ex._record_order = MagicMock(return_value=0)
    ex._fast_poll_after_send = AsyncMock(return_value=None)
    ex._record_news_suppression = MagicMock(return_value=None)
    ex._notify_trade = AsyncMock(return_value=None)
    # Entry dispatch's post-send orphan check is unrelated to these timing
    # tests; keep the fixture fully local and avoid its DB-backed quarantine.
    ex._quarantine_unconfirmed_entry = MagicMock(return_value=True)
    # #2134: the durable pre-dispatch reservation is a DB write; stub it like the quarantine gate.
    ex._reserve_entry_dispatch = MagicMock(return_value=True)
    ex._dispatcher_lease_fresh = MagicMock(return_value=True)
    return ex


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_close_mode_submits_immediately(caplog):
    """DEFAULT path: mode='signal_close' → broker called inside execute_signal."""
    ex = _make_executor()
    strat = _make_strategy(mode="signal_close")
    signal = {
        "action": "Buy",
        "reason": "test_signal_close",
        "_bar_time": "2026-05-19 14:30:00",
    }

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, signal)

    assert ex._execute_crosstrade.await_count == 1, (
        "signal_close mode must call the broker synchronously inside execute_signal"
    )
    assert ex._pending_next_bar_entries == {}, (
        "signal_close mode must NOT register a pending deferred entry"
    )
    # The legacy "executing_signal" log marker should fire; mode is appended.
    assert any(
        "executing_signal" in r.getMessage() and "mode=signal_close" in r.getMessage()
        for r in caplog.records
    ), "executing_signal log must include mode=signal_close"


@pytest.mark.asyncio
async def test_next_bar_open_mode_registers_deferred(caplog):
    """mode='next_bar_open' → pending entry registered, NO broker call from execute_signal."""
    ex = _make_executor()
    strat = _make_strategy(mode="next_bar_open")
    signal = {
        "action": "Buy",
        "reason": "test_next_bar_open",
        "_bar_time": "2026-05-19 14:30:00",
    }

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex.execute_signal(strat, signal)

    assert ex._execute_crosstrade.await_count == 0, (
        "next_bar_open mode must NOT call the broker synchronously"
    )
    assert ex._execute_tradovate.await_count == 0, (
        "next_bar_open mode must NOT call the broker synchronously"
    )
    assert strat.id in ex._pending_next_bar_entries, (
        "next_bar_open mode must register a pending entry keyed by strategy.id"
    )
    pending = ex._pending_next_bar_entries[strat.id]
    assert pending["strategy"] is strat
    assert pending["signal"]["action"] == "Buy"
    # _bar_time is popped by execute_signal BEFORE the registration branch;
    # bar_close_ts must carry the captured value through to the pending record.
    assert pending["bar_close_ts"] == "2026-05-19 14:30:00"
    # Timeout must be positive and based on base_timeframe (1m → 60 * 1.5 = 90s).
    assert pending["timeout_seconds"] == pytest.approx(90.0)
    # entry_deferred_registered log marker present
    assert any(
        "entry_deferred_registered" in r.getMessage() for r in caplog.records
    ), "entry_deferred_registered log marker must fire on registration"


@pytest.mark.asyncio
async def test_next_bar_open_mode_fires_on_next_bar(caplog):
    """The next bar's appearance in md_feed must trigger the deferred dispatch."""
    ex = _make_executor()
    strat = _make_strategy(mode="next_bar_open")
    signal = {
        "action": "Buy",
        "reason": "test_dispatch_on_next_bar",
        "_bar_time": "2026-05-19 14:30:00",
    }

    # Register the deferred entry.
    await ex.execute_signal(strat, signal)
    assert ex._execute_crosstrade.await_count == 0  # sanity

    # Simulate md_feed advancing past the signal bar: the latest bar's index
    # timestamp is strictly later than the registered bar_close_ts.
    later_idx = pd.Timestamp("2026-05-19 14:31:00")
    new_bar_df = pd.DataFrame(
        [{"Open": 5001.25, "High": 5003.0, "Low": 5001.0, "Close": 5002.0}],
        index=[later_idx],
    )
    ex.md_feed.get_bars = MagicMock(return_value=new_bar_df)

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex._process_pending_next_bar_entries()

    assert ex._execute_crosstrade.await_count == 1, (
        "next_bar_open dispatch must call the broker once the next bar prints"
    )
    assert strat.id not in ex._pending_next_bar_entries, (
        "pending entry must be cleared after the deferred dispatch fires"
    )
    assert any(
        "entry_deferred_fired" in r.getMessage() for r in caplog.records
    ), "entry_deferred_fired log marker must fire on dispatch"
    # The dispatched broker call should carry mode=next_bar_open through to
    # the executing_signal log.
    assert any(
        "executing_signal" in r.getMessage() and "mode=next_bar_open" in r.getMessage()
        for r in caplog.records
    ), "dispatched broker call must log mode=next_bar_open"


@pytest.mark.asyncio
async def test_next_bar_open_mode_timeout_drops_signal(caplog, monkeypatch):
    """Timeout path: if the next bar never prints, the signal is DROPPED.

    Contract: NO fallback to signal_close. The pending record is removed
    and entry_deferred_timed_out fires. The broker is never called.
    """
    ex = _make_executor()
    strat = _make_strategy(mode="next_bar_open", base_tf="1m")
    signal = {
        "action": "Sell",
        "reason": "test_timeout",
        "_bar_time": "2026-05-19 14:30:00",
    }
    await ex.execute_signal(strat, signal)
    assert strat.id in ex._pending_next_bar_entries  # sanity

    # Force the deadline into the past by rewinding the monotonic clock the
    # pending entry recorded. We don't try to monkeypatch time.monotonic
    # globally — the executor recomputes "now_mono" via time.monotonic() at
    # invocation. Push the pending deadline back instead.
    pending = ex._pending_next_bar_entries[strat.id]
    pending["timeout_at_monotonic"] = _time.monotonic() - 1.0

    # md_feed has NOT advanced past the signal bar — same bar as registration
    # (or even an empty frame). The timeout check must fire FIRST.
    ex.md_feed.get_bars = MagicMock(return_value=pd.DataFrame())

    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        await ex._process_pending_next_bar_entries()

    assert ex._execute_crosstrade.await_count == 0, (
        "timeout path must NOT call the broker — signal is dropped"
    )
    assert ex._execute_tradovate.await_count == 0, (
        "timeout path must NOT call the broker — no fallback to signal_close"
    )
    assert strat.id not in ex._pending_next_bar_entries, (
        "timed-out pending entry must be removed"
    )
    timeout_logs = [
        r for r in caplog.records
        if "entry_deferred_timed_out" in r.getMessage()
    ]
    assert len(timeout_logs) == 1, (
        "exactly one entry_deferred_timed_out log marker must fire"
    )
    assert timeout_logs[0].levelno == logging.WARNING, (
        "timeout marker must be WARNING level — silent-failure prevention"
    )


def test_default_value_signal_close_for_existing_rows():
    """LiveStrategy.entry_timing_mode defaults to 'signal_close'.

    This mirrors the DB migration's DEFAULT clause: every existing row reads
    'signal_close' until explicitly flipped. The in-memory dataclass default
    is defense-in-depth so a defensively-constructed LiveStrategy (tests,
    future refactors) inherits legacy semantics.
    """
    ls = LiveStrategy(
        id=1,
        winner_id="00000000-0000-0000-0000-000000000000",
        winner_name="DefaultTester",
        strategy_type_id="donchian",
        instrument_id="MES.v.0",
        parameters={"sl_ticks": 5, "tp_ticks": 20},
        sim_account_id=1,
        tradovate_account_id="SimCT-Apex-1",
        role="test",
        broker_account_name="SimCT-Apex-1",
        contract_size=1.0,
        tick_size=0.25,
        point_value=5.0,
    )
    assert ls.entry_timing_mode == "signal_close", (
        "LiveStrategy.entry_timing_mode must default to 'signal_close' "
        "to preserve V4.1.43 behavior for any defensively-constructed instance"
    )


# ---------------------------------------------------------------------------
# CATO-R3 / pr-test-analyzer HIGH 5 — sl_bar_overlap_observed mode-gating
#
# The V4.1.43 diagnostic `sl_bar_overlap_observed` is wired inside
# `_send_order_now` at line ~1415. It MUST fire under mode='signal_close'
# (the legacy entry-on-signal-bar's-close path) and MUST be suppressed
# under mode='next_bar_open' (where the entry bar is the bar AFTER the
# signal bar — the overlap semantic is undefined for that path).
#
# Without these two tests, a refactor that silently dropped the mode-gate
# would re-attribute the log to the wrong bar (signal-bar high/low printed
# alongside a next-bar-open fill timestamp) and that drift would only
# surface during operator audit of the PMC report — exactly the failure
# class V4.1.44 was meant to eliminate.
#
# Fixture geometry is calibrated so the overlap predicate fires:
#   Bar Open=5000, High=5002, Low=4999, Close=5001
#   tick_size=0.25, sl_ticks=8 → sl_dist=2.0
#   Action=Buy: entry_price=Close=5001, bar_low(4999) <= 5001 - 2.0 → True
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sl_bar_overlap_observed_fires_in_signal_close_mode(caplog):
    """signal_close mode: the V4.1.43 sl_bar_overlap_observed log MUST emit.

    Geometry of _make_executor() / _make_strategy() is deliberately tuned to
    trip the bar-range-vs-SL overlap predicate (Buy action, bar_low=4999,
    entry=5001, sl_dist=2.0).
    """
    ex = _make_executor()
    strat = _make_strategy(mode="signal_close")
    signal = {"action": "Buy", "reason": "test_overlap_fires"}

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex._send_order_now(strat, signal, mode="signal_close")

    assert any(
        "sl_bar_overlap_observed" in r.getMessage() for r in caplog.records
    ), (
        "sl_bar_overlap_observed log MUST fire under mode=signal_close when "
        "the signal bar's range has already swept the SL distance"
    )
    # Real-money invariant: V4.1.43 observability is non-blocking — the
    # broker dispatch must still happen.
    assert ex._execute_crosstrade.await_count == 1, (
        "signal_close mode must still dispatch to broker even when the "
        "overlap is observed (observability is non-blocking per V4.1.43)"
    )


@pytest.mark.asyncio
async def test_sl_bar_overlap_observed_suppressed_in_next_bar_open_mode(caplog):
    """next_bar_open mode: the sl_bar_overlap_observed log MUST NOT emit.

    Same bar geometry as the signal_close test (so the predicate WOULD fire
    if the gate were removed), but mode='next_bar_open'. The gate at
    executor.py:~1415 (`if mode == "signal_close" and sl_ticks > 0 ...`)
    must keep the log silent.

    Reaching this code path requires calling _send_order_now directly with
    mode='next_bar_open' — that's what _process_pending_next_bar_entries does
    when the deferred entry fires.
    """
    ex = _make_executor()
    strat = _make_strategy(mode="next_bar_open")
    signal = {"action": "Buy", "reason": "test_overlap_suppressed"}

    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await ex._send_order_now(strat, signal, mode="next_bar_open")

    assert not any(
        "sl_bar_overlap_observed" in r.getMessage() for r in caplog.records
    ), (
        "sl_bar_overlap_observed log MUST be suppressed under mode=next_bar_open "
        "— the entry bar is the bar AFTER the signal bar, so the overlap "
        "semantic from V4.1.43 ('signal bar's range swept SL') does not apply."
    )
    # Dispatch should still happen (mode-gating governs observability only).
    assert ex._execute_crosstrade.await_count == 1, (
        "next_bar_open dispatch from _send_order_now must still call broker"
    )
    # The executing_signal log SHOULD carry mode=next_bar_open.
    assert any(
        "executing_signal" in r.getMessage() and "mode=next_bar_open" in r.getMessage()
        for r in caplog.records
    ), "executing_signal log must reflect mode=next_bar_open"


@pytest.mark.asyncio
async def test_deferred_dispatch_is_not_vetoed_by_retired_copy_halt():
    ex = _make_executor()
    strat = _make_strategy(mode="next_bar_open")
    ex._copy_leg_halted = {strat.id: "historical incident"}
    await ex._send_order_now(strat, {"action": "Buy", "reason": "deferred"}, mode="next_bar_open")
    assert ex._execute_crosstrade.await_count == 1


# ---------------------------------------------------------------------------
# CATO-R3 / pr-test-analyzer HIGH 4 — migration smoke test
#
# Strategy: validate the migration SQL structurally (idempotent guarantee,
# DEFAULT clause, NOT NULL, CHECK constraint) WITHOUT depending on a live
# Postgres. The full apply-and-check test would need a Postgres test DB,
# which the CI does not currently provision for this package. The
# structural test catches the failure modes that mattered in past migration
# regressions: missing IF NOT EXISTS (idempotency break), missing DEFAULT
# (silent NULL fallback), missing CHECK (invalid values accepted), and
# missing DO-guard around ADD CONSTRAINT (PG version portability break).
#
# An integration test path is provided behind RALPH_TEST_DB_URL for any
# future CI/dev box that exposes a writable Postgres; absent that env var,
# the integration test is skipped (xfail-style, with rationale).
# ---------------------------------------------------------------------------


def _read_migration_sql() -> str:
    """Read the v4-1-44 migration file from disk relative to repo root."""
    import pathlib
    here = pathlib.Path(__file__).resolve()
    # engine/tests/<this> → engine/.. → repo root
    repo_root = here.parents[2]
    migration = repo_root / "scripts" / "migrate_v4-1-44_entry_timing_mode.sql"
    assert migration.exists(), f"migration file missing at {migration}"
    return migration.read_text(encoding="utf-8")


def test_migration_structural_default_and_not_null():
    """Migration adds entry_timing_mode column with NOT NULL DEFAULT 'signal_close'."""
    sql = _read_migration_sql()
    assert "ADD COLUMN IF NOT EXISTS entry_timing_mode" in sql, (
        "migration must use ADD COLUMN IF NOT EXISTS for idempotency"
    )
    assert "NOT NULL" in sql and "DEFAULT 'signal_close'" in sql, (
        "migration must set NOT NULL DEFAULT 'signal_close' so existing rows "
        "and any future inserts default to legacy V4.1.43 behavior"
    )


def test_migration_structural_check_constraint():
    """Migration adds CHECK constraint pinning entry_timing_mode to {signal_close, next_bar_open}."""
    sql = _read_migration_sql()
    assert "live_strategies_entry_timing_mode_check" in sql, (
        "migration must name the CHECK constraint deterministically so "
        "idempotency can be verified via pg_constraint lookup"
    )
    assert "CHECK (entry_timing_mode IN ('signal_close', 'next_bar_open'))" in sql, (
        "CHECK constraint must restrict to the two known modes — silent "
        "fallback to an unknown mode is the dangerous direction"
    )
    # Guard that ADD CONSTRAINT is wrapped in a DO block (portability across
    # PG versions that lack ADD CONSTRAINT IF NOT EXISTS).
    assert "DO $$" in sql and "pg_constraint" in sql, (
        "ADD CONSTRAINT must be inside a DO block that probes pg_constraint "
        "for idempotency — past migrations have regressed on this"
    )


def test_migration_structural_idempotent_envelope():
    """Migration wraps mutations in BEGIN/COMMIT and the UPDATE backfill is a no-op."""
    sql = _read_migration_sql()
    assert "BEGIN;" in sql and "COMMIT;" in sql, (
        "migration must wrap mutations in a transaction"
    )
    # Defense-in-depth UPDATE — must scope to NULL rows so re-running on a
    # fully-backfilled table is a true no-op. Anything else is a regression.
    assert "WHERE entry_timing_mode IS NULL" in sql, (
        "backfill UPDATE must be scoped to NULL rows so re-running the "
        "migration on a populated table touches zero rows"
    )


@pytest.mark.skipif(
    not __import__("os").environ.get("RALPH_TEST_DB_URL"),
    reason="RALPH_TEST_DB_URL not set — integration migration test requires a "
           "writable Postgres test DB. Structural tests above cover the "
           "non-integration contract; this test is the integration-tier "
           "complement.",
)
def test_migration_apply_and_check_constraint_rejects_invalid():
    """Integration: apply migration to a fresh test DB and verify constraint.

    Requires `RALPH_TEST_DB_URL=postgresql://user:pw@host:port/db` to point at
    a TEST database (not prod — the test creates and drops a table). Skipped
    if unset so the structural tests above remain the always-on guarantee.
    """
    import os

    import psycopg2

    url = os.environ["RALPH_TEST_DB_URL"]
    sql = _read_migration_sql()
    conn = psycopg2.connect(url)
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            # Build a minimal live_strategies stand-in so the migration's
            # ALTER TABLE works against this test DB without depending on the
            # full schema. This is the integration test of the SQL itself,
            # not of the full Ralph schema.
            cur.execute("DROP TABLE IF EXISTS live_strategies CASCADE")
            cur.execute("CREATE TABLE live_strategies (id INT PRIMARY KEY)")
            cur.execute("INSERT INTO live_strategies (id) VALUES (1), (2)")

            # First apply — column should be added with DEFAULT.
            cur.execute(sql)
            cur.execute(
                "SELECT entry_timing_mode FROM live_strategies ORDER BY id"
            )
            modes = [r[0] for r in cur.fetchall()]
            assert modes == ["signal_close", "signal_close"], (
                f"DEFAULT clause must backfill existing rows to signal_close, "
                f"got {modes}"
            )

            # CHECK constraint must reject invalid values.
            try:
                cur.execute(
                    "INSERT INTO live_strategies (id, entry_timing_mode) "
                    "VALUES (99, 'bogus')"
                )
                raise AssertionError(
                    "CHECK constraint did not reject 'bogus' entry_timing_mode"
                )
            except psycopg2.errors.CheckViolation:
                conn.rollback()  # clear the aborted transaction state

            # Idempotency: re-running the migration must be a no-op.
            cur.execute(sql)
            cur.execute("SELECT COUNT(*) FROM live_strategies")
            assert cur.fetchone()[0] == 2, (
                "re-running the migration must not change row count"
            )
        conn.commit()
    finally:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS live_strategies CASCADE")
        conn.commit()
        conn.close()
