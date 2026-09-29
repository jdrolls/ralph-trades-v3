#!/usr/bin/env python3
"""One-position, operator-run reconciliation for incident #2026.

This is deliberately hard-scoped to position 21354 and native executions 47982/47983.
It is dry-run by default. Applying requires the live executor to be stopped, strict
CrossTrade reads to show SimRalph-4 flat with no working orders, and every stored row
to still match the reviewed pre-correction values. The transaction links the two
native fills without changing their classifications or raw payloads, corrects the
single ledger row, adds the incident delta to the locked current cumulative P&L, and
adjusts daily P&L only while the native close's ET-day bucket is still current and
matches the ledger. It verifies the established live_strategies audit trigger and
does not change current_position or last_trade_date.

Run on ralph-live from engine/ with its configured environment:
    .venv/bin/python ../scripts/reconcile_issue_2026_position_21354.py
    .venv/bin/python ../scripts/reconcile_issue_2026_position_21354.py --apply

Before --apply, stop ralph-live.service. This program verifies the stopped state;
it never stops or restarts the executor itself.
"""
from __future__ import annotations

import argparse
import asyncio
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import text


POSITION_ID = 21354
STRATEGY_ID = 841
SIM_ACCOUNT_ID = 5
ACCOUNT = "SimRalph-4"
CONTRACT = "NQ DEC26"
SYMBOL = "NQ"
ENTRY_FILL_ID = 47982
EXIT_FILL_ID = 47983
EXIT_EVENT_ID = 73017
EXIT_ORDER_ID = "b311ab3fba1a4a2eae2644aeefe7c6fb"
ENTRY_ORDER_ID = "b01179524c4d4f81a84f56ce1f475d39"
OLD_OPENED_AT = datetime(2026, 9, 25, 20, 30, 25, 794546)
OLD_CLOSED_AT = datetime(2026, 9, 27, 9, 1, 45, 935574)
OLD_POSITION_PNL = Decimal("465.00")
OLD_ENTRY_PRICE = Decimal("30901.5")
OLD_EXIT_PRICE = Decimal("30924.75")
MONDAY_ET_UTC_START = datetime(2026, 9, 28, 4, 0, 0)
TUESDAY_ET_UTC_START = datetime(2026, 9, 29, 4, 0, 0)
ENTRY_FILL_TIME = datetime(2026, 9, 25, 20, 30, 25, 582030, tzinfo=timezone.utc)
EXIT_FILL_TIME = datetime(2026, 9, 28, 12, 20, 57, 292290, tzinfo=timezone.utc)
EXIT_EVENT_TIME = datetime(2026, 9, 28, 12, 20, 57, 224650, tzinfo=timezone.utc)
ENTRY_PRICE = Decimal("30901.5")
EXIT_PRICE = Decimal("30733.75")
POINT_VALUE = Decimal("20")
NEW_POSITION_PNL = (EXIT_PRICE - ENTRY_PRICE) * POINT_VALUE
PNL_DELTA = NEW_POSITION_PNL - OLD_POSITION_PNL
AUDIT_APPLICATION_NAME = "issue-2026-p21354-f47982-f47983-e73017"


class ReconciliationBlocked(RuntimeError):
    """Raised when any live or database precondition cannot be proved."""


@dataclass(frozen=True)
class Plan:
    entry_fill_id: int
    exit_fill_id: int
    entry_price: Decimal
    exit_price: Decimal
    realized_pnl: Decimal
    pnl_delta: Decimal
    daily_delta: Decimal
    closed_at_utc_naive: datetime
    old_total_pnl: Decimal
    new_total_pnl: Decimal
    old_daily_pnl: Decimal
    new_daily_pnl: Decimal
    old_last_trade_date: date | None


