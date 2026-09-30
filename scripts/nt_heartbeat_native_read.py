#!/usr/bin/env python3
"""Strict, read-only CrossTrade native reads for the NT heartbeat gate."""
from __future__ import annotations

import json
import math
import os
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE_URL = "https://app.crosstrade.io/v1/api"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 3.0
DEFAULT_RATE_PER_SECOND = 2.0
MAX_RATE_PER_SECOND = 3.0
_PAGINATION_KEYS = frozenset({"next", "nextPage", "next_page", "nextToken", "next_token", "hasMore", "has_more", "page", "pages", "offset"})


class NativeReadError(RuntimeError):
    """Sanitized read failure safe for durable receipts."""
    def __init__(self, code: str):
        if not isinstance(code, str) or not code or any(c not in "abcdefghijklmnopqrstuvwxyz_" for c in code):
            raise ValueError("invalid native read error code")
        self.code = code
        super().__init__(code)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise NativeReadError("redirect_refused")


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
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._interval
        if slot > now: time.sleep(slot - now)


def _reject_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result: raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json_loads(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_reject_constant, object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise NativeReadError("invalid_json") from exc


def _require_rows(value: Any, key: str, *, require_count: bool = False) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, dict) or value.get("success") is not True: raise NativeReadError("degraded_response")
    rows = value.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows): raise NativeReadError("malformed_rows")
    if require_count or "count" in value:
        count = value.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0 or count != len(rows): raise NativeReadError("count_mismatch")
    if any(key_name in value for key_name in _PAGINATION_KEYS): raise NativeReadError("pagination_incomplete")
    return tuple(rows)


def _require_account_name(value: Any, expected: str) -> None:
    if not isinstance(value, str) or value != expected: raise NativeReadError("account_identity_mismatch")


