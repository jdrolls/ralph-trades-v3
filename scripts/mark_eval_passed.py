#!/usr/bin/env python3
"""Operator CLI to manually claim an eval pass — issue #341, parent #336 Phase 3.

Mirrors `engine/src/jobs/eval_threshold_monitor.handle_eval_pass()` so the
operator can claim a missed intraday eval-pass after a re-cross-back. Used
when the firm dashboard shows the account hit target intraday but the next
trade drove it back below before the auto-monitor caught the closed-P&L
crossing — i.e. exactly the BX103090-05 / 2026-05-20 scenario that
originated parent issue #336.

Usage:
    python -m scripts.mark_eval_passed --account <id> --peak-balance <X> \
        [--firm-confirmation-url <url>] [--operator <name>] [--notes <text>] \
        [--dry-run] [--no-telegram] [--no-crosstrade] [--yes]

Sequence (matches the auto-monitor's handle_eval_pass workflow):

  1. Pre-flight: confirm `prop_farm_accounts.id = --account` exists AND has
     `status='eval'`. Abort with non-zero exit if not.

  2. Gate A (gotcha #83): refuse if any `live_strategies` row pointed at the
     PFA's `sim_account_id` has open `live_positions`. Emit REFUSE Telegram,
     exit non-zero. The DB-level BEFORE UPDATE trigger
     `live_strategies_block_disable_with_open_position` (PR #345, migration
     v5.2.4) is the backstop — this Gate A read is the human-readable
     first-line check.

  3. Gate B: query CrossTrade `/positions` for the broker account. On API
     error: REFUSE Telegram, exit non-zero. Operator must verify broker is
     flat manually then retry. Skipped with `--no-crosstrade` (use only
     when CrossTrade is unreachable and operator has firm-side proof).

  4. Confirmation prompt (unless `--yes` or `--dry-run`): print the proposed
     transition and require typed 'yes' before mutating.

  5. Apply (single txn):
       a. UPDATE prop_farm_accounts SET status='eval_passed',
          eval_pass_date=CURRENT_DATE, current_balance=<peak>,
          high_water_mark=GREATEST(coalesce, <peak>), updated_at=NOW()
          WHERE id=<account> AND status='eval'.
       b. INSERT eval_manual_overrides (account_id, peak_balance,
          eval_pass_date, firm_confirmation_url, operator, notes) for audit.
       c. UPDATE live_strategies SET is_enabled=false for every strategy
          pointed at the sim master. The PR #345 trigger raises
          gotcha_83_violation if a position opened in the TOCTOU window
          between Gate A and step (c) — we catch SQLAlchemyError, rollback
          the whole txn (including 5a and 5b), emit a REFUSE-TRIGGER
          Telegram, and exit non-zero.

  6. Read-only post-pass broker positions and working-orders verification.
     Residual exposure is paged for operator action; no account-wide close is
     sent. Skipped with `--no-crosstrade` or `--dry-run`.

  7. Telegram alert flagged `(manual override by operator)` so the recipient
     can distinguish CLI-driven passes from auto-trigger passes.

Exit codes:
    0  — success (eval pass claimed and audited)
    0  — dry-run (printed would-be actions only)
    1  — pre-flight failure (account not found, wrong status)
    2  — Gate A failure (open sim-master position)
    3  — Gate B failure (broker not flat OR CrossTrade unreachable)
    4  — gotcha-83 trigger raised during disable loop (TOCTOU)
    5  — user declined the confirmation prompt
    6  — unexpected DB / runtime error
    7  — pass committed, but post-pass critical exposure page was not delivered

Refs:
    - Parent: #336 (Phase 3)
    - Issue: #341
    - Sibling auto-trigger: engine/src/jobs/eval_threshold_monitor.handle_eval_pass
    - PR #345 trigger: engine/migrations/v5.2.4_live_strategies_disable_open_position_guard.sql
    - PR #346 sibling: scripts/scan_eval_near_misses.py (finds candidates for this CLI)
    - Audit table: engine/migrations/v5.2.5_eval_manual_overrides.sql
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

# Make `from src...` imports work whether the script is invoked from the
# repo root (`python3 scripts/mark_eval_passed.py`) or as a module
# (`python -m scripts.mark_eval_passed`). Mirrors scripts/scan_eval_near_misses.py.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENGINE_SRC = _REPO_ROOT / "engine"
if str(_ENGINE_SRC) not in sys.path:
    sys.path.insert(0, str(_ENGINE_SRC))

from notify import notify
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402

log = logging.getLogger(__name__)

# Telegram config from environment — same contract as eval_threshold_monitor.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

# Pre-flight: fetch the PFA row by id.
ACCOUNT_QUERY = text(
    """
    SELECT id, account_name, firm, account_size, current_balance,
           profit_target_amount, sim_account_id, status, high_water_mark
      FROM prop_farm_accounts
     WHERE id = :account_id
    """
)

# Same as eval_threshold_monitor.STRATEGIES_FOR_SIM_QUERY — kept inline so
# the CLI is self-contained and the SQL is grep-able from this file.
STRATEGIES_FOR_SIM_QUERY = text(
    """
    SELECT ls.id, ls.is_enabled,
           COUNT(lp.id) FILTER (WHERE lp.closed_at IS NULL) AS open_positions
      FROM live_strategies ls
      LEFT JOIN live_positions lp ON lp.live_strategy_id = ls.id
     WHERE ls.sim_account_id = :sim_account_id
     GROUP BY ls.id, ls.is_enabled
    """
)

MARK_EVAL_PASSED_QUERY = text(
    """
    UPDATE prop_farm_accounts
       SET status = 'eval_passed',
           eval_pass_date = CURRENT_DATE,
           current_balance = :new_balance,
           balance_updated_at = NOW(),
           high_water_mark = GREATEST(COALESCE(high_water_mark, 0), :new_balance),
           updated_at = NOW()
     WHERE id = :account_id
       AND status = 'eval'
    """
)

DISABLE_STRATEGY_QUERY = text(
    """
    UPDATE live_strategies
       SET is_enabled = false,
           updated_at = NOW()
     WHERE id = :strategy_id
    """
)

INSERT_AUDIT_QUERY = text(
    """
    INSERT INTO eval_manual_overrides
        (account_id, peak_balance, eval_pass_date,
         firm_confirmation_url, operator, notes)
    VALUES
        (:account_id, :peak_balance, CURRENT_DATE,
         :firm_confirmation_url, :operator, :notes)
    RETURNING id
    """
)


# ---------------------------------------------------------------------------
# Helpers — formatting + Telegram
# ---------------------------------------------------------------------------


def to_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def format_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def postpass_broker_page(account_name: str, firm: str, reason: Optional[str]) -> str:
    detail = reason or "broker read returned an unknown state"
    proven_nonflat = any(
        segment.strip().startswith(prefix)
        for segment in detail.split(";")
        for prefix in ("open broker positions:", "working broker orders:")
    )
    if proven_nonflat:
        return (
            f"🚨 MANUAL EVAL PASS APPLIED — POST-PASS BROKER EXPOSURE NEEDS OPERATOR\n"
            f"Account: {account_name} ({firm})\nReason: {detail}\n"
            "Action: no automatic close was sent; inspect positions and protective orders."
        )
    return (
        f"⚠️ MANUAL EVAL PASS APPLIED — POST-PASS BROKER STATE COULD NOT BE VERIFIED\n"
        f"Account: {account_name} ({firm})\nReason: {detail}\n"
        "No conclusion about flatness or exposure is implied. No automatic close was sent; "
        "verify positions and protective orders manually."
    )


def send_telegram(message: str, no_telegram: bool, *, subject_id: str = "-") -> tuple[bool, str]:
    """POST to Telegram through the notification chokepoint.

    Per eval_threshold_monitor M3 (issue #340): we do NOT set parse_mode.
    A stray '<' in a Telegram message body otherwise causes 400.
    """
    critical_postpass_page = any(
        phrase in message for phrase in (
            "POST-PASS BROKER EXPOSURE NEEDS OPERATOR",
            "POST-PASS BROKER STATE COULD NOT BE VERIFIED",
        )
    )
    if no_telegram and not critical_postpass_page:
        log.info("telegram_send: SKIPPED:--no-telegram")
        return True, "SKIPPED:--no-telegram"
    if (not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID) and not critical_postpass_page and not no_telegram:
        log.warning(
            "telegram_send: SKIPPED — TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing"
        )
        return False, "SKIPPED:env_missing"
    if "account_id=" in message:
        alert_type = "manual_eval_pass_account_not_found"
    elif "gotcha-#83 trigger raised" in message:
        alert_type = "manual_eval_pass_trigger_refused"
    elif "open sim-master position" in message:
        alert_type = "manual_eval_pass_open_position_refused"
    elif "broker not flat" in message:
        alert_type = "manual_eval_pass_broker_not_flat_refused"
    elif "RACE" in message:
        alert_type = "manual_eval_pass_update_race"
    elif "status=" in message and "REFUSED" in message:
        alert_type = "manual_eval_pass_wrong_status_refused"
    elif critical_postpass_page:
        alert_type = "eval_pass_postcommit_broker_exposure"
    elif "EVAL PASS" in message:
        alert_type = "manual_eval_pass_claimed"
    else:
        alert_type = "manual_eval_pass_failure"
    severity = "INFO" if "EVAL PASS (manual override" in message else "CRITICAL"
    try:
        delivered = notify(
            alert_type,
            str(subject_id) if subject_id != "-" else "-",
            severity,
            message,
            source="scripts/mark_eval_passed.py",
            parse_mode=None,
            timeout=TELEGRAM_HTTP_TIMEOUT,
            suppress_telegram=no_telegram and critical_postpass_page,
        )
        if not delivered:
            log.error("telegram_send: FAILED:delivery")
            return False, "FAILED:delivery"
        log.info("telegram_send: OK")
        return True, "OK"
    except Exception as exc:
        log.error(
            "telegram_send: FAILED:exception type=%s msg=%s",
            type(exc).__name__,
            exc,
        )
        return False, f"FAILED:exception:{type(exc).__name__}"


# ---------------------------------------------------------------------------
# CrossTrade Gate B
# ---------------------------------------------------------------------------


async def confirm_broker_flat(trader, account_name: str) -> tuple[bool, Optional[str]]:
    """Confirm the broker has zero open positions for `account_name`.

    Returns (flat, error). On API failure we return (False, error_str) —
    the caller exits non-zero so the operator verifies manually and retries.
    Never assume flat on a CrossTrade error.

    Mirrors eval_threshold_monitor.confirm_broker_flat exactly.
    """
    # Import locally so unit tests can stub `src.crosstrade.*` at module load.
    from src.crosstrade.client import CrossTradeAPIError  # noqa: WPS433

    try:
        positions = await trader.get_positions(
            account_name=account_name, raise_on_degraded=True,
        )
    except CrossTradeAPIError as e:
        return False, f"crosstrade_get_positions_failed: {type(e).__name__}"
    except Exception as e:  # noqa: BLE001 — surface ANY broker check failure
        return False, f"crosstrade_get_positions_unexpected: {type(e).__name__}"
    if positions:
        details = ", ".join(f"{p.instrument} net={p.net_pos}" for p in positions)
        return False, f"open broker positions: {details}"
    return True, None


async def confirm_broker_orders_clear(trader, account_name: str) -> tuple[bool, Optional[str]]:
    """Fail closed unless the exact broker account has no active orders."""
    try:
        orders = await trader.get_orders(
            account_name=account_name, raise_on_degraded=True,
        )
    except Exception as e:  # noqa: BLE001 — operator must inspect degraded state
        return False, f"crosstrade_get_orders_failed: {type(e).__name__}"
    if orders:
        return False, f"working broker orders: {len(orders)}"
    return True, None


async def confirm_eval_pass_broker_clear(trader, account_name: str) -> tuple[bool, Optional[str]]:
    """Gate the pass on no exact-account positions or active orders."""
    flat, error = await confirm_broker_flat(trader, account_name)
    if not flat:
        return False, error
    return await confirm_broker_orders_clear(trader, account_name)


def init_trader(no_crosstrade: bool):
    """Build a CrossTradeTrader, or return None on failure.

    Mirrors eval_threshold_monitor.run() trader-init block.
    """
    if no_crosstrade:
        return None
    try:
        from src.crosstrade.auth import CrossTradeAuth
        from src.crosstrade.client import CrossTradeClient
        from src.crosstrade.trading import CrossTradeTrader
    except ImportError as e:
        log.warning("crosstrade_import_failed: %s — broker-flat gate disabled", e)
        return None
    try:
        ct_auth = CrossTradeAuth()
        ct_client = CrossTradeClient(ct_auth)
        return CrossTradeTrader(ct_client)
    except Exception as e:  # noqa: BLE001
        log.warning("crosstrade_init_failed: %s — broker-flat gate disabled", e)
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Operator CLI to manually claim an eval pass when the auto-monitor "
            "missed the threshold-cross (intraday peak then re-cross-back). "
            "Mirrors eval_threshold_monitor.handle_eval_pass with identical "
            "gates and a distinguishable Telegram alert."
        )
    )
    parser.add_argument(
        "--account",
        type=int,
        required=True,
        help="prop_farm_accounts.id of the eval account to mark passed.",
    )
    parser.add_argument(
        "--peak-balance",
        type=str,
        required=True,
        help=(
            "Operator-asserted intraday peak balance "
            "(used as the new `current_balance` AND audited in eval_manual_overrides)."
        ),
    )
    parser.add_argument(
        "--firm-confirmation-url",
        type=str,
        default=None,
        help="URL to firm dashboard screenshot / other evidence (recorded in audit row).",
    )
    parser.add_argument(
        "--operator",
        type=str,
        default="cli",
        help="Operator identity recorded in eval_manual_overrides.operator (default: 'cli').",
    )
    parser.add_argument(
        "--notes",
        type=str,
        default=None,
        help="Free-form notes recorded in eval_manual_overrides.notes.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Print would-be actions without writing to DB, calling CrossTrade, "
            "or sending Telegram. Mirrors eval_threshold_monitor --dry-run."
        ),
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram notification (audit row still appended on apply).",
    )
    parser.add_argument(
        "--no-crosstrade",
        action="store_true",
        help=(
            "Skip CrossTrade broker verification (pre- and post-pass). "
            "ONLY use when CrossTrade is unreachable AND operator has firm-side proof."
        ),
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation prompt before mutating.",
    )
    return parser.parse_args()


def confirm_prompt(
    account_id: int,
    account_name: str,
    firm: str,
    new_balance: Decimal,
    target_balance: Decimal,
    skip: bool,
) -> bool:
    """Interactive confirmation. Returns True iff the operator typed 'yes'.

    `skip=True` (--yes or --dry-run) returns True without prompting.
    """
    if skip:
        return True
    print(
        f"\nAbout to mark eval pass for account #{account_id} "
        f"({account_name}, {firm}):\n"
        f"  - status: eval → eval_passed\n"
        f"  - current_balance → {format_money(new_balance)} "
        f"(target was {format_money(target_balance)})\n"
        f"  - disable all sim-master strategies for sim_account_id\n"
        f"  - recheck broker positions and working orders (read-only)\n"
        f"  - append eval_manual_overrides audit row\n"
        f"  - send Telegram flagged '(manual override by operator)'\n"
    )
    try:
        resp = input("Type 'yes' to proceed: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return resp == "yes"


def run(args: argparse.Namespace) -> int:
    # Validate --peak-balance early.
    try:
        new_balance = Decimal(args.peak_balance)
    except (InvalidOperation, ValueError) as exc:
        log.error("invalid_peak_balance: %r — must be numeric: %s", args.peak_balance, exc)
        return 6

    if new_balance <= 0:
        log.error("invalid_peak_balance: %s — must be > 0", new_balance)
        return 6

    critical_page_undelivered = False

    log.info(
        "mark_eval_passed_starting: account=%d peak_balance=%s dry_run=%s "
        "no_telegram=%s no_crosstrade=%s",
        args.account,
        format_money(new_balance),
        args.dry_run,
        args.no_telegram,
        args.no_crosstrade,
    )

    # Import the engine DB session lazily so tests can stub it.
    from src.database.connection import get_db

    trader = init_trader(args.no_crosstrade)

    try:
        with get_db() as session:
            # --- Pre-flight: load and validate the PFA row.
            row_proxy = session.execute(
                ACCOUNT_QUERY, {"account_id": args.account}
            ).fetchone()
            if row_proxy is None:
                msg = (
                    f"⚠️ MANUAL EVAL-PASS FAILED — account_id={args.account} not found "
                    f"(manual override by operator)"
                )
                log.error(
                    "preflight_account_not_found: account_id=%d", args.account
                )
                send_telegram(msg, args.no_telegram)
                return 1

            row = dict(row_proxy._mapping)
            account_id = row["id"]
            account_name = row["account_name"]
            firm = row["firm"]
            status = row["status"]
            sim_account = row["sim_account_id"]
            account_size = to_decimal(row["account_size"])
            target_amount = (
                to_decimal(row["profit_target_amount"])
                if row.get("profit_target_amount") is not None
                else Decimal("0")
            )
            target_balance = account_size + target_amount

            if status != "eval":
                msg = (
                    f"⚠️ MANUAL EVAL-PASS REFUSED — account #{account_id} "
                    f"({account_name}, {firm}) status={status!r} (expected 'eval')\n"
                    f"Action: status NOT changed. "
                    f"(manual override by operator)"
                )
                log.error(
                    "preflight_wrong_status: #%d %s status=%s",
                    account_id, account_name, status,
                )
                send_telegram(msg, args.no_telegram)
                return 1

            if new_balance < target_balance:
                # Don't auto-fail here — the issue spec is "claim a missed
                # threshold-cross", and the firm-side evidence may show the
                # peak crossed even when our snapshot stream missed it. Warn
                # loudly and continue. The operator confirmation prompt is
                # the next gate.
                log.warning(
                    "peak_below_target: account=#%d peak=%s target=%s "
                    "(continuing — operator must confirm)",
                    account_id,
                    format_money(new_balance),
                    format_money(target_balance),
                )

            # --- Gate A: gotcha #83 — open sim-master position refuses.
            strategies = []
            if sim_account is not None:
                strat_rows = session.execute(
                    STRATEGIES_FOR_SIM_QUERY, {"sim_account_id": sim_account}
                ).fetchall()
                strategies = [dict(r._mapping) for r in strat_rows]
            open_strategies = [
                s for s in strategies
                if int(s.get("open_positions") or 0) > 0
            ]
            if open_strategies:
                details = ", ".join(
                    f"strategy_id={s['id']} open={s['open_positions']}"
                    for s in open_strategies
                )
                msg = (
                    f"⚠️ MANUAL EVAL-PASS REFUSED — open sim-master position "
                    f"(manual override by operator)\n"
                    f"Account: {account_name} ({firm})\n"
                    f"Peak: {format_money(new_balance)} "
                    f"(target {format_money(target_balance)})\n"
                    f"Open: {details}\n"
                    f"Action: status NOT changed; close positions then retry."
                )
                log.warning(
                    "[GATE-A-REFUSE] #%d %s (%s): %s",
                    account_id, account_name, firm, details,
                )
                send_telegram(msg, args.no_telegram)
                return 2

            # --- Gate B: confirm no broker positions or working orders.
            # A resting entry may fill after this check and be unmanaged once
            # the sim strategies are disabled, so degraded order reads refuse.
            if trader is not None and not args.no_crosstrade:
                broker_clear, err = asyncio.run(
                    confirm_eval_pass_broker_clear(trader, account_name)
                )
                if not broker_clear:
                    msg = (
                        f"⚠️ MANUAL EVAL-PASS REFUSED — broker positions/orders not clear "
                        f"(manual override by operator)\n"
                        f"Account: {account_name} ({firm})\n"
                        f"Peak: {format_money(new_balance)}\n"
                        f"Reason: {err}\n"
                        f"Action: status NOT changed. Operator must verify "
                        f"manually then retry."
                    )
                    log.warning(
                        "[GATE-B-REFUSE] #%d %s (%s): %s",
                        account_id, account_name, firm, err,
                    )
                    send_telegram(msg, args.no_telegram)
                    return 3
            elif args.no_crosstrade:
                log.info(
                    "[GATE-B-SKIP] #%d %s (%s): --no-crosstrade",
                    account_id, account_name, firm,
                )
            else:
                log.info(
                    "[GATE-B-SKIP] #%d %s (%s): trader unavailable",
                    account_id, account_name, firm,
                )

            # --- Confirmation prompt (unless --yes or --dry-run).
            if not confirm_prompt(
                account_id, account_name, firm,
                new_balance, target_balance,
                skip=args.yes or args.dry_run,
            ):
                log.info("user_declined: aborting before any DB write")
                return 5

            # --- Apply.
            disabled: list[int] = []
            audit_id: Optional[int] = None
            if not args.dry_run:
                # 1) Flip the PFA row.
                rowcount = session.execute(
                    MARK_EVAL_PASSED_QUERY,
                    {"account_id": account_id, "new_balance": new_balance},
                ).rowcount
                if rowcount != 1:
                    msg = (
                        f"⚠️ MANUAL EVAL-PASS RACE — UPDATE rowcount={rowcount} "
                        f"(manual override by operator)\n"
                        f"Account: {account_name} ({firm}) — status likely changed mid-run.\n"
                        f"Action: nothing committed, no flatten, no disables."
                    )
                    log.error(
                        "[RACE] #%d %s (%s): rowcount=%d on MARK_EVAL_PASSED",
                        account_id, account_name, firm, rowcount,
                    )
                    session.rollback()
                    send_telegram(msg, args.no_telegram)
                    return 6

                # 2) Append audit row.
                audit_result = session.execute(
                    INSERT_AUDIT_QUERY,
                    {
                        "account_id": account_id,
                        "peak_balance": new_balance,
                        "firm_confirmation_url": args.firm_confirmation_url,
                        "operator": args.operator,
                        "notes": args.notes,
                    },
                ).fetchone()
                audit_id = int(audit_result[0]) if audit_result else None

                # 3) Disable strategies. PR #345 trigger raises on TOCTOU.
                try:
                    for s in strategies:
                        if s.get("is_enabled"):
                            session.execute(
                                DISABLE_STRATEGY_QUERY,
                                {"strategy_id": s["id"]},
                            )
                            disabled.append(int(s["id"]))
                    session.commit()
                except SQLAlchemyError as exc:
                    # gotcha-#83 BEFORE UPDATE trigger raised (PR #345 /
                    # migration v5.2.4). The whole txn aborts atomically,
                    # including MARK_EVAL_PASSED and the audit INSERT.
                    session.rollback()
                    msg = (
                        f"⚠️ MANUAL EVAL-PASS REFUSED — gotcha-#83 trigger raised "
                        f"(manual override by operator)\n"
                        f"Account: {account_name} ({firm})\n"
                        f"Peak: {format_money(new_balance)}\n"
                        f"Trigger: {exc}\n"
                        f"Action: rolled back. Close positions then retry."
                    )
                    log.warning(
                        "[TRIGGER-REFUSE] #%d %s (%s): %s",
                        account_id, account_name, firm, exc,
                    )
                    send_telegram(msg, args.no_telegram)
                    return 4
            else:
                # Dry-run: enumerate what would be disabled without writing.
                disabled = [
                    int(s["id"]) for s in strategies if s.get("is_enabled")
                ]

            # --- Read-only post-pass verification. A new position can open
            # between Gate B and commit; account-wide flatten would cancel its
            # protection, so residual exposure is paged for operator action.
            broker_summary = ""
            if (
                trader is not None
                and not args.no_crosstrade
                and not args.dry_run
            ):
                flat, flat_error = asyncio.run(confirm_broker_flat(trader, account_name))
                orders_clear, orders_error = asyncio.run(
                    confirm_broker_orders_clear(trader, account_name)
                )
                residual_error = "; ".join(
                    error for error in (flat_error, orders_error) if error
                )
                if not flat or not orders_clear:
                    broker_summary = f"POST-PASS BROKER VERIFICATION: {residual_error}"
                    log.critical(
                        "manual_eval_pass_postcommit_broker_not_clear: account_id=%s account=%s reason=%s",
                        account_id, account_name, residual_error,
                    )
                    page_sent, _page_status = send_telegram(
                        postpass_broker_page(account_name, firm, residual_error),
                        args.no_telegram,
                        subject_id=str(account_id),
                    )
                    critical_page_undelivered = not page_sent
                    if critical_page_undelivered:
                        log.critical(
                            "manual_eval_pass_postcommit_page_undelivered: account_id=%s; "
                            "the hourly monitor will retry from alert_fires",
                            account_id,
                        )
                else:
                    broker_summary = "broker: flat; no working orders (post-pass verified)"
            elif args.dry_run:
                broker_summary = "broker verification: SKIPPED (dry-run)"
            elif args.no_crosstrade:
                broker_summary = "broker verification: SKIPPED (--no-crosstrade)"
            else:
                broker_summary = "broker verification: SKIPPED (no trader)"

            # --- Telegram (distinguishable from auto-trigger).
            if disabled:
                disabled_text = (
                    "Followers disabled: " + ", ".join(str(i) for i in disabled)
                )
            elif sim_account:
                disabled_text = (
                    "Followers disabled: none enabled (already off)"
                )
            else:
                disabled_text = (
                    "Followers disabled: no sim master attached"
                )

            audit_text = (
                f"Audit row: eval_manual_overrides.id={audit_id}"
                if audit_id is not None
                else "Audit row: SKIPPED (dry-run)"
            )

            prefix = "🧪 DRY-RUN " if args.dry_run else ""
            msg = (
                f"{prefix}🎯 EVAL PASS (manual override by operator) — "
                f"{firm} {account_name}\n"
                f"Peak balance: {format_money(new_balance)} "
                f"(target {format_money(target_balance)})\n"
                f"Operator: {args.operator}\n"
                + (
                    f"Confirmation URL: {args.firm_confirmation_url}\n"
                    if args.firm_confirmation_url else ""
                )
                + f"{disabled_text}\n"
                f"{broker_summary}\n"
                f"{audit_text}\n"
                f"Activate PA manually."
            )
            log.warning(
                "[%s] #%d %s (%s): peak=%s target=%s | %s | %s | %s",
                "DRY-MANUAL-PASS" if args.dry_run else "MANUAL-PASS",
                account_id, account_name, firm,
                format_money(new_balance),
                format_money(target_balance),
                disabled_text,
                broker_summary,
                audit_text,
            )
            send_telegram(msg, args.no_telegram)

    except Exception as exc:
        log.exception("mark_eval_passed_fatal: %s", exc)
        send_telegram(
            f"⚠️ mark_eval_passed FAILED (fatal): {exc} "
            f"(manual override by operator)",
            args.no_telegram,
        )
        return 6
    finally:
        if trader is not None:
            try:
                asyncio.run(trader.client.close())
            except Exception:  # noqa: BLE001
                pass

    return 7 if critical_page_undelivered else 0


def main() -> int:
    args = parse_args()
    return run(args)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    from src.utils.log_hygiene import apply_log_hygiene

    apply_log_hygiene()  # #2117: no httpx request URLs at INFO
    sys.exit(main())
