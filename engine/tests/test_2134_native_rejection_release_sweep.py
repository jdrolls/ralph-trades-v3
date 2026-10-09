"""#2134: release restart-orphaned native-rejection quarantines.

#2113 taught the executor to release an unconfirmed-entry quarantine once
finality durably proved the entry was natively Rejected, but only from the
in-memory ``_pending_orders`` loop. ``_pending_orders`` is not rebuilt at
startup, so after an executor restart those seats stayed quarantined forever
(production 2026-10-08: 11 enabled seats -- e.g. strategy 543 / live_order
25225 / SimRalph-152 / NQ -- had a ``rejected`` intent with a native order id,
one native Rejected event, zero fill evidence, and still needed a manual
``clear_orphan``).

The sweep selects those seats with one bounded DB read and feeds each one to
the UNCHANGED ``_release_native_rejected_entry`` sequence (identity ->
evidence -> CT orders -> CT positions -> late-evidence recheck -> clear).
These tests pin candidate selection, pacing, fail-closed error handling, and
that a sweep can never pause anything beyond the released strategy.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from src.live import executor as ex_mod

UTC = timezone.utc

# Verified production shape (read-only dry run 2026-10-08): strategy 543.
PROD_STRATEGY_ID = 543
PROD_ORDER_ID = 25225
PROD_ACCOUNT = "SimRalph-152"
PROD_NATIVE_ID = "89e6541a7fd8451096972ca23072dbc3"
PROD_QUARANTINED_AT = datetime(2026, 10, 6, 13, 35, 4, 300198)  # naive UTC
PROD_INTENT_CREATED = datetime(2026, 10, 6, 13, 35, 4, 360645, tzinfo=UTC)
PROD_ORDER_CREATED = datetime(2026, 10, 6, 13, 35, 5, 45815)


class _Strategy:
    def __init__(self, sid=PROD_STRATEGY_ID, account=PROD_ACCOUNT, instrument="NQ.v.0"):
        self.id = sid
        self.current_position = 0
        self.broker_account_name = account
        self.live_instrument_id = instrument
        self.instrument_id = instrument
        self.session = None
        self.follower_accounts = None
        self.orphan_quarantined_at = PROD_QUARANTINED_AT
        self.orphan_recovery_suppressed = False


class _Row:
    def __init__(self, **values):
        self.__dict__.update(values)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _CandidateDB:
    """Answers the single bounded sweep read with scripted candidate rows."""

    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        if self.error is not None:
            raise self.error
        return _Result(self.rows)


def _candidate(sid=PROD_STRATEGY_ID, order_db_id=PROD_ORDER_ID, symbol="NQ.v.0"):
    return _Row(strategy_id=sid, order_db_id=order_db_id, contract_symbol=symbol,
                orphan_quarantined_at=PROD_QUARANTINED_AT)


class _SweepHarness:
    broker = "crosstrade"

    def __init__(self, strategies, *, pending=(), release_results=None, release_error=None,
                 deferred=False):
        self.strategies = list(strategies)
        self._pending_orders = list(pending)
        self.release_results = release_results or {}
        self.release_error = release_error
        self.deferred = deferred
        self.release_calls = []
        self._consecutive_failures = {}
        self._failure_pause_until = {}
        self._failure_recovery_until = {}

    _native_rejection_sweep_candidates = ex_mod.StrategyExecutor._native_rejection_sweep_candidates
    _sweep_native_rejected_quarantines = ex_mod.StrategyExecutor._sweep_native_rejected_quarantines
    _native_rejection_sweep_block_reason = staticmethod(
        ex_mod.StrategyExecutor._native_rejection_sweep_block_reason
    )
    _retry_orphan_gate_repersists = ex_mod.StrategyExecutor._retry_orphan_gate_repersists
    _reassert_orphan_gate = ex_mod.StrategyExecutor._reassert_orphan_gate
    _queue_orphan_gate_repersist = ex_mod.StrategyExecutor._queue_orphan_gate_repersist
    _persist_orphan_gate_bounded = ex_mod.StrategyExecutor._persist_orphan_gate_bounded
    _orphan_gate_disturbed = ex_mod.StrategyExecutor._orphan_gate_disturbed
    _restore_orphan_gate = ex_mod.StrategyExecutor._restore_orphan_gate
    _reassert_orphan_gate_locked = ex_mod.StrategyExecutor._reassert_orphan_gate_locked
    _revert_orphan_gate_write_bounded = ex_mod.StrategyExecutor._revert_orphan_gate_write_bounded

    def _reconcile_deferred_for_session_flatten(self):
        return self.deferred

    async def _release_native_rejected_entry(self, pending):
        self.release_calls.append(dict(pending))
        if self.release_error is not None:
            raise self.release_error
        ok = self.release_results.get(pending["strategy"].id, True)
        if ok:
            pending["strategy"].orphan_quarantined_at = None
        return ok


_ROUTE: dict = {}


class _RoutedDB:
    """Routes the sweep's candidate read and the release's bounded reads.

    Both use ``get_db_bounded``; the candidate read is the only LATERAL query.
    """

    def __init__(self):
        self._release_db = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, statement, params=None):
        if "JOIN LATERAL" in str(statement):
            return _ROUTE["candidate"].execute(statement, params)
        if self._release_db is None:
            self._release_db = _ROUTE["release"]()
        return self._release_db.execute(statement, params)


@pytest.fixture(autouse=True)
def _routed_bounded_db(monkeypatch):
    _ROUTE.clear()
    _ROUTE["seen"] = []

    def bounded(**kwargs):
        _ROUTE["seen"].append(kwargs)
        return _RoutedDB()

    monkeypatch.setattr(ex_mod, "get_db_bounded", bounded)
    yield
    _ROUTE.clear()


def _patch_db(monkeypatch, db):
    _ROUTE["candidate"] = db
    return _ROUTE["seen"]


def _patch_release_db(monkeypatch, factory):
    _ROUTE["release"] = factory
    monkeypatch.setattr(ex_mod, "get_db", factory)


def _sweep(harness, phase="startup"):
    return asyncio.run(harness._sweep_native_rejected_quarantines(phase=phase))


# ---------------------------------------------------------------------------
# Candidate selection + release hand-off
# ---------------------------------------------------------------------------


def test_startup_sweep_releases_proven_seat_with_no_pending_entry(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _SweepHarness([strategy])
    db = _CandidateDB([_candidate()])
    bounded = _patch_db(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        released = _sweep(harness)
    assert released == 1
    assert strategy.orphan_quarantined_at is None
    [pending] = harness.release_calls
    # The reconstructed pending dict feeds the unchanged #2113 release sequence.
    assert pending["strategy"] is strategy
    assert pending["order_db_id"] == PROD_ORDER_ID
    assert pending["instrument"] == "NQ.v.0"
    assert "native_rejection_sweep_released" in caplog.text
    assert "strategy_id=543" in caplog.text
    # One bounded read, with short explicit timeouts, scoped to eligible seats.
    assert len(db.calls) == 1
    assert bounded and bounded[0]["statement_timeout"] and bounded[0]["lock_timeout"]
    assert list(db.calls[0][1]["ids"]) == [PROD_STRATEGY_ID]


def test_seat_with_in_memory_pending_entry_is_left_to_the_pending_loop(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _SweepHarness([strategy], pending=[{"strategy": strategy, "order_db_id": PROD_ORDER_ID}])
    db = _CandidateDB([_candidate()])
    _patch_db(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 0
    assert harness.release_calls == []
    assert db.calls == []  # no eligible seat -> no DB read at all
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "native_rejection_sweep_kept" in caplog.text and "reason=pending_entry" in caplog.text


@pytest.mark.parametrize("mutate,reason", [
    (lambda s: setattr(s, "orphan_recovery_suppressed", True), "recovery_suppressed"),
    (lambda s: setattr(s, "_session_close_recovery_suppressed", True), "session_close_recovery_suppressed"),
    (lambda s: setattr(s, "current_position", -1), "nonzero_position"),
])
def test_suppressed_or_nonflat_seats_are_never_released(monkeypatch, caplog, mutate, reason):
    strategy = _Strategy()
    mutate(strategy)
    harness = _SweepHarness([strategy])
    db = _CandidateDB([_candidate()])
    _patch_db(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 0
    assert harness.release_calls == []
    assert db.calls == []
    assert f"reason={reason}" in caplog.text


def test_unquarantined_seats_are_ignored_without_db_read(monkeypatch):
    strategy = _Strategy()
    strategy.orphan_quarantined_at = None
    harness = _SweepHarness([strategy])
    db = _CandidateDB([_candidate()])
    _patch_db(monkeypatch, db)
    assert _sweep(harness) == 0
    assert db.calls == [] and harness.release_calls == []


def test_quarantined_seat_without_proven_rejection_is_kept(monkeypatch, caplog):
    """The DB filter (latest order Rejected + durable native identity) returned nothing."""
    strategy = _Strategy()
    harness = _SweepHarness([strategy])
    _patch_db(monkeypatch, _CandidateDB([]))
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 0
    assert harness.release_calls == []
    assert "reason=rejection_unproven" in caplog.text


def test_candidate_row_for_unloaded_strategy_is_never_released(monkeypatch):
    strategy = _Strategy()
    harness = _SweepHarness([strategy])
    _patch_db(monkeypatch, _CandidateDB([_candidate(sid=999)]))
    assert _sweep(harness) == 0
    assert harness.release_calls == []


def test_pending_entry_created_during_db_read_blocks_release(monkeypatch):
    strategy = _Strategy()
    harness = _SweepHarness([strategy])

    class _RacingDB(_CandidateDB):
        def execute(self, statement, params=None):
            harness._pending_orders.append({"strategy": strategy, "order_db_id": 1})
            return super().execute(statement, params)

    _patch_db(monkeypatch, _RacingDB([_candidate()]))
    assert _sweep(harness) == 0
    assert harness.release_calls == []


def test_sweep_is_skipped_while_session_flatten_deferral_is_active(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _SweepHarness([strategy], deferred=True)
    db = _CandidateDB([_candidate()])
    _patch_db(monkeypatch, db)
    with caplog.at_level(logging.INFO):
        assert _sweep(harness, phase="periodic") == 0
    assert db.calls == [] and harness.release_calls == []
    assert "reason=session_flatten_deferred" in caplog.text


def test_non_crosstrade_broker_never_sweeps(monkeypatch):
    harness = _SweepHarness([_Strategy()])
    harness.broker = "tradovate"
    db = _CandidateDB([_candidate()])
    _patch_db(monkeypatch, db)
    assert _sweep(harness) == 0
    assert db.calls == [] and harness.release_calls == []


# ---------------------------------------------------------------------------
# Pacing: per-pass budget + per-strategy backoff
# ---------------------------------------------------------------------------


def _three_seats():
    return [_Strategy(sid=sid, account=f"SimRalph-{sid}") for sid in (543, 548, 549)]


def test_at_most_two_release_attempts_per_pass(monkeypatch, caplog):
    strategies = _three_seats()
    harness = _SweepHarness(strategies)
    _patch_db(monkeypatch, _CandidateDB([_candidate(sid=s.id, order_db_id=25000 + s.id) for s in strategies]))
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 2
    assert [p["strategy"].id for p in harness.release_calls] == [543, 548]
    assert strategies[2].orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "reason=pass_budget" in caplog.text
    # The next pass picks up the remaining seat.
    _patch_db(monkeypatch, _CandidateDB([_candidate(sid=549, order_db_id=25549)]))
    assert _sweep(harness, phase="periodic") == 1
    assert strategies[2].orphan_quarantined_at is None


def test_refused_release_backs_off_that_strategy_for_ten_minutes(monkeypatch, caplog):
    strategies = _three_seats()
    harness = _SweepHarness(strategies, release_results={543: False})
    rows = [_candidate(sid=s.id, order_db_id=25000 + s.id) for s in strategies]
    clock = [1000.0]
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: clock[0])
    _patch_db(monkeypatch, _CandidateDB(rows))
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 1  # 543 refused, 548 released, 549 over budget
    assert "reason=release_refused" in caplog.text
    assert [p["strategy"].id for p in harness.release_calls] == [543, 548]

    # Within the backoff window 543 is skipped and does not consume budget.
    clock[0] += 599
    harness.release_calls.clear()
    _patch_db(monkeypatch, _CandidateDB([rows[0], rows[2]]))
    assert _sweep(harness, phase="periodic") == 1
    assert [p["strategy"].id for p in harness.release_calls] == [549]

    # After the window 543 is retried.
    clock[0] += 2
    harness.release_calls.clear()
    _patch_db(monkeypatch, _CandidateDB([rows[0]]))
    _sweep(harness, phase="periodic")
    assert [p["strategy"].id for p in harness.release_calls] == [543]


# ---------------------------------------------------------------------------
# Fail closed: errors keep quarantine and never escape
# ---------------------------------------------------------------------------


def test_candidate_db_error_keeps_quarantine_and_does_not_raise(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _SweepHarness([strategy])
    _patch_db(monkeypatch, _CandidateDB(error=RuntimeError("canceling statement due to statement timeout")))
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 0
    assert harness.release_calls == []
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "native_rejection_sweep_error" in caplog.text


def test_release_exception_keeps_quarantine_backs_off_and_does_not_raise(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _SweepHarness([strategy], release_error=RuntimeError("boom"))
    _patch_db(monkeypatch, _CandidateDB([_candidate()]))
    with caplog.at_level(logging.INFO):
        assert _sweep(harness) == 0
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "native_rejection_sweep_error" in caplog.text
    # Backoff applies to an errored attempt too.
    harness.release_error = None
    harness.release_calls.clear()
    assert _sweep(harness, phase="periodic") == 0
    assert harness.release_calls == []


# ---------------------------------------------------------------------------
# Real #2113 release sequence end to end + failure-counter semantics
# ---------------------------------------------------------------------------


class _ScriptedReleaseDB:
    """Identity/evidence reads for the real release (prod 543 shape)."""

    def __init__(self):
        self.responses = [
            [_Row(native_order_id=PROD_NATIVE_ID, finality_state="rejected", source_account=PROD_ACCOUNT,
                  status="Rejected", live_strategy_id=PROD_STRATEGY_ID, created_at=PROD_ORDER_CREATED)],
            [_Row(executions=0, fill_events=0, rejection_events=1, open_positions=0, seat_fills=0)],
        ]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    # Optional per-stage behaviour, keyed by stage name: a float sleeps (a slow
    # but successful DB), an Exception raises (e.g. a statement timeout).
    stage_effects: dict = {}
    log: list = []

    @staticmethod
    def _stage(sql):
        if "AS late_evidence" in sql:
            return "late_evidence"
        if "UPDATE live_strategies" in sql:
            return "clear_update"
        if "DELETE FROM alert_dedup" in sql:
            return "dedup_ack"
        if "FROM execution_intents ei" in sql:
            return "identity"
        return "evidence"

    def execute(self, statement, params=None):
        import threading
        import time

        sql = str(statement)
        stage = self._stage(sql)
        _ScriptedReleaseDB.log.append((stage, threading.current_thread() is threading.main_thread()))
        effect = _ScriptedReleaseDB.stage_effects.get(stage)
        if isinstance(effect, Exception):
            raise effect
        if isinstance(effect, (int, float)):
            time.sleep(effect)
        if stage == "late_evidence":
            return _Result([_Row(late_evidence=0)])
        if stage == "clear_update":
            return _Row(rowcount=1)
        if stage == "dedup_ack":
            return _Row(rowcount=0)
        return _Result(self.responses.pop(0))


@pytest.fixture(autouse=True)
def _reset_release_db_effects():
    _ScriptedReleaseDB.stage_effects = {}
    _ScriptedReleaseDB.log = []
    yield
    _ScriptedReleaseDB.stage_effects = {}
    _ScriptedReleaseDB.log = []


class _FlatCT:
    def __init__(self):
        self.calls = []

    async def get_orders(self, account_name=None, raise_on_degraded=False):
        self.calls.append(("orders", account_name, raise_on_degraded))
        return []

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        self.calls.append(("positions", account_name, raise_on_degraded))
        return []


class _RealReleaseHarness(_SweepHarness):
    """Real release + real off-loop clear; only DB and CrossTrade are scripted."""

    _release_native_rejected_entry = ex_mod.StrategyExecutor._release_native_rejected_entry
    _native_rejection_identity_and_evidence = (
        ex_mod.StrategyExecutor._native_rejection_identity_and_evidence
    )
    _native_rejection_late_fill_evidence = ex_mod.StrategyExecutor._native_rejection_late_fill_evidence
    _clear_orphan_state_offloaded = ex_mod.StrategyExecutor._clear_orphan_state_offloaded
    _persist_orphan_clear_bounded = ex_mod.StrategyExecutor._persist_orphan_clear_bounded
    _ack_orphan_dedup_bounded = ex_mod.StrategyExecutor._ack_orphan_dedup_bounded

    def __init__(self, strategies):
        super().__init__(strategies)
        self.ct_trader = _FlatCT()

    @property
    def cleared(self):
        return [s.id for s in self.strategies if s.orphan_quarantined_at is None]

    def _clear_orphan_state(self, strategy):  # pragma: no cover — must not be used
        raise AssertionError("release must use the off-loop clear (#2134)")


def test_sweep_drives_the_unchanged_release_sequence_for_prod_shape(monkeypatch):
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_db(monkeypatch, _CandidateDB([_candidate()]))
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    assert _sweep(harness) == 1
    assert harness.cleared == [PROD_STRATEGY_ID]
    assert harness.ct_trader.calls == [
        ("orders", PROD_ACCOUNT, True), ("positions", PROD_ACCOUNT, True),
    ]


def test_sweep_release_never_pauses_beyond_the_released_strategy(monkeypatch):
    """Decision (#2134): the 3-strike counter is per-strategy. A sweep release
    counts once for its own strategy (it was a real broker rejection), so a
    startup sweep over many seats cannot pause any other strategy and cannot
    pause the released one on its first strike."""
    strategies = _three_seats()
    harness = _RealReleaseHarness(strategies)
    harness._consecutive_failures[777] = 0  # an unrelated live strategy
    rows = [_candidate(sid=s.id, order_db_id=25000 + s.id) for s in strategies]

    def release_db():
        db = _ScriptedReleaseDB()
        db.responses[0][0].live_strategy_id = release_db.sid
        db.responses[0][0].source_account = f"SimRalph-{release_db.sid}"
        return db

    released = 0
    for strategy in strategies:
        release_db.sid = strategy.id
        _patch_db(monkeypatch, _CandidateDB([r for r in rows if r.strategy_id == strategy.id]))
        _patch_release_db(monkeypatch, release_db)
        released += _sweep(harness, phase="periodic")
    assert released == 3
    assert harness._consecutive_failures == {777: 0, 543: 1, 548: 1, 549: 1}
    assert harness._failure_pause_until == {}
    assert harness._failure_recovery_until == {}


# ---------------------------------------------------------------------------
# Review round 1 (Sol, blocking): release DB stages must not block the loop
# ---------------------------------------------------------------------------


def _release_once(harness, strategy):
    pending = {"strategy": strategy, "order_db_id": PROD_ORDER_ID, "instrument": "NQ.v.0"}
    return harness._release_native_rejected_entry(pending)


@pytest.mark.parametrize("stage", ["identity", "evidence", "late_evidence", "clear_update"])
def test_slow_release_db_stage_does_not_block_the_event_loop(monkeypatch, stage):
    """Sol proof: a 300ms DB delay blocked the loop for 0.30s. Each stage now
    runs in a worker thread, so a loop callback keeps ticking throughout."""
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    _ScriptedReleaseDB.stage_effects = {stage: 0.3}

    async def scenario():
        ticks = []
        stop = asyncio.Event()

        async def ticker():
            while not stop.is_set():
                ticks.append(asyncio.get_running_loop().time())
                await asyncio.sleep(0.02)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        released = await _release_once(harness, strategy)
        stop.set()
        await task
        return released, ticks

    released, ticks = asyncio.run(scenario())
    assert released is True and strategy.orphan_quarantined_at is None
    # A blocked loop would yield ~1 tick; a free loop ticks every ~20ms.
    assert len(ticks) >= 8, ticks
    assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.2


def test_every_release_db_stage_runs_off_loop_with_bounded_timeouts(monkeypatch):
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    assert asyncio.run(_release_once(harness, strategy)) is True
    stages = [stage for stage, _ in _ScriptedReleaseDB.log]
    # Strict order preserved: identity/evidence -> (CT reads) -> late -> clear.
    assert stages == ["identity", "evidence", "late_evidence", "clear_update", "dedup_ack"]
    assert all(on_main is False for _, on_main in _ScriptedReleaseDB.log)
    assert harness.ct_trader.calls == [
        ("orders", PROD_ACCOUNT, True), ("positions", PROD_ACCOUNT, True),
    ]
    bounds = _ROUTE["seen"]
    assert len(bounds) == 4  # identity+evidence, late evidence, clear UPDATE, dedup ack
    assert all(b["statement_timeout"] == ex_mod._NATIVE_REJECTION_RELEASE_STATEMENT_TIMEOUT
               and b["lock_timeout"] == ex_mod._NATIVE_REJECTION_RELEASE_LOCK_TIMEOUT for b in bounds)


class _StatementTimeout(Exception):
    """Stands in for psycopg2 QueryCanceled: canceling statement due to statement timeout."""


@pytest.mark.parametrize("stage", ["identity", "evidence", "late_evidence", "clear_update"])
def test_db_stage_timeout_keeps_quarantine(monkeypatch, caplog, stage):
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    _ScriptedReleaseDB.stage_effects = {stage: _StatementTimeout("canceling statement due to statement timeout")}
    with caplog.at_level(logging.WARNING):
        released = asyncio.run(_release_once(harness, strategy))
    assert released is False
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert harness._consecutive_failures == {}  # no strike on a non-release
    expected = {
        "identity": "native_rejection_release_check_failed",
        "evidence": "native_rejection_release_check_failed",
        "late_evidence": "native_rejection_late_evidence_read_failed",
        "clear_update": "orphan_clear_persist_failed",
    }[stage]
    assert expected in caplog.text


def test_dedup_ack_timeout_after_confirmed_clear_still_releases(monkeypatch):
    """Same as the sync path: the ack is best-effort once the clear is durable."""
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    _ScriptedReleaseDB.stage_effects = {"dedup_ack": _StatementTimeout("timeout")}
    assert asyncio.run(_release_once(harness, strategy)) is True
    assert strategy.orphan_quarantined_at is None


def test_suppression_latched_during_clear_update_keeps_runtime_latch(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    real_persist = harness._persist_orphan_clear_bounded

    def persist_then_suppress(sid):
        ok = real_persist(sid)
        strategy.orphan_recovery_suppressed = True  # an ambiguous close latched meanwhile
        return ok

    harness._persist_orphan_clear_bounded = persist_then_suppress
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(_release_once(harness, strategy)) is False
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "orphan_clear_deferred_gate_disturbed" in caplog.text and "reason=suppressed" in caplog.text


def test_position_opened_during_release_awaits_refuses_clear(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())
    real_positions = harness.ct_trader.get_positions

    async def positions_then_fill(*args, **kwargs):
        result = await real_positions(*args, **kwargs)
        strategy.current_position = 1
        return result

    harness.ct_trader.get_positions = positions_then_fill
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(_release_once(harness, strategy)) is False
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "reason=position_changed" in caplog.text
    assert "clear_update" not in [s for s, _ in _ScriptedReleaseDB.log]


# ---------------------------------------------------------------------------
# Review round 2 (Sol, blocking): clear vs. concurrent suppression — DB state
# ---------------------------------------------------------------------------


class _SeatTable:
    """Stateful ``live_strategies`` double: applies each real UPDATE shape.

    Models the conditional WHERE clauses of the offloaded clear, both
    ``_quarantine_orphan`` writes, and the #2134 durable re-assert, so tests
    assert the DURABLE row, not just runtime state.
    """

    def __init__(self, sid, quarantined_at, suppressed=False):
        import threading

        self.rows = {sid: {"q": quarantined_at, "s": suppressed}}
        self.lock = threading.Lock()
        self.fail_reasserts = 0
        self.writes = []

    def session(self):
        table = self

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def execute(self, statement, params=None):
                sql = " ".join(str(statement).split())
                with table.lock:
                    row = table.rows.get(int(params["id"])) if "id" in params else None
                    if "SET orphan_quarantined_at = NULL" in sql and "written_at" in params:
                        # #2134: compare-and-clear of the re-assert's own write.
                        kind, rc = "revert", 0
                        if (row is not None and row["q"] == params["written_at"]
                                and row["s"] == params["written_suppressed"]):
                            row["q"], row["s"], rc = None, False, 1
                    elif "SET orphan_quarantined_at = NULL" in sql and "acquired_at" in params:
                        # gap 2's _unwind_unconfirmed_entry_quarantine.
                        kind, rc = "unwind", 0
                        assert "AND orphan_recovery_suppressed = FALSE" in sql
                        if row is not None and row["q"] == params["acquired_at"] and not row["s"]:
                            row["q"], rc = None, 1
                    elif "SET orphan_quarantined_at = :ts" in sql:
                        # _quarantine_unconfirmed_entry's claim.
                        kind, rc = "claim", 0
                        assert "AND orphan_quarantined_at IS NULL" in sql
                        if row is not None and row["q"] is None:
                            row["q"], rc = params["ts"], 1
                    elif "SET orphan_quarantined_at = NULL" in sql:
                        kind = "clear"
                        assert "AND orphan_recovery_suppressed = FALSE" in sql
                        rc = 0
                        if row is not None and not row["s"]:
                            row["q"], row["s"], rc = None, False, 1
                    elif "orphan_recovery_suppressed = TRUE" in sql:
                        # _quarantine_orphan's suppression upgrade. Applies its
                        # WHERE literally, so the pre-#2134 form (precondition
                        # `orphan_quarantined_at IS NOT NULL`, no COALESCE)
                        # reproduces its zero-row loss on a cleared row.
                        kind = "suppress_upgrade"
                        rc = 0
                        if row is not None and not (
                            "orphan_quarantined_at IS NOT NULL" in sql and row["q"] is None
                        ):
                            if "COALESCE(orphan_quarantined_at, :ts)" in sql and row["q"] is None:
                                row["q"] = params["ts"]
                            row["s"], rc = True, 1
                    elif "COALESCE(orphan_quarantined_at, :ts)" in sql:
                        kind = "reassert" if "suppressed" in params else "quarantine"
                        if kind == "reassert" and table.fail_reasserts > 0:
                            table.fail_reasserts -= 1
                            table.writes.append("reassert_failed")
                            raise _StatementTimeout("canceling statement due to statement timeout")
                        flag = params["suppressed"] if kind == "reassert" else params["recovery_suppressed"]
                        row["q"] = row["q"] if row["q"] is not None else params["ts"]
                        row["s"] = bool(row["s"] or flag)
                        rc = 1
                    elif "DELETE FROM alert_dedup" in sql:
                        kind, rc = "dedup_ack", 0
                    else:
                        raise AssertionError(f"unexpected SQL: {sql}")
                    table.writes.append((kind, rc))
                    return _Row(rowcount=rc)

        return _Session()


class _GateHarness(_RealReleaseHarness):
    """Real offloaded clear + real ``_quarantine_orphan`` against _SeatTable."""

    _quarantine_orphan = ex_mod.StrategyExecutor._quarantine_orphan

    def __init__(self, strategies):
        super().__init__(strategies)
        self.pages = []
        self.spawned = []

    def _schedule_recovery_suppressed_page(self, strategy, instrument, reason, **_kw):
        self.pages.append(strategy.id)

    def _spawn_orphan_recovery(self, strategy, instrument):
        # Only reachable for a NON-suppressed re-entry with a live position.
        assert not strategy.orphan_recovery_suppressed
        self.spawned.append(strategy.id)

    _quarantine_unconfirmed_entry = ex_mod.StrategyExecutor._quarantine_unconfirmed_entry


def _gate_setup(monkeypatch):
    strategy = _Strategy()
    harness = _GateHarness([strategy])
    table = _SeatTable(PROD_STRATEGY_ID, PROD_QUARANTINED_AT)
    monkeypatch.setattr(ex_mod, "get_db", table.session)
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kw: table.session())
    return strategy, harness, table


def _pause_clear_worker(harness, *, before_commit):
    """Gate the clear worker thread before or after its UPDATE commits."""
    import threading

    started, committed, resume = threading.Event(), threading.Event(), threading.Event()
    real = harness._persist_orphan_clear_bounded

    def gated(sid):
        started.set()
        if before_commit:
            assert resume.wait(5)
        ok = real(sid)
        committed.set()
        if not before_commit:
            assert resume.wait(5)
        return ok

    harness._persist_orphan_clear_bounded = gated
    return started, committed, resume


async def _wait_event(event):
    while not event.is_set():
        await asyncio.sleep(0.005)


def test_suppression_after_committed_clear_restores_durable_gate(monkeypatch, caplog):
    """Sol round-2 proof: pause the worker AFTER its commit, then suppress."""
    strategy, harness, table = _gate_setup(monkeypatch)
    _started, committed, resume = _pause_clear_worker(harness, before_commit=False)

    async def scenario():
        task = asyncio.create_task(harness._clear_orphan_state_offloaded(strategy))
        await _wait_event(committed)
        assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}  # clear committed
        harness._quarantine_orphan(strategy, "NQ.v.0", suppress_recovery=True)
        # Round 4 (layer 1): the monotonic suppression upgrade lands on the
        # now-cleared row instead of silently matching zero rows.
        assert table.writes[-1] == ("suppress_upgrade", 1)
        assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}
        resume.set()
        await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    # Layer 2 too: the clear helper re-asserts (strengthen-only) before returning.
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}
    assert ("reassert", 1) in table.writes
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert strategy.orphan_recovery_suppressed is True
    assert not getattr(harness, "_orphan_gate_repersist", {})
    assert "orphan_gate_reasserted" in caplog.text


def test_suppression_before_clear_update_leaves_clear_unconfirmed(monkeypatch):
    """Other ordering: the suppression commits first; our WHERE suppressed=FALSE
    matches nothing, so the clear is unconfirmed and no re-assert is needed."""
    strategy, harness, table = _gate_setup(monkeypatch)
    started, _committed, resume = _pause_clear_worker(harness, before_commit=True)

    async def scenario():
        task = asyncio.create_task(harness._clear_orphan_state_offloaded(strategy))
        await _wait_event(started)
        harness._quarantine_orphan(strategy, "NQ.v.0", suppress_recovery=True)
        assert table.writes[-1] == ("suppress_upgrade", 1)
        resume.set()
        await task

    asyncio.run(scenario())
    assert ("clear", 0) in table.writes
    assert not any(w[0] == "reassert" for w in table.writes if isinstance(w, tuple))
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert strategy.orphan_recovery_suppressed is True


def test_requarantine_with_new_timestamp_during_clear_restores_quarantine(monkeypatch):
    strategy, harness, table = _gate_setup(monkeypatch)
    _started, committed, resume = _pause_clear_worker(harness, before_commit=False)
    new_ts = PROD_QUARANTINED_AT + timedelta(minutes=3)

    async def scenario():
        task = asyncio.create_task(harness._clear_orphan_state_offloaded(strategy))
        await _wait_event(committed)
        strategy.orphan_quarantined_at = new_ts  # a fresh quarantine latched meanwhile
        resume.set()
        await task

    asyncio.run(scenario())
    assert table.rows[PROD_STRATEGY_ID] == {"q": new_ts, "s": False}
    assert strategy.orphan_quarantined_at == new_ts


def test_failed_reassert_is_queued_and_retried_by_the_sweep(monkeypatch, caplog):
    strategy, harness, table = _gate_setup(monkeypatch)
    table.fail_reasserts = 1
    _started, committed, resume = _pause_clear_worker(harness, before_commit=False)

    async def scenario():
        task = asyncio.create_task(harness._clear_orphan_state_offloaded(strategy))
        await _wait_event(committed)
        # A runtime-only suppression latch (e.g. startup hydration sets the
        # flag without its own DB write), so only the re-assert can persist it.
        strategy._session_close_recovery_suppressed = True
        resume.set()
        await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    # Re-assert timed out: runtime latch kept, gate queued, loudly.
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert set(harness._orphan_gate_repersist) == {PROD_STRATEGY_ID}
    assert "orphan_gate_reassert_pending" in caplog.text
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT

    # The next sweep pass (even with no eligible seats) restores the gate.
    asyncio.run(harness._sweep_native_rejected_quarantines(phase="periodic"))
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}
    assert harness._orphan_gate_repersist == {}


def test_clean_offloaded_clear_writes_no_reassert(monkeypatch):
    strategy, harness, table = _gate_setup(monkeypatch)
    asyncio.run(harness._clear_orphan_state_offloaded(strategy))
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert [w[0] for w in table.writes] == ["clear", "dedup_ack"]
    assert strategy.orphan_quarantined_at is None


def test_quarantine_after_completed_clear_persists_normally(monkeypatch):
    """After the clear returns, a new suppression is a first quarantine and
    its own COALESCE write restores the durable gate (no re-assert needed)."""
    strategy, harness, table = _gate_setup(monkeypatch)
    asyncio.run(harness._clear_orphan_state_offloaded(strategy))
    harness._quarantine_orphan(strategy, "NQ.v.0", suppress_recovery=True)
    row = table.rows[PROD_STRATEGY_ID]
    assert row["q"] is not None and row["s"] is True


# ---------------------------------------------------------------------------
# Review round 3 (Sol, blocking): structural gate generation over the release
# ---------------------------------------------------------------------------


def _hybrid_setup(monkeypatch):
    """Full release: scripted identity/evidence reads + stateful seat row."""
    strategy, harness, table = _gate_setup(monkeypatch)

    class _Hybrid:
        def __init__(self):
            self._reads = None
            self._seat = table.session()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, statement, params=None):
            sql = str(statement)
            if "UPDATE live_strategies" in sql or "DELETE FROM alert_dedup" in sql:
                return self._seat.execute(statement, params)
            if self._reads is None:
                self._reads = _ScriptedReleaseDB()
            return self._reads.execute(statement, params)

    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kw: _Hybrid())
    return strategy, harness, table


def _pending_for(strategy):
    return {"strategy": strategy, "order_db_id": PROD_ORDER_ID, "instrument": "NQ.v.0"}


def _run_release_with_pause(harness, strategy, worker_attr, during):
    """Pause ``worker_attr`` (a thread target) after it runs, apply ``during``
    on the event loop, then resume; return (released, pending)."""
    import threading

    done, resume = threading.Event(), threading.Event()
    real = getattr(harness, worker_attr)

    def gated(*args):
        result = real(*args)
        done.set()
        assert resume.wait(5)
        return result

    setattr(harness, worker_attr, gated)
    pending = _pending_for(strategy)

    async def scenario():
        task = asyncio.create_task(harness._release_native_rejected_entry(pending))
        await _wait_event(done)
        during()
        resume.set()
        return await task

    return asyncio.run(scenario()), pending


def test_sol_round3_position_plus_nonsuppressed_requarantine_during_clear(monkeypatch):
    """Exact Sol proof: pause the clear worker after commit, set position=1,
    call _quarantine_orphan (no suppression; same timestamp), resume."""
    strategy, harness, table = _hybrid_setup(monkeypatch)

    def during():
        assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}  # clear committed
        strategy.current_position = 1
        harness._quarantine_orphan(strategy, "NQ.v.0")
        assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT  # unchanged timestamp

    released, pending = _run_release_with_pause(
        harness, strategy, "_persist_orphan_clear_bounded", during,
    )
    assert released is False
    assert "_native_rejection_released" not in pending
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}  # durable gate back
    assert harness._consecutive_failures == {}


def test_gate_generation_bump_alone_blocks_release_and_restores_gate(monkeypatch):
    """No position change, no suppression, same timestamp: only the generation
    moved (an unconfirmed-entry re-entry no-op). Still not a release."""
    strategy, harness, table = _hybrid_setup(monkeypatch)

    def during():
        assert harness._quarantine_unconfirmed_entry(strategy, "NQ.v.0", 1) is True
        assert strategy.current_position == 0 and not strategy.orphan_recovery_suppressed

    released, pending = _run_release_with_pause(
        harness, strategy, "_persist_orphan_clear_bounded", during,
    )
    assert released is False
    assert "_native_rejection_released" not in pending
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}


def test_gate_event_during_identity_read_blocks_release_before_any_clear(monkeypatch):
    strategy, harness, table = _hybrid_setup(monkeypatch)
    released, _ = _run_release_with_pause(
        harness, strategy, "_native_rejection_identity_and_evidence",
        lambda: harness._quarantine_orphan(strategy, "NQ.v.0"),
    )
    assert released is False
    assert not any(isinstance(w, tuple) and w[0] == "clear" for w in table.writes)
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}


def test_position_opened_during_dedup_ack_restores_quarantine(monkeypatch):
    """Final re-check: the clear's dedup-ack await also yields the loop."""
    strategy, harness, table = _hybrid_setup(monkeypatch)

    def during():
        assert strategy.orphan_quarantined_at is None  # in-memory clear already applied
        strategy.current_position = -1

    released, pending = _run_release_with_pause(
        harness, strategy, "_ack_orphan_dedup_bounded", during,
    )
    assert released is False
    assert "_native_rejection_released" not in pending
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}
    assert harness._consecutive_failures == {}


