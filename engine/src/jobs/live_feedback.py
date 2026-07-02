"""
Live -> Discovery Feedback (Issue #838 / H12)

Closes the missing feedback loop between LIVE outcomes and the discovery bandit.

Background
----------
Every ``bandit.update`` reward site lives in ``main.py`` and is rewarded by an
in-sample BACKTEST pass. Live P&L, exec-verify verdicts, and degradation never
touch the bandit priors, so the search self-reinforces around its own simulator
artifacts: an arm whose graduates repeatedly die live keeps its inflated alpha
forever (audit defect #4 / H12).

This job feeds the live-eval / degradation verdict — ``winner_performance.
degradation_flag``, produced daily by ``jobs/winner_reeval.py`` for graduated
(live-enabled) winners — back into ``bandit_weights`` as a hard Beta pseudo-count.
A graduated arm that degrades live increments its Beta *failure* mass, shifting
the posterior toward failure so the biased backtest can no longer preferentially
re-sample and re-refine a strategy family that dies in production.

Safety contract (the guardrail: a missing/bad live signal must never corrupt the
bandit state)
-----------------------------------------------------------------------------
  * Idempotent — each (winner_id, eval_date) verdict is applied at most once,
    guarded atomically by the ``bandit_live_feedback`` ledger's UNIQUE constraint
    + ``INSERT ... ON CONFLICT DO NOTHING``. A re-run never double-penalizes.
  * Only EXISTING arms are penalized (UPDATE, never INSERT into bandit_weights);
    a verdict for an unknown/unmappable arm is recorded as skipped, never
    fabricates a prior.
  * The penalty is validated finite & positive up-front; an invalid config value
    aborts before any write. ``beta = beta + penalty`` can never NaN the arm.
  * If the ledger table is absent (migration not yet applied) the job logs a
    warning and no-ops rather than crashing the discovery box.
"""

import argparse
import logging
import math
from datetime import datetime
from typing import Optional

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError, OperationalError

from src.config import get_settings
from src.database.connection import get_db

log = logging.getLogger(__name__)


# Candidate verdicts: degraded, GRADUATED (live-enabled or enabled live_strategies)
# winners whose verdict has not yet been fed back into the bandit. The join to
# runs carries the arm's regime_id; winner_mode carries the arm's mode.
_CANDIDATE_SQL = text(
    """
    SELECT wp.winner_id,
           wp.eval_date,
           wp.degradation_reason,
           w.strategy_type_id,
           w.instrument_id,
           w.winner_mode,
           r.regime_id
    FROM winner_performance wp
    JOIN winners w ON w.id = wp.winner_id
    LEFT JOIN runs r ON r.id = w.run_id
    WHERE wp.degradation_flag = TRUE
      AND (
            w.live_enabled = TRUE
            OR w.id IN (SELECT winner_id FROM live_strategies WHERE is_enabled = TRUE)
          )
      AND NOT EXISTS (
            SELECT 1 FROM bandit_live_feedback f
            WHERE f.winner_id = wp.winner_id
              AND f.eval_date = wp.eval_date
          )
    ORDER BY wp.eval_date ASC
    """
)

# Reserve the ledger slot atomically. If the (winner_id, eval_date) verdict was
# already fed back (by a prior run or a concurrent worker) ON CONFLICT DO NOTHING
# returns no row and we skip — the idempotency guarantee.
_LEDGER_INSERT_SQL = text(
    """
    INSERT INTO bandit_live_feedback
        (winner_id, eval_date, strategy_type_id, instrument_id, regime_id,
         mode, beta_penalty, arm_matched, reason)
    VALUES
        (:wid, :edate, :st, :inst, :reg, :mode, :pen, FALSE, :reason)
    ON CONFLICT (winner_id, eval_date) DO NOTHING
    RETURNING id
    """
)

_BANDIT_PENALIZE_SQL = text(
    """
    UPDATE bandit_weights
    SET beta = beta + :pen,
        total_trials = total_trials + 1,
        last_updated = now()
    WHERE strategy_type_id = :st
      AND instrument_id = :inst
      AND regime_id = :reg
      AND mode = :mode
    """
)

_LEDGER_FINALIZE_SQL = text(
    """
    UPDATE bandit_live_feedback
    SET arm_matched = :matched,
        beta_penalty = :pen
    WHERE id = :lid
    """
)


