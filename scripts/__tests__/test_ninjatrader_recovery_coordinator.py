"""Close coordinator tests; no physical hosts or trading actions."""
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ninjatrader_recovery_coordinator as coordinator
from ninjatrader_recovery_transport import TransportError

NOW = datetime.now(timezone.utc)


def test_fixed_relay_rejects_arbitrary_hosts_paths_and_shell_scopes():
    relay = coordinator.FixedRelay()
    for host, mode, name in (("other", "read", "challenge"), ("windows", "read", "transport.key"), ("windows", "write", "../permit"), ("mac", "write", "permit")):
        with pytest.raises(coordinator.NotReady): relay._packet_command(host, mode, name)
    with pytest.raises((ValueError, coordinator.NotReady)):
        relay._packet_command("mac", "read", "manifest", "$(arbitrary)")


def test_missing_hold_is_not_ready_before_broker_evidence():
    calls = []
    class Registry:
        def hold(self, _): raise coordinator.NotReady("trusted_maintenance_hold_unavailable")
    class Broker:
        def read(self): calls.append("broker")
    gate = coordinator.LiveCloseGate(Registry(), Broker(), None, str(uuid.uuid4()))
    with pytest.raises(coordinator.NotReady): gate.observe()
    assert calls == []


def test_global_pending_order_cannot_mint_risk_attestation():
    class Registry:
        def hold(self, _): return {"hold_id": "hold1", "generation": 1, "entry_state": "blocked", "release_policy": "reconcile_only"}
    class Broker:
        def read(self): return SimpleNamespace(observed_at=datetime.now(timezone.utc), all_accounts_flat=True, working_orders_clear=False)
    gate = coordinator.LiveCloseGate(Registry(), Broker(), None, str(uuid.uuid4()))
    with pytest.raises(coordinator.NotReady, match="orders_remain"): gate.observe()


def test_maintenance_generation_change_is_latched_by_gate():
    class Registry:
        generation = 1
        def hold(self, _): return {"hold_id": "hold1", "generation": self.generation, "entry_state": "blocked", "release_policy": "reconcile_only"}
    class Broker:
        def read(self): return SimpleNamespace(observed_at=datetime.now(timezone.utc), all_accounts_flat=True, working_orders_clear=True, working_orders=())
    registry = Registry()
    gate = coordinator.LiveCloseGate(registry, Broker(), None, str(uuid.uuid4()))
    assert gate.observe().flatness_confirmed
    registry.generation = 2
    with pytest.raises(coordinator.NotReady, match="generation_changed"): gate.observe()


def test_no_worker_packet_can_be_sent_without_durable_claim():
    class Registry:
        def claim_current(self, *_): raise coordinator.NotReady("durable_dispatch_claim_mismatch")
    class Relay:
        def packet(self, *_): pytest.fail("must not relay any packet")
    request = SimpleNamespace(durable_intent=SimpleNamespace(replay_key="replay"))
    executor = coordinator.AttendedCloseExecutor(Registry(), None, Relay(), {}, request)
    result = executor.execute(coordinator.OPERATION, coordinator.SCOPE, "replay", uuid.uuid4())
    assert result.result is coordinator.CapabilityResult.UNKNOWN
    assert executor.reconciliation["hold_release"] == "not_permitted"


def test_packet_endpoint_rejects_key_read_or_operational_dispatch(monkeypatch, tmp_path):
    import ninjatrader_recovery_packet_io as io
    monkeypatch.setattr(io, "root", lambda: tmp_path)
    with pytest.raises(TransportError): io.endpoint("read", "transport.key")
    with pytest.raises(TransportError): io.endpoint("execute", "ninjatrader_close")


