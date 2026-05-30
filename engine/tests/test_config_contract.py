"""Config-contract regression tests — issue #398.

These are the PRIMARY guard against the #397/#398 false-blow class of bug.

Background
----------
Live Apex eval `APEX2573690000055` (50K) was auto-marked `blown` and pulled
off live trading for ~17h despite being ~$1K above its real trailing floor,
because `APEX_V4_ACCOUNTS` carried bogus non-zero `daily_loss_limit` values.
Apex has NO daily loss limit on any account size — the only kill condition is
the trailing/intraday drawdown floor.

`scripts/update_prop_farm_balances.py` reads `daily_loss_limit` and (in the
buggy version) treated `account_size - daily_loss_limit` as a STATIC balance
floor. A daily loss limit is a per-SESSION loss cap, not an absolute account
floor — so any wrong (or even any non-zero) DLL silently manufactured a
false-blow floor.

The contract enforced here
--------------------------
1. Every Apex config has `daily_loss_limit == 0`. (Apex-specific.)
2. GENERALIZED (the contract the issue asks for): any account in ANY config
   table whose `drawdown_type` is `'intraday'` (the trailing-on-every-tick
   mode with no fixed daily floor) MUST have `daily_loss_limit == 0`. An
   intraday-trailing account is killed by its trailing floor, not by an
   absolute DLL-derived balance floor; carrying a non-zero DLL on such an
   account is exactly the false-blow footgun.

   `'eod'` firms are NOT covered by this contract: some (e.g. Goat, BluSky on
   the EOD product) document a real fixed daily-loss threshold. Those values
   are intentionally left alone here and are NO LONGER consumed as an
   auto-blow floor anyway (see `detect_breach` in
   `scripts/update_prop_farm_balances.py`, which now uses the trailing-DD
   floor exclusively). The DLL field on EOD firms is retained as firm
   metadata / scoring input, not as an auto-blow trigger.
"""

from __future__ import annotations

from src.core.apex import APEX_V4_ACCOUNTS
from src.core.firm_configs import ALL_FIRM_CONFIGS, APEX_ACCOUNTS


# ---------------------------------------------------------------------------
# 1. Apex-specific contract — Apex has NO daily loss limit, period.
# ---------------------------------------------------------------------------

def test_all_apex_sizes_have_zero_daily_loss_limit():
    """Every Apex account size must carry daily_loss_limit == 0 (#397/#398)."""
    offenders = {
        size: cfg.daily_loss_limit
        for size, cfg in APEX_V4_ACCOUNTS.items()
        if cfg.daily_loss_limit != 0
    }
    assert not offenders, (
        "Apex has NO daily loss limit on any account size. Non-zero "
        f"daily_loss_limit found: {offenders}. This is the #397/#398 "
        "false-blow bug — update_prop_farm_balances.py would treat "
        "account_size - daily_loss_limit as a static balance floor and pull "
        "a live account offline ~$1K above its real trailing floor."
    )


def test_apex_accounts_view_inherits_zero_dll():
    """The derived FirmConfig view (firm_configs.APEX_ACCOUNTS, used by the
    #387 real-balance gate via get_firm_config) must also be zero — it is
    built from APEX_V4_ACCOUNTS via asdict, so a regression in the source
    propagates here too."""
    offenders = {
        size: cfg.daily_loss_limit
        for size, cfg in APEX_ACCOUNTS.items()
        if cfg.daily_loss_limit != 0
    }
    assert not offenders, (
        f"firm_configs.APEX_ACCOUNTS carries non-zero DLL: {offenders}"
    )


# ---------------------------------------------------------------------------
# 2. Generalized contract — trailing-floor accounts cannot carry a DLL floor.
# ---------------------------------------------------------------------------

def _is_intraday_trailing(cfg) -> bool:
    """An intraday-trailing account trails the balance every tick and has no
    fixed daily floor. It is killed by its trailing floor only; a non-zero DLL
    on it has no meaning as an absolute balance floor and becomes the #398
    false-blow footgun."""
    return getattr(cfg, "drawdown_type", None) == "intraday"


def test_intraday_trailing_accounts_have_zero_dll_across_all_firms():
    """ANY firm/size with drawdown_type=='intraday' MUST have
    daily_loss_limit == 0. Generalizes the Apex contract to the whole config
    surface so a future-added intraday firm can't reintroduce the false-blow
    footgun."""
    offenders = []
    # Apex (native discovery target — not in ALL_FIRM_CONFIGS).
    for size, cfg in APEX_V4_ACCOUNTS.items():
        if _is_intraday_trailing(cfg) and cfg.daily_loss_limit != 0:
            offenders.append(("apex", size, cfg.daily_loss_limit))
    # Every alternate firm.
    for firm, sizes in ALL_FIRM_CONFIGS.items():
        for size, cfg in sizes.items():
            if _is_intraday_trailing(cfg) and cfg.daily_loss_limit != 0:
                offenders.append((firm, size, cfg.daily_loss_limit))

    assert not offenders, (
        "intraday-trailing accounts must have daily_loss_limit == 0; "
        "a non-zero DLL on an intraday-trailing account is the #398 "
        f"false-blow footgun. Offenders (firm, size, dll): {offenders}"
    )
