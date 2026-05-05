#!/usr/bin/env python3
"""
Auto-update prop farm account balances from realized P&L.

Recomputes `prop_farm_accounts.current_balance` for every active account by
summing `live_positions.realized_pnl` for the linked sim_account_id since
the account's date boundary, subtracting cumulative payouts, and applying
the result to the database.

This script replicates the UPDATE logic from
`PATCH /api/prop-farm/accounts/:id/balance` (api/src/routes/prop-farm.ts).
If you change one, change the other (CLAUDE.md gotcha #79).

Usage:
  cd ~/live/ralph-trades-v3/engine
  python ../scripts/update_prop_farm_balances.py [--dry-run] [--no-telegram]

Issue: #177
"""

import sys
import os
import argparse
import logging
from decimal import Decimal
from typing import Optional

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text  # noqa: E402

from src.database.connection import get_db  # noqa: E402

logger = logging.getLogger(__name__)

# Telegram config from environment.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# Safety guards. The PA-account upper bound (account_size + $10K) catches
# bugs that would otherwise propagate a wildly inflated balance into the
# dashboard / payout logic. The lower bound flags accounts that have
# silently blown without status being updated.
SANITY_CEILING_DELTA = Decimal("10000")
SANITY_FLOOR_DELTA = Decimal("5000")

ACCOUNTS_QUERY = text("""
    SELECT
        pfa.id,
        pfa.account_name,
        pfa.firm,
        pfa.account_size,
        pfa.current_balance,
        pfa.sim_account_id,
        pfa.pa_activation_date,
        pfa.eval_start_date,
        pfa.created_at,
        COALESCE(
            (SELECT SUM(COALESCE(lp.realized_pnl, 0))
             FROM live_strategies ls
             JOIN live_positions lp ON lp.live_strategy_id = ls.id
             WHERE ls.sim_account_id = pfa.sim_account_id
               AND lp.closed_at IS NOT NULL
               AND lp.opened_at >= COALESCE(pfa.pa_activation_date, pfa.eval_start_date, pfa.created_at)
            ), 0
        ) AS total_pnl,
        COALESCE(
            (SELECT SUM(amount) FROM prop_farm_payouts pfp WHERE pfp.account_id = pfa.id),
            0
        ) AS total_payouts
    FROM prop_farm_accounts pfa
    WHERE pfa.status NOT IN ('blown', 'closed', 'payout_received')
    ORDER BY pfa.id
""")

UPDATE_QUERY = text("""
    UPDATE prop_farm_accounts
    SET current_balance = :new_balance,
        balance_updated_at = NOW(),
        high_water_mark = GREATEST(COALESCE(high_water_mark, 0), :new_balance),
        updated_at = NOW()
    WHERE id = :account_id
""")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Auto-update prop farm account balances from realized P&L."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print computed balances without writing to DB or sending Telegram messages.",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram notifications (errors and summary).",
    )
    return parser.parse_args()


