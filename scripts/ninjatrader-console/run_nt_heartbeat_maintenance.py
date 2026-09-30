#!/usr/bin/env python3
"""On-demand, attended entrypoint for the scoped NT heartbeat maintenance path.

The request, owner key, and configuration are provisioned under the fixed
RalphSharedConsole root.  This module deliberately accepts no source path,
URL, command, UI selector, grant, or key-generation argument.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
import time
from typing import Any, Mapping

HERE = pathlib.Path(__file__).resolve()
SCRIPTS = HERE.parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(HERE.parent))

from nt_heartbeat_maintenance import (  # noqa: E402
    AppendOnlyJournal,
    NativeRiskReader,
    PolicyError,
    _risk_clear,
    backend_scope,
    execute_maintenance,
    MaintenanceUnknown,
    validate_grant,
)
from nt_heartbeat_native_read import NativeCrossTradeReader  # noqa: E402
from nt_heartbeat_deploy_windows import DeployError, NativeWindowsProbe, build_backend  # noqa: E402
from nt_recovery_drill import ScreenshotCapture, SENSITIVE, _artifacts, assert_console_ready  # noqa: E402
from nt_ui_lease import DEFAULT_ROOT, LeaseError, LeaseStore  # noqa: E402
from record_computer_use import ComputerUseRecorder, RecordingError  # noqa: E402


MAINTENANCE_ROOT = pathlib.Path(r"C:\ProgramData\RalphSharedConsole\heartbeat-maintenance")
CONFIG_PATH = MAINTENANCE_ROOT / "config.json"
REQUEST_PATH = MAINTENANCE_ROOT / "request.json"
OWNER_KEY_PATH = MAINTENANCE_ROOT / "owner-hmac.key"
CROSSTRADE_KEY_PATH = MAINTENANCE_ROOT / "crosstrade-rest.key"
JOURNAL_PATH = MAINTENANCE_ROOT / "maintenance.jsonl"
BUNDLE_ROOT = MAINTENANCE_ROOT / "bundle"
CODE_ROOT = BUNDLE_ROOT
CODE_MANIFEST_PATH = BUNDLE_ROOT / "manifest.json"
EXPECTED_ENTRYPOINT = BUNDLE_ROOT / "scripts" / "ninjatrader-console" / "run_nt_heartbeat_maintenance.py"
CODE_FILES = (
    "scripts/ninjatrader-console/run_nt_heartbeat_maintenance.py",
    "scripts/nt_heartbeat_maintenance.py",
    "scripts/nt_heartbeat_native_read.py",
    "scripts/ninjatrader-console/nt_heartbeat_deploy_windows.py",
    "scripts/ninjatrader-console/nt_ui_lease.py",
    "scripts/ninjatrader-console/record_computer_use.py",
    "scripts/ninjatrader-console/nt_recovery_drill.py",
    "services/nt-webhook/RalphTickHeartbeatExporter.cs",
)
_CONFIG_FIELDS = {"enabled", "kill_switch_active"}


def _fixed_file(path: pathlib.Path) -> pathlib.Path:
    current = path
    while current != current.parent:
        if current.is_symlink():
            raise PolicyError("owner-provisioned path is unsafe")
        current = current.parent
    if path.is_symlink() or not path.is_file():
        raise PolicyError("owner-provisioned maintenance file unavailable")
    return path


def _json_file(path: pathlib.Path) -> dict[str, Any]:
    _fixed_file(path)

    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"nonfinite JSON value: {value}")

    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=reject_duplicates,
            parse_constant=reject_constant,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PolicyError("owner-provisioned maintenance JSON is invalid") from exc
    if type(value) is not dict:
        raise PolicyError("owner-provisioned maintenance JSON must be an object")
    return value


def _load_config() -> dict[str, bool]:
    value = _json_file(CONFIG_PATH)
    if set(value) != _CONFIG_FIELDS or type(value.get("enabled")) is not bool or type(value.get("kill_switch_active")) is not bool:
        raise PolicyError("maintenance config fields are invalid")
    if value["enabled"] is not True:
        raise PolicyError("maintenance is not explicitly enabled")
    return {"enabled": True, "kill_switch_active": value["kill_switch_active"]}


def _load_owner_key() -> bytes:
    key = _fixed_file(OWNER_KEY_PATH).read_bytes()
    if len(key) < 32:
        raise PolicyError("owner key is unavailable or too short")
    return key


def _load_cross_trade_key() -> str:
    value = _fixed_file(CROSSTRADE_KEY_PATH).read_bytes()
    if not value or len(value) > 4096:
        raise PolicyError("CrossTrade key is unavailable or malformed")
    try:
        key = value.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise PolicyError("CrossTrade key is malformed") from exc
    if not key or any(ord(char) < 0x20 or ord(char) == 0x7F for char in key):
        raise PolicyError("CrossTrade key is malformed")
    return key


def _load_request() -> dict[str, Any]:
    return _json_file(REQUEST_PATH)


def _assert_fixed_roots() -> None:
    expected = pathlib.Path(DEFAULT_ROOT)
    if pathlib.Path(os.path.abspath(expected)) != pathlib.Path(os.path.abspath(MAINTENANCE_ROOT.parent)):
        raise PolicyError("maintenance root is not the provisioned shared console root")
    if MAINTENANCE_ROOT.is_symlink() or not MAINTENANCE_ROOT.is_dir():
        raise PolicyError("maintenance root is unavailable or unsafe")
    if os.name == "nt" and HERE != EXPECTED_ENTRYPOINT:
        raise PolicyError("entrypoint is outside the fixed maintenance bundle")
    if BUNDLE_ROOT.is_symlink() or not BUNDLE_ROOT.is_dir():
        raise PolicyError("maintenance bundle is unavailable or unsafe")


def _validate_code_manifest(grant):
    manifest = _json_file(CODE_MANIFEST_PATH)
    if set(manifest) != {"ref", "files"} or manifest.get("ref") != grant.ref or type(manifest.get("files")) is not dict:
        raise PolicyError("code manifest is not bound to the signed release")
    if set(manifest["files"]) != set(CODE_FILES):
        raise PolicyError("code manifest file set is not fixed")
    for relative in CODE_FILES:
        digest = manifest["files"].get(relative)
        if type(digest) is not str or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PolicyError("code manifest digest is malformed")
        path = CODE_ROOT / relative
        actual = hashlib.sha256(_fixed_file(path).read_bytes()).hexdigest()
        if actual != digest:
            raise PolicyError("code bundle digest mismatch")


def _recorded_session_factory(lease: LeaseStore, evidence_root: pathlib.Path):
    capture_backend = ScreenshotCapture(interval=0.5, stimulus="rustdesk", startup_timeout=10)
    recorder = ComputerUseRecorder(evidence_root, lease, capture_backend, secret_patterns=[SENSITIVE.pattern])

    def factory(grant):
        session_id = "heartbeat-" + grant.request_id
        session = None

        def artifacts():
            handle = None if session is None else session._session.get("handle")
            if handle is None:
                raise RecordingError("capture handle unavailable")
            return _artifacts(evidence_root, handle, session_id)

        session = recorder.session(grant.request_id, session_id, artifacts, True,
                                   owner="heartbeat-maintenance", heartbeat_interval=0.25)
        return session

    factory.recorder = recorder  # type: ignore[attr-defined]
    return factory


def _assert_lease_free(lease):
    # Read the validated state without status(), which can create or suspend
    # a lease. The mandatory session rechecks atomically when acquiring it.
    state = lease._read()
    if state.get("state") != "FREE" or state.get("rdp_latched") is not False or lease.probe.human_input_fresh():
        raise PolicyError("shared console lease is not free")


def _runtime(config: Mapping[str, bool]):
    _assert_fixed_roots()
    if os.name != "nt":
        raise PolicyError("heartbeat maintenance must run in the active Windows console")
    key = _load_owner_key()
    request = _load_request()
    # Validate before constructing any adapter or acquiring the UI lease.
    grant = validate_grant(request, secret=key)
    _validate_code_manifest(grant)
    probe = NativeWindowsProbe()
    for protected in (DEFAULT_ROOT, MAINTENANCE_ROOT, CODE_ROOT, CONFIG_PATH, REQUEST_PATH,
                      OWNER_KEY_PATH, CROSSTRADE_KEY_PATH, CODE_MANIFEST_PATH):
        probe.assert_protected_root(str(protected))
    lease = LeaseStore(DEFAULT_ROOT)
    assert_console_ready(lease)
    _assert_lease_free(lease)
    client = NativeCrossTradeReader(secret_key=_load_cross_trade_key())
    risk = NativeRiskReader(client)
    backend = build_backend(probe)
    target = backend_scope(grant)
    backend.preflight(target)
    _risk_clear(grant, risk.read(grant, raise_on_degraded=True), time.time())
    factory = _recorded_session_factory(lease, pathlib.Path(DEFAULT_ROOT))
    journal = AppendOnlyJournal(JOURNAL_PATH, protected_root=MAINTENANCE_ROOT)
    return grant, key, backend, risk, factory, journal, config


def run(command: str) -> int:
    if command == "preflight":
        _assert_fixed_roots()
        config = _load_config()
        key = _load_owner_key()
        request = _load_request()
        grant = validate_grant(request, secret=key)
        if os.name != "nt":
            raise PolicyError("heartbeat maintenance must run in the active Windows console")
        _validate_code_manifest(grant)
        probe = NativeWindowsProbe()
        for protected in (DEFAULT_ROOT, MAINTENANCE_ROOT, CODE_ROOT, CONFIG_PATH, REQUEST_PATH,
                          OWNER_KEY_PATH, CROSSTRADE_KEY_PATH, CODE_MANIFEST_PATH):
            probe.assert_protected_root(str(protected))
        lease = LeaseStore(DEFAULT_ROOT)
        assert_console_ready(lease)
        _assert_lease_free(lease)
        risk = NativeRiskReader(NativeCrossTradeReader(secret_key=_load_cross_trade_key()))
        _risk_clear(grant, risk.read(grant, raise_on_degraded=True), time.time())
        backend = build_backend(probe)
        backend.preflight(backend_scope(grant))
        ScreenshotCapture(interval=0.5, stimulus="rustdesk", startup_timeout=10)
        print(json.dumps({"ready": True, "enabled": config["enabled"], "kill_switch_active": config["kill_switch_active"]}, sort_keys=True))
        return 0
    if command != "execute":
        raise PolicyError("unsupported command")
    config = _load_config()
    if config["kill_switch_active"] is not False:
        raise PolicyError("maintenance kill switch active or unavailable")
    grant, key, backend, risk, factory, journal, _ = _runtime(config)
    initial_config = dict(config)
    def kill_switch():
        try:
            backend.p.assert_protected_root(str(CONFIG_PATH))
            _validate_code_manifest(grant)
            current = _load_config()
        except Exception:
            return True
        return current != initial_config or current["kill_switch_active"] is not False
    result = execute_maintenance(
        grant, secret=key, journal=journal, backend=backend, risk_gate=risk,
        recorded_session_factory=factory, kill_switch=kill_switch,
    )
    print(json.dumps(dict(result), sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "execute"))
    args = parser.parse_args(argv)
    try:
        return run(args.command)
    except Exception:
        print("ERROR: HEARTBEAT_MAINTENANCE_REFUSED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
