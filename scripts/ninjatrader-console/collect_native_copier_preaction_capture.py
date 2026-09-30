#!/usr/bin/env python3
"""Record and bind one signed, read-only native copier pre-action capture.

This source does not provide a dispatch path. It requires an already claimed
fixed #1617 intent, uses the mandatory console recording broker, invokes only
the fixed read-only AddOn menu item, and sends the signed envelope to the
guarded database verifier. The pre-action roster is a commitment for later
comparison; it is not an action receipt or proof of drain.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from uuid import UUID

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import collect_copier_structure as recorder
import inspect_copier_structure as inspector
from copier_native_capture_v1 import (
    APEX_ASSEMBLY_SHA256, COPIER_ID, NativeCaptureError,
    sanitize_native_capture_for_database,
)
from copier_observation_store import DurableCopierObservationStore
from nt_ui_lease import LeaseStore, _windows_reparse_point
from record_computer_use import ComputerUseRecorder, RecordingError


ROOT = recorder.ROOT
OWNER = "copier-native-observation"
REQUEST_DIR = ROOT / "native-observer"
REQUEST = REQUEST_DIR / "request.json"
RESPONSE = REQUEST_DIR / "response.json"
INVOKER = SCRIPTS / "ninjatrader-provisioning" / "Invoke-RalphCopierNativeObserver.ps1"
MAX_RESPONSE = 65536
WAIT_SECONDS = 3.0
_UUID_FIELDS = ("durable_intent_id", "execution_claim_id", "grant_id", "lease_id")
_DIGEST_FIELDS = ("action_plan_digest", "desired_topology_digest", "exclusion_attestation_digest")
_OBSERVATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_NONCE = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class NativeCaptureContext:
    durable_intent_id: UUID
    execution_claim_id: UUID
    pre_action_observation_id: str
    grant_id: UUID
    lease_id: UUID
    copier_id: str
    action_plan_digest: str
    desired_topology_digest: str
    exclusion_attestation_digest: str

    def __post_init__(self):
        if any(type(getattr(self, name)) is not UUID for name in _UUID_FIELDS):
            raise ValueError("native capture durable UUID context is invalid")
        if (type(self.pre_action_observation_id) is not str
                or not _OBSERVATION_ID.fullmatch(self.pre_action_observation_id)
                or self.copier_id != COPIER_ID):
            raise ValueError("native capture scope is invalid")
        if any(type(getattr(self, name)) is not str
               or not re.fullmatch(r"[0-9a-f]{64}", getattr(self, name))
               for name in _DIGEST_FIELDS):
            raise ValueError("native capture digest context is invalid")


class NativeCaptureCollectionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _canonical_request(identity, context: NativeCaptureContext, generation: int, nonce: str) -> dict:
    if (type(context) is not NativeCaptureContext or type(generation) is not int or generation < 1
            or type(nonce) is not str or not _NONCE.fullmatch(nonce)):
        raise NativeCaptureCollectionError("request_context")
    pid, session_id, start_ticks, hwnd = identity
    if type(pid) is not int or type(session_id) is not int or type(start_ticks) is not str or type(hwnd) is not int:
        raise NativeCaptureCollectionError("request_identity")
    request = {
        "version": 1, "nonce": nonce, "process_id": pid, "session_id": session_id,
        "start_ticks": start_ticks, "window_handle": str(hwnd & 0xFFFFFFFF), "owner": OWNER,
        "lease_generation": generation, "phase": "pre_action", "copier_id": context.copier_id,
        "durable_intent_id": str(context.durable_intent_id),
        "execution_claim_id": str(context.execution_claim_id),
        "pre_action_observation_id": context.pre_action_observation_id,
        "grant_id": str(context.grant_id), "lease_id": str(context.lease_id),
        "action_plan_digest": context.action_plan_digest,
        "desired_topology_digest": context.desired_topology_digest,
        "exclusion_attestation_digest": context.exclusion_attestation_digest,
    }
    return request


def _safe_path(path: Path, *, must_exist: bool) -> bool:
    try:
        if path.is_symlink() or _windows_reparse_point(path):
            return False
        if must_exist:
            return path.is_file() and path.stat().st_size <= MAX_RESPONSE
        return not path.exists()
    except OSError:
        return False


def _publish_request(request: dict) -> bytes:
    if (_windows_reparse_point(REQUEST_DIR) or REQUEST_DIR.is_symlink() or not REQUEST_DIR.is_dir()
            or not _safe_path(REQUEST, must_exist=False) or not _safe_path(RESPONSE, must_exist=False)):
        raise NativeCaptureCollectionError("request_path")
    raw = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(raw) > 2048:
        raise NativeCaptureCollectionError("request_bound")
    try:
        fd = os.open(REQUEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        raise NativeCaptureCollectionError("request_publish") from None
    return raw


def _remove_exact_request(expected: bytes) -> None:
    if not REQUEST.exists():
        return
    if not _safe_path(REQUEST, must_exist=True):
        raise NativeCaptureCollectionError("request_cleanup_path")
    try:
        if REQUEST.read_bytes() == expected:
            REQUEST.unlink()
    except OSError:
        raise NativeCaptureCollectionError("request_cleanup") from None


def _invoke_and_read(identity, request: dict) -> dict:
    pid, session_id, start_ticks, hwnd = identity
    argv = [inspector.POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(INVOKER),
            "-ExpectedProcessId", str(pid), "-ExpectedSessionId", str(session_id),
            "-ExpectedStartTicks", start_ticks, "-WindowHandle", str(hwnd & 0xFFFFFFFF)]
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=5, check=False, shell=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise NativeCaptureCollectionError("invoke_failed") from None
    if result.returncode != 0 or result.stdout != b'{"invoked":true}' or result.stderr:
        raise NativeCaptureCollectionError("invoke_refused")
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if RESPONSE.exists():
            if not _safe_path(RESPONSE, must_exist=True):
                raise NativeCaptureCollectionError("response_path")
            try:
                raw = RESPONSE.read_bytes()
                sanitized = _parse_response(raw, request, identity)
            except NativeCaptureCollectionError as exc:
                if exc.code in ("capture_not_ready", "signer_unavailable"):
                    try:
                        RESPONSE.unlink()
                    except OSError:
                        raise NativeCaptureCollectionError("response_consume") from None
                raise
            except OSError:
                raise NativeCaptureCollectionError("response_schema") from None
            try:
                RESPONSE.unlink()
            except OSError:
                raise NativeCaptureCollectionError("response_consume") from None
            return sanitized
        time.sleep(0.025)
    raise NativeCaptureCollectionError("response_timeout")


def _parse_response(raw: bytes, request: dict, identity) -> dict:
    if type(raw) is not bytes or len(raw) > MAX_RESPONSE:
        raise NativeCaptureCollectionError("response_bound")
    try:
        value = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise NativeCaptureCollectionError("response_schema") from None
    if (type(value) is dict and set(value) == {
            "protocol", "phase", "nonce", "failure_code", "authoritative_topology"}):
        if (value["protocol"] == "ralph-copier-native-capture-v1"
                and value["phase"] == "pre_action" and value["nonce"] == request["nonce"]
                and value["authoritative_topology"] is False
                and value["failure_code"] in ("capture_not_ready", "signer_unavailable")):
            raise NativeCaptureCollectionError(value["failure_code"])
        raise NativeCaptureCollectionError("response_refusal_schema")
    try:
        sanitized = sanitize_native_capture_for_database(value)
    except NativeCaptureError:
        raise NativeCaptureCollectionError("response_schema") from None
    _bind_to_request(sanitized, request, identity)
    return sanitized


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _bind_to_request(capture: dict, request: dict, identity) -> None:
    expected = {
        "nonce": request["nonce"], "copier_id": request["copier_id"],
        "durable_intent_id": request["durable_intent_id"],
        "execution_claim_id": request["execution_claim_id"],
        "pre_action_observation_id": request["pre_action_observation_id"],
        "grant_id": request["grant_id"], "lease_id": request["lease_id"],
        "lease_generation": request["lease_generation"],
        "action_plan_digest": request["action_plan_digest"],
        "desired_topology_digest": request["desired_topology_digest"],
        "exclusion_attestation_digest": request["exclusion_attestation_digest"],
        "native_pid": identity[0], "native_session_id": identity[1],
        "native_process_start_ticks": int(identity[2]),
        "native_root_hwnd": identity[3] & 0xFFFFFFFF,
        "apex_assembly_sha256": APEX_ASSEMBLY_SHA256,
    }
    if any(type(capture.get(field)) is not type(value) or capture.get(field) != value
           for field, value in expected.items()):
        raise NativeCaptureCollectionError("response_context")
    try:
        observed = datetime.fromisoformat(capture["captured_at"])
    except (TypeError, ValueError):
        raise NativeCaptureCollectionError("response_time") from None
    age = (datetime.now(timezone.utc) - observed).total_seconds()
    if observed.tzinfo is None or not 0 <= age <= 5:
        raise NativeCaptureCollectionError("response_stale")


def _save_capture(path: Path, capture: dict) -> str:
    raw = json.dumps(capture, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if (len(raw) > MAX_RESPONSE or path.exists() or path.is_symlink()
            or _windows_reparse_point(path.parent)):
        raise RecordingError("native capture artifact refused")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(raw).hexdigest()


def collect(identity, context: NativeCaptureContext, store: DurableCopierObservationStore):
    """Run one recorder-bounded native pre-action capture and DB submission."""
    if type(store) is not DurableCopierObservationStore:
        raise RecordingError("durable native capture store is required")
    if type(context) is not NativeCaptureContext:
        raise RecordingError("typed durable capture context is required")
    recorder.native_preflight(identity, native_capture=True)
    provenance = recorder.source_digests(recorder.NATIVE_CAPTURE_SOURCE_FILES)
    lease = LeaseStore(ROOT)
    recorder.assert_console_ready(lease)
    state = lease.status()
    if state.get("state") != "FREE" or state.get("rdp_latched") is not False:
        raise RecordingError("shared console lease is unavailable")

    run_id = "native-copier-capture-" + str(secrets.token_hex(16))
    backend = recorder.ScreenshotCapture(interval=0.5, stimulus="rustdesk", startup_timeout=5)
    broker = ComputerUseRecorder(ROOT, lease, backend, secret_patterns=[recorder.SENSITIVE.pattern])
    handle = []
    artifact = []
    session = None

    def artifacts():
        if not handle:
            raise RecordingError("capture artifacts are unavailable")
        values = session.action(recorder._artifacts, ROOT, handle[0], run_id)
        if artifact:
            values["metadata"].append(artifact[0])
        return values

    session = broker.session("issue-1617", run_id, artifacts, True, owner=OWNER, heartbeat_interval=0.25)
    digest = None
    try:
        with session:
            handle.append(session._session["handle"])
            session._session["passive_target"] = {
                "process_id": identity[0], "session_id": identity[1],
                "start_ticks": identity[2], "window_handle": identity[3] & 0xFFFFFFFF,
            }
            session._session["passive_source_sha256"] = provenance
            session._session["passive_authoritative_topology"] = False
            session._session["passive_result"] = "failed"
            nonce = secrets.token_hex(16)
            request = _canonical_request(identity, context, session._session["lease_generation"], nonce)
            request_bytes = None
            try:
                request_bytes = session.action(_publish_request, request)
                capture = session.action(_invoke_and_read, identity, request)
                session.action(store.record_native_capture, capture)
                path = handle[0].metadata_path.with_name("native-copier-preaction-capture.json")
                digest = session.action(_save_capture, path, capture)
                artifact.append(path)
                session._session["passive_structure_sha256"] = digest
                session._session["passive_result"] = "native_preaction_capture_recorded"
                session._session["passive_coverage"] = "signed_full_sdk_row_bijection_candidate"
            except NativeCaptureCollectionError as exc:
                session._session["passive_failure_code"] = exc.code
                raise RecordingError("native pre-action capture failed") from None
            except RecordingError:
                session._session["passive_failure_code"] = "recording_safety"
                raise
            except (NativeCaptureError, OSError, RuntimeError, ValueError):
                session._session["passive_failure_code"] = "native_capture_or_recording_failed"
                raise RecordingError("native pre-action capture failed") from None
            except Exception:
                session._session["passive_failure_code"] = "native_capture_or_recording_failed"
                raise RecordingError("native pre-action capture failed") from None
            finally:
                if request_bytes is not None and REQUEST.exists():
                    try:
                        session.action(_remove_exact_request, request_bytes)
                    except Exception:
                        session._session["passive_failure_code"] = "request_cleanup_failed"
                        raise RecordingError("native pre-action request cleanup failed") from None
    except RecordingError:
        raise
    evidence = session.evidence
    if (not evidence or evidence.get("scrub_verdict") != "clean"
            or evidence.get("capture_stopped") is not True
            or evidence.get("artifacts_verified") is not True
            or evidence.get("passive_structure_sha256") != digest):
        raise RecordingError("recorded native capture did not finalize cleanly")
    return {
        "verdict": "recorded_native_preaction_capture",
        "session_id": run_id,
        "capture_sha256": digest,
        "evidence_hmac_sha256": evidence["evidence_hmac_sha256"],
        "authoritative_topology": False,
        "complete": False,
    }
