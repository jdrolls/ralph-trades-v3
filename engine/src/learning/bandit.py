"""
Ralph Trades V3 - Thompson Sampling (Multi-Armed Bandit)

Selects which strategy type to test next, balancing:
- Exploitation: Test strategies that have historically worked
- Exploration: Try uncertain strategies to learn
"""

import math
import random
import numpy as np
from typing import Optional
from dataclasses import dataclass

import structlog

log = structlog.get_logger()


@dataclass
class BanditArm:
    """A single arm (strategy/instrument/regime combo) in the bandit."""

    strategy_type_id: str
    instrument_id: str
    regime_id: int
    alpha: float = 1.0  # Beta distribution param (successes + 1)
    beta: float = 1.0  # Beta distribution param (failures + 1)
    total_trials: int = 0
    total_wins: int = 0

    @property
    def win_rate(self) -> float:
        """Estimated win rate."""
        if self.total_trials == 0:
            return 0.5
        return self.total_wins / self.total_trials

    @property
    def uncertainty(self) -> float:
        """Measure of uncertainty (wider distribution = more uncertain)."""
        return 1.0 / (self.alpha + self.beta)

    def sample(self) -> float:
        """
        Sample from the Beta distribution.
        Higher values mean we think this arm is more likely to succeed.
        """
        return np.random.beta(self.alpha, self.beta)

    def update(self, success: bool):
        """Update the distribution after observing a result."""
        if success:
            self.alpha += 1.0
            self.total_wins += 1
        else:
            self.beta += 1.0
        self.total_trials += 1

    def penalize(self, beta_increment: float) -> bool:
        """Issue #838: apply a live-failure pseudo-count.

        A graduated arm whose strategy dies in live trading (degradation /
        exec-verify fail / blowout) increments the Beta *failure* mass WITHOUT
        touching alpha, shifting the posterior toward failure. This is the
        live->discovery feedback the backtest-only reward path never provided.

        Defensive by construction (the guardrail: a bad/missing live signal must
        never corrupt the arm): a non-finite or non-positive increment is a
        graceful no-op, so a NaN/negative penalty can never NaN the posterior or
        inflate the arm.

        Returns True if the penalty was applied, False on a rejected signal.
        """
        if not math.isfinite(beta_increment) or beta_increment <= 0.0:
            return False
        self.beta += beta_increment
        self.total_trials += 1
        return True


