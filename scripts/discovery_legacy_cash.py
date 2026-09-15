"""Prior-only legacy economic baseline for the #1930 experiment.

The baseline is deliberately counterfactual: it uses the documented $59
evaluation fee and $0 activation fee, rather than claiming a historical quote.
It accepts only paths ending before the decision and never reads future
outcomes.
"""
from __future__ import annotations

from dataclasses import replace


def prior_legacy_cash_baseline(prior_paths, evaluation_config, decision_session_day: int,
                               instrument: str, strategy_contracts: float) -> dict:
    from src.core.apex_evaluation_product import RULE_SOURCES, purchased_apex_50k_contracts
    from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
    from src.core.pa_lifecycle import TradePath
    if isinstance(decision_session_day, bool) or not isinstance(decision_session_day, int):
        raise ValueError("decision_session_day must be an integer")
    if any(not isinstance(path, TradePath) or path.session_day >= decision_session_day for path in prior_paths):
        raise ValueError("legacy baseline paths must be TradePath rows strictly before decision")
    if evaluation_config.drawdown_type != "intraday":
        raise ValueError("legacy baseline requires the current Apex intraday evaluation contract")
    evaluation, funded_contract = purchased_apex_50k_contracts(float(strategy_contracts), platform="tradovate")
    if evaluation != evaluation_config:
        # The caller's config remains authoritative, but product lifecycle must
        # match the same account/rule family and cannot be silently substituted.
        if (evaluation_config.account_size != evaluation.account_size
                or evaluation_config.profit_target != evaluation.profit_target
                or evaluation_config.trailing_drawdown != evaluation.trailing_drawdown):
            raise ValueError("evaluation config does not match Apex 50K intraday product")
    funded_config = replace(evaluation_config, daily_loss_limit=funded_contract.daily_loss_limit,
                            eval_max_contracts=evaluation_config.pa_max_contracts)
    paths = tuple(prior_paths)
    eligible = [index for index, path in enumerate(paths)
                if path.session_day + 89 <= decision_session_day - 1]
    if not eligible:
        return {"status": "unavailable", "reason": "no_complete_prior_90_day_starts", "sample_count": 0,
                "fee_scenario": {"evaluation_fee": 59.0, "activation_fee": 0.0, "quote_status": "modeled_counterfactual"}}
    mask = tuple(True for _ in eligible)
    batch = evaluate_fresh_attempt_batch(
        paths, tuple(eligible), mask, evaluation, paths, funded_contract,
        evaluation_fee=59.0, activation_fee=0.0,
        evaluation_rule_version="apex-50k-intraday-tradovate-counterfactual-v1",
        evidence=tuple(RULE_SOURCES) + ("modeled fee scenario: evaluation $59, activation $0; not a historical quote",),
        horizon_days=30, cash_horizon_days=90, economic_context="new_purchase",
        strategy_identity=f"historical-baseline:{instrument};contracts:{float(strategy_contracts):g}",
        funded_config=funded_config, data_end_day=decision_session_day - 1,
    )
    result = batch.to_dict()
    result.update({"status": "observed", "baseline": "legacy_cash_prior_only", "sample_count": len(eligible),
                   "fee_scenario": {"evaluation_fee": 59.0, "activation_fee": 0.0, "quote_status": "modeled_counterfactual"},
                   "decision_session_day": decision_session_day, "instrument": instrument,
                   "strategy_contracts": float(strategy_contracts)})
    return result
