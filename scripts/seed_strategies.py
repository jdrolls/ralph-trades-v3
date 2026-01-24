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
            "orb_min": {
                "type": "int",
                "min": 1,
                "max": 180,  # Extended from 120 for longer ranges
                "description": "Opening range duration in minutes",
            },
            "start_hour": {
                "type": "int",
                "min": 0,
                "max": 23,
                "default": 9,
                "description": "Session start hour (ET)",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 3000,  # Extended from 2000 for refinement
                "description": "Take profit in ticks (0 = exit on close)",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 3000,  # Extended from 2000 for refinement
                "description": "Stop loss in ticks (0 = exit on close)",
            },
            "exit_on_close": {
                "type": "bool",
                "default": False,
                "description": "Exit at session close",
            },
        },
    },
    "trend": {
        "name": "Trend Crossover",
        "description": "Moving average crossover trend following",
        "category": "trend",
        "parameter_schema": {
            "fast": {
                "type": "int",
                "min": 3,  # Extended from 5 for faster MAs
                "max": 150,  # Extended from 100 for refinement
                "description": "Fast MA period",
            },
            "slow": {
                "type": "int",
                "min": 10,  # Extended from 20 for shorter ranges
                "max": 400,  # Extended from 300 for refinement
                "description": "Slow MA period",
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
            "window": {
                "type": "int",
                "min": 3,  # Extended from 5 for shorter channels
                "max": 250,  # Extended from 200 for refinement
                "description": "Channel lookback period",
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
    "va": {
        "name": "Value Area Reversion",
        "description": "VWAP / Value Area deviation reversion",
        "category": "reversion",
        "parameter_schema": {
            "dist_ticks": {
                "type": "int",
                "min": 10,  # Extended from 20 for tighter triggers
                "max": 600,  # Extended from 500 for refinement
                "description": "Distance from VA in ticks to trigger",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 600,  # Extended from 500
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 600,  # Extended from 500
                "description": "Stop loss in ticks",
            },
            "exit_on_close": {
                "type": "bool",
                "default": False,
                "description": "Exit at session close",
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
