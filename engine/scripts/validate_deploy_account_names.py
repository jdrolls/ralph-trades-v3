#!/usr/bin/env python3
"""Validate deploy-time CrossTrade account names before enabling live trading.

Run before flipping ``live_strategies.is_enabled=true`` so both the sim-master
``sim_accounts.broker_account_name`` and copy-trade follower
``prop_farm_accounts.account_name`` values are exact matches for names returned
by CrossTrade ``GET /accounts``.

Examples:
    python scripts/validate_deploy_account_names.py --strategy-id 56
    python scripts/validate_deploy_account_names.py --sim-account-id 4
    python scripts/validate_deploy_account_names.py \
        --broker-account-name SimCT-1 \
        --follower-account-name APEX2573690000054

PreMarketCheck Gate 2.5i catches the sim-master side at check-time; this script
moves that catch to deploy-time and also verifies follower account names before
a human enables a strategy.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from src.crosstrade.auth import CrossTradeAuth  # noqa: E402
from src.crosstrade.client import CrossTradeClient  # noqa: E402
from src.database.connection import get_db  # noqa: E402


FOLLOWER_STATUS_FILTER = (
    "eval",
    "eval_passed",
    "pa_pending",
    "pa_active",
    "funded",
    "payout_received",
)


class TargetResolutionError(Exception):
    """Raised when requested DB-backed account targets cannot be resolved."""


def _dedupe(values: list[str]) -> list[str]:
    """Return non-empty values in first-seen order."""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def verify_membership(label: str, value: str, actual_names: set[str]) -> bool:
    if value in actual_names:
        print(f"[OK] {label}={value} present in CrossTrade /accounts")
        return True
    print(f"[FAIL] {label}={value} not found in CrossTrade /accounts")
    return False


def resolve_targets(
    *,
    strategy_id: int | None,
    sim_account_id: int | None,
    broker_account_names: list[str],
    follower_account_names: list[str],
) -> dict[str, list[str]]:
    """Resolve expected sim-master and follower account names from DB and CLI."""
    resolved_brokers = list(broker_account_names)
    resolved_followers = list(follower_account_names)

    with get_db() as db:
        if strategy_id is not None:
            row = db.execute(
                text("""
                    SELECT COALESCE(sa.broker_account_name, sa.name) AS broker_account_name,
                           COALESCE(followers.follower_account_names, ARRAY[]::text[]) AS follower_account_names
                    FROM live_strategies ls
                    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                    LEFT JOIN LATERAL (
                        SELECT array_agg(DISTINCT pfa.account_name) AS follower_account_names
                        FROM prop_farm_accounts pfa
                        WHERE pfa.sim_account_id = sa.id
                          AND pfa.account_name IS NOT NULL
                          AND pfa.status IN (
                              'eval', 'eval_passed', 'pa_pending',
                              'pa_active', 'funded', 'payout_received'
                          )
                    ) followers ON TRUE
                    WHERE ls.id = :strategy_id
                """),
                {"strategy_id": strategy_id},
            ).fetchone()
            if row is None:
                raise TargetResolutionError(
                    f"strategy_id={strategy_id} resolved to no live_strategies row"
                )
            if row.broker_account_name:
                resolved_brokers.append(row.broker_account_name)
            resolved_followers.extend(list(row.follower_account_names or []))

        if sim_account_id is not None:
            row = db.execute(
                text("""
                    SELECT COALESCE(sa.broker_account_name, sa.name) AS broker_account_name,
                           COALESCE(followers.follower_account_names, ARRAY[]::text[]) AS follower_account_names
                    FROM sim_accounts sa
                    LEFT JOIN LATERAL (
                        SELECT array_agg(DISTINCT pfa.account_name) AS follower_account_names
                        FROM prop_farm_accounts pfa
                        WHERE pfa.sim_account_id = sa.id
                          AND pfa.account_name IS NOT NULL
                          AND pfa.status IN (
                              'eval', 'eval_passed', 'pa_pending',
                              'pa_active', 'funded', 'payout_received'
                          )
                    ) followers ON TRUE
                    WHERE sa.id = :sim_account_id
                """),
                {"sim_account_id": sim_account_id},
            ).fetchone()
            if row is None:
                raise TargetResolutionError(
                    f"sim_account_id={sim_account_id} resolved to no sim_accounts row"
                )
            if row.broker_account_name:
                resolved_brokers.append(row.broker_account_name)
            resolved_followers.extend(list(row.follower_account_names or []))

    return {
        "broker_account_names": _dedupe(resolved_brokers),
        "follower_account_names": _dedupe(resolved_followers),
    }


async def fetch_crosstrade_accounts() -> list[dict]:
    """Fetch CrossTrade accounts with the low-level client that raises on error."""
    client = CrossTradeClient(CrossTradeAuth())
    try:
        return await client.get_accounts()
    finally:
        await client.close()


async def run_validation(
    broker_names: list[str],
    follower_names: list[str],
    fetch_accounts: Callable[[], Awaitable[list[dict]]],
) -> int:
    """Validate all expected names against CrossTrade /accounts."""
    try:
        accounts = await fetch_accounts()
    except Exception as e:
        print(f"[FAIL] could not verify: CrossTrade /accounts unavailable ({e})")
        return 2

    if not isinstance(accounts, list):
        print("[FAIL] could not verify: CrossTrade /accounts returned invalid shape")
        return 2
    if not accounts:
        print("[FAIL] could not verify: CrossTrade /accounts returned empty")
        return 2

    actual_names = {
        account.get("name")
        for account in accounts
        if isinstance(account, dict) and account.get("name")
    }
    if not actual_names:
        print("[FAIL] could not verify: CrossTrade /accounts returned no account names")
        return 2

    ok = True
    for name in broker_names:
        ok = verify_membership("broker_account_name", name, actual_names) and ok
    for name in follower_names:
        ok = verify_membership("follower_account_name", name, actual_names) and ok

    if ok:
        print("[OK] all deploy account names verified against CrossTrade /accounts")
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fail-closed CrossTrade account-name validation before live deploy."
    )
    parser.add_argument(
        "--strategy-id",
        type=int,
        help="Resolve account names from live_strategies.id",
    )
    parser.add_argument(
        "--sim-account-id",
        type=int,
        help="Resolve account names from sim_accounts.id",
    )
    parser.add_argument(
        "--broker-account-name",
        action="append",
        default=[],
        help="Explicit sim-master broker account name to verify; repeatable",
    )
    parser.add_argument(
        "--follower-account-name",
        action="append",
        default=[],
        help="Explicit copy-trade follower account name to verify; repeatable",
    )
    return parser


async def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    has_resolution_source = (
        args.strategy_id is not None
        or args.sim_account_id is not None
        or bool(args.broker_account_name)
        or bool(args.follower_account_name)
    )
    if not has_resolution_source:
        parser.print_usage()
        print("[FAIL] could not verify: provide at least one account resolution source")
        return 2

    try:
        targets = resolve_targets(
            strategy_id=args.strategy_id,
            sim_account_id=args.sim_account_id,
            broker_account_names=args.broker_account_name,
            follower_account_names=args.follower_account_name,
        )
    except TargetResolutionError as e:
        print(f"[FAIL] could not verify: {e}")
        return 2

    if not targets["broker_account_names"] and not targets["follower_account_names"]:
        print("[FAIL] could not verify: no account names resolved")
        return 2

    return await run_validation(
        targets["broker_account_names"],
        targets["follower_account_names"],
        fetch_crosstrade_accounts,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
