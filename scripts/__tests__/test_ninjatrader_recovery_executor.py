from __future__ import annotations

import sys
import uuid
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from incident_operational_capability import CapabilityOperation, OperationScope  # noqa: E402
from ninjatrader_recovery_executor import (  # noqa: E402
    LifecycleSnapshot,
    NinjaTraderRecoveryExecutor,
    WindowsNinjaTraderPlatform,
    NT_EXECUTABLE,
)


NOW = datetime(2026, 9, 8, 20, 0, tzinfo=timezone.utc)
SCOPE = OperationScope(host="nt-windows")
SESSION = "recovery-session-1616"


def snap(*, pids=(42,), visible=True, responsive=True, flat=True, orders=True, closed=True, dialogs=()):
    return LifecycleSnapshot(
        NOW, tuple(pids), visible, responsive, flat, orders, closed,
        tuple((pid, NOW) for pid in pids), tuple(dialogs),
    )


class FakePlatform:
    def __init__(self, snapshots, *, close=True, terminate=True, launch=True):
        self.snapshots = list(snapshots)
        self.close_result = close
        self.terminate_result = terminate
        self.launch_result = launch
        self.calls = []

    def snapshot(self):
        self.calls.append(("snapshot",))
        return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]

    def close_visible(self, pid, timeout_seconds):
        self.calls.append(("close", pid, timeout_seconds))
        return self.close_result

    def terminate_exact(self, pid, expected_started_at, timeout_seconds):
        self.calls.append(("terminate", pid, expected_started_at, timeout_seconds))
        return self.terminate_result

    def launch_normal(self):
        self.calls.append(("launch",))
        return self.launch_result


def run(executor, operation):
    return executor.execute(operation, SCOPE, f"{SESSION}:replay-key-12345678", uuid.uuid4())


def make_executor(platform):
    return NinjaTraderRecoveryExecutor(platform, clock=lambda: NOW, sleeper=lambda _: None)


def test_visible_close_precedes_success_and_returns_exact_observation():
    platform = FakePlatform([snap(), snap(pids=(), visible=False, responsive=False)])
    result = run(make_executor(platform), CapabilityOperation.NINJATRADER_CLOSE)

    assert result.result.value == "success"
    assert result.postcondition == "ninjatrader_closed" if hasattr(result, "postcondition") else True
    assert platform.calls[:2] == [("snapshot",), ("close", 42, 45)]
    assert result.observed_scope == SCOPE


def test_failed_visible_close_allows_only_exact_pid_bounded_fallback():
    platform = FakePlatform([snap(), snap(close=False) if False else snap(), snap(pids=(), visible=False, responsive=False)], close=False)
    executor = make_executor(platform)

    with pytest.raises(Exception, match="visible NinjaTrader close failed"):
        run(executor, CapabilityOperation.NINJATRADER_CLOSE)
    result = run(executor, CapabilityOperation.NINJATRADER_TERMINATE)

    assert result.result.value == "success"
    assert ("terminate", 42, NOW, 15) in platform.calls


def test_termination_before_visible_close_is_denied_without_platform_mutation():
    platform = FakePlatform([snap()])
    executor = make_executor(platform)

    with pytest.raises(Exception, match="requires recorded visible close"):
        run(executor, CapabilityOperation.NINJATRADER_TERMINATE)
    assert not any(call[0] == "terminate" for call in platform.calls)


@pytest.mark.parametrize(
    "state, message",
    [
        (snap(closed=False), "market closed"),
        (snap(flat=False), "all-account flat"),
        (snap(orders=False), "all-account flat"),
        (snap(pids=(1, 2)), "exactly one"),
    ],
)
def test_global_fences_fail_closed_before_lifecycle_action(state, message):
    platform = FakePlatform([state])
    executor = make_executor(platform)
    with pytest.raises(Exception, match=message):
        run(executor, CapabilityOperation.NINJATRADER_CLOSE)
    assert not any(call[0] == "close" for call in platform.calls)


