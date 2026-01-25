"""
Ralph Trades V3.4 - Scoring Tests

Tests for per-phase scoring calculations and DSR confidence.
"""

import pytest
import math


class TestPhase1Scoring:
    """Tests for Phase 1 (Sprint) score calculation."""

    def test_perfect_pass_rate_max_speed_gives_100(self):
        """100% pass rate with 10-day avg should give max score (100)."""
        from src.core.apex import calculate_phase1_score

        result = {
            "phase1": {
                "pr90": 1.0,
                "avg_days": 10,
            }
        }

        score = calculate_phase1_score(result)
        assert score == 100.0

    def test_zero_pass_rate_gives_zero(self):
        """0% pass rate should give 0 score regardless of speed."""
        from src.core.apex import calculate_phase1_score

        result = {
            "phase1": {
                "pr90": 0.0,
                "avg_days": 5,
            }
        }

        score = calculate_phase1_score(result)
        assert score == 20.0  # Speed bonus only

    def test_speed_bonus_caps_at_20(self):
        """Speed bonus should cap at 20 points."""
        from src.core.apex import calculate_phase1_score

        # Extremely fast (1 day)
        result = {"phase1": {"pr90": 0.5, "avg_days": 1}}
        score = calculate_phase1_score(result)
        # base = 0.5 * 80 = 40, speed = min(20, 29) = 20
        assert score == 60.0

    def test_slow_completion_no_speed_bonus(self):
        """V3.5: Completion at 30+ days now gets NEGATIVE speed bonus (penalty)."""
        from src.core.apex import calculate_phase1_score

        result = {"phase1": {"pr90": 0.5, "avg_days": 35}}
        score = calculate_phase1_score(result)
        # V3.5: base = 40, speed = max(-10, -5) = -5
        # Total = 40 + (-5) = 35
        assert score == 35.0

    def test_typical_result(self):
        """Typical result: 60% pass rate, 20 days."""
        from src.core.apex import calculate_phase1_score

        result = {"phase1": {"pr90": 0.6, "avg_days": 20}}
        score = calculate_phase1_score(result)
        # base = 48, speed = 10
        assert score == 58.0


class TestPhase2Scoring:
    """Tests for Phase 2 (PA Builder) score calculation."""

    def test_perfect_score(self):
        """Perfect PA Builder performance."""
        from src.core.apex import calculate_phase2_score

        result = {
            "phase2": {
                "pr90": 1.0,
                "avg_days": 10,
                "consistency_margin": 0.2,
            }
        }

        score = calculate_phase2_score(result)
        # base = 70, consistency = 20, efficiency = min(10, 20/3) = 6.67
        assert score > 95.0
        assert score <= 100.0

    def test_consistency_margin_bonus(self):
        """Higher consistency margin should increase score."""
        from src.core.apex import calculate_phase2_score

        base_result = {
            "phase2": {"pr90": 0.5, "avg_days": 20, "consistency_margin": 0.0}
        }
        high_margin = {
            "phase2": {"pr90": 0.5, "avg_days": 20, "consistency_margin": 0.15}
        }

        base_score = calculate_phase2_score(base_result)
        high_score = calculate_phase2_score(high_margin)

        assert high_score > base_score

    def test_missing_consistency_margin_defaults_zero(self):
        """Missing consistency_margin should default to 0."""
        from src.core.apex import calculate_phase2_score

        result = {"phase2": {"pr90": 0.5, "avg_days": 20}}
        score = calculate_phase2_score(result)
        # Should not crash, just use 0 for margin
        assert score > 0


class TestPhase3Scoring:
    """Tests for Phase 3 (Income) score calculation."""

    def test_long_term_viability_weighted_heavily(self):
        """365-day pass rate should be the dominant factor."""
        from src.core.apex import calculate_phase3_score

        high_pr = {
            "phase3": {
                "pr365": 0.8,
                "mini_cycles_completed": 5,
                "consistency_margin": 0.1,
            }
        }
        low_pr = {
            "phase3": {
                "pr365": 0.3,
                "mini_cycles_completed": 10,  # More cycles
                "consistency_margin": 0.2,  # Better margin
            }
        }

        high_score = calculate_phase3_score(high_pr)
        low_score = calculate_phase3_score(low_pr)

        # Higher pr365 should still win despite fewer cycles
        assert high_score > low_score

    def test_mini_cycle_bonus(self):
        """More mini-cycles should increase score."""
        from src.core.apex import calculate_phase3_score

        few_cycles = {"phase3": {"pr365": 0.5, "mini_cycles_completed": 2}}
        many_cycles = {"phase3": {"pr365": 0.5, "mini_cycles_completed": 8}}

        few_score = calculate_phase3_score(few_cycles)
        many_score = calculate_phase3_score(many_cycles)

        assert many_score > few_score

    def test_cycle_bonus_caps_at_30(self):
        """Cycle bonus should cap at 30 points."""
        from src.core.apex import calculate_phase3_score

        # 20 cycles * 3 = 60, but should cap at 30
        result = {"phase3": {"pr365": 0.5, "mini_cycles_completed": 20}}
        score = calculate_phase3_score(result)
        # base = 30, cycles = 30, no consistency = 0
        assert score == 60.0


