import pytest

from src.config import (
    Settings,
    _detect_cpu_count,
    _detect_total_memory_gb,
    get_settings,
    is_sizing_env_override,
    resolve_box_sizing,
)


_SIZING_ENV_VARS = (
    "RALPH_EVAL_WORKERS",
    "RALPH_PA_WORKERS",
    "RALPH_WORKERS",
    "RALPH_MEMORY_BUDGET_GB",
)


def _clear_sizing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_var in _SIZING_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)
    get_settings.cache_clear()


def test_historical_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sizing_env(monkeypatch)
    monkeypatch.setattr("src.config._detect_cpu_count", lambda: 12)
    monkeypatch.setattr("src.config._detect_total_memory_gb", lambda: (24.0, "test"))

    resolved = resolve_box_sizing(Settings())

    assert resolved["ralph_eval_workers"] == 5
    assert resolved["ralph_pa_workers"] == 7
    assert resolved["ralph_workers"] == 12
    assert resolved["ralph_memory_budget_gb"] == pytest.approx(24.0)


def test_31g_12_core_box(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sizing_env(monkeypatch)
    monkeypatch.setattr("src.config._detect_cpu_count", lambda: 12)
    monkeypatch.setattr("src.config._detect_total_memory_gb", lambda: (31.0, "test"))

    resolved = resolve_box_sizing(Settings())

    assert resolved["ralph_eval_workers"] == 5
    assert resolved["ralph_pa_workers"] == 7
    assert resolved["ralph_workers"] == 12
    assert resolved["ralph_memory_budget_gb"] == pytest.approx(31.0)


def test_small_box(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sizing_env(monkeypatch)
    monkeypatch.setattr("src.config._detect_cpu_count", lambda: 4)
    monkeypatch.setattr("src.config._detect_total_memory_gb", lambda: (6.0, "test"))

    resolved = resolve_box_sizing(Settings())

    assert resolved["ralph_eval_workers"] == 2
    assert resolved["ralph_pa_workers"] == 2
    assert resolved["ralph_workers"] == 4
    assert resolved["ralph_memory_budget_gb"] == pytest.approx(6.0)


def test_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sizing_env(monkeypatch)
    monkeypatch.setenv("RALPH_EVAL_WORKERS", "3")
    monkeypatch.setenv("RALPH_MEMORY_BUDGET_GB", "10")
    monkeypatch.setattr("src.config._detect_cpu_count", lambda: 12)
    monkeypatch.setattr("src.config._detect_total_memory_gb", lambda: (31.0, "test"))

    resolved = resolve_box_sizing(Settings())

    assert resolved["ralph_eval_workers"] == 3
    assert resolved["ralph_pa_workers"] == 7
    assert resolved["ralph_workers"] == 12
    assert resolved["ralph_memory_budget_gb"] == pytest.approx(10.0)
    assert resolved["_meta"]["env_overrides"] == [
        "ralph_eval_workers",
        "ralph_memory_budget_gb",
    ]


def test_undetectable_memory_uses_static_budget_and_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sizing_env(monkeypatch)
    monkeypatch.setattr("src.config._detect_cpu_count", lambda: 8)
    monkeypatch.setattr("src.config._detect_total_memory_gb", lambda: (0.0, "unavailable"))

    resolved = resolve_box_sizing(Settings())

    assert resolved["ralph_eval_workers"] == 3
    assert resolved["ralph_pa_workers"] == 5
    assert resolved["ralph_workers"] == 8
    assert resolved["ralph_memory_budget_gb"] == pytest.approx(24.0)


def test_detect_total_memory_gb_return_shape() -> None:
    result = _detect_total_memory_gb()

    assert isinstance(_detect_cpu_count(), int)
    assert isinstance(result, tuple)
    assert len(result) == 2
    assert isinstance(result[0], float)
    assert result[0] >= 0.0
    assert isinstance(result[1], str)
    assert result[1]


def test_is_sizing_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RALPH_PA_WORKERS", "9")
    assert is_sizing_env_override("ralph_pa_workers") is True
    monkeypatch.delenv("RALPH_PA_WORKERS", raising=False)
    assert is_sizing_env_override("ralph_pa_workers") is False
    assert is_sizing_env_override("not_a_real_field") is False


def test_detect_total_memory_gb_prefers_cgroup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.config._read_cgroup_v2_memory_max",
        lambda: (28 * 1024**3, "cgroup:test"),
    )

    assert _detect_total_memory_gb() == (28.0, "cgroup:test")


def test_detect_total_memory_gb_falls_through_when_no_cgroup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.config._read_cgroup_v2_memory_max", lambda: (0, ""))

    result = _detect_total_memory_gb()

    assert isinstance(result, tuple)
    assert len(result) == 2
    assert isinstance(result[0], float)
    assert result[0] >= 0.0
    assert isinstance(result[1], str)
    assert result[1]


def test_effective_worker_target_env_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sizing_env(monkeypatch)
    from src.coordinator import WorkerCoordinator

    coordinator = WorkerCoordinator()
    assert coordinator._effective_worker_target(
        "ralph_eval_workers", "eval_workers", {"eval_workers": 3}
    ) == 3

    monkeypatch.setenv("RALPH_EVAL_WORKERS", "6")
    coordinator.settings.ralph_eval_workers = 6
    assert coordinator._effective_worker_target(
        "ralph_eval_workers", "eval_workers", {"eval_workers": 3}
    ) == 6

    monkeypatch.delenv("RALPH_EVAL_WORKERS", raising=False)
    assert coordinator._effective_worker_target(
        "ralph_eval_workers", "eval_workers", {}
    ) == coordinator.settings.ralph_eval_workers
