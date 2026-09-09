"""Authoritative provider entry admission for the live executor (#1616)."""
from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

import psycopg2

AUTHORITATIVE_HOST = "nt-windows"
AUTHORITATIVE_PRODUCER = "ralph-live-entry"
PRODUCER_DSN_ENV = "NT_ENTRY_PRODUCER_DATABASE_URL"


class EntryProvider(str, Enum):
    CROSSTRADE = "crosstrade"
    TRADOVATE = "tradovate"


class EntryKind(str, Enum):
    SINGLE = "single"
    BRACKET = "bracket"


def validate_attempt_marker(value: str, *, max_length: int | None = 64) -> str:
    if (not isinstance(value, str) or not value or (max_length is not None and len(value) > max_length)
            or any(c.isspace() or c in ";=" for c in value)):
        raise ValueError("attempt marker must be a nonempty protocol-safe string within the provider limit")
    return value


def native_account_id(value: str | int) -> int:
    """Normalize the production LiveStrategy string without coercive casts."""
    if type(value) is int:
        result = value
    elif type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        result = int(value)
    else:
        raise ValueError("native account ID must be a canonical positive decimal integer")
    if not 0 < result <= 9223372036854775807:
        raise ValueError("native account ID is outside positive bigint range")
    return result


class MaintenanceAdmissionDenied(RuntimeError):
    """A durable requested/active hold denied a new entry."""


@dataclass(frozen=True)
class EntryAdmission:
    host: str
    producer_id: str
    dispatch_id: str
    account: str | None = None
    canonical_contract: str | None = None
    requested_action: str | None = None
    requested_quantity: int | None = None
    custom_order_id: str | None = None
    provider: EntryProvider = EntryProvider.CROSSTRADE
    native_account_id: int | None = None
    native_contract_id: int | None = None
    entry_kind: EntryKind | None = None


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

    def acquire(
        self, *, account: str | None = None, canonical_contract: str | None = None,
        requested_action: str | None = None, requested_quantity: int | None = None,
        custom_order_id: str | None = None,
        provider: EntryProvider = EntryProvider.CROSSTRADE,
        native_account_id: int | None = None, native_contract_id: int | None = None,
        entry_kind: EntryKind | None = None,
    ) -> EntryAdmission:
        dispatch_id = str(uuid.uuid4())
        if custom_order_id is None:
            custom_order_id = f"ralph-{dispatch_id}"
        validate_attempt_marker(custom_order_id, max_length=64 if provider is EntryProvider.TRADOVATE else None)
        if not isinstance(provider, EntryProvider):
            raise ValueError("typed entry provider required")
        if provider is EntryProvider.TRADOVATE:
            if (type(native_account_id) is not int or native_account_id <= 0
                    or type(native_contract_id) is not int or native_contract_id <= 0
                    or not isinstance(entry_kind, EntryKind)):
                raise ValueError("Tradovate requires native account, contract and entry kind")
        elif any(v is not None for v in (native_account_id, native_contract_id, entry_kind)):
            raise ValueError("CrossTrade does not accept Tradovate identity")
        fields = (account, canonical_contract, requested_action, requested_quantity, custom_order_id)
        if any(value is None for value in fields):
            raise ValueError("entry admission requires account, contract, action, quantity and custom_order_id")
        if type(requested_quantity) is not int or requested_quantity <= 0:
            raise ValueError("entry admission quantity must be positive")
        if requested_action not in {"Buy", "Sell"}:
            raise ValueError("entry admission action must be Buy or Sell")
        for value in (account, canonical_contract, custom_order_id):
            if not isinstance(value, str) or not value.strip() or any(c in value for c in ";=\r\n"):
                raise ValueError("entry admission identity is not protocol-safe")
        try:
            args = (AUTHORITATIVE_HOST, AUTHORITATIVE_PRODUCER, dispatch_id, account,
                    canonical_contract, requested_action, requested_quantity, custom_order_id)
            sql = "SELECT public.nt_acquire_entry_admission(%s,%s,%s,%s,%s,%s,%s,%s)"
            if provider is EntryProvider.TRADOVATE:
                args += (native_account_id, native_contract_id, entry_kind.value)
                sql = "SELECT public.nt_acquire_tradovate_entry_admission(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            admitted = self._call(sql, args, expected_type=bool)
        except Exception as exc:
            raise RuntimeError("entry admission unavailable; refusing provider dispatch") from exc
        if type(admitted) is not bool:
            raise RuntimeError("malformed entry admission result; refusing provider dispatch")
        if not admitted:
            raise MaintenanceAdmissionDenied(AUTHORITATIVE_HOST)
        return EntryAdmission(
            AUTHORITATIVE_HOST, AUTHORITATIVE_PRODUCER, dispatch_id, account,
            canonical_contract, requested_action, requested_quantity, custom_order_id,
            provider, native_account_id, native_contract_id, entry_kind,
        )

    def finish(self, admission: EntryAdmission, outcome: str) -> bool:
        if not isinstance(admission, EntryAdmission) or not isinstance(admission.dispatch_id, str):
            raise RuntimeError("malformed entry admission handle")
        if admission.provider is EntryProvider.TRADOVATE:
            raise RuntimeError("Tradovate admission requires independent native lifecycle evidence")
        result = self._call(
            "SELECT public.nt_finish_entry_admission(%s,%s,%s,%s)",
            (admission.host, admission.producer_id, admission.dispatch_id, outcome), expected_type=bool,
        )
        if type(result) is not bool:
            raise RuntimeError("malformed entry completion result")
        return result
