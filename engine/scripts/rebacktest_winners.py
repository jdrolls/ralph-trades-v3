#!/usr/bin/env python3
"""
Re-backtest all winners and save individual trades as #1704 artifacts.

This script:
1. Loads all winners from the database
2. Re-runs each backtest with current parameters
3. Publishes gzip-json trade artifacts and strips trades out of raw_results
4. Can be run with --limit to test on a few winners first

Usage:
    python rebacktest_winners.py --limit 5  # Test with 5 winners
    python rebacktest_winners.py            # Run all winners
    python rebacktest_winners.py --winner-id <uuid>  # Single winner
"""

import os
import sys
import json
import argparse
from pathlib import Path
from datetime import datetime, date, timedelta

# Add parent to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pandas as pd
import structlog
from sqlalchemy import text

from database.connection import get_db, sync_engine as engine
from database.models import Run, Winner
from backtest.vectorized import VectorizedBacktester
from core.apex import ApexPhaseSimulator
from data.loader import DataLoader
from strategies import get_strategy

log = structlog.get_logger()

# Minimum calendar-day span the loaded price data must cover before we will
# re-backtest a winner and OVERWRITE its stored trades (issue #822). A
# `--winner-id` run on ralph-discovery once read a 2-day live-stub parquet
# (2,815 rows, ~2 days) instead of the stitched full history and wrote a junk
# 311-trade run over runs.raw_results. Overridable via env for tests / genuinely
# thin instruments. A real stitched history spans many months.
MIN_COVERAGE_DAYS = int(os.environ.get("REBACKTEST_MIN_COVERAGE_DAYS", "30"))


def _loaded_coverage_days(df) -> "int | None":
    """Calendar-day span of a loaded price frame, or None if unmeasurable.

    The backtester (backtest/vectorized.py) treats ``df.index`` as the time
    axis, so the DatetimeIndex span IS the coverage. Falls back to a
    datetime-like column if the index is not datetime-coercible. Returns None
    when neither yields a valid span — an unmeasurable frame is not positive
    evidence of a short cache, so the caller must NOT block on None (fail-open
    on measurement, fail-closed only on a confirmed short span).
    """
    idx = df.index
    if isinstance(idx, pd.DatetimeIndex):
        valid = idx[idx.notna()]
        if len(valid) >= 2:
            return int((valid.max() - valid.min()).days)
    elif not pd.api.types.is_numeric_dtype(idx):
        # Object/datetime-like (non-numeric) index: safe to coerce. We deliberately
        # do NOT coerce a numeric/RangeIndex — pd.to_datetime([0,1,2]) reads ints as
        # epoch-nanoseconds (a ~0-day span) and would fail-CLOSED on a real frame
        # that merely lacks a datetime index. Numeric index -> fall to the column.
        try:
            cidx = pd.to_datetime(idx, errors="coerce")
            cidx = cidx[cidx.notna()]
            if len(cidx) >= 2:
                return int((cidx.max() - cidx.min()).days)
        except (TypeError, ValueError):
            pass
    for col in ("timestamp", "time", "datetime", "Time", "Timestamp", "Datetime"):
        if col in getattr(df, "columns", []):
            try:
                s = pd.to_datetime(df[col], errors="coerce").dropna()
                if len(s) >= 2:
                    return int((s.max() - s.min()).days)
            except (TypeError, ValueError):
                pass
    return None


def get_strategy_module(strategy_type_id: str):
    """Resolve a strategy instance via the canonical registry.

    Delegates to ``strategies.get_strategy`` (STRATEGY_REGISTRY) — the exact same
    loader the discovery engine uses (``src/main.py``) — so this re-validation
    tool always stays in sync with the live strategy set. Previously this was a
    hand-rolled if/elif chain that drifted out of sync (issue #855): it imported
    the non-existent ``TrendStrategy`` and had no case for ``micro_scalp`` (and
    other newer types), causing every winner to fail re-backtest.

    Returns the strategy instance, or ``None`` if the type is unknown (mirrors the
    previous contract so downstream ``strategy_not_found`` handling is unchanged).
    """
    try:
        return get_strategy(strategy_type_id)
    except ValueError as e:
        log.warning(
            "unknown_strategy_type", strategy_type_id=strategy_type_id, error=str(e)
        )
        return None


