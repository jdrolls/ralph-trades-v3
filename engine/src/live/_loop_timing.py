"""Bounded, monotonic executor-pass timing with no scheduling side effects."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from time import monotonic
from typing import Callable


_MAX_PHASE_NAME_LENGTH = 128
_MAX_CONTEXT_LENGTH = 96


@dataclass(frozen=True)
class PhaseSample:
    name: str
    elapsed_seconds: float
    outcome: str
    context: str | None = None


class LoopTiming:
    """Collect bounded observation-only timing for executor passes.

    Nested phases make sub-stages visible, but their durations can overlap. Pass
    elapsed time is always measured independently and never derived from totals.
    Every collection with caller-controlled cardinality has an explicit cap.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        slow_pass_seconds: float = 30.0,
        max_slow_passes: int = 16,
        max_samples: int = 128,
        max_phases: int = 32,
        max_active_depth: int = 16,
    ) -> None:
        if slow_pass_seconds < 0 or max_slow_passes < 1:
            raise ValueError("timing limits must be non-negative / positive")
        if min(max_samples, max_phases, max_active_depth) < 1:
            raise ValueError("timing caps must be positive")
        self._clock = clock
        self._slow_pass_seconds = slow_pass_seconds
        self._slow_passes: deque[dict] = deque(maxlen=max_slow_passes)
        self._max_samples = max_samples
        self._max_phases = max_phases
        self._max_active_depth = max_active_depth
        self._pass_started: float | None = None
        # The stack only holds frames whose identity and start time are retained.
        # Deeper nesting is represented by a scalar so caller-controlled nesting
        # cannot grow this collection.
        self._active: list[tuple[str, float, str | None]] = []
        self._active_overflow_depth = 0
        self._samples: list[PhaseSample] = []
        self._phase_totals: dict[str, dict[str, float | int]] = {}
        self._pass_phase_totals: dict[str, dict[str, float | int]] = {}
        self._slowest_by_context: dict[str, dict[str, float | str]] = {}
        self._slowest_sample: PhaseSample | None = None
        self._slowest_context_sample: PhaseSample | None = None
        self._pass_slowest_sample: PhaseSample | None = None
        self._pass_slowest_context_sample: PhaseSample | None = None
        self._completed_passes = 0
        self._sample_overflow = 0
        self._phase_overflow = 0
        self._active_depth_overflow = 0
        self._pass_sample_overflow = 0
        self._pass_phase_overflow = 0
        self._pass_active_depth_overflow = 0

    @property
    def active_name(self) -> str | None:
        return self._active[-1][0] if self._active else None

    def is_active(self, name: str) -> bool:
        """Whether this caller is inside a retained named pass phase."""
        if not isinstance(name, str):
            return False
        normalized_name = name[:_MAX_PHASE_NAME_LENGTH]
        return any(active_name == normalized_name for active_name, _, _ in self._active)

    def begin_pass(self) -> None:
        """Start a pass, finalizing an abandoned prior pass as partial."""
        if self._pass_started is not None:
            self.finish_pass("partial")
        self._pass_started = self._clock()
        self._active = []
        self._active_overflow_depth = 0
        self._samples = []
        self._pass_phase_totals = {}
        self._pass_slowest_sample = None
        self._pass_slowest_context_sample = None
        self._pass_sample_overflow = 0
        self._pass_phase_overflow = 0
        self._pass_active_depth_overflow = 0

    def start(self, name: str, *, context: str | int | None = None) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError("phase name is required")
        if self._pass_started is None:
            self.begin_pass()
        normalized_name = name[:_MAX_PHASE_NAME_LENGTH]
        normalized_context = str(context)[:_MAX_CONTEXT_LENGTH] if context is not None else None
        if len(self._active) >= self._max_active_depth:
            self._active_overflow_depth += 1
            self._active_depth_overflow += 1
            self._pass_active_depth_overflow += 1
            return
        self._active.append((normalized_name, self._clock(), normalized_context))

    @staticmethod
    def _add_total(total: dict[str, float | int], elapsed: float) -> None:
        total["count"] = int(total["count"]) + 1
        total["seconds"] = float(total["seconds"]) + elapsed
        total["max_seconds"] = max(float(total["max_seconds"]), elapsed)

    def _record_phase_total(self, name: str, elapsed: float) -> bool:
        total = self._phase_totals.get(name)
        if total is None:
            if len(self._phase_totals) >= self._max_phases:
                self._phase_overflow += 1
                self._pass_phase_overflow += 1
                return False
            total = {"count": 0, "seconds": 0.0, "max_seconds": 0.0}
            self._phase_totals[name] = total
        self._add_total(total, elapsed)

        pass_total = self._pass_phase_totals.get(name)
        if pass_total is None:
            pass_total = {"count": 0, "seconds": 0.0, "max_seconds": 0.0}
            self._pass_phase_totals[name] = pass_total
        self._add_total(pass_total, elapsed)
        return True

    @staticmethod
    def _is_slower(sample: PhaseSample, prior: PhaseSample | None) -> bool:
        return prior is None or sample.elapsed_seconds >= prior.elapsed_seconds

    def finish_active(self, outcome: str = "success") -> None:
        if self._active_overflow_depth:
            self._active_overflow_depth -= 1
            return
        if not self._active:
            return
        name, started, context = self._active.pop()
        elapsed = max(0.0, self._clock() - started)
        sample = PhaseSample(name, elapsed, str(outcome), context)
        if len(self._samples) < self._max_samples:
            self._samples.append(sample)
        else:
            self._sample_overflow += 1
            self._pass_sample_overflow += 1
        if self._is_slower(sample, self._slowest_sample):
            self._slowest_sample = sample
        if self._is_slower(sample, self._pass_slowest_sample):
            self._pass_slowest_sample = sample
        if context is not None:
            if self._is_slower(sample, self._slowest_context_sample):
                self._slowest_context_sample = sample
            if self._is_slower(sample, self._pass_slowest_context_sample):
                self._pass_slowest_context_sample = sample
        if not self._record_phase_total(name, elapsed):
            return
        if context is not None:
            prior = self._slowest_by_context.get(name)
            if prior is None or elapsed >= float(prior["elapsed_seconds"]):
                self._slowest_by_context[name] = {
                    "context": context, "elapsed_seconds": elapsed, "outcome": str(outcome),
                }

    @staticmethod
    def _position_read_fields(
        phase_totals: dict[str, dict[str, float | int]],
    ) -> dict[str, float | int]:
        read_phase_names = {
            "reconciliation.source_position_read",
            "reconciliation.follower_position_read",
            "reconciliation.source_position_reconfirm",
        }
        reads = [
            values for name, values in phase_totals.items() if name in read_phase_names
        ]
        return {
            "position_read_count": sum(int(values["count"]) for values in reads),
            "position_read_seconds": sum(float(values["seconds"]) for values in reads),
        }

    @staticmethod
    def _slow_fields(
        sample: PhaseSample | None,
        strategy_sample: PhaseSample | None,
    ) -> dict[str, float | str | None]:
        return {
            "slowest_phase": sample.name if sample is not None else None,
            "slowest_phase_seconds": sample.elapsed_seconds if sample is not None else 0.0,
            # A parent wall-duration may be slowest without strategy context. Keep
            # the slowest contextual child visible rather than losing that signal.
            "slowest_strategy": strategy_sample.context if strategy_sample is not None else None,
            "slowest_strategy_phase": strategy_sample.name if strategy_sample is not None else None,
            "slowest_strategy_seconds": (
                strategy_sample.elapsed_seconds if strategy_sample is not None else 0.0
            ),
        }

    def _overflow_fields(self, *, current_pass: bool = False) -> dict[str, int]:
        if current_pass:
            return {
                "samples": self._pass_sample_overflow,
                "phases": self._pass_phase_overflow,
                "active_depth": self._pass_active_depth_overflow,
            }
        return {
            "samples": self._sample_overflow,
            "phases": self._phase_overflow,
            "active_depth": self._active_depth_overflow,
        }

    def finish_pass(self, outcome: str = "success") -> dict | None:
        if self._pass_started is None:
            return None
        final_outcome = str(outcome)
        while self._active_overflow_depth or self._active:
            self.finish_active("partial" if final_outcome == "success" else final_outcome)
        elapsed = max(0.0, self._clock() - self._pass_started)
        self._completed_passes += 1
        result = {
            "elapsed_seconds": elapsed,
            "outcome": final_outcome,
            "slow": elapsed >= self._slow_pass_seconds,
            "phases": tuple({
                "name": sample.name,
                "elapsed_seconds": sample.elapsed_seconds,
                "outcome": sample.outcome,
                "context": sample.context,
            } for sample in self._samples),
            "sample_overflow": self._pass_sample_overflow,
            **self._slow_fields(
                self._pass_slowest_sample, self._pass_slowest_context_sample,
            ),
            **self._position_read_fields(self._pass_phase_totals),
        }
        if elapsed >= self._slow_pass_seconds:
            self._slow_passes.append(result)
        self._pass_started = None
        self._samples = []
        return result

    def heartbeat_fields(self) -> dict:
        now = self._clock()
        active_age = max(0.0, now - self._active[-1][1]) if self._active else 0.0
        pass_is_active = self._pass_started is not None
        current_totals = self._pass_phase_totals if pass_is_active else self._phase_totals
        reported_slowest_sample = self._pass_slowest_sample if pass_is_active else self._slowest_sample
        reported_strategy_sample = (
            self._pass_slowest_context_sample if pass_is_active else self._slowest_context_sample
        )
        return {
            "active_phase": self.active_name,
            "active_phase_age_seconds": active_age,
            "completed_passes": self._completed_passes,
            "slow_passes_retained": len(self._slow_passes),
            **self._position_read_fields(current_totals),
            **self._slow_fields(reported_slowest_sample, reported_strategy_sample),
            "timing_overflow": self._overflow_fields(current_pass=pass_is_active),
            "cumulative_position_read_count": self._position_read_fields(self._phase_totals)[
                "position_read_count"
            ],
            "cumulative_position_read_seconds": self._position_read_fields(self._phase_totals)[
                "position_read_seconds"
            ],
            **{
                f"cumulative_{name}": value
                for name, value in self._slow_fields(
                    self._slowest_sample, self._slowest_context_sample,
                ).items()
            },
            "cumulative_timing_overflow": self._overflow_fields(),
        }

    def summary(self) -> dict:
        return {
            "completed_passes": self._completed_passes,
            "phases": {name: dict(values) for name, values in self._phase_totals.items()},
            "slowest_by_context": {name: dict(value) for name, value in self._slowest_by_context.items()},
            "slow_passes": tuple(self._slow_passes),
            "overflow": self._overflow_fields(),
            **self._position_read_fields(self._phase_totals),
            **self._slow_fields(self._slowest_sample, self._slowest_context_sample),
        }
