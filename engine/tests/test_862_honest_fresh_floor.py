"""Issue #862 (audit epic #826, C1): honest fresh-score floor for the funded picker.

`score_winners_for_firms.py` now RANKS + GATES funded candidates on the causal
`winners.fresh_*` columns instead of the look-ahead-inflated stored
`apex_potential_score`. `fails_honest_floor` is THE single predicate driving both
the candidate-selection exclusion and the demotion sweep, so it is the correct unit
to pin. The decisive cases are the *plumbing-correct-but-losing* rows — a winner
whose stored apex is 100 but whose causal `fresh_profit_factor` is < 1.0 (it loses
money): the pre-#862 picker would rank it top; the floor must exclude it.
"""

import sys
import os
import types as _types

# --- sibling-pollution immunity (graduated FixIssue gotcha) ---
# Sibling tests replace numpy/pandas/sqlalchemy/src.* in sys.modules with MagicMocks
# at import time; pytest collects ALL test modules, so drop every MagicMock-contaminated
# entry for our deps (real modules kept) so the imports below resolve to REAL source and
# this test is collection-order independent.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ENGINE = os.path.join(_HERE, "..")
_SCRIPTS = os.path.join(_HERE, "..", "..", "scripts")
for _path in (_SCRIPTS, _ENGINE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

for _prefix in ("numpy", "pandas", "sqlalchemy", "src"):
    for _k in [k for k in list(sys.modules) if k == _prefix or k.startswith(_prefix + ".")]:
        if not isinstance(sys.modules[_k], _types.ModuleType):  # MagicMock, not a real module
            del sys.modules[_k]

import pytest  # noqa: E402

# The canonical single source shared by BOTH funded-candidate producers
# (score_winners_for_firms.py and firm_score_worker.py), so they can never drift.
from src.core.honest_floor import (  # noqa: E402
    fails_honest_floor,
    DEFAULT_MIN_FRESH_PF,
    DEFAULT_MIN_FRESH_SCORE,
)


# Defaults: PF floor 1.0 active, score floor OFF, fail-open on missing fresh.
def _defaults(fresh_score, fresh_pf, require_fresh=False):
    return fails_honest_floor(
        fresh_score, fresh_pf,
        DEFAULT_MIN_FRESH_SCORE, DEFAULT_MIN_FRESH_PF, require_fresh,
    )


# --- The plumbing-correct-but-losing cases (real ralph-live live-seat values) ---
# apex_potential_score for all of these is 84-100 (they LOOK elite); fresh_pf is the
# honest causal signal. The floor must EXCLUDE every net-losing one.
@pytest.mark.parametrize(
    "wid, fresh_score, fresh_pf, expect_excluded",
    [
        ("2398ffa4", 0.0, 0.84, True),   # orb: apex 100, fresh_pf 0.84 -> LOSING -> excluded
        ("4e6b6f75", 0.0, 0.48, True),   # donchian: apex 99.2, fresh_pf 0.48 -> excluded
        ("616dadb7", 0.0, 0.34, True),   # orb: apex 84.5, fresh_pf 0.34 -> excluded
        ("b98a36d1", 0.0, 0.94, True),   # stoch_pop: fresh_pf 0.94 (<1) -> excluded
        ("8cb024dd", 23.2, 1.52, False),  # orb: fresh_pf 1.52 -> profitable -> kept
        ("b6e099c8", 67.0, 3.29, False),  # donchian: fresh_pf 3.29 -> kept
        ("5e200c7c", 8.1, 1.11, False),  # trend_mtf: fresh_pf 1.11 -> kept
    ],
)
def test_default_floor_excludes_losing_live_seats(wid, fresh_score, fresh_pf, expect_excluded):
    assert _defaults(fresh_score, fresh_pf) is expect_excluded, wid


def test_pf_boundary_is_strict():
    # Exactly at the floor is NOT excluded; a hair below is.
    assert _defaults(50.0, 1.0) is False
    assert _defaults(50.0, 0.999) is True


def test_missing_fresh_is_fail_open_by_default():
    # No honest re-score yet -> NOT excluded by default (ranked last, surfaced as a
    # coverage-gap count by the caller), so the picker never starves on a lagging cadence.
    assert _defaults(None, None) is False
    assert _defaults(None, 5.0) is False  # pf present & winning; score missing -> kept


def test_require_fresh_is_fail_closed():
    # --require-fresh: a winner is excluded unless BOTH honest metrics are present
    # (profitability unknown => never pick under fail-closed). (Forge/Engineer LOW.)
    assert fails_honest_floor(None, None, 0.0, 1.0, True) is True
    assert fails_honest_floor(None, 5.0, 0.0, 1.0, True) is True   # fresh_score None -> excluded
    assert fails_honest_floor(30.0, None, 0.0, 1.0, True) is True  # fresh_pf None -> excluded (hardened)
    assert fails_honest_floor(30.0, 5.0, 0.0, 1.0, True) is False  # both present & winning -> kept


def test_score_floor_off_by_default_pf_only():
    # Default min_fresh_score == 0 -> a low/zero fresh_score does NOT exclude a
    # profitable winner; only the PF floor gates.
    assert _defaults(0.0, 1.5) is False
    assert _defaults(0.0, 2.0) is False


def test_score_floor_when_enabled():
    # With an explicit score floor, a below-floor fresh_score excludes even a
    # profitable (pf>=1) winner.
    assert fails_honest_floor(23.2, 1.52, 30.0, 1.0, False) is True   # score 23.2 < 30
    assert fails_honest_floor(35.0, 1.52, 30.0, 1.0, False) is False  # score 35 >= 30
    # Score floor with NULL fresh_score is NOT tripped (only non-NULL is compared).
    assert fails_honest_floor(None, 2.0, 30.0, 1.0, False) is False


def test_pf_floor_disabled_with_zero():
    # --min-fresh-pf 0 turns the PF floor off; a losing winner then passes (score floor
    # may still gate if enabled).
    assert fails_honest_floor(0.0, 0.5, 0.0, 0.0, False) is False


def test_defaults_are_the_documented_values():
    assert DEFAULT_MIN_FRESH_PF == 1.0
    assert DEFAULT_MIN_FRESH_SCORE == 0.0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
