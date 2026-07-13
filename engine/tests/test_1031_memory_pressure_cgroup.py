from __future__ import annotations

import builtins
import io

import pytest

from src.config import _read_cgroup_v2_memory_current, _read_cgroup_v2_memory_max
from src.coordinator import WorkerCoordinator


def _fake_open_factory(files: dict[str, str]):
    real_open = builtins.open

    def _fake(path, *args, **kwargs):
        requested_path = str(path)
        if requested_path in files:
            return io.StringIO(files[requested_path])
        if requested_path.startswith("/proc/") or requested_path.startswith("/sys/fs/cgroup"):
            raise FileNotFoundError(requested_path)
        return real_open(path, *args, **kwargs)

    return _fake


def test_root_cgroup_memory_current_is_resolved_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rel = "/user.slice/user-0.slice/user@0.service/app.slice/ralph-engine.service"
    path = f"/sys/fs/cgroup{rel}/memory.current"
    monkeypatch.setattr(
        "builtins.open",
        _fake_open_factory(
            {
                "/proc/self/cgroup": f"0::{rel}\n",
                path: "12345\n",
            }
        ),
    )

    assert _read_cgroup_v2_memory_current() == (12345, f"cgroup:{path}")


def test_missing_proc_cgroup_degrades_for_limit_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("builtins.open", _fake_open_factory({}))

    assert _read_cgroup_v2_memory_current() == (0, "")
    assert _read_cgroup_v2_memory_max() == (0, "")


def test_missing_memory_current_at_resolved_leaf_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "builtins.open",
        _fake_open_factory(
            {
                "/proc/self/cgroup": "0::/user.slice/user-0.slice/user@0.service\n",
            }
        ),
    )

    assert _read_cgroup_v2_memory_current() == (0, "")


def test_coordinator_prefers_uid_agnostic_usage_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = WorkerCoordinator()
    coordinator._is_linux = True
    monkeypatch.setattr(
        "src.coordinator._read_cgroup_v2_memory_current",
        lambda: (12345, "cgroup:test"),
    )

    assert coordinator._get_total_worker_rss_bytes() == 12345

    monkeypatch.setattr(
        "src.coordinator._read_cgroup_v2_memory_current", lambda: (0, "")
    )
    monkeypatch.setattr("builtins.open", _fake_open_factory({}))

    assert coordinator._get_total_worker_rss_bytes() == 0
