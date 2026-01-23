#!/usr/bin/env python3
"""
Reset the Ralph V3 Database.
Clears runs, winners, learning state, and ensures schema is up to date.
"""

import sys
from pathlib import Path

# Add parent to path
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from src.database.connection import get_db, sync_engine, Base
from src.database.models import (
    Run,
    Winner,
    BanditWeight,
    OptimizerState,
    SpaceExhaustion,
    RegimeHistory,
    GlobalStat,
)
from sqlalchemy import text


def reset_db():
    print("Resetting database...")

    # 1. Re-create tables (ensures new GlobalStat table exists)
    print("Updating schema...")
    Base.metadata.create_all(bind=sync_engine)

    with get_db() as db:
        # 2. Delete data
        print("Deleting Runs...")
        db.query(Run).delete()
        print("Deleting Winners...")
        db.query(Winner).delete()
        print("Deleting Bandit Weights...")
        db.query(BanditWeight).delete()
        print("Deleting Optimizer State...")
        db.query(OptimizerState).delete()
        print("Deleting Space Exhaustion...")
        db.query(SpaceExhaustion).delete()
        print("Deleting Regime History...")
        db.query(RegimeHistory).delete()
        print("Deleting Global Stats...")
        db.query(GlobalStat).delete()

        # Reset GlobalStat counter
        print("Initializing Global Trial Counter...")
        stat = GlobalStat(key="total_trials", value_int=0)
        db.add(stat)

        db.commit()

    print("Database reset complete.")


if __name__ == "__main__":
    reset_db()
