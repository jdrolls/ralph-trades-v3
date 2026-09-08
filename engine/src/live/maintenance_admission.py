"""Authoritative provider entry admission for the live executor (#1616)."""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Any, Callable

import psycopg2

AUTHORITATIVE_HOST = "nt-windows"
AUTHORITATIVE_PRODUCER = "ralph-live-entry"
PRODUCER_DSN_ENV = "NT_ENTRY_PRODUCER_DATABASE_URL"


class MaintenanceAdmissionDenied(RuntimeError):
    """A durable requested/active hold denied a new entry."""


@dataclass(frozen=True)
class EntryAdmission:
    host: str
    producer_id: str
    dispatch_id: str


class EntryAdmissionGate:
    """Small synchronous DB adapter used through ``asyncio.to_thread``.

    The DSN is intentionally separate from the normal application database
    credentials. Missing credentials or any DB error fails closed before a
    provider request is sent.
    """

    def __init__(self, connection_factory: Callable[[], Any] | None = None):
        self._connection_factory = connection_factory or self._from_env

    @staticmethod
    def _from_env() -> Any:
        dsn = os.environ.get(PRODUCER_DSN_ENV, "").strip()
        if not dsn:
            raise RuntimeError(f"{PRODUCER_DSN_ENV} is required for live entry admission")
        return psycopg2.connect(dsn, connect_timeout=5)

    def _call(self, sql: str, args: tuple[Any, ...], expected_type: type | None = None) -> Any:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, args)
                row = cursor.fetchone()
                if not row:
                    raise RuntimeError("maintenance admission returned no result")
                if expected_type is not None and type(row[0]) is not expected_type:
                    raise RuntimeError("malformed maintenance admission result")
            connection.commit()
            return row[0]
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def acquire(self) -> EntryAdmission:
        dispatch_id = str(uuid.uuid4())
        try:
            admitted = self._call(
                "SELECT public.nt_acquire_entry_admission(%s,%s,%s)",
                (AUTHORITATIVE_HOST, AUTHORITATIVE_PRODUCER, dispatch_id), expected_type=bool,
            )
        except Exception as exc:
            raise RuntimeError("entry admission unavailable; refusing provider dispatch") from exc
        if type(admitted) is not bool:
            raise RuntimeError("malformed entry admission result; refusing provider dispatch")
        if not admitted:
            raise MaintenanceAdmissionDenied(AUTHORITATIVE_HOST)
        return EntryAdmission(AUTHORITATIVE_HOST, AUTHORITATIVE_PRODUCER, dispatch_id)

    def finish(self, admission: EntryAdmission, outcome: str) -> bool:
        if not isinstance(admission, EntryAdmission) or not isinstance(admission.dispatch_id, str):
            raise RuntimeError("malformed entry admission handle")
        result = self._call(
            "SELECT public.nt_finish_entry_admission(%s,%s,%s,%s)",
            (admission.host, admission.producer_id, admission.dispatch_id, outcome), expected_type=bool,
        )
        if type(result) is not bool:
            raise RuntimeError("malformed entry completion result")
        return result
