"""Issue #2200 (part a): pre-market rule resolution + RMS permission reject.

Before this fix `PROP_FIRM_PREMARKET_RULES` carried `account_prefix` values that
matched no real account (bulenox `BLXEVFLX` vs real `BX-M...`; goat `GFF` vs real
`GFTEEOD...`), so `get_premarket_rules_for_account()` returned None for every
Bulenox and Goat account and PreMarketCheck 4c / 2.5i2 silently skipped them.
The Rithmic reject "Product code not permissioned" (ZB on BX-M103090050562 for
four sessions) was also not a known rejection error for any firm.
"""
from __future__ import annotations

import pytest

try:
    from src.core.firm_configs import (
        ALL_FIRM_CONFIGS,
        BULENOX_ACCOUNTS,
        PROP_FIRM_PREMARKET_RULES,
        RITHMIC_PRODUCT_NOT_PERMISSIONED,
        get_premarket_rules_for_account,
        get_premarket_rules_for_firm,
        is_known_rejection_error,
    )
except ImportError:  # pragma: no cover — only fires in stripped envs
    pytest.skip("firm_configs deps not installed", allow_module_level=True)


# Real broker account names observed in prod / repo evidence, mapped to their firm.
REAL_ACCOUNTS = {
    "BX-M103090070163": "bulenox",
    "BX-M103090050562": "bulenox",
    "BX-M103090052061": "bulenox",
    "BX103090-09": "bulenox",
    "GFTEEODJONATHAN25354": "goat",
    "GFTEEODJONATHAN28127": "goat",
    "APEX-257369-54": "apex",
    "APEX2573690000054": "apex",
    "TDFYSL50820595056": "tradeify",
    "MFFUEVFLX582687001": "mffu",
}

# Legacy prefix forms that must keep resolving (backward compatibility).
LEGACY_ACCOUNTS = {
    "BLXEVFLX12345": "bulenox",
    "GFF12345": "goat",
    "LCDEVFLX12345": "lucid",
}

SIM_ACCOUNTS = ("SimRalph-1", "SimCT-Bulenox-2", "SimRalph-Test", "Sim101", "", "   ")


@pytest.mark.parametrize("account,firm", sorted({**REAL_ACCOUNTS, **LEGACY_ACCOUNTS}.items()))
def test_real_and_legacy_account_names_resolve(account, firm):
    rules = get_premarket_rules_for_account(account)
    assert rules, f"{account} resolved to no rule set"
    assert rules["firm_name"] == firm
    assert isinstance(rules["near_expiry_buffer_days"], int)
    assert "known_rejection_errors" in rules


def test_every_configured_firm_has_a_resolving_representative():
    for firm_key, rules in PROP_FIRM_PREMARKET_RULES.items():
        prefixes = rules["account_prefixes"]
        assert prefixes, f"{firm_key} has no account_prefixes"
        assert rules["account_prefix"] in prefixes  # legacy single key stays consistent
        for prefix in prefixes:
            resolved = get_premarket_rules_for_account(f"{prefix}0001")
            assert resolved and resolved["firm_name"] == firm_key, (firm_key, prefix)


def test_every_scored_firm_has_premarket_rules():
    # Every firm a prop_farm_accounts row can carry must resolve by firm key.
    for firm_key in list(ALL_FIRM_CONFIGS) + ["apex"]:
        rules = get_premarket_rules_for_firm(firm_key)
        assert rules and rules["firm_name"] == firm_key


def test_no_prefix_is_ambiguous_across_firms():
    owners: dict[str, str] = {}
    for firm_key, rules in PROP_FIRM_PREMARKET_RULES.items():
        for prefix in rules["account_prefixes"]:
            assert prefix.upper() not in owners, (prefix, owners.get(prefix.upper()), firm_key)
            owners[prefix.upper()] = firm_key
    keys = list(owners)
    for a in keys:
        for b in keys:
            if a != b and b.startswith(a):
                assert owners[a] == owners[b], f"{a} ({owners[a]}) shadows {b} ({owners[b]})"


@pytest.mark.parametrize("account", SIM_ACCOUNTS)
def test_sim_accounts_do_not_resolve(account):
    assert get_premarket_rules_for_account(account) is None


def test_none_account_name_does_not_raise():
    assert get_premarket_rules_for_account(None) is None  # type: ignore[arg-type]


def test_firm_identity_wins_over_account_name():
    # A firm-key caller is authoritative even when the name is non-standard.
    rules = get_premarket_rules_for_account("SomeRenamedAccount", firm="Bulenox ")
    assert rules and rules["firm_name"] == "bulenox"
    # Firm key overrides a name that would prefix-match another firm.
    rules = get_premarket_rules_for_account("APEX-1", firm="goat")
    assert rules and rules["firm_name"] == "goat"


def test_unknown_firm_falls_back_to_account_prefix():
    rules = get_premarket_rules_for_account("BX-M103090050562", firm="not-a-firm")
    assert rules and rules["firm_name"] == "bulenox"
    assert get_premarket_rules_for_account("SimRalph-1", firm="not-a-firm") is None
    assert get_premarket_rules_for_firm(None) is None
    assert get_premarket_rules_for_firm("") is None


def test_positional_single_arg_signature_unchanged():
    # PreMarketCheck calls get_premarket_rules_for_account(prop_acct) positionally.
    rules = get_premarket_rules_for_account("APEX2573690000054")
    assert rules["firm_name"] == "apex"
    assert rules["near_expiry_buffer_days"] == 7


# --- known rejection errors -------------------------------------------------

NT_REJECT = "Rejected at RMS - Product code not permissioned (ZB)"


def test_product_not_permissioned_is_known_for_bulenox():
    rules = get_premarket_rules_for_account("BX-M103090050562")
    assert RITHMIC_PRODUCT_NOT_PERMISSIONED in rules["known_rejection_errors"]
    assert is_known_rejection_error(NT_REJECT, firm="bulenox")
    assert is_known_rejection_error(NT_REJECT)  # firm-agnostic scan


@pytest.mark.parametrize(
    "text",
    [NT_REJECT, NT_REJECT.upper(), NT_REJECT.lower(), "product code not permissioned"],
)
def test_reject_match_is_case_insensitive_substring(text):
    assert is_known_rejection_error(text, firm="bulenox")


def test_product_not_permissioned_on_bulenox_firm_config():
    for size, cfg in BULENOX_ACCOUNTS.items():
        assert RITHMIC_PRODUCT_NOT_PERMISSIONED in cfg.known_rejection_errors, size


def test_existing_known_rejections_still_classified():
    assert is_known_rejection_error(
        "Liquidation only contract is about to be expired", firm="apex"
    )
    assert is_known_rejection_error(
        "Real-time market data required to trade this contract", firm="mffu"
    )


@pytest.mark.parametrize("text", [None, "", "   ", "Order accepted", "Insufficient margin"])
def test_unrelated_or_empty_text_is_not_known(text):
    assert not is_known_rejection_error(text)  # type: ignore[arg-type]


def test_firm_scoped_check_does_not_leak_other_firms():
    assert not is_known_rejection_error(NT_REJECT, firm="apex")
    assert not is_known_rejection_error(NT_REJECT, firm="not-a-firm")
