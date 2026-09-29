"""Attended, dry-run-first ledger repair for native-proven CrossTrade flat seats.

This tool never submits a broker order. It closes only explicitly allowlisted
ledger rows after exact native entry/exit proof and two consecutive strict,
account-scoped CrossTrade snapshots show the account/root flat with no orders.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
from types import SimpleNamespace
from typing import Optional

from sqlalchemy import text

from src.crosstrade.client import CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader
from src.database.connection import get_db
from src.live._flatten_recovery import instrument_matches
from src.live.executor import (
    StrategyExecutor,
    _current_et_trade_date,
    _daily_pnl_after_close,
)

log = logging.getLogger("flat_native_ledger_repair")
CONFIRMATION = "REPAIR NATIVE-PROVEN FLAT LEDGER ROWS"


def _normalize_account(value: object) -> str:
    return str(value or "").strip().casefold()


def _load_candidate(strategy_id: int) -> tuple[Optional[SimpleNamespace], str]:
    """Load exactly one open ledger row and its owning strategy identity."""
    with get_db() as db:
        rows = db.execute(text("""
            SELECT ls.id AS strategy_id, ls.winner_id AS strategy_winner_id,
                   ls.current_position, ls.daily_pnl,
                   ls.total_pnl, ls.last_trade_date, ls.last_signal_time,
                   ls.orphan_quarantined_at,
                   COALESCE(ls.orphan_recovery_suppressed, FALSE) AS recovery_suppressed,
                   COALESCE(sa.broker_account_name, sa.name) AS broker_account,
                   i.id AS instrument_id, i.point_value,
                   lp.id AS position_id, lp.contract_symbol, lp.effective_account,
                   lp.quantity, lp.opened_at, lp.avg_entry_price
            FROM live_strategies ls
            JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            JOIN winners w ON w.id = ls.winner_id
            JOIN instruments i ON i.id = w.instrument_id
            JOIN live_positions lp ON lp.live_strategy_id = ls.id
            WHERE ls.id = :sid AND lp.closed_at IS NULL
            ORDER BY lp.opened_at DESC
        """), {"sid": strategy_id}).fetchall()

    if len(rows) != 1:
        return None, f"expected exactly one open position row, found {len(rows)}"
    row = rows[0]
    account = str(row.broker_account or "").strip()
    position_account = str(row.effective_account or "").strip()
    symbol = str(row.contract_symbol or "").strip()
    instrument = str(row.instrument_id or "").strip()
    if not account or not position_account or _normalize_account(account) != _normalize_account(position_account):
        return None, "strategy and durable position account identities are blank or disagree"
    if not symbol or not instrument or not instrument_matches(symbol, instrument):
        return None, "durable contract and strategy instrument are blank or disagree"
    if int(row.quantity) == 0 or int(row.current_position) != int(row.quantity):
        return None, "strategy signed position does not match durable open position"
    if row.point_value is None or not math.isfinite(float(row.point_value)) or float(row.point_value) <= 0:
        return None, "instrument point value is unavailable or invalid"

    # Fail closed when a second live seat owns the same broker account/root.
    with get_db() as db:
        peers = db.execute(text("""
            SELECT lp.live_strategy_id, lp.contract_symbol
            FROM live_positions lp
            JOIN live_strategies ls ON ls.id = lp.live_strategy_id
            JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            WHERE lp.closed_at IS NULL
              AND LOWER(BTRIM(COALESCE(NULLIF(BTRIM(lp.effective_account), ''),
                           COALESCE(sa.broker_account_name, sa.name)))) = :account
        """), {"account": _normalize_account(account)}).fetchall()
    same_root = [p for p in peers if instrument_matches(p.contract_symbol or "", symbol)]
    if len(same_root) != 1 or int(same_root[0].live_strategy_id) != strategy_id:
        return None, f"same-account/root open-position cardinality is ambiguous ({len(same_root)})"

    return SimpleNamespace(**row._mapping), "candidate loaded"


async def _two_strict_flat_snapshots(
    trader: CrossTradeTrader, account: str, root: str, *, interval_s: float = 1.0,
) -> tuple[bool, str]:
    """Sequential exact-account reads; any degraded or contradictory read fails closed."""
    for sample in (1, 2):
        try:
            positions = await trader.get_positions(account, raise_on_degraded=True)
            orders = await trader.get_orders(account, raise_on_degraded=True)
        except Exception as exc:  # secrets/URLs are intentionally not logged
            return False, f"strict CrossTrade snapshot {sample} failed ({type(exc).__name__})"
        position_symbols = [str(getattr(p, "instrument", "") or "").strip() for p in positions]
        if any(not symbol for symbol in position_symbols):
            return False, f"strict CrossTrade snapshot {sample} has a position with unknown instrument"
        order_symbols = [
            str(o.get("instrument") or "").strip() if isinstance(o, dict) else ""
            for o in orders
        ]
        if any(not symbol for symbol in order_symbols):
            return False, f"strict CrossTrade snapshot {sample} has an order with unknown instrument"
        matching_positions = [symbol for symbol in position_symbols if instrument_matches(symbol, root)]
        matching_orders = [symbol for symbol in order_symbols if instrument_matches(symbol, root)]
        if matching_positions:
            return False, f"strict CrossTrade snapshot {sample} has matching positions"
        if matching_orders:
            return False, f"strict CrossTrade snapshot {sample} has matching orders"
        if sample == 1 and interval_s > 0:
            await asyncio.sleep(interval_s)
    return True, "two strict account-scoped snapshots show no matching positions or orders"


def _native_exit_price(candidate: SimpleNamespace) -> float:
    """Reuse the production closure-proof implementation; no broker writes occur."""
    strategy = SimpleNamespace(
        id=int(candidate.strategy_id),
        current_position=int(candidate.current_position),
        broker_account_name=str(candidate.broker_account),
    )
    executor = StrategyExecutor.__new__(StrategyExecutor)
    return float(executor._lookup_native_exit_fill_for_open_position(
        strategy, str(candidate.instrument_id),
    ))


def _commit_one(candidate: SimpleNamespace, exit_price: float, actor: str) -> None:
    """Atomically close the exact proven row, update strategy P&L, and audit it."""
    if not actor.strip():
        raise RuntimeError("operator identity is required for an applied repair")
    sid = int(candidate.strategy_id)
    pos_id = int(candidate.position_id)
    qty = int(candidate.quantity)
    entry = float(candidate.avg_entry_price)
    realized = round((exit_price - entry) * qty * float(candidate.point_value), 2)
    close_day = _current_et_trade_date()
    next_daily = _daily_pnl_after_close(
        float(candidate.daily_pnl or 0.0), candidate.last_trade_date,
        close_day, realized,
    )
    next_total = float(candidate.total_pnl or 0.0) + realized
    audit_reason = json.dumps({
        "position_id": pos_id,
        "opened_at": candidate.opened_at.isoformat(),
        "contract_symbol": candidate.contract_symbol,
        "quantity": qty,
        "entry_price": entry,
        "native_exit_price": exit_price,
        "proof": "production_native_closure_proof_and_two_strict_account_snapshots",
        "operator": actor,
    }, sort_keys=True)

    with get_db() as db:
        locked = db.execute(text("""
            SELECT lp.id, lp.quantity, lp.opened_at, lp.avg_entry_price,
                   lp.contract_symbol, lp.effective_account,
                   ls.current_position, ls.daily_pnl, ls.total_pnl,
                   ls.last_trade_date, ls.orphan_quarantined_at,
                   COALESCE(ls.orphan_recovery_suppressed, FALSE) AS recovery_suppressed,
                   COALESCE(sa.broker_account_name, sa.name) AS broker_account,
                   ls.winner_id AS strategy_winner_id, i.id AS instrument_id,
                   i.point_value
            FROM live_positions lp
            JOIN live_strategies ls ON ls.id = lp.live_strategy_id
            JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            JOIN winners w ON w.id = ls.winner_id
            JOIN instruments i ON i.id = w.instrument_id
            WHERE lp.id = :pid AND lp.live_strategy_id = :sid
              AND lp.closed_at IS NULL
            FOR UPDATE OF lp, ls
        """), {"pid": pos_id, "sid": sid}).fetchone()
        if locked is None:
            raise RuntimeError("position changed or was already closed")
        immutable_match = (
            int(locked.quantity) == qty
            and int(locked.current_position) == qty
            and locked.opened_at == candidate.opened_at
            and float(locked.avg_entry_price) == entry
            and str(locked.contract_symbol or "") == str(candidate.contract_symbol)
            and _normalize_account(locked.effective_account) == _normalize_account(candidate.effective_account)
            and _normalize_account(locked.broker_account) == _normalize_account(candidate.broker_account)
            and str(locked.strategy_winner_id) == str(candidate.strategy_winner_id)
            and str(locked.instrument_id) == str(candidate.instrument_id)
            and float(locked.point_value) == float(candidate.point_value)
            and float(locked.daily_pnl or 0.0) == float(candidate.daily_pnl or 0.0)
            and float(locked.total_pnl or 0.0) == float(candidate.total_pnl or 0.0)
            and locked.last_trade_date == candidate.last_trade_date
        )
        if not immutable_match:
            raise RuntimeError("position or strategy state changed since proof")
        if bool(locked.recovery_suppressed) and locked.orphan_quarantined_at is None:
            raise RuntimeError("suppressed close intent has no durable claim timestamp")

        p_result = db.execute(text("""
            UPDATE live_positions
            SET closed_at = NOW(), realized_pnl = :pnl,
                current_price = :price, unrealized_pnl = 0
            WHERE id = :pid AND live_strategy_id = :sid
              AND closed_at IS NULL AND quantity = :qty
              AND opened_at = :opened_at
              AND effective_account = :account
              AND contract_symbol = :contract
        """), {
            "pnl": realized, "price": exit_price, "pid": pos_id,
            "sid": sid, "qty": qty, "opened_at": candidate.opened_at,
            "account": candidate.effective_account,
            "contract": candidate.contract_symbol,
        })
        if getattr(p_result, "rowcount", 0) != 1:
            raise RuntimeError("position CAS did not update exactly one row")

        s_result = db.execute(text("""
            UPDATE live_strategies
            SET current_position = 0, daily_pnl = :daily_pnl,
                total_pnl = :total_pnl, last_trade_date = :close_day,
                orphan_quarantined_at = NULL,
                orphan_recovery_suppressed = FALSE,
                updated_at = NOW()
            WHERE id = :sid AND current_position = :qty
              AND winner_id = :winner_id
              AND daily_pnl IS NOT DISTINCT FROM :old_daily_pnl
              AND total_pnl IS NOT DISTINCT FROM :old_total_pnl
              AND last_trade_date IS NOT DISTINCT FROM :old_trade_date
              AND orphan_quarantined_at IS NOT DISTINCT FROM :old_quarantine
              AND COALESCE(orphan_recovery_suppressed, FALSE) = :old_suppressed
        """), {
            "daily_pnl": next_daily, "total_pnl": next_total,
            "close_day": close_day, "sid": sid, "qty": qty,
            "winner_id": candidate.strategy_winner_id,
            "old_daily_pnl": candidate.daily_pnl,
            "old_total_pnl": candidate.total_pnl,
            "old_trade_date": candidate.last_trade_date,
            "old_quarantine": candidate.orphan_quarantined_at,
            "old_suppressed": bool(candidate.recovery_suppressed),
        })
        if getattr(s_result, "rowcount", 0) != 1:
            raise RuntimeError("strategy CAS did not update exactly one row")

        db.execute(text("""
            INSERT INTO nt_rejection_events
                (strategy_id, sim_account, instrument, event_type, sim_pos,
                 reason, action_taken)
            VALUES (:sid, :account, :instrument, 'manual_flat_native_ledger_repair',
                    :qty, :reason, 'closed_ledger_from_native_fill; no broker order sent')
        """), {
            "sid": sid, "account": candidate.broker_account,
            "instrument": candidate.instrument_id, "qty": qty,
            "reason": audit_reason,
        })
        # The live_strategies audit trigger must also have captured the state CAS
        # in this transaction. If absent, raise so every write rolls back.
        audit = db.execute(text("""
            SELECT 1 FROM live_strategies_audit
            WHERE txid = txid_current() AND row_id = :sid
              AND operation = 'UPDATE'
              AND changed_columns @> ARRAY['current_position', 'daily_pnl', 'total_pnl']::text[]
            LIMIT 1
        """), {"sid": sid}).fetchone()
        if audit is None:
            raise RuntimeError("live_strategies audit trigger receipt missing")


async def _run_one(
    strategy_id: int, trader: CrossTradeTrader, *, apply: bool,
    actor: str, interval_s: float,
) -> tuple[bool, str]:
    candidate, reason = _load_candidate(strategy_id)
    if candidate is None:
        return False, reason
    if candidate.current_position != candidate.quantity:
        return False, "strategy position changed during candidate load"
    price = _native_exit_price(candidate)
    if not math.isfinite(price) or price <= 0:
        return False, "strict native closure proof did not produce one exact exit price"
    flat, broker_reason = await _two_strict_flat_snapshots(
        trader, candidate.broker_account, candidate.contract_symbol,
        interval_s=interval_s,
    )
    if not flat:
        return False, broker_reason
    if not apply:
        pnl = round((price - float(candidate.avg_entry_price))
                    * int(candidate.quantity) * float(candidate.point_value), 2)
        return True, (
            f"DRY RUN eligible position_id={candidate.position_id} "
            f"exit_price={price:.8f} realized_pnl={pnl:.2f}; {broker_reason}"
        )

    # Re-prove immediately before the transaction; do not rely on the dry-run
    # result or an earlier broker snapshot for an applied close.
    refreshed, refresh_reason = _load_candidate(strategy_id)
    if refreshed is None:
        return False, f"pre-commit reload refused: {refresh_reason}"
    if (
        int(refreshed.position_id) != int(candidate.position_id)
        or refreshed.opened_at != candidate.opened_at
        or int(refreshed.quantity) != int(candidate.quantity)
        or _normalize_account(refreshed.effective_account) != _normalize_account(candidate.effective_account)
    ):
        return False, "pre-commit ledger identity changed"
    price = _native_exit_price(refreshed)
    if not math.isfinite(price) or price <= 0:
        return False, "pre-commit native proof no longer passes"
    flat, broker_reason = await _two_strict_flat_snapshots(
        trader, refreshed.broker_account, refreshed.contract_symbol,
        interval_s=interval_s,
    )
    if not flat:
        return False, f"pre-commit {broker_reason}"
    _commit_one(refreshed, price, actor)
    return True, f"APPLIED position_id={refreshed.position_id} exit_price={price:.8f}; {broker_reason}"


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy-id", type=int, action="append", required=True,
                        help="explicit allowlisted live_strategies.id; may be repeated")
    parser.add_argument("--apply", action="store_true",
                        help="perform attended DB repair; default is read-only dry-run")
    parser.add_argument("--confirm", default="",
                        help=f"required with --apply: type exactly {CONFIRMATION!r}")
    parser.add_argument("--operator", default="",
                        help="operator identity recorded in the same-transaction audit event")
    parser.add_argument("--snapshot-interval-seconds", type=float, default=1.0,
                        help="pause between the two serial strict account-scoped snapshots")
    args = parser.parse_args(argv)
    if len(set(args.strategy_id)) != len(args.strategy_id):
        parser.error("duplicate --strategy-id entries are not allowed")
    if args.snapshot_interval_seconds < 1 or args.snapshot_interval_seconds > 10:
        parser.error("snapshot interval must be between 1 and 10 seconds")
    if args.apply and args.confirm != CONFIRMATION:
        parser.error("--apply requires the exact typed confirmation")
    if args.apply and not args.operator.strip():
        parser.error("--apply requires --operator")
    if not args.apply and args.confirm:
        parser.error("--confirm is only accepted with --apply")
    return args


async def _main(args: argparse.Namespace) -> int:
    # A single trader is used serially. No gather/task fanout: CrossTrade account
    # routes are rate-limited and concurrent verification can exceed its budget.
    trader = CrossTradeTrader(CrossTradeClient())
    failed = False
    try:
        for strategy_id in args.strategy_id:
            try:
                ok, message = await _run_one(
                    strategy_id, trader, apply=args.apply, actor=args.operator,
                    interval_s=args.snapshot_interval_seconds,
                )
            except Exception as exc:  # audit-safe; continue other explicitly scoped rows
                ok, message = False, f"refused ({type(exc).__name__})"
                log.critical("repair_row_failed: strategy_id=%d error_type=%s",
                             strategy_id, type(exc).__name__)
            print(json.dumps({"strategy_id": strategy_id, "ok": ok, "result": message}))
            failed = failed or not ok
    finally:
        await trader.client.close()
    return 2 if failed else 0


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    args = _parse_args(argv)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
