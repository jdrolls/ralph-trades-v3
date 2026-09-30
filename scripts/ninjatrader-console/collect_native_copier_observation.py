#!/usr/bin/env python3
"""Record a request-gated native read-only copier inventory candidate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import inspect_copier_structure as inspector
import collect_copier_structure as recorder
from copier_native_observer_protocol import NativeObserverError, validate_response
from nt_ui_lease import LeaseStore, _windows_reparse_point
from record_computer_use import RecordingError

ROOT = recorder.ROOT
OWNER = "copier-native-observation"
EXTRA_SOURCE_FILES = recorder.NATIVE_OBSERVER_SOURCE_FILES
REQUEST_DIR = ROOT / "native-observer"
REQUEST = REQUEST_DIR / "request.json"
RESPONSE = REQUEST_DIR / "response.json"
INVOKER = SCRIPTS / "ninjatrader-provisioning" / "Invoke-RalphCopierNativeObserver.ps1"
MAX_RESPONSE = 4096


def _real_file(path: Path) -> bool:
    try:
        return (not path.is_symlink() and not _windows_reparse_point(path)
                and path.is_file() and path.stat().st_size <= MAX_RESPONSE)
    except OSError:
        return False


def _invoke(identity, nonce):
    pid, session_id, start_ticks, hwnd = identity
    argv = [inspector.POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(INVOKER),
            "-ExpectedProcessId", str(pid), "-ExpectedSessionId", str(session_id),
            "-ExpectedStartTicks", start_ticks, "-WindowHandle", str(hwnd)]
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        raise inspector.PassiveInspectionError("native_observer_invoke") from None
    if (result.returncode == 12 and result.stdout == b''
            and result.stderr == b'native_observer_root_binding_unverified'):
        raise inspector.PassiveInspectionError("native_observer_root_binding_unverified")
    if result.returncode != 0 or result.stdout != b'{"invoked":true}' or result.stderr:
        raise inspector.PassiveInspectionError("native_observer_invoke")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if RESPONSE.exists():
            if not _real_file(RESPONSE):
                raise inspector.PassiveInspectionError("native_observer_response")
            raw = RESPONSE.read_bytes()
            try:
                RESPONSE.unlink()
                data = validate_response(raw, nonce)
            except (OSError, NativeObserverError):
                raise inspector.PassiveInspectionError("native_observer_response") from None
            return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        time.sleep(.025)
    raise inspector.PassiveInspectionError("native_observer_timeout")


def inspect(identity):
    if sys.platform != "win32" or _windows_reparse_point(REQUEST_DIR) or REQUEST_DIR.is_symlink():
        raise inspector.PassiveInspectionError("native_observer_request")
    if REQUEST.exists() or RESPONSE.exists():
        raise inspector.PassiveInspectionError("native_observer_request")
    try:
        lease = LeaseStore(ROOT).status()
        if (lease.get("state") != "AGENT_OWNED" or lease.get("owner") != OWNER
                or lease.get("rdp_latched") is not False or type(lease.get("generation")) is not int):
            raise ValueError
        nonce = secrets.token_hex(16)
        request = {
            "version": 1, "nonce": nonce, "process_id": identity[0], "session_id": identity[1],
            "start_ticks": identity[2], "window_handle": str(identity[3]), "owner": OWNER,
            "lease_generation": lease["generation"],
        }
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("ascii")
        if len(encoded) > 2048 or _windows_reparse_point(REQUEST_DIR):
            raise ValueError
        fd = os.open(REQUEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        response = _invoke(identity, nonce)
        return response
    except inspector.PassiveInspectionError:
        raise
    except Exception:
        raise inspector.PassiveInspectionError("native_observer_request") from None
    finally:
        try:
            if REQUEST.exists() and not REQUEST.is_symlink() and not _windows_reparse_point(REQUEST):
                REQUEST.unlink()
        except OSError:
            pass


def collect(identity):
    observed_status = []
    def inspect_and_remember(target):
        raw = inspect(target)
        observed_status.append(json.loads(raw.decode("utf-8"))["status"])
        return raw

    result = recorder.collect(
        identity, inspect_fn=inspect_and_remember, result_kind="native_observer_candidate",
        coverage="bounded_inventory_candidate", extra_source_files=EXTRA_SOURCE_FILES,
        artifact_name="native-copier-observer.json", owner=OWNER,
    )
    result["verdict"] = "recorded_native_observer_candidate"
    result["candidate_status"] = observed_status[0]
    result["authoritative_topology"] = False
    result["complete"] = False
    return result


def main(argv=None):
    parser = recorder.argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--process-id", required=True, type=int)
    parser.add_argument("--session-id", required=True, type=int)
    parser.add_argument("--start-ticks", required=True)
    parser.add_argument("--window-handle", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        result = collect((args.process_id, args.session_id, args.start_ticks, args.window_handle))
        print(json.dumps(result, sort_keys=True))
        return 0
    except BaseException:
        print('{"verdict":"NOT_READY","reason":"recorded_native_observer_failed"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
