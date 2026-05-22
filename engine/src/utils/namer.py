"""
Strategy Namer - Superhero Edition.

Generates memorable names for trading strategies using Adjective + Superhero pattern,
disambiguated by a 4-char hex suffix derived from the winner's UUID.

Examples:
    "Iron Condor-3f7a"
    "Crimson Viper-9b2e"
    "Quantum Flash-0d4c"

The suffix is `lower(md5(str(winner_id))[:4])` — identical to Postgres
`lower(substring(md5(id::text) for 4))`, so backfill and new-winner paths agree.

With 31 adjectives x 31 superheroes = 961 (adj, noun) pairs and 16^4 = 65,536
suffix combinations per pair, collisions are statistically vanishing on the
15K-winner corpus.
"""

from __future__ import annotations

import hashlib
import uuid as _uuid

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


def suffix_for_winner_id(winner_id: _uuid.UUID | str) -> str:
    """Return the 4-char lowercase hex suffix for a given winner_id.

    Postgres equivalent: ``lower(substring(md5(id::text) for 4))``.
    Python ``str(uuid.UUID(...))`` and Postgres ``id::text`` both emit the
    canonical lowercase-dashed form, so the two paths produce identical hex.
    """
    return hashlib.md5(str(winner_id).encode("utf-8")).hexdigest()[:4]


def generate_name(
    strategy_type: str,
    instrument: str,
    params: dict,
    winner_id: _uuid.UUID | str,
) -> str:
    """Generate a deterministic, unique-per-winner display name.

    The adjective+noun root is seeded by (strategy_type, instrument, params)
    so winners with similar shape get similar roots (operator memory aid).
    The ``-xxxx`` suffix is seeded by ``winner_id`` so every winner is unique.

    ``winner_id`` is required (pre-#348 callers passing only 3 args raise TypeError).
    """
    param_str = "-".join(f"{k}:{v}" for k, v in sorted(params.items()))
    seed_str = f"{strategy_type}-{instrument}-{param_str}"
    hash_int = int(hashlib.md5(seed_str.encode("utf-8")).hexdigest(), 16)
    adj_idx = hash_int % len(ADJECTIVES)
    noun_idx = (hash_int // len(ADJECTIVES)) % len(SUPERHEROES)
    suffix = suffix_for_winner_id(winner_id)
    return f"{ADJECTIVES[adj_idx]} {SUPERHEROES[noun_idx]}-{suffix}"


if __name__ == "__main__":
    import uuid

    a = uuid.uuid4()
    b = uuid.uuid4()
    print(generate_name("trend", "NQ", {"fast": 10, "slow": 20}, a))
    print(generate_name("trend", "NQ", {"fast": 10, "slow": 20}, b))
    print(generate_name("trend", "NQ", {"fast": 10, "slow": 21}, a))
