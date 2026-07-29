"""Drift guard binding the Python matrix to the SQL enforcement path (#698 → #724 → #1324).

HISTORY — why this file changed shape
-------------------------------------
Originally the SQL hard-exclude was `instruments.active = false`, and that was a faithful
mirror of `is_payout_safe_excluded()` for exactly one reason: nothing per-firm ever resolved
to DISALLOWED. This file pinned that, and `test_no_per_firm_disallowed_today` was designed to
fail LOUD the day someone added a per-firm ban — pointing at the migration that would need a
materialized per-firm layer.

That day was 2026-07-28 (#1324). Tradeify carries no US treasury products; seat 560 (ZN) had
every order broker-rejected with a max-qty-0 rule while `instruments.active` said ZN was fine.
ZN is globally active and legal on other firms, so `instruments.active` structurally CANNOT
express that ban.

So the per-firm layer was materialized into `firm_instrument_policy`
(scripts/migrate_2026-07-29_firm_instrument_policy.sql), and the old "there are no per-firm
bans" assertion was REPLACED — not deleted — by the assertion that actually matters now:
**every per-firm ban in Python is seeded into the SQL table, and vice versa.** The guard still
fails loud on drift; it just guards the real invariant instead of a no-longer-true precondition.
"""

import os
import re
import sys

import pytest

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

REPO_ROOT = os.path.dirname(ENGINE_DIR)
MIGRATION = os.path.join(
    REPO_ROOT, "scripts", "migrate_2026-07-29_firm_instrument_policy.sql"
)

from src.core.firm_instrument_matrix import (  # noqa: E402
    DISALLOWED,
    FIRMS,
    GLOBAL_ACTIVE,
    INSTRUMENTS,
    availability,
    is_payout_safe_excluded,
    per_firm_disallowed_cells,
)


def _seeded_cells_from_migration() -> set:
    """Parse the (firm, symbol) pairs the migration seeds into firm_instrument_policy.

    Deliberately parses the REAL migration file rather than a restated fixture — a
    fixture would drift from the artifact that actually installs the bans, which is
    precisely the failure this file exists to prevent.
    """
    with open(MIGRATION, encoding="utf-8") as fh:
        sql = fh.read()

    # Isolate the INSERT ... VALUES block so provenance prose elsewhere in the file
    # cannot produce phantom matches.
    start = sql.index("INSERT INTO firm_instrument_policy")
    end = sql.index("ON CONFLICT (firm, symbol)", start)
    block = sql[start:end]

    return {
        (m.group(1).lower(), m.group(2).upper())
        for m in re.finditer(
            r"\(\s*'([a-zA-Z]+)'\s*,\s*'([A-Z0-9]{1,4})'\s*,\s*'disallowed'", block
        )
    }


def test_sql_seed_matches_python_per_firm_disallowed():
    """The materialized SQL layer must carry EXACTLY the per-firm bans Python asserts.

    A ban in Python but not in SQL = the enforcement path misses it (the #1324 bug class:
    a matrix that knows better than the gate). A ban in SQL but not in Python = the docs,
    the rendered matrix, and `is_payout_safe_excluded()` all under-report a live ban.
    """
    python_cells = {(firm, symbol) for firm, symbol, _prov in per_firm_disallowed_cells()}
    sql_cells = _seeded_cells_from_migration()

    assert python_cells, (
        "expected at least one per-firm DISALLOWED cell (#1324 seeded the tradeify rates "
        "family). An empty set means FIRM_OVERRIDES lost its bans."
    )
    assert python_cells == sql_cells, (
        f"DRIFT between the Python matrix and the SQL enforcement path.\n"
        f"  in Python but NOT seeded in SQL (unenforced ban): {sorted(python_cells - sql_cells)}\n"
        f"  seeded in SQL but NOT in Python (unreported ban):  {sorted(sql_cells - python_cells)}\n"
        f"Update FIRM_OVERRIDES and {os.path.basename(MIGRATION)} together."
    )


def test_is_payout_safe_excluded_equals_global_or_per_firm_ban():
    """`is_payout_safe_excluded()` must be exactly (globally inactive) OR (per-firm DISALLOWED).

    This is the superseded-and-widened form of the original global-only equivalence. Both
    disjuncts now have a real SQL mirror: `instruments.active = false` for the global layer,
    and `firm_instrument_policy` via `firm_instrument_block_reason()` for the per-firm layer.
    A cell that satisfies neither must not hard-exclude — UNKNOWN is a verification gap, not
    a ban, and hard-excluding on it would silently shrink the deployable universe.
    """
    per_firm = {(firm, symbol) for firm, symbol, _prov in per_firm_disallowed_cells()}
    for firm in FIRMS:
        for symbol in INSTRUMENTS:
            py = is_payout_safe_excluded(firm, symbol)
            expected = (not GLOBAL_ACTIVE[symbol]) or ((firm, symbol) in per_firm)
            assert py == expected, (
                f"DRIFT: is_payout_safe_excluded({firm!r},{symbol!r})={py} but expected "
                f"{expected} (globally_inactive={not GLOBAL_ACTIVE[symbol]}, "
                f"per_firm_ban={(firm, symbol) in per_firm}). The SQL enforcement path "
                f"(instruments.active=false + firm_instrument_policy) no longer mirrors "
                f"the matrix."
            )