def test_undisturbed_full_release_clears_durably(monkeypatch):
    strategy, harness, table = _hybrid_setup(monkeypatch)
    pending = _pending_for(strategy)
    assert asyncio.run(harness._release_native_rejected_entry(pending)) is True
    assert pending["_native_rejection_released"] is True
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None
    assert harness._consecutive_failures == {PROD_STRATEGY_ID: 1}


def test_quarantine_entry_points_bump_the_gate_generation():
    strategy = _Strategy()
    before = ex_mod.StrategyExecutor._orphan_gate_generation(strategy)
    harness = _GateHarness([strategy])
    harness._quarantine_unconfirmed_entry(strategy, "NQ.v.0", 1)  # re-entry no-op
    assert ex_mod.StrategyExecutor._orphan_gate_generation(strategy) == before + 1


# ---------------------------------------------------------------------------
# Review round 4 (Sol, blocking): monotonic suppression + stable re-assert
# ---------------------------------------------------------------------------


def _gate_worker(harness, attr, *, before, calls=1):
    """Pause the first ``calls`` invocations of a thread target before/after it runs."""
    import threading

    paused, resume = threading.Event(), threading.Event()
    real = getattr(harness, attr)
    count = {"n": 0}

    def gated(*args):
        count["n"] += 1
        hold = count["n"] <= calls
        if hold and before:
            paused.set()
            assert resume.wait(5)
        result = real(*args)
        if hold and not before:
            paused.set()
            assert resume.wait(5)
        return result

    setattr(harness, attr, gated)
    return paused, resume


