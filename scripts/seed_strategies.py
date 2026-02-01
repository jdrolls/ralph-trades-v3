#!/usr/bin/env python3
"""
Seed strategy types from strategy_presets_v2.json into PostgreSQL database.
"""

import json
import sys
from pathlib import Path

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from src.database.connection import get_db
from src.database.models import StrategyType


PRESETS_JSON = (
    Path.home() / ".config/dora/skills/quant-analysis/strategy_presets_v2.json"
)


# Strategy type definitions with parameter schemas
STRATEGY_TYPES = {
    "orb": {
        "name": "Opening Range Breakout",
        "description": "Trade breakouts from the opening range high/low",
        "category": "breakout",
        "parameter_schema": {
            "range_period": {
                "type": "int",
                "min": 5,
                "max": 60,
                "default": 30,
                "description": "Opening range period in bars",
            },
            "tp_ticks": {
                "type": "int",
                "min": 4,
                "max": 200,
                "default": 40,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 4,
                "max": 100,
                "default": 20,
                "description": "Stop loss in ticks",
            },
        },
    },
    "trend": {
        "name": "Trend Crossover",
        "description": "Moving average crossover trend following",
        "category": "trend",
        "parameter_schema": {
            "fast_period": {
                "type": "int",
                "min": 3,
                "max": 20,
                "default": 9,
                "description": "Fast MA period",
            },
            "slow_period": {
                "type": "int",
                "min": 10,
                "max": 50,
                "default": 21,
                "description": "Slow MA period",
            },
            "tp_ticks": {
                "type": "int",
                "min": 4,
                "max": 200,
                "default": 40,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 4,
                "max": 100,
                "default": 20,
                "description": "Stop loss in ticks",
            },
        },
    },
    "mr": {
        "name": "Mean Reversion",
        "description": "Bollinger Band / standard deviation mean reversion",
        "category": "reversion",
        "parameter_schema": {
            "window": {
                "type": "int",
                "min": 5,  # Extended from 10 for shorter lookbacks
                "max": 250,  # Extended from 200 for refinement
                "description": "Lookback period",
            },
            "dev": {
                "type": "float",
                "min": 0.5,  # Extended from 1.0 for tighter bands
                "max": 5.0,  # Extended from 4.0 for refinement
                "description": "Standard deviation multiplier",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 3000,  # Extended from 2000
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 3000,  # Extended from 2000
                "description": "Stop loss in ticks",
            },
            "exit_on_close": {
                "type": "bool",
                "default": False,
                "description": "Exit at session close",
            },
        },
    },
    "donchian": {
        "name": "Donchian Breakout",
        "description": "Donchian channel breakout (Turtle Trading)",
        "category": "breakout",
        "parameter_schema": {
            "period": {
                "type": "int",
                "min": 10,
                "max": 55,
                "default": 20,
                "description": "Channel lookback period",
            },
            "tp_ticks": {
                "type": "int",
                "min": 4,
                "max": 200,
                "default": 40,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 4,
                "max": 100,
                "default": 20,
                "description": "Stop loss in ticks",
            },
        },
    },
    "va": {
        "name": "Value Area Reversion",
        "description": "Rolling mean +/- std deviation reversion strategy",
        "category": "reversion",
        "parameter_schema": {
            "lookback": {
                "type": "int",
                "min": 20,
                "max": 100,
                "default": 50,
                "description": "Lookback period for rolling mean/std",
            },
            "std_mult": {
                "type": "float",
                "min": 1.0,
                "max": 3.0,
                "default": 2.0,
                "description": "Standard deviation multiplier for bands",
            },
            "tp_ticks": {
                "type": "int",
                "min": 4,
                "max": 200,
                "default": 40,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 4,
                "max": 100,
                "default": 20,
                "description": "Stop loss in ticks",
            },
        },
    },
}


def seed_strategy_types():
    """Load strategy types into database."""

    with get_db() as db:
        inserted = 0
        updated = 0

        for type_id, data in STRATEGY_TYPES.items():
            existing = db.query(StrategyType).filter(StrategyType.id == type_id).first()

            if existing:
                existing.name = data["name"]
                existing.description = data["description"]
                existing.category = data["category"]
                existing.parameter_schema = data["parameter_schema"]
                updated += 1
            else:
                strategy_type = StrategyType(
                    id=type_id,
                    name=data["name"],
                    description=data["description"],
                    category=data["category"],
                    parameter_schema=data["parameter_schema"],
                )
                db.add(strategy_type)
                inserted += 1

        db.commit()
        print(f"Strategy types: {inserted} inserted, {updated} updated")


if __name__ == "__main__":
    seed_strategy_types()
