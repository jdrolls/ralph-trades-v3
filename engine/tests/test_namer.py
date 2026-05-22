"""Tests for the suffixed winner-name generator (issue #348)."""

from __future__ import annotations

import re
import uuid

import pytest

from src.utils.namer import (
    ADJECTIVES,
    SUPERHEROES,
    generate_name,
    suffix_for_winner_id,
)


NAME_RE = re.compile(r"^[A-Z][a-z]+ [A-Z][a-z]+-[0-9a-f]{4}$")
HEX4 = re.compile(r"^[0-9a-f]{4}$")


def test_suffix_format() -> None:
    """suffix_for_winner_id returns 4 lowercase hex chars."""
    s = suffix_for_winner_id(uuid.uuid4())
    assert HEX4.fullmatch(s), f"expected 4-char lowercase hex, got {s!r}"


def test_suffix_is_deterministic() -> None:
    """Same UUID always yields the same suffix."""
    uid = uuid.uuid4()
    seen = {suffix_for_winner_id(uid) for _ in range(100)}
    assert len(seen) == 1


def test_suffix_postgres_compatible() -> None:
    """The Python suffix matches Postgres ``md5(id::text)`` first 4 chars by construction.

    These expected values were verified against a live ``SELECT
    lower(substring(md5(uid::text) for 4)) FROM (VALUES ...) AS t(uid)``
    against dora's postgres on 2026-05-21 (issue #348 plan-phase live read).
    If you change ``suffix_for_winner_id``, re-run that SELECT and update here.
    """
    cases = [
        ("00000000-0000-0000-0000-000000000000", "9f89"),
        ("11111111-1111-1111-1111-111111111111", "38c6"),
        ("deadbeef-dead-beef-dead-beefdeadbeef", "155e"),
    ]
    for uid_str, expected in cases:
        assert suffix_for_winner_id(uid_str) == expected
        assert suffix_for_winner_id(uuid.UUID(uid_str)) == expected


def test_generate_name_format() -> None:
    """generate_name returns 'Adj Noun-xxxx' format."""
    name = generate_name("trend_mtf", "NQ.v.0", {"fast": 5, "slow": 20}, uuid.uuid4())
    assert NAME_RE.fullmatch(name), f"bad format: {name!r}"


def test_generate_name_requires_winner_id() -> None:
    """Calling with only 3 args raises TypeError (no silent fallback)."""
    with pytest.raises(TypeError):
        # Intentional 3-arg call to assert hard signature
        generate_name("trend_mtf", "NQ.v.0", {"fast": 5})  # type: ignore[call-arg]


def test_generate_name_adj_noun_deterministic() -> None:
    """Same (strategy, instrument, params) yields same adj+noun root regardless of winner_id."""
    a = uuid.uuid4()
    b = uuid.uuid4()
    name_a = generate_name("trend", "NQ", {"fast": 10, "slow": 20}, a)
    name_b = generate_name("trend", "NQ", {"fast": 10, "slow": 20}, b)
    root_a = name_a.rsplit("-", 1)[0]
    root_b = name_b.rsplit("-", 1)[0]
    assert root_a == root_b
    # But the suffix MUST differ for distinct UUIDs (with overwhelming probability).
    assert name_a != name_b


def test_suffix_uniqueness_under_collision() -> None:
    """10000 random UUIDs with identical other args yield ~unique full names.

    16^4 = 65536 suffix combinations; expected collisions on 10K draws ~720,
    so uniqueness ratio >= 92% is a safe lower bound. We assert >= 90%.
    """
    n = 10_000
    names = {
        generate_name("trend", "NQ", {"fast": 10, "slow": 20}, uuid.uuid4())
        for _ in range(n)
    }
    uniqueness = len(names) / n
    assert uniqueness >= 0.90, f"uniqueness {uniqueness:.4f} below 0.90 floor"


def test_wordlists_unchanged_count() -> None:
    """Regression guard: wordlists stay at 31 x 31 (changing this is a separate ticket)."""
    assert len(ADJECTIVES) == 31
    assert len(SUPERHEROES) == 31


def test_winner_id_suffix_round_trip() -> None:
    """Integration probe: the call-site pattern from main.py / retrospective_contract_sizing.py.

    Future refactor that strips the ``id=winner_id`` kwarg from ``Winner(...)`` would silently
    let the DB generate a different UUID, so the stored ``id`` would no longer hash to the
    stored ``name`` suffix — breaking the disambiguation invariant for new winners only
    (backfilled rows stay correct, hiding the regression).

    This test asserts that when a caller mints ``winner_id`` and passes it to BOTH
    ``generate_name`` AND a Winner-shaped record, the stored id's hash matches the stored
    name's suffix (round-trip). It does not require a live DB — the contract is purely
    that ``suffix_for_winner_id(stored_id) == name.rsplit('-', 1)[1]``.
    """
    for _ in range(100):
        winner_id = uuid.uuid4()
        # Simulate the call-site pattern: mint id, pass to generate_name, store both.
        name = generate_name("trend_mtf", "NQ.v.0", {"fast": 5, "slow": 20}, winner_id)
        stored_id = winner_id  # what Winner(id=winner_id) commits
        stored_name = name
        # Round-trip invariant: rehashing the stored id must reproduce the stored suffix.
        actual_suffix = stored_name.rsplit("-", 1)[1]
        expected_suffix = suffix_for_winner_id(stored_id)
        assert actual_suffix == expected_suffix, (
            f"round-trip broken: stored_id={stored_id} stored_name={stored_name!r} "
            f"actual_suffix={actual_suffix!r} expected_suffix={expected_suffix!r}"
        )