def test_real_registry_issues_hmac_grant_risk_and_unknown_receipt(pg_runtime):
    import psycopg2
    from incident_remediation import dispatch_remediation, RemediationRequest
    def connect(user, password):
        return psycopg2.connect(host="127.0.0.1", port=pg_runtime, dbname="ralph", user=user, password=password)
    owner, cap, executor, observer = (connect("postgres", "postgres"), connect("ralph_production_capability", "cap"),
                                    connect("ralph_production_executor", "exec"), connect("ralph_production_observer", "observer"))
    config = {"owner_id": "coordinator-test", "issuer_id": "issuer1", "observer_id": "observer1", "issuer_db_role": "postgres",
              "capability_db_role": "ralph_production_capability", "executor_db_role": "ralph_production_executor", "observer_db_role": "ralph_production_observer"}
    registry = coordinator.Registry(owner, cap, executor, observer, config, {"issuer": b"x"*32, "sql-observer": b"x"*32})
    try:
        registry.validate_roles()
        incident = str(uuid.uuid4())
        proposal = dispatch_remediation(RemediationRequest(incident, "ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-windows"})).proposal
        risk = coordinator.RiskAttestation(True, True, True, True, True, True, coordinator.scope_digest(coordinator.SCOPE),
                                          "coordinator-risk:"+str(uuid.uuid4()), datetime.now(timezone.utc), None, None, 0, None)
        class FreshRisk:
            def observe(self):
                from dataclasses import replace
                return replace(risk, observed_at=datetime.now(timezone.utc))
        request = registry.issue(proposal, FreshRisk(), incident)
        class Gate:
            def verify(self, request): return request.risk
        class NoPhysicalAction:
            def execute(self, operation, scope, replay, claim):
                registry.claim_current(request, claim)
                return coordinator.OperationalOutcome(coordinator.CapabilityResult.UNKNOWN, operation, coordinator.scope_digest(scope))
        receipt = coordinator.execute_typed_capability(request, issuer_secret=b"x"*32, kill_switch_active=False,
                                                       intent_store=registry.store, risk_gate=Gate(), executor=NoPhysicalAction())
        assert receipt.result is coordinator.CapabilityResult.UNKNOWN
        assert coordinator.db_one(owner, "SELECT result FROM production_capability_receipts WHERE intent_id=%s", (str(request.durable_intent.intent_id),))[0] == "unknown"
        assert coordinator.db_one(owner, "SELECT execution_state FROM production_capability_intents WHERE intent_id=%s", (str(request.durable_intent.intent_id),))[0] == "completed"
    finally:
        for connection in (owner, cap, executor, observer): connection.close()


# Reuse the actual disposable PostgreSQL fixture, including both migrations.
from test_postgres_runtime_binding import pg_runtime  # noqa: E402,F401


