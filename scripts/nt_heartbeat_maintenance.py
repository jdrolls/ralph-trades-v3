#!/usr/bin/env python3
"""Fail-closed, owner-issued maintenance seam for the NT heartbeat AddOn.

This module intentionally contains no Windows, SSH, shell, database, or UI
adapter.  Those are injected as small typed seams by a separately reviewed
attended agent.  A request is a signed *single* fixed operation and a durable
claim is written before the first mutation.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import math
import uuid
import contextlib
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

OPERATION = "heartbeat_addon_deploy"
HOST = "nt-windows"
MAX_WINDOW_SECONDS = 900
EXPECTED_VERSION = "v2026-10-08-issue2115-feed-self-heal-r6"
EXPECTED_ARTIFACT_SHA = "217a08dd7e339338da86122f02b30f4ffd3e210539a8b05fc2836b3f79668acc"
STAGED_SOURCE = r"C:\ralph-deploy\RalphTickHeartbeatExporter.cs"
NATIVE_SOURCE = r"C:\Users\Administrator\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphTickHeartbeatExporter.cs"
_SHA = re.compile(r"^[0-9a-f]{64}$")
_SID = re.compile(r"^S-\d-\d+(?:-\d+)+$")
_ACCOUNT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PATH = re.compile(r"^[A-Za-z]:\\[^\x00\r\n]+$")
_EXTRA = object()


class PolicyError(ValueError):
    pass


class MaintenanceUnknown(RuntimeError):
    pass


def _strict_string(value: Any, name: str) -> str:
    if type(value) is not str or not value or "\x00" in value:
        raise PolicyError(f"invalid {name}")
    return value


def _sha(value: Any, name: str) -> str:
    value = _strict_string(value, name)
    if not _SHA.fullmatch(value):
        raise PolicyError(f"invalid {name}")
    return value


def _timestamp(value: Any, name: str) -> float:
    if type(value) not in (int, float) or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(f"invalid {name}")
    value = float(value)
    if not math.isfinite(value):
        raise PolicyError(f"invalid {name}")
    return value


@dataclass(frozen=True)
class MaintenanceGrant:
    request_id: str
    operation: str
    host: str
    machine_hostname: str
    user_sid: str
    nt_pid: int
    session_id: int
    process_start_ticks: int
    ref: str
    artifact_sha: str
    version: str
    staged_source_path: str
    source_path: str
    old_source_sha: str
    fills_sha: str
    compile_input_digest: str
    native_accounts: tuple[str, ...]
    issued_at: float
    expires_at: float
    firm_approval: str
    copier_approval: str
    slippage_approval: str
    market_closed_approval: str
    signature: str

    def unsigned(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("signature")
        value["native_accounts"] = list(self.native_accounts)
        return value


def canonical_request(value: Mapping[str, Any] | MaintenanceGrant) -> bytes:
    """Canonical bytes signed by the owner; field order and types are fixed."""
    if isinstance(value, MaintenanceGrant):
        value = value.unsigned()
    if type(value) is not dict:
        raise PolicyError("request must be an object")
    # Signature is an envelope field and is never part of the signed payload.
    value = dict(value)
    value.pop("signature", None)
    if "native_accounts" in value and type(value["native_accounts"]) is tuple:
        value["native_accounts"] = list(value["native_accounts"])
    # Dataclass validation stores lease times as floats; canonical JSON keeps
    # integral timestamps identical to the signed integer request form.
    for field in ("issued_at", "expires_at"):
        if field in value and type(value[field]) is float and value[field].is_integer():
            value[field] = int(value[field])
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sign_request(request: Mapping[str, Any], secret: bytes) -> str:
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise PolicyError("secret is required")
    return hmac.new(secret, canonical_request(request), hashlib.sha256).hexdigest()


def _parse(raw: Mapping[str, Any], now: float) -> MaintenanceGrant:
    if type(raw) is not dict:
        raise PolicyError("request must be an object")
    expected = {f.name for f in MaintenanceGrant.__dataclass_fields__.values()}
    if set(raw) != expected:
        raise PolicyError("extra or missing request fields")
    string_fields = ("request_id", "operation", "host", "machine_hostname", "ref", "version", "firm_approval", "copier_approval", "slippage_approval", "market_closed_approval", "signature")
    vals = {n: _strict_string(raw[n], n) for n in string_fields}
    if vals["operation"] != OPERATION or vals["host"] != HOST:
        raise PolicyError("operation or host is not permitted")
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", vals["request_id"]):
        raise PolicyError("invalid request_id")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", vals["machine_hostname"]) or vals["version"] != EXPECTED_VERSION or not re.fullmatch(r"[0-9a-f]{40}", vals["ref"]):
        raise PolicyError("machine, version, or ref is not permitted")
    if not _SHA.fullmatch(vals["signature"]):
        raise PolicyError("invalid signature format")
    sid = _strict_string(raw["user_sid"], "user_sid")
    if not _SID.fullmatch(sid):
        raise PolicyError("invalid user_sid")
    ints: dict[str, int] = {}
    for n in ("nt_pid", "session_id", "process_start_ticks"):
        if type(raw[n]) is not int or raw[n] <= 0:
            raise PolicyError(f"invalid {n}")
        ints[n] = raw[n]
    for n in ("artifact_sha", "old_source_sha", "fills_sha", "compile_input_digest"):
        vals[n] = _sha(raw[n], n)
    if vals["artifact_sha"] != EXPECTED_ARTIFACT_SHA:
        raise PolicyError("only the reviewed #1977 artifact is permitted")
    vals["staged_source_path"] = _strict_string(raw["staged_source_path"], "staged_source_path")
    vals["source_path"] = _strict_string(raw["source_path"], "source_path")
    if vals["staged_source_path"] != STAGED_SOURCE or vals["source_path"] != NATIVE_SOURCE:
        raise PolicyError("source path is not permitted")
    accounts = raw["native_accounts"]
    if type(accounts) is not list or not 1 <= len(accounts) <= 256 or any(type(x) is not str for x in accounts) or len(set(accounts)) != len(accounts):
        raise PolicyError("native_accounts must be a nonempty list")
    if any(type(x) is not str or not _ACCOUNT.fullmatch(x) or "*" in x or "?" in x for x in accounts):
        raise PolicyError("invalid native account")
    issued, expires = _timestamp(raw["issued_at"], "issued_at"), _timestamp(raw["expires_at"], "expires_at")
    if issued > now + 1e-6 or expires <= now or expires <= issued or expires - issued > MAX_WINDOW_SECONDS:
        raise PolicyError("invalid or expired window")
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}", vals[n]) for n in ("firm_approval", "copier_approval", "slippage_approval", "market_closed_approval")):
        raise PolicyError("all owner approvals are required")
    return MaintenanceGrant(**vals, **ints, user_sid=sid, native_accounts=tuple(accounts), issued_at=issued, expires_at=expires)


def validate_grant(raw: Mapping[str, Any] | MaintenanceGrant, *, secret: bytes, now: float | None = None) -> MaintenanceGrant:
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise PolicyError("trusted secret injection is required")
    now = _timestamp(time.time() if now is None else now, "clock")
    signed_payload = raw.unsigned() if isinstance(raw, MaintenanceGrant) else raw
    grant = raw if isinstance(raw, MaintenanceGrant) else _parse(raw, now)
    if isinstance(raw, MaintenanceGrant):
        # Re-run all shape/range checks and reject an object that was manually forged.
        grant = _parse(grant.unsigned() | {"signature": grant.signature}, now)
    expected = hmac.new(secret, canonical_request(signed_payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, grant.signature):
        raise PolicyError("invalid signature")
    return grant


class AppendOnlyJournal:
    _EVENTS = {"claim", "unknown", "success"}

    def __init__(self, path: str | os.PathLike[str], *, protected_root: str | os.PathLike[str] | None = None):
        self.path = Path(path)
        self.protected_root = Path(protected_root) if protected_root is not None else None

    @staticmethod
    def _reparse(path: Path) -> bool:
        try:
            attrs = getattr(os.stat(path, follow_symlinks=False), "st_file_attributes", 0)
            return bool(attrs & getattr(__import__("stat"), "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        except OSError:
            return False

    def _check_path(self) -> None:
        if self.protected_root is not None:
            try:
                self.path.resolve().relative_to(self.protected_root.resolve())
            except ValueError as exc:
                raise PolicyError("journal escapes protected root") from exc
        # Check every existing ancestor. This is also the Windows reparse-point
        # seam; the host adapter supplies the ACL/protected-root policy.
        chain = list(self.path.parents) + [self.path]
        for item in chain:
            try:
                if item.is_symlink() or self._reparse(item):
                    raise PolicyError("unsafe journal symlink or reparse ancestor")
            except OSError as exc:
                raise PolicyError("journal path inspection failed") from exc

    def _validate_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        if type(event) is not dict or event.get("event") not in self._EVENTS:
            raise PolicyError("invalid journal event")
        allowed = {"event", "request_id", "operation", "result", "reason", "source_sha", "version", "nt_pid", "session_id", "process_start_ticks", "claim_id", "canonical_request_hash", "receipt"}
        if set(event) - allowed:
            raise PolicyError("unapproved journal metadata")
        out = {k: event[k] for k in event if k != "receipt"}
        if "receipt" in event:
            receipt = event["receipt"]
            if type(receipt) is not dict:
                raise PolicyError("receipt must be structured metadata")
            safe = {k: receipt[k] for k in ("result", "source_sha", "version", "nt_pid", "session_id", "process_start_ticks", "recording_sha256", "evidence_hmac_sha256") if k in receipt}
            out["receipt"] = safe
        return out

    @contextlib.contextmanager
    def _lock(self):
        self._check_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._check_path()
        lock = self.path.with_name(self.path.name + ".lock")
        if lock.is_symlink() or self._reparse(lock): raise PolicyError("unsafe journal lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "r+b") as handle:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0"); handle.flush(); os.fsync(handle.fileno())
                handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try: yield
                finally:
                    handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try: yield
                finally: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _append_unlocked(self, event: Mapping[str, Any]) -> None:
        self._append_locked(event)

    def _append_locked(self, event: Mapping[str, Any]) -> None:
        self._check_path()
        if self.path.exists() and self.path.stat().st_size:
            try:
                for line in self.path.read_text(encoding="utf-8").splitlines():
                    parsed = json.loads(line)
                    self._validate_event(parsed)
            except (OSError, UnicodeError, json.JSONDecodeError, PolicyError) as exc:
                raise PolicyError("malformed or unsafe existing journal") from exc
        line = json.dumps(self._validate_event(event), sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not __import__("stat").S_ISREG(os.fstat(fd).st_mode):
            os.close(fd); raise PolicyError("journal is not a regular file")
        with os.fdopen(fd, "ab") as handle:
            handle.write(line.encode())
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def append(self, event: Mapping[str, Any]) -> None:
        with self._lock():
            self._append_unlocked(event)

    def claim(self, grant: MaintenanceGrant) -> None:
        with self._lock():
            self._check_path()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._check_path()
            # Sidecar and journal are two durable witnesses. Either one is
            # sufficient to consume a request; deleting one cannot replay it.
            if self.path.exists() and self.path.stat().st_size:
                try:
                    for line in self.path.read_text(encoding="utf-8").splitlines():
                        event = self._validate_event(json.loads(line))
                        if event.get("request_id") == grant.request_id:
                            raise PolicyError("request already claimed")
                except (OSError, UnicodeError, json.JSONDecodeError, PolicyError) as exc:
                    if isinstance(exc, PolicyError) and str(exc) == "request already claimed": raise
                    raise PolicyError("malformed or unsafe existing journal") from exc
            claim = self.path.with_name(self.path.name + "." + grant.request_id + ".claim")
            claim_id = str(uuid.uuid4())
            request_hash = hashlib.sha256(canonical_request(grant)).hexdigest()
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(claim, flags | nofollow, 0o600)
            except FileExistsError as exc:
                raise PolicyError("request already claimed") from exc
            with os.fdopen(fd, "w") as handle:
                json.dump({"event": "claim", "request_id": grant.request_id, "operation": OPERATION, "claim_id": claim_id, "canonical_request_hash": request_hash}, handle, separators=(",", ":"))
                handle.flush(); os.fsync(handle.fileno())
            # Lock is held: avoid nested append locking and leave the sidecar
            # behind if the journal write fails, making the request one-shot.
            self._append_unlocked({"event": "claim", "request_id": grant.request_id, "operation": OPERATION, "claim_id": claim_id, "canonical_request_hash": request_hash})


class Session(Protocol):
    def action(self, callback: Callable[[], Any]) -> Any: ...


def backend_scope(grant: MaintenanceGrant) -> dict[str, Any]:
    return {"host": grant.host, "machine_hostname": grant.machine_hostname,
            "user_sid": grant.user_sid, "pid": grant.nt_pid,
            "session": str(grant.session_id), "start_ticks": grant.process_start_ticks,
            "merged_ref": grant.ref, "artifact_sha": grant.artifact_sha,
            "version": grant.version, "old_source_sha": grant.old_source_sha,
            "fills_sha": grant.fills_sha, "all_custom_sha": grant.compile_input_digest,
            "request_uuid": grant.request_id}


class RiskReader(Protocol):
    def read(self, scope: MaintenanceGrant, *, raise_on_degraded: bool = True) -> Mapping[str, Any]: ...


class NativeRiskReader:
    """Strict authenticated read adapter for the Windows/native account API.

    ``client`` is intentionally injected.  Its methods must return already
    authenticated native responses; this adapter never turns an error or
    unknown value into a clear result.
    """
    def __init__(self, client: Any, *, clock: Callable[[], float] = time.time, max_seconds: float = 60.0):
        if type(max_seconds) not in (int, float) or not 0 < max_seconds <= 60:
            raise PolicyError("invalid native observation budget")
        self.client, self.clock, self.max_seconds = client, clock, max_seconds

    @staticmethod
    def _accounts(raw: Any) -> list[dict[str, Any]]:
        if type(raw) is not dict or not {"success", "accounts"}.issubset(raw) or set(raw) - {"success", "accounts", "count"} or raw["success"] is not True or type(raw["accounts"]) is not list or not raw["accounts"]:
            raise PolicyError("native account inventory unavailable")
        if "count" in raw and (type(raw["count"]) is not int or raw["count"] != len(raw["accounts"])):
            raise PolicyError("incomplete native inventory")
        out = []
        for row in raw["accounts"]:
            # CrossTrade may add documented account metadata; identity and
            # enabled state remain mandatory while harmless extra fields are
            # ignored by this gate.
            if type(row) is not dict or not {"id", "name", "status"}.issubset(row):
                raise PolicyError("malformed native account row")
            if type(row["id"]) is not int or type(row["name"]) is not str or type(row["status"]) is not str or not row["name"]:
                raise PolicyError("malformed native account identity")
            out.append(dict(row))
        if len({r["id"] for r in out}) != len(out) or len({r["name"] for r in out}) != len(out):
            raise PolicyError("duplicate native account identity")
        return out

    def read(self, scope: MaintenanceGrant, *, raise_on_degraded: bool = True) -> Mapping[str, Any]:
        if raise_on_degraded is not True: raise PolicyError("degraded reads are forbidden")
        started = self.clock()
        before = self._accounts(self.client.get_accounts(raise_on_degraded=True))
        expected = {(r["id"], r["name"]) for r in before}
        if {r["name"] for r in before} != set(scope.native_accounts) or any(r["status"] != "Enabled" for r in before):
            raise PolicyError("native inventory does not cover approved accounts")
        for _ in range(2):
            # Complete account cards prove explicit coverage even when every
            # positions list is empty. This is never a filtered global snapshot.
            snapshot = self.client.read_full_snapshot(raise_on_degraded=True)
            if (type(snapshot) is not dict or snapshot.get("success") is not True or
                    snapshot.get("type") != "snapshot" or type(snapshot.get("epoch")) is not int or
                    not 0 <= self.clock() - snapshot["epoch"] / 1000 <= 5 or
                    type(snapshot.get("accounts")) is not list):
                raise PolicyError("native snapshot unavailable or stale")
            snapshot_observed = self.clock()
            seen = set()
            for card in snapshot["accounts"]:
                if type(card) is not dict or not {"account", "positions"}.issubset(card):
                    raise PolicyError("incomplete native account card")
                account = card["account"]
                if (type(account) is not dict or type(account.get("id")) is not int or
                        type(account.get("name")) is not str or account.get("type") != "NinjaTrader.Cbi.Account" or
                        account.get("status") != "Enabled" or account.get("connectionStatus") != "Connected" or
                        account.get("isAccountFlat") is not True or
                        type(card["positions"]) is not list or card["positions"]):
                    raise PolicyError("account is not provably connected and flat")
                identity = (account["id"], account["name"])
                if identity in seen: raise PolicyError("duplicate account card")
                seen.add(identity)
            if seen != expected: raise PolicyError("native snapshot coverage mismatch")
            orders = self.client.get_all_orders(raise_on_degraded=True)
            if (type(orders) is not dict or orders.get("success") is not True or
                    type(orders.get("count")) is not int or orders["count"] != 0 or
                    type(orders.get("orders")) is not list or orders["orders"]):
                raise PolicyError("native active orders are not provably clear")
        after = self._accounts(self.client.get_accounts(raise_on_degraded=True))
        completed = self.clock()
        if (not 0 <= completed - snapshot_observed <= 5 or
                not 0 <= completed - snapshot["epoch"] / 1000 <= 5 or
                not 0 <= completed - started <= self.max_seconds or
                sorted((r["id"], r["name"], r["status"]) for r in before) !=
                sorted((r["id"], r["name"], r["status"]) for r in after)):
            raise PolicyError("native inventory changed or read deadline exceeded")
        return {"accounts": [{"name": n, "positions": [], "orders": []} for n in scope.native_accounts],
                "read_started": started, "observed_at": snapshot_observed}


def _risk_clear(scope: MaintenanceGrant, inventory: Mapping[str, Any], now: float) -> None:
    if type(inventory) is not dict or set(inventory) != {"accounts", "read_started", "observed_at"} or type(inventory["accounts"]) is not list:
        raise PolicyError("malformed risk inventory")
    start = _timestamp(inventory["read_started"], "read_started")
    observed = _timestamp(inventory["observed_at"], "observed_at")
    if not 0 <= observed - start <= 60 or not 0 <= now - observed <= 5:
        raise PolicyError("native evidence is stale")
    rows = inventory["accounts"]
    if any(type(r) is not dict or set(r) != {"name", "positions", "orders"} or type(r["name"]) is not str for r in rows):
        raise PolicyError("malformed account risk row")
    names = [r["name"] for r in rows]
    if set(names) != set(scope.native_accounts) or len(names) != len(scope.native_accounts):
        raise PolicyError("account inventory scope mismatch")
    if any(type(r["positions"]) is not list or r["positions"] or type(r["orders"]) is not list or r["orders"] for r in rows):
        raise PolicyError("native account state is not clear")


class GuardedSession:
    """Every individual Windows effect enters the real recording broker."""
    def __init__(self, session, authorize, backend, target):
        self.session, self.authorize, self.backend, self.target = session, authorize, backend, target

    def action(self, callback):
        # Run authorization/risk reads first, then re-enter the recorder so a
        # takeover during those reads is caught immediately before the effect.
        self.authorize()
        return self.session.action(callback)

    def final_authorize(self):
        """Fence a backend's last native effect after expensive preparation."""
        self.authorize()
        self.session.action(lambda: None)

    def ui_action(self, name):
        self.backend.assert_identity(self.target)
        return self.backend.ui.ui_action(name)

    def ui_close_owned_window(self):
        self.backend.assert_identity(self.target)
        return self.backend.ui.ui_close_owned_window()