def test_sol_round4_suppression_during_paused_restore(monkeypatch):
    """Exact Sol sequence: clear commits -> position change -> restore
    (suppressed=False) paused BEFORE its UPDATE -> _quarantine_orphan(suppress)
    -> restore resumes. The durable row must end suppressed, queue empty."""
    strategy, harness, table = _hybrid_setup(monkeypatch)
    clear_done, clear_resume = _gate_worker(harness, "_persist_orphan_clear_bounded", before=False)
    restore_paused, restore_resume = _gate_worker(harness, "_persist_orphan_gate_bounded", before=True)
    pending = _pending_for(strategy)

    async def scenario():
        task = asyncio.create_task(harness._release_native_rejected_entry(pending))
        await _wait_event(clear_done)
        assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
        strategy.current_position = 1          # disturbance -> restore(suppressed=False)
        clear_resume.set()
        await _wait_event(restore_paused)      # restore is about to write s=False
        harness._quarantine_orphan(strategy, "NQ.v.0", suppress_recovery=True)
        restore_resume.set()
        return await task

    released = asyncio.run(scenario())
    assert released is False
    assert strategy.orphan_recovery_suppressed is True
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}
    assert not getattr(harness, "_orphan_gate_repersist", {})


def test_suppression_upgrade_on_cleared_row_sets_gate_instead_of_zero_rows(monkeypatch):
    """Old-WHERE hazard: runtime quarantined, DB row already cleared. The
    pre-#2134 `AND orphan_quarantined_at IS NOT NULL` matched zero rows."""
    strategy, harness, table = _gate_setup(monkeypatch)
    table.rows[PROD_STRATEGY_ID] = {"q": None, "s": False}
    harness._quarantine_orphan(strategy, "NQ.v.0", suppress_recovery=True)
    assert table.writes[-1] == ("suppress_upgrade", 1)
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}


