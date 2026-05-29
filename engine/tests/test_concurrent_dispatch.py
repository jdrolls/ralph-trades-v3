"""Tests for #407 concurrent dispatch (_dispatch_collected).

Exercises the dispatch batching method directly with a duck-typed `self`, so
no full StrategyExecutor / broker / DB construction is needed. Covers:
  - concurrent mode overlaps dispatches (gather), not serial
  - serial-fallback mode dispatches in order
  - a single dispatch failure is contained (others still run) in both modes
  - empty batch is a no-op

Run: pytest engine/tests/test_concurrent_dispatch.py -q
"""

from __future__ import annotations

import asyncio
import time
import types

import pytest

from src.live.executor import StrategyExecutor


class _Strat:
    def __init__(self, sid: int):
        self.id = sid


def _make_self(concurrent: bool, recorder, *, fail_ids=()):
    """Duck-typed self with the two attrs _dispatch_collected touches."""
    async def execute_signal(strategy, signal):
        start = time.monotonic()
        await asyncio.sleep(0.05)  # model a broker round-trip
        end = time.monotonic()
        recorder.append((strategy.id, start, end))
        if strategy.id in fail_ids:
            raise RuntimeError(f"boom-{strategy.id}")

    return types.SimpleNamespace(
        concurrent_dispatch=concurrent,
        execute_signal=execute_signal,
    )


def _spans_overlap(recorder) -> bool:
    """True if any two recorded dispatch spans overlapped in time."""
    spans = sorted((s, e) for _id, s, e in recorder)
    for i in range(1, len(spans)):
        if spans[i][0] < spans[i - 1][1]:  # next started before prior ended
            return True
    return False


def test_concurrent_dispatch_overlaps():
    recorder: list = []
    fake = _make_self(True, recorder)
    pairs = [(_Strat(i), {"action": "Buy"}) for i in range(5)]

    start = time.monotonic()
    asyncio.run(StrategyExecutor._dispatch_collected(fake, pairs))
    elapsed = time.monotonic() - start

    assert len(recorder) == 5
    # 5 dispatches × 50ms each: concurrent finishes in ~one round-trip (~50ms),
    # serial would take ~250ms. Generous ceiling for scheduler jitter.
    assert elapsed < 0.20
    assert _spans_overlap(recorder)


def test_serial_dispatch_no_overlap_and_in_order():
    recorder: list = []
    fake = _make_self(False, recorder)
    pairs = [(_Strat(i), {"action": "Buy"}) for i in range(4)]

    start = time.monotonic()
    asyncio.run(StrategyExecutor._dispatch_collected(fake, pairs))
    elapsed = time.monotonic() - start

    assert [r[0] for r in recorder] == [0, 1, 2, 3]  # strict order
    assert elapsed >= 0.20 - 0.01  # ~4 × 50ms, serialized
    assert not _spans_overlap(recorder)


def test_concurrent_failure_is_contained():
    # Strategy 2 raises; the other four must still dispatch (return_exceptions).
    recorder: list = []
    fake = _make_self(True, recorder, fail_ids={2})
    pairs = [(_Strat(i), {"action": "Buy"}) for i in range(5)]

    asyncio.run(StrategyExecutor._dispatch_collected(fake, pairs))  # must not raise
    assert len(recorder) == 5  # all five ran despite #2 raising


def test_serial_failure_is_contained():
    recorder: list = []
    fake = _make_self(False, recorder, fail_ids={1})
    pairs = [(_Strat(i), {"action": "Buy"}) for i in range(3)]

    asyncio.run(StrategyExecutor._dispatch_collected(fake, pairs))  # must not raise
    assert {r[0] for r in recorder} == {0, 1, 2}  # all ran despite #1 raising


def test_empty_batch_is_noop():
    recorder: list = []
    fake = _make_self(True, recorder)
    asyncio.run(StrategyExecutor._dispatch_collected(fake, []))
    assert recorder == []
