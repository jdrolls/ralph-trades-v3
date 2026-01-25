#!/usr/bin/env python3
"""
Seed instruments from instruments.json into PostgreSQL database.
"""

import json
import sys
from pathlib import Path

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from src.database.connection import get_db
from src.database.models import Instrument


INSTRUMENTS_JSON = Path.home() / ".config/dora/skills/quant-analysis/instruments.json"


def seed_instruments():
    """Load instruments from JSON and insert into database."""

    if not INSTRUMENTS_JSON.exists():
        print(f"ERROR: instruments.json not found at {INSTRUMENTS_JSON}")
        return

    with open(INSTRUMENTS_JSON) as f:
        instruments = json.load(f)

    with get_db() as db:
        inserted = 0
        updated = 0

        for inst_id, data in instruments.items():
            existing = db.query(Instrument).filter(Instrument.id == inst_id).first()

            if existing:
                # Update existing
                existing.symbol = data["symbol"]
                existing.databento_symbol = data.get(
                    "databento", f"{data['symbol']}.c.0"
                )
                existing.tick_size = data["tick_size"]
                existing.tick_value = data["tick_value"]
                existing.point_value = data["point_value"]
                existing.fee = data["fee"]
                existing.slippage_ticks = data.get("slippage_ticks", 2)
                existing.slippage_pessimistic_ticks = data.get(
                    "slippage_pessimistic_ticks", 4
                )
                existing.default_regime = data.get("regime")
                existing.description = data.get("description")
                updated += 1
            else:
                # Insert new
                instrument = Instrument(
                    id=inst_id,
                    symbol=data["symbol"],
                    databento_symbol=data.get("databento", f"{data['symbol']}.c.0"),
                    tick_size=data["tick_size"],
                    tick_value=data["tick_value"],
                    point_value=data["point_value"],
                    fee=data["fee"],
                    slippage_ticks=data.get("slippage_ticks", 2),
                    slippage_pessimistic_ticks=data.get(
                        "slippage_pessimistic_ticks", 4
                    ),
                    default_regime=data.get("regime"),
                    description=data.get("description"),
                    metadata_=data.get("metadata", {}),
                )
                db.add(instrument)
                inserted += 1

        db.commit()
        print(f"Instruments: {inserted} inserted, {updated} updated")


if __name__ == "__main__":
    seed_instruments()