def test_reassert_rewrites_when_suppression_latches_during_its_write(monkeypatch):
    """Layer 2 independent of layer 1: a runtime-only suppression latch (no DB
    write of its own) during the re-assert write triggers a second write."""
    strategy, harness, table = _gate_setup(monkeypatch)
    table.rows[PROD_STRATEGY_ID] = {"q": None, "s": False}
    paused, resume = _gate_worker(harness, "_persist_orphan_gate_bounded", before=True)

    async def scenario():
        task = asyncio.create_task(harness._reassert_orphan_gate(strategy, "test"))
        await _wait_event(paused)
        strategy._session_close_recovery_suppressed = True  # runtime-only latch
        resume.set()
        return await task

    assert asyncio.run(scenario()) is True
    assert [w for w in table.writes if w[0] == "reassert"] == [("reassert", 1), ("reassert", 1)]
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": True}
    assert not getattr(harness, "_orphan_gate_repersist", {})


def test_reassert_that_never_stabilises_is_queued_after_the_cap(monkeypatch, caplog):
    strategy, harness, table = _gate_setup(monkeypatch)
    real = harness._persist_orphan_gate_bounded

    def write_then_bump(*args):
        ok = real(*args)
        ex_mod.StrategyExecutor._bump_orphan_gate_generation(strategy)  # gate keeps moving
        return ok

    harness._persist_orphan_gate_bounded = write_then_bump
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(harness._reassert_orphan_gate(strategy, "test")) is False
    assert len([w for w in table.writes if w[0] == "reassert"]) == ex_mod._ORPHAN_GATE_REASSERT_MAX_ROUNDS
    assert set(harness._orphan_gate_repersist) == {PROD_STRATEGY_ID}
    assert "reason=test:unstable" in caplog.text
    # Writes stayed monotonic throughout.
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}


