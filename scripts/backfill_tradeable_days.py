#!/usr/bin/env python3
"""
Ralph V3.5 - Backfill Tradeable Days

Calculates tradeable_days_in_backtest and trades_per_tradeable_day
for existing runs that don't have these values.

Also recalculates phase scores using the new frequency-aware formulas.

Run by: Dev 2 (Bravo)
Branch: feature/3.5-bravo-scoring
"""

import os
import sys
from datetime import date
from pathlib import Path

# Add parent to path
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Import trading calendar from engine
from src.utils.trading_calendar import count_trading_days

# Database connection
DB_URL = f"postgresql://ralph:{os.environ.get('POSTGRES_PASSWORD', 'ralph')}@localhost:5432/ralph"


def backfill_tradeable_days(batch_size: int = 1000, max_batches: int = 100) -> dict:
    """
    Backfill tradeable_days_in_backtest and trades_per_tradeable_day for existing runs.

    Args:
        batch_size: Number of runs to process per batch
        max_batches: Maximum number of batches to process

    Returns:
        Dict with stats about the backfill
    """
    engine = create_engine(DB_URL)

    total_processed = 0
    total_updated = 0

    with engine.begin() as conn:
        for batch_num in range(max_batches):
            # Get runs needing update
            result = conn.execute(
                text("""
                SELECT id, backtest_start, backtest_end, total_trades
                FROM runs
                WHERE tradeable_days_in_backtest IS NULL
                AND backtest_start IS NOT NULL
                AND backtest_end IS NOT NULL
                LIMIT :batch_size
            """),
                {"batch_size": batch_size},
            )

            rows = result.fetchall()
            if not rows:
                break

            for run_id, start, end, trades in rows:
                # Calculate tradeable days
                tradeable = count_trading_days(start, end)

                # Calculate frequency
                freq = trades / tradeable if tradeable > 0 and trades else 0.0

                # Update the run
                conn.execute(
                    text("""
                    UPDATE runs 
                    SET tradeable_days_in_backtest = :tradeable,
                        trades_per_tradeable_day = :freq
                    WHERE id = :id
                """),
                    {"id": run_id, "tradeable": tradeable, "freq": freq},
                )

                total_updated += 1

            total_processed += len(rows)
            print(
                f"Batch {batch_num + 1}: Processed {len(rows)} runs (total: {total_processed})"
            )

    return {
        "total_processed": total_processed,
        "total_updated": total_updated,
    }


def recalculate_phase_scores(batch_size: int = 1000, max_batches: int = 100) -> dict:
    """
    Recalculate phase scores using the new frequency-aware formulas.

    This updates phase1_score, phase2_score, phase3_score, and apex_potential_score
    based on the trades_per_tradeable_day values.

    Args:
        batch_size: Number of runs to process per batch
        max_batches: Maximum number of batches to process

    Returns:
        Dict with stats about the recalculation
    """
    engine = create_engine(DB_URL)

    total_processed = 0
    total_updated = 0

    with engine.begin() as conn:
        # Recalculate phase1_score with frequency awareness
        # Formula: pr90 * 80 + speed_bonus where speed_bonus accounts for frequency
        print("Recalculating phase 1 scores...")
        result = conn.execute(
            text("""
            UPDATE runs SET phase1_score = 
                GREATEST(0, 
                    COALESCE(apex_phase1_pr90, 0) * 80 + 
                    GREATEST(-10, LEAST(20, 
                        30 - (
                            CASE 
                                WHEN trades_per_tradeable_day >= 1.0 THEN COALESCE(apex_phase1_avg_days, 30)
                                WHEN trades_per_tradeable_day > 0 THEN COALESCE(apex_phase1_avg_days, 30) / trades_per_tradeable_day
                                ELSE 90
                            END
                        )
                    ))
                )
            WHERE apex_phase1_pr90 IS NOT NULL
            AND trades_per_tradeable_day IS NOT NULL
            RETURNING id
        """)
        )
        phase1_updated = result.rowcount
        print(f"  Updated {phase1_updated} phase 1 scores")

        # Recalculate phase2_score
        print("Recalculating phase 2 scores...")
        result = conn.execute(
            text("""
            UPDATE runs SET phase2_score = 
                GREATEST(0,
                    COALESCE(apex_phase2_pr90, 0) * 70 + 
                    LEAST(20, COALESCE(apex_phase2_consistency_margin, 0) * 100) +
                    GREATEST(-5, LEAST(10, 
                        (30 - (
                            CASE 
                                WHEN trades_per_tradeable_day >= 1.0 THEN COALESCE(apex_phase2_avg_days, 30)
                                WHEN trades_per_tradeable_day > 0 THEN COALESCE(apex_phase2_avg_days, 30) / trades_per_tradeable_day
                                ELSE 90
                            END
                        )) / 3.0
                    ))
                )
            WHERE apex_phase2_pr90 IS NOT NULL
            AND trades_per_tradeable_day IS NOT NULL
            RETURNING id
        """)
        )
        phase2_updated = result.rowcount
        print(f"  Updated {phase2_updated} phase 2 scores")

        # Recalculate phase3_score
        print("Recalculating phase 3 scores...")
        result = conn.execute(
            text("""
            UPDATE runs SET phase3_score = 
                GREATEST(0,
                    COALESCE(apex_phase3_pr365, 0) * 60 + 
                    LEAST(30, COALESCE(apex_phase3_mini_cycles, 0) * 3) * 
                        CASE WHEN trades_per_tradeable_day < 0.2 THEN 0.5 ELSE 1.0 END +
                    LEAST(10, COALESCE(apex_phase3_consistency_margin, 0) * 50)
                )
            WHERE apex_phase3_pr365 IS NOT NULL
            AND trades_per_tradeable_day IS NOT NULL
            RETURNING id
        """)
        )
        phase3_updated = result.rowcount
        print(f"  Updated {phase3_updated} phase 3 scores")

        # Recalculate apex_potential_score as sum of phase scores
        print("Recalculating apex potential scores...")
        result = conn.execute(
            text("""
            UPDATE runs SET apex_potential_score = 
                COALESCE(phase1_score, 0) + COALESCE(phase2_score, 0) + COALESCE(phase3_score, 0)
            WHERE phase1_score IS NOT NULL
            OR phase2_score IS NOT NULL
            OR phase3_score IS NOT NULL
            RETURNING id
        """)
        )
        potential_updated = result.rowcount
        print(f"  Updated {potential_updated} apex potential scores")

        total_updated = max(
            phase1_updated, phase2_updated, phase3_updated, potential_updated
        )

    return {
        "phase1_updated": phase1_updated,
        "phase2_updated": phase2_updated,
        "phase3_updated": phase3_updated,
        "potential_updated": potential_updated,
    }


