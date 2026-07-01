#!/usr/bin/env python3
"""
Issue #401 - Backfill NULL prop_farm_accounts.profit_target_amount.

Accounts deployed via the direct-SQL path (FindStrategy / manual atomic
3-row INSERT of sim_accounts + prop_farm_accounts + live_strategies) skip the
POST /api/prop-farm/accounts auto-populate, so `profit_target_amount` lands
NULL. A NULL target makes eval_threshold_monitor skip the account — it can
never auto-detect eval pass / auto-flatten / disable followers (a trading-
safety gap, not just Telegram noise).

This script populates every NULL `profit_target_amount` row from the canonical
source of truth — engine/src/core/firm_configs.py `get_profit_target(firm,
account_size)` (resolves Apex via APEX_ACCOUNTS, all other firms via
ALL_FIRM_CONFIGS). Rows whose (firm, account_size) has no canonical target are
left NULL and reported (they need a firm_configs.py entry first).

Dry-run by default. Pass --apply to write.

Usage:
    # Preview (no writes):
    ssh ralph-live 'cd ~/live/ralph-trades-v3 && python3 scripts/backfill_profit_target_amount.py'
    # Apply:
    ssh ralph-live 'cd ~/live/ralph-trades-v3 && python3 scripts/backfill_profit_target_amount.py --apply'
"""

import argparse
import os
import sys
from pathlib import Path

# Add engine to path so we can import the canonical profit-target lookup.
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from src.core.firm_configs import get_profit_target  # noqa: E402

DB_URL = (
    f"postgresql://ralph:{os.environ.get('POSTGRES_PASSWORD', 'ralph')}"
    f"@localhost:5432/ralph"
)

SELECT_NULL_QUERY = text(
    """
    SELECT id, account_name, firm, account_size, status
      FROM prop_farm_accounts
     WHERE profit_target_amount IS NULL
     ORDER BY id
    """
)

# Scoped by id AND profit_target_amount IS NULL so a concurrent operator
# override can never be clobbered.
UPDATE_QUERY = text(
    """
    UPDATE prop_farm_accounts
       SET profit_target_amount = :target_amount,
           updated_at = NOW()
     WHERE id = :account_id
       AND profit_target_amount IS NULL
    """
)


def backfill(apply: bool) -> dict:
    engine = create_engine(DB_URL)
    Session = sessionmaker(bind=engine)
    session = Session()
    stats = {"null_rows": 0, "would_backfill": 0, "backfilled": 0, "unresolved": 0}
    try:
        rows = session.execute(SELECT_NULL_QUERY).mappings().all()
        stats["null_rows"] = len(rows)
        for row in rows:
            target = get_profit_target(row["firm"], int(row["account_size"]))
            label = (
                f"#{row['id']} {row['account_name']} "
                f"({row['firm']} {row['account_size']}, status={row['status']})"
            )
            if target is None:
                stats["unresolved"] += 1
                print(f"  UNRESOLVED  {label} — no canonical target in firm_configs.py")
                continue
            if apply:
                rowcount = session.execute(
                    UPDATE_QUERY,
                    {"account_id": row["id"], "target_amount": target},
                ).rowcount
                if rowcount == 1:
                    stats["backfilled"] += 1
                    print(f"  SET {target}  {label}")
                else:
                    print(f"  SKIP (rowcount={rowcount})  {label}")
            else:
                stats["would_backfill"] += 1
                print(f"  WOULD SET {target}  {label}")
        if apply:
            session.commit()
    finally:
        session.close()
        engine.dispose()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the backfill (default is dry-run / preview only).",
    )
    args = parser.parse_args()

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[backfill_profit_target_amount] mode={mode}")
    stats = backfill(args.apply)
    print(
        f"[done] null_rows={stats['null_rows']} "
        f"would_backfill={stats['would_backfill']} "
        f"backfilled={stats['backfilled']} unresolved={stats['unresolved']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
