#!/usr/bin/env python3
"""Benchmark discovery worker × BLAS thread combos (issue #1692).

Isolated subprocess workers set thread env BEFORE importing numpy.
No postgres, no DataLoader, no RalphEngine.

Usage:
    python scripts/bench_thread_budget.py
    python scripts/bench_thread_budget.py --smoke
    python scripts/bench_thread_budget.py --duration-sec 8 --json-out /tmp/bench.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

ENGINE_ROOT = Path(__file__).resolve().parent.parent
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from src.thread_budget import THREAD_ENV_KEYS, apply_thread_budget  # noqa: E402

DEFAULT_COMBOS: tuple[tuple[int, Optional[int]], ...] = (
    (12, None),  # unset env — baseline
    (12, 1),
    (12, 2),
    (6, 2),
    (8, 1),
)
GEMM_N = 256
_EVAL_RATIO = 5 / 12
_PA_RATIO = 7 / 12


def _eval_pa_split(n: int) -> tuple[int, int]:
    """5:7 split of worker count, min 1 each when n >= 2."""
    if n <= 0:
        return 0, 0
    if n == 1:
        return 1, 0
    eval_n = max(1, int(round(n * _EVAL_RATIO)))
    pa_n = n - eval_n
    if pa_n < 1:
        pa_n = 1
        eval_n = n - 1
    return eval_n, pa_n


def _parse_combos(raw: str | None) -> list[tuple[int, Optional[int]]]:
    if not raw:
        return list(DEFAULT_COMBOS)
    out: list[tuple[int, Optional[int]]] = []
    for part in raw.split(","):
        token = part.strip().lower().replace("×", "x")
        if "x" not in token:
            raise SystemExit(f"invalid combo {part!r}; expected WxT e.g. 12x1 or 12xdefault")
        w_s, t_s = token.split("x", 1)
        workers = int(w_s)
        if t_s in ("default", "unset", ""):
            out.append((workers, None))
        else:
            out.append((workers, int(t_s)))
    return out


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    idx = (p / 100.0) * (len(ordered) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _read_proc_status() -> dict[str, int]:
    rss_bytes = 0
    vol = 0
    nonvol = 0
    path = Path("/proc/self/status")
    if not path.exists():
        return {"rss_bytes": rss_bytes, "voluntary_ctxt": vol, "nonvoluntary_ctxt": nonvol}
    for line in path.read_text().splitlines():
        if line.startswith("VmRSS:"):
            rss_bytes = int(line.split()[1]) * 1024
        elif line.startswith("voluntary_ctxt_switches:"):
            vol = int(line.split()[1])
        elif line.startswith("nonvoluntary_ctxt_switches:"):
            nonvol = int(line.split()[1])
    return {"rss_bytes": rss_bytes, "voluntary_ctxt": vol, "nonvoluntary_ctxt": nonvol}


def _run_kernel(duration_sec: float, seed: int) -> dict[str, Any]:
    """Numerical stand-in for eval/PA trial work. Numpy must already be imported."""
    import numpy as np

    opt = None
    try:
        from skopt import Optimizer

        opt = Optimizer(dimensions=[(-5.0, 5.0)] * 4, random_state=seed)
    except Exception:
        opt = None

    rng = np.random.default_rng(seed)
    a = rng.standard_normal((GEMM_N, GEMM_N))
    b = rng.standard_normal((GEMM_N, GEMM_N))
    latencies: list[float] = []
    completions = 0
    deadline = time.perf_counter() + duration_sec
    cpu0 = time.process_time()
    while time.perf_counter() < deadline:
        t0 = time.perf_counter()
        c = a @ b
        if opt is not None:
            x = opt.ask()
            opt.tell(x, float(c[0, 0]))
        else:
            c = c @ a
        _ = float(np.sum(c, axis=0).mean())
        a[0, 0] += 1e-12
        latencies.append(time.perf_counter() - t0)
        completions += 1
    cpu1 = time.process_time()
    status = _read_proc_status()
    return {
        "completions": completions,
        "latencies": latencies,
        "cpu_seconds": cpu1 - cpu0,
        **status,
    }


def _worker_main(args: argparse.Namespace) -> int:
    if args.blas_threads is None:
        for key in THREAD_ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.pop("RALPH_BLAS_THREADS", None)
    else:
        apply_thread_budget(args.blas_threads)
    payload = _run_kernel(args.duration_sec, args.seed)
    payload["mode"] = args.mode
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


def _spawn_worker(
    *,
    mode: str,
    blas_threads: int | None,
    duration_sec: float,
    seed: int,
) -> subprocess.Popen[str]:
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--mode",
        mode,
        "--duration-sec",
        str(duration_sec),
        "--seed",
        str(seed),
    ]
    if blas_threads is not None:
        cmd.extend(["--blas-threads", str(blas_threads)])
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ENGINE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    if blas_threads is None:
        env.pop("RALPH_BLAS_THREADS", None)
        for key in THREAD_ENV_KEYS:
            env.pop(key, None)
    return subprocess.Popen(
        cmd,
        cwd=str(ENGINE_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _starved(eval_c: int, pa_c: int) -> bool:
    total = eval_c + pa_c
    if eval_c <= 0 or pa_c <= 0 or total <= 0:
        return True
    expected_eval = _EVAL_RATIO * total
    expected_pa = _PA_RATIO * total
    return eval_c < 0.25 * expected_eval or pa_c < 0.25 * expected_pa


def _run_combo(
    workers: int,
    blas_threads: int | None,
    duration_sec: float,
    cpu_count: int,
) -> dict[str, Any]:
    eval_n, pa_n = _eval_pa_split(workers)
    procs: list[tuple[str, subprocess.Popen[str]]] = []
    seed = 1
    for _ in range(eval_n):
        procs.append(
            (
                "eval",
                _spawn_worker(
                    mode="eval",
                    blas_threads=blas_threads,
                    duration_sec=duration_sec,
                    seed=seed,
                ),
            )
        )
        seed += 1
    for _ in range(pa_n):
        procs.append(
            (
                "pa",
                _spawn_worker(
                    mode="pa",
                    blas_threads=blas_threads,
                    duration_sec=duration_sec,
                    seed=seed,
                ),
            )
        )
        seed += 1

    eval_c = 0
    pa_c = 0
    latencies: list[float] = []
    cpu_seconds = 0.0
    max_rss = 0
    vol = 0
    nonvol = 0
    worker_errors: list[str] = []
    timeout = duration_sec + 30
    for mode, proc in procs:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            worker_errors.append(f"{mode} timeout")
            continue
        if proc.returncode != 0:
            worker_errors.append(f"{mode} rc={proc.returncode} {stderr[-400:]}")
            continue
        try:
            payload = json.loads(stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError) as exc:
            worker_errors.append(f"{mode} json: {exc} stdout={stdout[:200]!r}")
            continue
        n = int(payload.get("completions", 0))
        if mode == "eval":
            eval_c += n
        else:
            pa_c += n
        latencies.extend(float(x) for x in payload.get("latencies") or [])
        cpu_seconds += float(payload.get("cpu_seconds") or 0.0)
        max_rss = max(max_rss, int(payload.get("rss_bytes") or 0))
        vol += int(payload.get("voluntary_ctxt") or 0)
        nonvol += int(payload.get("nonvoluntary_ctxt") or 0)

    completions = eval_c + pa_c
    iterations_per_sec = completions / duration_sec if duration_sec else 0.0
    cpu_seconds_per_trial = (cpu_seconds / completions) if completions else None
    throughput = completions / (duration_sec * cpu_count) if duration_sec and cpu_count else 0.0
    label = f"{workers}x{'default' if blas_threads is None else blas_threads}"
    return {
        "combo": label,
        "workers": workers,
        "blas_threads": blas_threads,
        "eval_workers": eval_n,
        "pa_workers": pa_n,
        "completions": completions,
        "eval_completions": eval_c,
        "pa_completions": pa_c,
        "iterations_per_sec": iterations_per_sec,
        "cpu_seconds_per_trial": cpu_seconds_per_trial,
        "p50_trial_latency_sec": _percentile(latencies, 50),
        "p95_trial_latency_sec": _percentile(latencies, 95),
        "max_rss_bytes": max_rss,
        "voluntary_ctxt": vol,
        "nonvoluntary_ctxt": nonvol,
        "throughput_per_cpu": throughput,
        "starved": _starved(eval_c, pa_c) if eval_n > 0 and pa_n > 0 else completions <= 0,
        "worker_errors": worker_errors,
    }


def _select_winner(combos: list[dict[str, Any]]) -> dict[str, Any] | None:
    eligible = [c for c in combos if not c.get("starved")]
    pool = eligible or combos
    if not pool:
        return None

    def _key(c: dict[str, Any]) -> tuple[float, int]:
        threads = c.get("blas_threads")
        # Prefer fewer blas_threads on ties; unset/default sorts last.
        thread_rank = -int(threads) if isinstance(threads, int) else -10**9
        return (float(c.get("throughput_per_cpu") or 0.0), thread_rank)

    return max(pool, key=_key)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Benchmark discovery BLAS thread budget (#1692)")
    parser.add_argument("--duration-sec", type=float, default=8.0)
    parser.add_argument("--combos", type=str, default=None, help="e.g. 12xdefault,12x1,12x2,6x2,8x1")
    parser.add_argument("--json-out", type=str, default=None)
    parser.add_argument("--cpu-count", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--smoke", action="store_true", help="2 workers × 1 thread × 2s")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mode", type=str, default="eval", help=argparse.SUPPRESS)
    parser.add_argument("--blas-threads", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--seed", type=int, default=1, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.worker:
        return _worker_main(args)

    if args.smoke:
        combos = [(2, 1)]
        duration = 2.0
    else:
        combos = _parse_combos(args.combos)
        duration = args.duration_sec
    cpu_count = max(1, int(args.cpu_count))

    results = [
        _run_combo(workers, blas_threads, duration, cpu_count)
        for workers, blas_threads in combos
    ]
    winner = _select_winner(results)
    payload = {
        "cpu_count": cpu_count,
        "duration_sec": duration,
        "combos": results,
        "winner": winner,
    }
    text = json.dumps(payload, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n")
    print(text)
    if winner:
        print(
            f"winner: {winner['combo']} "
            f"throughput_per_cpu={winner['throughput_per_cpu']:.6f} "
            f"completions={winner['completions']}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
