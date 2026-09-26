#!/usr/bin/env python3
"""Read-only, fail-closed probes used by the autodeploy safety gate."""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
from pathlib import Path
from typing import Any, Callable


TIMEOUT_SECONDS = 40


def _prepare_engine_path() -> Path:
    engine_dir = Path(__file__).resolve().parent.parent / "engine"
    os.chdir(engine_dir)
    if str(engine_dir) not in sys.path:
        sys.path.insert(0, str(engine_dir))
    return engine_dir


def _valid_account(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _nonflat(position: Any) -> bool:
    if isinstance(position, dict):
        account = position.get("account")
        qty = position.get("quantity")
        market_position = position.get("marketPosition")
    else:
        account = getattr(position, "account_name", None)
        qty = getattr(position, "net_pos", None)
        market_position = "long" if isinstance(qty, (int, float)) and qty > 0 else "short"
    if not _valid_account(account):
        raise ValueError("CrossTrade position lacks account attribution")
    if isinstance(qty, bool):
        raise ValueError("CrossTrade position has invalid quantity")
    try:
        value = float(qty)
    except (TypeError, ValueError):
        raise ValueError("CrossTrade position has invalid quantity") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError("CrossTrade position has invalid quantity")
    if not isinstance(market_position, str) or market_position.lower() not in {
        "long", "short", "flat"
    }:
        raise ValueError("CrossTrade position has invalid market direction")
    if value > 0 and market_position.lower() == "flat":
        raise ValueError("CrossTrade position quantity conflicts with direction")
    return value > 0 and market_position.lower() != "flat"


async def _broker_probe(kind: str, *, components=None) -> int:
    if components is None:
        from src.crosstrade.auth import CrossTradeAuth
        from src.crosstrade.client import CrossTradeClient
        from src.crosstrade.trading import CrossTradeTrader

        components = (CrossTradeAuth, CrossTradeClient, CrossTradeTrader)
    auth_cls, client_cls, trader_cls = components
    auth = auth_cls()
    client = client_cls(auth)
    trader = trader_cls(client)
    try:
        async def read() -> int:
            if kind == "ct-flat":
                positions = await trader.get_positions(raise_on_degraded=True)
                if not isinstance(positions, list):
                    raise ValueError("CrossTrade positions response is not a list")
                return sum(1 for position in positions if _nonflat(position))
            orders = await trader.get_orders(raise_on_degraded=True)
            if not isinstance(orders, list):
                raise ValueError("CrossTrade orders response is not a list")
            for order in orders:
                if not isinstance(order, dict) or not _valid_account(order.get("account")):
                    raise ValueError("CrossTrade order lacks valid account attribution")
            return len(orders)

        return await asyncio.wait_for(read(), timeout=TIMEOUT_SECONDS)
    finally:
        await client.close()


def _db_probe(*, connection_module=None, settings=None) -> int:
    if settings is None:
        from src.config import get_settings
        settings = get_settings()
    if connection_module is None:
        from sqlalchemy import text
        from sqlalchemy.engine import make_url
        from src.database import connection as connection_module
    else:
        from sqlalchemy import text
        from sqlalchemy.engine import make_url

    configured = make_url(settings.database_url)
    expected_port = configured.port or 5432
    if configured.database != "ralph":
        raise ValueError("configured application database is not ralph")
    with connection_module.sync_engine.connect() as conn:
        tx = conn.begin()
        try:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            identity = conn.execute(text("SELECT current_database(), inet_server_port()")).one()
            database, port = identity[0], identity[1]
            if database != "ralph" or port != expected_port:
                raise ValueError(
                    f"database identity mismatch: database={database!r}, port={port!r}"
                )
            result = conn.execute(text(
                "SELECT count(*) FROM live_positions WHERE closed_at IS NULL"
            )).scalar_one()
            if isinstance(result, bool) or not isinstance(result, int) or result < 0:
                raise ValueError("database returned an invalid open-position count")
            print(f"database identity: database={database} port={port}", file=sys.stderr)
            return result
        finally:
            tx.rollback()


def run_probe(command: str, *, broker_probe: Callable[..., Any] = _broker_probe,
              db_probe: Callable[..., int] = _db_probe) -> str:
    if command == "db-open-positions":
        return str(db_probe())
    count = asyncio.run(broker_probe(command))
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("probe returned an invalid count")
    if command == "ct-flat":
        if count:
            raise RuntimeError(f"CrossTrade reports {count} nonflat position(s)")
        return "FLAT"
    return str(count)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("db-open-positions", "ct-flat", "working-orders"))
    args = parser.parse_args(argv)
    try:
        _prepare_engine_path()
        output = run_probe(args.command)
    except Exception as exc:
        # Upstream errors can echo request bodies or configured values. Keep the
        # diagnostic useful without allowing credentials into the command output.
        print(f"autodeploy flat probe failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
