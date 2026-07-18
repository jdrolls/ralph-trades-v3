"""#1097 exhaustive and property-style executor canary routing proofs."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from src.live.feature_router import FeatureRouter, feature_enabled


ROLES = ("live", "bench", "test")
REVISIONS = ("stable", "canary")
PHASES = ("disabled", "canary", "stable")


EXPECTED = {
    # Live ignores executor_revision and consumes only fully rolled-out flags.
    ("live", "stable", "disabled"): False,
    ("live", "stable", "canary"): False,
    ("live", "stable", "stable"): True,
    ("live", "canary", "disabled"): False,
    ("live", "canary", "canary"): False,
    ("live", "canary", "stable"): True,
    # Bench/test stable revision receives stable features only.
    ("bench", "stable", "disabled"): False,
    ("bench", "stable", "canary"): False,
    ("bench", "stable", "stable"): True,
    ("test", "stable", "disabled"): False,
    ("test", "stable", "canary"): False,
    ("test", "stable", "stable"): True,
    # Designated non-live seats receive canary plus stable features.
    ("bench", "canary", "disabled"): False,
    ("bench", "canary", "canary"): True,
    ("bench", "canary", "stable"): True,
    ("test", "canary", "disabled"): False,
    ("test", "canary", "canary"): True,
    ("test", "canary", "stable"): True,
}


@pytest.mark.parametrize(
    ("role", "executor_revision", "phase"),
    [(role, revision, phase) for role in ROLES for revision in REVISIONS for phase in PHASES],
)
def test_exhaustive_truth_table(role: str, executor_revision: str, phase: str) -> None:
    router = FeatureRouter({"feature": phase})
    assert router.enabled(
        "feature", role=role, executor_revision=executor_revision
    ) is EXPECTED[(role, executor_revision, phase)]


def test_critical_isolation_examples_are_explicit() -> None:
    canary = FeatureRouter({"feature": "canary"})
    disabled = FeatureRouter({"feature": "disabled"})
    stable = FeatureRouter({"feature": "stable"})

    # (a) A real seat can never opt into canary, even with a corrupted cohort.
    assert canary.enabled("feature", role="live", executor_revision="stable") is False
    assert canary.enabled("feature", role="live", executor_revision="canary") is False
    # (b), (c): live gets neither disabled nor canary; stable rollout is allowed.
    assert disabled.enabled("feature", role="live", executor_revision="stable") is False
    assert stable.enabled("feature", role="live", executor_revision="stable") is True
    # (d), (e): canary phase is restricted to a designated non-live seat.
    assert canary.enabled("feature", role="bench", executor_revision="canary") is True
    assert canary.enabled("feature", role="bench", executor_revision="stable") is False


def test_unknown_and_malformed_inputs_fail_closed() -> None:
    router = FeatureRouter({"known": "canary", "bad_phase": "preview"})

    assert router.enabled("unknown", role="bench", executor_revision="canary") is False
    assert router.enabled("bad_phase", role="bench", executor_revision="canary") is False
    assert router.enabled("", role="bench", executor_revision="canary") is False
    assert router.enabled(None, role="bench", executor_revision="canary") is False  # type: ignore[arg-type]
    assert router.enabled("known", role="production", executor_revision="canary") is False
    assert router.enabled("known", role=None, executor_revision="canary") is False  # type: ignore[arg-type]
    assert router.enabled("known", role="bench", executor_revision="preview") is False
    assert router.enabled("known", role="bench", executor_revision=None) is False  # type: ignore[arg-type]
    assert router.enabled("known", role="bench", executor_revision=[]) is False  # type: ignore[arg-type]
    assert FeatureRouter({"known": []}).enabled(  # type: ignore[dict-item]
        "known", role="bench", executor_revision="canary"
    ) is False
    assert FeatureRouter([]).enabled(  # type: ignore[arg-type]
        "known", role="bench", executor_revision="canary"
    ) is False


def test_feature_enabled_reads_strategy_fields_and_fails_closed() -> None:
    router = FeatureRouter({"known": "canary"})
    canary = SimpleNamespace(role="bench", executor_revision="canary")
    missing_revision = SimpleNamespace(role="bench")

    assert feature_enabled(router, "known", canary) is True
    assert feature_enabled(router, "known", missing_revision) is False
    assert feature_enabled(None, "known", canary) is False


def test_random_populations_never_route_nonstable_feature_to_live() -> None:
    """Fast-check-style deterministic populations pin the universal invariant."""
    rng = random.Random(1097)
    nonstable_phases = ("disabled", "canary", "preview", "", None)
    revisions = ("stable", "canary", "preview", "", None)

    for _ in range(500):
        population_size = rng.randint(1, 75)
        flags = {
            f"feature_{i}": rng.choice(nonstable_phases)
            for i in range(rng.randint(1, 12))
        }
        router = FeatureRouter(flags)  # type: ignore[arg-type]
        feature_names = list(flags) + ["unknown_feature"]

        population = [
            {
                "role": rng.choice(ROLES),
                "executor_revision": rng.choice(revisions),
            }
            for _ in range(population_size)
        ]
        # Force every generated population to contain at least one real seat.
        population[0]["role"] = "live"

        for seat in population:
            if seat["role"] != "live":
                continue
            for feature_name in feature_names:
                assert router.enabled(
                    feature_name,
                    role="live",
                    executor_revision=seat["executor_revision"],  # type: ignore[arg-type]
                ) is False
