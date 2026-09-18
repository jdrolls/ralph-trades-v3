"""
CrossTrade Trading Client

Handles order placement, cancellation, and position management
via CrossTrade webhook (primary) and REST API (state queries).

Webhook signal format: semicolon-delimited key=value pairs.
    key={secret};command=place;account=SimRalph-1;instrument=MES 06-26;action=buy;qty=1;order_type=market;tif=day;take_profit=16ticks;stop_loss=32ticks;

Key difference from Tradovate:
- TP/SL specified in TICKS directly (e.g., "16ticks") — no conversion needed
- Account routing by name (e.g., "SimRalph-1"), not numeric ID
- Webhook is cloud-routed — works from any network (VPS, local, etc.)
- Instrument format: "MES 06-26" (NinjaTrader month-year format)
"""

import logging
from dataclasses import dataclass
from typing import Callable, Literal, Optional

from src.crosstrade.client import CrossTradeClient, CrossTradeTimeoutError
from src.crosstrade.contract_resolver import (
    _get_front_month_mmyy,
    _instrument_for_nt,
    _third_friday,
)

log = logging.getLogger(__name__)

@dataclass
class OrderResult:
    """Result of an order placement (webhook-based)."""
    order_id: int  # 0 for webhook (no ID returned)
    status: str  # "Sent", "Working", "Filled", "Rejected"
    error: Optional[str] = None


@dataclass
class BracketOrderResult:
    """Result of a bracket order placement."""
    entry_order_id: int
    tp_order_id: int
    sl_order_id: int
    status: str
    error: Optional[str] = None


@dataclass
class PositionInfo:
    """Current position information from CrossTrade REST API."""
    account_name: str
    instrument: str  # NinjaTrader format, e.g., "MES JUN26"
    net_pos: int  # Positive = long, negative = short
    avg_price: float
    unrealized_pnl: float


