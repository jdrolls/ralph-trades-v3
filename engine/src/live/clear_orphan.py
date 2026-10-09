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

#2186 broker contradiction (OCO double fill seen only as a reversal / over-size):
the executor quarantines the seat with recovery suppressed, stamps the open
live_positions row close_reason='unresolved_broker_contradiction' (same
transaction as the gate), and refuses to book ANY ordinary strategy exit against
it — after a restart, for every quarantined + recovery-suppressed seat with an
open row, marker or not — (the delayed native history may hold
only the reversing leg, which would book the wrong price and P&L). Resolve it by
hand: verify the true broker position and working orders in NinjaTrader, flatten
the residual position there, then run ``--strategy-id N --confirm`` below. The
row is closed with realized_pnl left NULL (never a strategy trade) and keeps the
marker as its audit trail; record the real P&L of the incident separately if
needed. Restart (or hot-reload) the executor so it reloads the cleared seat.

Usage:
    python -m src.live.clear_orphan --list
    python -m src.live.clear_orphan --strategy-id 58
    python -m src.live.clear_orphan --strategy-id 58 --confirm

    # For a broker-flat stale state with no live_positions row, run ON ralph-live
    # only after `sudo -n /usr/bin/systemctl stop ralph-live` and direct NinjaTrader confirms
    # the original entry was canceled without a fill:
    python -m src.live.clear_orphan --strategy-id N --repair-missing-ledger --confirm \
        --broker-order-canceled-without-fill
    sudo -n /usr/bin/systemctl start ralph-live

    # For unmatched/mirror accounts (e.g. TDFYSL*, downstream CrossTrade mirrors
    # not in sim_accounts — Ralph's post-session sweep never manages these):
    python -m src.live.clear_orphan --account TDFYSL50386091176 --instrument QM
    python -m src.live.clear_orphan --account TDFYSL50386091176 --instrument QM --confirm
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import sys
from datetime import datetime

from sqlalchemy import text

from src.database.connection import get_db
from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader, _get_front_month_mmyy
from src.live._flatten_recovery import instrument_matches, working_orders_with_remaining_qty
from src.utils.log_hygiene import apply_log_hygiene

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# #2117: --confirm sends a CrossTrade webhook; keep its secret URL out of the log.
apply_log_hygiene()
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
        positions = await trader.get_positions(
            account_name=broker_account,
            raise_on_degraded=True,
        )
    finally:
        await client.close()
    base = instrument_id.split(".")[0]  # "MES.v.0" -> "MES"
    for p in positions:
        if instrument_matches(p.instrument or "", base):
            return p
    return None


async def broker_working_orders_for(broker_account: str, instrument_id: str) -> list[str]:
    """Return matching working-order identifiers from a strict CrossTrade read."""
    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)
    trader = CrossTradeTrader(client)
    try:
        orders = await trader.get_orders(
            account_name=broker_account,
            raise_on_degraded=True,
        )
    finally:
        await client.close()
    return working_orders_with_remaining_qty(orders, instrument_id.split(".")[0])


