"""Attended, dry-run-first ledger repair for native-proven CrossTrade flat seats.

This tool never submits a broker order. It closes only explicitly allowlisted
ledger rows after exact native entry/exit proof and two consecutive strict,
count-validated global CrossTrade snapshots show no broker positions or orders.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional

from sqlalchemy import text

from src.crosstrade.client import CrossTradeClient
from src.database.connection import get_db
from src.live._flatten_recovery import instrument_matches, instrument_root
from src.live.executor import (
    _EXIT_FILL_CLUSTER_SECS,
    _SESSION_ET,
    _assemble_exit_fill_price,
    _cluster_exit_fills,
    StrategyExecutor,
    _daily_pnl_after_close,
    _fill_nt_epoch,
)

log = logging.getLogger("flat_native_ledger_repair")
CONFIRMATION = "REPAIR NATIVE-PROVEN FLAT LEDGER ROWS"
APPLICATION_NAME = "offline-flat-native-ledger-repair"
CLOSE_REASON = "manual_native_flat_repair"
BROKER_SNAPSHOT_MAX_AGE_S = 20.0
STOPPED_SETTLE_SECONDS = 60.0
STOPPED_SETTLE_POLL_SECONDS = 1.0
EXECUTOR_SERVICE = "ralph-live.service"
EXECUTOR_WATCHDOG_TIMER = "ralph-live-heartbeat.timer"


def _normalize_account(value: object) -> str:
    return str(value or "").strip().casefold()


def _load_candidate(strategy_id: int) -> tuple[Optional[SimpleNamespace], str]:
    """Load exactly one open ledger row and its owning strategy identity."""
    with get_db() as db:
        rows = db.execute(text("""
            SELECT ls.id AS strategy_id, ls.winner_id AS strategy_winner_id,
                   ls.sim_account_id, ls.current_position, ls.daily_pnl,
                   ls.total_pnl, ls.last_trade_date, ls.last_signal_time,
                   ls.orphan_quarantined_at,
                   COALESCE(ls.orphan_recovery_suppressed, FALSE) AS recovery_suppressed,
                   COALESCE(sa.broker_account_name, sa.name) AS broker_account,
                   i.id AS instrument_id, i.point_value,
                   lp.id AS position_id, lp.contract_symbol, lp.effective_account,
                   lp.quantity, lp.opened_at, lp.avg_entry_price, lp.close_reason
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
    if row.avg_entry_price is None or not math.isfinite(float(row.avg_entry_price)) or float(row.avg_entry_price) <= 0:
        return None, "durable entry price is unavailable or invalid"
    if not math.isfinite(float(row.daily_pnl or 0)) or not math.isfinite(float(row.total_pnl or 0)):
        return None, "strategy P&L state is non-finite"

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


def _strict_global_rows(payload: object, key: str) -> list[dict]:
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError(f"global {key} envelope lacks success=true")
    rows, count = payload.get(key), payload.get("count")
    if not isinstance(rows, list):
        raise RuntimeError(f"global {key} collection is not a list")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0 or count != len(rows):
        raise RuntimeError(f"global {key} count is missing or inconsistent")
    if any(not isinstance(row, dict) for row in rows):
        raise RuntimeError(f"global {key} contains a malformed row")
    return rows


async def _two_strict_flat_snapshots(client, *, interval_s: float = 1.0) -> tuple[bool, str]:
    """Require two count-validated all-account snapshots with zero rows."""
    for sample in (1, 2):
        try:
            # Serial raw reads preserve the documented global success/count envelope.
            # The global zero requirement is the restart gate and avoids fanout across
            # the many individual accounts. The HTTP client enforces its rate limit.
            positions = _strict_global_rows(await client.get("/positions"), "positions")
            orders = _strict_global_rows(await client.get("/orders"), "orders")
        except Exception as exc:  # secrets/URLs are intentionally not logged
            return False, f"strict global snapshot {sample} failed ({type(exc).__name__})"
        if positions:
            return False, f"strict global snapshot {sample} has {len(positions)} broker positions"
        if orders:
            return False, f"strict global snapshot {sample} has {len(orders)} working orders"
        if sample == 1 and interval_s > 0:
            await asyncio.sleep(interval_s)
    return True, "two count-validated global snapshots show zero positions and working orders"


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


