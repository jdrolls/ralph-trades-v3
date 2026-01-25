#!/usr/bin/env python3
"""
Ralph V3.5 Alpha - Complete Migration Runner
Run by: Dev 1 (Alpha)
Branch: feature/3.5-alpha-engine

This script runs all V3.5 Alpha migrations in the correct order:
1. Apply SQL schema changes (family columns, tables, indexes)
2. Seed new instruments
3. Seed new strategies (placeholder - needs DB seeder)
4. Verify migration success

Usage:
    python scripts/run_v3_5_alpha_migration.py

Prerequisites:
    - PostgreSQL running with Ralph database
    - POSTGRES_PASSWORD environment variable set (or defaults to 'ralph')
"""

import os
import sys
import subprocess
from pathlib import Path

# Add engine to path for imports
ENGINE_DIR = Path(__file__).parent.parent / "engine"
sys.path.insert(0, str(ENGINE_DIR))

DB_HOST = os.environ.get("POSTGRES_HOST", "localhost")
DB_USER = os.environ.get("POSTGRES_USER", "ralph")
DB_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "ralph")
DB_NAME = os.environ.get("POSTGRES_DB", "ralph")

SCRIPTS_DIR = Path(__file__).parent


def run_sql_migration():
    """Apply the SQL schema migration."""
    sql_file = SCRIPTS_DIR / "migrate_v3_5_alpha.sql"

    if not sql_file.exists():
        print(f"ERROR: Migration file not found: {sql_file}")
        return False

    print("=" * 60)
    print("Step 1: Applying SQL schema migration...")
    print("=" * 60)

    env = os.environ.copy()
    env["PGPASSWORD"] = DB_PASSWORD

    result = subprocess.run(
        ["psql", "-h", DB_HOST, "-U", DB_USER, "-d", DB_NAME, "-f", str(sql_file)],
        env=env,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        print(f"ERROR: SQL migration failed:\n{result.stderr}")
        return False

    print(result.stdout)
    print("SQL schema migration applied successfully!")
    return True


def seed_instruments():
    """Seed new instruments into the database."""
    seed_script = SCRIPTS_DIR / "seed_instruments_v3_5.py"

    if not seed_script.exists():
        print(f"WARNING: Seed script not found: {seed_script}")
        return True  # Not fatal

    print("\n" + "=" * 60)
    print("Step 2: Seeding new instruments...")
    print("=" * 60)

    result = subprocess.run(
        [sys.executable, str(seed_script)],
        cwd=str(ENGINE_DIR),
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        print(f"ERROR: Instrument seeding failed:\n{result.stderr}")
        return False

    print(result.stdout)
    return True


def seed_strategies():
    """Seed new strategies into the database."""
    print("\n" + "=" * 60)
    print("Step 3: Seeding new strategies...")
    print("=" * 60)

    # The new strategies (keltner, bb_squeeze, stoch_pop, session_mom) need to be
    # added to the strategy_types table. This is typically done through the API
    # or a seed script. For now, we'll create the SQL inline.

    try:
        from sqlalchemy import create_engine, text

        db_url = f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:5432/{DB_NAME}"
        engine = create_engine(db_url)

        new_strategies = [
            (
                "keltner",
                "volatility_breakout",
                '{"ema_period": {"min": 10, "max": 30}, "atr_period": {"min": 7, "max": 21}, "band_mult": {"min": 1.0, "max": 3.0}, "tp_ticks": {"min": 4, "max": 200}, "sl_ticks": {"min": 4, "max": 100}}',
            ),
            (
                "bb_squeeze",
                "volatility_contraction",
                '{"bb_period": {"min": 10, "max": 30}, "bb_std": {"min": 1.5, "max": 2.5}, "squeeze_threshold": {"min": 0.01, "max": 0.05}, "tp_ticks": {"min": 4, "max": 200}, "sl_ticks": {"min": 4, "max": 100}}',
            ),
            (
                "stoch_pop",
                "momentum",
                '{"k_period": {"min": 5, "max": 21}, "d_smooth": {"min": 2, "max": 5}, "overbought": {"min": 75, "max": 90}, "trend_ema": {"min": 20, "max": 50}, "tp_ticks": {"min": 4, "max": 200}, "sl_ticks": {"min": 4, "max": 100}}',
            ),
            (
                "session_mom",
                "time_based",
                '{"asian_start": {"min": 21, "max": 23}, "london_start": {"min": 2, "max": 4}, "entry_window_min": {"min": 30, "max": 90}, "tp_ticks": {"min": 4, "max": 200}, "sl_ticks": {"min": 4, "max": 100}}',
            ),
        ]

        with engine.begin() as conn:
            for name, category, param_schema in new_strategies:
                # Check if exists
                result = conn.execute(
                    text("SELECT id FROM strategy_types WHERE id = :id"), {"id": name}
                )
                if result.fetchone():
                    print(f"  {name}: Already exists, skipping")
                    continue

                conn.execute(
                    text("""
                    INSERT INTO strategy_types (id, name, category, param_schema, active)
                    VALUES (:id, :name, :category, :param_schema::jsonb, true)
                """),
                    {
                        "id": name,
                        "name": name.replace("_", " ").title(),
                        "category": category,
                        "param_schema": param_schema,
                    },
                )
                print(f"  {name}: Added to strategy_types")

        print("Strategy seeding completed!")
        return True

    except Exception as e:
        print(f"ERROR: Strategy seeding failed: {e}")
        return False


def verify_migration():
    """Verify migration was successful."""
    print("\n" + "=" * 60)
    print("Step 4: Verifying migration...")
    print("=" * 60)

    try:
        from sqlalchemy import create_engine, text

        db_url = f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:5432/{DB_NAME}"
        engine = create_engine(db_url)

        with engine.connect() as conn:
            # Check family column exists
            result = conn.execute(
                text("""
                SELECT column_name FROM information_schema.columns 
                WHERE table_name = 'instruments' AND column_name = 'family'
            """)
            )
            if not result.fetchone():
                print("ERROR: family column not found in instruments table")
                return False
            print("  ✓ family column exists in instruments")

            # Check family_stats table
            result = conn.execute(
                text("""
                SELECT COUNT(*) FROM family_stats
            """)
            )
            count = result.scalar()
            print(f"  ✓ family_stats table has {count} entries")

            # Check new strategies
            result = conn.execute(
                text("""
                SELECT COUNT(*) FROM strategy_types WHERE id IN ('keltner', 'bb_squeeze', 'stoch_pop', 'session_mom')
            """)
            )
            count = result.scalar()
            print(f"  ✓ {count}/4 new strategies in database")

            # Check robustness columns
            result = conn.execute(
                text("""
                SELECT column_name FROM information_schema.columns 
                WHERE table_name = 'winners' AND column_name = 'robustness_validated'
            """)
            )
            if result.fetchone():
                print("  ✓ robustness_validated column exists in winners")
            else:
                print("  ⚠ robustness_validated column not found (may need migration)")

        print("\nMigration verification completed!")
        return True

    except Exception as e:
        print(f"ERROR: Verification failed: {e}")
        return False


def main():
    print("=" * 60)
    print("Ralph V3.5 Alpha Migration Runner")
    print("=" * 60)
    print(f"Database: {DB_USER}@{DB_HOST}/{DB_NAME}")
    print()

    success = True

    # Step 1: SQL migration
    if not run_sql_migration():
        print("\nSQL migration failed. Aborting.")
        sys.exit(1)

    # Step 2: Seed instruments
    if not seed_instruments():
        success = False

    # Step 3: Seed strategies
    if not seed_strategies():
        success = False

    # Step 4: Verify
    if not verify_migration():
        success = False

    print("\n" + "=" * 60)
    if success:
        print("V3.5 ALPHA MIGRATION COMPLETED SUCCESSFULLY!")
    else:
        print("V3.5 ALPHA MIGRATION COMPLETED WITH WARNINGS")
    print("=" * 60)
    print("\nNext steps:")
    print("  1. Restart the engine: systemctl restart ralph-engine")
    print("  2. Clear old backtest data (optional): python scripts/clear_v3_4_data.py")
    print("  3. Monitor: tail -f /var/log/ralph/engine.log")


if __name__ == "__main__":
    main()