class ThompsonSampler:
    """
    Thompson Sampling for strategy/instrument selection.

    Maintains a Beta distribution for each (strategy_type, instrument, regime) combo.
    Selects the next combo to test by sampling from each distribution
    and picking the one with the highest sample.
    """

    def __init__(self):
        self.arms: dict[tuple[str, str, int], BanditArm] = {}

    def _get_key(
        self, strategy_type_id: str, instrument_id: str, regime_id: int
    ) -> tuple:
        return (strategy_type_id, instrument_id, regime_id)

    def get_or_create_arm(
        self, strategy_type_id: str, instrument_id: str, regime_id: int
    ) -> BanditArm:
        """Get existing arm or create a new one with uniform prior."""
        key = self._get_key(strategy_type_id, instrument_id, regime_id)

        if key not in self.arms:
            self.arms[key] = BanditArm(
                strategy_type_id=strategy_type_id,
                instrument_id=instrument_id,
                regime_id=regime_id,
            )

        return self.arms[key]

    def load_from_db(self, weights: list[dict]):
        """
        Load bandit weights from database.

        Args:
            weights: List of dicts with keys: strategy_type_id, instrument_id,
                    regime_id, alpha, beta, total_trials, total_wins
        """
        for w in weights:
            key = self._get_key(
                w["strategy_type_id"], w["instrument_id"], w["regime_id"]
            )
            self.arms[key] = BanditArm(
                strategy_type_id=w["strategy_type_id"],
                instrument_id=w["instrument_id"],
                regime_id=w["regime_id"],
                alpha=w["alpha"],
                beta=w["beta"],
                total_trials=w["total_trials"],
                total_wins=w["total_wins"],
            )

        log.info("bandit_loaded", n_arms=len(self.arms))

    def select_strategy(
        self,
        instrument_id: str,
        regime_id: int,
        available_strategies: list[str],
        exclude_exhausted: Optional[set[str]] = None,
        epsilon: float = 0.0,
    ) -> str:
        """
        Select the next strategy type to test for a given instrument/regime.

        V3.11: Added epsilon-greedy exploration to break rich-get-richer feedback loop.

        Args:
            instrument_id: The instrument we're testing on
            regime_id: The current market regime
            available_strategies: List of strategy type IDs to choose from
            exclude_exhausted: Strategy types that have been fully explored
            epsilon: Exploration rate (0.15 = 15% random selection)

        Returns:
            The strategy_type_id to test next
        """
        if exclude_exhausted:
            available_strategies = [
                s for s in available_strategies if s not in exclude_exhausted
            ]

        if not available_strategies:
            raise ValueError("No strategies available to select")

        # V3.11: Epsilon-greedy exploration
        # Force random exploration epsilon% of the time to break feedback loops
        if epsilon > 0 and random.random() < epsilon:
            selected = random.choice(available_strategies)
            log.debug(
                "bandit_epsilon_exploration",
                instrument=instrument_id,
                regime=regime_id,
                selected=selected,
                epsilon=epsilon,
            )
            return selected

        # Standard Thompson Sampling
        samples = {}

        for strategy_id in available_strategies:
            arm = self.get_or_create_arm(strategy_id, instrument_id, regime_id)
            samples[strategy_id] = arm.sample()

        selected = max(samples, key=samples.get)

        log.debug(
            "bandit_selected",
            instrument=instrument_id,
            regime=regime_id,
            selected=selected,
            sample_value=samples[selected],
        )

        return selected

    def select_instrument(
        self, available_instruments: list[str], regime_id: int, strategy_type_id: str
    ) -> str:
        """
        Select the next instrument to test for a given strategy/regime.

        This allows the system to naturally gravitate toward instruments
        where strategies are working.
        """
        samples = {}

        for instrument_id in available_instruments:
            arm = self.get_or_create_arm(strategy_type_id, instrument_id, regime_id)
            samples[instrument_id] = arm.sample()

        return max(samples, key=samples.get)

    def update(
        self, strategy_type_id: str, instrument_id: str, regime_id: int, success: bool
    ):
        """
        Update the bandit after observing a result.

        Args:
            strategy_type_id: The strategy that was tested
            instrument_id: The instrument it was tested on
            regime_id: The regime during the test
            success: Whether the strategy passed filters
        """
        arm = self.get_or_create_arm(strategy_type_id, instrument_id, regime_id)
        arm.update(success)

        log.debug(
            "bandit_updated",
            strategy=strategy_type_id,
            instrument=instrument_id,
            regime=regime_id,
            success=success,
            new_alpha=arm.alpha,
            new_beta=arm.beta,
        )

    def apply_live_failure(
        self,
        strategy_type_id: str,
        instrument_id: str,
        regime_id: int,
        beta_increment: float,
    ) -> bool:
        """Issue #838: penalize an EXISTING arm after a live failure.

        Unlike ``update``/``get_or_create_arm``, this deliberately does NOT
        create a new arm: a live-failure verdict for a combo the search never
        explored is meaningless and must not fabricate priors. If the arm is
        unknown the call is a graceful no-op (returns False). This closes the
        H12 live->discovery loop without ever corrupting untouched state.
        """
        key = self._get_key(strategy_type_id, instrument_id, regime_id)
        arm = self.arms.get(key)
        if arm is None:
            log.debug(
                "bandit_live_failure_unknown_arm",
                strategy=strategy_type_id,
                instrument=instrument_id,
                regime=regime_id,
            )
            return False

        applied = arm.penalize(beta_increment)
        if applied:
            log.info(
                "bandit_live_failure_applied",
                strategy=strategy_type_id,
                instrument=instrument_id,
                regime=regime_id,
                beta_increment=beta_increment,
                new_alpha=arm.alpha,
                new_beta=arm.beta,
            )
        return applied

    def get_stats(self) -> dict:
        """Get summary statistics for all arms."""
        return {
            "total_arms": len(self.arms),
            "total_trials": sum(a.total_trials for a in self.arms.values()),
            "total_wins": sum(a.total_wins for a in self.arms.values()),
            "arms_with_trials": sum(
                1 for a in self.arms.values() if a.total_trials > 0
            ),
        }

    def get_top_arms(self, n: int = 10) -> list[BanditArm]:
        """Get the top N arms by estimated win rate."""
        arms_with_trials = [a for a in self.arms.values() if a.total_trials >= 5]
        sorted_arms = sorted(arms_with_trials, key=lambda a: a.win_rate, reverse=True)
        return sorted_arms[:n]

    def export_to_db_format(self) -> list[dict]:
        """Export arms to database format for persistence."""
        return [
            {
                "strategy_type_id": arm.strategy_type_id,
                "instrument_id": arm.instrument_id,
                "regime_id": arm.regime_id,
                "alpha": arm.alpha,
                "beta": arm.beta,
                "total_trials": arm.total_trials,
                "total_wins": arm.total_wins,
            }
            for arm in self.arms.values()
        ]


