#!/usr/bin/env python3
"""
CrossTrade Integration Test

Tests the CrossTrade webhook and REST API connectivity.
Run this before going live to verify everything works.

Usage:
    cd engine
    python -m scripts.test_crosstrade              # Connectivity test only
    python -m scripts.test_crosstrade --trade       # Place a test trade (markets must be open)
    python -m scripts.test_crosstrade --accounts    # List available NinjaTrader accounts
"""

import asyncio
import argparse
import os
import sys

# Add engine to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))


async def test_connectivity():
    """Test basic CrossTrade API connectivity."""
    from src.crosstrade.auth import CrossTradeAuth
    from src.crosstrade.client import CrossTradeClient

    print("=== CrossTrade Connectivity Test ===\n")

    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)

    # Check credentials
    if not auth.secret_key:
        print("ERROR: CROSSTRADE_SECRET_KEY not set in .env")
        return False
    print(f"Secret key: {auth.secret_key[:8]}...{auth.secret_key[-4:]}")

    if not auth.webhook_url:
        print("ERROR: CROSSTRADE_WEBHOOK_URL not set in .env")
        return False
    print(f"Webhook URL: {auth.webhook_url[:50]}...")

    # Test REST API — list accounts
    print("\n--- Testing REST API ---")
    try:
        accounts = await client.get_accounts()
        print(f"Accounts found: {len(accounts) if isinstance(accounts, list) else 'response: ' + str(accounts)[:200]}")
        if isinstance(accounts, list):
            for acc in accounts:
                print(f"  - {acc}")
        else:
            print(f"  Raw response: {str(accounts)[:300]}")
    except Exception as e:
        print(f"REST API error (accounts): {e}")
        print("  This may be normal if the REST API requires a different auth or plan tier.")

    # Test REST API — list positions
    try:
        positions = await client.get_positions()
        print(f"\nPositions: {len(positions) if isinstance(positions, list) else str(positions)[:200]}")
    except Exception as e:
        print(f"REST API error (positions): {e}")

    await client.close()
    print("\nConnectivity test complete.")
    return True


async def test_accounts():
    """List all NinjaTrader accounts visible to CrossTrade."""
    from src.crosstrade.auth import CrossTradeAuth
    from src.crosstrade.client import CrossTradeClient

    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)

    print("=== NinjaTrader Accounts ===\n")
    try:
        accounts = await client.get_accounts()
        if isinstance(accounts, list):
            for acc in accounts:
                print(f"  {acc}")
        else:
            print(f"Response: {accounts}")
    except Exception as e:
        print(f"Error: {e}")

    await client.close()


async def test_trade(account: str = "SimRalph-1", instrument: str = "MES"):
    """Place a test bracket trade via CrossTrade webhook.

    Uses MES (Micro E-mini S&P) by default for minimal risk.
    """
    from src.crosstrade.auth import CrossTradeAuth
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader

    print(f"=== CrossTrade Test Trade ===")
    print(f"Account: {account}")
    print(f"Instrument: {instrument}")
    print(f"Action: BUY 1 {instrument} MARKET")
    print(f"TP: 16 ticks | SL: 32 ticks\n")

    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)
    trader = CrossTradeTrader(client)

    print("Sending webhook signal...")
    result = await trader.place_bracket(
        account_name=account,
        instrument_id=f"{instrument}.v.0",
        action="Buy",
        quantity=1,
        tp_ticks=16,
        sl_ticks=32,
    )

    print(f"\nResult:")
    print(f"  Status: {result.status}")
    print(f"  Error: {result.error or 'None'}")
    print(f"  Entry Order ID: {result.entry_order_id}")

    if result.status == "Sent":
        print("\nWebhook signal sent successfully!")
        print("Check NinjaTrader to verify the order appeared.")

        # Give NinjaTrader a moment to process, then check positions
        print("\nWaiting 5 seconds then checking positions...")
        await asyncio.sleep(5)

        try:
            positions = await trader.get_positions(account)
            if positions:
                for pos in positions:
                    print(f"  Position: {pos.instrument} qty={pos.net_pos} avg_price={pos.avg_price}")
            else:
                print("  No positions found (order may still be processing)")
        except Exception as e:
            print(f"  Position check error: {e}")
    else:
        print(f"\nOrder FAILED: {result.error}")

    await client.close()


