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
                "max": 120,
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
                "max": 2000,
                "description": "Take profit in ticks (0 = exit on close)",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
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
                "min": 5,
                "max": 100,
                "description": "Fast MA period",
            },
            "slow": {
                "type": "int",
                "min": 20,
                "max": 300,
                "description": "Slow MA period",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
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
                "min": 10,
                "max": 200,
                "description": "Lookback period",
            },
            "dev": {
                "type": "float",
                "min": 1.0,
                "max": 4.0,
                "description": "Standard deviation multiplier",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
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
                "min": 5,
                "max": 200,
                "description": "Channel lookback period",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 2000,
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
                "min": 20,
                "max": 500,
                "description": "Distance from VA in ticks to trigger",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 500,
                "description": "Take profit in ticks",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 500,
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