def _native_exit_receipt(candidate: SimpleNamespace, production_price: float) -> SimpleNamespace:
    """Bind the helper's exact price to current native execution IDs and ET exit time."""
    from sqlalchemy import text

    opened_at = candidate.opened_at
    if opened_at.tzinfo is None:
        opened_at = opened_at.replace(tzinfo=timezone.utc)
    else:
        opened_at = opened_at.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    root = instrument_root(candidate.contract_symbol)
    if not root:
        raise RuntimeError("position contract has no canonical instrument root")
    with get_db() as db:
        latest = db.execute(text("""
            SELECT id, quantity, opened_at, contract_symbol, effective_account
            FROM live_positions
            WHERE live_strategy_id = :sid AND closed_at IS NULL
            ORDER BY opened_at DESC LIMIT 1
        """), {"sid": candidate.strategy_id}).fetchone()
    if (
        latest is None or int(latest.id) != int(candidate.position_id)
        or int(latest.quantity) != int(candidate.quantity)
        or latest.opened_at != candidate.opened_at
        or str(latest.contract_symbol or "") != str(candidate.contract_symbol)
        or _normalize_account(latest.effective_account) != _normalize_account(candidate.effective_account)
    ):
        raise RuntimeError("native proof is no longer anchored to the same durable position row")
    exit_side = "Short" if int(candidate.quantity) > 0 else "Long"
    with get_db() as db:
        rows = db.execute(text("""
            SELECT id, order_id, account, instrument, side, quantity, price, nt_time,
                   matched_position_id
            FROM nt_executions
            WHERE LOWER(BTRIM(account)) = LOWER(:account)
              AND instrument LIKE :instrument_prefix
              AND side = :side AND nt_time >= :opened_at AND nt_time <= :end_at
            ORDER BY nt_time
        """), {
            "account": candidate.broker_account,
            "instrument_prefix": root + "%", "side": exit_side,
            "opened_at": opened_at, "end_at": now + timedelta(seconds=30),
        }).fetchall()
    rows = [row for row in rows if instrument_matches(row.instrument or "", root)]
    if not rows or any(
        not str(getattr(row, "order_id", "") or "").strip()
        or int(getattr(row, "matched_position_id", -1) or -1) != int(candidate.position_id)
        or getattr(row, "quantity", None) is None or int(row.quantity) <= 0
        or getattr(row, "price", None) is None or _fill_nt_epoch(row) is None
        for row in rows
    ):
        raise RuntimeError("native exit fills lack exact position linkage or required fields")
    order_ids = {str(row.order_id).strip() for row in rows}
    if len(order_ids) != 1 or sum(int(row.quantity) for row in rows) != abs(int(candidate.quantity)):
        raise RuntimeError("native exit set is not one order composing exact open quantity")
    cluster = _cluster_exit_fills(rows, _EXIT_FILL_CLUSTER_SECS)
    if len(cluster) != len(rows):
        raise RuntimeError("native exit executions form multiple/ambiguous clusters")
    price = _assemble_exit_fill_price(cluster, abs(int(candidate.quantity)))
    if not math.isclose(float(price), float(production_price), rel_tol=1e-10, abs_tol=1e-8):
        raise RuntimeError("native receipt price disagrees with production closure proof")

    order_id = next(iter(order_ids))
    exit_at = datetime.fromtimestamp(max(_fill_nt_epoch(row) for row in cluster), timezone.utc)
    event_start = opened_at - timedelta(seconds=60)
    event_end = now + timedelta(seconds=90)
    action = "Sell" if int(candidate.quantity) > 0 else "BuyToCover"
    with get_db() as db:
        events = db.execute(text("""
            SELECT id, order_id, account, instrument, order_action, order_state,
                   quantity, nt_time
            FROM nt_order_events
            WHERE LOWER(BTRIM(account)) = LOWER(:account)
              AND order_id = :order_id AND LOWER(order_state) = 'filled'
              AND nt_time >= :start_at AND nt_time <= :end_at
        """), {
            "account": candidate.broker_account, "order_id": order_id,
            "start_at": event_start, "end_at": event_end,
        }).fetchall()
    normalized_action = action.replace("_", "").replace(" ", "").casefold()
    matching = [
        event for event in events
        if str(event.order_id or "").strip() == order_id
        and str(event.order_action or "").replace("_", "").replace(" ", "").strip().casefold()
            == normalized_action
        and int(event.quantity or 0) == abs(int(candidate.quantity))
        and instrument_matches(event.instrument or "", root)
        and _fill_nt_epoch(event) is not None
        and event_start.timestamp() <= _fill_nt_epoch(event) <= event_end.timestamp()
    ]
    if len(matching) != 1:
        raise RuntimeError("native exit lacks one exact Filled lifecycle event")
    exit_day = exit_at.astimezone(_SESSION_ET).date()
    if candidate.last_trade_date is not None and candidate.last_trade_date > exit_day:
        raise RuntimeError("strategy last_trade_date is later than native exit ET date")
    return SimpleNamespace(
        price=float(price), fill_ids=[int(row.id) for row in cluster],
        order_id=order_id, exit_at=exit_at, exit_day=exit_day,
        event_id=int(matching[0].id),
    )


