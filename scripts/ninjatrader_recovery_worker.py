#!/usr/bin/env python3
"""Manually launched, one-claim, interactive Windows NT lifecycle worker.

No scheduled task, service, shell dispatch, caller path, or unattended loop.
Start this fixed script inside the authorized console session before the coordinator
issues a permit. It publishes a random visible challenge and accepts one sealed
permit plus one fresh Mac custody acknowledgement from fixed protected files.
PostgreSQL authority remains with the coordinator. A returned dispatch report is
NOT a successful capability receipt or readiness proof.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time

from ninjatrader_console_session import recorded_session
from ninjatrader_recovery_executor import NT_EXECUTABLE, WindowsNinjaTraderPlatform
from ninjatrader_recovery_transport import (
    MAX_RECORDING_FINISH_SECONDS, MAX_PERMIT_SECONDS, ClaimJournal, TransportError, canonical, open_packet, read_fixed, safe_root,
    seal, validate_attendance, validate_challenge, validate_permit, write_fixed,
)

ROOT = Path(r"C:\ProgramData\RalphAttendedRecovery")
PYTHON = Path(r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe")


def verify_root_acl():
    # Fixed read-only ACL check. No request content is interpolated or executed.
    command = r'''
$ErrorActionPreference='Stop'
$root='C:\ProgramData\RalphAttendedRecovery'
$allowed=@('S-1-5-18','S-1-5-32-544')
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
if($identity.Name -cne 'NINJATRADER-JDR\Administrator'){exit 2}
$items=@(Get-Item -LiteralPath $root -Force)+@(Get-ChildItem -LiteralPath $root -Force)
foreach($item in $items){
 if(($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){exit 2}
 $acl=Get-Acl -LiteralPath $item.FullName
 if($item.FullName -eq $root -and -not $acl.AreAccessRulesProtected){exit 2}
 $owner=$acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
 if($owner -notin @('S-1-5-18','S-1-5-32-544',$identity.User.Value)){exit 2}
 foreach($rule in $acl.Access){
  $sid=$rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
  if($sid -notin $allowed -or $rule.AccessControlType -ne 'Allow'){exit 2}
 }
 if($acl.Access.Count -ne 2){exit 2}
}
exit 0
'''
    result = subprocess.run([r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], capture_output=True, timeout=5, check=False)
    if result.returncode != 0:
        raise TransportError("protected worker trust-root ACL verification failed")


class InteractiveWindowsProbe:
    """WTS and input custody evidence from the worker's own interactive session."""
    def __init__(self):
        if os.name != "nt" or socket.gethostname().lower() not in {"nt-windows", "ninjatrader-jdr"}:
            raise TransportError("worker must run on the exact Windows host")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
        self.kernel.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.ProcessIdToSessionId.restype = wintypes.BOOL
        self.wts.WTSQuerySessionInformationW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        self.wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
        self.wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        self.wts.WTSFreeMemory.restype = None

    def session_of(self, pid):
        session = wintypes.DWORD()
        if not self.kernel.ProcessIdToSessionId(pid, ctypes.byref(session)) or session.value == 0:
            raise TransportError("interactive process session unavailable")
        return session.value

    def _query(self, session, info_class, ctype):
        output, size = ctypes.c_void_p(), wintypes.DWORD()
        if not self.wts.WTSQuerySessionInformationW(None, session, info_class, ctypes.byref(output), ctypes.byref(size)):
            raise TransportError("WTS evidence unavailable")
        try:
            if ctype is str:
                if size.value < 2: raise TransportError("empty WTS identity")
                return ctypes.wstring_at(output)
            if size.value < ctypes.sizeof(ctype): raise TransportError("truncated WTS evidence")
            return ctypes.cast(output, ctypes.POINTER(ctype)).contents.value
        finally:
            self.wts.WTSFreeMemory(output)

    def custody(self):
        session = self.session_of(os.getpid())
        # WTSConnectState=8 (0 Active), WTSClientProtocolType=16 (0 console).
        self.kernel.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
        if (self._query(session, 8, ctypes.c_int) != 0
                or self._query(session, 16, ctypes.c_ushort) != 0
                or self.kernel.WTSGetActiveConsoleSessionId() != session
                or self._query(session, 5, str).casefold() != "administrator"
                or self._query(session, 7, str).casefold() != "ninjatrader-jdr"):
            raise TransportError("exact active Administrator console session required")
        class LastInput(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        value = LastInput(ctypes.sizeof(LastInput), 0)
        self.user.GetLastInputInfo.argtypes = [ctypes.POINTER(LastInput)]
        self.user.GetLastInputInfo.restype = wintypes.BOOL
        if not self.user.GetLastInputInfo(ctypes.byref(value)):
            raise TransportError("interactive input evidence unavailable")
        return session, value.dwTime

    def process_ids(self):
        # Fixed read-only query; a failed/empty body never means no processes.
        command = "$ErrorActionPreference='Stop'; $p=@(Get-CimInstance -ClassName Win32_Process -Filter \"Name='NinjaTrader.exe'\" -ErrorAction Stop); ConvertTo-Json -Compress -InputObject @($p | ForEach-Object {$_.ProcessId})"
        result = subprocess.run([r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], capture_output=True, timeout=3, check=False)
        if result.returncode != 0:
            raise TransportError("process enumeration unavailable")
        try: values = json.loads(result.stdout)
        except (ValueError, UnicodeError): raise TransportError("invalid process enumeration")
        if type(values) is not list or any(type(v) is not int or v <= 0 for v in values):
            raise TransportError("invalid process enumeration")
        return values

    def process_identity(self, pid, started, session, *, retain=False):
        if self.session_of(pid) != session:
            raise TransportError("NinjaTrader session does not match attendee")
        kernel = self.kernel
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000 | (0x0001 | 0x00100000 if retain else 0), False, pid)
        if not handle: raise TransportError("exact process cannot be inspected")
        verified = False
        try:
            path, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)) or path.value.casefold() != NT_EXECUTABLE.casefold():
                raise TransportError("unexpected process image")
            creation, exit_, system, user = (wintypes.FILETIME() for _ in range(4))
            kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(v) for v in (creation, exit_, system, user))):
                raise TransportError("process creation evidence unavailable")
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            actual = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
            if started is not None and actual != started:
                raise TransportError("process identity changed")
            verified = True
            return handle if retain else actual
        finally:
            if not retain or not verified:
                kernel.CloseHandle(handle)


