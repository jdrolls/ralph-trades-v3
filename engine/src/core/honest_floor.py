"""Honest fresh-score floor for the funded-candidate picker (issue #862, audit epic #826, C1).

The funded/PA candidate ranking source is ``winner_firm_scores``. It has TWO nightly
producers — ``scripts/score_winners_for_firms.py`` and ``scripts/firm_score_worker.py``
— and read-side consumers (leaderboard/candidate APIs) that trust row PRESENCE. Both
producers historically selected candidates by the STORED ``winners.apex_potential_score``,
which for pre-#827 winners is look-ahead-INFLATED. The causal re-backtest already lands
honest metrics in ``winners.fresh_*`` (weekly, ``scripts/refresh_winner_scores.py``).

To make "a strategy the causal engine says loses money is never picked" durable, the
honest floor must be enforced at EVERY producer (else one resurrects the rows the other
demotes). This module is the SINGLE predicate all producers share, so they can never
drift. The canonical columns (apex_potential_score / profit_factor / sharpe_ratio) are
never overwritten — they stay as the historical discovery baseline.
"""

DEFAULT_MIN_FRESH_PF = 1.0     # exclude winners whose causal fresh_profit_factor < this (net-losing)
DEFAULT_MIN_FRESH_SCORE = 0.0  # 0 => the fresh_score floor is OFF by default (PF floor is the gate)


def fails_honest_floor(
    fresh_score,
    fresh_pf,
    min_fresh_score: float,
    min_fresh_pf: float,
    require_fresh: bool,
) -> bool:
    """Return True if a winner must be EXCLUDED from funded scoring on honest metrics.

    THE single honest-floor predicate — reused verbatim by both producers'
    candidate selection and the demotion sweep, so they can never disagree.

    A winner is excluded when ANY holds:
      * known-losing: a non-NULL causal ``fresh_profit_factor`` below ``min_fresh_pf``
        (default 1.0 — the causal re-backtest says it loses money);
      * below-floor: ``min_fresh_score`` > 0 and a non-NULL ``fresh_score`` below it;
      * unverified (fail-closed only): ``require_fresh`` is set and EITHER honest metric
        is missing (``fresh_score`` or ``fresh_profit_factor`` is None) — under
        fail-closed we never pick a winner whose profitability is unknown.

    A winner with NULL fresh metrics is NOT excluded by default (fail-OPEN) — it is
    merely ranked last (``ORDER BY fresh_score DESC NULLS LAST``) and the caller
    surfaces a loud coverage-gap count so a stale re-score cadence is never silent.
    Pass ``require_fresh`` to make missing-fresh a hard exclusion instead.
    """
    if fresh_pf is not None and fresh_pf < min_fresh_pf:
        return True
    if min_fresh_score > 0 and fresh_score is not None and fresh_score < min_fresh_score:
        return True
    if require_fresh and (fresh_score is None or fresh_pf is None):
        return True
    return False