def _live_executor_process_present(proc_root: str = "/proc") -> bool:
    """Fail closed unless no process is running the live executor module."""
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return True
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            with open(os.path.join(entry.path, "cmdline"), "rb") as handle:
                argv = handle.read().split(b"\0")
        except FileNotFoundError:
            continue  # process exited while /proc was being enumerated
        except OSError:
            return True  # unable to prove that an executor process is absent
        if any(argv[index:index + 2] == [b"-m", b"src.live"]
               for index in range(max(0, len(argv) - 1))):
            return True
    return False


def _service_is_inactive() -> bool:
    """Require service, MainPID, executor process, and watchdog all stopped."""
    try:
        service = subprocess.run(
            ["systemctl", "is-active", EXECUTOR_SERVICE], check=False,
            capture_output=True, text=True, timeout=5,
        )
        main_pid = subprocess.run(
            ["systemctl", "show", "--property=MainPID", "--value", EXECUTOR_SERVICE],
            check=False, capture_output=True, text=True, timeout=5,
        )
        watchdog = subprocess.run(
            ["systemctl", "is-active", EXECUTOR_WATCHDOG_TIMER], check=False,
            capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return False
    return (
        service.stdout.strip() in {"inactive", "failed", "dead"}
        and main_pid.returncode == 0 and main_pid.stdout.strip() == "0"
        and watchdog.stdout.strip() in {"inactive", "failed", "dead"}
        and not _live_executor_process_present()
    )


def _inactive_enter_monotonic_us(unit: str) -> Optional[int]:
    """Read systemd's monotonic timestamp for the unit's latest inactive transition."""
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=InactiveEnterTimestampMonotonic", "--value", unit],
            check=False, capture_output=True, text=True, timeout=5,
        )
        value = int(result.stdout.strip())
    except Exception:
        return None
    if result.returncode != 0 or value <= 0:
        return None
    return value


def _wait_for_stopped_settle() -> bool:
    """Require a full monotonic drain interval with every stop check still true."""
    if not _service_is_inactive():
        return False
    stopped_since = {
        EXECUTOR_SERVICE: _inactive_enter_monotonic_us(EXECUTOR_SERVICE),
        EXECUTOR_WATCHDOG_TIMER: _inactive_enter_monotonic_us(EXECUTOR_WATCHDOG_TIMER),
    }
    if any(value is None for value in stopped_since.values()):
        return False
    started = time.monotonic()
    while True:
        remaining = STOPPED_SETTLE_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            break
        time.sleep(min(STOPPED_SETTLE_POLL_SECONDS, remaining))
        if not _service_is_inactive():
            return False
    if time.monotonic() - started < STOPPED_SETTLE_SECONDS or not _service_is_inactive():
        return False
    return all(
        _inactive_enter_monotonic_us(unit) == timestamp
        for unit, timestamp in stopped_since.items()
    )