def to_decimal(value) -> Decimal:
    """Coerce a Postgres numeric / int / Decimal / None into Decimal."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def compute_new_balance(row: dict) -> Decimal:
    """new_balance = account_size + total_realized_pnl - total_payouts."""
    account_size = to_decimal(row["account_size"])
    total_pnl = to_decimal(row["total_pnl"])
    total_payouts = to_decimal(row["total_payouts"])
    return account_size + total_pnl - total_payouts


def apply_safety_guards(row: dict, new_balance: Decimal) -> tuple[bool, Optional[str]]:
    """Return (ok_to_write, skip_reason).

    ok_to_write=False means the script must NOT issue an UPDATE for this row;
    skip_reason carries the human-readable reason for the log + Telegram alert.
    """
    if row["sim_account_id"] is None:
        return False, "no sim account linked"

    account_size = to_decimal(row["account_size"])
    if new_balance > account_size + SANITY_CEILING_DELTA:
        return (
            False,
            f"balance ${new_balance:,.2f} exceeds sanity ceiling "
            f"(${account_size:,.2f} + ${SANITY_CEILING_DELTA:,.0f})",
        )
    if new_balance < account_size - SANITY_FLOOR_DELTA:
        return (
            False,
            f"balance ${new_balance:,.2f} below sanity floor "
            f"(${account_size:,.2f} - ${SANITY_FLOOR_DELTA:,.0f}) — possible blown account",
        )
    return True, None


def update_balance_in_db(session, account_id: int, new_balance: Decimal) -> None:
    """Issue the UPDATE statement for one account."""
    session.execute(
        UPDATE_QUERY,
        {"account_id": account_id, "new_balance": new_balance},
    )


def send_telegram(message: str, no_telegram: bool) -> None:
    """Send a Telegram message; respect --no-telegram and missing credentials."""
    if no_telegram:
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.info("Telegram not configured (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID); skipping send")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
            },
            timeout=10,
        )
    except Exception as exc:
        logger.warning("Telegram send failed: %s", exc)


def fetch_accounts(session) -> list[dict]:
    """Run ACCOUNTS_QUERY once and return the rows as dicts."""
    result = session.execute(ACCOUNTS_QUERY)
    return [dict(row._mapping) for row in result.fetchall()]


def format_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def main() -> int:
    args = parse_args()

    logger.info(
        "Prop balance update starting (dry_run=%s, no_telegram=%s)",
        args.dry_run,
        args.no_telegram,
    )

    updated = 0
    skipped = 0
    errors = 0
    deltas: list[Decimal] = []
    error_messages: list[str] = []

    try:
        with get_db() as session:
            try:
                rows = fetch_accounts(session)
            except Exception as exc:
                logger.exception("Failed to fetch prop farm accounts: %s", exc)
                send_telegram(
                    f"⚠️ Prop balance update FAILED at fetch_accounts: {exc}",
                    args.no_telegram,
                )
                return 1

            if not rows:
                logger.info("No active prop farm accounts found; nothing to update.")
                send_telegram(
                    "ℹ️ Prop balance update: no active accounts to process.",
                    args.no_telegram,
                )
                return 0

            logger.info("Fetched %d active prop farm account(s)", len(rows))

            for row in rows:
                account_id = row["id"]
                account_name = row["account_name"]
                firm = row["firm"]
                old_balance = to_decimal(row["current_balance"])
                try:
                    new_balance = compute_new_balance(row)
                    ok, skip_reason = apply_safety_guards(row, new_balance)
                    if not ok:
                        skipped += 1
                        logger.warning(
                            "[SKIP] #%s %s (%s): %s",
                            account_id,
                            account_name,
                            firm,
                            skip_reason,
                        )
                        continue

                    delta = new_balance - old_balance

                    if args.dry_run:
                        logger.info(
                            "[DRY] #%s %s (%s): %s -> %s (Δ%s)",
                            account_id,
                            account_name,
                            firm,
                            format_money(old_balance),
                            format_money(new_balance),
                            format_money(delta),
                        )
                    else:
                        update_balance_in_db(session, account_id, new_balance)
                        logger.info(
                            "[OK] #%s %s (%s): %s -> %s (Δ%s)",
                            account_id,
                            account_name,
                            firm,
                            format_money(old_balance),
                            format_money(new_balance),
                            format_money(delta),
                        )

                    updated += 1
                    deltas.append(delta)
                except Exception as exc:
                    errors += 1
                    msg = (
                        f"#{account_id} {account_name} ({firm}): "
                        f"{type(exc).__name__}: {exc}"
                    )
                    error_messages.append(msg)
                    logger.exception("[ERR] %s", msg)
                    send_telegram(
                        f"⚠️ Prop balance update FAILED for {account_name} ({firm}): {exc}",
                        args.no_telegram,
                    )
                    continue

            # Commit the batch only if we actually wrote anything.
            if not args.dry_run and updated > 0:
                session.commit()
    except Exception as exc:
        logger.exception("Fatal error during prop balance update: %s", exc)
        send_telegram(
            f"⚠️ Prop balance update FAILED (fatal): {exc}",
            args.no_telegram,
        )
        return 1

    logger.info(
        "Done: %d updated, %d skipped, %d errors%s",
        updated,
        skipped,
        errors,
        " (dry-run)" if args.dry_run else "",
    )

    if errors == 0 and updated > 0:
        if deltas:
            largest_pos = max(deltas)
            largest_neg = min(deltas)
        else:
            largest_pos = Decimal("0")
            largest_neg = Decimal("0")
        prefix = "🧪 DRY-RUN" if args.dry_run else "✅"
        summary = (
            f"{prefix} Prop balances updated: {updated} accounts "
            f"(largest delta: +{format_money(largest_pos)} / {format_money(largest_neg)})"
        )
        if skipped:
            summary += f"\nSkipped: {skipped}"
        send_telegram(summary, args.no_telegram)

    return 0 if errors == 0 else 1


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    sys.exit(main())
