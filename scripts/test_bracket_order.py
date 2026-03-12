#!/usr/bin/env python3
"""
Test bracket order placement via Tradovate API.

Places a small bracket order on the demo account to verify
the startOrderStrategy endpoint works correctly.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from src.tradovate.auth import TradovateAuth
from src.tradovate.client import TradovateClient
from src.tradovate.contracts import ContractManager
from src.tradovate.trading import TradovateTrader


async def main():
    print("=== Tradovate Bracket Order Test ===\n")

    # 1. Authenticate
    auth = TradovateAuth()
    token = await auth.get_token()
    print(f"Auth: OK (token starts with {token[:20]}...)")

    client = TradovateClient(auth)

    # 2. Resolve NQ front-month contract
    contracts = ContractManager(client)
    contract_id, symbol = await contracts.get_contract_id_and_symbol("NQ.v.0")
    print(f"Contract: {symbol} (id={contract_id})")

    if not contract_id:
        print("ERROR: Could not resolve NQ contract")
        await client.close()
        return

    # 3. Place a bracket order (1 NQ, small TP/SL)
    trader = TradovateTrader(client)
    account_id = 40592268  # Demo account numeric ID

    print(f"\nPlacing bracket order: Sell 1 {symbol}, TP=10 ticks, SL=10 ticks...")
    result = await trader.place_bracket(
        account_id=account_id,
        contract_id=contract_id,
        action="Sell",
        quantity=1,
        take_profit_ticks=10,
        stop_loss_ticks=10,
        symbol=symbol,
    )

    print(f"\nResult:")
    print(f"  entry_order_id: {result.entry_order_id}")
    print(f"  status: {result.status}")
    print(f"  error: {result.error}")

    if result.status != "Rejected" and result.entry_order_id > 0:
        print("\n*** SUCCESS — bracket order placed! ***")
        # Cancel it immediately
        print("Cancelling test order...")
        # For strategy orders, we need to use a different cancel endpoint
        try:
            cancel_result = await client.post(
                "/orderStrategy/interruptorderstrategy",
                json={"orderStrategyId": result.entry_order_id},
            )
            print(f"Cancel result: {cancel_result}")
        except Exception as e:
            print(f"Cancel failed (may already be filled): {e}")
    else:
        print(f"\n*** FAILED — order rejected ***")

    await client.close()


if __name__ == "__main__":
    asyncio.run(main())
