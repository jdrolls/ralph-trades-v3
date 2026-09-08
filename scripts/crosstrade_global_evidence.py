#!/usr/bin/env python3
"""Strict, read-only CrossTrade global broker evidence for NT recovery.

CrossTrade's account query parameter is not authoritative, so this seam always
reads the global endpoints and validates account fields locally.  Empty lists
are valid evidence only when both strict endpoints returned successfully.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable


MAX_EVIDENCE_AGE_SECONDS = 10.0


class CrossTradeEvidenceError(RuntimeError):
    """The broker evidence read was unavailable or malformed."""


class NinjaTraderProcessAbsent(CrossTradeEvidenceError):
    """The host process probe proves NT is absent; broker state was not inferred."""


class CrossTradeReadDegraded(CrossTradeEvidenceError):
    """CrossTrade could not provide a strict global positions/orders snapshot."""


@dataclass(frozen=True)
class GlobalBrokerEvidence:
    observed_at: datetime
    positions: tuple[dict[str, Any], ...]
    working_orders: tuple[dict[str, Any], ...]

    @property
    def all_accounts_flat(self) -> bool:
        return not self.positions

    @property
    def working_orders_clear(self) -> bool:
        return not self.working_orders


class CrossTradeGlobalEvidenceReader:
    """Strict async reader with an optional synchronous bridge.

    A single event loop is retained for repeated synchronous reads so an async
    CrossTrade client is never reused across closed ``asyncio.run`` loops.
    """

    def __init__(self, client: Any, *, process_probe: Callable[[], bool] | None = None,
                 clock: Callable[[], datetime] | None = None,
                 monotonic: Callable[[], float] | None = None):
        if not callable(getattr(client, "get_positions", None)) or not callable(getattr(client, "get_orders", None)):
            raise TypeError("CrossTrade client with strict positions/orders methods is required")
        self._client = client
        self._process_probe = process_probe
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic or time.monotonic
        self._loop = asyncio.new_event_loop()

    async def _read(self) -> GlobalBrokerEvidence:
        observed_at = self._clock()
        try:
            positions, orders = await asyncio.wait_for(asyncio.gather(
                self._client.get_positions(raise_on_degraded=True),
                self._client.get_orders(raise_on_degraded=True),
            ), timeout=MAX_EVIDENCE_AGE_SECONDS)
        except asyncio.TimeoutError as exc:
            raise CrossTradeReadDegraded("CrossTrade global evidence read timed out") from exc
        if type(positions) is not list or type(orders) is not list:
            raise CrossTradeReadDegraded("strict CrossTrade response was not a list")
        for row in positions:
            if (type(row) is not dict or type(row.get("account")) is not str or not row["account"]
                    or type(row.get("instrument")) is not str or not row["instrument"]
                    or type(row.get("quantity")) is not int or row["quantity"] <= 0):
                raise CrossTradeReadDegraded("CrossTrade returned an invalid position row")
        for row in orders:
            state = row.get("orderState", row.get("state")) if type(row) is dict else None
            if (type(row) is not dict or type(row.get("account")) is not str or not row["account"]
                    or type(row.get("instrument")) is not str or not row["instrument"]
                    or type(state) is not str or state.lower() not in {
                        "working", "accepted", "submitted", "pending", "part filled",
                        "partfilled", "cancelpending", "cancelsubmitted",
                        "changepending", "changesubmitted", "triggerpending",
                        "initialized",
                        "cancel pending",
                    }):
                raise CrossTradeReadDegraded("CrossTrade returned an invalid working-order row")
        # Preserve the start timestamp: completion of the slower endpoint
        # must not rejuvenate the earlier endpoint observation.
        if type(observed_at) is not datetime or observed_at.tzinfo is None:
            raise CrossTradeReadDegraded("evidence clock is not timezone-aware")
        return GlobalBrokerEvidence(observed_at, tuple(positions), tuple(orders))

    async def read_async(self) -> GlobalBrokerEvidence:
        if self._process_probe is not None:
            try:
                process_present = self._process_probe()
            except Exception as exc:
                raise CrossTradeReadDegraded("NinjaTrader process probe failed") from exc
            if type(process_present) is not bool:
                raise CrossTradeReadDegraded("NinjaTrader process probe was not boolean")
            if not process_present:
                raise NinjaTraderProcessAbsent("NinjaTrader process is absent")
        started = self._monotonic()
        try:
            evidence = await self._read()
        except CrossTradeEvidenceError:
            raise
        except Exception as exc:
            raise CrossTradeReadDegraded("CrossTrade global evidence read failed") from exc
        elapsed = self._monotonic() - started
        if elapsed < 0 or elapsed > MAX_EVIDENCE_AGE_SECONDS:
            raise CrossTradeReadDegraded("CrossTrade evidence exceeded 10-second freshness bound")
        now = self._clock()
        if type(now) is not datetime or now.tzinfo is None:
            raise CrossTradeReadDegraded("evidence freshness clock is not timezone-aware")
        age = (now - evidence.observed_at).total_seconds()
        if age < 0 or age > MAX_EVIDENCE_AGE_SECONDS:
            raise CrossTradeReadDegraded("CrossTrade evidence timestamp is stale or from the future")
        return evidence

    def read(self) -> GlobalBrokerEvidence:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            raise CrossTradeReadDegraded("use read_async() from an active event loop")
        if self._loop.is_closed():
            raise CrossTradeReadDegraded("CrossTrade evidence reader is closed")
        return self._loop.run_until_complete(self.read_async())

    def close(self) -> None:
        if not self._loop.is_closed():
            close = getattr(self._client, "close", None)
            if callable(close):
                result = close()
                if asyncio.iscoroutine(result):
                    self._loop.run_until_complete(result)
            self._loop.close()