def _d(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception as exc:  # noqa: BLE001
        raise ReconciliationBlocked(f"invalid numeric evidence: {value!r}") from exc


def _as_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ReconciliationBlocked("native exit timestamp is missing timezone")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def validate_broker_flat(positions: Sequence[Mapping[str, Any]],
                         orders: Sequence[Mapping[str, Any]]) -> None:
    """Require strict all-account snapshots with no SimRalph-4 exposure/orders."""
    for item in positions:
        if not isinstance(item, Mapping) or not item.get("account"):
            raise ReconciliationBlocked("broker positions contain a row without account identity")
        if _normalize_account(item["account"]) == _normalize_account(ACCOUNT):
            qty = item.get("quantity")
            try:
                nonzero = Decimal(str(qty)) != 0
            except Exception as exc:  # noqa: BLE001
                raise ReconciliationBlocked("broker position quantity is malformed") from exc
            if nonzero:
                raise ReconciliationBlocked(
                    f"broker still reports {ACCOUNT} position: "
                    f"{item.get('instrument')} qty={qty}"
                )
    for item in orders:
        if not isinstance(item, Mapping) or not item.get("account"):
            raise ReconciliationBlocked("broker orders contain a row without account identity")
        if _normalize_account(item["account"]) == _normalize_account(ACCOUNT):
            raise ReconciliationBlocked(
                f"broker still reports a working {ACCOUNT} order: "
                f"{item.get('instrument')} id={item.get('id') or item.get('orderId')}"
            )


def validate_account_scoped_flat(
    positions: Sequence[Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]],
    account: str,
) -> None:
    """Require exact-account NT8 reads to return only the requested flat account."""
    expected = _normalize_account(account)
    for item in positions:
        if not isinstance(item, Mapping) or not item.get("account"):
            raise ReconciliationBlocked(
                "account-scoped broker positions contain a row without account identity"
            )
        if _normalize_account(item["account"]) != expected:
            raise ReconciliationBlocked(
                "account-scoped broker positions returned a different account"
            )
        try:
            nonzero = Decimal(str(item.get("quantity"))) != 0
        except Exception as exc:  # noqa: BLE001
            raise ReconciliationBlocked(
                "account-scoped broker position quantity is malformed"
            ) from exc
        if nonzero:
            raise ReconciliationBlocked(
                f"broker still reports {account} position: {item.get('instrument')}"
            )
    for item in orders:
        if not isinstance(item, Mapping) or not item.get("account"):
            raise ReconciliationBlocked(
                "account-scoped broker orders contain a row without account identity"
            )
        if _normalize_account(item["account"]) != expected:
            raise ReconciliationBlocked(
                "account-scoped broker orders returned a different account"
            )
        raise ReconciliationBlocked(
            f"broker still reports a working {account} order: "
            f"{item.get('instrument')} id={item.get('id') or item.get('orderId')}"
        )


