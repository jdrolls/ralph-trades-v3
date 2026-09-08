"""Bounded #1660 Phase 1 shadow evidence for normal CrossTrade entries.

This module is intentionally observational. It schedules evidence work but never
awaits it, never returns a decision to the executor, and never persists a broker
fill claim. Phase 0 requires ``execution_intents.live_order_id``; therefore an
intent task waits for the existing post-dispatch ``live_orders`` receipt before
writing. A pre-dispatch schedule is not a durable-before-send guarantee.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

log = logging.getLogger(__name__)

MAX_IN_FLIGHT = 32
ANCHOR_TIMEOUT_SECONDS = 15.0
LOCK_TIMEOUT = "100ms"
STATEMENT_TIMEOUT = "250ms"
MAX_ERROR_CHARS = 512

_URL_RE = re.compile(r"https?://[^\s'\"]+", re.IGNORECASE)
_SECRET_RE = re.compile(
    r"(?i)\b(secret(?:[_-]?key)?|api[_-]?key|authorization|token)\b\s*[:=]\s*[^\s,;]+"
)
_RAW_SIGNAL_RE = re.compile(r"(?i)(raw\s+signal|command\s*=|order_id\s*=)")


@dataclass
class ShadowExecutionIntent:
    """One in-memory correlation identifier for a normal CrossTrade entry."""

    id: str
    source_account: str
    canonical_contract: str
    requested_action: str
    requested_quantity: int
    created_at: datetime
    anchor: asyncio.Future[int | None] | None = None
    intent_task: asyncio.Task[bool] | None = None
    previous_attempt_task: asyncio.Task[bool] | None = None
    next_attempt_number: int = 1


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _scrub_error(value: Any) -> str | None:
    """Return bounded diagnostic text with webhook/signal/secret material removed."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if _RAW_SIGNAL_RE.search(text):
        return "[redacted-signal]"
    if _SECRET_RE.search(text) or re.search(r"(?i)\bauthorization\b", text):
        return "[redacted-secret]"
    text = _URL_RE.sub("[redacted-url]", text)
    return text[:MAX_ERROR_CHARS]


def build_transport_record(
    *,
    execution_intent_id: str,
    attempt_number: int,
    outcome: str,
    error: Any = None,
    attempted_at: datetime | None = None,
) -> dict[str, Any]:
    """Map a CrossTrade return into transport evidence, never fill evidence."""
    attempted_at = attempted_at or _utc_now()
    if attempted_at.tzinfo is None:
        attempted_at = attempted_at.replace(tzinfo=timezone.utc)
    else:
        attempted_at = attempted_at.astimezone(timezone.utc)

    normalized = str(outcome or "Unknown")
    if normalized == "Sent":
        state = "accepted"
        accepted_at: datetime | None = attempted_at
        completed_at: datetime | None = None
    elif normalized == "Rejected":
        state = "rejected"
        accepted_at = None
        completed_at = attempted_at
    else:
        state = "uncertain"
        accepted_at = None
        completed_at = None

    payload = {"transport_outcome": normalized}
    detail = _scrub_error(error)
    if detail is not None:
        payload["detail"] = detail

    return {
        "id": str(uuid.uuid4()),
        "execution_intent_id": execution_intent_id,
        "attempt_number": attempt_number,
        "transport_name": "CrossTrade",
        "attempted_at": attempted_at,
        "transport_state": state,
        "transport_accepted_at": accepted_at,
        "completed_at": completed_at,
        "transport_response": json.dumps(payload, separators=(",", ":")),
    }


def persist_intent(session_factory: Callable[[], Any], record: dict[str, Any], *, logger) -> bool:
    """Append an intent through its own short-lived DB session; never raise."""
    try:
        from sqlalchemy import text

        with session_factory() as session:
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
            session.execute(text("""
                INSERT INTO public.execution_intents
                    (id, live_order_id, source_account, canonical_contract,
                     requested_action, requested_quantity, created_at)
                VALUES
                    (:id, :live_order_id, :source_account, :canonical_contract,
                     :requested_action, :requested_quantity, :created_at)
                ON CONFLICT (live_order_id) DO NOTHING
            """), record)
        return True
    except Exception as exc:
        logger.warning("execution_ledger_intent_write_failed: %s", type(exc).__name__)
        return False


def persist_transport_attempt(
    session_factory: Callable[[], Any], record: dict[str, Any], *, logger
) -> bool:
    """Append one transport outcome through its own short-lived DB session."""
    try:
        from sqlalchemy import text

        with session_factory() as session:
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
            session.execute(text("""
                INSERT INTO public.execution_transport_attempts
                    (id, execution_intent_id, attempt_number, transport_name,
                     attempted_at, transport_state, transport_accepted_at,
                     completed_at, transport_response)
                VALUES
                    (:id, :execution_intent_id, :attempt_number, :transport_name,
                     :attempted_at, :transport_state, :transport_accepted_at,
                     :completed_at, CAST(:transport_response AS jsonb))
                ON CONFLICT (execution_intent_id, attempt_number) DO NOTHING
            """), record)
        return True
    except Exception as exc:
        logger.warning("execution_ledger_attempt_write_failed: %s", type(exc).__name__)
        return False


