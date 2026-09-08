#!/usr/bin/env python3
"""Typed, simulation-only NinjaTrader lifecycle executor (#1616).

This is the adapter seam for ``execute_typed_capability``.  It deliberately
accepts only the three lifecycle operations and an exact ``nt-windows`` scope.
The durable capability layer remains the authority for grants, leases, replay,
kill-switch, market and risk evidence; this adapter adds the host-side safety
fences that cannot be proved by a generic executor.

There is no CLI or automatic binding here.  A reviewed service must construct
the adapter with a concrete Windows platform and pass it to the existing typed
capability boundary.  The platform protocol is also the seam for attended UI
tests without touching a host during unit tests.
"""
from __future__ import annotations

import socket
import subprocess
import time
import uuid
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from incident_operational_capability import (
    CapabilityOperation,
    CapabilityResult,
    OperationScope,
    OperationalExecutorError,
    OperationalOutcome,
    scope_digest,
)

NT_HOST = "nt-windows"
NT_EXECUTABLE = r"C:\Program Files\NinjaTrader 8\bin\NinjaTrader.exe"
MAX_CLOSE_SECONDS = 45
MAX_TERMINATE_SECONDS = 15
MAX_LAUNCH_SECONDS = 90
MAX_SNAPSHOT_AGE_SECONDS = 10


@dataclass(frozen=True)
class LifecycleSnapshot:
    """Independently observed state used by every lifecycle fence."""

    observed_at: datetime
    process_ids: tuple[int, ...]
    control_center_visible: bool
    control_center_responsive: bool
    all_accounts_flat: bool
    working_orders_clear: bool
    market_closed: bool
    process_started_at: tuple[tuple[int, datetime], ...] = ()
    blocking_dialogs: tuple[str, ...] = ()

    @property
    def process_present(self) -> bool:
        return bool(self.process_ids)


class NinjaTraderPlatform(Protocol):
    """Bound, typed host operations; implementations must be synchronous."""

    def snapshot(self) -> LifecycleSnapshot: ...

    def close_visible(self, process_id: int, timeout_seconds: int) -> bool: ...

    def terminate_exact(self, process_id: int, expected_started_at: datetime, timeout_seconds: int) -> bool: ...

    def launch_normal(self) -> bool: ...


class WindowsNinjaTraderPlatform:
    """Concrete Windows UI/process adapter.

    The authoritative evidence reader is supplied by the deployment because
    all-account broker flatness is not a property of the NT process itself.
    UI close, exact-PID termination, and normal launch are fixed operations;
    no arbitrary command text is accepted by this class.
    """

    def __init__(self, *, evidence_reader):
        if socket.gethostname().lower() not in {NT_HOST, "ninjatrader-jdr"}:
            raise OperationalExecutorError("NinjaTrader adapter must run on nt-windows")
        if not callable(evidence_reader):
            raise OperationalExecutorError("authoritative NT evidence reader is required")
        self._evidence_reader = evidence_reader

    def snapshot(self) -> LifecycleSnapshot:
        snapshot = self._evidence_reader()
        if type(snapshot) is not LifecycleSnapshot:
            raise OperationalExecutorError("authoritative NT evidence reader returned invalid state")
        return snapshot

    def close_visible(self, process_id: int, timeout_seconds: int) -> bool:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            HWND = wintypes.HWND
            winfunctype = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
            user32.EnumWindows.argtypes = [winfunctype(wintypes.BOOL, HWND, wintypes.LPARAM), wintypes.LPARAM]
            user32.EnumWindows.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetClassNameW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.restype = ctypes.c_int
            found = []
            @winfunctype(wintypes.BOOL, HWND, wintypes.LPARAM)
            def visit(hwnd, _):
                if not user32.IsWindowVisible(hwnd):
                    return True
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                name = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, name, len(name))
                if pid.value == process_id and name.value == "ControlCenter":
                    found.append(hwnd)
                    return False
                return True
            user32.EnumWindows(visit, 0)
            if not found:
                return False
            # WM_CLOSE through SendMessageTimeout is the same visible window
            # close request, with an OS-enforced deadline.  pywinauto's
            # click_input has no cancellation guarantee and could leave an
            # executor blocked while the lifecycle request remains live.
            user32.SendMessageTimeoutW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
            ]
            user32.SendMessageTimeoutW.restype = getattr(wintypes, "LRESULT", ctypes.c_ssize_t)
            result = ctypes.c_size_t()
            sent = user32.SendMessageTimeoutW(
                found[0], 0x0010, 0, 0, 0x0002 | 0x0001,
                max(1, int(timeout_seconds * 1000)), ctypes.byref(result),
            )
            return bool(sent)
        except Exception as exc:
            raise OperationalExecutorError(f"visible Control Center close failed: {exc}") from exc

    def terminate_exact(self, process_id: int, expected_started_at: datetime, timeout_seconds: int) -> bool:
        if type(process_id) is not int or process_id <= 0:
            raise OperationalExecutorError("invalid NinjaTrader PID")
        if type(expected_started_at) is not datetime or expected_started_at.tzinfo is None:
            raise OperationalExecutorError("process start identity is invalid")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_TERMINATE = 0x0001
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        # ctypes defaults to a 32-bit int return; HANDLE is pointer-sized.
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, process_id)
        if not handle:
            raise OperationalExecutorError("exact NinjaTrader PID could not be opened")
        try:
            path = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path))
            kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
            if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                raise OperationalExecutorError("NinjaTrader image path could not be verified")
            if path.value.casefold() != NT_EXECUTABLE.casefold():
                raise OperationalExecutorError("PID image is not the approved NinjaTrader executable")
            creation = wintypes.FILETIME(); exit_time = wintypes.FILETIME()
            kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
            kernel.GetProcessTimes.restype = wintypes.BOOL
            if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(wintypes.FILETIME()), ctypes.byref(wintypes.FILETIME())):
                raise OperationalExecutorError("NinjaTrader process start time could not be verified")
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
            expected = expected_started_at.astimezone(timezone.utc)
            delta = expected - epoch
            expected_ticks = (
                delta.days * 86400 * 10_000_000
                + delta.seconds * 10_000_000
                + delta.microseconds * 10
            )
            # Python datetimes carry microseconds; FILETIME carries 100ns.
            # Compare only the representable microsecond prefix.  A one-second
            # tolerance would authorize a different process instance after a
            # fast PID reuse and is therefore forbidden.
            if ticks // 10 != expected_ticks // 10:
                raise OperationalExecutorError("NinjaTrader process identity changed before termination")
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.TerminateProcess.restype = wintypes.BOOL
            if not kernel.TerminateProcess(handle, 1):
                raise OperationalExecutorError("exact NinjaTrader termination request failed")
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            if kernel.WaitForSingleObject(handle, max(1, int(timeout_seconds * 1000))) != 0:
                raise OperationalExecutorError("exact NinjaTrader termination did not complete")
            return True
        finally:
            kernel.CloseHandle(handle)

    def launch_normal(self) -> bool:
        try:
            subprocess.Popen([NT_EXECUTABLE], cwd=NT_EXECUTABLE.rsplit("\\", 1)[0])
        except OSError as exc:
            raise OperationalExecutorError(f"normal NinjaTrader launch failed: {exc}") from exc
        return True


