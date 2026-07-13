"""Regression tests for the rebacktest_winners strategy loader (issue #855).

`scripts/rebacktest_winners.py:get_strategy_module()` used to be a hand-rolled
if/elif chain that drifted out of sync with the real strategy set:
  - it imported `TrendStrategy` (class is `TrendCrossoverStrategy`) -> ImportError
  - it had no `micro_scalp` case (and other newer types) -> unknown_strategy_type
As a result the C1 #827 re-validation ran 0/5 winners.

The fix delegates to the canonical `strategies.get_strategy` (STRATEGY_REGISTRY),
the exact loader the discovery engine uses (`src/main.py`). These tests pin that:
  1. `trend` and `micro_scalp` (the two that regressed) resolve to instances.
  2. Every strategy registered in STRATEGY_REGISTRY resolves through the wrapper.
  3. Unknown types return None (preserving the prior downstream contract).
  4. If a DB is reachable, EVERY distinct `strategy_type_id` in `winners` resolves.
"""
from __future__ import annotations

import pytest

# The script inserts engine/src onto sys.path at import time, so the module-level
# `from strategies import get_strategy` resolves. Importing it also exercises the
# import path that previously failed for `trend`.
from scripts.rebacktest_winners import get_strategy_module
from strategies import STRATEGY_REGISTRY


def test_regressed_types_resolve():
    """The two types that broke #855 must resolve to non-None instances."""
    for strategy_type_id in ("trend", "micro_scalp"):
        strat = get_strategy_module(strategy_type_id)
        assert strat is not None, f"{strategy_type_id} failed to resolve"
        assert hasattr(strat, "generate_signals"), (
            f"{strategy_type_id} resolved to a non-strategy object: {type(strat)!r}"
        )


@pytest.mark.parametrize("strategy_type_id", sorted(STRATEGY_REGISTRY.keys()))
def test_every_registered_strategy_resolves(strategy_type_id):
    """The loader stays in sync with the canonical registry."""
    strat = get_strategy_module(strategy_type_id)
    assert strat is not None, f"{strategy_type_id} in registry but loader returned None"
    assert hasattr(strat, "generate_signals")


def test_unknown_type_returns_none():
    """Preserve the prior contract: unknown types -> None (not an exception)."""
    assert get_strategy_module("definitely_not_a_real_strategy_xyz") is None


@pytest.mark.requires_live_data
def test_all_winner_strategy_types_resolve():
    """Every distinct strategy_type_id present in the winners table must resolve.

    Skipped when no database is reachable (unit-test / CI environments without a
    live DB); runs meaningfully on the engine box against the real winners set.
    """
    from sqlalchemy import text

    try:
        from database.connection import sync_engine as engine

        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT DISTINCT strategy_type_id FROM winners")
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - no DB in unit env is expected
        pytest.skip(f"winners DB not reachable: {exc}")

    types = [r[0] for r in rows if r[0]]
    if not types:
        pytest.skip("winners table has no strategy_type_id rows")

    unresolved = [t for t in types if get_strategy_module(t) is None]
    assert not unresolved, f"winner strategy_type_ids failed to resolve: {unresolved}"