class CrossTradeTrader:
    """Handles all trading operations via CrossTrade webhook + REST API.

    Webhook: semicolon-delimited key=value pairs for order placement.
    REST API: JSON for querying positions, orders, accounts.
    """

    def __init__(self, client: CrossTradeClient):
        self.client = client

    def _instrument_for_nt(self, instrument_id: str) -> str:
        """Convert a Ralph instrument ID to a NinjaTrader contract string."""
        return _instrument_for_nt(instrument_id)

    def _base_symbol(self, instrument_id: str) -> str:
        """Extract base symbol from Ralph instrument ID."""
        return instrument_id.replace(".v.0", "")

    def _build_signal(self, **kwargs) -> str:
        """Build semicolon-delimited webhook signal.

        The secret key is prepended automatically.
        """
        parts = [f"key={self.client.auth.secret_key}"]
        for k, v in kwargs.items():
            if v is not None:
                parts.append(f"{k}={v}")
        return ";".join(parts) + ";"

    async def place_bracket(
        self,
        account_name: str,
        instrument_id: str,
        action: Literal["Buy", "Sell"],
        quantity: int,
        tp_ticks: int = 0,
        sl_ticks: int = 0,
        entry_price: Optional[float] = None,
        order_id: Optional[str] = None,
    ) -> BracketOrderResult:
        """Place a bracket order (entry + TP + SL) via CrossTrade webhook.

        ``order_id`` is an optional caller marker for CrossTrade's place command;
        it is not a NinjaTrader native order ID. CrossTrade accepts TP/SL in
        ticks directly — no conversion needed.
        """
        if order_id is not None:
            if (not isinstance(order_id, str) or not order_id.strip()
                    or any(delimiter in order_id for delimiter in (";", "=", "\r", "\n"))):
                raise ValueError("order_id must be a nonblank protocol-safe string")
        instrument = self._instrument_for_nt(instrument_id)

        signal_params = {
            "command": "place",
            "account": account_name,
            "instrument": instrument,
            "action": action.lower(),
            "qty": quantity,
            "order_type": "market" if entry_price is None else "limit",
            "tif": "day",
            "order_id": order_id,
        }

        if entry_price is not None:
            signal_params["limit_price"] = entry_price

        if tp_ticks > 0:
            signal_params["take_profit"] = f"{tp_ticks}ticks"
        if sl_ticks > 0:
            signal_params["stop_loss"] = f"{sl_ticks}ticks"

        signal = self._build_signal(**signal_params)

        log.info(
            "placing_bracket: account=%s instrument=%s action=%s qty=%d tp=%dticks sl=%dticks",
            account_name, instrument, action, quantity, tp_ticks, sl_ticks,
        )
        log.debug("webhook_signal: %s", signal[:120])

        try:
            result = await self.client.send_webhook(signal)
            # Check for CrossTrade error response
            if isinstance(result, dict) and result.get("error"):
                error_msg = result["error"]
                log.error("bracket_order_error: %s", error_msg)
                return BracketOrderResult(
                    entry_order_id=0, tp_order_id=0, sl_order_id=0,
                    status="Rejected", error=error_msg,
                )

            log.info(
                "bracket_order_sent: account=%s instrument=%s action=%s qty=%d response=%s",
                account_name, instrument, action, quantity, str(result)[:200],
            )
            return BracketOrderResult(
                entry_order_id=0, tp_order_id=0, sl_order_id=0,
                status="Sent",
            )
        except CrossTradeTimeoutError as e:
            log.critical(
                "bracket_order_outcome_unknown: account=%s instrument=%s action=%s qty=%d error=%s",
                account_name, instrument, action, quantity, str(e),
            )
            return BracketOrderResult(
                entry_order_id=0, tp_order_id=0, sl_order_id=0,
                status="Unknown", error=str(e),
            )
        except Exception as e:
            log.error("bracket_order_failed: error=%s", str(e))
            return BracketOrderResult(
                entry_order_id=0, tp_order_id=0, sl_order_id=0,
                status="Rejected", error=str(e),
            )

    async def place_limit_bracket(
        self,
        account_name: str,
        instrument_id: str,
        action: Literal["Buy", "Sell"],
        quantity: int,
        entry_price: float,
        tick_size: float,
        tp_ticks: int = 0,
        sl_ticks: int = 0,
        buffer_ticks: int = 4,
    ) -> BracketOrderResult:
        """Second CrossTrade order FORMAT (issue #750, AC-4 follow-up): a
        MARKETABLE-LIMIT-entry bracket, as the A/B counterpart to the atomic
        MARKET-entry `place_bracket`.

        Both formats are a single atomic webhook (entry + TP + SL in one call),
        so this avoids the #575 naked-bracket window entirely. The ONLY
        difference is the entry leg's order_type: `place_bracket` sends a market
        entry (`order_format=atomic`); this sends a LIMIT entry priced
        `buffer_ticks` THROUGH the reference market so it still fills like a
        market order but exercises the limit-order code path
        (`order_format=limit`). That is exactly the dimension the
        `analyze_detect_lag.py --compare-by order_format` harness measures:
        does the entry order type change `detect_lag_s` / slippage / placeability?

        `entry_price` is the caller's reference price (the executor passes the
        latest IBKR bar close). The limit is offset toward the market —
        UP for a Buy, DOWN for a Sell — and rounded to the instrument tick so
        NinjaTrader accepts it. A non-positive `tick_size` disables the offset
        (limit == reference price).

        Delegates the actual webhook build/send to `place_bracket` (the single
        tested send path) with `entry_price` set → `order_type=limit`.
        """
        if tick_size and tick_size > 0:
            offset = max(0, buffer_ticks) * tick_size  # never offset AWAY from the market
            raw_limit = entry_price + offset if action == "Buy" else entry_price - offset
            # Tick-align so NinjaTrader does not reject a fractional-tick limit. round(…,6)
            # strips binary float artifacts (e.g. 5000.2500000001 on 0.1-tick GC) that NT
            # would otherwise reject as off-tick.
            limit_price = round(round(raw_limit / tick_size) * tick_size, 6)
        else:
            limit_price = entry_price

        log.info(
            "placing_limit_bracket: account=%s instrument=%s action=%s qty=%d "
            "ref_price=%.4f limit_price=%.4f buffer_ticks=%d tp=%dticks sl=%dticks",
            account_name, self._instrument_for_nt(instrument_id), action, quantity,
            entry_price, limit_price, buffer_ticks, tp_ticks, sl_ticks,
        )
        return await self.place_bracket(
            account_name=account_name,
            instrument_id=instrument_id,
            action=action,
            quantity=quantity,
            tp_ticks=tp_ticks,
            sl_ticks=sl_ticks,
            entry_price=limit_price,
        )

    async def place_order(
        self,
        account_name: str,
        instrument_id: str,
        action: Literal["Buy", "Sell"],
        order_type: str = "MARKET",
        quantity: int = 1,
        price: Optional[float] = None,
    ) -> OrderResult:
        """Place a single order (no bracket) via CrossTrade webhook."""
        instrument = self._instrument_for_nt(instrument_id)

        signal_params = {
            "command": "place",
            "account": account_name,
            "instrument": instrument,
            "action": action.lower(),
            "qty": quantity,
            "order_type": order_type.lower(),
            "tif": "day",
        }

        if price is not None:
            if order_type.upper() == "LIMIT":
                signal_params["limit_price"] = price
            elif order_type.upper() in ("STOP", "STOPMARKET"):
                signal_params["stop_price"] = price

        signal = self._build_signal(**signal_params)

        log.info(
            "placing_order: account=%s instrument=%s action=%s type=%s qty=%d",
            account_name, instrument, action, order_type, quantity,
        )

        try:
            result = await self.client.send_webhook(signal)
            if isinstance(result, dict) and result.get("error"):
                return OrderResult(order_id=0, status="Rejected", error=result["error"])
            return OrderResult(order_id=0, status="Sent")
        except CrossTradeTimeoutError as e:
            log.critical(
                "order_outcome_unknown: account=%s instrument=%s action=%s qty=%d error=%s",
                account_name, instrument, action, quantity, str(e),
            )
            return OrderResult(order_id=0, status="Unknown", error=str(e))
        except Exception as e:
            log.error("order_placement_failed: error=%s", str(e))
            return OrderResult(order_id=0, status="Rejected", error=str(e))

    async def flatten_position(self, account_name: str, instrument_id: str) -> bool:
        """Close all positions for an instrument."""
        instrument = self._instrument_for_nt(instrument_id)
        signal = self._build_signal(
            command="closeposition",
            account=account_name,
            instrument=instrument,
        )

        log.info("flattening_position: account=%s instrument=%s", account_name, instrument)

        try:
            result = await self.client.send_webhook(signal, throttle=False)
            if isinstance(result, dict) and result.get("error"):
                log.error("flatten_error: %s", result["error"])
                return False
            log.info("position_flattened: account=%s instrument=%s", account_name, instrument)
            return True
        except Exception as e:
            log.error("flatten_failed: account=%s instrument=%s error=%s", account_name, instrument, str(e))
            return False

    async def flatten_account(
        self,
        account_name: str,
        *,
        before_each_flatten: Optional[Callable[[], None]] = None,
        raise_on_degraded: bool = False,
    ) -> dict:
        """Close every open position on an account (defense-in-depth flatten).

        Issue #336 — eval-threshold-monitor calls this when an eval account
        crosses its profit target. The pre-check should already have
        confirmed zero open positions, but we still send the per-instrument
        `closeposition` for every position CrossTrade reports back. If the
        position list is empty, this is a no-op that returns ok=True with
        flattened=0. ``before_each_flatten`` is an optional fail-closed guard
        invoked immediately before each emitted closeposition signal.
        ``raise_on_degraded`` forwards strict REST-read handling to
        ``get_positions``; it defaults to False for backward compatibility.

        Returns:
            {
              "ok": bool,           # True iff every flatten succeeded (or 0 positions)
              "account": str,
              "flattened": int,     # count of `closeposition` signals sent ok
              "failed": int,        # count of `closeposition` signals that errored
              "positions": list[dict],  # raw position list at flatten time (for log)
              "error": Optional[str],   # set when `ok=False`
            }
        """
        log.info("flatten_account_starting: account=%s", account_name)

        # 1. Snapshot positions via REST (raises on network failure — caller wraps).
        # Strict callers must not acknowledge an empty sweep from a degraded body.
        try:
            positions = await self.get_positions(
                account_name=account_name,
                raise_on_degraded=raise_on_degraded,
            )
        except Exception as e:
            log.error("flatten_account_get_positions_failed: account=%s error=%s", account_name, str(e))
            return {
                "ok": False,
                "account": account_name,
                "flattened": 0,
                "failed": 0,
                "positions": [],
                "error": f"get_positions failed: {e}",
            }

        if not positions:
            log.info("flatten_account_no_positions: account=%s (already flat)", account_name)
            return {
                "ok": True,
                "account": account_name,
                "flattened": 0,
                "failed": 0,
                "positions": [],
                "error": None,
            }

        # 2. Fire `closeposition` per instrument. CrossTrade returns the NT
        #    front-month instrument string verbatim (e.g. "MES JUN26"); we
        #    pass it straight back, NOT through _instrument_for_nt — that
        #    helper expects Ralph IDs (ES.v.0). Build the signal directly.
        flattened = 0
        failed = 0
        positions_log = []
        for pos in positions:
            if before_each_flatten is not None:
                before_each_flatten()
            instrument_str = pos.instrument
            positions_log.append({
                "instrument": instrument_str,
                "net_pos": pos.net_pos,
                "avg_price": pos.avg_price,
            })
            signal = self._build_signal(
                command="closeposition",
                account=account_name,
                instrument=instrument_str,
            )
            try:
                result = await self.client.send_webhook(signal, throttle=False)
                if isinstance(result, dict) and result.get("error"):
                    log.error(
                        "flatten_account_closepos_error: account=%s instrument=%s error=%s",
                        account_name, instrument_str, result["error"],
                    )
                    failed += 1
                else:
                    log.info(
                        "flatten_account_closepos_sent: account=%s instrument=%s",
                        account_name, instrument_str,
                    )
                    flattened += 1
            except Exception as e:
                log.error(
                    "flatten_account_closepos_failed: account=%s instrument=%s error=%s",
                    account_name, instrument_str, str(e),
                )
                failed += 1

        ok = failed == 0
        return {
            "ok": ok,
            "account": account_name,
            "flattened": flattened,
            "failed": failed,
            "positions": positions_log,
            "error": None if ok else f"{failed}/{flattened + failed} flatten signals failed",
        }

    async def cancel_all_orders(self, account_name: str, instrument_id: str) -> bool:
        """Cancel all pending orders.

        Note: CrossTrade's cancelallorders command is global — it cancels
        ALL orders across ALL accounts. The account/instrument params are
        kept for logging but not sent to the webhook.
        """
        instrument = self._instrument_for_nt(instrument_id)
        signal = self._build_signal(
            command="cancelallorders",
        )

        try:
            result = await self.client.send_webhook(signal, throttle=False)
            if isinstance(result, dict) and result.get("error"):
                log.error("cancel_error: %s", result["error"])
                return False
            log.info("orders_cancelled: account=%s instrument=%s", account_name, instrument)
            return True
        except Exception as e:
            log.error("cancel_failed: error=%s", str(e))
            return False

    # -- REST API methods for state queries --

    async def get_positions(self, account_name: Optional[str] = None,
                            raise_on_degraded: bool = False) -> list[PositionInfo]:
        """Get current positions via REST API.

        IMPORTANT: CrossTrade's ?account= filter is broken — it returns ALL
        positions regardless of the account parameter. We fetch unfiltered
        and filter client-side by the 'account' field in each response object.

        raise_on_degraded (#677): forwarded to client.get_positions — when True a
        malformed/204/error body RAISES instead of normalizing to [] (so a degraded
        read fail-CLOSES rather than reporting 'no open positions'). Default False
        preserves every existing caller.

        CrossTrade REST response format:
        {
            "account": "SimRalph-1",
            "instrument": "MES JUN26",
            "marketPosition": "Long",
            "quantity": 1,
            "averagePrice": 5384.5,
            "unrealizedProfitLoss": -2.5
        }

        Raises on network/parse failure so callers can distinguish "API failure"
        from "confirmed flat". All callers already have try/except around this call.
        V4.1.19: removed internal exception swallowing (issue #100).
        """
        # Always fetch ALL positions (unfiltered) — the ?account= param is broken
        raw = await self.client.get_positions(raise_on_degraded=raise_on_degraded)
        if not isinstance(raw, list):
            raw = [raw] if raw else []

        positions = []
        for p in raw:
            # Client-side account filtering (CrossTrade API doesn't filter server-side)
            if account_name and p.get("account", "") != account_name:
                continue

            qty = p.get("quantity", 0)
            if qty == 0:
                continue

            # Determine sign from marketPosition
            market_pos = p.get("marketPosition", "").lower()
            if market_pos == "short":
                qty = -abs(qty)
            else:
                qty = abs(qty)

            positions.append(
                PositionInfo(
                    account_name=p.get("account", account_name or ""),
                    instrument=p.get("instrument", ""),
                    net_pos=qty,
                    avg_price=float(p.get("averagePrice", 0)),
                    unrealized_pnl=float(p.get("unrealizedProfitLoss", 0)),
                )
            )
        return positions

    async def get_orders(self, account_name: Optional[str] = None,
                         raise_on_degraded: bool = False) -> list[dict]:
        """Get active/working orders via CrossTrade REST API.

        Returns raw order dicts — structure is pass-through since the CrossTrade
        orders schema is not fully documented. Filter client-side by account_name.
        Raises on network/parse failure (let callers handle).

        raise_on_degraded (#841): forwarded to client.get_orders — when True a
        malformed/204/error body RAISES instead of normalizing to [] (so a degraded
        read fail-CLOSES rather than reporting 'no working orders'). Default False
        preserves every existing caller.
        """
        raw = await self.client.get_orders(raise_on_degraded=raise_on_degraded)
        if not isinstance(raw, list):
            raw = [raw] if raw else []
        if account_name:
            raw = [o for o in raw if o.get("account", "") == account_name]
        return raw

    async def get_executions(self, account_name: Optional[str] = None) -> list[dict]:
        """Get recent executions (fills) via REST API."""
        try:
            return await self.client.get_executions(account_name)
        except Exception as e:
            log.warning("get_executions_failed: %s", str(e))
            return []

    async def get_accounts(self) -> list[dict]:
        """Get all NinjaTrader accounts visible to CrossTrade."""
        try:
            return await self.client.get_accounts()
        except Exception as e:
            log.warning("get_accounts_failed: %s", str(e))
            return []
