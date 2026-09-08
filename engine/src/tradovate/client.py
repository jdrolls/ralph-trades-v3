"""
Tradovate REST API Client

Wraps all Tradovate HTTP calls with:
- Automatic auth header injection
- Rate limiting (~80 req/min, ~5000 req/hr)
- Retry with exponential backoff
- Request/response logging
"""

import asyncio
import logging
import time
from typing import Any, Optional

import httpx

from src.tradovate.auth import TradovateAuth

log = logging.getLogger(__name__)

# Rate limit: 80 requests per minute (conservative under 5000/hr)
MAX_REQUESTS_PER_MINUTE = 75
REQUEST_INTERVAL = 60.0 / MAX_REQUESTS_PER_MINUTE  # ~0.8s between requests


class TradovateClient:
    """HTTP client for Tradovate REST API with rate limiting and retry."""

    def __init__(self, auth: Optional[TradovateAuth] = None):
        self.auth = auth or TradovateAuth()
        self._last_request_time = 0.0
        self._request_count = 0
        self._minute_start = 0.0
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=30)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _rate_limit(self) -> None:
        """Enforce rate limiting."""
        now = time.time()

        # Reset counter every minute
        if now - self._minute_start >= 60:
            self._request_count = 0
            self._minute_start = now

        # If approaching limit, wait
        if self._request_count >= MAX_REQUESTS_PER_MINUTE:
            wait = 60 - (now - self._minute_start)
            if wait > 0:
                log.debug("rate_limit_waiting: wait_seconds=%s", round(wait, 1))
                await asyncio.sleep(wait)
                self._request_count = 0
                self._minute_start = time.time()

        # Minimum interval between requests
        elapsed = now - self._last_request_time
        if elapsed < REQUEST_INTERVAL:
            await asyncio.sleep(REQUEST_INTERVAL - elapsed)

        self._last_request_time = time.time()
        self._request_count += 1

    async def _request(
        self,
        method: str,
        path: str,
        base_url: Optional[str] = None,
        max_retries: int = 3,
        **kwargs: Any,
    ) -> dict:
        """Make an authenticated API request with retry logic."""
        url = f"{base_url or self.auth.base_url}{path}"

        for attempt in range(max_retries):
            await self._rate_limit()

            token = await self.auth.get_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                **kwargs.pop("headers", {}),
            }

            client = await self._get_client()

            try:
                resp = await client.request(
                    method, url, headers=headers, **kwargs
                )

                if resp.status_code == 401:
                    # Token expired mid-flight, re-auth
                    log.warning("token_expired_refreshing: attempt=%d", attempt)
                    self.auth.invalidate()
                    continue

                if resp.status_code == 429:
                    # Rate limited by server
                    retry_after = int(resp.headers.get("Retry-After", 5))
                    log.warning("server_rate_limited: retry_after=%d", retry_after)
                    await asyncio.sleep(retry_after)
                    continue

                resp.raise_for_status()
                return resp.json()

            except httpx.HTTPStatusError as e:
                # Log response body for debugging (especially 400 errors)
                try:
                    body = e.response.text[:500]
                except Exception:
                    body = "<unreadable>"
                log.error(
                    "api_error: status=%d path=%s body=%s",
                    e.response.status_code, path, body,
                )
                if attempt < max_retries - 1 and e.response.status_code >= 500:
                    wait = 2 ** (attempt + 1)
                    log.warning(
                        "request_failed_retrying: status=%d wait=%d attempt=%d",
                        e.response.status_code,
                        wait,
                        attempt,
                    )
                    await asyncio.sleep(wait)
                    continue
                raise

            except (httpx.ConnectError, httpx.ReadTimeout) as e:
                if attempt < max_retries - 1:
                    wait = 2 ** (attempt + 1)
                    log.warning(
                        "connection_error_retrying: error=%s wait=%d attempt=%d",
                        str(e),
                        wait,
                        attempt,
                    )
                    await asyncio.sleep(wait)
                    continue
                raise

        raise TradovateAPIError(f"Request failed after {max_retries} retries: {path}")

    async def get(self, path: str, **kwargs: Any) -> dict:
        """HTTP GET."""
        return await self._request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> dict:
        """HTTP POST."""
        return await self._request("POST", path, **kwargs)

    async def post_entry_once(self, path: str, *, json: dict) -> dict:
        """Send exactly once. A caller marker is correlation, not idempotency.

        This deliberately never enters the general HTTP retry/auth-refresh loop.
        Timeouts, 401/429/5xx and malformed responses leave admission unresolved.
        Other POST operations (including exits/cancels) retain their behavior.
        """
        from src.live.maintenance_admission import validate_attempt_marker
        marker_field = {"/order/placeorder": "clOrdId",
                        "/orderstrategy/startorderstrategy": "uuid"}.get(path)
        if marker_field is None:
            raise ValueError("unsupported entry endpoint")
        validate_attempt_marker(json.get(marker_field))
        await self._rate_limit()
        token = await self.auth.get_token()
        client = await self._get_client()
        response = await client.request(
            "POST", f"{self.auth.base_url}{path}", json=json,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            follow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise TradovateAPIError("malformed entry response")
        return result

    async def get_entry_evidence(self, path: str, **params) -> Any:
        """Bounded fixed native evidence GET; no raw payload/error-body logging."""
        import json
        allowed = {"/command/list": None, "/orderVersion/deps": "masterid",
                   "/executionReport/deps": "masterid", "/order/item": "id"}
        if path not in allowed:
            raise ValueError("unsupported evidence endpoint")
        key = allowed[path]
        if (set(params) != ({key} if key else set())
                or any(type(v) is not int or v <= 0 for v in params.values())):
            raise ValueError("invalid native evidence parameters")
        await self._rate_limit()
        token = await self.auth.get_token()
        client = await self._get_client()
        async with client.stream(
            "GET", f"{self.auth.base_url}{path}", params=params,
            headers={"Authorization": f"Bearer {token}"}, timeout=5, follow_redirects=False,
        ) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 262144:
                    raise TradovateAPIError("native evidence exceeds byte bound")
        return json.loads(data)

    # -- Convenience methods --

    async def get_accounts(self) -> list[dict]:
        """List all accounts."""
        return await self.get("/account/list")

    async def get_positions(self, account_id: int) -> list[dict]:
        """List positions for an account."""
        return await self.get(f"/position/list?accountId={account_id}")

    async def find_contract(self, name: str) -> dict:
        """Find a contract by name (e.g., 'ESH6')."""
        return await self.get(f"/contract/find?name={name}")

    async def get_contract(self, contract_id: int) -> dict:
        """Get contract details by ID."""
        return await self.get(f"/contract/item?id={contract_id}")

    async def get_fills(self, account_id: int) -> list[dict]:
        """List fills for an account."""
        return await self.get(f"/fill/list?accountId={account_id}")

    async def get_order_strategies(self, account_id: int) -> list[dict]:
        """List order strategies for an account."""
        return await self.get(f"/orderStrategy/list?accountId={account_id}")

    # -- Market data (uses MD base URL) --

    async def get_chart(
        self,
        symbol: str,
        chart_description: dict,
        time_range: dict,
    ) -> dict:
        """Get historical chart data.

        chart_description: {
            "underlyingType": "MinuteBar",
            "elementSize": 1,
            "elementSizeUnit": "UnderlyingUnits",
            "withHistogram": False
        }
        time_range: {
            "asFarAsTimestamp": "2025-01-01T00:00:00.000Z",
            "closestTimestamp": "2025-12-31T23:59:59.999Z"
        }
        """
        payload = {
            "symbol": symbol,
            "chartDescription": chart_description,
            "timeRange": time_range,
        }
        return await self._request(
            "POST",
            "/md/getchart",
            base_url=self.auth.md_base_url,
            json=payload,
        )


class TradovateAPIError(Exception):
    """Raised when a Tradovate API request fails after retries."""

    pass