def test_close_composition_publishes_identity_before_permit_and_retains_unknown(monkeypatch):
    from dataclasses import replace
    from datetime import timedelta
    from ninjatrader_recovery_transport import canonical, seal, open_packet
    class Clock:
        value = datetime.now(timezone.utc).timestamp()
        def time(self): return self.value
        def sleep(self, value): self.value += value
    clock = Clock()
    monkeypatch.setattr(coordinator.time, "time", clock.time)
    monkeypatch.setattr(coordinator.time, "monotonic", clock.time)
    monkeypatch.setattr(coordinator.time, "sleep", clock.sleep)
    monkeypatch.setattr(coordinator, "utcnow", lambda: datetime.fromtimestamp(clock.value, timezone.utc))
    claim, run = str(uuid.uuid4()), str(uuid.uuid4())
    keys = {"challenge": b"c"*32, "transport": b"t"*32, "observer": b"o"*32}
    events = []
    import ninjatrader_launch_outage
    monkeypatch.setattr(ninjatrader_launch_outage, "publish_context", lambda *args: events.append("persist_containment"))
    challenge = {"nonce": "1"*32, "session_id": 3, "worker_pid": 900, "issued_at": clock.value-1, "expires_at": clock.value+100, "host": "nt-windows", "mode": "attended_console"}
    request = SimpleNamespace(durable_intent=SimpleNamespace(replay_key="replay", intent_id=uuid.uuid4()),
                              grant=SimpleNamespace(grant_id=uuid.uuid4(), expires_at=coordinator.utcnow()+timedelta(seconds=60)),
                              lease=SimpleNamespace(lease_id=uuid.uuid4(), expires_at=coordinator.utcnow()+timedelta(seconds=60)),
                              owner_id="coordinator", incident_id=str(uuid.uuid4()), risk=SimpleNamespace(evidence_id="risk-1"))
    class Publisher:
        def publish_close_attempt(self, **kwargs): events.append("persist_identity"); return True
    class Registry:
        publisher = Publisher()
        def claim_current(self, *_): events.append("verify_claim"); return coordinator.utcnow()
        def hold(self, *_): return {"hold_id": "h", "generation": 1}
    registry = Registry(); registry.keys = keys
    class Observer:
        stopped = False
        def poll(self): return 0 if self.stopped else None
    observer = Observer()
    class Relay:
        def start_observer(self, _): return observer
        def packet(self, host, action, name, data=None, run_id=None):
            if action == "write":
                if name == "permit":
                    events.append("permit")
                    packet = open_packet(data, keys["transport"], purpose="dispatch")
                    self.permit = packet
                    assert packet["claim_id"] == claim
                if name == "observer-stop": observer.stopped = True
                return b'{"stored":true}'
            if name == "attendance":
                payload = {"nonce": challenge["nonce"], "session_id": 3, "worker_pid": 900, "claim_id": claim,
                           "issued_at": clock.value, "expires_at": clock.value+2, "capture_sha256": "a"*64,
                           "observer_run_id": run, "foreground_pid": 5, "foreground_window_id": 6,
                           "window_title_sha256": "b"*64, "mode": "attended_console"}
                return canonical(seal(payload, keys["observer"], purpose="attendance"))
            if name == "dispatch-report":
                return canonical(seal({"claim_id": claim, "dispatch_state": "requested", "recording_session_id":"nt-recovery-"+"a"*32,"console_lease_generation":12,"recording_phase":"dispatch_closed","reported_at":clock.value,
                    "recording_finish_deadline":self.permit['expires_at']+45}, keys["transport"], purpose="dispatch_report"))
            if name == "recording-report":
                from test_ninjatrader_console_recording import recording_evidence
                return canonical(seal(recording_evidence(claim,challenge['nonce'],str(request.durable_intent.intent_id),'ninjatrader_close'),keys['transport'],purpose='console_recording'))
            if name == "manifest":
                return canonical(seal({"claim_id": claim, "observer_run_id": run, "scrub_verdict": "clean", "frame_count": 1, "frames_sha256": "d"*64}, keys["observer"], purpose="capture_manifest"))
            pytest.fail("unexpected route")
        def process_snapshot(self): return {"processes": [], "observed_at": coordinator.utcnow().isoformat()}
    class Gate:
        hold_identity = ("h", 1)
        def observe(self): events.append("global_broker_read")
        def target(self, _):
            target = {"pid": 700, "session_id": 3, "started_at": (coordinator.utcnow()-timedelta(seconds=30)).isoformat()}
            return {"observed_at": coordinator.utcnow().isoformat()}, target
    executor = coordinator.AttendedCloseExecutor(registry, Gate(), Relay(), challenge, request)
    result = executor.execute(coordinator.OPERATION, coordinator.SCOPE, "replay", uuid.UUID(claim))
    executor.finalize()
    assert events.index("persist_identity") < events.index("permit")
    assert result.result is coordinator.CapabilityResult.UNKNOWN
    assert executor.reconciliation["physical_close"] == "observed_absent"
    assert executor.reconciliation["hold_release"] == "not_permitted"
    assert observer.stopped
    assert executor.reconciliation["console_recording"]["payload"]["recovery_claim_id"]==claim
