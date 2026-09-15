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
    import numpy as np
    from src.core.apex import _bounded_start_indices
    from src.core.apex_evaluation_product import EVALUATION_RULE_VERSION, RULE_SOURCES, purchased_apex_50k_contracts
    from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
    from src.core.evaluation_lifecycle import _validate_trade_paths
    from src.core.pa_lifecycle import TradePath
    if isinstance(decision_session_day, bool) or not isinstance(decision_session_day, int):
        raise ValueError("decision_session_day must be an integer")
    paths = tuple(prior_paths)
    _validate_trade_paths(paths)
    if any(not isinstance(path, TradePath) or path.session_day >= decision_session_day for path in paths):
        raise ValueError("legacy baseline paths must be TradePath rows strictly before decision")
    if evaluation_config.drawdown_type != "intraday":
        raise ValueError("legacy baseline requires the current Apex intraday evaluation contract")
    evaluation, funded_contract = purchased_apex_50k_contracts(float(strategy_contracts), platform="tradovate")
    if evaluation != evaluation_config:
        raise ValueError("evaluation config must exactly match Apex 50K intraday product")
    funded_config = replace(evaluation_config, daily_loss_limit=funded_contract.daily_loss_limit,
                            eval_max_contracts=evaluation_config.pa_max_contracts)
    dates = np.asarray([path.session_day for path in paths], dtype=np.int64)
    candidate_dates = np.unique(dates)
    candidate_dates = candidate_dates[candidate_dates >= decision_session_day - 1 - 364]
    starts, _censored, complete_mask = _bounded_start_indices(
        dates, candidate_dates, decision_session_day - 1, 90)
    eligible = [int(start) for start, complete in zip(starts, complete_mask) if complete]
    if not eligible:
        return {"status": "unavailable", "reason": "no_complete_prior_90_day_starts", "sample_count": 0,
                "fee_scenario": {"evaluation_fee": 59.0, "activation_fee": 0.0, "quote_status": "modeled_counterfactual"}}
    mask = tuple(True for _ in eligible)
    batch = evaluate_fresh_attempt_batch(
        paths, tuple(eligible), mask, evaluation, paths, funded_contract,
        evaluation_fee=59.0, activation_fee=0.0,
        evaluation_rule_version=EVALUATION_RULE_VERSION,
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
