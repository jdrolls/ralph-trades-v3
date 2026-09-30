#!/usr/bin/env python3
"""Fail-closed, owner-issued maintenance seam for the NT heartbeat AddOn.

This module intentionally contains no Windows, SSH, shell, database, or UI
adapter.  Those are injected as small typed seams by a separately reviewed
attended agent.  A request is a signed *single* fixed operation and a durable
claim is written before the first mutation.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import math
import uuid
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

OPERATION = "heartbeat_addon_deploy"
HOST = "nt-windows"
MAX_WINDOW_SECONDS = 900
EXPECTED_VERSION = "v2026.09.30"
STAGED_SOURCE = r"C:\ralph-deploy\RalphTickHeartbeatExporter.cs"
NATIVE_SOURCE = r"%USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphTickHeartbeatExporter.cs"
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
    if vals["machine_hostname"] != HOST or vals["version"] != EXPECTED_VERSION or not re.fullmatch(r"[0-9a-f]{40}", vals["ref"]):
        raise PolicyError("machine, version, or ref is not permitted")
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
    vals["staged_source_path"] = _strict_string(raw["staged_source_path"], "staged_source_path")
    vals["source_path"] = _strict_string(raw["source_path"], "source_path")
    if vals["staged_source_path"] != STAGED_SOURCE or vals["source_path"] != NATIVE_SOURCE:
        raise PolicyError("source path is not permitted")
    accounts = raw["native_accounts"]
    if type(accounts) is not list or not accounts or len(set(accounts)) != len(accounts):
        raise PolicyError("native_accounts must be a nonempty list")
    if any(type(x) is not str or not _ACCOUNT.fullmatch(x) or "*" in x or "?" in x for x in accounts):
        raise PolicyError("invalid native account")
    issued, expires = _timestamp(raw["issued_at"], "issued_at"), _timestamp(raw["expires_at"], "expires_at")
    if issued > now + 1e-6 or expires <= now or expires <= issued or expires - issued > MAX_WINDOW_SECONDS:
        raise PolicyError("invalid or expired window")
    if any(not vals[n] for n in ("firm_approval", "copier_approval", "slippage_approval", "market_closed_approval")):
        raise PolicyError("all owner approvals are required")
    return MaintenanceGrant(**vals, **ints, user_sid=sid, native_accounts=tuple(accounts), issued_at=issued, expires_at=expires)


def validate_grant(raw: Mapping[str, Any] | MaintenanceGrant, *, secret: bytes, now: float | None = None) -> MaintenanceGrant:
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise PolicyError("trusted secret injection is required")
    now = time.time() if now is None else now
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
            safe = {k: receipt[k] for k in ("result", "source_sha", "version", "nt_pid", "session_id", "process_start_ticks") if k in receipt}
            out["receipt"] = safe
        return out

    def append(self, event: Mapping[str, Any]) -> None:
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
        with self.path.open("ab") as handle:
            handle.write(line.encode())
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def claim(self, grant: MaintenanceGrant) -> None:
        self._check_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._check_path()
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
        try:
            self.append({"event": "claim", "request_id": grant.request_id, "operation": OPERATION, "claim_id": claim_id, "canonical_request_hash": request_hash})
        except Exception:
            # The exclusive claim remains durable. It must never be retried.
            raise


class Session(Protocol):
    def action(self, name: str, callback: Callable[[], Any]) -> Any: ...


class Backend(Protocol):
    def preflight(self, scope: MaintenanceGrant) -> None: ...
    def backup(self, scope: MaintenanceGrant) -> None: ...
    def migrate_auth(self, scope: MaintenanceGrant) -> None: ...
    def replace_source(self, scope: MaintenanceGrant) -> None: ...
    def compile(self, scope: MaintenanceGrant) -> bool: ...
    def close(self, scope: MaintenanceGrant) -> None: ...
    def launch(self, scope: MaintenanceGrant) -> None: ...
    def verify(self, scope: MaintenanceGrant) -> Mapping[str, Any]: ...
    def restore_old_source(self, scope: MaintenanceGrant) -> None: ...


class RiskReader(Protocol):
    def read(self, scope: MaintenanceGrant, *, raise_on_degraded: bool = True) -> Mapping[str, Any]: ...


class NativeRiskReader:
    """Strict authenticated read adapter for the Windows/native account API.

    ``client`` is intentionally injected.  Its methods must return already
    authenticated native responses; this adapter never turns an error or
    unknown value into a clear result.
    """
    def __init__(self, client: Any, *, clock: Callable[[], float] = time.time, max_seconds: float = 30.0):
        self.client, self.clock, self.max_seconds = client, clock, max_seconds

    @staticmethod
    def _accounts(raw: Any) -> list[dict[str, Any]]:
        if type(raw) is not dict or set(raw) != {"success", "accounts"} or raw["success"] is not True or type(raw["accounts"]) is not list or not raw["accounts"]:
            raise PolicyError("native account inventory unavailable")
        out = []
        for row in raw["accounts"]:
            if type(row) is not dict or set(row) != {"id", "name", "status"}:
                raise PolicyError("malformed native account row")
            if type(row["id"]) is not int or type(row["name"]) is not str or type(row["status"]) is not str or not row["name"]:
                raise PolicyError("malformed native account identity")
            out.append(dict(row))
        if len({(r["id"], r["name"]) for r in out}) != len(out):
            raise PolicyError("duplicate native account identity")
        return out

    def read(self, scope: MaintenanceGrant, *, raise_on_degraded: bool = True) -> Mapping[str, Any]:
        if raise_on_degraded is not True:
            raise PolicyError("degraded reads are forbidden")
        started = self.clock()
        before = self._accounts(self.client.get_accounts(raise_on_degraded=True))
        expected = set(scope.native_accounts)
        if {r["name"] for r in before} != expected or any(r["status"] != "Enabled" for r in before):
            raise PolicyError("native account inventory mismatch or disabled")
        rows = []
        for account in before:
            detail = self.client.get_account_detail(account["name"], raise_on_degraded=True)
            if type(detail) is not dict or detail.get("connectionStatus") != "Connected":
                raise PolicyError("account is not connected")
            positions = self.client.get_positions(account["name"], raise_on_degraded=True)
            orders = self.client.get_orders(account["name"], raise_on_degraded=True)
            # Native position objects are deliberately opaque: only an exact
            # empty list proves flatness. Any row, malformed or otherwise, is
            # unsafe to interpret.
            if type(positions) is not list or positions:
                raise PolicyError("positions are not provably empty")
            if type(orders) is not list or orders:
                raise PolicyError("working orders are not provably empty")
            rows.append({"name": account["name"], "positions": [], "orders": []})
        after = self._accounts(self.client.get_accounts(raise_on_degraded=True))
        if self.clock() - started > self.max_seconds or [(r["id"], r["name"], r["status"]) for r in after] != [(r["id"], r["name"], r["status"]) for r in before]:
            raise PolicyError("native account snapshot was not stable and fresh")
        return {"accounts": rows}


def _risk_clear(scope: MaintenanceGrant, inventory: Mapping[str, Any]) -> None:
    if type(inventory) is not dict or set(inventory) != {"accounts"} or type(inventory["accounts"]) is not list:
        raise PolicyError("malformed risk inventory")
    rows = inventory["accounts"]
    names = [r.get("name") if type(r) is dict else None for r in rows]
    if set(names) != set(scope.native_accounts) or len(names) != len(scope.native_accounts):
        raise PolicyError("account inventory scope mismatch")
    for row in rows:
        if type(row) is not dict or set(row) != {"name", "positions", "orders"} or type(row["positions"]) is not list or type(row["orders"]) is not list:
            raise PolicyError("malformed account risk row")
        if row["positions"] or any(type(order) is not dict or order.get("terminal") is not True for order in row["orders"]):
            raise PolicyError("positions or nonterminal orders present")


def execute_maintenance(grant: Mapping[str, Any] | MaintenanceGrant, *, secret: bytes, journal: AppendOnlyJournal, backend: Backend, risk_gate: RiskReader, recorded_session_factory: Callable[[MaintenanceGrant], Session], clock: Callable[[], float] = time.time, kill_switch: Callable[[], bool] = lambda: True) -> Mapping[str, Any]:
    scope = validate_grant(grant, secret=secret, now=clock())
    # A journal implementation must reject a second claim; this default one does
    # so by inspecting prior records, while still appending before mutation.
    if isinstance(journal, AppendOnlyJournal) and journal.path.exists():
        if any(json.loads(line).get("request_id") == scope.request_id for line in journal.path.read_text().splitlines() if line.strip()):
            raise PolicyError("request already claimed")
    journal.claim(scope)
    session = recorded_session_factory(scope)
    def check() -> None:
        if kill_switch():
            raise PolicyError("maintenance kill switch active")
        validate_grant(scope, secret=secret, now=clock())
        inventory = risk_gate.read(scope, raise_on_degraded=True)
        _risk_clear(scope, inventory)
    try:
        session.action("preflight", lambda: (check(), backend.preflight(scope)))
        for stage in ("backup", "migrate_auth", "replace_source"):
            session.action(stage, lambda stage=stage: (check(), getattr(backend, stage)(scope)))
        try:
            compiled = session.action("compile", lambda: (check(), backend.compile(scope)))[1]
        except Exception:
            compiled = False
        if not compiled:
            # Restore/recompile only under a currently valid lease. Never launch.
            session.action("restore_old_source", lambda: (check(), backend.restore_old_source(scope)))
            session.action("recompile_rollback", lambda: (check(), backend.compile(scope)))
            journal.append({"event": "unknown", "request_id": scope.request_id, "reason": "compile_failed"})
            raise MaintenanceUnknown("compile failed; restored old source")
        for stage in ("close", "launch", "verify"):
            result = session.action(stage, lambda stage=stage: (check(), getattr(backend, stage)(scope)))
        journal.append({"event": "success", "request_id": scope.request_id, "receipt": result[1] if isinstance(result, tuple) else result})
        return result[1] if isinstance(result, tuple) else result
    except MaintenanceUnknown:
        raise
    except Exception as exc:
        try:
            journal.append({"event": "unknown", "request_id": scope.request_id, "reason": type(exc).__name__})
        except Exception:
            pass
        raise MaintenanceUnknown("maintenance outcome is unknown") from exc