def run_backtest_for_winner(
    winner_id: str,
    run_id: str,
    strategy_type_id: str,
    instrument_id: str,
    parameters: dict,
    data_loader: DataLoader,
) -> dict | None:
    """Run backtest and return trades array."""

    # Get instrument symbol
    symbol = instrument_id.replace(".v.0", "")

    # Load data
    df = data_loader.get_data(symbol)
    if df.empty:
        log.warning("no_data", symbol=symbol)
        return None

    # Coverage guard (issue #822): refuse to score/write when the loaded cache
    # covers too few days. A `--winner-id` run once loaded a 2-day live-stub
    # parquet instead of the stitched full history and OVERWROTE runs.raw_results
    # with a junk short run. Bail BEFORE any signal/backtest so the caller's
    # `None` return skips the DB write. Fail-open on an unmeasurable span (None),
    # fail-closed only on a confirmed span shorter than MIN_COVERAGE_DAYS.
    coverage_days = _loaded_coverage_days(df)
    if coverage_days is not None and coverage_days < MIN_COVERAGE_DAYS:
        log.error(
            "insufficient_cache_coverage",
            symbol=symbol,
            winner_id=str(winner_id)[:8],
            coverage_days=coverage_days,
            n_bars=int(len(df)),
            min_required_days=MIN_COVERAGE_DAYS,
            action="skipped_no_write",
        )
        return None

    # Get instrument config
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(symbol, {})
    if apex_cfg:
        config = {
            "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
            "point_value": apex_cfg["point_value"],
            "fee": apex_cfg["fee"],
        }
    else:
        log.warning("unknown_instrument_using_defaults", symbol=symbol)
        config = {"tick_size": 0.25, "point_value": 50.0, "fee": 1.55}

    # Get strategy module
    strategy = get_strategy_module(strategy_type_id)
    if strategy is None:
        log.warning("strategy_not_found", strategy_type_id=strategy_type_id)
        return None

    # Generate signals
    try:
        signals = strategy.generate_signals(df, parameters)
    except Exception as e:
        log.error("signal_generation_failed", error=str(e), winner_id=winner_id)
        return None

    # Setup TP/SL in price units
    tp_ticks = parameters.get("tp_ticks", 40)
    sl_ticks = parameters.get("sl_ticks", 20)
    tp_price = tp_ticks * config["tick_size"]
    sl_price = sl_ticks * config["tick_size"]

    # Run backtest
    bt = VectorizedBacktester(config)
    try:
        trades_df = bt.run(df, signals, tp_price, sl_price)
    except Exception as e:
        log.error("backtest_failed", error=str(e), winner_id=winner_id)
        return None

    if trades_df.empty:
        log.warning("no_trades_generated", winner_id=winner_id)
        return []

    # Convert trades to list of dicts
    trades_list = trades_df.to_dict(orient="records")
    for trade in trades_list:
        for key, val in trade.items():
            if hasattr(val, "isoformat"):  # pd.Timestamp
                trade[key] = val.isoformat()
            elif hasattr(val, "item"):  # numpy scalar
                trade[key] = val.item()

    return trades_list


def update_raw_results_with_trades(run_id: str, trades: list):
    """Publish a durable trade artifact and strip trades out of raw_results (#1704)."""
    from database.trade_artifacts import encode_trades, strip_trades_from_raw_results

    encoded = encode_trades(list(trades))
    with engine.connect() as conn:
        result = conn.execute(
            text("SELECT raw_results FROM runs WHERE id = :run_id"), {"run_id": run_id}
        )
        row = result.fetchone()

        if row is None:
            log.error("run_not_found", run_id=run_id)
            return False

        raw_results = row[0] if row[0] else {}
        if isinstance(raw_results, str):
            raw_results = json.loads(raw_results)
        cleaned = strip_trades_from_raw_results(raw_results, encoded)

        conn.execute(
            text(
                """
                INSERT INTO run_trade_artifacts (
                    run_id, schema_version, codec, checksum_sha256,
                    byte_size, trade_count, payload, source
                ) VALUES (
                    :run_id, :schema_version, :codec, :checksum,
                    :byte_size, :trade_count, :payload, 'rebacktest'
                )
                ON CONFLICT (run_id) DO UPDATE SET
                    schema_version = EXCLUDED.schema_version,
                    codec = EXCLUDED.codec,
                    checksum_sha256 = EXCLUDED.checksum_sha256,
                    byte_size = EXCLUDED.byte_size,
                    trade_count = EXCLUDED.trade_count,
                    payload = EXCLUDED.payload,
                    source = EXCLUDED.source,
                    published_at = now()
                """
            ),
            {
                "run_id": run_id,
                "schema_version": encoded.schema_version,
                "codec": encoded.codec,
                "checksum": encoded.checksum_sha256,
                "byte_size": encoded.byte_size,
                "trade_count": encoded.trade_count,
                "payload": encoded.payload,
            },
        )
        conn.execute(
            text("UPDATE runs SET raw_results = CAST(:raw_results AS jsonb) WHERE id = :run_id"),
            {"run_id": run_id, "raw_results": json.dumps(cleaned)},
        )
        conn.commit()

    return True


