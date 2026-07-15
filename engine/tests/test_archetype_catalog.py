"""Pure, deterministic #1098 catalog/fingerprint tests; no database access."""
import importlib.util
import os

PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "archetype_catalog.py")
spec = importlib.util.spec_from_file_location("archetype_catalog_test", PATH)
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)

def row(strategy, sl=16, supply=10, edge=10, **extra):
    return {"instrument_id": "MNQ.v.0", "contract_size": .5, "strategy_type_id": strategy,
            "slippage_tier": "aggressive" if strategy in {"rsi_bounce", "vwap_bands", "micro_scalp", "bb_fade", "grid_scalp"} else "standard",
            "sl_ticks": sl, "supply": supply, "edge_validated_supply": edge, **extra}

def test_all_campaign_strategies_and_mechanic_branches_are_catalogued():
    strategies = ["orb", "trend", "trend_mtf", "mr", "donchian", "va", "keltner", "bb_squeeze", "stoch_pop", "session_mom", "rsi_bounce", "vwap_bands", "micro_scalp", "bb_fade", "grid_scalp"]
    keys = {e["key"] for e in catalog.build_catalog([row(s) for s in strategies])["entries"]}
    assert any("stop_breakout" in k for k in keys)
    assert any("limit_scalp" in k for k in keys)
    assert any("type:trend" in k for k in keys)

def test_key_and_fingerprint_semantics_are_stable_and_material():
    assert catalog.derive_key(row("orb", 12)) == catalog.derive_key(row("orb", 16))
    assert catalog.derive_key(row("orb", 12)) != catalog.derive_key(row("orb", 30))
    fp = catalog.execution_fingerprint(catalog.derive_key(row("orb")))
    changed = dict(catalog.SEMANTIC_COMPONENTS); changed["executor_order_translation"] = "vNEXT"
    assert fp == catalog.execution_fingerprint(catalog.derive_key(row("orb")))
    assert fp != catalog.execution_fingerprint(catalog.derive_key(row("orb")), changed)

def test_lifecycle_no_calendar_expiry_and_deterministic_model():
    data = [row("orb", supply=0, edge=0), row("trend", supply=10, edge=0), row("mr", certifying=True), row("va", certified=True)]
    states = {x["state"] for x in catalog.build_catalog(data)["entries"]}
    assert states == {"blocked", "candidate_backed", "certifying", "certified"}
    assert catalog.build_catalog(data) == catalog.build_catalog(list(reversed(data)))

def test_explicit_theoretical_target_is_not_hidden_by_zero_candidate_supply():
    entry = catalog.build_catalog([row("orb", supply=0, edge=0, theoretical=True)])["entries"][0]
    assert entry["state"] == "theoretical"
    assert entry["blocker"] == "no_supply"

def test_unknown_versions_fail_loud():
    try: catalog.execution_fingerprint("x", key_schema_version="unknown/v9")
    except ValueError: pass
    else: assert False
