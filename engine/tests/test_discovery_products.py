from src.core.discovery_products import DISCOVERY_EVALUATION_PRODUCTS
from src.core.firm_configs import ALL_FIRM_CONFIGS, get_firm_config
from src.core.firm_instrument_matrix import FIRMS


def test_discovery_catalog_covers_exact_eligible_firm_roster():
    firms = [product.firm for product in DISCOVERY_EVALUATION_PRODUCTS]
    assert set(firms) == set(FIRMS) == {"apex", *ALL_FIRM_CONFIGS}
    assert len(firms) == len(set(firms))


def test_discovery_catalog_matches_modeled_firm_risk_identity():
    for product in DISCOVERY_EVALUATION_PRODUCTS:
        config = get_firm_config(product.firm, product.account_size)
        assert config.firm_name == product.firm
        assert product.drawdown_type == config.drawdown_type
        assert product.account_size == 50_000
        assert product.rule_version
        assert config.profit_target > 0
        assert config.trailing_drawdown > 0
        assert config.daily_loss_limit >= 0
        assert config.eval_consistency_threshold >= 0
    assert get_firm_config("goat", 50_000).eval_consistency_equality_fails is True


def test_distinct_platform_and_plan_identities_are_not_apex_copies():
    products = {product.firm: product for product in DISCOVERY_EVALUATION_PRODUCTS}
    assert products["apex"].drawdown_type == "intraday"
    assert products["goat"].drawdown_type == "eod"
    assert products["goat"].plan == "eod-challenge"
    assert products["bulenox"].platform == "rithmic"
    assert products["mffu"].account_size == 50_000