def test_globally_inactive_resolves_disallowed_for_every_firm():
    """Sanity: a globally-inactive instrument resolves DISALLOWED for every firm (so the SQL
    global check is sufficient for the global layer)."""
    inactive = [s for s in INSTRUMENTS if not GLOBAL_ACTIVE[s]]
    assert inactive, "fixture sanity: expected at least one globally-inactive instrument"
    for firm in FIRMS:
        for symbol in inactive:
            assert availability(firm, symbol).state == DISALLOWED


def test_per_firm_bans_are_globally_active_and_allowed_elsewhere():
    """A per-firm ban must be exactly that — per-firm.

    If a banned symbol were globally inactive, the row would be redundant (the global check
    already blocks it) and would create two sources of truth for one ban. And if it resolved
    DISALLOWED on EVERY firm, it is really a global ban wearing a per-firm costume and belongs
    in `instruments.active` instead.
    """
    for firm, symbol, _prov in per_firm_disallowed_cells():
        assert GLOBAL_ACTIVE.get(symbol) is True, (
            f"{firm}/{symbol} is banned per-firm but is globally INACTIVE — redundant with "
            f"the instruments.active check; drop the per-firm row or reactivate the instrument."
        )
        others = [f for f in FIRMS if availability(f, symbol).state != DISALLOWED]
        assert others, (
            f"{symbol} resolves DISALLOWED on every firm — that is a GLOBAL ban, not a "
            f"per-firm one. Set instruments.active=false instead of enumerating every firm."
        )


def test_every_per_firm_ban_carries_provenance():
    """No ban without evidence — the matrix's founding rule (#698). A bare 'disallowed' with
    no citation is a guess, and a guess that silently shrinks the tradable universe is worse
    than an honest UNKNOWN."""
    for firm, symbol, prov in per_firm_disallowed_cells():
        assert prov and prov.strip(), f"{firm}/{symbol} DISALLOWED with empty provenance"
        assert len(prov) > 40, (
            f"{firm}/{symbol} provenance is too thin to weigh: {prov!r}. Name the source "
            f"and the date."
        )


def test_migration_normalizes_instrument_id_like_base_symbol():
    """The SQL lookup must strip the continuous-contract suffix AND uppercase.

    Production instrument_ids arrive as 'ZN.v.0'. A lookup that compared the raw string
    would never match the seeded 'ZN' row and would fail OPEN — the exact silent-bypass
    shape this gate exists to prevent. Pinned at the source level because the regex is the
    load-bearing part of the SQL function.
    """
    with open(MIGRATION, encoding="utf-8") as fh:
        sql = fh.read()
    assert r"'\.[A-Za-z]\.[0-9]+$'" in sql, (
        "the continuous-contract suffix regex is missing from "
        f"{os.path.basename(MIGRATION)} — 'ZN.v.0' would not match the seeded 'ZN' row"
    )
    assert "upper(regexp_replace" in sql, (
        "the SQL lookup must uppercase the normalized symbol — a lower-case instrument_id "
        "would otherwise fail open past the ban"
    )


def test_promotion_gate_calls_the_per_firm_lookup():
    """The materialized table is inert unless the promotion chokepoint actually reads it.

    #1324's root cause was precisely a per-firm layer that existed but never gated. Pin that
    `promotion_cap_block_reason()` calls the lookup, and that replacing it did not drop the
    HFT gate it inherited from #761 C.
    """
    with open(MIGRATION, encoding="utf-8") as fh:
        sql = fh.read()
    fn_start = sql.index("CREATE OR REPLACE FUNCTION promotion_cap_block_reason")
    body = sql[fn_start:]
    assert "firm_instrument_block_reason" in body, (
        "promotion_cap_block_reason() does not call firm_instrument_block_reason() — the "
        "per-firm ban table would be inert, reproducing the #1324 bug"
    )
    assert "hft_prohibited_on_firm" in body, (
        "the replaced promotion_cap_block_reason() dropped the #761 C HFT gate — "
        "CREATE OR REPLACE must carry every prior gate forward"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
