#!/usr/bin/env python3
"""
Test fill tracking end-to-end.

Places alternating Buy/Sell bracket orders every 90 seconds on the demo account,
then verifies that fill detection, position tracking, and P&L calculation work.

Usage: Run on VPS where executor is running:
    cd ~/live/ralph-trades-v3/engine
    .venv/bin/python ../scripts/test_fill_tracking.py

It places trades directly via Tradovate (not through the executor).
The executor's _check_fills() should detect the fills and update the DB.
"""
import asyncio
import sys
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from src.tradovate.auth import TradovateAuth
from src.tradovate.client import TradovateClient
from src.tradovate.contracts import ContractManager
from src.tradovate.trading import TradovateTrader


ACCOUNT_ID = 40592268
NUM_TRADES = 4  # 2 buys + 2 sells
INTERVAL = 90  # seconds between trades


async def check_db_state():
    """Check the current state of live_orders, live_positions, live_strategies."""
    import subprocess
    cmds = [
        "SELECT id, action, status, avg_fill_price, filled_at FROM live_orders ORDER BY id DESC LIMIT 5",
        "SELECT id, quantity, avg_entry_price, current_price, unrealized_pnl, realized_pnl, closed_at FROM live_positions ORDER BY id DESC LIMIT 5",
        "SELECT id, daily_pnl, total_pnl, current_position FROM live_strategies WHERE is_enabled = TRUE",
    ]
    for sql in cmds:
        result = subprocess.run(
            ["psql", "-h", "localhost", "-U", "ralph", "-d", "ralph", "-c", sql],
            capture_output=True, text=True, env={"PGPASSWORD": "ralph", "PATH": "/usr/bin"}
        )
        print(result.stdout)


async def main():
    print("=== Fill Tracking Test ===\n")
    print(f"Will place {NUM_TRADES} trades, {INTERVAL}s apart\n")

    auth = TradovateAuth()
    client = TradovateClient(auth)
    contracts = ContractManager(client)
    trader = TradovateTrader(client)

    # Use MNQ (Micro NQ) to minimize cost — $2/point instead of $20
    contract_id, symbol = await contracts.get_contract_id_and_symbol("MNQ.v.0")
    print(f"Contract: {symbol} (id={contract_id})")

    if not contract_id:
        print("ERROR: Could not resolve MNQ contract")
        await client.close()
        return

    actions = ["Buy", "Sell", "Buy", "Sell"]

    for i, action in enumerate(actions[:NUM_TRADES]):
        print(f"\n--- Trade {i+1}/{NUM_TRADES} at {datetime.utcnow().strftime('%H:%M:%S')} UTC ---")
        print(f"Placing: {action} 1 {symbol}, TP=20 ticks, SL=20 ticks")

        result = await trader.place_bracket(
            account_id=ACCOUNT_ID,
            contract_id=contract_id,
            action=action,
            quantity=1,
            take_profit_ticks=20,
            stop_loss_ticks=20,
            symbol=symbol,
        )

        print(f"Result: strategy_id={result.entry_order_id} status={result.status} error={result.error}")

        if result.status == "Rejected" or result.error:
            print("Order rejected, stopping test")
            break

        # Check positions after placement
        await asyncio.sleep(3)
        positions = await client.get_positions(ACCOUNT_ID)
        for p in positions:
            if p.get("contractId") == contract_id:
                print(f"Tradovate position: netPos={p.get('netPos')} netPrice={p.get('netPrice')}")

        if i < NUM_TRADES - 1:
            print(f"\nWaiting {INTERVAL}s before next trade...")
            # Check DB state while waiting
            await asyncio.sleep(30)
            print("\n--- DB State (30s after trade) ---")
            await check_db_state()
            await asyncio.sleep(INTERVAL - 30)

    # Final check
    await asyncio.sleep(15)
    print("\n\n=== FINAL DB STATE ===")
    await check_db_state()

    # Cancel any remaining bracket orders
    print("\nCleaning up — cancelling any active order strategies...")
    try:
        strategies = await client.get_order_strategies(ACCOUNT_ID)
        for s in strategies:
            if s.get("status") == "ActiveStrategy":
                try:
                    await client.post(
                        "/orderStrategy/interruptorderstrategy",
                        json={"orderStrategyId": s["id"]},
                    )
                    print(f"  Cancelled strategy {s['id']}")
                except Exception as e:
                    print(f"  Failed to cancel {s['id']}: {e}")
    except Exception as e:
        print(f"  Cleanup error: {e}")

    await client.close()
    print("\n=== Test Complete ===")


if __name__ == "__main__":
    asyncio.run(main())
