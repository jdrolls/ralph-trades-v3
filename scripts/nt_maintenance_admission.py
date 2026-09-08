"""Bounded NinjaTrader maintenance admission gate (#1616).

The adapter intentionally exposes only database-owned transitions.  A provider
must register an entry before dispatching it; exits and cancels remain outside
this new-entry gate.  This module cannot establish global containment until all
registered providers use :func:`acquire_entry_admission`.

Callers pass an already-authenticated psycopg2 connection.  The migration grants
the connection's role exactly one of the maintenance-owner, entry-producer, or
trusted-evidence-reconciler capabilities; no caller-controlled role argument is
accepted here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class Hold:
    hold_id: UUID
    host: str
    state: str
    requested_by: str
    requested_at: datetime
    activated_at: datetime | None
    released_at: datetime | None
    release_evidence_id: str | None


class AdmissionDenied(RuntimeError):
    """A requested or active hold rejected a new entry admission."""


def _call(connection: Any, sql: str, args: tuple[Any, ...], *, commit: bool = True) -> Any:
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, args)
            row = cursor.fetchone()
            if not row:
                raise RuntimeError("maintenance function returned no row")
            value = row[0]
        if commit:
            connection.commit()
        return value
    except Exception:
        connection.rollback()
        raise


def _hold_uuid(value: Any) -> UUID:
    """Accept stock psycopg2 UUID text without installing global typecasters."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            parsed = UUID(value)
            if str(parsed) == value:
                return parsed
        except ValueError:
            pass
    raise RuntimeError("maintenance hold returned malformed id")


def _strict_bool(value: Any) -> bool:
    if type(value) is not bool:
        raise RuntimeError("maintenance function returned malformed boolean")
    return value


def acquire_entry_admission(connection: Any, host: str, producer_id: str, dispatch_id: str) -> str:
    """Atomically register a new entry, or raise when a host hold exists."""
    admitted = _call(connection, "SELECT public.nt_acquire_entry_admission(%s,%s,%s)",
                     (host, producer_id, dispatch_id))
    if type(admitted) is not bool:
        raise RuntimeError("maintenance admission returned malformed result")
    if not admitted:
        raise AdmissionDenied(f"new entry denied by maintenance hold for host {host!r}")
    return dispatch_id


def finish_entry_admission(connection: Any, host: str, producer_id: str,
                           dispatch_id: str, confirmed_outcome: str) -> bool:
    """Finish only a definitive rejection before dispatch.

    Accepted, unknown, malformed, or timeout outcomes return ``False`` and leave the
    admission open.  A trusted reconciler must later record proof explicitly.
    """
    return _strict_bool(_call(connection, "SELECT public.nt_finish_entry_admission(%s,%s,%s,%s)",
                              (host, producer_id, dispatch_id, confirmed_outcome)))


def reconcile_entry_admission(connection: Any, dispatch_id: str, confirmed_outcome: str,
                              evidence_id: str) -> bool:
    """Resolve an uncertain admission using the separate reconciler role."""
    return _strict_bool(_call(connection, "SELECT public.nt_reconcile_entry_admission(%s,%s,%s)",
                              (dispatch_id, confirmed_outcome, evidence_id)))


def request_maintenance_hold(connection: Any, host: str, requested_by: str) -> UUID:
    """Create or return the current durable requested hold for ``host``."""
    hold_id = _call(connection, "SELECT public.nt_request_maintenance_hold(%s,%s)",
                    (host, requested_by))
    return _hold_uuid(hold_id)


def activate_after_drain(connection: Any, host: str, hold_id: UUID) -> bool:
    """Activate only after every registered admission has resolved."""
    return _strict_bool(_call(connection, "SELECT public.nt_activate_after_drain(%s,%s)",
                              (host, str(hold_id))))


def register_producer(connection: Any, host: str, producer_id: str, producer_role: str) -> bool:
    """Bind a producer id and host to a database-authenticated producer role."""
    return _strict_bool(_call(connection, "SELECT public.nt_register_producer(%s,%s,%s)",
                              (host, producer_id, producer_role)))


def record_release_readiness(connection: Any, host: str, hold_id: UUID, evidence_id: str,
                             evidence_at: datetime | None = None) -> bool:
    """Record independent trusted evidence that makes release eligible."""
    when = datetime.now(timezone.utc) if evidence_at is None else evidence_at
    if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("readiness evidence timestamp must be timezone-aware")
    when = when.astimezone(timezone.utc)
    return _strict_bool(_call(connection, "SELECT public.nt_record_release_readiness(%s,%s,%s,%s)",
                              (host, str(hold_id), evidence_id, when)))


def explicit_release(connection: Any, host: str, hold_id: UUID, evidence_id: str) -> bool:
    """Release only with evidence previously recorded by the reconciler."""
    return _strict_bool(_call(connection, "SELECT public.nt_explicit_release(%s,%s,%s)",
                              (host, str(hold_id), evidence_id)))


def read_hold(connection: Any, host: str) -> Hold | None:
    """Read the latest host hold; malformed state is rejected by SQL constraints."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM public.nt_read_hold(%s)", (host,))
            row = cursor.fetchone()
    except Exception:
        connection.rollback()
        raise
    try:
        if row is None:
            return None
        if len(row) != 8:
            raise RuntimeError("maintenance hold returned malformed row")
        hold = Hold(_hold_uuid(row[0]), *row[1:])
        for timestamp in (hold.requested_at, hold.activated_at, hold.released_at):
            if timestamp is not None and (not isinstance(timestamp, datetime)
                    or timestamp.tzinfo is None or timestamp.utcoffset() is None):
                raise RuntimeError("maintenance hold returned malformed timestamp")
        if hold.requested_at is None:
            raise RuntimeError("maintenance hold missing request timestamp")
        if (not isinstance(hold.hold_id, UUID) or hold.state not in {"requested", "active", "released"}
                or not isinstance(hold.host, str) or not hold.host
                or not isinstance(hold.requested_by, str) or not hold.requested_by):
            raise RuntimeError("malformed maintenance hold state; refusing to proceed")
        return hold
    except Exception:
        connection.rollback()
        raise