def show_frequency_distribution():
    """Show the distribution of trade frequencies in the database."""
    engine = create_engine(DB_URL)

    with engine.connect() as conn:
        result = conn.execute(
            text("""
            SELECT 
                CASE 
                    WHEN trades_per_tradeable_day >= 2.0 THEN 'high_frequency (>=2/day)'
                    WHEN trades_per_tradeable_day >= 1.0 THEN 'daily (1-2/day)'
                    WHEN trades_per_tradeable_day >= 0.5 THEN 'every_other_day (0.5-1/day)'
                    WHEN trades_per_tradeable_day >= 0.2 THEN 'weekly (0.2-0.5/day)'
                    WHEN trades_per_tradeable_day > 0 THEN 'very_low_frequency (<0.2/day)'
                    ELSE 'no_frequency_data'
                END as frequency_category,
                COUNT(*) as run_count,
                ROUND(AVG(phase1_score)::numeric, 1) as avg_phase1,
                ROUND(AVG(phase2_score)::numeric, 1) as avg_phase2,
                ROUND(AVG(phase3_score)::numeric, 1) as avg_phase3,
                ROUND(AVG(apex_potential_score)::numeric, 1) as avg_apex
            FROM runs
            GROUP BY frequency_category
            ORDER BY avg_apex DESC NULLS LAST
        """)
        )

        print("\n" + "=" * 80)
        print("TRADE FREQUENCY DISTRIBUTION")
        print("=" * 80)
        print(
            f"{'Category':<30} {'Count':>8} {'P1':>8} {'P2':>8} {'P3':>8} {'Total':>8}"
        )
        print("-" * 80)

        for row in result:
            cat, count, p1, p2, p3, total = row
            p1 = p1 if p1 else 0
            p2 = p2 if p2 else 0
            p3 = p3 if p3 else 0
            total = total if total else 0
            print(f"{cat:<30} {count:>8} {p1:>8} {p2:>8} {p3:>8} {total:>8}")

        print("=" * 80)


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Backfill tradeable days for Ralph V3.5"
    )
    parser.add_argument("--batch-size", type=int, default=1000, help="Batch size")
    parser.add_argument("--max-batches", type=int, default=100, help="Max batches")
    parser.add_argument(
        "--skip-tradeable", action="store_true", help="Skip tradeable days backfill"
    )
    parser.add_argument(
        "--skip-scores", action="store_true", help="Skip phase score recalculation"
    )
    parser.add_argument(
        "--stats-only", action="store_true", help="Only show frequency distribution"
    )

    args = parser.parse_args()

    if args.stats_only:
        show_frequency_distribution()
        return

    print("=" * 60)
    print("Ralph V3.5 - Backfill Tradeable Days")
    print("=" * 60)

    if not args.skip_tradeable:
        print("\nStep 1: Backfilling tradeable days...")
        result = backfill_tradeable_days(args.batch_size, args.max_batches)
        print(f"  Processed: {result['total_processed']}")
        print(f"  Updated: {result['total_updated']}")

    if not args.skip_scores:
        print("\nStep 2: Recalculating phase scores...")
        result = recalculate_phase_scores(args.batch_size, args.max_batches)
        print(f"  Phase 1: {result['phase1_updated']}")
        print(f"  Phase 2: {result['phase2_updated']}")
        print(f"  Phase 3: {result['phase3_updated']}")
        print(f"  Potential: {result['potential_updated']}")

    print("\nStep 3: Frequency Distribution")
    show_frequency_distribution()

    print("\nBackfill complete!")


if __name__ == "__main__":
    main()