def executor_is_stopped() -> tuple[bool, str]:
    """Verify the local money-path executor is stopped before state-only repair."""
    try:
        result = subprocess.run(
            [
                "/usr/bin/systemctl", "show", "ralph-live",
                "--property=LoadState,ActiveState", "--value",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"could not inspect ralph-live.service: {error}"

    states = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0 or len(states) != 2 or states[0] != "loaded":
        detail = result.stderr.strip() or result.stdout.strip() or f"exit={result.returncode}"
        return False, f"could not verify ralph-live.service state: {detail}"
    if states[1] not in {"inactive", "failed"}:
        return False, f"ralph-live.service is {states[1]}"
    return True, states[1]


def clear_in_db(strategy_id: int) -> tuple[int, int]:
    """Set orphan_quarantined_at = NULL, close any open live_positions row.

    Returns (strategies_updated, positions_closed).
    """
    with get_db() as db:
        ls_res = db.execute(text("""
            UPDATE live_strategies
            SET orphan_quarantined_at = NULL,
                orphan_recovery_suppressed = FALSE,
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
        # Keep the terminal recovery-alert contract incident-scoped: a
        # manual clear resolves this orphan just as an automatic recovery
        # does, so a later quarantine of the same strategy may page again.
        try:
            # A savepoint keeps a pre-alert_dedup schema from poisoning the
            # enclosing manual-clear transaction after the DELETE fails.
            with db.begin_nested():
                db.execute(text("""
                    DELETE FROM alert_dedup
                    WHERE alert_type IN ('orphan_quarantine', 'orphan_recovery_exhausted')
                      AND (subject_id = :id OR subject_id LIKE :prefix)
                """), {"id": str(strategy_id), "prefix": f"{strategy_id}:%"})
        except Exception as exc:
            # Clearing a known-flat orphan must never be blocked by optional
            # alert bookkeeping (including a pre-alert_dedup installation).
            log.warning("clear_orphan_alert_dedup_ack_failed: strategy_id=%d error=%s", strategy_id, exc)
        return (ls_res.rowcount or 0, lp_res.rowcount or 0)


def has_open_position_ledger(strategy_id: int) -> bool:
    """Return whether the strategy has an open local position ledger row."""
    with get_db() as db:
        return db.execute(text("""
            SELECT 1
            FROM live_positions
            WHERE live_strategy_id = :id AND closed_at IS NULL
            LIMIT 1
        """), {"id": strategy_id}).fetchone() is not None


def clear_confirmed_missing_ledger_state(
    strategy_id: int, expected_position: int,
) -> int:
    """Clear a finalized broker-flat stale state without changing historical P&L.

    This command runs only while the executor is stopped. It clears an uncertainty
    quarantine as well as the stale runtime field; the subsequent service start
    loads the repaired state from the database.
    """
    with get_db() as db:
        result = db.execute(text("""
            UPDATE live_strategies
            SET current_position = 0,
                orphan_quarantined_at = NULL,
                orphan_recovery_suppressed = FALSE,
                updated_at = NOW()
            WHERE id = :id
              AND current_position = :expected_position
              AND NOT EXISTS (
                  SELECT 1
                  FROM live_positions
                  WHERE live_strategy_id = :id AND closed_at IS NULL
              )
        """), {
            "id": strategy_id,
            "expected_position": expected_position,
        })
        return result.rowcount or 0


async def flatten_unmatched(account: str, instrument_base: str, confirm: bool) -> int:
    """Flatten a position on any CrossTrade account, bypassing DB strategy lookup.

    For use with UNMATCHED accounts (downstream CT mirror accounts like TDFYSL*)
    that are not tracked in sim_accounts / live_strategies.

    The executor's post-session sweep never touches these — it only manages
    strategies loaded from the DB. If CrossTrade fails to copy a flatten from
    the source sim account to a downstream mirror, the mirror stays open and
    this command is the programmatic escape hatch.

    Usage:
        python -m src.live.clear_orphan --account TDFYSL50386091176 --instrument QM
        python -m src.live.clear_orphan --account TDFYSL50386091176 --instrument QM --confirm
    """
    # Normalise: accept "QM", "QM.v.0", or "QM JUN26" — extract the base symbol
    base = instrument_base.split(".")[0].split(" ")[0].upper()
    instrument_id = f"{base}.v.0"

    # Resolve front month so we can show the full NT instrument name in output
    mmyy = _get_front_month_mmyy(base)
    nt_instrument = f"{base} {mmyy}"

    print(f"Unmatched account flatten: account={account} instrument={nt_instrument}")
    print(f"  NOTE: This account is not in Ralph's sim_accounts — no DB state will be modified.")
    print(f"  Checking CrossTrade for open position on this account+instrument...")

    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)
    trader = CrossTradeTrader(client)
    try:
        open_pos = None
        positions = await trader.get_positions(
            account_name=account,
            raise_on_degraded=True,
        )
        for p in positions:
            p_base = (p.instrument or "").split(" ")[0]
            if p_base.upper() == base:
                open_pos = p
                break
    finally:
        await client.close()

    if open_pos is None:
        print(f"  Broker shows NO open position for {account} on {base}.")
        print("  Nothing to flatten.")
        return 0

    print(f"  Open position: qty={open_pos.net_pos:+d} avg={open_pos.avg_price} "
          f"unrealized={open_pos.unrealized_pnl:.2f}")

    if not confirm:
        print()
        print(f"Dry-run only. Re-run with --confirm to send the flatten webhook.")
        return 0

    # Re-open a fresh client for the actual flatten (prior client was closed above)
    auth2 = CrossTradeAuth()
    client2 = CrossTradeClient(auth2)
    trader2 = CrossTradeTrader(client2)
    try:
        ok = await trader2.flatten_position(account, instrument_id)
    finally:
        await client2.close()

    if not ok:
        print(f"ERROR: CrossTrade flatten webhook returned failure for {account} {nt_instrument}.",
              file=sys.stderr)
        print("Position may still be open. Verify in NinjaTrader.", file=sys.stderr)
        return 4

    print(f"Flatten sent: {account} {nt_instrument}")
    print("Verify in NinjaTrader that the position is now flat.")
    return 0


async def main() -> int:
    ap = argparse.ArgumentParser(
        description="Clear an orphan-quarantine flag, or flatten a position on an unmatched CT account."
    )
    ap.add_argument("--list", action="store_true", help="List currently quarantined strategies and exit.")
    ap.add_argument("--strategy-id", type=int, help="Strategy id to clear (DB-tracked strategies only).")
    ap.add_argument(
        "--repair-missing-ledger",
        action="store_true",
        help="Repair a finalized broker-flat stale position with no local ledger while executor is stopped.",
    )
    ap.add_argument(
        "--broker-order-canceled-without-fill",
        action="store_true",
        help="Attest that NinjaTrader shows the original entry was canceled without a fill (required for missing-ledger repair).",
    )
    ap.add_argument("--account", help="Account name for direct flatten of an unmatched/mirror account.")
    ap.add_argument("--instrument", help="Instrument base symbol (e.g. QM, MCL) for --account mode.")
    ap.add_argument("--confirm", action="store_true", help="Actually execute (otherwise dry-run).")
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

    # --account mode: flatten any CT account+instrument without DB lookup
    if args.account:
        if not args.instrument:
            ap.error("--instrument is required with --account (e.g. --instrument QM)")
        return await flatten_unmatched(args.account, args.instrument, args.confirm)

    if args.strategy_id is None:
        ap.error("--strategy-id is required (or use --list, or use --account + --instrument)")

    strat = load_strategy(args.strategy_id)
    if not strat:
        print(f"ERROR: strategy {args.strategy_id} not found", file=sys.stderr)
        return 2
    if not args.repair_missing_ledger and strat["orphan_quarantined_at"] is None:
        print(f"strategy {args.strategy_id} is not quarantined (nothing to do)")
        return 0

    print(f"Strategy {args.strategy_id}: {strat['winner_name']} on {strat['instrument_id']} "
          f"@ {strat['broker_account']}")
    print(f"  DB current_position: {strat['current_position']}")

    expected_position: int | None = None
    if args.repair_missing_ledger:
        try:
            expected_position = int(strat["current_position"])
        except (TypeError, ValueError):
            print("REFUSING TO REPAIR — DB current_position is not an integer.", file=sys.stderr)
            return 2
        if expected_position == 0:
            print("Nothing to repair — DB already records this strategy as flat.")
            return 0
        if has_open_position_ledger(args.strategy_id):
            print("REFUSING TO REPAIR — an open live_positions ledger row exists.")
            print("Use the normal durable-close path; this command never infers or erases P&L.")
            return 3
        executor_stopped, executor_state = executor_is_stopped()
        if not executor_stopped:
            print(f"REFUSING TO REPAIR — {executor_state}.", file=sys.stderr)
            print("Stop ralph-live.service, verify the broker order was canceled without a fill in NinjaTrader, then retry.",
                  file=sys.stderr)
            return 3
        print(f"  Executor state: {executor_state} (safe for an offline state repair).")
        print("  Mode: missing-ledger state repair (no P&L or order history will be changed).")
    else:
        print(f"  Quarantined since: {strat['orphan_quarantined_at']}")

    print("  Checking broker (CrossTrade) for any open position on this account+instrument...")
    open_pos = await broker_position_for(strat["broker_account"], strat["instrument_id"])
    if open_pos:
        print()
        print("REFUSING TO CLEAR — broker still shows an open position:")
        print(f"  account={open_pos.account_name} instrument={open_pos.instrument} "
              f"qty={open_pos.net_pos} avg={open_pos.avg_price}")
        print("Manually flatten in NinjaTrader, then re-run this command.")
        return 3

    print("  Broker confirms FLAT for this account+instrument.")
    if args.repair_missing_ledger:
        try:
            working_order_ids = await broker_working_orders_for(
                strat["broker_account"], strat["instrument_id"],
            )
        except Exception as error:
            print(f"REFUSING TO REPAIR — could not strictly read CrossTrade working orders: {error}",
                  file=sys.stderr)
            return 3
        if working_order_ids:
            print("REFUSING TO REPAIR — matching CrossTrade working order(s) remain:")
            print(f"  {', '.join(working_order_ids)}")
            print("Cancel or finalize them in NinjaTrader, then verify the account again.")
            return 3
        print("  CrossTrade reports no matching working orders.")
        if not args.confirm:
            print()
            print("Dry-run only. After confirming in NinjaTrader that the original entry is")
            print("canceled without a fill, re-run with --repair-missing-ledger --confirm")
            print("--broker-order-canceled-without-fill to repair the state before restarting ralph-live.service.")
            return 0
        if not args.broker_order_canceled_without_fill:
            print("REFUSING TO REPAIR — --broker-order-canceled-without-fill is required with --confirm.",
                  file=sys.stderr)
            print("CrossTrade REST cannot prove an accepted webhook will never fill; confirm in")
            print("NinjaTrader that the original order was canceled without an execution first.", file=sys.stderr)
            return 3
        updated = clear_confirmed_missing_ledger_state(
            args.strategy_id, expected_position,
        )
        if updated != 1:
            print("REFUSING TO REPAIR — strategy state changed or an open ledger appeared.")
            return 4
        print("Cleared stale current_position and uncertainty quarantine. Order history and P&L ledger were preserved.")
        print("Restart ralph-live.service now; it will load the repaired state before accepting entries.")
        return 0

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
    print()
    print("NOTE (issue #237): propagation requires the reload-detector fingerprint to include")
    print("orphan_quarantined_at. The fix in executor.py:_strategy_field_fingerprint ensures the")
    print("NULL/timestamp toggle is detected. If your executor build predates that fix, you must")
    print("manually 'sudo systemctl restart ralph-live' for the in-memory state to refresh.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
