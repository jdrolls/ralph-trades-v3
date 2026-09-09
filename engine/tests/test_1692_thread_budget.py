"""Issue #1692 — discovery worker × BLAS thread budget. No postgres."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.thread_budget import (
    THREAD_ENV_KEYS,
    apply_thread_budget,
    budget_oversubscribed,
    combined_slot_count,
    resolve_blas_threads,
)


ENGINE_ROOT = Path(__file__).resolve().parents[1]
COORDINATOR_PATH = ENGINE_ROOT / "src" / "coordinator.py"
MAIN_PATH = ENGINE_ROOT / "src" / "main.py"
BENCH_PATH = ENGINE_ROOT / "scripts" / "bench_thread_budget.py"


@pytest.fixture(autouse=True)
def _restore_thread_env() -> None:
    keys = THREAD_ENV_KEYS + ("RALPH_BLAS_THREADS",)
    saved = {key: os.environ.get(key) for key in keys}
    yield
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _run_child(code: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ENGINE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("RALPH_BLAS_THREADS", None)
    for key in THREAD_ENV_KEYS:
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ENGINE_ROOT),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_apply_thread_budget_sets_all_keys_default_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RALPH_BLAS_THREADS", raising=False)
    for key in THREAD_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    result = apply_thread_budget()

    assert result["blas_threads"] == 1
    assert os.environ["RALPH_BLAS_THREADS"] == "1"
    for key in THREAD_ENV_KEYS:
        assert os.environ[key] == "1"
        assert result["env"][key] == "1"


def test_apply_thread_budget_requested_int_overwrites_stale_omp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMP_NUM_THREADS", "8")
    monkeypatch.setenv("RALPH_BLAS_THREADS", "8")

    result = apply_thread_budget(2)

    assert result["blas_threads"] == 2
    for key in THREAD_ENV_KEYS:
        assert os.environ[key] == "2"


def test_resolve_and_apply_invalid_or_missing_defaults_to_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RALPH_BLAS_THREADS", raising=False)
    assert resolve_blas_threads() == 1
    assert resolve_blas_threads("nope") == 1
    assert resolve_blas_threads("0") == 1
    assert resolve_blas_threads(-4) == 1
    assert apply_thread_budget(0)["blas_threads"] == 1
    monkeypatch.setenv("RALPH_BLAS_THREADS", "abc")
    assert apply_thread_budget()["blas_threads"] == 1


def test_apply_thread_budget_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    first = apply_thread_budget(3)
    second = apply_thread_budget(3)
    assert first == second
    assert os.environ["OPENBLAS_NUM_THREADS"] == "3"


def test_apply_persists_ralph_blas_threads_for_fork_reapply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RALPH_BLAS_THREADS", raising=False)
    for key in THREAD_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    apply_thread_budget(2)
    # Child/fork apply() with no args must not fall back to default 1.
    assert apply_thread_budget()["blas_threads"] == 2
    assert os.environ["RALPH_BLAS_THREADS"] == "2"
    assert os.environ["OMP_NUM_THREADS"] == "2"


def test_numpy_sees_budget_in_fresh_subprocess() -> None:
    code = """
import json, os
from src.thread_budget import THREAD_ENV_KEYS, apply_thread_budget
apply_thread_budget(1)
import numpy  # noqa: F401
print(json.dumps({k: os.environ[k] for k in THREAD_ENV_KEYS}))
"""
    proc = _run_child(code)
    assert proc.returncode == 0, proc.stderr
    env = json.loads(proc.stdout)
    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert env["OMP_NUM_THREADS"] == "1"
    assert env["MKL_NUM_THREADS"] == "1"
    assert env["NUMBA_NUM_THREADS"] == "1"


def test_source_order_thread_budget_before_numerical_imports() -> None:
    coordinator = COORDINATOR_PATH.read_text()
    main_src = MAIN_PATH.read_text()

    def _earliest(text: str, needles: tuple[str, ...]) -> int:
        hits = [text.find(n) for n in needles if text.find(n) >= 0]
        assert hits, f"none of {needles} found"
        return min(hits)

    coord_budget = _earliest(coordinator, ("from src.thread_budget", "apply_thread_budget"))
    coord_settings = coordinator.find("get_settings")
    coord_loader = coordinator.find("data.loader")
    assert coord_loader >= 0
    assert coord_settings >= 0
    assert coord_budget < coord_loader
    assert coord_settings < coord_loader
    # First apply_thread_budget() call (module import) must follow get_settings import
    # so engine/.env RALPH_BLAS_THREADS is visible before OpenBLAS initializes.
    first_apply_call = coordinator.find("apply_thread_budget(")
    assert first_apply_call > coord_settings

    mode_fn = coordinator.split("def _run_mode_worker", 1)[1].split("def _run_discovery_worker", 1)[0]
    assert mode_fn.find("apply_thread_budget") < mode_fn.find("from src.main import RalphEngine")
    ref_fn = coordinator.split("def _run_refinement_worker", 1)[1].split("def check_and_adjust_workers", 1)[0]
    assert ref_fn.find("apply_thread_budget") < ref_fn.find("from src.main import RalphEngine")

    main_budget = _earliest(main_src, ("from src.thread_budget", "apply_thread_budget"))
    assert main_budget < main_src.find("import pandas")
    assert main_budget < main_src.find("import numpy")


def test_budget_oversubscribed_thresholds() -> None:
    assert combined_slot_count(12, 1) == 12
    assert budget_oversubscribed(12, 12, 1) is False
    assert budget_oversubscribed(12, 12, 2) is True


def test_numerical_stability_one_vs_two_threads() -> None:
    pytest.importorskip("numpy")
    code = """
import json
from src.thread_budget import apply_thread_budget
apply_thread_budget(%d)
import numpy as np
rng = np.random.default_rng(42)
a = rng.standard_normal((64, 64))
b = rng.standard_normal((64, 64))
print(json.dumps((a @ b).tolist()))
"""
    one = _run_child(code % 1)
    two = _run_child(code % 2)
    assert one.returncode == 0, one.stderr
    assert two.returncode == 0, two.stderr
    import numpy as np

    assert np.allclose(json.loads(one.stdout), json.loads(two.stdout))


def test_bench_smoke_exits_zero_with_winner(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    out = tmp_path / "bench.json"
    proc = subprocess.run(
        [sys.executable, str(BENCH_PATH), "--smoke", "--json-out", str(out)],
        cwd=str(ENGINE_ROOT),
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(ENGINE_ROOT)},
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(out.read_text() if out.exists() else proc.stdout)
    assert "winner" in payload


def test_ralph_blas_threads_default_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config import Settings, get_settings

    monkeypatch.delenv("RALPH_BLAS_THREADS", raising=False)
    get_settings.cache_clear()
    assert Settings().ralph_blas_threads == 1
    assert get_settings().ralph_blas_threads == 1
    get_settings.cache_clear()
