"""Best-effort, append-only containment lifecycle receipts.

This ledger is deliberately observational. It cannot prove a transition that was
lost before :meth:`ContainmentAudit.record` ran or during process loss, and it
never participates in a trade eligibility, halt, rearm, or broker decision.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from time import monotonic
from typing import Any, Callable, Mapping
from uuid import uuid4

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MAX_PENDING = 128
WRITE_TIMEOUT_SECONDS = 2.0
MAX_JSON_BYTES = 8_192
MAX_TEXT_LENGTH = 256
# These are joint constraints, not a fit guarantee: a snapshot with 64 valid
# items can still exceed MAX_JSON_BYTES. Oversize snapshots are rejected as a
# visible malformed loss; receipts are never silently truncated to imply complete
# evidence.
MAX_FOLLOWER_ACCOUNTS = 64
MAX_BINDINGS = 64

# Receipt state is intentionally not an arbitrary diagnostic object. Keeping this
# list small prevents callers from accidentally serializing broker responses,
# credentials, or complete runtime configuration into the audit ledger.
_ALLOWED_STATE_KEYS = frozenset({
    "active", "binding_changed", "cause", "error", "follower_entry_id",
    "follower_exit_id", "follower_position", "followers", "halted",
    "halted_routes", "reason", "source_entry_id", "source_exit_id",
    "route", "source_position", "state", "strategy_id", "streak",
})
_STRING_STATE_KEYS = frozenset({
    "cause", "error", "follower_entry_id", "follower_exit_id", "reason",
    "route", "source_entry_id", "source_exit_id", "state",
})
_BOOL_STATE_KEYS = frozenset({"active", "binding_changed", "halted"})
_INT_STATE_KEYS = frozenset({
    "follower_position", "followers", "halted_routes", "source_position",
    "strategy_id", "streak",
})

_POLICY_BOOL_KEYS = frozenset({
    "binding", "binding_enabled", "containment_enabled", "copy_enabled",
    "follower_enabled", "halt_enabled",
})
_POLICY_TEXT_KEYS = frozenset({
    "binding_id", "canonical_contract", "follower_account", "policy_id",
    "policy_version", "source_account", "strategy_type",
})
_POLICY_INT_KEYS = frozenset({"follower_count"})
_BINDING_KEYS = frozenset({
    "binding_id", "canonical_contract", "enabled", "follower_account",
    "halt_enabled", "source_account",
})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_text(value: Any, *, field: str, limit: int = MAX_TEXT_LENGTH) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"invalid {field}")
    return value


def _optional_text(value: Any, *, field: str, limit: int = MAX_TEXT_LENGTH) -> str | None:
    if value is None:
        return None
    return _safe_text(value, field=field, limit=limit)


def _freeze_state(value: Any) -> dict[str, str | int | bool]:
    """Copy only allowlisted scalar transition facts into an immutable object."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("state snapshot must be an object")

    frozen: dict[str, str | int | bool] = {}
    for key in sorted(value):
        if key not in _ALLOWED_STATE_KEYS:
            continue
        item = value[key]
        if key in _STRING_STATE_KEYS:
            frozen[key] = _safe_text(item, field=f"state.{key}")
        elif key in _BOOL_STATE_KEYS:
            if not isinstance(item, bool):
                raise ValueError(f"state.{key} must be boolean")
            frozen[key] = item
        elif key in _INT_STATE_KEYS:
            if not isinstance(item, int) or isinstance(item, bool):
                raise ValueError(f"state.{key} must be integer")
            frozen[key] = item
    return frozen


