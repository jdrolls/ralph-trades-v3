"""
Tradovate WebSocket Client

Real-time subscriptions for:
- Order updates (fills, cancels, rejects)
- Position changes
- Account balance updates
"""

import asyncio
import json
import logging
from typing import Callable, Optional

import websockets

from src.tradovate.auth import TradovateAuth

log = logging.getLogger(__name__)

DEMO_WS_URL = "wss://demo.tradovateapi.com/v1/websocket"
LIVE_WS_URL = "wss://live.tradovateapi.com/v1/websocket"


class TradovateWebSocket:
    """WebSocket client for real-time Tradovate data."""

    def __init__(self, auth: TradovateAuth):
        self.auth = auth
        self._ws = None
        self._running = False
        self._callbacks: dict[str, list[Callable]] = {
            "order": [],
            "position": [],
            "account": [],
            "fill": [],
        }

    @property
    def ws_url(self) -> str:
        return LIVE_WS_URL if self.auth.environment == "live" else DEMO_WS_URL

    def on_order(self, callback: Callable) -> None:
        """Register callback for order updates."""
        self._callbacks["order"].append(callback)

    def on_position(self, callback: Callable) -> None:
        """Register callback for position changes."""
        self._callbacks["position"].append(callback)

    def on_fill(self, callback: Callable) -> None:
        """Register callback for fill events."""
        self._callbacks["fill"].append(callback)

    def on_account(self, callback: Callable) -> None:
        """Register callback for account balance updates."""
        self._callbacks["account"].append(callback)

    async def connect(self) -> None:
        """Establish WebSocket connection and authenticate."""
        token = await self.auth.get_token()
        self._running = True

        while self._running:
            try:
                async with websockets.connect(self.ws_url) as ws:
                    self._ws = ws

                    # Authenticate
                    auth_msg = f"authorize\n0\n\n{token}"
                    await ws.send(auth_msg)

                    # Wait for auth response
                    resp = await ws.recv()
                    log.info("ws_connected: response=%s", str(resp)[:100])

                    # Subscribe to user data
                    await self._subscribe(ws)

                    # Process messages
                    async for message in ws:
                        await self._handle_message(message)

            except websockets.ConnectionClosed:
                if self._running:
                    log.warning("ws_disconnected_reconnecting")
                    await asyncio.sleep(5)
                    # Refresh token on reconnect
                    token = await self.auth.get_token()
            except Exception as e:
                if self._running:
                    log.error("ws_error: error=%s", str(e))
                    await asyncio.sleep(10)

    async def _subscribe(self, ws) -> None:
        """Subscribe to real-time data feeds."""
        # Subscribe to user sync (orders, positions, accounts)
        await ws.send("user/syncrequest\n1\n\n{}")
        log.info("ws_subscribed_user_sync")

    async def _handle_message(self, raw_message: str) -> None:
        """Parse and dispatch WebSocket messages."""
        # Tradovate WS messages have format: endpoint\nid\n\njson_body
        # or heartbeat messages
        if raw_message.strip() == "":
            return

        # Handle heartbeat
        if raw_message.startswith("a["):
            try:
                data = json.loads(raw_message[1:])
                for item in data:
                    await self._dispatch(item)
            except json.JSONDecodeError:
                pass
            return

        # Try parsing as JSON
        try:
            parts = raw_message.split("\n", 3)
            if len(parts) >= 4:
                endpoint = parts[0]
                body = json.loads(parts[3]) if parts[3] else {}
                await self._dispatch_by_endpoint(endpoint, body)
        except (json.JSONDecodeError, IndexError):
            pass

    async def _dispatch(self, data: dict) -> None:
        """Dispatch parsed message to callbacks."""
        event_type = data.get("e", "")

        if event_type in ("order", "orderUpdate"):
            for cb in self._callbacks["order"]:
                await self._safe_call(cb, data.get("d", {}))

        elif event_type in ("position", "positionUpdate"):
            for cb in self._callbacks["position"]:
                await self._safe_call(cb, data.get("d", {}))

        elif event_type in ("fill", "fillUpdate"):
            for cb in self._callbacks["fill"]:
                await self._safe_call(cb, data.get("d", {}))

        elif event_type in ("cashBalance", "cashBalanceUpdate"):
            for cb in self._callbacks["account"]:
                await self._safe_call(cb, data.get("d", {}))

    async def _dispatch_by_endpoint(self, endpoint: str, body: dict) -> None:
        """Dispatch by endpoint path."""
        if "order" in endpoint.lower():
            for cb in self._callbacks["order"]:
                await self._safe_call(cb, body)
        elif "position" in endpoint.lower():
            for cb in self._callbacks["position"]:
                await self._safe_call(cb, body)
        elif "fill" in endpoint.lower():
            for cb in self._callbacks["fill"]:
                await self._safe_call(cb, body)

    async def _safe_call(self, callback: Callable, data: dict) -> None:
        """Call a callback safely, catching exceptions."""
        try:
            result = callback(data)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            log.error("ws_callback_error: error=%s", str(e))

    async def disconnect(self) -> None:
        """Close the WebSocket connection."""
        self._running = False
        if self._ws:
            await self._ws.close()
            self._ws = None
        log.info("ws_disconnected")
