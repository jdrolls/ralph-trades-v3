#!/usr/bin/env python3
"""Strict, read-only CrossTrade native account reader for the NT heartbeat gate.

This is deliberately a small HTTP facade.  It has no mutation method, no
caller-selected URL, no retries, and never turns an unavailable read into an
empty collection.  The credential is injected by the host configuration and
is never included in errors or returned data.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


BASE_URL = "https://app.crosstrade.io/v1/api"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 3.0
DEFAULT_RATE_PER_SECOND = 2.0
MAX_RATE_PER_SECOND = 3.0
_PAGINATION_KEYS = frozenset(
    {"next", "nextPage", "next_page", "nextToken", "next_token", "hasMore", "has_more", "page", "pages", "offset"}
)


class NativeReadError(RuntimeError):
    """Sanitized read failure; the message is safe for durable receipts."""

    def __init__(self, code: str):
        if not isinstance(code, str) or not code or any(ch not in "abcdefghijklmnopqrstuvwxyz_" for ch in code):
            raise ValueError("invalid native read error code")
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class _Response:
    status: int
    body: bytes


class _RateLimiter:
    def __init__(self, rate_per_second: float):
        if isinstance(rate_per_second, bool) or not isinstance(rate_per_second, (int, float)):
            raise ValueError("rate must be numeric")
        if not math.isfinite(rate_per_second) or not 0 < rate_per_second <= MAX_RATE_PER_SECOND:
            raise ValueError("rate must be between 0 and 3 requests per second")
        self._interval = 1.0 / float(rate_per_second)
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        # Reserve a slot under the lock. Sleeping outside the lock lets bounded
        # account workers make progress while retaining one shared rate budget.
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._interval
        delay = slot - now
        if delay > 0:
            time.sleep(delay)


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON number")


def _json_loads(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise NativeReadError("invalid_json") from exc


def _require_success_envelope(value: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(value, dict) or value.get("success") is not True:
        raise NativeReadError("degraded_response")
    rows = value.get(key)
    if not isinstance(rows, list):
        raise NativeReadError("malformed_rows")
    if "count" in value and (isinstance(value["count"], bool) or not isinstance(value["count"], int)
                              or value["count"] < 0 or value["count"] != len(rows)):
        raise NativeReadError("count_mismatch")
    if any(k in value for k in _PAGINATION_KEYS):
        raise NativeReadError("pagination_incomplete")
    if any(not isinstance(row, dict) for row in rows):
        raise NativeReadError("malformed_row")
    return rows


def _require_account(value: Any, account: str) -> None:
    if not isinstance(value, str) or value != account:
        raise NativeReadError("account_identity_mismatch")


class NativeCrossTradeReader:
    """Synchronous strict GET-only facade with a fixed CrossTrade endpoint."""

    def __init__(
        self,
        secret_key: str | None = None,
        *,
        opener: Callable[..., Any] = urlopen,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        # Explicit injection is for the privileged host configuration and
        # hermetic tests; request data cannot select or override this value.
        token = secret_key if secret_key is not None else os.environ.get("CROSSTRADE_SECRET_KEY", "")
        if not isinstance(token, str) or not token.strip():
            raise NativeReadError("credential_unavailable")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in token):
            raise NativeReadError("credential_invalid")
        if opener is not urlopen and not callable(opener):
            raise ValueError("opener must be callable")
        self._token = token
        self._opener = opener
        self._clock = clock
        self._sleeper = sleeper
        self._limiter = _RateLimiter(DEFAULT_RATE_PER_SECOND)

    def _get(self, path: str) -> Any:
        if not isinstance(path, str) or not path.startswith("/accounts"):
            raise NativeReadError("invalid_route")
        request = Request(
            BASE_URL + path,
            method="GET",
            headers={"Authorization": "Bearer " + self._token, "Accept": "application/json"},
        )
        self._limiter.wait()
        try:
            with self._opener(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                status = response.getcode()
                if status != 200:
                    raise NativeReadError("http_status")
                length = response.headers.get("Content-Length")
                if length is not None:
                    try:
                        if int(length) > MAX_RESPONSE_BYTES:
                            raise NativeReadError("response_too_large")
                    except ValueError:
                        raise NativeReadError("invalid_content_length") from None
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except NativeReadError:
            raise
        except HTTPError as exc:
            raise NativeReadError("http_status") from exc
        except (URLError, TimeoutError, OSError):
            raise NativeReadError("transport_error") from None
        if len(body) > MAX_RESPONSE_BYTES:
            raise NativeReadError("response_too_large")
        return _json_loads(body)

    def get_accounts(self) -> list[dict[str, Any]]:
        value = self._get("/accounts")
        if isinstance(value, list):
            rows = value
        else:
            rows = _require_success_envelope(value, "accounts")
        names: set[str] = set()
        native_ids: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise NativeReadError("malformed_row")
            name = row.get("name")
            native_id = row.get("id")
            if (not isinstance(name, str) or not name or name in names
                    or isinstance(native_id, bool) or not isinstance(native_id, int)
                    or native_id < 0 or native_id in native_ids):
                raise NativeReadError("account_inventory_invalid")
            names.add(name)
            native_ids.add(native_id)
        return rows

    def get_account_detail(self, account_name: str) -> dict[str, Any]:
        if not isinstance(account_name, str) or not account_name:
            raise NativeReadError("account_name_invalid")
        value = self._get("/accounts/" + quote(account_name, safe=""))
        if not isinstance(value, dict) or value.get("success") is not True:
            raise NativeReadError("degraded_response")
        _require_account(value.get("name"), account_name)
        return value

    def _rows(self, account_name: str, key: str) -> list[dict[str, Any]]:
        if not isinstance(account_name, str) or not account_name:
            raise NativeReadError("account_name_invalid")
        value = self._get("/accounts/" + quote(account_name, safe="") + "/" + key)
        rows = _require_success_envelope(value, key)
        for row in rows:
            _require_account(row.get("account"), account_name)
        return rows

    def get_positions(self, *, account_name: str, raise_on_degraded: bool) -> list[dict[str, Any]]:
        if raise_on_degraded is not True:
            raise NativeReadError("strict_read_required")
        return self._rows(account_name, "positions")

    def get_orders(self, *, account_name: str, raise_on_degraded: bool) -> list[dict[str, Any]]:
        if raise_on_degraded is not True:
            raise NativeReadError("strict_read_required")
        return self._rows(account_name, "orders")