def execute_maintenance(grant, *, secret: bytes, journal: AppendOnlyJournal,
                        backend, risk_gate: RiskReader, recorded_session_factory,
                        clock=time.time, kill_switch=lambda: True) -> Mapping[str, Any]:
    scope = validate_grant(grant, secret=secret, now=clock())
    def authority():
        if kill_switch() is not False:
            raise PolicyError("maintenance kill switch active or unavailable")
        validate_grant(scope, secret=secret, now=clock())
    authority()
    target = backend_scope(scope)
    # Claim persistence is unconditional and exclusive, including interrupted
    # attempts. A fresh grant is required for any reconciliation operation.
    journal.claim(scope)
    last_risk = None
    closed = False
    result = None
    recorder = recorded_session_factory(scope)
    def authorize_effect():
        nonlocal last_risk
        authority()
        if closed:
            # NT cannot service REST reads after closing. The ONLY allowed next
            # effect is the same request's normal launch, fenced by proof of zero
            # NT processes and a bounded pre-close observation in the owner's
            # explicitly approved closed-market window.
            if last_risk is None or not 0 <= clock() - last_risk["observed_at"] <= 35:
                raise PolicyError("pre-close native evidence expired")
            backend.assert_closed(target)
        else:
            if last_risk is None or not 0 <= clock() - last_risk["observed_at"] <= 5:
                last_risk = risk_gate.read(scope, raise_on_degraded=True)
            _risk_clear(scope, last_risk, clock())
        # Risk reads can take time: recheck expiry/kill state at the effect fence.
        authority()
    try:
        with recorder as recorded:
            guarded = GuardedSession(recorded, authorize_effect, backend, target)
            binder = getattr(backend, "bind_effect_fence", None)
            if not callable(binder):
                raise PolicyError("backend effect fence unavailable")
            binder(guarded.final_authorize)
            guarded.action(lambda: backend.preflight(target))
            for stage in ("backup", "migrate_auth", "replace_source"):
                guarded.action(lambda stage=stage: getattr(backend, stage)(target))
            try:
                backend.compile(target, guarded)
            except Exception:
                # No close/launch follows an unverified compile. Restoration
                # only changes the exact backed-up heartbeat source; automatic
                # recompile is deliberately excluded from an unknown outcome.
                guarded.action(lambda: backend.restore_old_source(target))
                raise MaintenanceUnknown("compile unverified; source restored, reconciliation required") from None
            # Take a fresh all-account observation immediately before closing.
            last_risk = None
            backend.close(target, guarded)
            closed = True
            def final_launch_authorize():
                # Backend launch may spend time hashing/preparing before its
                # final process creation. Finish all expensive checks first,
                # then perform only cheap timestamp/signature validation.
                authority()
                backend.assert_closed(target)
                def final_cheap_check():
                    now = clock()
                    validate_grant(scope, secret=secret, now=now)
                    if last_risk is None or not 0 <= now - last_risk["observed_at"] <= 35:
                        raise PolicyError("pre-close native evidence expired before launch")
                # The real backend invokes this callback immediately before
                # Popen; route the last check through the recorder as well so
                # lease/capture takeover is fenced at that exact boundary.
                recorded.action(final_cheap_check)
            guarded.action(lambda: backend.launch(target, final_authorize=final_launch_authorize))
            # Launch has completed; verification is read-only and can wait for
            # the new AddOn's startup receipt within the original signed lease.
            authority()
            result = dict(backend.verify(target))
            if result.get("verified") is not True:
                raise MaintenanceUnknown("postconditions not verified")
        # __exit__ must finalize recording/scrub and release the lease FIRST.
        if type(recorder.evidence) is not dict or recorder.evidence.get("scrub_verdict") != "clean":
            raise MaintenanceUnknown("recording finalization not clean")
        authority()
        public = {"result": "loaded", "source_sha": scope.artifact_sha,
                  "version": scope.version, "nt_pid": result["pid"],
                  "session_id": scope.session_id,
                  "recording_sha256": recorder.evidence.get("recording_sha256"),
                  "evidence_hmac_sha256": recorder.evidence.get("evidence_hmac_sha256")}
        journal.append({"event": "success", "request_id": scope.request_id,
                        "operation": OPERATION, "receipt": public})
        return public
    except Exception:
        try:
            journal.append({"event": "unknown", "request_id": scope.request_id,
                            "operation": OPERATION, "reason": "reconciliation_required"})
        except Exception:
            pass
        raise MaintenanceUnknown("maintenance outcome unknown; request remains consumed") from None