def main():
    parser = argparse.ArgumentParser(description="Re-backtest winners and save trades")
    parser.add_argument(
        "--limit", type=int, default=None, help="Limit number of winners to process"
    )
    parser.add_argument(
        "--winner-id", type=str, default=None, help="Process single winner by ID"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Don't update database, just show what would be done",
    )
    args = parser.parse_args()

    log.info(
        "starting_rebacktest",
        limit=args.limit,
        winner_id=args.winner_id,
        dry_run=args.dry_run,
    )

    # Initialize data loader
    data_loader = DataLoader()

    # Get winners to process
    with engine.connect() as conn:
        if args.winner_id:
            query = """
                SELECT w.id, w.run_id, w.strategy_type_id, w.instrument_id, r.parameters, w.name
                FROM winners w
                JOIN runs r ON r.id = w.run_id
                WHERE w.id = :winner_id
            """
            result = conn.execute(text(query), {"winner_id": args.winner_id})
        else:
            # Get winners that don't have trades yet (or all if limit specified)
            query = """
                SELECT w.id, w.run_id, w.strategy_type_id, w.instrument_id, r.parameters, w.name
                FROM winners w
                JOIN runs r ON r.id = w.run_id
                WHERE (r.raw_results->'trades' IS NULL OR jsonb_array_length(COALESCE(r.raw_results->'trades', '[]'::jsonb)) = 0)
                ORDER BY w.created_at DESC
            """
            if args.limit:
                query += f" LIMIT {args.limit}"
            result = conn.execute(text(query))

        winners = result.fetchall()

    log.info("winners_to_process", count=len(winners))

    if len(winners) == 0:
        log.info("no_winners_to_process")
        return

    # Process each winner
    success_count = 0
    error_count = 0

    for i, (
        winner_id,
        run_id,
        strategy_type_id,
        instrument_id,
        parameters,
        name,
    ) in enumerate(winners):
        log.info(
            "processing_winner",
            index=i + 1,
            total=len(winners),
            name=name,
            winner_id=str(winner_id)[:8],
            strategy=strategy_type_id,
            instrument=instrument_id,
        )

        try:
            trades = run_backtest_for_winner(
                str(winner_id),
                str(run_id),
                strategy_type_id,
                instrument_id,
                parameters,
                data_loader,
            )

            if trades is None:
                log.warning("backtest_returned_none", winner_id=str(winner_id)[:8])
                error_count += 1
                continue

            log.info(
                "trades_generated", count=len(trades), winner_id=str(winner_id)[:8]
            )

            if not args.dry_run:
                if update_raw_results_with_trades(str(run_id), trades):
                    success_count += 1
                    log.info(
                        "raw_results_updated",
                        winner_id=str(winner_id)[:8],
                        trades=len(trades),
                    )
                else:
                    error_count += 1
            else:
                success_count += 1
                log.info(
                    "dry_run_would_update",
                    winner_id=str(winner_id)[:8],
                    trades=len(trades),
                )

        except Exception as e:
            log.error(
                "winner_processing_failed", winner_id=str(winner_id)[:8], error=str(e)
            )
            error_count += 1

    log.info(
        "rebacktest_complete",
        total=len(winners),
        success=success_count,
        errors=error_count,
    )


if __name__ == "__main__":
    main()
