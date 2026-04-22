"""V4.1.16: Manually clear an orphan-quarantine flag after operator confirms broker is flat.

Workflow:
1. Executor session-close flatten fails 3x → strategy quarantined (orphan_quarantined_at set,
   strategy refuses new entries, Telegram alert fired).
2. Operator manually flattens the position in NinjaTrader.
3. Operator runs:
       python -m src.live.clear_orphan --strategy-id N --confirm

   The CLI verifies CrossTrade /positions shows the strategy's account+instrument flat.
   If the position is still open, the clear is REFUSED — flatten it first.
4. On success: orphan_quarantined_at is set NULL in DB, the open live_positions row (if
   any) is closed with realized_pnl=NULL and a notes marker. Next executor reload picks
   up the cleared state and resumes signal generation.

Usage:
    python -m src.live.clear_orphan --list
    python -m src.live.clear_orphan --strategy-id 58
    python -m src.live.clear_orphan --strategy-id 58 --confirm
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime

from sqlalchemy import text

from src.database.connection import get_db
from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


def list_quarantined() -> list[dict]:
    with get_db() as db:
        rows = db.execute(text("""
            SELECT ls.id, ls.orphan_quarantined_at, sa.name AS account,
                   COALESCE(sa.broker_account_name, sa.name) AS broker_account,
                   w.instrument_id, w.name AS winner_name, ls.current_position
            FROM live_strategies ls
            JOIN winners w ON w.id = ls.winner_id
            JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            WHERE ls.orphan_quarantined_at IS NOT NULL
            ORDER BY ls.orphan_quarantined_at
        """)).fetchall()
        return [dict(r._mapping) for r in rows]


def load_strategy(strategy_id: int) -> dict | None:
    with get_db() as db:
        row = db.execute(text("""
            SELECT ls.id, ls.orphan_quarantined_at, ls.current_position,
                   COALESCE(sa.broker_account_name, sa.name) AS broker_account,
                   w.instrument_id, w.name AS winner_name
            FROM live_strategies ls
            JOIN winners w ON w.id = ls.winner_id
            JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            WHERE ls.id = :id
        """), {"id": strategy_id}).fetchone()
        return dict(row._mapping) if row else None


async def broker_position_for(broker_account: str, instrument_id: str):
    """Return the CT PositionInfo matching the strategy's account+base instrument, or None.

    Uses CrossTradeTrader.get_positions which already filters out qty==0 and
    normalizes the response into PositionInfo dataclasses.
    """
    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)
    trader = CrossTradeTrader(client)
    try:
        positions = await trader.get_positions(account_name=broker_account)
    finally:
        await client.close()
    base = instrument_id.split(".")[0]  # "MES.v.0" -> "MES"
    for p in positions:
        instr = (p.instrument or "").split(" ")[0]  # "MES JUN26" -> "MES"
        if instr.startswith(base) or base.startswith(instr):
            return p
    return None


def clear_in_db(strategy_id: int) -> tuple[int, int]:
    """Set orphan_quarantined_at = NULL, close any open live_positions row.

    Returns (strategies_updated, positions_closed).
    """
    with get_db() as db:
        ls_res = db.execute(text("""
            UPDATE live_strategies
            SET orphan_quarantined_at = NULL,
                current_position = 0,
                updated_at = NOW()
            WHERE id = :id AND orphan_quarantined_at IS NOT NULL
        """), {"id": strategy_id})
        lp_res = db.execute(text("""
            UPDATE live_positions
            SET closed_at = NOW(),
                realized_pnl = COALESCE(realized_pnl, NULL)
            WHERE live_strategy_id = :id AND closed_at IS NULL
        """), {"id": strategy_id})
        return (ls_res.rowcount or 0, lp_res.rowcount or 0)


async def main() -> int:
    ap = argparse.ArgumentParser(description="Clear an orphan-quarantine flag after manually flattening at the broker.")
    ap.add_argument("--list", action="store_true", help="List currently quarantined strategies and exit.")
    ap.add_argument("--strategy-id", type=int, help="Strategy id to clear.")
    ap.add_argument("--confirm", action="store_true", help="Actually clear (otherwise dry-run).")
    args = ap.parse_args()

    if args.list:
        rows = list_quarantined()
        if not rows:
            print("No strategies are currently quarantined.")
            return 0
        print(f"Currently quarantined ({len(rows)}):")
        for r in rows:
            print(f"  strategy_id={r['id']:3d} since={r['orphan_quarantined_at']} "
                  f"account={r['broker_account']} instrument={r['instrument_id']} "
                  f"position={r['current_position']} winner={r['winner_name']}")
        return 0

    if args.strategy_id is None:
        ap.error("--strategy-id is required (or use --list)")

    strat = load_strategy(args.strategy_id)
    if not strat:
        print(f"ERROR: strategy {args.strategy_id} not found", file=sys.stderr)
        return 2
    if strat["orphan_quarantined_at"] is None:
        print(f"strategy {args.strategy_id} is not quarantined (nothing to do)")
        return 0

    print(f"Strategy {args.strategy_id}: {strat['winner_name']} on {strat['instrument_id']} "
          f"@ {strat['broker_account']}")
    print(f"  Quarantined since: {strat['orphan_quarantined_at']}")
    print(f"  DB current_position: {strat['current_position']}")
    print(f"  Checking broker (CrossTrade) for any open position on this account+instrument...")

    open_pos = await broker_position_for(strat["broker_account"], strat["instrument_id"])
    if open_pos:
        print()
        print("REFUSING TO CLEAR — broker still shows an open position:")
        print(f"  account={open_pos.account_name} instrument={open_pos.instrument} "
              f"qty={open_pos.net_pos} avg={open_pos.avg_price}")
        print("Manually flatten in NinjaTrader, then re-run this command.")
        return 3

    print("  Broker confirms FLAT for this account+instrument.")
    if not args.confirm:
        print()
        print("Dry-run only. Re-run with --confirm to clear the quarantine.")
        return 0

    ls_n, lp_n = clear_in_db(args.strategy_id)
    print(f"Updated live_strategies rows: {ls_n}")
    print(f"Closed live_positions rows: {lp_n}")
    print()
    print("Quarantine cleared. The executor will pick up the change on the next strategy reload")
    print("(within ~60s) and resume normal signal generation.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