def _commit_one(candidate: SimpleNamespace, receipt: SimpleNamespace, actor: str) -> None:
    """Atomically close the exact proven row, update strategy P&L, and audit it."""
    if not actor.strip():
        raise RuntimeError("operator identity is required for an applied repair")
    sid = int(candidate.strategy_id)
    pos_id = int(candidate.position_id)
    qty = int(candidate.quantity)
    entry = float(candidate.avg_entry_price)
    exit_price = float(receipt.price)
    realized = round((exit_price - entry) * qty * float(candidate.point_value), 2)
    close_day = receipt.exit_day
    if candidate.last_trade_date is not None and candidate.last_trade_date > close_day:
        raise RuntimeError("strategy trade date is later than native exit; refusing P&L rewrite")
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
        "native_exit_order_id": receipt.order_id,
        "native_exit_execution_ids": receipt.fill_ids,
        "native_exit_event_id": receipt.event_id,
        "native_exit_at_utc": receipt.exit_at.isoformat(),
        "native_exit_et_date": close_day.isoformat(),
        "proof": "production_native_closure_proof_plus_exact_position_matched_fills",
        "operator": actor,
    }, sort_keys=True)

    with get_db() as db:
        db.execute(text("SELECT set_config('application_name', :name, true)"),
                   {"name": APPLICATION_NAME})
        locked = db.execute(text("""
            SELECT lp.id, lp.quantity, lp.opened_at, lp.avg_entry_price,
                   lp.contract_symbol, lp.effective_account, lp.close_reason,
                   ls.current_position, ls.daily_pnl, ls.total_pnl,
                   ls.last_trade_date, ls.orphan_quarantined_at,
                   COALESCE(ls.orphan_recovery_suppressed, FALSE) AS recovery_suppressed,
                   COALESCE(sa.broker_account_name, sa.name) AS broker_account,
                   ls.sim_account_id,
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
            and int(locked.sim_account_id) == int(candidate.sim_account_id)
            and str(locked.instrument_id) == str(candidate.instrument_id)
            and float(locked.point_value) == float(candidate.point_value)
            and locked.close_reason == candidate.close_reason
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
            SET closed_at = :closed_at, realized_pnl = :pnl,
                current_price = :price, unrealized_pnl = 0,
                close_reason = COALESCE(close_reason, :close_reason)
            WHERE id = :pid AND live_strategy_id = :sid
              AND closed_at IS NULL AND quantity = :qty
              AND opened_at = :opened_at
              AND effective_account = :account
              AND contract_symbol = :contract
              AND close_reason IS NOT DISTINCT FROM :old_close_reason
        """), {
            "closed_at": receipt.exit_at.replace(tzinfo=None),
            "pnl": realized, "price": exit_price, "close_reason": CLOSE_REASON,
            "old_close_reason": candidate.close_reason,
            "pid": pos_id,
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
              AND sim_account_id = :sim_account_id
              AND daily_pnl IS NOT DISTINCT FROM :old_daily_pnl
              AND total_pnl IS NOT DISTINCT FROM :old_total_pnl
              AND last_trade_date IS NOT DISTINCT FROM :old_trade_date
              AND orphan_quarantined_at IS NOT DISTINCT FROM :old_quarantine
              AND COALESCE(orphan_recovery_suppressed, FALSE) = :old_suppressed
        """), {
            "daily_pnl": next_daily, "total_pnl": next_total,
            "close_day": close_day, "sid": sid, "qty": qty,
            "winner_id": candidate.strategy_winner_id,
            "sim_account_id": candidate.sim_account_id,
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
              AND application_name = :application_name
              AND changed_columns @> ARRAY['current_position']::text[]
              AND before_state->>'current_position' = :before_position
              AND after_state->>'current_position' = '0'
              AND (before_state->>'daily_pnl')::numeric = :before_daily
              AND (after_state->>'daily_pnl')::numeric = :after_daily
              AND (before_state->>'total_pnl')::numeric = :before_total
              AND (after_state->>'total_pnl')::numeric = :after_total
              AND before_state->>'last_trade_date' IS NOT DISTINCT FROM :before_trade_date
              AND after_state->>'last_trade_date' = :after_trade_date
              AND COALESCE((before_state->>'orphan_recovery_suppressed')::boolean, FALSE)
                    = :before_suppressed
              AND ((before_state->>'orphan_quarantined_at') IS NULL) = :before_quarantine_null
              AND after_state->>'orphan_recovery_suppressed' = 'false'
              AND after_state->>'orphan_quarantined_at' IS NULL
            LIMIT 1
        """), {
            "sid": sid, "application_name": APPLICATION_NAME,
            "before_position": str(qty), "before_daily": float(candidate.daily_pnl or 0),
            "after_daily": next_daily, "before_total": float(candidate.total_pnl or 0),
            "after_total": next_total,
            "before_trade_date": (
                candidate.last_trade_date.isoformat()
                if candidate.last_trade_date is not None else None
            ),
            "after_trade_date": close_day.isoformat(),
            "before_suppressed": bool(candidate.recovery_suppressed),
            "before_quarantine_null": candidate.orphan_quarantined_at is None,
        }).fetchone()
        if audit is None:
            raise RuntimeError("live_strategies audit trigger receipt missing")


