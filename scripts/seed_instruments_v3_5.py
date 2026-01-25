#!/usr/bin/env python3
"""
Ralph V3.5 - Seed New Instruments
Run by: Dev 1 (Alpha)
Branch: feature/3.5-alpha-engine

Adds 15 new instruments with proper tick sizes, fees, and family assignments.
"""

from sqlalchemy import create_engine, text
import os
import sys

DB_URL = f"postgresql://ralph:{os.environ.get('POSTGRES_PASSWORD', 'ralph')}@localhost:5432/ralph"

# New instruments to add
# (symbol, tick_size, tick_value, point_value, fee, family, description)
NEW_INSTRUMENTS = [
    # Metals
    ("SI", 0.005, 25.0, 5000.0, 1.77, "metals", "Silver Futures"),
    ("SIL", 0.001, 5.0, 1000.0, 0.67, "metals", "Micro Silver"),
    ("HG", 0.0005, 12.5, 25000.0, 1.77, "metals", "Copper Futures"),
    ("PL", 0.10, 5.0, 50.0, 1.77, "metals", "Platinum Futures"),
    # Energy
    ("NG", 0.001, 10.0, 10000.0, 1.77, "energy", "Natural Gas"),
    ("MNG", 0.001, 1.0, 1000.0, 0.67, "energy", "Micro Natural Gas"),
    ("QM", 0.025, 12.5, 500.0, 1.55, "energy", "E-Mini Crude Oil"),
    # Indices
    ("RTY", 0.10, 5.0, 50.0, 1.55, "indices", "Russell 2000"),
    ("M2K", 0.10, 0.5, 5.0, 0.52, "indices", "Micro Russell 2000"),
    # Currencies
    ("6C", 0.00005, 5.0, 100000.0, 1.77, "currencies", "Canadian Dollar"),
    ("6A", 0.0001, 10.0, 100000.0, 1.77, "currencies", "Australian Dollar"),
    ("M6A", 0.0001, 1.0, 10000.0, 0.67, "currencies", "Micro Australian Dollar"),
    # Rates
    ("ZF", 0.0078125, 7.8125, 1000.0, 1.55, "rates", "5-Year Treasury Note"),
    ("ZT", 0.0078125, 15.625, 2000.0, 1.55, "rates", "2-Year Treasury Note"),
    ("SR3", 0.0025, 6.25, 2500.0, 1.55, "rates", "3-Month SOFR"),
]


def main():
    print("Ralph V3.5 - Seeding New Instruments")
    print("=" * 50)

    engine = create_engine(DB_URL)
    added = 0
    skipped = 0

    with engine.begin() as conn:
        for (
            sym,
            tick_size,
            tick_value,
            point_value,
            fee,
            family,
            desc,
        ) in NEW_INSTRUMENTS:
            inst_id = f"{sym}.v.0"

            # Check if exists
            result = conn.execute(
                text("SELECT id FROM instruments WHERE id = :id"), {"id": inst_id}
            )
            if result.fetchone():
                print(f"  {sym}: Already exists, skipping")
                skipped += 1
                continue

            conn.execute(
                text("""
                INSERT INTO instruments (
                    id, symbol, tick_size, tick_value, point_value, 
                    fee, slippage_ticks, slippage_pessimistic_ticks,
                    family, description, active
                ) VALUES (
                    :id, :symbol, :tick_size, :tick_value, :point_value,
                    :fee, 2, 4, :family, :desc, true
                )
            """),
                {
                    "id": inst_id,
                    "symbol": sym,
                    "tick_size": tick_size,
                    "tick_value": tick_value,
                    "point_value": point_value,
                    "fee": fee,
                    "family": family,
                    "desc": desc,
                },
            )
            print(f"  {sym}: Added to {family} family")
            added += 1

    print()
    print(f"Added: {added}, Skipped: {skipped}")
    print("Done! Restart coordinator to pick up new instruments.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)
