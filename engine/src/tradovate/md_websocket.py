"""
Tradovate Market Data WebSocket Client

Connects to wss://md.tradovateapi.com/v1/websocket (shared for demo+live)
and subscribes to md/getchart for real-time and historical bar data.

The executor reads from in-memory bar buffers instead of making REST calls.

Protocol:
- Server sends 'o' on open, 'h' for heartbeat, 'a[...]' for data, 'c' for close
- Client authenticates with: authorize\n{id}\n\n{token}
- Client sends '[]' heartbeat every 2.5s to keep connection alive
- md/getchart is a subscription: server streams history, then pushes real-time bars
"""

import asyncio
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd
import websockets

from src.tradovate.auth import TradovateAuth
from src.tradovate.contracts import get_front_month_symbol

log = logging.getLogger(__name__)

# Maximum bars to keep in memory per instrument (prevent unbounded growth)
MAX_BARS_PER_INSTRUMENT = 2000

# Heartbeat interval (seconds) — Tradovate requires client heartbeat
HEARTBEAT_INTERVAL = 2.5

# Reconnect backoff
INITIAL_RECONNECT_DELAY = 2.0
MAX_RECONNECT_DELAY = 60.0


class MarketDataWebSocket:
    """WebSocket client for Tradovate market data (charts/bars).

    Maintains an in-memory buffer of 1-minute bars per instrument.
    The executor reads from these buffers for signal generation.
    """

    def __init__(self, auth: TradovateAuth):
        self.auth = auth
        self._ws = None
        self._running = False
        self._authenticated = False
        self._request_id = 0

        # Bar buffers: instrument_id -> list of bar dicts
        self._bars: dict[str, list[dict]] = defaultdict(list)

        # Subscription tracking: subscription_id -> instrument_id
        self._subscriptions: dict[int, str] = {}

        # Instruments to subscribe to (set by executor before connect)
        self._instruments: list[str] = []

        # Track which instruments have finished receiving history
        self._history_complete: set[str] = set()

        # Heartbeat task
        self._heartbeat_task: Optional[asyncio.Task] = None

        # Last heartbeat time for monitoring
        self._last_send_time = 0.0

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def set_instruments(self, instrument_ids: list[str]) -> None:
        """Set the instruments to subscribe to.

        Call before connect(). Instrument IDs use .v.0 format (e.g., 'ES.v.0').
        """
        self._instruments = instrument_ids

    def get_bars(self, instrument_id: str, limit: int = 500) -> pd.DataFrame:
        """Get the latest bars for an instrument as a DataFrame.

        Returns DataFrame with columns: Open, High, Low, Close, Volume
        Index: DatetimeIndex (UTC)

        This is the primary interface the executor uses.
        """
        bars = self._bars.get(instrument_id, [])
        if not bars:
            return pd.DataFrame()

        # Take the most recent `limit` bars
        recent = bars[-limit:]

        records = []
        for bar in recent:
            ts = pd.Timestamp(bar["timestamp"]).tz_localize(None)
            records.append({
                "datetime": ts,
                "Open": bar["open"],
                "High": bar["high"],
                "Low": bar["low"],
                "Close": bar["close"],
                "Volume": bar.get("upVolume", 0) + bar.get("downVolume", 0),
            })

        df = pd.DataFrame(records)
        if df.empty:
            return df

        df.set_index("datetime", inplace=True)
        df.sort_index(inplace=True)
        df = df[~df.index.duplicated(keep="last")]
        return df

    def is_ready(self, instrument_id: str) -> bool:
        """Check if an instrument has enough historical bars for signal generation."""
        return instrument_id in self._history_complete and len(self._bars.get(instrument_id, [])) >= 50

    async def connect(self) -> None:
        """Connect to the MD WebSocket and run the message loop.

        This coroutine runs indefinitely (until stop() is called).
        Handles reconnection with exponential backoff.
        """
        self._running = True
        reconnect_delay = INITIAL_RECONNECT_DELAY

        while self._running:
            try:
                token = await self.auth.get_token()
                url = self.auth.md_ws_url

                log.info("md_ws_connecting: url=%s", url)

                async with websockets.connect(url, ping_interval=None) as ws:
                    self._ws = ws
                    self._authenticated = False

                    # Wait for 'o' (open frame)
                    open_msg = await asyncio.wait_for(ws.recv(), timeout=10)
                    if open_msg.strip() != "o":
                        log.warning("md_ws_unexpected_open: msg=%s", open_msg[:50])

                    # Authenticate
                    auth_id = self._next_id()
                    auth_msg = f"authorize\n{auth_id}\n\n{token}"
                    await ws.send(auth_msg)

                    # Wait for auth response
                    auth_resp = await asyncio.wait_for(ws.recv(), timeout=10)
                    if not self._check_auth_response(auth_resp, auth_id):
                        log.error("md_ws_auth_failed: response=%s", auth_resp[:200])
                        await asyncio.sleep(reconnect_delay)
                        reconnect_delay = min(reconnect_delay * 2, MAX_RECONNECT_DELAY)
                        continue

                    self._authenticated = True
                    log.info("md_ws_authenticated")

                    # Start heartbeat
                    self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))

                    # Subscribe to all instruments
                    await self._subscribe_all(ws)

                    # Reset reconnect delay on successful connection
                    reconnect_delay = INITIAL_RECONNECT_DELAY

                    # Message loop
                    async for message in ws:
                        self._process_message(message)

            except websockets.ConnectionClosed as e:
                if self._running:
                    log.warning("md_ws_disconnected: code=%s reason=%s", e.code, e.reason)
            except asyncio.TimeoutError:
                if self._running:
                    log.warning("md_ws_timeout")
            except Exception as e:
                if self._running:
                    log.error("md_ws_error: %s", str(e))
            finally:
                self._authenticated = False
                self._subscriptions.clear()
                self._history_complete.clear()
                if self._heartbeat_task:
                    self._heartbeat_task.cancel()
                    self._heartbeat_task = None
                self._ws = None

            if self._running:
                log.info("md_ws_reconnecting: delay=%ss", reconnect_delay)
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, MAX_RECONNECT_DELAY)

    def _check_auth_response(self, raw: str, expected_id: int) -> bool:
        """Check if the auth response indicates success."""
        try:
            if raw.startswith("a"):
                items = json.loads(raw[1:])
                for item in items:
                    if item.get("i") == expected_id and item.get("s") == 200:
                        return True
            return False
        except (json.JSONDecodeError, TypeError):
            return False

    async def _heartbeat_loop(self, ws) -> None:
        """Send heartbeat '[]' every HEARTBEAT_INTERVAL seconds."""
        try:
            while self._running:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                try:
                    await ws.send("[]")
                    self._last_send_time = time.time()
                except websockets.ConnectionClosed:
                    break
        except asyncio.CancelledError:
            pass

    async def _subscribe_all(self, ws) -> None:
        """Subscribe to md/getchart for all configured instruments."""
        for instrument_id in self._instruments:
            await self._subscribe_chart(ws, instrument_id)

    async def _subscribe_chart(self, ws, instrument_id: str) -> None:
        """Subscribe to 1-minute bars for an instrument."""
        symbol = get_front_month_symbol(instrument_id)
        req_id = self._next_id()

        now = datetime.now(timezone.utc)
        lookback = now - timedelta(hours=500)  # ~20 days, matches executor's lookback

        body = json.dumps({
            "symbol": symbol,
            "chartDescription": {
                "underlyingType": "MinuteBar",
                "elementSize": 1,
                "elementSizeUnit": "UnderlyingUnits",
                "withHistogram": False,
            },
            "timeRange": {
                "asFarAsTimestamp": lookback.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "closestTimestamp": now.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
            },
        })

        msg = f"md/getchart\n{req_id}\n\n{body}"
        await ws.send(msg)
        log.info(
            "md_ws_chart_subscribed: instrument=%s symbol=%s request_id=%d",
            instrument_id, symbol, req_id,
        )

        # Store pending subscription — will be resolved when server responds with subscriptionId
        self._subscriptions[req_id] = instrument_id

    def _process_message(self, raw: str) -> None:
        """Parse and route a WebSocket message."""
        if not raw:
            return

        frame_type = raw[0]

        if frame_type == "h":
            # Server heartbeat — no action needed
            return

        if frame_type == "o":
            return

        if frame_type == "c":
            log.warning("md_ws_server_close: %s", raw)
            return

        if frame_type == "a":
            try:
                items = json.loads(raw[1:])
                for item in items:
                    self._handle_event(item)
            except json.JSONDecodeError:
                log.warning("md_ws_json_error: %s", raw[:100])
            return

    def _handle_event(self, event: dict) -> None:
        """Handle a single event from the WebSocket."""
        # Subscription response (has 'i' matching our request ID)
        if "i" in event:
            self._handle_subscription_response(event)
            return

        # Chart data push event
        event_type = event.get("e", "")
        if event_type == "chart":
            self._handle_chart_data(event.get("d", {}))

    def _handle_subscription_response(self, event: dict) -> None:
        """Handle the initial response to a md/getchart request."""
        req_id = event.get("i")
        status = event.get("s", 0)
        data = event.get("d", {})

        if status != 200:
            instrument_id = self._subscriptions.pop(req_id, "unknown")
            log.error(
                "md_ws_subscription_failed: instrument=%s status=%d data=%s",
                instrument_id, status, data,
            )
            return

        # Check for p-ticket (rate limiting)
        if "p-ticket" in data:
            p_time = data.get("p-time", 30)
            instrument_id = self._subscriptions.get(req_id, "unknown")
            log.warning(
                "md_ws_rate_limited: instrument=%s p-time=%ds — will retry",
                instrument_id, p_time,
            )
            # Schedule retry after p-time
            asyncio.get_event_loop().call_later(
                p_time, lambda: self._retry_subscription(req_id, data["p-ticket"])
            )
            return

        # Successful subscription — map subscriptionId to instrument
        sub_id = data.get("realtimeId") or data.get("subscriptionId")
        if sub_id is not None and req_id in self._subscriptions:
            instrument_id = self._subscriptions.pop(req_id)
            self._subscriptions[sub_id] = instrument_id
            log.info(
                "md_ws_subscription_active: instrument=%s subscription_id=%d",
                instrument_id, sub_id,
            )

    def _retry_subscription(self, req_id: int, p_ticket: str) -> None:
        """Retry a rate-limited subscription (called from event loop timer)."""
        instrument_id = self._subscriptions.get(req_id)
        if instrument_id and self._ws and self._authenticated:
            asyncio.create_task(self._subscribe_chart(self._ws, instrument_id))

    def _handle_chart_data(self, data: dict) -> None:
        """Handle chart bar data from the server."""
        charts = data.get("charts", [])

        for chart in charts:
            chart_id = chart.get("id")
            instrument_id = self._subscriptions.get(chart_id)

            if instrument_id is None:
                continue

            # Check for end-of-history marker
            if chart.get("eoh"):
                self._history_complete.add(instrument_id)
                bar_count = len(self._bars.get(instrument_id, []))
                log.info(
                    "md_ws_history_complete: instrument=%s bars=%d",
                    instrument_id, bar_count,
                )

            # Process bars
            bars = chart.get("bars", [])
            if not bars:
                continue

            buf = self._bars[instrument_id]
            buf.extend(bars)

            # Trim to max size
            if len(buf) > MAX_BARS_PER_INSTRUMENT:
                self._bars[instrument_id] = buf[-MAX_BARS_PER_INSTRUMENT:]

            # Log first batch and periodic updates
            if len(bars) > 10:
                log.info(
                    "md_ws_bars_received: instrument=%s new=%d total=%d",
                    instrument_id, len(bars), len(self._bars[instrument_id]),
                )

    async def cancel_subscription(self, subscription_id: int) -> None:
        """Cancel a chart subscription."""
        if self._ws and self._authenticated:
            req_id = self._next_id()
            body = json.dumps({"subscriptionId": subscription_id})
            msg = f"md/cancelChart\n{req_id}\n\n{body}"
            await self._ws.send(msg)

    async def stop(self) -> None:
        """Stop the WebSocket connection."""
        self._running = False
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        if self._ws:
            await self._ws.close()
        log.info("md_ws_stopped")
