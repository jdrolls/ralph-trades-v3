"""
Strategy Namer - Superhero Edition.

Generates memorable names for trading strategies using Adjective + Superhero pattern.
Examples: "Iron Condor", "Crimson Viper", "Quantum Flash"
"""

import hashlib
import random

ADJECTIVES = [
    "Iron",
    "Crimson",
    "Quantum",
    "Shadow",
    "Cosmic",
    "Golden",
    "Silent",
    "Neon",
    "Azure",
    "Scarlet",
    "Electric",
    "Dark",
    "Solar",
    "Lunar",
    "Cyber",
    "Mega",
    "Ultra",
    "Hyper",
    "Rapid",
    "Stealth",
    "Alpha",
    "Omega",
    "Prime",
    "Elite",
    "Turbo",
    "Vortex",
    "Phantom",
    "Ghost",
    "Spirit",
    "Thunder",
    "Lightning",
]

SUPERHEROES = [
    "Condor",
    "Viper",
    "Flash",
    "Widow",
    "Panther",
    "Storm",
    "Ranger",
    "Falcon",
    "Hawk",
    "Eagle",
    "Wolf",
    "Tiger",
    "Dragon",
    "Phoenix",
    "Titan",
    "Giant",
    "Guardian",
    "Sentinel",
    "Avenger",
    "Defender",
    "Knight",
    "Warrior",
    "Ninja",
    "Samurai",
    "Monk",
    "Wizard",
    "Mage",
    "Sorcerer",
    "Oracle",
    "Seer",
    "Prophet",
]


def generate_name(strategy_type: str, instrument: str, params: dict) -> str:
    """
    Generate a deterministic but cool name based on strategy parameters.
    Same parameters -> Same name.
    """
    # Create a seed string from key attributes
    # Sort keys to ensure consistent order
    param_str = "-".join([f"{k}:{v}" for k, v in sorted(params.items())])
    seed_str = f"{strategy_type}-{instrument}-{param_str}"

    # Hash it
    hash_obj = hashlib.md5(seed_str.encode())
    hash_int = int(hash_obj.hexdigest(), 16)

    # Use hash to select components
    adj_idx = hash_int % len(ADJECTIVES)
    noun_idx = (hash_int // len(ADJECTIVES)) % len(SUPERHEROES)

    return f"{ADJECTIVES[adj_idx]} {SUPERHEROES[noun_idx]}"


if __name__ == "__main__":
    # Test
    print(generate_name("trend", "NQ", {"fast": 10, "slow": 20}))
    print(generate_name("trend", "NQ", {"fast": 10, "slow": 21}))