# ---------------------------------------------------------------------------
# gap1 + gap2 interaction (Sol, blocking): per-seat gate lock. The REAL
# _send_order_now claim/unwind (gap 2) and the REAL release/re-assert run on
# ONE executor against the stateful seat row.
# ---------------------------------------------------------------------------


def _interaction_setup(monkeypatch, *, quarantined_at=PROD_QUARANTINED_AT, reserve=None):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from tests.test_2134_dispatch_reservations import _executor

    events = []
    executor = _executor(events)
    executor._quarantine_unconfirmed_entry = (
        ex_mod.StrategyExecutor._quarantine_unconfirmed_entry.__get__(executor)
    )
    executor._reserve_entry_dispatch = reserve or MagicMock(return_value=False)
    executor.ct_trader = _FlatCT()
    executor.strategies = []
    strategy = SimpleNamespace(
        id=PROD_STRATEGY_ID, live_quantity=1, contract_size=1,
        parameters={"tp_ticks": 8, "sl_ticks": 4},
        live_instrument_id="NQ.v.0", instrument_id="NQ.v.0",
        broker_account_name=PROD_ACCOUNT, tick_size=0.25, current_position=0,
        last_signal_time=None, last_trade_date=None, entries_today=0,
        winner_name="interaction", follower_accounts=[], has_real_prop_account=False,
        orphan_quarantined_at=quarantined_at, orphan_recovery_suppressed=False,
        session=None, configuration_fingerprint="fp", authorization_revision=7,
    )
    executor.strategies = [strategy]
    table = _SeatTable(PROD_STRATEGY_ID, quarantined_at)

    class _Hybrid:
        def __init__(self):
            self._reads = None
            self._seat = table.session()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, statement, params=None):
            sql = str(statement)
            if "UPDATE live_strategies" in sql or "DELETE FROM alert_dedup" in sql:
                return self._seat.execute(statement, params)
            if self._reads is None:
                self._reads = _ScriptedReleaseDB()
            return self._reads.execute(statement, params)

    monkeypatch.setattr(ex_mod, "get_db", table.session)
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kw: _Hybrid())
    return executor, strategy, table


def _entry_signal():
    return {"action": "Buy", "reason": "entry_long"}