def apply_live_feedback(
    beta_penalty: Optional[float] = None,
    settings=None,
) -> dict:
    """Feed live-degradation verdicts back into the discovery bandit.

    Args:
        beta_penalty: Beta pseudo-counts to add per live failure. Defaults to
            ``settings.ralph_live_failure_beta_penalty``.
        settings: injected Settings (for tests / callers).

    Returns a summary dict; never raises for expected operational conditions
    (missing ledger table, unmappable verdict, absent arm).
    """
    settings = settings or get_settings()
    penalty = (
        beta_penalty
        if beta_penalty is not None
        else settings.ralph_live_failure_beta_penalty
    )

    # Guard the penalty BEFORE any write: a non-finite or non-positive penalty is
    # a config error, not a reason to corrupt priors.
    if penalty is None or not math.isfinite(penalty) or penalty <= 0.0:
        log.error("live_feedback_invalid_penalty: penalty=%r — aborting, no writes", penalty)
        return {"error": f"invalid beta_penalty={penalty!r}", "applied": 0, "skipped": 0}

    # Read candidate verdicts. A missing ledger table (migration not yet applied)
    # must degrade gracefully, not crash the discovery box.
    try:
        with get_db() as db:
            candidates = db.execute(_CANDIDATE_SQL).fetchall()
    except (ProgrammingError, OperationalError) as e:
        log.warning(
            "live_feedback_table_unavailable: %s — skipping (apply migration "
            "v5.2.7_bandit_live_feedback.sql)", e,
        )
        return {"error": "bandit_live_feedback table unavailable", "applied": 0, "skipped": 0}

    applied = 0          # verdicts that shifted an existing arm's posterior
    skipped_unmapped = 0  # verdicts recorded but no arm to update
    skipped_dup = 0       # verdicts already fed back (idempotency)
    errors = 0

    for row in candidates:
        wid = str(row.winner_id)
        edate = row.eval_date
        st = row.strategy_type_id
        inst = row.instrument_id
        reg = row.regime_id
        mode = row.winner_mode
        reason = row.degradation_reason

        # An arm needs all four key components; a missing one means we cannot map
        # the verdict to an arm. We still record the verdict (arm_matched FALSE)
        # so it is never reprocessed, but fabricate nothing.
        mappable = None not in (st, inst, reg, mode)

        try:
            with get_db() as db:
                inserted = db.execute(
                    _LEDGER_INSERT_SQL,
                    {
                        "wid": wid,
                        "edate": edate,
                        "st": st,
                        "inst": inst,
                        "reg": reg,
                        "mode": mode,
                        "pen": penalty if mappable else 0.0,
                        "reason": reason,
                    },
                ).fetchone()

                if inserted is None:
                    # Lost the race / already applied — idempotency guard held.
                    skipped_dup += 1
                    continue

                lid = inserted[0]

                if not mappable:
                    skipped_unmapped += 1
                    log.info(
                        "live_feedback_unmappable_verdict: winner_id=%s eval_date=%s "
                        "strategy=%s instrument=%s regime=%s mode=%s",
                        wid, edate, st, inst, reg, mode,
                    )
                    continue

                result = db.execute(
                    _BANDIT_PENALIZE_SQL,
                    {"pen": penalty, "st": st, "inst": inst, "reg": reg, "mode": mode},
                )
                matched = (result.rowcount or 0) > 0

                # Finalize the ledger row: record whether an arm actually moved,
                # and zero out the recorded penalty when no arm was updated.
                db.execute(
                    _LEDGER_FINALIZE_SQL,
                    {"matched": matched, "pen": penalty if matched else 0.0, "lid": lid},
                )

                if matched:
                    applied += 1
                    log.info(
                        "live_feedback_applied: winner_id=%s strategy=%s instrument=%s "
                        "regime=%s mode=%s beta+=%.3f reason=%s",
                        wid, st, inst, reg, mode, penalty, reason,
                    )
                else:
                    skipped_unmapped += 1
                    log.warning(
                        "live_feedback_no_bandit_arm: winner_id=%s strategy=%s "
                        "instrument=%s regime=%s mode=%s (verdict recorded, no arm updated)",
                        wid, st, inst, reg, mode,
                    )
        except Exception as e:  # noqa: BLE001 — one bad verdict must not sink the batch
            errors += 1
            log.error(
                "live_feedback_verdict_error: winner_id=%s eval_date=%s err=%s",
                wid, edate, e,
            )

    summary = {
        "candidates": len(candidates),
        "applied": applied,
        "skipped_unmapped": skipped_unmapped,
        "skipped_dup": skipped_dup,
        "errors": errors,
        "beta_penalty": penalty,
        "timestamp": datetime.utcnow().isoformat(),
    }
    log.info(
        "live_feedback_complete: candidates=%d applied=%d unmapped=%d dup=%d errors=%d",
        summary["candidates"], applied, skipped_unmapped, skipped_dup, errors,
    )
    return summary


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Ralph #838 — feed live-degradation verdicts back into the discovery bandit"
    )
    parser.add_argument(
        "--beta-penalty",
        type=float,
        default=None,
        help="Override the per-failure Beta pseudo-count (default: config value)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    result = apply_live_feedback(beta_penalty=args.beta_penalty)
    print(result)


if __name__ == "__main__":
    main()