def _freeze_accounts(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("policy.follower_accounts must be a collection")
    if len(value) > MAX_FOLLOWER_ACCOUNTS:
        raise ValueError("policy.follower_accounts exceeds bound")
    return sorted({_safe_text(item, field="policy.follower_accounts") for item in value})


def _freeze_binding(value: Any) -> dict[str, str | bool]:
    if not isinstance(value, Mapping):
        raise ValueError("policy binding must be an object")
    frozen: dict[str, str | bool] = {}
    for key in sorted(value):
        if key not in _BINDING_KEYS:
            continue
        item = value[key]
        if key in {"enabled", "halt_enabled"}:
            if not isinstance(item, bool):
                raise ValueError(f"policy binding {key} must be boolean")
            frozen[key] = item
        else:
            frozen[key] = _safe_text(item, field=f"policy binding {key}")
    return frozen


def _freeze_policy(value: Any) -> dict[str, Any]:
    """Freeze policy identity without accepting unrestricted config or payloads.

    ``follower_accounts`` and ``bindings`` retain identities, rather than only a
    count, because two equally sized follower sets are not the same binding.
    Unknown keys are intentionally omitted, including raw broker/config objects.
    An absent policy remains ``{}``; no effective halt flag is invented.
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("policy snapshot must be an object")

    frozen: dict[str, Any] = {}
    for key in sorted(value):
        item = value[key]
        if key in _POLICY_BOOL_KEYS:
            if not isinstance(item, bool):
                raise ValueError(f"policy.{key} must be boolean")
            frozen[key] = item
        elif key in _POLICY_TEXT_KEYS:
            frozen[key] = _safe_text(item, field=f"policy.{key}")
        elif key in _POLICY_INT_KEYS:
            if not isinstance(item, int) or isinstance(item, bool) or item < 0:
                raise ValueError(f"policy.{key} must be a non-negative integer")
            frozen[key] = item
        elif key == "follower_accounts":
            frozen[key] = _freeze_accounts(item)
        elif key == "bindings":
            if not isinstance(item, (list, tuple)) or len(item) > MAX_BINDINGS:
                raise ValueError("policy.bindings exceeds bound or is not a list")
            frozen[key] = [_freeze_binding(binding) for binding in item]
    return frozen


def _canonical_json(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError("containment receipt exceeds byte bound")
    return encoded


class ContainmentAudit:
    """Schedule bounded serialized inserts without awaiting on the trading path.

    Sequences are allocated before validation and queueing. Thus health exposes
    evidence loss as a gap rather than making a dropped observation disappear.
    Duplicate epoch/sequence retries are accepted only for identical frozen
    content; a differing existing hash is an integrity failure and is never
    overwritten.
    """

    def __init__(
        self,
        *,
        epoch: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] = monotonic,
        max_pending: int = MAX_PENDING,
        write_timeout_seconds: float = WRITE_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(max_pending, int) or max_pending < 1:
            raise ValueError("max_pending must be positive")
        if write_timeout_seconds <= 0:
            raise ValueError("write_timeout_seconds must be positive")
        self.epoch = epoch or str(uuid4())
        # PostgreSQL casts this value to UUID. Validate at construction so an
        # invalid epoch cannot create a stream of doomed background tasks.
        try:
            from uuid import UUID
            UUID(self.epoch)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("epoch must be a UUID") from exc
        self._clock = clock
        self._monotonic = monotonic_clock
        self._max_pending = max_pending
        self._write_timeout_seconds = write_timeout_seconds
        self._next_sequence = 0
        self._pending: set[asyncio.Task[None]] = set()
        self._gate: asyncio.Semaphore | None = None
        self._gate_loop: asyncio.AbstractEventLoop | None = None
        self._losses: dict[str, int] = {}
        self._last_loss_log: float | None = None
        self._last_completed_sequence = 0

    def health(self) -> dict[str, Any]:
        """Return external queue/loss state without interacting with the DB queue.

        ``last_completed_sequence`` is the greatest successfully completed
        sequence, not a contiguous durability watermark. Consumers must combine
        it with this writer epoch, pending count, recorded losses, and DB
        sequence gaps to assess receipt evidence.
        """
        return {
            "epoch": self.epoch,
            "next_sequence": self._next_sequence,
            "last_completed_sequence": self._last_completed_sequence,
            "pending": len(self._pending),
            "losses": dict(self._losses),
        }

    def _loss(self, reason: str, sequence: int, exc: BaseException | None = None) -> None:
        self._losses[reason] = self._losses.get(reason, 0) + 1
        now = self._monotonic()
        if self._last_loss_log is None or now - self._last_loss_log >= 30.0:
            self._last_loss_log = now
            log.warning(
                "containment_audit_loss: reason=%s count=%d sequence=%d error=%s",
                reason,
                self._losses[reason],
                sequence,
                type(exc).__name__ if exc is not None else "none",
            )

    def _freeze_row(
        self,
        sequence: int,
        event_kind: str,
        outcome: str,
        *,
        strategy_id: int | None,
        source_account: str | None,
        follower_account: str | None,
        canonical_contract: str | None,
        before: Mapping[str, Any] | None,
        after: Mapping[str, Any] | None,
        policy_snapshot: Mapping[str, Any] | None,
        observed_at: datetime | None,
    ) -> dict[str, Any]:
        observed = observed_at if observed_at is not None else self._clock()
        if not isinstance(observed, datetime) or observed.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware datetime")
        if not isinstance(strategy_id, int) and strategy_id is not None:
            raise ValueError("strategy_id must be an integer or null")
        if isinstance(strategy_id, bool):
            raise ValueError("strategy_id must be an integer or null")
        row: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "process_epoch": self.epoch,
            "sequence": sequence,
            "observed_at": observed.astimezone(timezone.utc),
            "event_kind": _safe_text(event_kind, field="event_kind", limit=96),
            "outcome": _safe_text(outcome, field="outcome", limit=48),
            "strategy_id": strategy_id,
            "source_account": _optional_text(source_account, field="source_account"),
            "follower_account": _optional_text(follower_account, field="follower_account"),
            "canonical_contract": _optional_text(canonical_contract, field="canonical_contract", limit=128),
            "before_state": _freeze_state(before),
            "after_state": _freeze_state(after),
            "policy_snapshot": _freeze_policy(policy_snapshot),
        }
        hashed_row = {**row, "observed_at": row["observed_at"].isoformat()}
        row["receipt_hash"] = hashlib.sha256(_canonical_json(hashed_row).encode("utf-8")).hexdigest()
        return row

    def record(
        self,
        event_kind: str,
        outcome: str,
        *,
        strategy_id: int | None = None,
        source_account: str | None = None,
        follower_account: str | None = None,
        canonical_contract: str | None = None,
        before: Mapping[str, Any] | None = None,
        after: Mapping[str, Any] | None = None,
        policy_snapshot: Mapping[str, Any] | None = None,
        observed_at: datetime | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> int:
        """Allocate and schedule a receipt, swallowing ordinary telemetry failures."""
        self._next_sequence += 1
        sequence = self._next_sequence
        try:
            row = self._freeze_row(
                sequence, event_kind, outcome, strategy_id=strategy_id,
                source_account=source_account, follower_account=follower_account,
                canonical_contract=canonical_contract, before=before, after=after,
                policy_snapshot=policy_snapshot, observed_at=observed_at,
            )
        except Exception as exc:
            self._loss("malformed", sequence, exc)
            return sequence

        try:
            if loop is None:
                loop = asyncio.get_running_loop()
            if loop.is_closed() or not loop.is_running():
                self._loss("no_loop", sequence)
                return sequence
            if len(self._pending) >= self._max_pending:
                self._loss("queue_full", sequence)
                return sequence
            task = loop.create_task(self._insert(row))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)
        except RuntimeError as exc:
            self._loss("no_loop", sequence, exc)
        except Exception as exc:
            self._loss("schedule_failed", sequence, exc)
        return sequence

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._gate is None or self._gate_loop is not loop:
            self._gate = asyncio.Semaphore(1)
            self._gate_loop = loop
        return self._gate

    async def _insert(self, row: dict[str, Any]) -> None:
        try:
            from sqlalchemy import text
            from src.database.connection import get_async_db
            async with asyncio.timeout(self._write_timeout_seconds):
                async with self._semaphore():
                    async with get_async_db() as db:
                        result = await db.execute(text("""
                            INSERT INTO containment_events (
                                schema_version, process_epoch, sequence, observed_at,
                                event_kind, outcome, strategy_id, source_account,
                                follower_account, canonical_contract, before_state,
                                after_state, policy_snapshot, receipt_hash
                            ) VALUES (
                                :schema_version, CAST(:process_epoch AS uuid), :sequence, :observed_at,
                                :event_kind, :outcome, :strategy_id, :source_account,
                                :follower_account, :canonical_contract, CAST(:before_state AS jsonb),
                                CAST(:after_state AS jsonb), CAST(:policy_snapshot AS jsonb), :receipt_hash
                            ) ON CONFLICT (process_epoch, sequence) DO NOTHING
                            RETURNING receipt_hash
                        """), {
                            **row,
                            "before_state": _canonical_json(row["before_state"]),
                            "after_state": _canonical_json(row["after_state"]),
                            "policy_snapshot": _canonical_json(row["policy_snapshot"]),
                        })
                        inserted = result.scalar_one_or_none()
                        if inserted is None:
                            existing = await db.execute(text("""
                                SELECT receipt_hash FROM containment_events
                                WHERE process_epoch = CAST(:process_epoch AS uuid) AND sequence = :sequence
                            """), {"process_epoch": row["process_epoch"], "sequence": row["sequence"]})
                            if existing.scalar_one_or_none() != row["receipt_hash"]:
                                self._loss("integrity_conflict", row["sequence"])
                                return
            self._last_completed_sequence = max(self._last_completed_sequence, row["sequence"])
        except asyncio.CancelledError as exc:
            self._loss("cancelled", row["sequence"], exc)
            raise
        except TimeoutError as exc:
            self._loss("timeout", row["sequence"], exc)
        except Exception as exc:
            self._loss("insert_failed", row["sequence"], exc)
