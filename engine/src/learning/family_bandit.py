"""
Family-Aware Thompson Sampling for Ralph V3.5

Two-level bandit:
1. Meta-bandit selects family based on phase effectiveness
2. Instrument-level bandit selects within family

This enables intelligent exploration across asset classes
while still focusing on individual instruments.
"""

from collections import defaultdict
from typing import Optional, Dict, List, Tuple
import numpy as np
import structlog

log = structlog.get_logger()

FAMILIES = ["indices", "metals", "energy", "currencies", "rates"]


class FamilyAwareBandit:
    """
    Two-level Thompson Sampling:
    1. First, select a family (meta-bandit)
    2. Then, select instrument/strategy within family

    The family-level bandit learns which asset classes are most
    productive for the current phase/strategy, allowing the system
    to focus exploration where it's most likely to find winners.
    """

    def __init__(self, db_session=None):
        self.db = db_session
        # Family-level priors (Beta distribution params)
        self.family_alpha = defaultdict(lambda: 1.0)
        self.family_beta = defaultdict(lambda: 1.0)

        # Track per-family metrics
        self.family_runs = defaultdict(int)
        self.family_wins = defaultdict(int)

    def load_from_db(self):
        """Load family stats from database if available."""
        if self.db is None:
            return

        try:
            from sqlalchemy import text

            result = self.db.execute(
                text(
                    "SELECT family, bandit_alpha, bandit_beta, total_runs, total_winners "
                    "FROM family_stats"
                )
            )
            for row in result:
                self.family_alpha[row.family] = row.bandit_alpha
                self.family_beta[row.family] = row.bandit_beta
                self.family_runs[row.family] = row.total_runs
                self.family_wins[row.family] = row.total_winners
            log.debug("loaded_family_stats", families=len(self.family_alpha))
        except Exception as e:
            log.warning("failed_to_load_family_stats", error=str(e))

    def save_to_db(self):
        """Persist family stats to database."""
        if self.db is None:
            return

        try:
            from sqlalchemy import text

            for family in FAMILIES:
                self.db.execute(
                    text("""
                    UPDATE family_stats SET
                        bandit_alpha = :alpha,
                        bandit_beta = :beta,
                        total_runs = :runs,
                        total_winners = :wins,
                        last_updated = NOW()
                    WHERE family = :family
                """),
                    {
                        "family": family,
                        "alpha": self.family_alpha[family],
                        "beta": self.family_beta[family],
                        "runs": self.family_runs[family],
                        "wins": self.family_wins[family],
                    },
                )
            self.db.commit()
            log.debug("saved_family_stats")
        except Exception as e:
            log.warning("failed_to_save_family_stats", error=str(e))

    def select_family(self) -> str:
        """Thompson Sampling across families."""
        samples = {}
        for family in FAMILIES:
            samples[family] = np.random.beta(
                self.family_alpha[family], self.family_beta[family]
            )
        selected = max(samples, key=samples.get)
        log.debug("family_selected", family=selected, samples=samples)
        return selected

    def select_family_weighted(self, strategy_type: str = None) -> str:
        """
        Select family with optional strategy-type weighting.

        Some strategies work better on certain families (e.g., session_mom
        is best on currencies). This incorporates that prior knowledge.
        """
        # Get base Thompson samples
        samples = {}
        for family in FAMILIES:
            samples[family] = np.random.beta(
                self.family_alpha[family], self.family_beta[family]
            )

        # Apply strategy-specific priors if available
        if strategy_type:
            try:
                from src.strategies import get_strategy, strategy_exists

                if strategy_exists(strategy_type):
                    strategy = get_strategy(strategy_type)
                    best_families = getattr(strategy, "best_families", [])
                    for family in best_families:
                        if family in samples:
                            # Boost families that the strategy prefers
                            samples[family] *= 1.5
            except (ValueError, ImportError):
                pass

        selected = max(samples, key=samples.get)
        log.debug(
            "family_selected_weighted",
            family=selected,
            strategy_type=strategy_type,
            samples=samples,
        )
        return selected

    def update_family(self, family: str, won: bool):
        """Update family-level bandit after a run."""
        self.family_runs[family] += 1

        if won:
            self.family_alpha[family] += 1
            self.family_wins[family] += 1
        else:
            self.family_beta[family] += 1

        log.debug(
            "family_bandit_updated",
            family=family,
            won=won,
            alpha=self.family_alpha[family],
            beta=self.family_beta[family],
        )

    def get_family_stats(self) -> Dict[str, dict]:
        """Get current family bandit statistics."""
        stats = {}
        for family in FAMILIES:
            alpha = self.family_alpha[family]
            beta = self.family_beta[family]
            stats[family] = {
                "alpha": alpha,
                "beta": beta,
                "mean": alpha / (alpha + beta),
                "trials": int(alpha + beta - 2),
                "runs": self.family_runs[family],
                "wins": self.family_wins[family],
                "win_rate": self.family_wins[family] / max(1, self.family_runs[family]),
            }
        return stats

    def get_family_ranking(self) -> List[Tuple[str, float]]:
        """
        Rank families by their current Thompson Sampling mean.
        Returns list of (family, mean) sorted descending.
        """
        stats = self.get_family_stats()
        ranking = [(f, s["mean"]) for f, s in stats.items()]
        return sorted(ranking, key=lambda x: x[1], reverse=True)

    def reset_family(self, family: str):
        """Reset a family's bandit to uniform prior."""
        self.family_alpha[family] = 1.0
        self.family_beta[family] = 1.0
        self.family_runs[family] = 0
        self.family_wins[family] = 0
        log.info("family_bandit_reset", family=family)

    def decay_all(self, factor: float = 0.95):
        """
        Apply decay to all family stats.

        This prevents the bandit from becoming too certain about
        any family, allowing it to re-explore as market conditions change.
        """
        for family in FAMILIES:
            self.family_alpha[family] = max(1.0, self.family_alpha[family] * factor)
            self.family_beta[family] = max(1.0, self.family_beta[family] * factor)
        log.debug("family_bandits_decayed", factor=factor)