def discover_control_center(pid):
    # Read-only UIA discovery runs in a killable subprocess. Win32's WPF class
    # is not the UIA ControlCenter class and cannot stand in for this lookup.
    result = subprocess.run([str(PYTHON), str(Path(__file__).resolve()), "--probe-control-center", str(pid)], capture_output=True, timeout=3, check=False)
    if result.returncode != 0:
        raise TransportError("visible Control Center identity unavailable")
    try: payload = json.loads(result.stdout)
    except (ValueError, UnicodeError): raise TransportError("invalid UIA evidence")
    if type(payload) is not dict or set(payload) != {"hwnd"} or type(payload["hwnd"]) is not int or payload["hwnd"] <= 0:
        raise TransportError("ambiguous Control Center identity")
    return payload["hwnd"]


def dispatch_once(permit, *, probe, custody, assert_safe):
    """Exactly one native effect. Caller must have durably consumed the claim."""
    pid = permit["process_id"]
    started = datetime.fromisoformat(permit["process_started_at"]) if pid is not None else None
    pids = probe.process_ids()
    if pids != ([] if pid is None else [pid]):
        raise TransportError("NinjaTrader process scope changed")
    if pid is not None:
        probe.process_identity(pid, started, custody[0])
    platform = object.__new__(WindowsNinjaTraderPlatform)
    if permit["operation"] == "ninjatrader_close":
        hwnd = discover_control_center(pid)
        user = probe.user
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        found = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(found))
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        if found.value != pid or not user.IsWindowVisible(hwnd):
            raise TransportError("Control Center changed before close")
        probe.process_identity(pid, started, custody[0])
        user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        user.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        result = ctypes.c_size_t()
        assert_safe()  # Last check immediately before the one native effect.
        accepted = bool(user.SendMessageTimeoutW(hwnd, 0x0010, 0, 0, 0x0003, 1000, ctypes.byref(result)))
    elif permit["operation"] == "ninjatrader_terminate":
        # Keep the verified process handle across the final custody/deadline
        # check, so PID reuse cannot change the target after validation.
        kernel = probe.kernel
        handle = probe.process_identity(pid, started, custody[0], retain=True)
        try:
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.TerminateProcess.restype = wintypes.BOOL
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            assert_safe()
            accepted = bool(kernel.TerminateProcess(handle, 1))
            if accepted:
                accepted = kernel.WaitForSingleObject(handle, 1000) == 0
        finally:
            kernel.CloseHandle(handle)
    elif permit["operation"] == "ninjatrader_launch":
        if probe.process_ids() != []:
            raise TransportError("process appeared before launch")
        assert_safe()
        accepted = platform.launch_normal()
    else:
        raise TransportError("operation not allowed")
    return {"dispatch_state": "requested" if accepted else "unknown", "claim_id": permit["claim_id"], "operation": permit["operation"]}