async def _run_one(
    strategy_id: int, client, *, apply: bool, actor: str,
    snapshot_at: float,
) -> tuple[bool, str]:
    candidate, reason = _load_candidate(strategy_id)
    if candidate is None:
        return False, reason
    if candidate.current_position != candidate.quantity:
        return False, "strategy position changed during candidate load"
    price = _native_exit_price(candidate)
    if not math.isfinite(price) or price <= 0:
        return False, "strict native closure proof did not produce one exact exit price"
    try:
        receipt = _native_exit_receipt(candidate, price)
    except Exception as exc:
        return False, f"native fill receipt refused ({type(exc).__name__})"
    if time.monotonic() - snapshot_at > BROKER_SNAPSHOT_MAX_AGE_S:
        return False, "global broker-flat proof expired before candidate review"
    if not apply:
        pnl = round((receipt.price - float(candidate.avg_entry_price))
                    * int(candidate.quantity) * float(candidate.point_value), 2)
        return True, (
            f"DRY RUN eligible position_id={candidate.position_id} "
            f"exit_price={receipt.price:.8f} exit_at={receipt.exit_at.isoformat()} "
            f"exit_et_date={receipt.exit_day.isoformat()} realized_pnl={pnl:.2f}; "
            "two count-validated global snapshots show zero positions and orders"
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
    try:
        receipt = _native_exit_receipt(refreshed, price)
    except Exception as exc:
        return False, f"pre-commit native fill receipt refused ({type(exc).__name__})"
    if time.monotonic() - snapshot_at > BROKER_SNAPSHOT_MAX_AGE_S:
        return False, "global broker-flat proof expired before commit"
    if not _service_is_inactive():
        return False, "executor service/process/watchdog is not confirmed stopped immediately before commit"
    if time.monotonic() - snapshot_at > BROKER_SNAPSHOT_MAX_AGE_S:
        return False, "global broker-flat proof expired after service check"
    _commit_one(refreshed, receipt, actor)
    return True, (
        f"APPLIED position_id={refreshed.position_id} exit_price={receipt.price:.8f} "
        f"exit_at={receipt.exit_at.isoformat()} ET_date={receipt.exit_day.isoformat()}; "
        "recent two-snapshot global broker-flat proof"
    )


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
                        help="pause between the two serial strict global snapshots")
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
    # One client is used serially. No task fanout: CrossTrade is rate-limited.
    client = CrossTradeClient()
    failed = False
    try:
        if args.apply and not _wait_for_stopped_settle():
            log.critical("repair_apply_refused_executor_watchdog_not_stopped_or_drain_incomplete")
            return 2
        flat, reason = await _two_strict_flat_snapshots(
            client, interval_s=args.snapshot_interval_seconds,
        )
        if not flat:
            log.critical("repair_refused_broker_not_globally_flat: %s", reason)
            return 2
        snapshot_at = time.monotonic()
        for strategy_id in args.strategy_id:
            try:
                if time.monotonic() - snapshot_at > BROKER_SNAPSHOT_MAX_AGE_S:
                    if args.apply and not _wait_for_stopped_settle():
                        log.critical("repair_apply_refused_executor_watchdog_not_stopped_or_drain_incomplete")
                        return 2
                    flat, reason = await _two_strict_flat_snapshots(
                        client, interval_s=args.snapshot_interval_seconds,
                    )
                    if not flat:
                        log.critical("repair_refused_broker_not_globally_flat: %s", reason)
                        return 2
                    snapshot_at = time.monotonic()
                ok, message = await _run_one(
                    strategy_id, client, apply=args.apply, actor=args.operator,
                    snapshot_at=snapshot_at,
                )
            except Exception as exc:  # audit-safe; continue other explicitly scoped rows
                ok, message = False, f"refused ({type(exc).__name__})"
                log.critical("repair_row_failed: strategy_id=%d error_type=%s",
                             strategy_id, type(exc).__name__)
            print(json.dumps({"strategy_id": strategy_id, "ok": ok, "result": message}))
            failed = failed or not ok
    finally:
        await client.close()
    return 2 if failed else 0


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    args = _parse_args(argv)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
