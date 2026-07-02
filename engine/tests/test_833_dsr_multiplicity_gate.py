"""
Issue #833 (audit H7) — DSR multiplicity correction must actually gate.

Before this fix the Deflated Sharpe Ratio was decorative:

  * `apply_dsr_confidence` / `get_dsr_confidence` clamped `probability_of_skill`
    to a **0.3 floor** and used it only as a *multiplier* on `optimization_score`
    (a score the winner gates never read for pass/fail).
  * It was computed against the **global** trial counter. At realistic global
    trial counts the expected max null Sharpe ≈ √(2·ln N) ≈ 5, so
    `probability_of_skill ≈ 0` for *every* candidate and the multiplier
    saturated at the 0.3 floor — a constant with **zero selective power**.

The fix scopes `n_trials` to the **search cell** (strategy × instrument ×
regime) and gates winner insertion on `deflated_sharpe > 0`. These tests prove
the correction now *discriminates*: it rejects null / over-fit candidates that
previously passed, while genuine edges found in few cell trials survive.
"""

import math

from src.learning.dsr import (
    deflated_sharpe_ratio,
    dsr_gate_verdict,
    get_dsr_confidence,
)


# A trial count representative of the always-on global counter after the engine
# has been drilling for a while (the value save_winner used to pass).
GLOBAL_TRIALS = 50_000


class TestGlobalScopingIsDecorative:
    """Reproduce the defect: global scoping saturates → no selective power."""

    def test_global_confidence_saturates_at_floor_for_everything(self):
        # A genuinely strong strategy and an over-fit weak one both collapse to
        # the identical 0.3 floor under the global counter → the multiplier
        # cannot tell them apart.
        genuine = get_dsr_confidence(n_trials=GLOBAL_TRIALS, observed_sharpe=3.0)
        overfit = get_dsr_confidence(n_trials=GLOBAL_TRIALS, observed_sharpe=1.2)

        assert genuine == 0.3
        assert overfit == 0.3
        assert genuine == overfit  # zero selective power — the whole complaint

    def test_global_deflated_sharpe_rejects_even_a_real_edge(self):
        # Under global scoping a legitimately excellent Sharpe deflates negative,
        # so a `deflated_sharpe > 0` gate keyed on the global count would reject
        # *everything* — useless as a discriminator.
        res = deflated_sharpe_ratio(observed_sharpe=3.0, n_trials=GLOBAL_TRIALS)
        assert res.deflated_sharpe <= 0


class TestCellScopedGateHasSelectivePower:
    """The fix: cell-scoped n_trials makes deflated_sharpe > 0 a real gate."""

    def test_genuine_edge_in_few_cell_trials_passes(self):
        # A real edge (Sharpe 1.8) discovered in only a handful of cell trials
        # clears its own multiplicity hurdle → deflated_sharpe > 0 → accepted.
        res = deflated_sharpe_ratio(observed_sharpe=1.8, n_trials=10)
        assert res.deflated_sharpe > 0

    def test_overfit_arm_drilled_thousands_of_times_is_rejected(self):
        # The audit's failure scenario: the *same* Sharpe found by drilling one
        # arm thousands of times must NOT clear the hurdle — the expected max
        # under the null grows with the cell's own trial count.
        res = deflated_sharpe_ratio(observed_sharpe=1.8, n_trials=5_000)
        assert res.deflated_sharpe <= 0

    def test_same_candidate_verdict_flips_with_scope(self):
        # One candidate, one Sharpe. Global scope rejects it (decorative — it
        # rejects everything); cell scope (few trials) accepts it. This is the
        # selective power that was missing.
        sharpe = 1.8
        global_res = deflated_sharpe_ratio(observed_sharpe=sharpe, n_trials=GLOBAL_TRIALS)
        cell_res = deflated_sharpe_ratio(observed_sharpe=sharpe, n_trials=12)

        assert global_res.deflated_sharpe <= 0  # old behavior: no promotion signal
        assert cell_res.deflated_sharpe > 0  # new behavior: genuine edge survives

    def test_hurdle_is_monotonic_in_cell_trials(self):
        # More drilling of the same cell → strictly harder hurdle → strictly
        # smaller deflated Sharpe for a fixed observed Sharpe. This monotonicity
        # is what gives the gate its anti-overfitting teeth.
        sharpe = 2.0
        deflated_by_trials = [
            deflated_sharpe_ratio(observed_sharpe=sharpe, n_trials=n).deflated_sharpe
            for n in (5, 50, 500, 5_000)
        ]
        assert deflated_by_trials == sorted(deflated_by_trials, reverse=True)
        # And the gate verdict actually flips across the range.
        assert deflated_by_trials[0] > 0
        assert deflated_by_trials[-1] <= 0


class TestGateVerdictHelper:
    """dsr_gate_verdict is the exact reject/accept decision save_winner uses."""

    def test_disabled_flag_never_rejects(self):
        # Backward-safe safety property: with the gate OFF the verdict is ALWAYS
        # None (accept), even for a candidate that would flunk when armed. This
        # is what keeps the default-OFF rollout from changing any behavior.
        assert dsr_gate_verdict(False, observed_sharpe=1.8, cell_trials=5_000) is None
        assert dsr_gate_verdict(False, observed_sharpe=-2.0, cell_trials=5_000) is None
        assert dsr_gate_verdict(False, observed_sharpe=1.8, cell_trials=1) is None

    def test_armed_rejects_overfit(self):
        # Armed + over-fit (Sharpe found after drilling the cell 5000×) → reject
        # (returns the cell-scoped DSRResult, deflated_sharpe <= 0).
        verdict = dsr_gate_verdict(True, observed_sharpe=1.8, cell_trials=5_000)
        assert verdict is not None
        assert verdict.deflated_sharpe <= 0

    def test_armed_accepts_genuine(self):
        # Armed + genuine edge in few cell trials → accept (None).
        assert dsr_gate_verdict(True, observed_sharpe=1.8, cell_trials=10) is None

    def test_armed_first_in_cell_gets_benefit_of_doubt(self):
        # cell_trials <= 1 is clamped to 1 → deflated == observed → positive
        # Sharpe accepted rather than spuriously blocked on an empty cell.
        assert dsr_gate_verdict(True, observed_sharpe=1.5, cell_trials=0) is None
        assert dsr_gate_verdict(True, observed_sharpe=1.5, cell_trials=1) is None

    def test_armed_rejects_negative_sharpe_first_in_cell(self):
        # A non-positive Sharpe never clears the > 0 hurdle, even first-in-cell.
        verdict = dsr_gate_verdict(True, observed_sharpe=-0.5, cell_trials=1)
        assert verdict is not None
        assert verdict.deflated_sharpe <= 0


class TestGateWiringInvariants:
    """Contract the save_winner gate relies on."""

    def test_gate_defaults_off_for_staged_rollout(self):
        # Backward-safe: the rejection gate must ship OFF so it is armed
        # deliberately (issue #833 staged rollout).
        from src.config import Settings

        settings = Settings()
        assert settings.ralph_dsr_gate_enabled is False

    def test_single_trial_cell_gives_benefit_of_the_doubt(self):
        # First candidate in a fresh cell (n_trials <= 1): no multiplicity
        # penalty, deflated_sharpe == observed_sharpe, so a positive Sharpe
        # passes the > 0 gate rather than being spuriously blocked.
        res = deflated_sharpe_ratio(observed_sharpe=1.5, n_trials=1)
        assert math.isclose(res.deflated_sharpe, 1.5)
        assert res.deflated_sharpe > 0