def observe_startup(permit, probe, custody, assert_recording):
    deadline = time.monotonic()+20
    while time.monotonic() < deadline:
        assert_recording()
        if probe.custody() != custody:
            raise TransportError("custody changed during startup observation")
        pids = probe.process_ids()
        if len(pids) > 1: raise TransportError("ambiguous startup")
        if len(pids) == 1:
            pid = pids[0]
            started = probe.process_identity(pid, None, custody[0])
            if started.timestamp() < permit["issued_at"]:
                raise TransportError("startup process predates launch")
            try:
                hwnd = discover_control_center(pid)
                owner = wintypes.DWORD()
                probe.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
                probe.user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                probe.user.IsWindowVisible.argtypes = [wintypes.HWND]
                if owner.value != pid or not probe.user.IsWindowVisible(hwnd):
                    raise TransportError("startup window owner mismatch")
                result = ctypes.c_size_t()
                probe.user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
                probe.user.SendMessageTimeoutW.restype = ctypes.c_ssize_t
                # WM_NULL only: responsiveness observation, never close/input.
                if not probe.user.SendMessageTimeoutW(hwnd, 0, 0, 0, 3, 1000, ctypes.byref(result)):
                    raise TransportError("startup window unresponsive")
                probe.process_identity(pid, started, custody[0])
                probe.user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value != pid or not probe.user.IsWindowVisible(hwnd) or probe.custody() != custody:
                    raise TransportError("startup window or custody changed")
                return {"claim_id": permit["claim_id"], "pid": pid, "started_at": started.isoformat(),
                        "session_id": custody[0], "hwnd": hwnd, "window_state": "visible_responsive", "observed_at": time.time()}
            except TransportError:
                pass
        time.sleep(.2)
    raise TransportError("startup window not observed within bound")