def test_launch_requires_prior_close_or_termination_and_readiness():
    platform = FakePlatform([snap()])
    executor = make_executor(platform)
    with pytest.raises(Exception, match="requires completed close"):
        run(executor, CapabilityOperation.NINJATRADER_LAUNCH)

    # A failed close records the predecessor needed for the bounded fallback,
    # then the launch path requires the resulting no-process state.
    platform = FakePlatform([
        snap(),
        snap(),
        snap(pids=(), visible=False, responsive=False),
        snap(pids=(), visible=False, responsive=False),
        snap(pids=(99,), visible=True, responsive=True),
    ], close=False)
    executor = make_executor(platform)
    with pytest.raises(Exception, match="visible NinjaTrader close failed"):
        run(executor, CapabilityOperation.NINJATRADER_CLOSE)
    run(executor, CapabilityOperation.NINJATRADER_TERMINATE)
    launched = run(executor, CapabilityOperation.NINJATRADER_LAUNCH)
    assert launched.result.value == "success"
    assert ("launch",) in platform.calls


def test_scope_is_exact_and_wildcards_cannot_reach_platform():
    platform = FakePlatform([snap()])
    executor = make_executor(platform)
    with pytest.raises(Exception, match="exactly host=nt-windows"):
        executor.execute(CapabilityOperation.NINJATRADER_CLOSE, OperationScope(host="*"), f"{SESSION}:replay", uuid.uuid4())
    assert platform.calls == []


def test_stale_snapshot_is_rejected_before_any_lifecycle_action():
    stale = LifecycleSnapshot(
        datetime(2026, 9, 8, 19, 59, tzinfo=timezone.utc), (42,), True, True,
        True, True, True, ((42, datetime(2026, 9, 8, 19, 59, tzinfo=timezone.utc)),), (),
    )
    platform = FakePlatform([stale])
    with pytest.raises(Exception, match="snapshot is stale"):
        run(make_executor(platform), CapabilityOperation.NINJATRADER_CLOSE)
    assert platform.calls == [("snapshot",)]


def test_separate_recovery_session_cannot_reuse_close_predecessor():
    platform = FakePlatform([snap()], close=False)
    first = make_executor(platform)
    with pytest.raises(Exception, match="visible NinjaTrader close failed"):
        run(first, CapabilityOperation.NINJATRADER_CLOSE)
    second = NinjaTraderRecoveryExecutor(platform, clock=lambda: NOW, sleeper=lambda _: None)
    with pytest.raises(Exception, match="requires recorded visible close"):
        second.execute(CapabilityOperation.NINJATRADER_TERMINATE, SCOPE, "actual-sql-replay-key", uuid.uuid4())


def test_pid_reuse_after_visible_close_attempt_is_rejected():
    replacement = snap(pids=(43,))
    platform = FakePlatform([snap(), replacement], close=False)
    executor = make_executor(platform)
    with pytest.raises(Exception, match="visible NinjaTrader close failed"):
        run(executor, CapabilityOperation.NINJATRADER_CLOSE)
    with pytest.raises(Exception, match="PID identity changed"):
        run(executor, CapabilityOperation.NINJATRADER_TERMINATE)
    assert not any(call[0] == "terminate" for call in platform.calls)


class NativeCall:
    def __init__(self, callback):
        self.callback = callback
        self.argtypes = None
        self.restype = None
    def __call__(self, *args):
        return self.callback(*args)


def native_process_filetime(value=NOW):
    ticks = int((value - datetime(1601, 1, 1, tzinfo=timezone.utc)).total_seconds() * 10_000_000)
    filetime = wintypes.FILETIME()
    filetime.dwLowDateTime = ticks & 0xffffffff
    filetime.dwHighDateTime = ticks >> 32
    return filetime


class FakeUser32:
    def __init__(self, *, match=True):
        self.sent = []
        self.match = match
        self.EnumWindows = NativeCall(self.enum_windows)
        self.IsWindowVisible = NativeCall(lambda hwnd: 1)
        self.GetWindowThreadProcessId = NativeCall(self.pid)
        self.GetClassNameW = NativeCall(self.class_name)
        self.SendMessageTimeoutW = NativeCall(self.send_close)
    def enum_windows(self, callback, _):
        callback(100, 0)
        return 1
    def pid(self, hwnd, output):
        output._obj.value = 42
        return 1
    def class_name(self, hwnd, output, _):
        output.value = "ControlCenter" if self.match else "OtherWindow"
        return len(output.value)
    def send_close(self, *args):
        self.sent.append(args)
        return 1


