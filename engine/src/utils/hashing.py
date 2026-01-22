"""
Ralph Trades V3 - Parameter Hashing

Provides consistent hashing for deduplication of strategy runs.
"""

import hashlib
import json
from typing import Any


def hash_params(
    strategy_type_id: str, instrument_id: str, parameters: dict[str, Any]
) -> str:
    """
    Generate a unique hash for a strategy configuration.

    The hash is used to detect duplicate runs so we don't
    waste compute testing the same configuration twice.

    Args:
        strategy_type_id: The strategy type (e.g., "orb", "trend")
        instrument_id: The instrument (e.g., "NQ.v.0")
        parameters: The strategy parameters

    Returns:
        A 16-character hex hash
    """
    # Sort parameters for consistent ordering
    sorted_params = json.dumps(parameters, sort_keys=True, default=str)

    # Combine all identifying information
    content = f"{strategy_type_id}|{instrument_id}|{sorted_params}"

    # Generate hash
    return hashlib.sha256(content.encode()).hexdigest()[:16]


def hash_run(
    strategy_type_id: str,
    instrument_id: str,
    parameters: dict[str, Any],
    regime_id: int,
) -> str:
    """
    Generate a hash including regime for full deduplication.

    A strategy might need to be retested if the regime changes,
    so this hash includes the regime.

    Args:
        strategy_type_id: The strategy type
        instrument_id: The instrument
        parameters: The strategy parameters
        regime_id: The market regime

    Returns:
        A 16-character hex hash
    """
    sorted_params = json.dumps(parameters, sort_keys=True, default=str)
    content = f"{strategy_type_id}|{instrument_id}|{regime_id}|{sorted_params}"
    return hashlib.sha256(content.encode()).hexdigest()[:16]


def normalize_params(parameters: dict[str, Any]) -> dict[str, Any]:
    """
    Normalize parameters for consistent comparison.

    - Converts floats to fixed precision
    - Sorts nested dicts
    - Removes None values
    """
    normalized = {}

    for key, value in parameters.items():
        if value is None:
            continue
        elif isinstance(value, float):
            # Round to 6 decimal places
            normalized[key] = round(value, 6)
        elif isinstance(value, dict):
            normalized[key] = normalize_params(value)
        else:
            normalized[key] = value

    return dict(sorted(normalized.items()))


def params_match(params1: dict, params2: dict) -> bool:
    """
    Check if two parameter sets are equivalent.

    Handles floating point comparison issues.
    """
    n1 = normalize_params(params1)
    n2 = normalize_params(params2)
    return n1 == n2