async def investigate_fill_prices(account: str = "SimRalph-5", instrument: str = "MES"):
    """Investigate fill price accuracy: positions API vs executions API.

    Places trades on SimRalph-5 and compares:
    - averagePrice from /positions (what executor currently uses)
    - actual fill price from /executions (what executor should use)
    """
    import json

    from src.crosstrade.auth import CrossTradeAuth
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader

    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)
    trader = CrossTradeTrader(client)

    nt_instrument = f"{instrument} 06-26"

    print("=" * 70)
    print(f"  FILL PRICE INVESTIGATION")
    print(f"  Account: {account} | Instrument: {nt_instrument}")
    print("=" * 70)

    def dump(label, data):
        print(f"\n--- {label} ---")
        if isinstance(data, (list, dict)):
            print(json.dumps(data, indent=2, default=str))
        else:
            print(data)

    # Step 0: Pre-trade state
    print("\n\n[STEP 0] Pre-trade state")
    raw_pos_before = await client.get(f"/positions?account={account}")
    dump(f"GET /positions?account={account}", raw_pos_before)

    # Test if executions endpoint exists
    try:
        raw_exec_before = await client.get(f"/executions?account={account}")
        dump(f"GET /executions?account={account}", raw_exec_before)
        has_executions_api = True
    except Exception as e:
        print(f"\n  /executions endpoint: {e}")
        has_executions_api = False
        raw_exec_before = []

    # Also try /orders for working bracket orders
    try:
        raw_orders = await client.get(f"/orders?account={account}")
        dump(f"GET /orders?account={account}", raw_orders)
    except Exception as e:
        print(f"\n  /orders endpoint: {e}")

    # Step 1: Place market BUY with bracket
    print(f"\n\n[STEP 1] Placing BUY 1 {nt_instrument} on {account} (bracket: TP=16t SL=39t)")
    result = await trader.place_bracket(
        account_name=account,
        instrument_id=f"{instrument}.v.0",
        action="Buy",
        quantity=1,
        tp_ticks=16,
        sl_ticks=39,
    )
    print(f"  Webhook result: status={result.status}, error={result.error}")
    if result.error:
        print("  ABORTING — order failed")
        await client.close()
        return

    # Step 2: Poll positions + executions at increasing delays
    for delay in [1, 3, 5, 10]:
        print(f"\n\n[STEP 2.{delay}] After {delay}s delay...")
        await asyncio.sleep(delay)

        raw_pos = await client.get(f"/positions?account={account}")
        dump(f"Positions after {delay}s", raw_pos)

        if has_executions_api:
            try:
                raw_exec = await client.get(f"/executions?account={account}")
                dump(f"Executions after {delay}s", raw_exec)
            except Exception:
                pass

        # Also check orders (bracket TP/SL)
        try:
            raw_orders = await client.get(f"/orders?account={account}")
            dump(f"Orders after {delay}s", raw_orders)
        except Exception:
            pass

        # Extract position avg price
        positions = raw_pos.get("positions", []) if isinstance(raw_pos, dict) else raw_pos if isinstance(raw_pos, list) else []
        for p in positions:
            inst = p.get("instrument", "")
            if instrument in inst:
                print(f"\n  >>> POSITION averagePrice = {p.get('averagePrice')}")
                print(f"  >>> POSITION quantity = {p.get('quantity')}")
                print(f"  >>> POSITION marketPosition = {p.get('marketPosition')}")
                print(f"  >>> POSITION unrealizedPnL = {p.get('unrealizedProfitLoss')}")
                print(f"  >>> ALL FIELDS = {json.dumps(p, default=str)}")

        if positions:
            break

    # Step 3: Flatten
    print(f"\n\n[STEP 3] Flattening {account}...")
    await trader.flatten_position(account, f"{instrument}.v.0")
    await asyncio.sleep(3)

    raw_pos_after = await client.get(f"/positions?account={account}")
    dump("Positions after flatten", raw_pos_after)

    if has_executions_api:
        try:
            raw_exec_after = await client.get(f"/executions?account={account}")
            dump("Executions after flatten", raw_exec_after)
        except Exception:
            pass

    print("\n\n" + "=" * 70)
    print("  INVESTIGATION COMPLETE")
    print("=" * 70)
    print("  Key question: does averagePrice from /positions match the actual NinjaTrader fill?")
    print("  Check NinjaTrader's Executions tab to compare.")

    await client.close()
    print("\nInvestigation complete.")


def main():
    parser = argparse.ArgumentParser(description="Test CrossTrade integration")
    parser.add_argument("--trade", action="store_true", help="Place a test trade")
    parser.add_argument("--investigate", action="store_true", help="Investigate fill prices")
    parser.add_argument("--accounts", action="store_true", help="List accounts")
    parser.add_argument("--account", default="SimRalph-1", help="Account name for test trade")
    parser.add_argument("--instrument", default="MES", help="Instrument for test trade")
    args = parser.parse_args()

    if args.accounts:
        asyncio.run(test_accounts())
    elif args.investigate:
        asyncio.run(investigate_fill_prices(args.account, args.instrument))
    elif args.trade:
        asyncio.run(test_trade(args.account, args.instrument))
    else:
        asyncio.run(test_connectivity())


if __name__ == "__main__":
    main()