def _seat_writes(table):
    return [w[0] for w in table.writes if isinstance(w, tuple)]


def test_sol_interaction_1_release_vs_claim_and_unwind(monkeypatch):
    """Sol #1: the release clears runtime and, while awaiting the dedup ack,
    another dispatch claims (generation bump) and unwinds without sending.
    Without serialization the release saw the bump and restored its OLD
    quarantine, stranding a flat seat. With the gate lock the dispatch's claim
    waits for the whole release, then claims and unwinds cleanly."""
    executor, strategy, table = _interaction_setup(monkeypatch)
    ack_done, ack_resume = _gate_worker(executor, "_ack_orphan_dedup_bounded", before=False)
    pending = _pending_for(strategy)

    async def scenario():
        release = asyncio.create_task(executor._release_native_rejected_entry(pending))
        await _wait_event(ack_done)
        assert strategy.orphan_quarantined_at is None  # runtime already cleared
        dispatch = asyncio.create_task(executor._send_order_now(strategy, _entry_signal()))
        for _ in range(20):
            await asyncio.sleep(0.005)
        # Serialized: the dispatch has not claimed while the release holds the seat.
        assert "claim" not in _seat_writes(table)
        ack_resume.set()
        released = await release
        await dispatch
        return released

    released = asyncio.run(scenario())
    assert released is True
    assert pending["_native_rejection_released"] is True
    executor._execute_crosstrade.assert_not_awaited()  # reservation refused -> no send
    assert _seat_writes(table) == ["clear", "dedup_ack", "claim", "unwind"]
    # Not stranded: flat seat ends unquarantined both durably and at runtime.
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None


def test_sol_interaction_2_reassert_vs_unwind(monkeypatch):
    """Sol #2: a re-assert snapshots the dispatch's claimed timestamp T; the
    gap-2 unwind then clears DB + runtime; the delayed re-assert wrote T back
    and dropped its item (stale durable quarantine on restart). With the gate
    lock the re-assert cannot run inside the claim->unwind section: it is
    queued, and the retry after the unwind finds a clean seat and writes
    nothing."""
    import threading

    in_reservation, allow_reservation = threading.Event(), threading.Event()

    def blocking_refused_reservation(*_args, **_kwargs):
        in_reservation.set()
        assert allow_reservation.wait(5)
        return False

    executor, strategy, table = _interaction_setup(
        monkeypatch, quarantined_at=None, reserve=blocking_refused_reservation,
    )
    write_paused, write_resume = _gate_worker(executor, "_persist_orphan_gate_bounded", before=True)

    async def scenario():
        dispatch = asyncio.create_task(executor._send_order_now(strategy, _entry_signal()))
        await _wait_event(in_reservation)
        claimed = strategy.orphan_quarantined_at
        assert claimed is not None and table.rows[PROD_STRATEGY_ID]["q"] == claimed
        reassert = asyncio.create_task(executor._reassert_orphan_gate(strategy, "retry"))
        for _ in range(20):
            await asyncio.sleep(0.005)
        allow_reservation.set()                   # refused -> real gap-2 unwind
        await dispatch
        write_resume.set()                        # a delayed write would land now
        first = await reassert
        await executor._retry_orphan_gate_repersists()
        return first

    first = asyncio.run(scenario())
    assert first is False                         # deferred: the seat's gate was busy
    assert not write_paused.is_set()              # no re-assert write ever started
    assert "reassert" not in _seat_writes(table)
    assert _seat_writes(table) == ["claim", "unwind"]
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None
    assert not getattr(executor, "_orphan_gate_repersist", {})


def test_unwind_bumps_the_gate_generation(monkeypatch):
    executor, strategy, table = _interaction_setup(monkeypatch, quarantined_at=None)
    asyncio.run(executor._send_order_now(strategy, _entry_signal()))  # claim -> refused -> unwind
    # claim (+1) and unwind (+1)
    assert ex_mod.StrategyExecutor._orphan_gate_generation(strategy) == 2
    assert _seat_writes(table) == ["claim", "unwind"]


def test_reassert_reverts_its_own_write_when_runtime_was_cleared_meanwhile(monkeypatch):
    """Defence in depth for non-lock clears: a re-assert whose write lands
    after a DB-first clear compare-and-clears exactly its own write."""
    strategy, harness, table = _gate_setup(monkeypatch)
    table.rows[PROD_STRATEGY_ID] = {"q": None, "s": False}
    paused, resume = _gate_worker(harness, "_persist_orphan_gate_bounded", before=True)

    async def scenario():
        task = asyncio.create_task(harness._reassert_orphan_gate(strategy, "test"))
        await _wait_event(paused)
        # A synchronous, non-lock, DB-first clear lands while our write is pending.
        strategy.orphan_quarantined_at = None
        resume.set()
        return await task

    assert asyncio.run(scenario()) is True
    assert _seat_writes(table) == ["reassert", "revert"]
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert not getattr(harness, "_orphan_gate_repersist", {})


def test_revert_failure_keeps_the_item_queued(monkeypatch):
    strategy, harness, table = _gate_setup(monkeypatch)
    table.rows[PROD_STRATEGY_ID] = {"q": None, "s": False}
    paused, resume = _gate_worker(harness, "_persist_orphan_gate_bounded", before=True)
    harness._revert_orphan_gate_write_bounded = lambda *_a: None  # revert read failed

    async def scenario():
        task = asyncio.create_task(harness._reassert_orphan_gate(strategy, "test"))
        await _wait_event(paused)
        strategy.orphan_quarantined_at = None
        resume.set()
        return await task

    assert asyncio.run(scenario()) is False
    assert set(harness._orphan_gate_repersist) == {PROD_STRATEGY_ID}  # never silently dropped


def test_release_never_waits_for_a_busy_seat_lock(monkeypatch, caplog):
    strategy = _Strategy()
    harness = _RealReleaseHarness([strategy])
    _patch_release_db(monkeypatch, lambda: _ScriptedReleaseDB())

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(harness, strategy)
        async with lock:  # a dispatch claim/unwind is mid-flight on this seat
            return await harness._release_native_rejected_entry(_pending_for(strategy))

    with caplog.at_level(logging.INFO):
        assert asyncio.run(scenario()) is False
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert "reason=gate_lock_busy" in caplog.text
    assert _ScriptedReleaseDB.log == []  # not a single DB read while busy


