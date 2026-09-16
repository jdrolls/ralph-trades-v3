"""Canonical evaluation products eligible for discovery publication.

This catalog is deliberately separate from purchase prices and funded-account
lifecycle contracts.  It identifies the evaluation rule scenario that the
discovery replay can actually model.  Adding a firm here is an evidence change:
the identity must name the exact plan/platform represented by ``FirmConfig``.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.core.apex_evaluation_product import EVALUATION_RULE_VERSION
from src.core.firm_configs import CURRENT_SCORE_VERSION, get_firm_config


@dataclass(frozen=True)
class DiscoveryEvaluationProduct:
    firm: str
    product: str
    plan: str
    account_size: int
    platform: str
    drawdown_type: str
    rule_version: str

    def as_dict(self) -> dict:
        return {
            "status": "modeled_scenario",
            "goal": "evaluation",
            "account_type": "evaluation",
            "firm": self.firm,
            "product": self.product,
            "plan": self.plan,
            "account_size": self.account_size,
            "platform": self.platform,
            "drawdown_type": self.drawdown_type,
            "rule_version": self.rule_version,
        }


def _modeled_rule(firm: str, plan: str) -> str:
    """Bind non-Apex scenarios to the versioned FirmConfig scoring contract."""
    return f"{firm}-{plan}-eval-firm-config-v{CURRENT_SCORE_VERSION}"


# One unambiguous 50K product per eligible coded firm.  Platform and plan names
# come from the repository's verified firm dossiers/config comments.  Research
# publication does not imply that live execution approval or account purchase
# gates have passed; every published row remains ``execution: research_only``.
DISCOVERY_EVALUATION_PRODUCTS: tuple[DiscoveryEvaluationProduct, ...] = (
    DiscoveryEvaluationProduct(
        "apex", "evaluation", "50k-trailing-intraday", 50_000,
        "tradovate", "intraday", EVALUATION_RULE_VERSION,
    ),
    DiscoveryEvaluationProduct(
        "tradeify", "select", "flex-5-day-post-2026-09-01", 50_000,
        "tradovate", "eod",
        _modeled_rule("tradeify", "flex-5-day-post-2026-09-01"),
    ),
    DiscoveryEvaluationProduct(
        "bulenox", "qualification", "option-1", 50_000, "rithmic", "eod",
        _modeled_rule("bulenox", "option-1"),
    ),
    DiscoveryEvaluationProduct(
        "mffu", "evaluation", "flex", 50_000, "tradovate", "eod",
        _modeled_rule("mffu", "flex"),
    ),
    DiscoveryEvaluationProduct(
        "lucid", "evaluation", "lucidflex", 50_000, "tradovate", "eod",
        _modeled_rule("lucid", "lucidflex"),
    ),
    DiscoveryEvaluationProduct(
        "blusky", "evaluation", "premium", 50_000, "tradovate", "eod",
        _modeled_rule("blusky", "premium"),
    ),
    DiscoveryEvaluationProduct(
        "goat", "evaluation", "eod-challenge", 50_000, "tradovate", "eod",
        _modeled_rule("goat", "eod-challenge"),
    ),
    DiscoveryEvaluationProduct(
        "tradeday", "evaluation", "eod", 50_000, "tradovate", "eod",
        _modeled_rule("tradeday", "eod"),
    ),
    DiscoveryEvaluationProduct(
        "blueguardian", "evaluation", "standard-1-step", 50_000,
        "tradovate", "eod", _modeled_rule("blueguardian", "standard-1-step"),
    ),
)


def discovery_product_pairs() -> list[tuple[str, int]]:
    return [(product.firm, product.account_size) for product in DISCOVERY_EVALUATION_PRODUCTS]


def validate_discovery_product_catalog() -> None:
    identities = [(p.firm, p.account_size) for p in DISCOVERY_EVALUATION_PRODUCTS]
    if len(identities) != len(set(identities)):
        raise ValueError("duplicate discovery evaluation product firm/account identity")
    for product in DISCOVERY_EVALUATION_PRODUCTS:
        if product.drawdown_type not in {"intraday", "eod"}:
            raise ValueError(f"unsupported discovery drawdown type: {product.drawdown_type}")
        if not all((product.firm, product.product, product.plan, product.platform, product.rule_version)):
            raise ValueError("incomplete discovery evaluation product identity")
        if product.firm != "apex":
            config = get_firm_config(product.firm, product.account_size)
            if config.firm_name != product.firm or config.account_size != product.account_size \
                    or config.drawdown_type != product.drawdown_type:
                raise ValueError(
                    f"discovery product identity does not match FirmConfig: {product.firm}"
                )


validate_discovery_product_catalog()