def _normalize_account(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReconciliationBlocked("broker account identity is blank or malformed")
    return value.strip().casefold()


def assert_executor_stopped(
    run: Any = subprocess.run,
) -> None:
    """Fail closed unless systemd is inactive and no live executor process remains."""
    try:
        state = run(
            ["systemctl", "show", "--property=ActiveState", "--value", "ralph-live.service"],
            check=False, capture_output=True, text=True, timeout=10,
        )
        if state.returncode != 0 or state.stdout.strip() != "inactive":
            raise ReconciliationBlocked(
                "ralph-live.service must be confirmed inactive before reconciliation"
            )
        main_pid = run(
            ["systemctl", "show", "--property=MainPID", "--value", "ralph-live.service"],
            check=True, capture_output=True, text=True, timeout=10,
        )
        if main_pid.stdout.strip() != "0":
            raise ReconciliationBlocked("ralph-live.service still reports a MainPID")
        procs = run(
            ["ps", "-eo", "pid=,args="], check=True,
            capture_output=True, text=True, timeout=10,
        )
    except ReconciliationBlocked:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ReconciliationBlocked(f"could not verify executor stopped: {exc}") from exc
    for line in procs.stdout.splitlines():
        if not line.strip():
            continue
        if "src.live" not in line and "src/live/__main__.py" not in line:
            continue
        try:
            _pid, command = line.strip().split(None, 1)
            argv = shlex.split(command)
        except (ValueError, TypeError) as exc:
            raise ReconciliationBlocked("could not parse process list; executor absence is unproven") from exc
        is_module_exec = any(
            argv[index] == "-m" and index + 1 < len(argv)
            and (argv[index + 1] == "src.live" or argv[index + 1].startswith("src.live."))
            for index in range(len(argv))
        )
        is_script_exec = any(
            arg.replace("\\", "/").endswith("src/live/__main__.py") for arg in argv
        )
        if is_module_exec or is_script_exec:
            raise ReconciliationBlocked("a live executor process is still present")


def build_plan(snapshot: Mapping[str, Any]) -> Plan:
    """Validate the reviewed one-row/fill/event evidence and calculate its correction."""
    pos = snapshot["position"]
    strat = snapshot["strategy"]
    entry = snapshot["entry_fill"]
    exit_fill = snapshot["exit_fill"]
    event = snapshot["exit_event"]

    expected_pos = {
        "id": POSITION_ID,
        "live_strategy_id": STRATEGY_ID,
        "contract_symbol": SYMBOL,
        "quantity": 1,
        "effective_account": ACCOUNT,
        "opened_at": OLD_OPENED_AT,
        "closed_at": OLD_CLOSED_AT,
        "avg_entry_price": OLD_ENTRY_PRICE,
        "current_price": OLD_EXIT_PRICE,
        "realized_pnl": OLD_POSITION_PNL,
        "close_reason": "bracket",
    }
    for key, expected in expected_pos.items():
        actual = pos.get(key)
        if key in {"avg_entry_price", "current_price", "realized_pnl"}:
            valid = _d(actual) == _d(expected)
        else:
            valid = actual == expected
        if not valid:
            raise ReconciliationBlocked(
                f"position {POSITION_ID} precondition mismatch for {key}: {actual!r}"
            )
    if int(pos.get("competing_fill_count", -1)) != 2:
        raise ReconciliationBlocked("position does not have exactly the two reviewed NQ fills")
    if int(pos.get("open_positions_for_strategy", -1)) != 0:
        raise ReconciliationBlocked("strategy 841 has an open ledger position")

    if (strat.get("id") != STRATEGY_ID or strat.get("sim_account_id") != SIM_ACCOUNT_ID
            or strat.get("role") != "bench" or strat.get("account_role") != "bench"
            or strat.get("account_name") != ACCOUNT
            or strat.get("broker_account_name") != ACCOUNT
            or int(strat.get("current_position", -1)) != 0
            or int(strat.get("funded_mapping_count", -1)) != 0):
        raise ReconciliationBlocked(
            "strategy/account identity, flat state, or no-funded-mapping gate failed"
        )

    expected_entry = {
        "id": ENTRY_FILL_ID, "account": ACCOUNT, "instrument": CONTRACT,
        "side": "Long", "quantity": 1, "price": ENTRY_PRICE,
        "order_id": ENTRY_ORDER_ID, "classification": "matched_order",
        "matched_position_id": None, "matched_order_id": 24127,
    }
    expected_exit = {
        "id": EXIT_FILL_ID, "account": ACCOUNT, "instrument": CONTRACT,
        "side": "Short", "quantity": 1, "price": EXIT_PRICE,
        "order_id": EXIT_ORDER_ID, "classification": "pre_session_test",
        "matched_position_id": None, "matched_order_id": None,
    }
    for label, row, expected in (("entry", entry, expected_entry), ("exit", exit_fill, expected_exit)):
        for key, value in expected.items():
            actual = row.get(key)
            if key == "price":
                valid = _d(actual) == _d(value)
            else:
                valid = actual == value
            if not valid:
                raise ReconciliationBlocked(f"{label} fill {row.get('id')} mismatch for {key}: {actual!r}")
    if entry.get("native_execution_id") is not None or exit_fill.get("native_execution_id") is not None:
        # These two reviewed rows use stable execution_id values; an unexpected native id
        # means the evidence population changed and needs a fresh review.
        raise ReconciliationBlocked("native execution identity changed since incident review")
    if entry.get("execution_id") != "nt:10:SimRalph-4:57b4b0ca30854ee195bfa5a6973b7e41":
        raise ReconciliationBlocked("entry execution_id changed")
    if exit_fill.get("execution_id") != "nt:10:SimRalph-4:cc3f867aa6a94607829e716cbd12836e":
        raise ReconciliationBlocked("exit execution_id changed")
    for name, row, expected_time in (("entry", entry, ENTRY_FILL_TIME),
                                     ("exit", exit_fill, EXIT_FILL_TIME)):
        actual_time = row.get("nt_time")
        if not isinstance(actual_time, datetime) or actual_time != expected_time:
            raise ReconciliationBlocked(f"native {name} fill timestamp changed")

    if (event.get("id") != EXIT_EVENT_ID or event.get("order_id") != EXIT_ORDER_ID
            or event.get("account") != ACCOUNT or event.get("instrument") != CONTRACT
            or event.get("order_name") != "Close" or event.get("order_type") != "Market"
            or event.get("order_action") != "Sell" or event.get("order_state") != "Filled"
            or event.get("quantity") != 1 or event.get("nt_time") != EXIT_EVENT_TIME):
        raise ReconciliationBlocked("native NT order event 73017 is not the reviewed filled close")

    point_value = _d(snapshot.get("point_value"))
    if point_value != POINT_VALUE:
        raise ReconciliationBlocked(f"NQ point value changed: {point_value}")
    calc_pnl = (_d(exit_fill["price"]) - _d(entry["price"])) * point_value
    if calc_pnl != NEW_POSITION_PNL:
        raise ReconciliationBlocked(f"calculated P&L differs from reviewed value: {calc_pnl}")
    exit_utc = _as_utc_naive(exit_fill["nt_time"])
    exit_et_date = exit_fill["nt_time"].astimezone(ZoneInfo("America/New_York")).date()
    current_et_date = strat.get("current_et_date")
    if not isinstance(current_et_date, date):
        raise ReconciliationBlocked("current ET date is missing from strategy snapshot")
    daily_delta = Decimal("0")
    if current_et_date < exit_et_date:
        raise ReconciliationBlocked("current ET date precedes the reviewed native close")
    if current_et_date == exit_et_date:
        # On the close date, daily_pnl is the risk bucket for that date. Prove it
        # still matches the close-time ledger aggregate before adding this newly
        # corrected row. Later dates intentionally preserve today's P&L unchanged.
        if (strat.get("last_trade_date") != exit_et_date
                or int(strat.get("monday_position_count", -1)) < 4
                or _d(strat.get("daily_pnl")) != _d(strat.get("monday_pnl"))):
            raise ReconciliationBlocked(
                "same-day daily P&L does not match the ET close-day ledger aggregate"
            )
        daily_delta = calc_pnl
    return Plan(
        entry_fill_id=ENTRY_FILL_ID,
        exit_fill_id=EXIT_FILL_ID,
        entry_price=_d(entry["price"]),
        exit_price=_d(exit_fill["price"]),
        realized_pnl=calc_pnl,
        pnl_delta=calc_pnl - _d(pos["realized_pnl"]),
        # Historical corrections adjust daily risk only while that ET-day bucket
        # is still current; subsequent days retain their own realized P&L.
        daily_delta=daily_delta,
        closed_at_utc_naive=exit_utc,
        old_total_pnl=_d(strat["total_pnl"]),
        new_total_pnl=_d(strat["total_pnl"]) + (calc_pnl - _d(pos["realized_pnl"])),
        old_daily_pnl=_d(strat["daily_pnl"]),
        new_daily_pnl=_d(strat["daily_pnl"]) + daily_delta,
        old_last_trade_date=strat.get("last_trade_date"),
    )


def _row(session: Any, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
    result = session.execute(text(sql), params)
    row = result.mappings().first()
    return dict(row) if row is not None else None


def load_snapshot(session: Any) -> dict[str, Any]:
    """Read the incident-specific DB evidence. Called within SERIALIZABLE txn."""
    position = _row(session, """
        SELECT lp.id, lp.live_strategy_id, lp.contract_symbol, lp.quantity,
               lp.effective_account, lp.opened_at, lp.closed_at, lp.avg_entry_price,
               lp.current_price, lp.realized_pnl, lp.close_reason,
               (SELECT count(*) FROM live_positions open_lp
                 WHERE open_lp.live_strategy_id = lp.live_strategy_id
                   AND open_lp.closed_at IS NULL) AS open_positions_for_strategy,
               (SELECT count(*) FROM nt_executions ne
                 WHERE ne.account = :account AND ne.instrument = :contract
                   AND ne.nt_time BETWEEN :entry_fill_time
                                      AND (SELECT x.nt_time FROM nt_executions x WHERE x.id=:exit_fill_id))
                   AS competing_fill_count
          FROM live_positions lp WHERE lp.id = :pid FOR UPDATE
    """, {"pid": POSITION_ID, "account": ACCOUNT, "contract": CONTRACT,
          "entry_fill_time": ENTRY_FILL_TIME, "exit_fill_id": EXIT_FILL_ID})
    if position is None:
        raise ReconciliationBlocked("position 21354 missing")
    strategy = _row(session, """
        SELECT ls.id, ls.sim_account_id, ls.role, ls.current_position,
               ls.total_pnl, ls.daily_pnl, ls.last_trade_date,
               sa.name AS account_name, sa.broker_account_name,
               sa.role AS account_role,
               (SELECT count(*) FROM live_positions day_lp
                 WHERE day_lp.live_strategy_id=ls.id
                   AND day_lp.closed_at >= :monday_start
                   AND day_lp.closed_at < :tuesday_start) AS monday_position_count,
               (SELECT COALESCE(sum(day_lp.realized_pnl), 0) FROM live_positions day_lp
                 WHERE day_lp.live_strategy_id=ls.id
                   AND day_lp.closed_at >= :monday_start
                   AND day_lp.closed_at < :tuesday_start) AS monday_pnl,
               (SELECT count(*) FROM prop_farm_accounts pfa
                 WHERE pfa.sim_account_id = sa.id
                    OR lower(trim(pfa.account_name)) IN
                       (lower(trim(sa.name)), lower(trim(sa.broker_account_name))))
                 AS funded_mapping_count
          FROM live_strategies ls JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         WHERE ls.id = :sid FOR UPDATE OF ls, sa
    """, {"sid": STRATEGY_ID, "monday_start": MONDAY_ET_UTC_START,
          "tuesday_start": TUESDAY_ET_UTC_START})
    if strategy is None:
        raise ReconciliationBlocked("strategy/account 841/5 missing")
    strategy["current_et_date"] = datetime.now(ZoneInfo("America/New_York")).date()
    entry = _row(session, """
        SELECT id, execution_id, native_execution_id, order_id, account, instrument,
               side, price, quantity, nt_time, classification, matched_position_id,
               matched_order_id
          FROM nt_executions WHERE id=:id FOR UPDATE
    """, {"id": ENTRY_FILL_ID})
    exit_fill = _row(session, """
        SELECT id, execution_id, native_execution_id, order_id, account, instrument,
               side, price, quantity, nt_time, classification, matched_position_id,
               matched_order_id
          FROM nt_executions WHERE id=:id FOR UPDATE
    """, {"id": EXIT_FILL_ID})
    event = _row(session, """
        SELECT id, order_id, account, instrument, order_name, order_type,
               order_action, order_state, quantity, nt_time
          FROM nt_order_events WHERE id=:id
    """, {"id": EXIT_EVENT_ID})
    pv = _row(session, "SELECT point_value FROM instruments WHERE symbol=:symbol", {"symbol": SYMBOL})
    if any(item is None for item in (entry, exit_fill, event, pv)):
        raise ReconciliationBlocked("one or more native execution, order, or instrument evidence rows are missing")
    return {"position": position, "strategy": strategy, "entry_fill": entry,
            "exit_fill": exit_fill, "exit_event": event, "point_value": pv["point_value"]}


def apply_plan(session: Any, snapshot: Mapping[str, Any], plan: Plan) -> None:
    """Apply atomic, row-count-guarded updates; caller owns transaction lifecycle."""
    # The live_strategies AFTER trigger writes the established append-only audit row.
    # Tag its application_name with the incident's exact position/fill/event IDs so
    # the row can be correlated without inserting into nt_rejection_events, which is
    # consumed by alert-outcome and remediation workflows.
    session.execute(text("SELECT set_config('application_name', :name, true)"),
                    {"name": AUDIT_APPLICATION_NAME})

    # Link both native fills for exact position attribution, leaving classification,
    # raw_json, order evidence, and reconciled_at untouched.
    for fill_id, classification, order_id, execution_id, side, price, matched_order_id, nt_time in (
        (ENTRY_FILL_ID, "matched_order", ENTRY_ORDER_ID,
         "nt:10:SimRalph-4:57b4b0ca30854ee195bfa5a6973b7e41", "Long",
         ENTRY_PRICE, 24127, ENTRY_FILL_TIME),
        (EXIT_FILL_ID, "pre_session_test", EXIT_ORDER_ID,
         "nt:10:SimRalph-4:cc3f867aa6a94607829e716cbd12836e", "Short",
         EXIT_PRICE, None, EXIT_FILL_TIME),
    ):
        result = session.execute(text("""
            UPDATE nt_executions SET matched_position_id=:pid
             WHERE id=:fid AND account=:account AND instrument=:instrument
               AND order_id=:order_id AND classification=:classification
               AND execution_id=:execution_id AND native_execution_id IS NULL
               AND side=:side AND price=:price AND quantity=1 AND nt_time=:nt_time
               AND matched_position_id IS NULL
               AND matched_order_id IS NOT DISTINCT FROM :matched_order_id
        """), {"pid": POSITION_ID, "fid": fill_id, "account": ACCOUNT,
              "instrument": CONTRACT, "order_id": order_id,
              "classification": classification, "execution_id": execution_id,
              "side": side, "price": price, "nt_time": nt_time,
              "matched_order_id": matched_order_id})
        if result.rowcount != 1:
            raise ReconciliationBlocked(f"fill {fill_id} link affected {result.rowcount} rows")

    result = session.execute(text("""
        UPDATE live_positions
           SET avg_entry_price=:entry, current_price=:exit,
               unrealized_pnl=0, closed_at=:closed_at,
               realized_pnl=:realized, close_reason='flatten'
         WHERE id=:pid AND live_strategy_id=:sid AND contract_symbol=:symbol
           AND quantity=1 AND effective_account=:account
           AND opened_at=:opened_at AND closed_at=:old_closed_at
           AND avg_entry_price=:old_entry AND current_price=:old_exit
           AND realized_pnl=:old_pnl AND close_reason='bracket'
    """), {"entry": plan.entry_price, "exit": plan.exit_price,
          "closed_at": plan.closed_at_utc_naive, "realized": plan.realized_pnl,
          "pid": POSITION_ID, "sid": STRATEGY_ID, "symbol": SYMBOL,
          "account": ACCOUNT, "opened_at": OLD_OPENED_AT,
          "old_closed_at": OLD_CLOSED_AT, "old_entry": OLD_ENTRY_PRICE,
          "old_exit": OLD_EXIT_PRICE, "old_pnl": OLD_POSITION_PNL})
    if result.rowcount != 1:
        raise ReconciliationBlocked(f"position correction affected {result.rowcount} rows")

    result = session.execute(text("""
        UPDATE live_strategies
           SET total_pnl=total_pnl+:total_delta,
               daily_pnl=daily_pnl+:daily_delta, updated_at=NOW()
         WHERE id=:sid AND sim_account_id=:account_id AND role='bench'
           AND current_position=0 AND total_pnl=:old_total AND daily_pnl=:old_daily
           AND last_trade_date IS NOT DISTINCT FROM :old_last_trade_date
    """), {"total_delta": plan.pnl_delta, "daily_delta": plan.daily_delta,
          "sid": STRATEGY_ID,
          "account_id": SIM_ACCOUNT_ID, "old_total": plan.old_total_pnl,
          "old_daily": plan.old_daily_pnl,
          "old_last_trade_date": plan.old_last_trade_date})
    if result.rowcount != 1:
        raise ReconciliationBlocked(f"strategy P&L adjustment affected {result.rowcount} rows")

    audit_count = session.execute(text("""
        SELECT count(*)
          FROM public.live_strategies_audit
         WHERE txid=txid_current() AND row_id=:sid AND operation='UPDATE'
           AND application_name=:application_name
           AND changed_columns @> ARRAY['total_pnl']::text[]
           AND (:daily_delta = 0 OR changed_columns @> ARRAY['daily_pnl']::text[])
           AND (before_state->>'total_pnl')::numeric=:old_total
           AND (after_state->>'total_pnl')::numeric=:new_total
           AND (before_state->>'daily_pnl')::numeric=:old_daily
           AND (after_state->>'daily_pnl')::numeric=:new_daily
    """), {"sid": STRATEGY_ID, "application_name": AUDIT_APPLICATION_NAME,
          "old_total": plan.old_total_pnl, "new_total": plan.new_total_pnl,
          "old_daily": plan.old_daily_pnl, "new_daily": plan.new_daily_pnl,
          "daily_delta": plan.daily_delta}).scalar_one()
    if audit_count != 1:
        raise ReconciliationBlocked(
            f"live_strategies_audit did not record exactly one incident row: {audit_count}"
        )


async def _broker_snapshot() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from src.crosstrade.client import CrossTradeClient

    # The client supplies CrossTradeAuth from its environment when omitted.
    # Global NT8 reads validate success/count completeness; exact-account routes
    # independently cross-check the target account using their documented
    # no-count envelopes. The legacy ?account= query filter is not trustworthy.
    client = CrossTradeClient()
    try:
        positions = await client.get_positions(raise_on_degraded=True)
        orders = await client.get_orders(raise_on_degraded=True)
        account_positions = await client.get_positions(ACCOUNT, raise_on_degraded=True)
        account_orders = await client.get_orders(ACCOUNT, raise_on_degraded=True)
        if not isinstance(positions, list) or not isinstance(orders, list):
            raise ReconciliationBlocked("CrossTrade strict reads returned malformed collections")
        validate_account_scoped_flat(account_positions, account_orders, ACCOUNT)
        return positions, orders
    finally:
        await client.close()


def run(apply: bool = False, *, db_session_factory: Any = None,
        broker_reader: Any = None, executor_check: Any = assert_executor_stopped) -> Plan:
    """Run strict preflights and dry-run or apply the correction transaction."""
    executor_check()
    broker_reader = broker_reader or _broker_snapshot
    broker_positions, broker_orders = asyncio.run(broker_reader())
    validate_broker_flat(broker_positions, broker_orders)
    if apply:
        # Keep remote network reads outside the serializable DB transaction. The second
        # snapshot and service check narrow the preflight-to-write interval; the stopped
        # executor and transaction locks prevent the normal writers from racing us.
        broker_positions, broker_orders = asyncio.run(broker_reader())
        validate_broker_flat(broker_positions, broker_orders)
        executor_check()

    if db_session_factory is None:
        from src.database.connection import SyncSessionLocal
        db_session_factory = SyncSessionLocal
    session = db_session_factory()
    try:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        snapshot = load_snapshot(session)
        plan = build_plan(snapshot)
        if not apply:
            session.rollback()
            print(
                f"[DRY RUN] position={POSITION_ID} exit={plan.exit_price} "
                f"realized_pnl={plan.realized_pnl} delta={plan.pnl_delta} "
                f"closed_at_utc={plan.closed_at_utc_naive.isoformat()} "
                f"total_pnl={plan.old_total_pnl}->{plan.new_total_pnl} "
                f"daily_pnl={plan.old_daily_pnl}->{plan.new_daily_pnl}; no changes made"
            )
            return plan

        apply_plan(session, snapshot, plan)
        session.commit()
        print(
            f"[APPLIED] position={POSITION_ID} realized_pnl={plan.realized_pnl} "
            f"total_pnl={plan.old_total_pnl}->{plan.new_total_pnl} "
            f"daily_pnl={plan.old_daily_pnl}->{plan.new_daily_pnl}; current_position unchanged"
        )
        return plan
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="commit the reviewed single-position correction")
    args = parser.parse_args(argv)
    try:
        run(apply=args.apply)
    except Exception as exc:  # noqa: BLE001
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