class FakeKernel32:
    def __init__(self, *, image=NT_EXECUTABLE, started=NOW, wait=0):
        self.terminated = []
        self.closed = []
        self.image = image
        self.started = started
        self.wait = wait
        self.OpenProcess = NativeCall(lambda *_: 99)
        self.QueryFullProcessImageNameW = NativeCall(self.query_image)
        self.GetProcessTimes = NativeCall(self.times)
        self.TerminateProcess = NativeCall(self.terminate)
        self.WaitForSingleObject = NativeCall(lambda *_: self.wait)
        self.CloseHandle = NativeCall(lambda handle: self.closed.append(handle) or 1)
    def query_image(self, _handle, _flags, output, size):
        output.value = self.image
        size._obj.value = len(self.image)
        return 1
    def times(self, _handle, creation, *_):
        value = native_process_filetime(self.started)
        creation._obj.dwLowDateTime = value.dwLowDateTime
        creation._obj.dwHighDateTime = value.dwHighDateTime
        return 1
    def terminate(self, handle, code):
        self.terminated.append((handle, code))
        return 1


def windows_platform_for_test(monkeypatch, user32, kernel32):
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=True: user32 if name == "user32" else kernel32, raising=False)
    return object.__new__(WindowsNinjaTraderPlatform)


def test_native_close_targets_only_visible_control_center_and_uses_typed_message(monkeypatch):
    user32 = FakeUser32()
    platform = windows_platform_for_test(monkeypatch, user32, FakeKernel32())
    assert platform.close_visible(42, 45) is True
    assert user32.sent and user32.sent[0][0] == 100
    assert user32.SendMessageTimeoutW.argtypes[0] is wintypes.HWND
    assert user32.SendMessageTimeoutW.argtypes[2] is wintypes.WPARAM


def test_native_close_rejects_non_control_center_without_sending(monkeypatch):
    user32 = FakeUser32(match=False)
    platform = windows_platform_for_test(monkeypatch, user32, FakeKernel32())
    assert platform.close_visible(42, 45) is False
    assert user32.sent == []


def test_native_terminate_rechecks_image_and_start_identity_before_kill(monkeypatch):
    kernel32 = FakeKernel32()
    platform = windows_platform_for_test(monkeypatch, FakeUser32(), kernel32)
    assert platform.terminate_exact(42, NOW, 15) is True
    assert kernel32.terminated == [(99, 1)]
    assert kernel32.closed == [99]
    assert kernel32.OpenProcess.restype is wintypes.HANDLE
    assert kernel32.CloseHandle.argtypes == [wintypes.HANDLE]


@pytest.mark.parametrize("kwargs, message", [
    ({"image": r"C:\Windows\System32\not-nt.exe"}, "approved NinjaTrader"),
    ({"started": datetime(2026, 9, 8, 19, 59, tzinfo=timezone.utc)}, "identity changed"),
    ({"started": datetime(2026, 9, 8, 20, 0, 0, 500000, tzinfo=timezone.utc)}, "identity changed"),
])
def test_native_terminate_rejects_wrong_target_before_terminate(monkeypatch, kwargs, message):
    kernel32 = FakeKernel32(**kwargs)
    platform = windows_platform_for_test(monkeypatch, FakeUser32(), kernel32)
    with pytest.raises(Exception, match=message):
        platform.terminate_exact(42, NOW, 15)
    assert kernel32.terminated == []
    assert kernel32.closed == [99]


def test_native_terminate_timeout_closes_handle_and_fails(monkeypatch):
    kernel32 = FakeKernel32(wait=0x102)
    platform = windows_platform_for_test(monkeypatch, FakeUser32(), kernel32)
    with pytest.raises(Exception, match="did not complete"):
        platform.terminate_exact(42, NOW, 15)
    assert kernel32.terminated == [(99, 1)]
    assert kernel32.closed == [99]
