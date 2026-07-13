import pytest

from src.config import (
    Settings,
    _detect_cpu_count,
    _detect_total_memory_gb,
    get_settings,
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