def _run_recorded(session):
    transport_key = read_fixed(ROOT, "transport.key")
    observer_key = read_fixed(ROOT, "observer.key")
    challenge_key = read_fixed(ROOT, "challenge.key")
    if len({transport_key, observer_key, challenge_key}) != 3:
        raise TransportError("authority keys must be distinct")
    probe = InteractiveWindowsProbe()
    custody = probe.custody()
    journal = ClaimJournal(ROOT)
    now = time.time()
    challenge = {"nonce": "".join(str(secrets.randbelow(10)) for _ in range(32)), "session_id": custody[0], "worker_pid": os.getpid(), "issued_at": now, "expires_at": now + 120, "host": "nt-windows", "mode": "attended_console"}
    session._session["recovery_challenge_nonce"] = challenge["nonce"]
    window = session.action(_show_challenge, challenge["nonce"])
    session._session["recovery_result"] = "failed"
    try:
        write_fixed(ROOT, "challenge.json", canonical(seal(challenge, challenge_key, purpose="challenge")))
        consumed = False
        report = {"dispatch_state": "not_dispatched"}
        try:
            deadline = time.monotonic() + 110
            while time.monotonic() < deadline:
                if probe.custody() != custody:
                    raise TransportError("Windows desktop custody changed")
                session.action(window.update)
                try:
                    packet = read_fixed(ROOT, "permit.json")
                    permit = validate_permit(open_packet(packet, transport_key, purpose="dispatch"), challenge, time.time())
                except FileNotFoundError:
                    time.sleep(0.05)
                    continue
                # A mismatched or expired file is a refusal, never a retry loop that
                # could later act unexpectedly when someone replaces its contents.
                def assert_safe():
                    session.action(_no_effect)
                    validate_challenge(challenge, time.time())
                    validate_permit(permit, challenge, time.time())
                    if permit["expires_at"] - time.time() < 1.2:
                        raise TransportError("insufficient dispatch deadline")
                    if probe.custody() != custody:
                        raise TransportError("Windows desktop custody changed")
                    ack = open_packet(read_fixed(ROOT, "attendance.json"), observer_key, purpose="attendance")
                    validate_attendance(ack, challenge, permit, time.time())
                assert_safe()
                session._session["recovery_claim_id"] = permit["claim_id"]
                session._session["recovery_intent_id"] = permit["intent_id"]
                session._session["recovery_operation"] = permit["operation"]
                journal.consume(permit, time.time())
                consumed = True
                report = {"dispatch_state": "unknown", "claim_id": permit["claim_id"], "operation": permit["operation"]}
                report = session.action(dispatch_once, permit, probe=probe, custody=custody, assert_safe=assert_safe)
                session.action(_no_effect)
                break
            else:
                raise TransportError("attended worker request window expired")
        finally:
            # Signed transport report is dispatch evidence only. Never mint success
            # or a full readiness receipt from this acknowledgement.
            report["claim_consumed_locally"] = consumed
            report["reported_at"] = time.time()
            if consumed:
                # This worker cannot dispatch again after leaving the request
                # loop. The durable journal remains consumed even on error.
                report["recording_phase"] = "dispatch_closed"
                report["recording_finish_deadline"] = permit["expires_at"] + MAX_RECORDING_FINISH_SECONDS
            report["recording_session_id"] = session._session["session_id"]
            report["console_lease_generation"] = session._session["lease_generation"]
            write_fixed(ROOT, "dispatch-report.json", canonical(seal(report, transport_key, purpose="dispatch_report")))
        if consumed and permit["operation"] == "ninjatrader_launch":
            try:
                startup = session.action(observe_startup, permit, probe, custody, lambda: session.action(_no_effect))
                session.action(_no_effect)
            except Exception:
                startup = {"claim_id": permit["claim_id"], "window_state": "unknown", "observed_at": time.time()}
            write_fixed(ROOT, "startup-report.json", canonical(seal(startup, transport_key, purpose="startup_report")))
        # Keep the challenge visible until the independently recording Mac observer
        # has finalized. No effect is possible here; the consumed claim is immutable.
        # A consumed claim and expired effect permit cannot be revived by this
        # phase. Its separate bounded clock covers permit expiry, durable receipt
        # publication, observer shutdown and relay latency; no process effect is
        # reachable here. Also cap monotonic elapsed time against clock regression.
        finish_deadline = report["recording_finish_deadline"]
        finish_monotonic = time.monotonic()+min(MAX_RECORDING_FINISH_SECONDS+MAX_PERMIT_SECONDS,
                                               max(0,finish_deadline-time.time()))
        while time.time()<finish_deadline and time.monotonic()<finish_monotonic:
            if probe.custody() != custody:
                raise TransportError("Windows desktop custody changed during recording finish")
            session.action(window.update)
            try:
                finished = open_packet(read_fixed(ROOT,"recording-finish.json"),transport_key,purpose="recording_finish")
            except FileNotFoundError:
                time.sleep(.1); continue
            expected = {"claim_id":permit["claim_id"],"nonce":challenge["nonce"],"recording_session_id":session._session["session_id"]}
            if finished != expected: raise TransportError("recording finish binding mismatch")
            if time.time() >= finish_deadline or time.monotonic() >= finish_monotonic:
                raise TransportError("recording finish acknowledgement expired")
            if probe.custody() != custody:
                raise TransportError("Windows desktop custody changed during recording finish")
            # Fresh native capture/lease checks at completion; a signed finish
            # acknowledgement alone is never readiness or capture evidence.
            session.action(_no_effect)
            session._session["recovery_result"] = "complete"
            session._session["recovery_recording_phase"] = "dispatch_closed"
            return report
        raise TransportError("recording finish acknowledgement unavailable")
    finally:
        # A refused broker action must not inject even cleanup UI. Destroy the
        # challenge only while custody remains ours; process exit removes it.
        try: session.action(window.destroy)
        except Exception: pass


def _no_effect():
    return None


def _show_challenge(nonce):
    import tkinter
    window = tkinter.Tk()
    window.title("Ralph attended recovery custody challenge")
    window.attributes("-topmost", True)
    tkinter.Label(window, text="RALPH RECOVERY " + nonce, font=("Consolas", 18)).pack(padx=12, pady=12)
    window.update()
    return window


def run_once():
    if os.name != "nt": raise TransportError("interactive Windows worker required")
    safe_root(ROOT)
    verify_root_acl()
    session = None
    try:
        with recorded_session() as session:
            return _run_recorded(session)
    finally:
        if session is not None and session.evidence is not None:
            # Final recording evidence is separately reconciled after the durable
            # UNKNOWN receipt; capture shutdown may outlast the effect budget.
            evidence = session.evidence
            write_fixed(ROOT, "recording-report.json", canonical(seal(evidence,
                read_fixed(ROOT, "transport.key"), purpose="console_recording")))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--probe-control-center" and sys.argv[2].isdigit():
        from pywinauto import Desktop
        matches = [int(window.handle) for window in Desktop(backend="uia").windows()
                   if window.process_id() == int(sys.argv[2]) and window.is_visible()
                   and window.element_info.class_name == "ControlCenter"]
        if len(matches) != 1: return 1
        print(json.dumps({"hwnd": matches[0]}))
        return 0
    if sys.argv[1:] != ["--once"]:
        return 2
    try:
        print(json.dumps(run_once(), sort_keys=True))
        return 0
    except Exception:
        print('{"dispatch_state":"blocked_or_unknown","reason":"reconciliation_required"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
