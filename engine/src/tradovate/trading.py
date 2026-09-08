"""
Tradovate Trading Client

Handles order placement, modification, cancellation, and position management
via the Tradovate REST API. WebSocket subscriptions for real-time updates.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Literal, Optional

from src.tradovate.client import TradovateClient

log = logging.getLogger(__name__)


@dataclass
class OrderResult:
    """Result of an order placement."""

    order_id: int
    status: str  # Working, Filled, Rejected
    error: Optional[str] = None


@dataclass
class BracketOrderResult:
    """Result of a bracket order placement."""

    entry_order_id: int
    tp_order_id: int
    sl_order_id: int
    status: str
    error: Optional[str] = None
    native_order_strategy_id: int = 0


@dataclass
class PositionInfo:
    """Current position information."""

    account_id: int
    contract_id: int
    net_pos: int  # Positive = long, negative = short
    avg_price: float
    realized_pnl: float
    unrealized_pnl: float


class TradovateTrader:
    """Handles all trading operations via Tradovate API."""

    def __init__(self, client: TradovateClient):
        self.client = client

    async def place_order(
        self,
        account_id: int,
        contract_id: int,
        action: Literal["Buy", "Sell"],
        order_type: Literal["Market", "Limit", "Stop", "StopLimit"],
        quantity: int,
        price: Optional[float] = None,
        stop_price: Optional[float] = None,
        is_automated: bool = True,
        symbol: Optional[str] = None,
        attempt_marker: Optional[str] = None,
    ) -> OrderResult:
        """Place a single order.

        Args:
            account_id: Tradovate account ID
            contract_id: Tradovate contract ID
            action: Buy or Sell
            order_type: Market, Limit, Stop, or StopLimit
            quantity: Number of contracts
            price: Limit price (required for Limit/StopLimit)
            stop_price: Stop price (required for Stop/StopLimit)
            is_automated: CME compliance flag for automated systems
            symbol: Contract symbol (e.g., 'NQH6') — required by Tradovate API
        """
        payload = {
            "accountSpec": str(account_id),
            "accountId": account_id,
            "action": action,
            "symbol": symbol,
            "orderQty": quantity,
            "orderType": order_type,
            "isAutomated": is_automated,
        }

        if price is not None:
            payload["price"] = price
        if stop_price is not None:
            payload["stopPrice"] = stop_price

        # Use contractId for order placement
        payload["contractId"] = contract_id

        try:
            if attempt_marker is not None:
                from src.live.maintenance_admission import validate_attempt_marker
                payload["clOrdId"] = validate_attempt_marker(attempt_marker)
                result = await self.client.post_entry_once("/order/placeorder", json=payload)
            else:
                result = await self.client.post("/order/placeorder", json=payload)

            order_id = result.get("orderId", 0)
            status = result.get("orderStatus", {}).get("status", "Unknown")

            log.info(
                "order_placed: order_id=%d action=%s type=%s qty=%d status=%s",
                order_id,
                action,
                order_type,
                quantity,
                status,
            )

            return OrderResult(order_id=order_id, status=status)

        except Exception as e:
            log.error("order_placement_failed: error=%s action=%s", str(e), action)
            # An exception means the provider outcome is unresolved; a
            # rejection requires an authoritative response body/status.
            return OrderResult(order_id=0, status="Unknown", error=str(e))

    async def place_bracket(
        self,
        account_id: int,
        contract_id: int,
        action: Literal["Buy", "Sell"],
        quantity: int,
        entry_price: Optional[float] = None,
        take_profit_points: float = 0,
        stop_loss_points: float = 0,
        symbol: Optional[str] = None,
        attempt_marker: Optional[str] = None,
    ) -> BracketOrderResult:
        """Place a bracket order (entry + TP + SL) via Tradovate's startOrderStrategy.

        Uses /orderstrategy/startorderstrategy with orderStrategyTypeId=2 (bracket).
        The params field is a JSON string with entry version and bracket legs.

        IMPORTANT: Tradovate's profitTarget/stopLoss bracket fields are in POINTS
        (price distance), NOT ticks. Callers must convert ticks to points before
        calling this method: points = ticks * tick_size.

        Tradovate bracket sign convention:
        - profitTarget positive = above fill, negative = below fill
        - stopLoss positive = above fill, negative = below fill
        For Buy: TP above (+), SL below (-)
        For Sell: TP below (-), SL above (+)

        Args:
            entry_price: None for market entry
            take_profit_points: Distance in points for take profit (e.g., 4.0 for ES)
            stop_loss_points: Distance in points for stop loss (e.g., 9.75 for ES)
            symbol: Contract symbol (e.g., 'NQH6') — required by Tradovate API
        """
        entry_version = {
            "orderQty": quantity,
            "orderType": "Market" if entry_price is None else "Limit",
        }
        if entry_price is not None:
            entry_version["price"] = entry_price

        bracket_leg = {"qty": quantity}
        if take_profit_points > 0:
            if action == "Buy":
                bracket_leg["profitTarget"] = abs(take_profit_points)
            else:  # Sell: TP is below entry
                bracket_leg["profitTarget"] = -abs(take_profit_points)
        if stop_loss_points > 0:
            if action == "Buy":
                bracket_leg["stopLoss"] = -abs(stop_loss_points)
            else:  # Sell: SL is above entry
                bracket_leg["stopLoss"] = abs(stop_loss_points)
        bracket_leg["trailingStop"] = False

        params = json.dumps({
            "entryVersion": entry_version,
            "brackets": [bracket_leg],
        })

        payload = {
            "accountId": account_id,
            "accountSpec": str(account_id),
            "action": action,
            "symbol": symbol,
            "orderStrategyTypeId": 2,  # Bracket
            "params": params,
        }

        log.info(
            "placing_bracket: account=%d symbol=%s action=%s qty=%d tp_pts=%.2f sl_pts=%.2f",
            account_id, symbol, action, quantity, take_profit_points, stop_loss_points,
        )

        try:
            if attempt_marker is not None:
                from src.live.maintenance_admission import validate_attempt_marker
                payload["uuid"] = validate_attempt_marker(attempt_marker)
                result = await self.client.post_entry_once("/orderstrategy/startorderstrategy", json=payload)
            else:
                result = await self.client.post("/orderstrategy/startorderstrategy", json=payload)

            # Response is nested: {"orderStrategy": {"id": ..., "status": ...}}
            strategy_data = result.get("orderStrategy", result)
            strategy_id = strategy_data.get("id", 0)
            status = strategy_data.get("status", "Unknown")

            log.info(
                "bracket_order_placed: strategy_id=%d action=%s qty=%d status=%s",
                strategy_id, action, quantity, status,
            )

            return BracketOrderResult(
                # Strategy response does not identify the native entry order.
                entry_order_id=0,
                native_order_strategy_id=strategy_id,
                tp_order_id=0,
                sl_order_id=0,
                status=status,
            )

        except Exception as e:
            log.error("bracket_order_failed: error=%s", str(e))
            return BracketOrderResult(
                entry_order_id=0,
                tp_order_id=0,
                sl_order_id=0,
                status="Unknown",
                error=str(e),
            )

    async def cancel_order(self, order_id: int) -> bool:
        """Cancel an open order."""
        try:
            await self.client.post("/order/cancelorder", json={"orderId": order_id})
            log.info("order_cancelled: order_id=%d", order_id)
            return True
        except Exception as e:
            log.error("order_cancel_failed: order_id=%d error=%s", order_id, str(e))
            return False

    async def modify_order(
        self,
        order_id: int,
        price: Optional[float] = None,
        stop_price: Optional[float] = None,
        quantity: Optional[int] = None,
    ) -> bool:
        """Modify an existing order."""
        payload = {"orderId": order_id}
        if price is not None:
            payload["price"] = price
        if stop_price is not None:
            payload["stopPrice"] = stop_price
        if quantity is not None:
            payload["orderQty"] = quantity

        try:
            await self.client.post("/order/modifyorder", json=payload)
            log.info("order_modified: order_id=%d", order_id)
            return True
        except Exception as e:
            log.error("order_modify_failed: order_id=%d error=%s", order_id, str(e))
            return False

    async def flatten_position(
        self, account_id: int, contract_id: int
    ) -> bool:
        """Close all positions for a contract in an account."""
        try:
            # Get current position
            positions = await self.client.get_positions(account_id)
            for pos in positions:
                if pos.get("contractId") == contract_id and pos.get("netPos", 0) != 0:
                    net_pos = pos["netPos"]
                    action = "Sell" if net_pos > 0 else "Buy"
                    qty = abs(net_pos)

                    await self.place_order(
                        account_id=account_id,
                        contract_id=contract_id,
                        action=action,
                        order_type="Market",
                        quantity=qty,
                    )
                    log.info(
                        "position_flattened: account_id=%d contract_id=%d closed_qty=%d",
                        account_id,
                        contract_id,
                        qty,
                    )
            return True
        except Exception as e:
            log.error(
                "flatten_failed: account_id=%d contract_id=%d error=%s",
                account_id,
                contract_id,
                str(e),
            )
            return False

    async def get_positions(self, account_id: int) -> list[PositionInfo]:
        """Get current positions for an account."""
        raw = await self.client.get_positions(account_id)
        positions = []
        for p in raw:
            if p.get("netPos", 0) != 0:
                positions.append(
                    PositionInfo(
                        account_id=account_id,
                        contract_id=p.get("contractId", 0),
                        net_pos=p.get("netPos", 0),
                        avg_price=p.get("netPrice", 0),
                        realized_pnl=p.get("realizedPnl", 0),
                        unrealized_pnl=p.get("prevPos", 0),  # Approximation
                    )
                )
        return positions

    async def get_account_balance(self, account_id: int) -> dict:
        """Get account balance information."""
        accounts = await self.client.get_accounts()
        for acc in accounts:
            if acc.get("id") == account_id:
                return {
                    "balance": acc.get("cashBalance", 0),
                    "realized_pnl": acc.get("realizedPnl", 0),
                    "margin_used": acc.get("marginUsed", 0),
                }
        return {"balance": 0, "realized_pnl": 0, "margin_used": 0}
