"""Fail-closed executor feature routing for per-seat canary isolation.

The router is deliberately pure: it owns no database connection, cache refresh,
logging, or mutable rollout state.  Callers replace the whole router when they
load a new ``feature_name -> phase`` snapshot.
"""

from __future__ import annotations

from typing import Any


_KNOWN_PHASES = frozenset({"disabled", "canary", "stable"})
_KNOWN_NON_LIVE_ROLES = frozenset({"bench", "test"})
_KNOWN_REVISIONS = frozenset({"stable", "canary"})


class FeatureRouter:
    """Route executor features from an immutable snapshot of rollout phases."""

    def __init__(self, flags: dict[str, str]):
        # Defensive copy: an operator/cache refresh cannot mutate a router that
        # an in-flight signal is already consulting.  A malformed snapshot is
        # equivalent to no known features (everything disabled).
        try:
            self._flags = dict(flags) if isinstance(flags, dict) else {}
        except Exception:  # malformed mapping snapshot => no known features
            self._flags = {}

    def enabled(
        self,
        feature_name: str,
        *,
        role: str,
        executor_revision: str,
    ) -> bool:
        """Return whether ``feature_name`` is enabled for the exact seat.

        ``role='live'`` is the unconditional money-path boundary: a live seat
        can consume only a fully rolled-out (``stable``) feature.  Its executor
        revision is intentionally irrelevant, so no revision value can opt a
        real seat into a canary phase.
        """
        if not isinstance(feature_name, str) or not feature_name:
            return False
        if not isinstance(role, str):
            return False

        phase = self._flags.get(feature_name)
        if not isinstance(phase, str) or phase not in _KNOWN_PHASES:
            return False

        # HARD RULE: checked before revision routing and never overrideable.
        if role == "live":
            return phase == "stable"

        if role not in _KNOWN_NON_LIVE_ROLES:
            return False
        if (
            not isinstance(executor_revision, str)
            or executor_revision not in _KNOWN_REVISIONS
        ):
            return False

        if phase == "stable":
            return True
        if phase == "canary":
            return executor_revision == "canary"
        return False


def feature_enabled(
    router: Any,
    feature_name: str,
    strategy: Any,
) -> bool:
    """Fail-closed convenience wrapper for a strategy-like object."""
    if not isinstance(router, FeatureRouter):
        return False
    try:
        return router.enabled(
            feature_name,
            role=getattr(strategy, "role"),
            executor_revision=getattr(strategy, "executor_revision"),
        )
    except Exception:  # malformed strategy/proxy properties => feature off
        return False