class NinjaTraderRecoveryExecutor:
    """Fail-closed executor for exact, simulation-only NT lifecycle actions."""

    def __init__(self, platform: NinjaTraderPlatform, *, clock=None, sleeper=None, monotonic=None):
        self._platform = platform
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleeper or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._close_attempt: tuple[str, int, datetime] | None = None
        self._terminated_claim: uuid.UUID | None = None

    def execute(
        self,
        operation: CapabilityOperation,
        scope: OperationScope,
        replay_key: str,
        execution_claim_id: uuid.UUID,
    ) -> OperationalOutcome:
        if type(operation) is not CapabilityOperation or operation not in {
            CapabilityOperation.NINJATRADER_CLOSE,
            CapabilityOperation.NINJATRADER_TERMINATE,
            CapabilityOperation.NINJATRADER_LAUNCH,
        }:
            raise OperationalExecutorError("unsupported NinjaTrader lifecycle operation")
        self._validate_scope(scope)
        if type(execution_claim_id) is not uuid.UUID or not isinstance(replay_key, str) or not replay_key:
            raise OperationalExecutorError("invalid execution claim")
        before = self._snapshot()
        self._require_global_fence(before)
        if operation is CapabilityOperation.NINJATRADER_CLOSE:
            return self._close(scope, execution_claim_id, before)
        if operation is CapabilityOperation.NINJATRADER_TERMINATE:
            return self._terminate(scope, execution_claim_id, before)
        return self._launch(scope, execution_claim_id, before)

    def _close(self, scope, claim_id, before):
        pid = self._single_pid(before)
        identity = self._process_start(before, pid)
        self._close_attempt = (scope.host, pid, identity)
        if not self._platform.close_visible(pid, MAX_CLOSE_SECONDS):
            raise OperationalExecutorError("visible NinjaTrader close failed")
        after = self._wait_for(lambda s: not s.process_present, MAX_CLOSE_SECONDS)
        if after is None:
            raise OperationalExecutorError("NinjaTrader remained after visible close")
        return self._success(CapabilityOperation.NINJATRADER_CLOSE, scope, claim_id, after, "ninjatrader_closed")

    def _terminate(self, scope, claim_id, before):
        if self._close_attempt is None:
            raise OperationalExecutorError("bounded termination requires recorded visible close attempt")
        pid = self._single_pid(before)
        attempt_host, attempt_pid, attempt_started = self._close_attempt
        if attempt_host != scope.host or attempt_pid != pid or attempt_started != self._process_start(before, pid):
            raise OperationalExecutorError("NinjaTrader PID identity changed after visible close")
        if not self._platform.terminate_exact(pid, attempt_started, MAX_TERMINATE_SECONDS):
            raise OperationalExecutorError("bounded exact-PID termination failed")
        after = self._wait_for(lambda s: not s.process_present, MAX_TERMINATE_SECONDS)
        if after is None:
            raise OperationalExecutorError("NinjaTrader remained after bounded termination")
        self._terminated_claim = claim_id
        return self._success(CapabilityOperation.NINJATRADER_TERMINATE, scope, claim_id, after, "ninjatrader_terminated")

    def _launch(self, scope, claim_id, before):
        if self._close_attempt is None and self._terminated_claim is None:
            raise OperationalExecutorError("normal launch requires completed close or termination")
        if before.process_present:
            raise OperationalExecutorError("NinjaTrader is already running")
        if not self._platform.launch_normal():
            raise OperationalExecutorError("normal launch was refused")
        after = self._wait_for(
            lambda s: len(s.process_ids) == 1 and s.process_present and s.control_center_visible and s.control_center_responsive
            and not s.blocking_dialogs,
            MAX_LAUNCH_SECONDS,
        )
        if after is None:
            raise OperationalExecutorError("NinjaTrader readiness did not complete")
        self._single_pid(after)
        self._process_start(after, after.process_ids[0])
        return self._success(CapabilityOperation.NINJATRADER_LAUNCH, scope, claim_id, after, "ninjatrader_launched")

    def _wait_for(self, predicate, timeout_seconds):
        deadline = self._monotonic() + timeout_seconds
        while True:
            snapshot = self._snapshot()
            if predicate(snapshot):
                return snapshot
            if self._monotonic() >= deadline:
                return None
            self._sleep(1)

    def _snapshot(self) -> LifecycleSnapshot:
        snapshot = self._platform.snapshot()
        if type(snapshot) is not LifecycleSnapshot:
            raise OperationalExecutorError("platform returned invalid lifecycle snapshot")
        observed = snapshot.observed_at
        now = self._clock()
        if type(now) is not datetime or now.tzinfo is None or type(observed) is not datetime or observed.tzinfo is None:
            raise OperationalExecutorError("lifecycle snapshot clock evidence is invalid")
        age = (now.astimezone(timezone.utc) - observed.astimezone(timezone.utc)).total_seconds()
        if age < 0 or age > MAX_SNAPSHOT_AGE_SECONDS:
            raise OperationalExecutorError("lifecycle snapshot is stale")
        return snapshot

    @staticmethod
    def _single_pid(snapshot: LifecycleSnapshot) -> int:
        if len(snapshot.process_ids) != 1 or type(snapshot.process_ids[0]) is not int or snapshot.process_ids[0] <= 0:
            raise OperationalExecutorError("expected exactly one NinjaTrader process")
        return snapshot.process_ids[0]

    @staticmethod
    def _require_global_fence(snapshot: LifecycleSnapshot) -> None:
        if any(type(value) is not bool for value in (
            snapshot.control_center_visible, snapshot.control_center_responsive,
            snapshot.all_accounts_flat, snapshot.working_orders_clear, snapshot.market_closed,
        )):
            raise OperationalExecutorError("global fence evidence types are invalid")
        if not snapshot.market_closed:
            raise OperationalExecutorError("NinjaTrader lifecycle action requires market closed")
        if not snapshot.all_accounts_flat or not snapshot.working_orders_clear:
            raise OperationalExecutorError("all-account flat and working-order evidence required")

    @staticmethod
    def _process_start(snapshot: LifecycleSnapshot, pid: int) -> datetime:
        starts = dict(snapshot.process_started_at)
        started = starts.get(pid)
        if type(started) is not datetime or started.tzinfo is None:
            raise OperationalExecutorError("process start identity evidence is missing")
        return started

    @staticmethod
    def _validate_scope(scope: OperationScope) -> None:
        if type(scope) is not OperationScope or scope.host != NT_HOST or any(
            value is not None for value in (
                scope.account_id, scope.instrument, scope.order_id, scope.copier_id,
                scope.quantity, scope.feed, scope.side, scope.provider,
            )
        ):
            raise OperationalExecutorError("scope must be exactly host=nt-windows")

    def _success(self, operation, scope, claim_id, snapshot, postcondition):
        return OperationalOutcome(
            CapabilityResult.SUCCESS, operation, scope_digest(scope),
            flat_after_action=snapshot.all_accounts_flat and snapshot.working_orders_clear,
            observed_scope=scope, observation_id=f"nt-recovery:{claim_id}",
            observed_at=snapshot.observed_at, postcondition=postcondition,
        )
