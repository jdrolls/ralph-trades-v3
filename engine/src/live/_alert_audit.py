"""V5.3 / issue #1315 (wave 5 of #1310): append-only `alert_fires` rows for the
money-path executor and risk manager.

Waves 1-4 of #1310 routed ~63 cron/job callers through `scripts/notify.py`, which
applies policy, sends, and then appends one `alert_fires` row per notification —
including the drops and the dedup-suppressed ones, which are the rows #1311 needs
most. `engine/src/live/executor.py` and `engine/src/live/risk.py` were deliberately
left out: they sit in the executor hot path and their send logic is load-bearing
money-path code that #1310 explicitly refused to restructure.

This module is the wave-5 compromise the parent issue prescribed: **the audit
write only**. It does not send, does not dedup, does not decide anything. Callers
keep their existing `_alert_dedup.should_fire(...)` gate, their existing
`httpx.AsyncClient` POST, and their existing message text byte-for-byte; they add
one `record_fire(...)` call at each terminal outcome so the ledger sees the fire.

Three properties are non-negotiable, because this runs inside the live executor's
event loop (#1315 acceptance criteria 2 and 3):

1. **`record_fire()` never awaits.** It is a plain `def` that schedules the INSERT
   on the running loop and returns immediately. An alert path can call it without
   changing its own await points, so alert timing is unchanged.
2. **It never raises.** Every failure mode — no running loop, dead pool, missing
   table, unserialisable payload — is swallowed and logged. An audit failure that
   propagated into a caller's `try` block could suppress a real page; that is the
   exact inversion of #1310's "logging is best-effort, alerting is not" rule.
3. **It cannot starve the executor's own DB access.** The async pool is shared with
   order booking and risk queries, so audit writes are serialised behind a single
   semaphore, individually timed out, and dropped entirely once the pending queue
   exceeds `_MAX_PENDING`. A stalled Postgres degrades the ledger and nothing else.

Issue #1781 adds an `outcome` column so each row classifies itself at write time:
`OUTCOME_ACTIONABLE` is the fail-closed default and keeps every existing caller's
rows actionable, while the `lifecycle_*`, `OUTCOME_EXPECTED_SUPPRESSION`, and
`OUTCOME_BENIGN_CLOSE_LAG` values are opt-in for callers that know the row is not
a genuine silent failure. Triage reads the classification off the row; it never
re-derives why a drop was safe.

The table itself is created by `scripts/migrate_v5-3_alert_fires.sql`. A missing
table degrades to a logged warning here, matching `notify.write_alert_fire`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, Awaitable, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

#: `alert_fires.source` values for the two money-path exceptions. These strings are
#: what separates wave-5 rows from the wave-1-4 `scripts/*` rows in the ledger.
SOURCE_EXECUTOR = "engine/src/live/executor.py"
SOURCE_RISK = "engine/src/live/risk.py"

#: `alert_fires.delivery_action` literals. The column has no CHECK constraint (see
#: the migration header) but `notify.py` only ever writes these three, so wave 5
#: reuses them rather than inventing a fourth literal that would split #1311's
#: GROUP BY. `DROP` covers both dedup suppression and a missing-credentials exit.
ACTION_IMMEDIATE = "immediate"
ACTION_DROP = "drop"

#: Severity literals, mirroring `scripts/notification_policy.Severity`. Imported as
#: plain strings rather than the enum so this module stays importable inside the
#: engine without putting `scripts/` on `sys.path`.
SEVERITY_CRITICAL = "CRITICAL"
SEVERITY_WARNING = "WARNING"
SEVERITY_INFO = "INFO"

#: V5.4 / issues #1802 + #1781: outcome classification for the fire. The ledger
#: row stays forensic either way — the outcome is what lets R1 (the repeat-alert
#: killer) and R2 (the critical-alert promoter) select actionable outcomes
#: instead of counting deliberately-suppressed expected events as chronic pages.
#: Only the deliberately non-actionable paths write a literal; every other
#: caller leaves `outcome=None`, and consumers MUST treat NULL (legacy rows and
#: unclassified producers included) as actionable — fail-open, so a producer
#: that forgets to classify can never hide a genuinely silent failure.
#: The lifecycle_* literals (#1781) are written by the notify chokepoint and the
#: shell producers, mirrored here so both vocabularies stay in one place;
#: `expected_suppressed` is the deployed spelling from #1837 (NOT
#: expected_suppression) — 25k+ production rows already carry it.
OUTCOME_ACTIONABLE = "actionable"
OUTCOME_EXPECTED_SUPPRESSED = "expected_suppressed"  # forward-test rows (V4.1.40 #239)
OUTCOME_BENIGN_CLOSE_LAG = "benign_close_lag"  # issue #783 suppress_telegram path
OUTCOME_LIFECYCLE_START = "lifecycle_start"
OUTCOME_LIFECYCLE_PROGRESS = "lifecycle_progress"
OUTCOME_LIFECYCLE_SUCCESS = "lifecycle_success"
OUTCOME_LIFECYCLE_RESOLVED = "lifecycle_resolved"

#: Hard ceiling on in-flight audit writes. Reached only when Postgres is stalled;
#: past it, rows are dropped (logged) rather than queued, so a DB outage can never
#: grow unbounded task state inside the executor process.
_MAX_PENDING = 256

#: Per-write timeout. Generous enough for a healthy local Postgres, short enough
#: that a hung write releases the semaphore instead of blocking the queue forever.
_WRITE_TIMEOUT_SECONDS = 5.0

#: Strong references to scheduled tasks. `asyncio` only holds weak references to
#: tasks, so without this set a write could be garbage-collected mid-flight.
_pending: set[asyncio.Task] = set()

#: Serialises audit writes so they consume at most one pooled connection at a time.
#: Created lazily because the executor builds its loop after import, and re-created
#: if the loop is ever replaced: an asyncio primitive binds to the loop that first
#: awaits it, so a stale one raises on every subsequent acquire. That failure is
#: caught and logged, but it would silently kill the ledger for the rest of the
#: process's life, so rebind instead.
_write_gate: asyncio.Semaphore | None = None
_write_gate_loop: asyncio.AbstractEventLoop | None = None


def _gate() -> asyncio.Semaphore:
    global _write_gate, _write_gate_loop
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover — _insert only runs on a loop
        running = None
    if _write_gate is None or running is not _write_gate_loop:
        _write_gate = asyncio.Semaphore(1)
        _write_gate_loop = running
    return _write_gate


def _message_hash(message: str | None) -> str | None:
    """Hash the message body the same way `notify.write_alert_fire` does.

    Suppression rows are recorded before their message is built (the callers return
    at the dedup gate), so `None` is a legitimate value and the column is nullable.
    """
    if message is None:
        return None
    try:
        return hashlib.sha256(message.encode()).hexdigest()
    except Exception:  # pragma: no cover — defensive; str.encode on a str cannot fail
        return None


async def _insert(row: dict[str, Any]) -> None:
    """Perform the INSERT. Every failure is logged and swallowed."""
    try:
        from sqlalchemy import text

        from src.database.connection import get_async_db
    except Exception as exc:  # pragma: no cover — sqlalchemy stubbed in some tests
        log.warning("alert_fires_import_failed: %s", exc)
        return

    sql = text(
        """
        INSERT INTO alert_fires
            (alert_type, subject_id, severity, delivery_action, delivered,
             outcome, source, message_hash, payload)
        VALUES (:alert_type, :subject_id, :severity, :delivery_action, :delivered,
                :outcome, :source, :message_hash, CAST(:payload AS jsonb))
        """
    )

    try:
        # The timeout wraps the semaphore acquisition as well as the write: if a
        # stalled Postgres is holding the gate, waiters must expire and drain the
        # pending set rather than queue behind it until `_MAX_PENDING` is hit.
        async with asyncio.timeout(_WRITE_TIMEOUT_SECONDS):
            async with _gate():
                async with get_async_db() as db:
                    await db.execute(sql, row)
    except asyncio.CancelledError:
        # Loop shutdown. The alert itself already went out; the ledger row is the
        # only casualty, and re-raising keeps cancellation semantics honest.
        raise
    except Exception as exc:
        log.warning(
            "alert_fires_write_failed: alert_type=%s subject_id=%s error=%s",
            row.get("alert_type"),
            row.get("subject_id"),
            exc,
        )


def record_fire(
    alert_type: str,
    subject_id: str,
    *,
    severity: str,
    delivery_action: str,
    delivered: bool,
    outcome: str | None = None,
    source: str = SOURCE_EXECUTOR,
    message: str | None = None,
    payload: dict | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Append one `alert_fires` row for this alert outcome, without blocking.

    Returns as soon as the write is scheduled — the caller never awaits the DB and
    never sees an exception from it. Call once per terminal outcome of an alert
    path: once where dedup suppresses the alert (`delivery_action=ACTION_DROP`,
    `delivered=False`), and once after the send attempt (`ACTION_IMMEDIATE`, with
    `delivered` reflecting whether the POST succeeded).

    `outcome` classifies the fire for #1781's R1/R2 selection and is only set on
    deliberately non-actionable paths (a page dropped on purpose); leaving it
    NULL keeps consumers treating the row as actionable.

    `loop` exists for the one alert that sends from a worker thread: the risk gate's
    persistent-unloaded-balance page (`risk._send_unloaded_persistent_telegram`)
    hands its POST to a daemon thread so a 10s HTTP call cannot stall every
    strategy's tick. `asyncio.get_running_loop()` raises off-loop, so that caller
    captures the executor's loop while still on it and passes it here; the row is
    then scheduled back onto that loop thread-safely. Without a loop from either
    source the call is a logged no-op — never a synchronous DB write, which would
    reintroduce exactly the blocking this design removes.

    `outcome` classifies the fire for #1781's R1/R2 selection (issues #1802's
    fix): only the deliberately non-actionable paths pass a literal — NULL keeps
    every consumer treating the row as actionable. The `lifecycle_*` stages are
    written by the notify chokepoint / shell producers; the engine only ever
    stamps `expected_suppressed` / `benign_close_lag` on drops that are
    known-safe by construction, so a genuinely silent failure stands out.
    """
    try:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # Synchronous context (unit tests, startup probes before the loop
                # runs, a worker thread with no loop handed in). The alert path
                # itself is unaffected; only the ledger row is skipped.
                log.debug(
                    "alert_fires_skipped_no_loop: alert_type=%s subject_id=%s",
                    alert_type,
                    subject_id,
                )
                return
        elif loop.is_closed():
            log.debug(
                "alert_fires_skipped_closed_loop: alert_type=%s subject_id=%s",
                alert_type,
                subject_id,
            )
            return

        if len(_pending) >= _MAX_PENDING:
            log.warning(
                "alert_fires_queue_full: dropping audit row alert_type=%s subject_id=%s pending=%d",
                alert_type,
                subject_id,
                len(_pending),
            )
            return

        try:
            encoded_payload = json.dumps(payload) if payload is not None else None
        except (TypeError, ValueError) as exc:
            log.warning("alert_fires_payload_unserializable: %s", exc)
            encoded_payload = None

        row = {
            "alert_type": str(alert_type),
            "subject_id": str(subject_id),
            "severity": str(severity),
            "delivery_action": str(delivery_action),
            "delivered": bool(delivered),
            "outcome": outcome,
            "source": str(source),
            "message_hash": _message_hash(message),
            "payload": encoded_payload,
        }

        try:
            on_loop_thread = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop_thread = False

        if on_loop_thread:
            task = loop.create_task(_insert(row))
            _pending.add(task)
            task.add_done_callback(_pending.discard)
        else:
            # Off-loop caller (the risk gate's daemon thread). The loop owns the
            # resulting task's lifetime, so no strong ref is needed here — and this
            # path is one-shot per seat per gap, so it cannot flood the queue the
            # way a hot-path alert could.
            asyncio.run_coroutine_threadsafe(_insert(row), loop)
    except Exception as exc:
        # Absolutely nothing about auditing may reach the caller's except-block and
        # be mistaken for a delivery failure.
        log.warning(
            "alert_fires_schedule_failed: alert_type=%s subject_id=%s error=%s",
            alert_type,
            subject_id,
            exc,
        )


async def audited_send(
    send: Awaitable[T],
    *,
    alert_type: str,
    subject_id: str,
    severity: str,
    source: str = SOURCE_EXECUTOR,
    message: str | None = None,
    payload: dict | None = None,
    outcome: str | None = None,
) -> T:
    """Await an existing send coroutine and record its outcome.

    For the one alert path that fires its send as a detached task
    (`_notify_leftover_legs`), there is no place to observe the boolean result
    inline. Wrapping the *existing* coroutine keeps that call's transport, timing,
    and message untouched while still yielding a `delivered` value for the ledger.
    """
    result = await send
    record_fire(
        alert_type,
        subject_id,
        severity=severity,
        delivery_action=ACTION_IMMEDIATE,
        delivered=bool(result),
        source=source,
        message=message,
        payload=payload,
        outcome=outcome,
    )
    return result