class ShadowExecutionLedger:
    """Bounded non-awaited writer graph for one executor instance."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] | None = None,
        max_in_flight: int = MAX_IN_FLIGHT,
        logger: logging.Logger | None = None,
    ) -> None:
        if session_factory is None:
            from src.database.connection import get_db

            session_factory = get_db
        self._session_factory = session_factory
        self._max_in_flight = max(0, int(max_in_flight))
        self._logger = logger or log
        self._tasks: set[asyncio.Task[bool]] = set()

    def _schedule(self, coroutine: Any, *, label: str) -> asyncio.Task[bool] | None:
        """Track one task strongly and drop ledger work at bounded capacity."""
        try:
            for task in tuple(self._tasks):
                if task.done():
                    self._tasks.discard(task)
            if len(self._tasks) >= self._max_in_flight:
                self._logger.warning(
                    "execution_ledger_dropped_saturated: label=%s pending=%d limit=%d",
                    label,
                    len(self._tasks),
                    self._max_in_flight,
                )
                coroutine.close()
                return None
            task = asyncio.create_task(coroutine, name=f"execution-ledger-{label}")
            self._tasks.add(task)
            task.add_done_callback(self._task_done)
            return task
        except Exception as exc:
            self._logger.warning(
                "execution_ledger_schedule_failed: label=%s error=%s",
                label,
                type(exc).__name__,
            )
            try:
                coroutine.close()
            except Exception:
                pass
            return None

    def _task_done(self, task: asyncio.Task[bool]) -> None:
        self._tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            self._logger.warning("execution_ledger_task_cancelled")
        except Exception as exc:
            self._logger.warning("execution_ledger_task_failed: %s", type(exc).__name__)

    def begin_intent(
        self,
        *,
        source_account: str,
        canonical_contract: str,
        requested_action: str,
        requested_quantity: int,
    ) -> ShadowExecutionIntent:
        """Schedule intent persistence before dispatch without awaiting it."""
        created_at = _utc_now()
        intent = ShadowExecutionIntent(
            id=str(uuid.uuid4()),
            source_account=str(source_account or ""),
            canonical_contract=str(canonical_contract or ""),
            requested_action=str(requested_action or ""),
            requested_quantity=int(requested_quantity or 0),
            created_at=created_at,
        )
        try:
            intent.anchor = asyncio.get_running_loop().create_future()
            intent.intent_task = self._schedule(
                self._persist_intent_after_anchor(intent), label=f"intent-{intent.id[:8]}"
            )
        except Exception as exc:
            self._logger.warning("execution_ledger_intent_schedule_failed: %s", type(exc).__name__)
        return intent

    def resolve_live_order(self, intent: ShadowExecutionIntent, live_order_id: int | None) -> None:
        """Release a pre-scheduled writer after existing live_orders persistence."""
        try:
            if intent.anchor is not None and not intent.anchor.done():
                intent.anchor.set_result(live_order_id if isinstance(live_order_id, int) and live_order_id > 0 else None)
        except Exception as exc:
            self._logger.warning("execution_ledger_anchor_release_failed: %s", type(exc).__name__)

    def record_transport(
        self, intent: ShadowExecutionIntent, *, outcome: str, error: Any = None
    ) -> None:
        """Schedule one FK-ordered transport receipt without affecting dispatch."""
        try:
            attempt_number = intent.next_attempt_number
            intent.next_attempt_number += 1
            record = build_transport_record(
                execution_intent_id=intent.id,
                attempt_number=attempt_number,
                outcome=outcome,
                error=error,
            )
            task = self._schedule(
                self._persist_attempt_after_intent(
                    intent.intent_task, intent.previous_attempt_task, record
                ),
                label=f"attempt-{intent.id[:8]}-{attempt_number}",
            )
            if task is not None:
                intent.previous_attempt_task = task
        except Exception as exc:
            self._logger.warning("execution_ledger_attempt_schedule_failed: %s", type(exc).__name__)

    async def _persist_intent_after_anchor(self, intent: ShadowExecutionIntent) -> bool:
        if intent.anchor is None:
            return False
        try:
            live_order_id = await asyncio.wait_for(
                asyncio.shield(intent.anchor), timeout=ANCHOR_TIMEOUT_SECONDS
            )
        except Exception as exc:
            self._logger.warning("execution_ledger_intent_anchor_unavailable: %s", type(exc).__name__)
            return False
        if live_order_id is None:
            return False
        record = {
            "id": intent.id,
            "live_order_id": live_order_id,
            "source_account": intent.source_account,
            "canonical_contract": intent.canonical_contract,
            "requested_action": intent.requested_action,
            "requested_quantity": intent.requested_quantity,
            "created_at": intent.created_at,
        }
        try:
            return bool(
                await asyncio.to_thread(
                    persist_intent, self._session_factory, record, logger=self._logger
                )
            )
        except Exception as exc:
            self._logger.warning("execution_ledger_intent_thread_failed: %s", type(exc).__name__)
            return False

    async def _persist_attempt_after_intent(
        self,
        intent_task: asyncio.Task[bool] | None,
        previous_attempt_task: asyncio.Task[bool] | None,
        record: dict[str, Any],
    ) -> bool:
        if intent_task is None:
            return False
        try:
            intent_persisted = await intent_task
        except Exception:
            return False
        if not intent_persisted:
            return False
        if previous_attempt_task is not None:
            try:
                await previous_attempt_task
            except Exception:
                pass
        try:
            return bool(
                await asyncio.to_thread(
                    persist_transport_attempt,
                    self._session_factory,
                    record,
                    logger=self._logger,
                )
            )
        except Exception as exc:
            self._logger.warning("execution_ledger_attempt_thread_failed: %s", type(exc).__name__)
            return False

    async def drain_for_test(self) -> None:
        """Await currently tracked tasks for hermetic tests only."""
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