class NativeCrossTradeReader:
    """Synchronous fixed-host GET-only facade; no mutation or retry path."""
    def __init__(self, secret_key: str | None = None, *, opener: Callable[..., Any] | None = None):
        token = secret_key if secret_key is not None else os.environ.get("CROSSTRADE_SECRET_KEY", "")
        if not isinstance(token, str) or not token.strip(): raise NativeReadError("credential_unavailable")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in token): raise NativeReadError("credential_invalid")
        if opener is not None and not callable(opener): raise ValueError("opener must be callable")
        self._token = token; self._opener = opener or build_opener(_NoRedirect()).open
        self._limiter = _RateLimiter(DEFAULT_RATE_PER_SECOND)

    @staticmethod
    def _allowed(path: str) -> bool:
        if path in {"/accounts", "/accounts/snapshot", "/orders?activeOnly=true"}: return True
        parts = path.split("/")
        if len(parts) == 3 and parts[1] == "accounts":
            return bool(parts[2]) and "?" not in parts[2] and "#" not in parts[2]
        return (len(parts) == 4 and parts[1] == "accounts"
                and parts[3] in {"positions", "orders"}
                and "?" not in parts[2] and "#" not in parts[2])

    def _read_body(self, response: Any, content_length: int | None) -> bytes:
        deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
        chunks: list[bytes] = []
        total = 0
        while True:
            if deadline - time.monotonic() <= 0:
                raise NativeReadError("read_timeout")
            size = 65536 if content_length is None else min(65536, content_length - total)
            if size <= 0:
                break
            try:
                chunk = response.read(size)
            except (TimeoutError, OSError):
                raise NativeReadError("transport_error") from None
            if not isinstance(chunk, bytes):
                raise NativeReadError("malformed_body")
            if not chunk:
                if content_length is not None and total != content_length:
                    raise NativeReadError("truncated_body")
                break
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES or (content_length is not None and total > content_length):
                raise NativeReadError("response_too_large")
            chunks.append(chunk)
            if content_length is not None and total == content_length:
                break
        if content_length == 0:
            raise NativeReadError("invalid_content_length")
        return b"".join(chunks)

    def _get(self, path: str) -> Any:
        if not isinstance(path, str) or not self._allowed(path):
            raise NativeReadError("invalid_route")
        request = Request(BASE_URL + path, method="GET", headers={
            "Authorization": "Bearer " + self._token,
            "Accept": "application/json",
        })
        self._limiter.wait()
        try:
            with self._opener(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                if response.getcode() != 200:
                    raise NativeReadError("http_status")
                raw_length = response.headers.get("Content-Length")
                content_length = None
                if raw_length is not None:
                    if not isinstance(raw_length, str) or not raw_length.isdecimal():
                        raise NativeReadError("invalid_content_length")
                    content_length = int(raw_length)
                    if content_length <= 0:
                        raise NativeReadError("invalid_content_length")
                    if content_length > MAX_RESPONSE_BYTES:
                        raise NativeReadError("response_too_large")
                body = self._read_body(response, content_length)
        except NativeReadError: raise
        except HTTPError as exc: raise NativeReadError("http_status") from exc
        except (URLError, TimeoutError, OSError): raise NativeReadError("transport_error") from None
        return _json_loads(body)

    def get_accounts(self, *, raise_on_degraded: bool = True) -> dict[str, Any]:
        if raise_on_degraded is not True: raise NativeReadError("strict_read_required")
        value = self._get("/accounts"); rows = _require_rows(value, "accounts"); names: set[str] = set(); ids: set[int] = set()
        for row in rows:
            name, native_id = row.get("name"), row.get("id")
            if not isinstance(name, str) or not name or name in names or isinstance(native_id, bool) or not isinstance(native_id, int) or native_id < 0 or native_id in ids: raise NativeReadError("account_inventory_invalid")
            names.add(name); ids.add(native_id)
        return value

    def get_account_detail(self, account_name: str, *, raise_on_degraded: bool = True) -> dict[str, Any]:
        if raise_on_degraded is not True: raise NativeReadError("strict_read_required")
        if not isinstance(account_name, str) or not account_name: raise NativeReadError("account_name_invalid")
        value = self._get("/accounts/" + quote(account_name, safe=""))
        if not isinstance(value, dict) or value.get("success") is not True: raise NativeReadError("degraded_response")
        _require_account_name(value.get("name"), account_name); return value

    def _rows(self, account_name: str, key: str) -> list[dict[str, Any]]:
        if not isinstance(account_name, str) or not account_name: raise NativeReadError("account_name_invalid")
        rows = _require_rows(self._get("/accounts/" + quote(account_name, safe="") + "/" + key), key)
        for row in rows: _require_account_name(row.get("account"), account_name)
        return list(rows)

    def get_positions(self, account_name: str, *, raise_on_degraded: bool = True) -> list[dict[str, Any]]:
        if raise_on_degraded is not True: raise NativeReadError("strict_read_required")
        return self._rows(account_name, "positions")

    def get_orders(self, account_name: str, *, raise_on_degraded: bool = True) -> list[dict[str, Any]]:
        if raise_on_degraded is not True: raise NativeReadError("strict_read_required")
        return self._rows(account_name, "orders")

    def read_full_snapshot(self, *, raise_on_degraded: bool = True) -> dict[str, Any]:
        if raise_on_degraded is not True: raise NativeReadError("strict_read_required")
        value = self._get("/accounts/snapshot")
        if not isinstance(value, dict) or value.get("success") is not True or value.get("type") != "snapshot": raise NativeReadError("degraded_response")
        accounts = value.get("accounts")
        if not isinstance(accounts, list) or any(not isinstance(item, dict) for item in accounts): raise NativeReadError("malformed_snapshot")
        if any(key in value for key in _PAGINATION_KEYS): raise NativeReadError("pagination_incomplete")
        seen: set[str] = set()
        seen_ids: set[int] = set()
        for item in accounts:
            account, positions = item.get("account"), item.get("positions")
            if not isinstance(account, dict) or not isinstance(positions, list): raise NativeReadError("malformed_snapshot")
            name = account.get("name")
            native_id = account.get("id")
            if (not isinstance(name, str) or not name or name in seen
                    or isinstance(native_id, bool) or not isinstance(native_id, int)
                    or native_id < 0 or native_id in seen_ids
                    or account.get("type") != "NinjaTrader.Cbi.Account"
                    or account.get("status") != "Enabled"
                    or account.get("connectionStatus") != "Connected"
                    or account.get("isAccountFlat") is not True):
                raise NativeReadError("account_inventory_invalid")
            seen.add(name)
            seen_ids.add(native_id)
            for position in positions:
                if not isinstance(position, dict): raise NativeReadError("malformed_snapshot")
                if "account" in position: _require_account_name(position["account"], name)
        return value

    def get_all_orders(self, *, raise_on_degraded: bool = True) -> dict[str, Any]:
        if raise_on_degraded is not True: raise NativeReadError("strict_read_required")
        value = self._get("/orders?activeOnly=true"); rows = _require_rows(value, "orders", require_count=True)
        for row in rows:
            if not isinstance(row.get("account"), str) or not row["account"]: raise NativeReadError("account_identity_missing")
        return value