def test_send_is_never_made_while_holding_the_seat_lock(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace

    executor, strategy, _table = _interaction_setup(
        monkeypatch, quarantined_at=None, reserve=MagicMock(return_value=True),
    )
    observed = []

    async def send(*_a, **_k):
        observed.append(ex_mod.StrategyExecutor._orphan_gate_lock_for(executor, strategy).locked())
        return SimpleNamespace(status="Sent", error=None, order_id=0, entry_order_id=0)

    executor._execute_crosstrade = AsyncMock(side_effect=send)
    asyncio.run(executor._send_order_now(strategy, _entry_signal()))
    assert observed == [False]


def test_dispatch_exception_inside_the_locked_section_releases_the_lock(monkeypatch):
    from unittest.mock import MagicMock

    executor, strategy, _table = _interaction_setup(
        monkeypatch, quarantined_at=None,
        reserve=MagicMock(side_effect=RuntimeError("reservation crashed")),
    )
    executor._dispatcher_lease_fresh = MagicMock(side_effect=[True, RuntimeError("lease probe crashed")])

    async def scenario():
        await executor._send_order_now(strategy, _entry_signal())  # reservation error -> unwind
        with pytest.raises(RuntimeError):
            await executor._send_order_now(strategy, _entry_signal())  # raises while locked
        return ex_mod.StrategyExecutor._orphan_gate_lock_for(executor, strategy).locked()

    assert asyncio.run(scenario()) is False


# ---------------------------------------------------------------------------
# Cancellation (Sol, blocking): a cancel never orphans an in-flight gate write.
# Every offloaded write under the seat lock is awaited to completion (shielded)
# and reconciled under the lock before the CancelledError propagates.
# ---------------------------------------------------------------------------


async def _cancel_while_paused(task, paused, lock):
    """Cancel ``task`` while its worker is paused; prove the lock is still held."""
    await _wait_event(paused)
    task.cancel()
    for _ in range(10):
        await asyncio.sleep(0.005)
    assert not task.done()          # still waiting for its worker
    assert lock.locked()            # ...and still holding the seat's gate lock


def test_sol_cancelled_release_never_lets_an_older_clear_land_after_a_retry(monkeypatch):
    """Exact Sol sequence: pause the clear BEFORE commit, cancel the release,
    attempt the queued retry, then resume the clear. Previously the writes
    came out ['reassert', 'clear'] with runtime quarantined, the durable gate
    cleared and the queue empty."""
    strategy, harness, table = _hybrid_setup(monkeypatch)
    paused, resume = _gate_worker(harness, "_persist_orphan_clear_bounded", before=True)

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(harness, strategy)
        release = asyncio.create_task(harness._release_native_rejected_entry(_pending_for(strategy)))
        await _cancel_while_paused(release, paused, lock)
        # The retry a cancelled release used to leave behind: it cannot run
        # while the release still holds the seat (queued, nothing written).
        assert await harness._reassert_orphan_gate(strategy, "retry") is False
        await harness._retry_orphan_gate_repersists()
        assert "reassert" not in _seat_writes(table)
        resume.set()                                   # the older clear commits now
        with pytest.raises(asyncio.CancelledError):
            await release
        assert not lock.locked()
        await harness._retry_orphan_gate_repersists()  # the queued retry, after the fact

    asyncio.run(scenario())
    writes = _seat_writes(table)
    assert writes[0] == "clear" and "reassert" in writes  # clear landed BEFORE any re-assert
    # Durable == runtime (quarantined), queue consistent (empty).
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert not getattr(harness, "_orphan_gate_repersist", {})
    assert harness._consecutive_failures == {}


def test_cancel_during_dedup_ack_waits_and_leaves_consistent_clear(monkeypatch):
    strategy, harness, table = _hybrid_setup(monkeypatch)
    paused, resume = _gate_worker(harness, "_ack_orphan_dedup_bounded", before=True)
    pending = _pending_for(strategy)

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(harness, strategy)
        release = asyncio.create_task(harness._release_native_rejected_entry(pending))
        await _cancel_while_paused(release, paused, lock)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await release
        assert not lock.locked()

    asyncio.run(scenario())
    assert _seat_writes(table) == ["clear", "dedup_ack"]
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None          # durable == runtime
    assert "_native_rejection_released" not in pending     # a cancel is never reported
    assert not getattr(harness, "_orphan_gate_repersist", {})


def test_cancel_during_reassert_write_waits_then_keeps_item_queued(monkeypatch):
    strategy, harness, table = _gate_setup(monkeypatch)
    table.rows[PROD_STRATEGY_ID] = {"q": None, "s": False}
    paused, resume = _gate_worker(harness, "_persist_orphan_gate_bounded", before=True)

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(harness, strategy)
        task = asyncio.create_task(harness._reassert_orphan_gate(strategy, "test"))
        await _cancel_while_paused(task, paused, lock)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not lock.locked()
        assert set(harness._orphan_gate_repersist) == {PROD_STRATEGY_ID}  # re-verify later
        await harness._retry_orphan_gate_repersists()

    asyncio.run(scenario())
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert harness._orphan_gate_repersist == {}


def test_cancel_during_gap2_unwind_waits_for_the_unwind(monkeypatch):
    executor, strategy, table = _interaction_setup(monkeypatch, quarantined_at=None)
    paused, resume = _gate_worker(executor, "_unwind_unconfirmed_entry_quarantine", before=True)

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(executor, strategy)
        dispatch = asyncio.create_task(executor._send_order_now(strategy, _entry_signal()))
        await _cancel_while_paused(dispatch, paused, lock)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await dispatch
        assert not lock.locked()

    asyncio.run(scenario())
    executor._execute_crosstrade.assert_not_awaited()
    assert _seat_writes(table) == ["claim", "unwind"]
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None


def test_cancel_during_claim_waits_then_unwinds_what_it_claimed(monkeypatch):
    executor, strategy, table = _interaction_setup(monkeypatch, quarantined_at=None)
    paused, resume = _gate_worker(executor, "_quarantine_unconfirmed_entry", before=True)

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(executor, strategy)
        dispatch = asyncio.create_task(executor._send_order_now(strategy, _entry_signal()))
        await _cancel_while_paused(dispatch, paused, lock)
        resume.set()                                   # the claim commits now
        with pytest.raises(asyncio.CancelledError):
            await dispatch
        assert not lock.locked()

    asyncio.run(scenario())
    executor._execute_crosstrade.assert_not_awaited()
    assert _seat_writes(table) == ["claim", "unwind"]   # never stranded
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None


def test_cancel_during_reservation_never_sends_and_unwinds(monkeypatch):
    import threading

    in_reservation, allow = threading.Event(), threading.Event()

    def blocking_successful_reservation(*_a, **_k):
        in_reservation.set()
        assert allow.wait(5)
        return True  # the reservation itself succeeded...

    executor, strategy, table = _interaction_setup(
        monkeypatch, quarantined_at=None, reserve=blocking_successful_reservation,
    )

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(executor, strategy)
        dispatch = asyncio.create_task(executor._send_order_now(strategy, _entry_signal()))
        await _cancel_while_paused(dispatch, in_reservation, lock)
        allow.set()
        with pytest.raises(asyncio.CancelledError):
            await dispatch
        assert not lock.locked()

    asyncio.run(scenario())
    executor._execute_crosstrade.assert_not_awaited()  # ...but a cancelled dispatch never sends
    assert _seat_writes(table) == ["claim", "unwind"]
    assert table.rows[PROD_STRATEGY_ID] == {"q": None, "s": False}
    assert strategy.orphan_quarantined_at is None


def test_offload_through_cancel_survives_repeated_cancellation():
    import threading

    started, release = threading.Event(), threading.Event()
    ran = []

    def worker(x):
        started.set()
        assert release.wait(5)
        ran.append(x)
        return x * 2

    async def scenario():
        task = asyncio.create_task(ex_mod.StrategyExecutor._offload_through_cancel(worker, 21))
        while not started.is_set():
            await asyncio.sleep(0.005)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0.01)
        assert not task.done()
        release.set()
        return await task

    result, error, cancel = asyncio.run(scenario())
    assert (result, error, ran) == (42, None, [21])
    assert isinstance(cancel, asyncio.CancelledError)


# ---------------------------------------------------------------------------
# Sol final: ONE structural exit. A cancel at EVERY await point of the release,
# with and without a concurrent gate disturbance, leaves DB == runtime gate.
# (The final disturbance check has no await after it, so a reported release
# cannot be pre-empted; every await is enumerated here.)
# ---------------------------------------------------------------------------

_RELEASE_AWAIT_POINTS = [
    # (name, attribute, kind)  kind: thread-before / thread-after / ct
    ("identity_evidence", "_native_rejection_identity_and_evidence", "thread-after"),
    ("ct_orders", "get_orders", "ct"),
    ("ct_positions", "get_positions", "ct"),
    ("late_evidence", "_native_rejection_late_fill_evidence", "thread-after"),
    ("clear_before_commit", "_persist_orphan_clear_bounded", "thread-before"),
    ("clear_after_commit", "_persist_orphan_clear_bounded", "thread-after"),
    ("dedup_ack", "_ack_orphan_dedup_bounded", "thread-after"),
]


def _pause_ct(harness, method):
    import threading

    hit = threading.Event()
    real = getattr(harness.ct_trader, method)

    async def paused(*args, **kwargs):
        hit.set()
        await asyncio.Event().wait()  # until cancelled
        return await real(*args, **kwargs)  # pragma: no cover

    setattr(harness.ct_trader, method, paused)
    return hit, None


@pytest.mark.parametrize("injection", ["none", "position", "generation"])
@pytest.mark.parametrize("point,attr,kind", _RELEASE_AWAIT_POINTS, ids=[p[0] for p in _RELEASE_AWAIT_POINTS])
def test_cancel_at_every_release_await_point_keeps_db_equal_to_runtime(
    monkeypatch, point, attr, kind, injection,
):
    strategy, harness, table = _hybrid_setup(monkeypatch)
    if kind == "ct":
        hit, resume = _pause_ct(harness, attr)
    else:
        hit, resume = _gate_worker(harness, attr, before=(kind == "thread-before"))
    pending = _pending_for(strategy)

    async def scenario():
        lock = ex_mod.StrategyExecutor._orphan_gate_lock_for(harness, strategy)
        release = asyncio.create_task(harness._release_native_rejected_entry(pending))
        await _wait_event(hit)
        if injection == "position":
            strategy.current_position = -1
        elif injection == "generation":
            ex_mod.StrategyExecutor._bump_orphan_gate_generation(strategy)
        release.cancel()
        for _ in range(5):
            await asyncio.sleep(0.005)
        if resume is not None:
            if attr in ("_persist_orphan_clear_bounded", "_ack_orphan_dedup_bounded"):
                # Gate WRITES are awaited to completion under the seat lock.
                # (Read stages are not shielded: an abandoned read cannot
                # change any gate state, so their cancel propagates at once.)
                assert lock.locked()
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await release
        assert not lock.locked()

    asyncio.run(scenario())
    db = table.rows[PROD_STRATEGY_ID]
    runtime_q = strategy.orphan_quarantined_at
    # DB == runtime gate, nothing lost, never reported as released.
    assert (db["q"] is None) == (runtime_q is None), (point, injection, db, runtime_q)
    assert db["s"] == bool(strategy.orphan_recovery_suppressed)
    if injection != "none":
        assert runtime_q == PROD_QUARANTINED_AT and db["q"] == PROD_QUARANTINED_AT
    if point in ("identity_evidence", "ct_orders", "ct_positions", "late_evidence"):
        # Nothing was cleared before these points: no gate write at all.
        assert runtime_q == PROD_QUARANTINED_AT and "clear" not in _seat_writes(table)
    assert "_native_rejection_released" not in pending
    assert harness._consecutive_failures == {}
    assert not getattr(harness, "_orphan_gate_repersist", {})


