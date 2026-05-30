"""Unit tests for `get_profit_target` — issue #401.

`get_profit_target(firm, account_size)` is the canonical source of truth for
`prop_farm_accounts.profit_target_amount`. The direct-SQL deploy path (and the
NULL-backfill in eval_threshold_monitor / scripts/backfill_profit_target_amount.py)
derive the target from here, so a NULL value can no longer make an eval account
un-passable.

Asserts:
  - The exact #401 evidence cases (tradeify / mffu / goat 50K → 3000).
  - Apex resolves through APEX_ACCOUNTS (not in ALL_FIRM_CONFIGS).
  - Unknown firm / unknown size returns None (caller skips gracefully) rather
    than raising — distinct from get_firm_config() which raises KeyError.
  - The helper never drifts from FirmConfig.profit_target it scores against.
"""
from __future__ import annotations

import pytest

# numpy / pandas are heavy deps pulled in transitively by firm_configs; skip
# cleanly in stripped runners rather than erroring at import.
try:
    from src.core.firm_configs import (
        ALL_FIRM_CONFIGS,
        APEX_ACCOUNTS,
        get_firm_config,
        get_profit_target,
    )
except ImportError:  # pragma: no cover — only fires in stripped envs
    pytest.skip("firm_configs deps not installed", allow_module_level=True)


@pytest.mark.parametrize(
    "firm,size,expected",
    [
        # The #401 evidence rows — all were NULL via direct-SQL deploy.
        ("tradeify", 50000, 3000),
        ("mffu", 50000, 3000),
        ("goat", 50000, 3000),
        # 100K tiers.
        ("tradeify", 100000, 6000),
        ("bulenox", 100000, 6000),
        # Apex resolves through APEX_ACCOUNTS (NOT a member of ALL_FIRM_CONFIGS).
        ("apex", 25000, 1500),
        ("apex", 50000, 3000),
        ("apex", 100000, 6000),
        ("apex", 150000, 9000),
    ],
)
def test_known_targets(firm, size, expected):
    assert get_profit_target(firm, size) == float(expected)


def test_case_insensitive_firm():
    # get_firm_config lower-cases firm; the helper inherits that.
    assert get_profit_target("Tradeify", 50000) == 3000.0
    assert get_profit_target("APEX", 50000) == 3000.0


@pytest.mark.parametrize(
    "firm,size",
    [
        ("tradeify", 75000),   # known firm, unknown size
        ("nonexistent", 50000),  # unknown firm
        ("mffu", 100000),      # mffu only has a 50K config
    ],
)
def test_unknown_returns_none(firm, size):
    # Unlike get_firm_config (raises KeyError), the helper returns None so a
    # NULL-backfill caller can skip gracefully instead of crashing the run.
    assert get_profit_target(firm, size) is None


def test_never_drifts_from_firm_config():
    # Every (firm, size) the helper can resolve MUST equal the
    # FirmConfig.profit_target it scores against — no fork, no drift.
    for firm, accounts in ALL_FIRM_CONFIGS.items():
        for size in accounts:
            assert get_profit_target(firm, size) == float(
                get_firm_config(firm, size).profit_target
            )
    for size in APEX_ACCOUNTS:
        assert get_profit_target("apex", size) == float(
            get_firm_config("apex", size).profit_target
        )
