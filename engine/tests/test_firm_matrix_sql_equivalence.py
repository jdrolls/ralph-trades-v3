"""Drift guard for the #724 promotion hard-exclude (pins the SQL ≡ Python assumption).

The #724 promotion-cap migration enforces the #698 payout-unsafe hard-exclude in SQL as
`instruments.active = false` (the live #440 authority). That is only a faithful mirror of
`firm_instrument_matrix.is_payout_safe_excluded()` as long as the ONLY thing that resolves
to DISALLOWED is a globally-inactive instrument — i.e. there is NO per-firm DISALLOWED
override in FIRM_OVERRIDES. There is none today.

These tests pin that equivalence. The day someone adds a per-firm DISALLOWED override (a
firm-specific ban that `instruments.active` cannot express), `test_no_per_firm_disallowed_today`
fails LOUD — the signal that the SQL hard-exclude now needs a materialized per-firm layer
(a `firm_instrument_disallowed` table seeded from this matrix) rather than the bare
`instruments.active=false` check.
"""

import os
import sys

import pytest

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

from src.core.firm_instrument_matrix import (  # noqa: E402
    DISALLOWED,
    FIRMS,
    FIRM_OVERRIDES,
    GLOBAL_ACTIVE,
    INSTRUMENTS,
    availability,
    is_payout_safe_excluded,
)


def test_is_payout_safe_excluded_equals_globally_inactive():
    """For EVERY (firm, instrument) in the grid, is_payout_safe_excluded() must be exactly
    equivalent to 'the instrument is globally inactive' — which is the SQL `instruments.active
    = false` the #724 migration uses. If this ever diverges, the SQL hard-exclude is no longer
    faithful to the Python source of truth."""
    for firm in FIRMS:
        for symbol in INSTRUMENTS:
            py = is_payout_safe_excluded(firm, symbol)
            globally_inactive = not GLOBAL_ACTIVE[symbol]
            assert py == globally_inactive, (
                f"DRIFT: is_payout_safe_excluded({firm!r},{symbol!r})={py} but "
                f"globally_inactive={globally_inactive}. The SQL hard-exclude "
                f"(instruments.active=false) no longer mirrors the matrix — a per-firm "
                f"DISALLOWED override must be materialized into SQL (see #724 migration header)."
            )


def test_no_per_firm_disallowed_today():
    """The equivalence above holds ONLY while FIRM_OVERRIDES has no DISALLOWED cell. Assert
    that explicitly so a future per-firm ban is an immediate, named failure here (pointing at
    the #724 migration) rather than a silent payout landmine the SQL check would miss."""
    offenders = [
        (firm, symbol)
        for firm, cells in FIRM_OVERRIDES.items()
        for symbol, (state, _prov) in cells.items()
        if state == DISALLOWED
    ]
    assert not offenders, (
        f"per-firm DISALLOWED override(s) added: {offenders}. The #724 SQL hard-exclude only "
        f"checks instruments.active=false (global) and will MISS these. Materialize a per-firm "
        f"disallowed layer into SQL and update promotion_cap_block_reason before shipping."
    )


def test_globally_inactive_resolves_disallowed_for_every_firm():
    """Sanity: a globally-inactive instrument resolves DISALLOWED for every firm (so the SQL
    global check is sufficient for the global layer)."""
    inactive = [s for s in INSTRUMENTS if not GLOBAL_ACTIVE[s]]
    assert inactive, "fixture sanity: expected at least one globally-inactive instrument"
    for firm in FIRMS:
        for symbol in inactive:
            assert availability(firm, symbol).state == DISALLOWED


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