def test_sol_final_cancel_during_dedup_ack_with_position_change(monkeypatch):
    """Sol's exact proof: pause the dedup ack, set current_position=-1, cancel,
    resume. Previously writes ['clear', 'dedup_ack'] with runtime AND durable
    cleared (a nonzero seat unquarantined) and an empty queue."""
    strategy, harness, table = _hybrid_setup(monkeypatch)
    paused, resume = _gate_worker(harness, "_ack_orphan_dedup_bounded", before=False)
    pending = _pending_for(strategy)

    async def scenario():
        release = asyncio.create_task(harness._release_native_rejected_entry(pending))
        await _wait_event(paused)
        strategy.current_position = -1
        release.cancel()
        await asyncio.sleep(0.02)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await release

    asyncio.run(scenario())
    assert _seat_writes(table)[:2] == ["clear", "dedup_ack"]
    assert "reassert" in _seat_writes(table)
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT
    assert table.rows[PROD_STRATEGY_ID] == {"q": PROD_QUARANTINED_AT, "s": False}
    assert "_native_rejection_released" not in pending
    assert not getattr(harness, "_orphan_gate_repersist", {})


@pytest.mark.parametrize("point", ["late_evidence", "clear_after_commit", "dedup_ack"])
def test_exception_exit_after_clear_attempt_also_reconciles(monkeypatch, point):
    """Non-cancel exceptions take the same single exit."""
    strategy, harness, table = _hybrid_setup(monkeypatch)
    attr = {
        "late_evidence": "_native_rejection_late_fill_evidence",
        "clear_after_commit": "_persist_orphan_clear_bounded",
        "dedup_ack": "_ack_orphan_dedup_bounded",
    }[point]
    real = getattr(harness, attr)

    def run_then_explode(*args):
        real(*args)
        strategy.current_position = 1
        raise RuntimeError("boom")

    setattr(harness, attr, run_then_explode)
    pending = _pending_for(strategy)
    try:
        released = asyncio.run(harness._release_native_rejected_entry(pending))
    except RuntimeError:
        released = None
    assert released is not True
    db = table.rows[PROD_STRATEGY_ID]
    assert (db["q"] is None) == (strategy.orphan_quarantined_at is None)
    assert strategy.orphan_quarantined_at == PROD_QUARANTINED_AT


# ---------------------------------------------------------------------------
# Candidate SQL against real PostgreSQL (RALPH_TEST_PG=docker)
# ---------------------------------------------------------------------------


@pytest.fixture
def pg_session(monkeypatch):
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import sqlalchemy

    schema = "t2134_sweep_" + uuid.uuid4().hex
    url = sqlalchemy.engine.URL.create(
        "postgresql+psycopg2", username=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]), database=os.environ["POSTGRES_DB"],
    )
    engine = sqlalchemy.create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as conn:
        conn.execute(sqlalchemy.text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(sqlalchemy.text(f'SET search_path TO "{schema}"'))
        conn.execute(sqlalchemy.text("""
            CREATE TABLE live_strategies (
                id integer PRIMARY KEY, is_enabled boolean NOT NULL DEFAULT TRUE,
                orphan_quarantined_at timestamp without time zone,
                orphan_recovery_suppressed boolean NOT NULL DEFAULT FALSE
            );
            CREATE TABLE live_orders (
                id integer PRIMARY KEY, live_strategy_id integer NOT NULL,
                contract_symbol varchar, action varchar, status varchar,
                created_at timestamp without time zone NOT NULL
            );
            CREATE TABLE execution_intents (
                id uuid PRIMARY KEY, live_order_id integer NOT NULL,
                source_account text NOT NULL, created_at timestamptz NOT NULL,
                finality_state text NOT NULL, native_order_id text
            );
        """))

    @contextmanager
    def bounded(**kwargs):
        with engine.begin() as conn:
            from src.database.connection import apply_hot_path_timeouts
            apply_hot_path_timeouts(conn, kwargs["statement_timeout"], kwargs["lock_timeout"])
            yield conn

    monkeypatch.setattr(ex_mod, "get_db_bounded", bounded)
    try:
        yield engine
    finally:
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def _seed(engine, *, sid=PROD_STRATEGY_ID, order_id=PROD_ORDER_ID, quarantined=PROD_QUARANTINED_AT,
          suppressed=False, enabled=True, status="Rejected", finality="rejected",
          native=PROD_NATIVE_ID, intent_created=PROD_INTENT_CREATED, order_created=PROD_ORDER_CREATED,
          seed_strategy=True, intents=1):
    import sqlalchemy

    with engine.begin() as conn:
        if seed_strategy:
            conn.execute(sqlalchemy.text(
                "INSERT INTO live_strategies VALUES (:sid, :enabled, :q, :supp)"
            ), {"sid": sid, "enabled": enabled, "q": quarantined, "supp": suppressed})
        conn.execute(sqlalchemy.text(
            "INSERT INTO live_orders VALUES (:oid, :sid, 'NQ.v.0', 'Sell', :status, :created)"
        ), {"oid": order_id, "sid": sid, "status": status, "created": order_created})
        for _ in range(intents):
            conn.execute(sqlalchemy.text(
                "INSERT INTO execution_intents VALUES (CAST(:id AS uuid), :oid, :acct, :created, :fin, :native)"
            ), {"id": str(uuid.uuid4()), "oid": order_id, "acct": PROD_ACCOUNT,
                "created": intent_created, "fin": finality, "native": native})


def _candidates(ids=(PROD_STRATEGY_ID,)):
    harness = _SweepHarness([])
    return harness._native_rejection_sweep_candidates(list(ids))


def test_pg_prod_shape_seat_is_a_candidate(pg_session):
    _seed(pg_session)
    assert _candidates() == [
        {"strategy_id": PROD_STRATEGY_ID, "order_db_id": PROD_ORDER_ID, "instrument": "NQ.v.0"},
    ]


def test_pg_newer_non_rejected_order_disqualifies_seat(pg_session):
    _seed(pg_session)
    _seed(pg_session, order_id=PROD_ORDER_ID + 1, status="Filled", finality="filled", native=None,
          seed_strategy=False, order_created=PROD_ORDER_CREATED + timedelta(minutes=5),
          intent_created=PROD_INTENT_CREATED + timedelta(minutes=5))
    assert _candidates() == []


def test_pg_newer_order_without_intent_disqualifies_seat(pg_session):
    import sqlalchemy

    _seed(pg_session)
    with pg_session.begin() as conn:
        conn.execute(sqlalchemy.text(
            "INSERT INTO live_orders VALUES (:oid, :sid, 'NQ.v.0', 'Buy', 'Filled', :created)"
        ), {"oid": PROD_ORDER_ID + 1, "sid": PROD_STRATEGY_ID,
            "created": PROD_ORDER_CREATED + timedelta(minutes=5)})
    assert _candidates() == []


@pytest.mark.parametrize("changes", [
    {"native": None},
    {"native": ""},
    {"native": "0"},
    {"native": "  "},
    {"finality": "uncertain"},
    {"status": "Discarded"},
    {"status": "Uncertain"},
    {"suppressed": True},
    {"enabled": False},
    {"quarantined": None},
    # Intent predates the quarantine by more than 5s: the quarantine is not
    # about this order (e.g. a later failed-flatten quarantine).
    {"intent_created": datetime(2026, 10, 6, 13, 34, 59, 0, tzinfo=UTC)},
    {"intents": 2},
])
def test_pg_unproven_identity_is_never_a_candidate(pg_session, changes):
    _seed(pg_session, **changes)
    assert _candidates() == []


def test_pg_intent_within_five_seconds_before_quarantine_is_a_candidate(pg_session):
    _seed(pg_session, intent_created=datetime(2026, 10, 6, 13, 34, 59, 400000, tzinfo=UTC))
    assert [c["strategy_id"] for c in _candidates()] == [PROD_STRATEGY_ID]


def test_pg_only_requested_strategy_ids_are_read(pg_session):
    _seed(pg_session)
    _seed(pg_session, sid=548, order_id=25223)
    assert [c["strategy_id"] for c in _candidates(ids=[548])] == [548]


# ---------------------------------------------------------------------------
# Wiring: startup pass after reconcile, periodic pass guarded in the main loop
# ---------------------------------------------------------------------------


def test_run_wires_startup_pass_after_reconcile_and_guarded_periodic_pass():
    import inspect

    src = inspect.getsource(ex_mod.StrategyExecutor.run)
    startup = src.index('_sweep_native_rejected_quarantines(phase="startup")')
    assert src.index("await self._reconcile_positions()") < startup
    assert startup < src.index("await self._warmup_position_state()")
    periodic = src.index('_sweep_native_rejected_quarantines(phase="periodic")')
    assert periodic > src.index('log.info("executor_entering_main_loop")')
    guard = src[periodic - 900:periodic + 600]
    assert "_NATIVE_REJECTION_SWEEP_INTERVAL_S" in guard
    assert "except Exception" in guard and "native_rejection_sweep_error" in guard
