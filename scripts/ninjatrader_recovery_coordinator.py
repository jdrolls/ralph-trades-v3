#!/usr/bin/env python3
"""Manual attended close/launch coordinator. Default mode is read-only preflight.

This process is not the monitoring responder and is never installed as a service.
It has no terminate, order, global cancel, or resumption command. A missing
trusted entry-hold acknowledgement is NOT_READY, including before any DB writes.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

# Keep the CLI and the launch module on one coordinator class identity.
if __name__ == "__main__":
    sys.modules["ninjatrader_recovery_coordinator"] = sys.modules[__name__]

from crosstrade_global_evidence import CrossTradeGlobalEvidenceReader
from incident_operational_capability import (
    CapabilityGrant, CapabilityLease, CapabilityOperation, CapabilityRequest,
    CapabilityResult, DurableOperationIntent, OperationScope, OperationalExecutorError,
    OperationalOutcome, PostgresDurableIntentStore, RiskAttestation,
    execute_typed_capability, scope_digest, sign_grant, _epoch_microseconds,
)
from incident_remediation import StepKind
from incident_responder_authority import AuthorityAction, ResponderActionRequest, evaluate_responder_authority
from incident_responder_service import Candidate, reconstruct_proposal
from lifecycle_observer_codec import LifecycleObserverPublisher
from ninjatrader_recovery_transport import (
    MAX_PACKET_BYTES, TransportError, canonical, open_packet, read_fixed, safe_root,
    seal, validate_attendance, validate_challenge, validate_permit, validate_recording_phase,
)

CONFIG_ROOT = Path("/etc/ralph/attended-recovery")
STATE_ROOT = Path("/var/lib/ralph/attended-recovery")
SCOPE = OperationScope(host="nt-windows")
OPERATION = CapabilityOperation.NINJATRADER_CLOSE
SSH_OPTIONS = ("-oBatchMode=yes", "-oConnectTimeout=3", "-oServerAliveInterval=2", "-oServerAliveCountMax=1", "-T")
MAC_BIN = '"$HOME/Library/Application Support/RalphAttendedRecovery/bin"'
MAC_IO = '/usr/bin/python3 ' + MAC_BIN + '/ninjatrader_recovery_packet_io.py'
MAC_OBSERVER = '/usr/bin/python3 ' + MAC_BIN + '/ninjatrader_recovery_observer.py'
WINDOWS_PYTHON = r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
WINDOWS_IO = r"C:\ProgramData\RalphAttendedRecovery\bin\ninjatrader_recovery_packet_io.py"


class NotReady(RuntimeError):
    """Sanitized closed-set reason, safe to report without underlying diagnostics."""


def utcnow(): return datetime.now(timezone.utc)


def exact_uuid(value):
    if type(value) is not str or str(uuid.UUID(value)) != value:
        raise NotReady("invalid_incident_identity")
    return value


def fresh(value, *, now=None, maximum=10):
    if type(value) is str:
        value = datetime.fromisoformat(value)
    if type(value) is not datetime or value.tzinfo is None:
        raise NotReady("invalid_evidence_timestamp")
    now = now or utcnow()
    if not 0 <= (now - value).total_seconds() <= maximum:
        raise NotReady("evidence_not_fresh")
    return value


def db_one(connection, sql, params=(), *, write=False):
    with connection.cursor() as cursor:
        try:
            cursor.execute(sql, params)
            row = cursor.fetchone()
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    if row is None:
        raise NotReady("database_evidence_missing")
    return row


def require_true(connection, sql, params):
    value = db_one(connection, sql, params, write=True)[0]
    if type(value) is not bool or value is not True:
        raise NotReady("guarded_registry_write_refused")


class FixedRelay:
    """Actual SSH transport to fixed data-only endpoints; no caller command/path."""
    @staticmethod
    def _windows(command):
        import base64
        encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
        remote = " ".join(shlex.quote(arg) for arg in ("ssh", *SSH_OPTIONS, "nt-windows", "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded))
        return ["ssh", *SSH_OPTIONS, "ralph-live", remote]

    def _packet_command(self, host, action, packet, run_id=None):
        allowed = {("windows", "read", "challenge"), ("windows", "read", "dispatch-report"), ("windows", "read", "startup-report"),
                   ("windows", "write", "permit"), ("windows", "write", "attendance"),
                   ("windows", "write", "recording-finish"), ("windows", "read", "recording-report"),
                   ("mac", "write", "challenge"), ("mac", "write", "observer-stop"),
                   ("mac", "read", "attendance"), ("mac", "read", "manifest")}
        if (host, action, packet) not in allowed:
            raise NotReady("relay_route_not_allowed")
        suffix = ""
        if packet == "manifest": suffix = " --run-id " + shlex.quote(exact_uuid(run_id))
        elif run_id is not None: raise NotReady("relay_scope_invalid")
        if host == "windows":
            return self._windows(f"& '{WINDOWS_PYTHON}' '{WINDOWS_IO}' {action} {packet}")
        return ["ssh", *SSH_OPTIONS, "mac", MAC_IO + f" {action} {packet}" + suffix]

    def packet(self, host, action, packet, data=None, run_id=None):
        if data is not None and (type(data) is not bytes or len(data) > MAX_PACKET_BYTES):
            raise NotReady("relay_packet_invalid")
        try:
            result = subprocess.run(self._packet_command(host, action, packet, run_id), input=data,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise NotReady("relay_unavailable_or_ambiguous") from exc
        if result.returncode != 0 or len(result.stdout) > MAX_PACKET_BYTES:
            raise NotReady("relay_unavailable_or_ambiguous")
        if action == "write" and result.stdout.strip() != b'{"stored":true}':
            raise NotReady("relay_write_unconfirmed")
        return result.stdout

    def process_snapshot(self):
        command = r'''$ErrorActionPreference='Stop'; $p=@(Get-CimInstance Win32_Process -Filter "Name='NinjaTrader.exe'" -ErrorAction Stop); $rows=@($p|ForEach-Object {@{pid=[int]$_.ProcessId; session_id=[int]$_.SessionId; started_at=$_.CreationDate.ToUniversalTime().ToString('o'); image=$_.ExecutablePath}}); @{observed_at=[DateTime]::UtcNow.ToString('o'); processes=$rows}|ConvertTo-Json -Compress -Depth 3'''
        try:
            result = subprocess.run(self._windows(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3, check=False)
            if result.returncode != 0 or len(result.stdout) > MAX_PACKET_BYTES:
                raise NotReady("windows_process_evidence_unavailable")
            payload = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NotReady("windows_process_evidence_unavailable") from exc
        if type(payload) is not dict or set(payload) != {"observed_at", "processes"} or type(payload["processes"]) is not list:
            raise NotReady("windows_process_evidence_invalid")
        fresh(payload["observed_at"])
        for process in payload["processes"]:
            if (type(process) is not dict or set(process) != {"pid", "session_id", "started_at", "image"}
                    or any(type(process[name]) is not int or process[name] <= 0 for name in ("pid", "session_id"))
                    or process["image"] != r"C:\Program Files\NinjaTrader 8\bin\NinjaTrader.exe"):
                raise NotReady("windows_process_evidence_invalid")
            started = datetime.fromisoformat(process["started_at"])
            if started.tzinfo is None or started > utcnow():
                raise NotReady("windows_process_identity_invalid")
        return payload

    def start_observer(self, claim_id):
        command = MAC_OBSERVER + " --claim-id " + shlex.quote(exact_uuid(claim_id))
        return subprocess.Popen(["ssh", *SSH_OPTIONS, "mac", command], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class Registry:
    def __init__(self, issuer, capability, executor, observer, config, keys):
        self.issuer, self.capability, self.executor, self.observer = issuer, capability, executor, observer
        self.config, self.keys = config, keys
        self.store = PostgresDurableIntentStore(capability, executor_connection=executor)
        self.publisher = LifecycleObserverPublisher(observer, config["observer_id"], keys["sql-observer"])

    def validate_roles(self):
        identity = None
        names = []
        for role, connection in (("issuer", self.issuer), ("capability", self.capability), ("executor", self.executor), ("observer", self.observer)):
            row = db_one(connection, "SELECT current_database(), inet_server_addr()::text, inet_server_port(), session_user, current_user")
            if row[0] != "ralph" or row[3] != self.config[role + "_db_role"] or row[4] != row[3]:
                raise NotReady("database_role_boundary_mismatch")
            if identity is not None and row[:3] != identity:
                raise NotReady("database_instances_do_not_match")
            identity = row[:3]
            names.append(row[3])
        if len(set(names)) != 4:
            raise NotReady("separate_database_roles_required")
        owner = db_one(self.issuer, "SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid='public.production_capability_register_authorization(text,uuid,text,text,text,text,text,text,jsonb)'::regprocedure")[0]
        if owner != self.config["issuer_db_role"]:
            raise NotReady("issuer_is_not_registry_owner")

    def kill_switch(self):
        value = db_one(self.issuer, "SELECT is_active FROM production_capability_kill_switch WHERE singleton=true")[0]
        if type(value) is not bool: raise NotReady("kill_switch_state_invalid")
        return value

    def proposal(self, incident_id):
        row = db_one(self.issuer, """
          SELECT i.incident_id, i.alert_type, latest.details
          FROM incidents i CROSS JOIN LATERAL (
            SELECT details, attempt_state FROM remediation_attempts
            WHERE incident_id=i.incident_id AND activation_mode='monitoring_only'
            ORDER BY proposed_at DESC, attempt_id DESC LIMIT 1
          ) latest WHERE i.incident_id=%s AND i.lifecycle_state='open'
            AND i.classification='actionable' AND i.activation_mode='monitoring_only'
            AND latest.attempt_state='proposed'
        """, (incident_id,))
        proposal = reconstruct_proposal(Candidate(str(row[0]), row[1], row[2]))
        if proposal.affected_scope.as_affected_scope() != {"kind": "ninjatrader", "host": "nt-windows"}:
            raise NotReady("incident_is_not_exact_nt_host")
        return proposal

    def hold(self, incident_id):
        # This routine is a real integration prerequisite, not an invented
        # read of canonical-feed maintenance_mode (which auto-rearms). Until
        # the reviewed final-entry hold/ack dependency is installed and populated,
        # its absence or NULL result is deterministically NOT_READY.
        try:
            value = db_one(self.issuer, "SELECT public.production_capability_verify_maintenance_hold(%s,%s)", (incident_id, self.config["owner_id"]))[0]
        except Exception as exc:
            raise NotReady("trusted_maintenance_hold_unavailable") from exc
        if (type(value) is not dict or value.get("host") != "nt-windows"
                or value.get("incident_id") != incident_id or value.get("owner_id") != self.config["owner_id"]
                or value.get("entry_state") != "blocked" or value.get("release_policy") != "reconcile_only"
                or type(value.get("generation")) is not int or value["generation"] <= 0
                or type(value.get("producer_count")) is not int or value["producer_count"] <= 0):
            raise NotReady("trusted_maintenance_hold_unacknowledged")
        exact_uuid(value.get("hold_id"))
        fresh(value.get("observed_at"), maximum=5)
        return value

    def issue(self, proposal, gate, incident_id, *, absence_proof_id=None):
        operation = OPERATION if absence_proof_id is None else CapabilityOperation.NINJATRADER_LAUNCH
        action = AuthorityAction.NINJATRADER_CLOSE if absence_proof_id is None else AuthorityAction.NINJATRADER_LAUNCH
        kind = StepKind.VISIBLE_CLOSE if absence_proof_id is None else StepKind.NORMAL_LAUNCH
        step = next(s for s in proposal.steps if s.kind is kind)
        authority = ResponderActionRequest(proposal, step, proposal.affected_scope.as_affected_scope(), proposal.idempotency_key, step.idempotency_key, action, lifecycle_absence_proof_id=absence_proof_id)
        decision = evaluate_responder_authority(authority)
        if not decision.would_authorize: raise NotReady("canonical_authority_refused")
        now = utcnow()
        exact_uuid(incident_id)
        unsigned = CapabilityGrant(uuid.uuid4(), incident_id, proposal.idempotency_key, step.idempotency_key,
                                   operation, scope_digest(SCOPE), self.config["owner_id"], now, now+timedelta(seconds=90),
                                   self.config["issuer_id"], b"", None, decision.decision_idempotency_key)
        grant = replace(unsigned, signature=sign_grant(unsigned, self.keys["issuer"]))
        lease = CapabilityLease(uuid.uuid4(), grant.grant_id, incident_id, grant.owner_id, now+timedelta(seconds=60), True)
        intent = DurableOperationIntent(uuid.uuid4(), grant.grant_id, lease.lease_id, incident_id,
                                       proposal.idempotency_key, step.idempotency_key, operation, scope_digest(SCOPE),
                                       f"attended-{operation.value}:{incident_id}:{uuid.uuid4()}", grant.owner_id)
        require_true(self.issuer, "SELECT production_capability_register_authorization(%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                     (decision.decision_idempotency_key, incident_id, proposal.idempotency_key, step.idempotency_key,
                      operation.value, scope_digest(SCOPE), grant.owner_id, None, json.dumps(asdict(SCOPE))))
        require_true(self.capability, "SELECT production_capability_issue_grant(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (str(grant.grant_id), incident_id, proposal.idempotency_key, step.idempotency_key, operation.value,
                      scope_digest(SCOPE), grant.owner_id, grant.issued_at, grant.expires_at, grant.issuer_id, grant.signature,
                      None, decision.decision_idempotency_key))
        require_true(self.capability, "SELECT production_capability_acquire_or_takeover_lease(%s,%s,%s,%s)",
                     (str(lease.lease_id), str(grant.grant_id), grant.owner_id, lease.expires_at))
        require_true(self.issuer, "SELECT production_capability_record_preconditions(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (proposal.idempotency_key, step.idempotency_key, grant.owner_id, [], ("attended-preconditions:"+str(intent.intent_id)) if absence_proof_id is None else "absence:"+absence_proof_id, now,
                      None, None, None, None, None, None))
        if absence_proof_id is not None:
            gate.bind_grant(grant, absence_proof_id)
        risk = gate.observe()  # Launch keeps original pre-stop time through guarded outage binding.
        request = CapabilityRequest(operation, action, decision, authority,
                                    incident_id, proposal.idempotency_key, step.idempotency_key, grant.owner_id,
                                    SCOPE, grant, lease, intent, risk, ())
        self.publish_risk(request)
        return request

    def publish_risk(self, request):
        risk, grant, lease = request.risk, request.grant, request.lease
        parts = (risk.evidence_id, request.incident_id, str(grant.grant_id), str(lease.lease_id), request.owner_id, risk.scope_digest, "",
                 *(str(getattr(risk, name)).lower() for name in ("market_window_open", "firm_risk_approved", "copier_coverage_confirmed", "slippage_within_limit", "flatness_confirmed", "working_orders_clear")),
                 "", "", "0", str(_epoch_microseconds(risk.observed_at)), grant.issuer_id)
        signature = hmac.new(self.keys["issuer"], "|".join(parts).encode(), hashlib.sha256).digest()
        require_true(self.issuer, "SELECT production_capability_register_risk_attestation("+",".join(["%s"]*19)+")",
                     (risk.evidence_id, request.incident_id, str(grant.grant_id), str(lease.lease_id), request.owner_id, risk.scope_digest, None,
                      risk.market_window_open, risk.firm_risk_approved, risk.copier_coverage_confirmed, risk.slippage_within_limit,
                      risk.flatness_confirmed, risk.working_orders_clear, None, None, 0, risk.observed_at, grant.issuer_id, signature))

    def claim_current(self, request, claim_id):
        row = db_one(self.issuer, """SELECT i.execution_state, i.execution_claim_id, i.execution_claimed_at, i.execution_claim_owner
          FROM production_capability_intents i
          JOIN production_capability_leases l ON l.lease_id=i.lease_id AND l.grant_id=i.grant_id
          JOIN production_capability_grants g ON g.grant_id=i.grant_id
          WHERE i.intent_id=%s AND i.grant_id=%s AND i.lease_id=%s
          AND i.operation=%s AND i.scope_digest=%s AND i.owner_id=%s
          AND l.lease_state='active' AND g.grant_state='active'
          AND l.expires_at>clock_timestamp() AND g.expires_at>clock_timestamp()""",
          (str(request.durable_intent.intent_id), str(request.grant.grant_id), str(request.lease.lease_id), request.operation.value, scope_digest(SCOPE), request.owner_id))
        if row[0] != "claimed" or str(row[1]) != str(claim_id) or row[3] != request.owner_id:
            raise NotReady("durable_dispatch_claim_mismatch")
        fresh(row[2], maximum=20)
        if self.kill_switch(): raise NotReady("kill_switch_active")
        return row[2]


class LiveCloseGate:
    """Fresh trusted reads; no command-line risk or custody booleans."""
    def __init__(self, registry, broker, relay, incident_id):
        self.registry, self.broker, self.relay, self.incident_id = registry, broker, relay, incident_id
        self.hold_identity = None

    def observe(self):
        hold = self.registry.hold(self.incident_id)
        identity = (hold["hold_id"], hold["generation"])
        if self.hold_identity is not None and identity != self.hold_identity:
            raise NotReady("maintenance_hold_generation_changed")
        self.hold_identity = identity
        broker = self.broker.read()
        fresh(broker.observed_at)
        if not broker.all_accounts_flat or not broker.working_orders_clear:
            raise NotReady("global_broker_positions_or_orders_remain")
        # The guard's operational window means a maintained, acknowledged
        # entry hold. It does NOT assert that every futures exchange is closed.
        # With no position/order and no admitted new entry, this close-only
        # operation has no copier quantity or slippage to approve.
        no_exposure = broker.all_accounts_flat and broker.working_orders_clear
        held = hold["entry_state"] == "blocked" and hold["release_policy"] == "reconcile_only"
        close_risk_approved = no_exposure and held
        return RiskAttestation(held, close_risk_approved, close_risk_approved, close_risk_approved, broker.all_accounts_flat, broker.working_orders_clear,
                               scope_digest(SCOPE), "attended-risk:"+str(uuid.uuid4()), broker.observed_at,
                               None, None, len(broker.working_orders), None)

    def verify(self, request):
        try:
            self.observe()
            fresh(request.risk.observed_at)
            if self.registry.kill_switch(): return None
            return request.risk  # Never rejuvenate the persisted risk timestamp.
        except Exception:
            return None

    def target(self, challenge):
        snapshot = self.relay.process_snapshot()
        if len(snapshot["processes"]) != 1:
            raise NotReady("exact_single_nt_process_required")
        process = snapshot["processes"][0]
        if process["session_id"] != challenge["session_id"]:
            raise NotReady("nt_process_not_in_attended_session")
        return snapshot, process


class AttendedCloseExecutor:
    """Concrete synchronous close dispatch and independent process reconciliation.

    It never reports capability SUCCESS: the existing receipt contract cannot
    honestly claim fresh post-close NT-backed broker truth during the outage.
    The durable unknown receipt and active maintenance hold retain that fact.
    """
    def __init__(self, registry, gate, relay, challenge, request):
        self.registry, self.gate, self.relay, self.challenge, self.request = registry, gate, relay, challenge, request
        self.operation = request.operation if hasattr(request, "operation") else OPERATION
        self.reconciliation = {"physical_close": "unverified"}

    def execute(self, operation, scope, replay_key, execution_claim_id):
        request = self.request
        if operation is not self.operation or scope != SCOPE or replay_key != request.durable_intent.replay_key or type(execution_claim_id) is not uuid.UUID:
            raise OperationalExecutorError("close-only executor binding mismatch")
        observer = None
        observer_run = None
        permit_expires = None
        custody_packet = None
        claim = str(execution_claim_id)
        try:
            claimed_at = self.registry.claim_current(request, execution_claim_id)
            self.effect_deadline = claimed_at.timestamp() + 16
            self.observation_deadline = claimed_at.timestamp() + 18
            validate_challenge(self.challenge, time.time())
            # This relay writes only a signed challenge data file on the Mac.
            self.relay.packet("mac", "write", "challenge", canonical(seal(self.challenge, self.registry.keys["challenge"], purpose="challenge")))
            observer = self.relay.start_observer(claim)
            ack_raw = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if observer.poll() is not None:
                    raise NotReady("mac_observer_stopped_before_dispatch")
                try:
                    candidate = self.relay.packet("mac", "read", "attendance")
                    ack = open_packet(candidate, self.registry.keys["observer"], purpose="attendance")
                    if ack.get("claim_id") == claim:
                        observer_run = exact_uuid(ack.get("observer_run_id"))
                        ack_raw = candidate
                        break
                except NotReady:
                    pass  # bounded startup read; no permit exists yet
                time.sleep(.1)
            if ack_raw is None:
                raise NotReady("fresh_mac_attendance_unavailable")
            # Source checks occur after observer startup, within the SQL claim's
            # bound; no old preflight timestamp is rewritten as a new read.
            self.gate.observe()
            snapshot, target = self.gate.target(self.challenge)
            self.registry.claim_current(request, execution_claim_id)
            ack_raw = self.relay.packet("mac", "read", "attendance")
            ack = open_packet(ack_raw, self.registry.keys["observer"], purpose="attendance")
            validate_attendance(ack, self.challenge,
                                {"claim_id": claim, "observer_run_id": observer_run}, time.time())
            custody_packet = json.loads(ack_raw)
            self.publish_before_dispatch(request, target, snapshot, ack, execution_claim_id)
            # Obtain a new frame after DB/probe work; a previous two-second
            # acknowledgement must not be extended to cover this dispatch.
            ack_raw = self.relay.packet("mac", "read", "attendance")
            ack = open_packet(ack_raw, self.registry.keys["observer"], purpose="attendance")
            now = time.time()
            permit_expires = min(now+8, request.lease.expires_at.timestamp(), request.grant.expires_at.timestamp(), self.effect_deadline)
            permit = {"claim_id": claim, "intent_id": str(request.durable_intent.intent_id),
                      "grant_id": str(request.grant.grant_id), "lease_id": str(request.lease.lease_id),
                      "operation": self.operation.value, "host": "nt-windows", "process_id": target["pid"],
                      "process_started_at": target["started_at"], "session_id": self.challenge["session_id"],
                      "nonce": self.challenge["nonce"], "gate_evidence_id": request.risk.evidence_id,
                      "observer_run_id": observer_run, "issued_at": now, "expires_at": permit_expires}
            validate_permit(permit, self.challenge, now)
            validate_attendance(ack, self.challenge, permit, now)
            # Verify continued containment and claim before the only permit
            # publication. The packet endpoint has no command execution route.
            self.gate.observe()
            self.registry.claim_current(request, execution_claim_id)
            self.relay.packet("windows", "write", "attendance", ack_raw)
            self.relay.packet("windows", "write", "permit", canonical(seal(permit, self.registry.keys["transport"], purpose="dispatch")))
            report = None
            end = time.monotonic() + max(0, min(10, self.observation_deadline-time.time()))
            while time.monotonic() < end:
                self.registry.hold(request.incident_id)
                if observer.poll() is not None:
                    raise NotReady("mac_observer_stopped_during_dispatch")
                try:
                    current = self.relay.packet("windows", "read", "dispatch-report")
                    decoded = open_packet(current, self.registry.keys["transport"], purpose="dispatch_report")
                    if decoded.get("claim_id") == claim:
                        report = decoded
                        break
                except NotReady:
                    pass
                # Keep custody fresh while the worker performs bounded read-only
                # UIA discovery. Every refresh retains the original frame time.
                current_ack = self.relay.packet("mac", "read", "attendance")
                parsed = open_packet(current_ack, self.registry.keys["observer"], purpose="attendance")
                validate_attendance(parsed, self.challenge, permit, time.time())
                self.relay.packet("windows", "write", "attendance", current_ack)
                time.sleep(.1)
            if report is None:
                raise NotReady("dispatch_outcome_unknown")
            if (type(report.get("recording_session_id")) is not str
                    or not re.fullmatch(r"nt-recovery-[0-9a-f]{32}", report["recording_session_id"])
                    or type(report.get("console_lease_generation")) is not int or report["console_lease_generation"]<=0):
                raise NotReady("mandatory_console_recording_unbound")
            self.recording_finish_deadline = validate_recording_phase(report, permit_expires, time.time())
            self.console_recording_binding = report
            # Read actual process state through SSH, not the worker's requested
            # acknowledgement. No CT flatness is inferred after NT is absent.
            after = self.after_dispatch()
            self.reconciliation = {"physical_close": "observed_absent" if after["processes"] == [] else "process_remains",
                                   "process_observed_at": after["observed_at"], "worker_dispatch_state": report.get("dispatch_state"),
                                   "host": "nt-windows", "claim_id": claim, "hold_release": "not_permitted"}
        except (Exception, KeyboardInterrupt):
            self.reconciliation = {"physical_close": "unverified", "claim_id": claim,
                                   "hold_release": "not_permitted", "reason": "reconciliation_required"}
        finally:
            # A packet write can be ambiguous after SSH timeout. Do not return
            # while a still-valid permit could arrive and cause a late effect.
            if permit_expires is not None:
                while time.time() <= permit_expires + 1.5:
                    time.sleep(.1)
            self.observer_cleanup = (observer, observer_run, custody_packet, claim)
        return OperationalOutcome(CapabilityResult.UNKNOWN, operation, scope_digest(scope))

    def finalize(self):
        """Collect read-only capture evidence after the durable UNKNOWN receipt.

        Permit expiry has already been awaited by execute. Slow observer shutdown
        cannot spend the execution claim's remaining receipt budget.
        """
        observer, observer_run, custody_packet, claim = getattr(self, "observer_cleanup", (None, None, None, None))
        if observer_run is not None:
            try:
                self.relay.packet("mac", "write", "observer-stop", canonical({"observer_run_id": observer_run}))
                stop_deadline = time.monotonic() + 1
                while observer is not None and observer.poll() is None and time.monotonic() < stop_deadline:
                    time.sleep(.1)
                manifest_raw = self.relay.packet("mac", "read", "manifest", run_id=observer_run)
                manifest = open_packet(manifest_raw, self.registry.keys["observer"], purpose="capture_manifest")
                if (manifest.get("claim_id") != claim or manifest.get("observer_run_id") != observer_run
                        or manifest.get("scrub_verdict") != "clean"
                        or type(manifest.get("frame_count")) is not int or manifest["frame_count"] <= 0
                        or type(manifest.get("frames_sha256")) is not str or not re.fullmatch(r"[0-9a-f]{64}", manifest["frames_sha256"])):
                    raise NotReady("capture_not_clean")
                self.reconciliation["capture_manifest"] = json.loads(manifest_raw)
            except Exception:
                self.reconciliation["capture_verdict"] = "not_clean_or_unavailable"
        binding = getattr(self, "console_recording_binding", None)
        if binding is not None:
            try:
                if time.time() >= self.recording_finish_deadline:
                    raise NotReady("recording_finish_phase_expired")
                finish = {"claim_id":claim,"nonce":self.challenge["nonce"],"recording_session_id":binding["recording_session_id"]}
                self.relay.packet("windows","write","recording-finish",canonical(seal(finish,self.registry.keys["transport"],purpose="recording_finish")))
                # This is after the durable receipt, outside the effect deadline.
                stop = time.monotonic()+5
                while True:
                    try:
                        raw = self.relay.packet("windows","read","recording-report")
                        recorded = open_packet(raw,self.registry.keys["transport"],purpose="console_recording")
                        if recorded.get("recovery_claim_id")==claim: break
                    except Exception:
                        pass
                    if time.monotonic()>=stop: raise NotReady("console_recording_unavailable")
                    time.sleep(.1)
                if (recorded.get("session_id")!=binding["recording_session_id"]
                        or recorded.get("lease_generation")!=binding["console_lease_generation"]
                        or recorded.get("recovery_challenge_nonce")!=self.challenge["nonce"]
                        or recorded.get("recovery_intent_id")!=str(self.request.durable_intent.intent_id)
                        or recorded.get("recovery_operation")!=self.operation.value
                        or recorded.get("recovery_mode")!="attended_console" or recorded.get("recovery_result")!="complete"
                        or recorded.get("recovery_recording_phase")!="dispatch_closed"
                        or recorded.get("scrub_verdict")!="clean" or recorded.get("capture_stopped") is not True
                        or recorded.get("capture_verified") is not True or recorded.get("artifacts_verified") is not True
                        or type(recorded.get("evidence_hmac_sha256")) is not str or not re.fullmatch(r"[0-9a-f]{64}",recorded["evidence_hmac_sha256"])
                        or type(recorded.get("recording_sha256")) is not str or not re.fullmatch(r"[0-9a-f]{64}",recorded["recording_sha256"])):
                    raise NotReady("console_recording_not_clean")
                self.reconciliation["console_recording"] = json.loads(raw)
            except Exception:
                self.reconciliation["console_recording_verdict"] = "not_clean_or_unavailable"
        else:
            self.reconciliation["console_recording_verdict"] = "not_clean_or_unavailable"
        if custody_packet is not None:
            self.reconciliation["preclose_custody"] = custody_packet
        if observer is not None and observer.poll() is None:
            # The remote observer is read-only and independently bounded to
            # 60 seconds. It can no longer authorize this expired permit.
            observer.terminate()
            try: observer.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                observer.kill(); observer.communicate()

    def publish_before_dispatch(self, request, target, snapshot, ack, execution_claim_id):
        if not self.registry.publisher.publish_close_attempt(
            close_intent_id=str(request.durable_intent.intent_id), incident_id=request.incident_id,
            owner_id=request.owner_id, host="nt-windows", process_id=target["pid"],
            process_started_at=datetime.fromisoformat(target["started_at"]),
            evidence_id="custody:"+ack["capture_sha256"], observed_at=fresh(snapshot["observed_at"]),
        ):
            raise NotReady("durable_preclose_identity_refused")

        from ninjatrader_launch_outage import publish_context
        publish_context(self.registry, request, execution_claim_id, target, self.gate.hold_identity)

    def after_dispatch(self):
        return self.relay.process_snapshot()


def load_configuration():
    root = safe_root(CONFIG_ROOT)
    if root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
        raise NotReady("private_coordinator_configuration_required")
    names = ("config.json", "issuer.key", "sql-observer.key", "transport.key", "observer.key", "challenge.key")
    raw = {}
    for name in names:
        data = read_fixed(root, name)
        path = root / name
        if path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
            raise NotReady("private_coordinator_configuration_required")
        raw[name] = data
    config = json.loads(raw["config.json"])
    expected = {"owner_id", "issuer_id", "observer_id", "issuer_db_role", "capability_db_role", "executor_db_role", "observer_db_role"}
    if type(config) is not dict or set(config) != expected or any(type(value) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) for value in config.values()):
        raise NotReady("coordinator_configuration_invalid")
    if config["capability_db_role"] != "ralph_production_capability" or config["executor_db_role"] != "ralph_production_executor" or config["observer_db_role"] != "ralph_production_observer":
        raise NotReady("coordinator_role_configuration_invalid")
    keys = {name.removesuffix(".key"): value for name, value in raw.items() if name.endswith(".key")}
    if any(len(key) != 32 for key in keys.values()) or len(set(keys.values())) != len(keys):
        raise NotReady("distinct_coordinator_keys_required")
    return config, keys


def connect_registry(config, keys):
    import psycopg2
    connections = []
    try:
        for name in ("issuer", "capability", "executor", "observer"):
            connections.append(psycopg2.connect(service="ralph_attended_"+name, connect_timeout=3,
                                                options="-c statement_timeout=3000 -c lock_timeout=1000"))
        registry = Registry(*connections, config, keys)
        registry.validate_roles()
        return registry, connections
    except Exception:
        for connection in connections: connection.close()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incident-id", required=True)
    parser.add_argument("--launch-after", help="exact reconciled close intent; launch remains UNKNOWN until full readiness")
    parser.add_argument("--execute", action="store_true", help="manually execute the selected attended lifecycle step after all gates pass")
    args = parser.parse_args()
    connections = []
    broker = None
    try:
        incident_id = exact_uuid(args.incident_id)
        config, keys = load_configuration()
        registry, connections = connect_registry(config, keys)
        if registry.kill_switch(): raise NotReady("kill_switch_active")
        proposal = registry.proposal(incident_id)
        # Check the trusted hold before broker setup, remote writes or grant
        # issuance. Missing installed containment is an explicit physical gate.
        registry.hold(incident_id)
        relay = FixedRelay()
        challenge = validate_challenge(open_packet(relay.packet("windows", "read", "challenge"), keys["challenge"], purpose="challenge"), time.time())
        if args.launch_after:
            from ninjatrader_launch_outage import LaunchGate, AttendedLaunchExecutor
            gate = LaunchGate(registry, relay, incident_id, exact_uuid(args.launch_after))
            executor_type = AttendedLaunchExecutor
            selected_operation = CapabilityOperation.NINJATRADER_LAUNCH
        else:
            engine_root = str(Path(__file__).resolve().parents[1] / "engine")
            if engine_root not in sys.path: sys.path.insert(0, engine_root)
            from src.crosstrade.auth import CrossTradeAuth
            from src.crosstrade.client import CrossTradeClient
            broker = CrossTradeGlobalEvidenceReader(CrossTradeClient(CrossTradeAuth()))
            gate = LiveCloseGate(registry, broker, relay, incident_id)
            executor_type = AttendedCloseExecutor
            selected_operation = OPERATION
        gate.observe()
        gate.target(challenge)
        if not args.execute:
            print(json.dumps({"mode": "preflight", "verdict": "ready_for_attended_dispatch", "incident_id": incident_id,
                              "operation": selected_operation.value, "host": "nt-windows", "would_execute": False}))
            return 0
        # Evidence root must exist before any authority mutation or physical
        # dispatch, ensuring a local reconciliation artifact can be retained.
        state = safe_root(STATE_ROOT)
        if state.stat().st_uid != os.geteuid() or state.stat().st_mode & 0o077:
            raise NotReady("private_reconciliation_root_required")
        request = registry.issue(proposal, gate, incident_id, absence_proof_id=str(uuid.uuid4()) if args.launch_after else None)
        executor = executor_type(registry, gate, relay, challenge, request)
        receipt = execute_typed_capability(request, issuer_secret=keys["issuer"],
                                           kill_switch_active=registry.kill_switch(), intent_store=registry.store,
                                           risk_gate=gate, executor=executor)
        executor.finalize()
        evidence = {"receipt": receipt.as_dict(), "reconciliation": executor.reconciliation,
                    "incident_id": incident_id, "intent_id": str(request.durable_intent.intent_id)}
        path = state / (str(request.durable_intent.intent_id)+".json")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(canonical(evidence)); output.flush(); os.fsync(output.fileno())
        print(json.dumps({"mode": "execute", "verdict": receipt.result.value, "incident_id": incident_id,
                          "intent_id": str(request.durable_intent.intent_id), "physical_state": executor.reconciliation.get("physical_launch", executor.reconciliation.get("physical_close")),
                          "hold_release": "not_permitted"}))
        return 1  # Process lifecycle evidence never releases the readiness hold.
    except NotReady as exc:
        print(json.dumps({"verdict": "NOT_READY", "reason": str(exc), "mode": "execute" if args.execute else "preflight"}))
        return 2
    except Exception:
        print('{"verdict":"NOT_READY","reason":"trusted_dependency_unavailable_or_reconciliation_required"}')
        return 2
    finally:
        if broker is not None: broker.close()
        for connection in connections: connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