class HierarchicalThompsonSampler:
    """
    V3.11: Hierarchical Thompson Sampling with strategy-level information sharing.

    Two-level structure:
    1. Strategy-level priors: Shared across all instruments/regimes
    2. Instrument-level arms: Specific to each combo

    This enables transfer learning: if "mr" works well on SIL, that information
    propagates to "mr" on other metals, breaking the per-arm silo problem.
    """

    def __init__(self, strategy_prior_weight: float = 0.3):
        """
        Args:
            strategy_prior_weight: How much to weight the strategy-level prior (0-1).
                                   Higher = more transfer learning, less instrument specificity.
        """
        self.strategy_prior_weight = strategy_prior_weight

        # Strategy-level priors (shared across instruments)
        self.strategy_priors: dict[str, BanditArm] = {}

        # Instrument-level arms (specific)
        self.arms: dict[tuple[str, str, int], BanditArm] = {}

    def _get_strategy_prior(self, strategy_type_id: str) -> BanditArm:
        """Get or create strategy-level prior."""
        if strategy_type_id not in self.strategy_priors:
            self.strategy_priors[strategy_type_id] = BanditArm(
                strategy_type_id=strategy_type_id,
                instrument_id="__GLOBAL__",
                regime_id=0,
            )
        return self.strategy_priors[strategy_type_id]

    def _get_key(
        self, strategy_type_id: str, instrument_id: str, regime_id: int
    ) -> tuple:
        return (strategy_type_id, instrument_id, regime_id)

    def get_or_create_arm(
        self, strategy_type_id: str, instrument_id: str, regime_id: int
    ) -> BanditArm:
        """Get existing arm or create a new one with hierarchical prior."""
        key = self._get_key(strategy_type_id, instrument_id, regime_id)

        if key not in self.arms:
            # Initialize with strategy-level prior influence
            strategy_prior = self._get_strategy_prior(strategy_type_id)

            # Blend prior: start with some of the strategy-level evidence
            init_alpha = 1.0 + strategy_prior.alpha * self.strategy_prior_weight
            init_beta = 1.0 + strategy_prior.beta * self.strategy_prior_weight

            self.arms[key] = BanditArm(
                strategy_type_id=strategy_type_id,
                instrument_id=instrument_id,
                regime_id=regime_id,
                alpha=init_alpha,
                beta=init_beta,
            )

        return self.arms[key]

    def select_strategy(
        self,
        instrument_id: str,
        regime_id: int,
        available_strategies: list[str],
        exclude_exhausted: set[str] = None,
        epsilon: float = 0.0,
    ) -> str:
        """
        Select strategy using hierarchical Thompson Sampling.

        The key difference: strategy-level priors influence instrument-level selection,
        enabling transfer learning across instruments.
        """
        if exclude_exhausted:
            available_strategies = [
                s for s in available_strategies if s not in exclude_exhausted
            ]

        if not available_strategies:
            raise ValueError("No strategies available to select")

        # Epsilon-greedy exploration
        if epsilon > 0 and random.random() < epsilon:
            return random.choice(available_strategies)

        samples = {}
        for strategy_id in available_strategies:
            arm = self.get_or_create_arm(strategy_id, instrument_id, regime_id)

            # Blend instrument-level and strategy-level samples
            instrument_sample = arm.sample()
            strategy_prior = self._get_strategy_prior(strategy_id)
            strategy_sample = strategy_prior.sample()

            # Weighted combination
            blended_sample = (
                1 - self.strategy_prior_weight
            ) * instrument_sample + self.strategy_prior_weight * strategy_sample
            samples[strategy_id] = blended_sample

        selected = max(samples, key=samples.get)

        log.debug(
            "hierarchical_bandit_selected",
            instrument=instrument_id,
            regime=regime_id,
            selected=selected,
            sample_value=samples[selected],
        )

        return selected

    def update(
        self, strategy_type_id: str, instrument_id: str, regime_id: int, success: bool
    ):
        """
        Update both instrument-level arm AND strategy-level prior.

        This is the key to transfer learning: wins/losses propagate up to the
        strategy level, influencing future exploration on OTHER instruments.
        """
        # Update instrument-level arm
        arm = self.get_or_create_arm(strategy_type_id, instrument_id, regime_id)
        arm.update(success)

        # Update strategy-level prior (with dampening to avoid overweighting)
        strategy_prior = self._get_strategy_prior(strategy_type_id)
        if success:
            strategy_prior.alpha += 0.5  # Dampened update
            strategy_prior.total_wins += 1
        else:
            strategy_prior.beta += 0.5
        strategy_prior.total_trials += 1

        log.debug(
            "hierarchical_bandit_updated",
            strategy=strategy_type_id,
            instrument=instrument_id,
            regime=regime_id,
            success=success,
            arm_alpha=arm.alpha,
            arm_beta=arm.beta,
            strategy_alpha=strategy_prior.alpha,
            strategy_beta=strategy_prior.beta,
        )

    def get_strategy_rankings(self) -> list[tuple[str, float]]:
        """Get strategy types ranked by their global prior mean."""
        rankings = []
        for strategy_id, prior in self.strategy_priors.items():
            mean = prior.alpha / (prior.alpha + prior.beta)
            rankings.append((strategy_id, mean))
        return sorted(rankings, key=lambda x: x[1], reverse=True)

    def load_from_db(self, weights: list[dict]):
        """Load from database format (same as regular bandit for compatibility)."""
        for w in weights:
            key = self._get_key(
                w["strategy_type_id"], w["instrument_id"], w["regime_id"]
            )
            self.arms[key] = BanditArm(
                strategy_type_id=w["strategy_type_id"],
                instrument_id=w["instrument_id"],
                regime_id=w["regime_id"],
                alpha=w["alpha"],
                beta=w["beta"],
                total_trials=w["total_trials"],
                total_wins=w["total_wins"],
            )

            # Also update strategy-level priors from loaded data
            strategy_prior = self._get_strategy_prior(w["strategy_type_id"])
            strategy_prior.alpha += w["total_wins"] * 0.1
            strategy_prior.beta += (w["total_trials"] - w["total_wins"]) * 0.1

        log.info(
            "hierarchical_bandit_loaded",
            n_arms=len(self.arms),
            n_strategies=len(self.strategy_priors),
        )

    def export_to_db_format(self) -> list[dict]:
        """Export arms to database format for persistence."""
        return [
            {
                "strategy_type_id": arm.strategy_type_id,
                "instrument_id": arm.instrument_id,
                "regime_id": arm.regime_id,
                "alpha": arm.alpha,
                "beta": arm.beta,
                "total_trials": arm.total_trials,
                "total_wins": arm.total_wins,
            }
            for arm in self.arms.values()
        ]
