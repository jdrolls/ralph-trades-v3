"""Discovery worker BLAS/OpenMP/Numba thread budget (issue #1692).

Must be imported and applied BEFORE pandas/numpy/sklearn/skopt/scipy/numba.
Stdlib only — this module must never import numpy (see engine/src/core).
"""

from __future__ import annotations

import os
from typing import Any, Optional, Union

THREAD_ENV_KEYS = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMBA_NUM_THREADS",
)
# Selected by engine/scripts/bench_thread_budget.py on ralph-discovery
# (12-core OpenBLAS 0.3.31, 2026-09-09): 12 workers × 1 thread won on
# completions/CPU-second vs 12×default, 12×2, 6×2, and 8×1. See
# engine/tests/fixtures/thread_budget_bench_1692.json.
DEFAULT_BLAS_THREADS = 1
_RALPH_BLAS_ENV = "RALPH_BLAS_THREADS"


def resolve_blas_threads(raw: Optional[Union[str, int]] = None) -> int:
    """Return a positive thread count; invalid/missing/<=0 → 1.

    Reads ``RALPH_BLAS_THREADS`` when ``raw`` is omitted.
    """
    if raw is None:
        raw = os.environ.get(_RALPH_BLAS_ENV)
    if raw is None or raw == "":
        return DEFAULT_BLAS_THREADS
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_BLAS_THREADS
    if n <= 0:
        return DEFAULT_BLAS_THREADS
    return n


def apply_thread_budget(n_threads: int | None = None) -> dict[str, Any]:
    """Authoritatively set every BLAS/OpenMP/Numba thread env var.

    ``RALPH_BLAS_THREADS`` is the operator knob. Individual BLAS vars are
    overwritten so a stale ``OMP_NUM_THREADS=8`` cannot defeat the budget.
    Idempotent.
    """
    n = resolve_blas_threads(n_threads)
    n_str = str(n)
    env = {key: n_str for key in THREAD_ENV_KEYS}
    for key, value in env.items():
        os.environ[key] = value
    # Persist the resolved knob so forked workers that call apply() without
    # args cannot fall back to DEFAULT and overwrite a Settings/.env value.
    os.environ[_RALPH_BLAS_ENV] = n_str
    env[_RALPH_BLAS_ENV] = n_str
    return {"blas_threads": n, "env": env}


def combined_slot_count(workers: int, blas_threads: int) -> int:
    return int(workers) * int(blas_threads)


def budget_oversubscribed(cpu_count: int, workers: int, blas_threads: int) -> bool:
    return combined_slot_count(workers, blas_threads) > int(cpu_count)
