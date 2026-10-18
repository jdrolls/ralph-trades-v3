"""
CrossTrade REST API Client

Wraps CrossTrade HTTP calls with:
- Bearer token auth (static secret key)
- Rate limiting
- Retry with exponential backoff
- Webhook fallback for order placement
"""

import asyncio
import logging
import random
import time
from typing import Any, Optional
from urllib.parse import quote

import httpx

from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.transport_health import (
    KIND_AUTH,
    KIND_UNAVAILABLE,
    AlertCallback,
    TransportHealthReporter,
    classify_status,
)

log = logging.getLogger(__name__)

# Conservative rate limit
MAX_REQUESTS_PER_MINUTE = 60
REQUEST_INTERVAL = 60.0 / MAX_REQUESTS_PER_MINUTE


class CrossTradeClient:
    """HTTP client for CrossTrade REST API and webhook."""

    def __init__(
        self,
        auth: Optional[CrossTradeAuth] = None,
        on_transport_health_event: Optional[AlertCallback] = None,
    ):
        self.auth = auth or CrossTradeAuth()
        # #2201: observation-only sustained-outage detector. The optional callback
        # (the live executor's gated + audited Telegram notifier) is dispatched as a
        # detached task; without one the detector only logs.
        self._transport_health = TransportHealthReporter(on_transport_health_event)
        self._last_request_time = 0.0
        self._request_count = 0
        self._minute_start = 0.0
        self._client: Optional[httpx.AsyncClient] = None
        # #1379: create lazily inside a running loop; Python 3.9 binds an
        # asyncio.Semaphore created here to the wrong loop.
        self._webhook_semaphore: Optional[asyncio.Semaphore] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # V4.1.14: Short keepalive_expiry (30s) forces the pool to drop idle
            # connections before they go CLOSE-WAIT on the Cloudflare edge. Without
            # this, a silent server-side close leaves a dead socket in the pool
            # that hangs subsequent order submissions indefinitely.
            self._client = httpx.AsyncClient(
                timeout=30,
                limits=httpx.Limits(
                    max_keepalive_connections=5,
                    max_connections=10,
                    keepalive_expiry=30,
                ),
            )
        return self._client

    async def _recycle_client(self, reason: str) -> None:
        """V4.1.14: Tear down the HTTP client so the next request opens fresh
        connections. Call when a connection error suggests the pool holds dead
        sockets (e.g. CLOSE-WAIT zombies from silent remote closes)."""
        log.warning("crosstrade_client_recycling: reason=%s", reason)
        try:
            if self._client and not self._client.is_closed:
                await self._client.aclose()
        except Exception as e:
            log.warning("crosstrade_client_recycle_error: error_type=%s", type(e).__name__)
        finally:
            self._client = None

    def _observe_failure(self, kind: Optional[str], path: str, detail: str) -> None:
        """#2201: report a failed attempt. Never raises, never awaits."""
        try:
            reporter = getattr(self, "_transport_health", None)
            if reporter is not None:
                reporter.failure(kind, path, detail)
        except Exception:  # noqa: BLE001 — observation must never alter the request path
            log.debug("crosstrade_health_observe_failed", exc_info=True)

    def _observe_success(self, path: str, detail: str) -> None:
        """#2201: report a 2xx attempt. Never raises, never awaits."""
        try:
            reporter = getattr(self, "_transport_health", None)
            if reporter is not None:
                reporter.success(path, detail)
        except Exception:  # noqa: BLE001
            log.debug("crosstrade_health_observe_failed", exc_info=True)

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _rate_limit(self) -> None:
        """Enforce rate limiting."""
        now = time.time()
        if now - self._minute_start >= 60:
            self._request_count = 0
            self._minute_start = now

        if self._request_count >= MAX_REQUESTS_PER_MINUTE:
            wait = 60 - (now - self._minute_start)
            if wait > 0:
                log.debug("rate_limit_waiting: wait_seconds=%s", round(wait, 1))
                await asyncio.sleep(wait)
                self._request_count = 0
                self._minute_start = time.time()

        elapsed = now - self._last_request_time
        if elapsed < REQUEST_INTERVAL:
            await asyncio.sleep(REQUEST_INTERVAL - elapsed)

        self._last_request_time = time.time()
        self._request_count += 1

    async def _request(
        self,
        method: str,
        path: str,
        max_retries: int = 3,
        **kwargs: Any,
    ) -> Any:
        """Make an authenticated REST API request with retry logic."""
        url = f"{self.auth.base_url}{path}"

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
                resp = await client.request(method, url, headers=headers, **kwargs)

                if resp.status_code == 401:
                    log.error("crosstrade_auth_failed: check CROSSTRADE_SECRET_KEY")
                    self._observe_failure(KIND_AUTH, path, f"status=401 path={path}")
                    raise CrossTradeAPIError("Authentication failed — invalid secret key")

                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", 5))
                    log.warning("crosstrade_rate_limited: retry_after=%d", retry_after)
                    await asyncio.sleep(retry_after)
                    continue

                resp.raise_for_status()
                self._observe_success(path, f"status={resp.status_code} path={path}")

                # Some endpoints may return empty body
                if resp.status_code == 204 or not resp.content:
                    return {}
                return resp.json()

            except httpx.HTTPStatusError as e:
                log.error(
                    "crosstrade_api_error: status=%d path=%s",
                    e.response.status_code, path,
                )
                self._observe_failure(
                    classify_status(e.response.status_code), path,
                    f"status={e.response.status_code} path={path}",
                )
                if attempt < max_retries - 1 and e.response.status_code >= 500:
                    wait = 2 ** (attempt + 1)
                    log.warning(
                        "crosstrade_retrying: status=%d wait=%d attempt=%d",
                        e.response.status_code, wait, attempt,
                    )
                    await asyncio.sleep(wait)
                    continue
                raise CrossTradeAPIError(
                    f"CrossTrade API error {e.response.status_code} for {method} {path}"
                )

            except (
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.WriteError,
            ) as e:
                # V4.1.14: Recycle the client on any connection-level failure —
                # a dead keepalive socket in the pool will keep failing until it
                # is physically closed. aclose() flushes the pool so the next
                # request dials fresh TCP + TLS.
                self._observe_failure(
                    KIND_UNAVAILABLE, path, f"{type(e).__name__} path={path}",
                )
                await self._recycle_client(reason=type(e).__name__)
                if attempt < max_retries - 1:
                    wait = 2 ** (attempt + 1)
                    log.warning(
                        "crosstrade_connection_error: error_type=%s wait=%d attempt=%d",
                        type(e).__name__, wait, attempt,
                    )
                    await asyncio.sleep(wait)
                    continue
                raise CrossTradeAPIError(
                    f"Connection failed after {max_retries} retries ({type(e).__name__})"
                )

            except httpx.TimeoutException as e:
                # #2201: ConnectTimeout / WriteTimeout / PoolTimeout were never caught
                # here and still propagate unchanged — this clause only observes them
                # (ReadTimeout is handled by the clause above).
                self._observe_failure(
                    KIND_UNAVAILABLE, path, f"{type(e).__name__} path={path}",
                )
                raise

        raise CrossTradeAPIError(f"Request failed after {max_retries} retries: {path}")

    async def get(self, path: str, **kwargs: Any) -> Any:
        """HTTP GET."""
        return await self._request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> Any:
        """HTTP POST."""
        return await self._request("POST", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Any:
        """HTTP DELETE."""
        return await self._request("DELETE", path, **kwargs)

    async def put(self, path: str, **kwargs: Any) -> Any:
        """HTTP PUT."""
        return await self._request("PUT", path, **kwargs)

    # -- Webhook-based signal sending --

    async def send_webhook(self, signal_text: str, *, throttle: bool = True) -> dict:
        """Send a semicolon-delimited signal via CrossTrade webhook.

        The signal_text should already include 'key={secret};' prefix
        (built by CrossTradeTrader._build_signal).

        Args:
            signal_text: Semicolon-delimited signal (e.g., "key=xxx;command=place;account=SimRalph-1;...")
            throttle: Queue entry sends to protect CrossTrade; emergency risk-reducing
                commands pass False so they never wait behind an entry burst.
        """
        if not self.auth.webhook_url:
            raise CrossTradeAPIError("No webhook URL configured — set CROSSTRADE_WEBHOOK_URL")

        try:
            from src.config import get_settings
            settings = get_settings()
        except Exception:
            settings = None
        try:
            _timeout_s = float(settings.ralph_crosstrade_webhook_timeout_s)
        except Exception:
            _timeout_s = 15.0
        try:
            _max_concurrency = max(1, int(settings.ralph_crosstrade_webhook_max_concurrency))
        except Exception:
            _max_concurrency = 8
        try:
            _jitter_ms = max(0, int(settings.ralph_crosstrade_webhook_jitter_ms))
        except Exception:
            _jitter_ms = 150

        async def _do_send() -> dict:
            client = await self._get_client()
            try:
                resp = await client.post(
                    self.auth.webhook_url,
                    content=signal_text,
                    headers={"Content-Type": "text/plain"},
                    timeout=_timeout_s,
                )
                # CrossTrade returns 200 even on errors — check response body
                try:
                    result = resp.json()
                except Exception:
                    result = {"status": "sent", "response": resp.text}

                # Check for error in response
                if isinstance(result, dict) and result.get("error"):
                    log.error("crosstrade_webhook_error_response: %s", result["error"])
                    # Don't raise — let caller handle the error field

                return result
            except httpx.HTTPStatusError as e:
                log.error("crosstrade_webhook_http_error: status=%d", e.response.status_code)
                raise CrossTradeAPIError(f"Webhook HTTP error {e.response.status_code}")
            except httpx.TimeoutException as e:
                log.error(
                    "crosstrade_webhook_timeout: timeout_s=%s exc=%s — OUTCOME UNKNOWN "
                    "(order may have reached the broker); NOT a rejection",
                    _timeout_s, type(e).__name__,
                )
                raise CrossTradeTimeoutError(
                    f"Webhook timed out after {_timeout_s}s ({type(e).__name__}) — "
                    "outcome UNKNOWN, order may have reached the broker"
                )
            except Exception as e:
                # httpx exception text may include the credential-bearing webhook URL.
                log.error("crosstrade_webhook_error: error_type=%s", type(e).__name__)
                raise CrossTradeAPIError(f"Webhook send failed: {type(e).__name__}")

        if not throttle:
            return await _do_send()

        # #1379: ~25 bracket webhooks were dispatched inside ~50ms at the 13:45 bar
        # close; 2 of them blew the 15s timeout. Cap concurrent in-flight webhook POSTs
        # and de-synchronize the burst with a few-ms jitter so CrossTrade is not hit by
        # the whole fleet at once. Emergency flattens pass throttle=False so they NEVER
        # queue behind an entry burst.
        if self._webhook_semaphore is None:
            self._webhook_semaphore = asyncio.Semaphore(_max_concurrency)
        async with self._webhook_semaphore:
            if _jitter_ms > 0:
                await asyncio.sleep(random.uniform(0, _jitter_ms / 1000.0))
            return await _do_send()

    # -- Convenience methods (REST API) --

    async def get_accounts(self) -> list[dict]:
        """List all NinjaTrader accounts visible to CrossTrade."""
        result = await self.get("/accounts")
        # Response format: {"accounts": [...], "success": true}
        if isinstance(result, dict) and "accounts" in result:
            return result["accounts"]
        return result if isinstance(result, list) else []

    async def get_positions(self, account: Optional[str] = None,
                            raise_on_degraded: bool = False) -> list[dict]:
        """Get open positions, optionally filtered by account name.

        raise_on_degraded (#677): when True, a successful response whose body is
        neither a list nor a dict carrying a 'positions' key — a 204 / empty body,
        a null, or an error envelope like {'success': false, 'error': ...} — RAISES
        CrossTradeAPIError instead of normalizing to []. Without this a degraded
        read masquerades as 'no open positions', so a consumer that treats [] as
        'confirmed flat' (the follower-liveness heartbeat) silently fails OPEN.
        Strict calls require success=true. The global NT8 route additionally
        requires a nonnegative integer count exactly matching the returned rows;
        the documented account route has no count field. Default False preserves
        every existing caller's degraded-to-empty behavior.

        #898 gap-4: a body that CARRIES the 'positions' key but whose value is not a
        list — {'positions': null} or an error envelope like
        {'positions': null, 'success': false} — used to slip past the bare
        "'positions' in result" check and be returned verbatim (a non-list, e.g.
        None) even in strict mode, so a keyed-but-degraded read never raised. Now a
        non-list value RAISES in strict mode and normalizes to [] otherwise (this
        function is typed -> list[dict] and must never return a non-list)."""
        if account:
            # NT8 documents the account-scoped route separately; the query
            # filter on the global endpoint is not reliable for account
            # identity. Its envelope intentionally has no `count` field.
            result = await self.get(
                f"/accounts/{quote(account, safe='')}/positions"
            )
        else:
            result = await self.get("/positions")
        # NT8 global response: {"positions": [...], "count": N, "success": true}.
        # The account route has the same collection + success fields but omits count.
        if raise_on_degraded:
            return self._strict_read_rows(
                result, key="positions", endpoint="/positions",
                require_count=not bool(account),
            )
        if isinstance(result, dict) and "positions" in result:
            val = result["positions"]
            if isinstance(val, list):
                return val
            if raise_on_degraded:
                raise CrossTradeAPIError(
                    f"degraded /positions response ('positions' present but not a list): "
                    f"{type(val).__name__} {str(val)[:200]}")
            return []
        if isinstance(result, list):
            return result
        if raise_on_degraded:
            raise CrossTradeAPIError(
                f"malformed /positions response (no 'positions' key, not a list): "
                f"{type(result).__name__} {str(result)[:200]}")
        return []

    async def get_orders(self, account: Optional[str] = None,
                         raise_on_degraded: bool = False) -> list[dict]:
        """Get active orders.

        raise_on_degraded (#841): mirrors get_positions' #677 guard. When True, a
        successful response whose body is neither a list nor a dict carrying an
        'orders' key — a 204 / empty body, a null, or an error envelope — RAISES
        CrossTradeAPIError instead of normalizing to []. Without this a degraded
        /orders read masquerades as 'no working orders', so a consumer that treats
        [] as 'no resting bracket legs' (the #841 recovered-seat leftover-leg net)
        silently fails OPEN and leaves a resting leg uncleared. Default False
        leaves every existing caller's degraded-to-empty behavior intact. Strict
        calls require success=true; the global NT8 route additionally requires a
        nonnegative integer count exactly matching the rows, while the documented
        account route has no count field.

        #898 gap-4: a body that CARRIES the 'orders' key but whose value is not a
        list — {'orders': null} or an error envelope like
        {'orders': null, 'success': false} — used to slip past the bare
        "'orders' in result" check and be returned verbatim (a non-list, e.g. None)
        even in strict mode, so a keyed-but-degraded read never raised. Now a
        non-list value RAISES in strict mode and normalizes to [] otherwise."""
        if account:
            # NT8's documented per-account route has a success/orders envelope
            # without the global endpoint's count field.
            result = await self.get(
                f"/accounts/{quote(account, safe='')}/orders"
            )
        else:
            result = await self.get("/orders")
        if raise_on_degraded:
            return self._strict_read_rows(
                result, key="orders", endpoint="/orders",
                require_count=not bool(account),
            )
        if isinstance(result, dict) and "orders" in result:
            val = result["orders"]
            if isinstance(val, list):
                return val
            if raise_on_degraded:
                raise CrossTradeAPIError(
                    f"degraded /orders response ('orders' present but not a list): "
                    f"{type(val).__name__} {str(val)[:200]}")
            return []
        if isinstance(result, list):
            return result
        if raise_on_degraded:
            raise CrossTradeAPIError(
                f"malformed /orders response (no 'orders' key, not a list): "
                f"{type(result).__name__} {str(result)[:200]}")
        return []

    @staticmethod
    def _strict_read_rows(
        result: Any, *, key: str, endpoint: str, require_count: bool,
    ) -> list[dict]:
        """Validate documented NT8 read envelopes before treating rows as complete."""
        if not isinstance(result, dict) or result.get("success") is not True:
            raise CrossTradeAPIError(
                f"degraded {endpoint} response (success was not true)"
            )
        rows = result.get(key)
        if not isinstance(rows, list):
            raise CrossTradeAPIError(
                f"degraded {endpoint} response ('{key}' was not a list)"
            )
        if require_count or "count" in result:
            count = result.get("count")
            if (
                isinstance(count, bool)
                or not isinstance(count, int)
                or count < 0
                or count != len(rows)
            ):
                raise CrossTradeAPIError(
                    f"degraded {endpoint} response (count did not match returned rows)"
                )
        return rows

    async def get_order_status(self, order_id: str) -> dict:
        """Get status of a specific order."""
        return await self.get(f"/orders/{order_id}/status")

    async def get_executions(
        self, account: Optional[str] = None, *, raise_on_degraded: bool = False,
    ) -> list[dict]:
        """Get recent executions (fills).

        Strict callers fail closed on malformed/error envelopes instead of
        treating them as an empty fill set.
        """
        if raise_on_degraded and account:
            # The supported NT8 route is account-scoped in the path. The older
            # /executions?account= query is not implemented by current CrossTrade
            # and returns 404; fail-closed verification must use the native route.
            result = await self.get(
                f"/accounts/{quote(account, safe='')}/executions?lookbackTime=900"
            )
        elif account:
            result = await self.get(f"/executions?account={account}")
        else:
            result = await self.get("/executions")
        if raise_on_degraded:
            return self._strict_read_rows(
                result, key="executions", endpoint="/executions", require_count=False,
            )
        if isinstance(result, dict) and "executions" in result:
            executions = result["executions"]
            if isinstance(executions, list):
                return executions
            if raise_on_degraded:
                raise CrossTradeAPIError(
                    f"degraded /executions response ('executions' is not a list): {str(result)[:200]}"
                )
            return []
        if isinstance(result, list):
            return result
        if raise_on_degraded:
            raise CrossTradeAPIError(
                f"malformed /executions response (no 'executions' list): {str(result)[:200]}"
            )
        return []


class CrossTradeAPIError(Exception):
    """Raised when a CrossTrade API request fails."""
    pass


class CrossTradeTimeoutError(CrossTradeAPIError):
    """The webhook POST timed out. The order outcome is UNKNOWN — it may have
    arrived, may have filled, may still be in flight. NEVER treat this as a
    rejection and NEVER blindly resend (double-fill risk)."""
    pass