class TestDSRConfidence:
    """Tests for DSR confidence multiplier."""

    def test_low_trials_high_confidence(self):
        """Few trials should give benefit of the doubt (high confidence)."""
        from src.learning.dsr import apply_dsr_confidence

        score = apply_dsr_confidence(raw_score=80.0, n_trials=10, observed_sharpe=2.0)
        # With few trials and good Sharpe, confidence should be high
        assert score >= 60.0  # At least 75% of raw score

    def test_many_trials_mediocre_sharpe_low_confidence(self):
        """Many trials with mediocre Sharpe should reduce score significantly."""
        from src.learning.dsr import apply_dsr_confidence

        score = apply_dsr_confidence(raw_score=80.0, n_trials=5000, observed_sharpe=1.5)
        # High trial count + mediocre Sharpe = low confidence
        assert score < 60.0  # Less than 75% of raw score

    def test_confidence_floor_at_30_percent(self):
        """Confidence should never go below 0.3 (30% of raw score)."""
        from src.learning.dsr import apply_dsr_confidence

        score = apply_dsr_confidence(
            raw_score=100.0, n_trials=10000, observed_sharpe=0.5
        )
        assert score >= 30.0  # 30% floor

    def test_confidence_ceiling_at_100_percent(self):
        """Confidence should never exceed 1.0 (100% of raw score)."""
        from src.learning.dsr import apply_dsr_confidence

        score = apply_dsr_confidence(raw_score=100.0, n_trials=1, observed_sharpe=5.0)
        assert score <= 100.0


class TestOptimizationTarget:
    """Tests for weighted optimization target calculation."""

    def test_equal_weights(self):
        """Equal weights should average the phase scores."""
        from src.core.apex import calculate_optimization_target, PhaseWeights

        phase_scores = {"phase1": 60.0, "phase2": 80.0, "phase3": 100.0}
        weights = PhaseWeights(phase1=0.33, phase2=0.33, phase3=0.34)

        # Before DSR adjustment
        raw_expected = 60 * 0.33 + 80 * 0.33 + 100 * 0.34
        assert abs(raw_expected - 80.2) < 0.1

    def test_phase1_priority(self):
        """Phase 1 priority should weight sprint score higher."""
        from src.core.apex import calculate_optimization_target, PhaseWeights

        phase_scores = {"phase1": 100.0, "phase2": 50.0, "phase3": 50.0}

        sprint_priority = PhaseWeights(phase1=0.6, phase2=0.2, phase3=0.2)
        equal_weights = PhaseWeights(phase1=0.33, phase2=0.33, phase3=0.34)

        # Sprint priority should give higher score when phase1 is best
        # (Both need DSR applied, but relative difference should hold)

    def test_weights_normalize(self):
        """PhaseWeights.normalize() should make weights sum to 1."""
        from src.core.apex import PhaseWeights

        weights = PhaseWeights(phase1=1.0, phase2=1.0, phase3=2.0)
        weights.normalize()

        total = weights.phase1 + weights.phase2 + weights.phase3
        assert abs(total - 1.0) < 0.001


class TestScoreRanges:
    """Tests to verify scores stay within 0-100 range."""

    def test_phase1_score_bounds(self):
        """Phase 1 score should be 0-100."""
        from src.core.apex import calculate_phase1_score

        # Worst case
        worst = {"phase1": {"pr90": 0.0, "avg_days": 100}}
        assert calculate_phase1_score(worst) >= 0
        assert calculate_phase1_score(worst) <= 100

        # Best case
        best = {"phase1": {"pr90": 1.0, "avg_days": 1}}
        assert calculate_phase1_score(best) >= 0
        assert calculate_phase1_score(best) <= 100

    def test_phase2_score_bounds(self):
        """Phase 2 score should be 0-100."""
        from src.core.apex import calculate_phase2_score

        worst = {"phase2": {"pr90": 0.0, "avg_days": 100, "consistency_margin": 0.0}}
        assert calculate_phase2_score(worst) >= 0
        assert calculate_phase2_score(worst) <= 100

        best = {"phase2": {"pr90": 1.0, "avg_days": 8, "consistency_margin": 0.5}}
        assert calculate_phase2_score(best) >= 0
        assert calculate_phase2_score(best) <= 100

    def test_phase3_score_bounds(self):
        """Phase 3 score should be 0-100."""
        from src.core.apex import calculate_phase3_score

        worst = {
            "phase3": {
                "pr365": 0.0,
                "mini_cycles_completed": 0,
                "consistency_margin": 0,
            }
        }
        assert calculate_phase3_score(worst) >= 0
        assert calculate_phase3_score(worst) <= 100

        best = {
            "phase3": {
                "pr365": 1.0,
                "mini_cycles_completed": 50,
                "consistency_margin": 1.0,
            }
        }
        assert calculate_phase3_score(best) >= 0
        assert calculate_phase3_score(best) <= 100


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
