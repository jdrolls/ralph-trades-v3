"""Attended launch from signed process absence under unchanged containment."""
from dataclasses import replace
from datetime import datetime
import hashlib
import hmac
import json
import time
import uuid

from ninjatrader_recovery_coordinator import (
    AttendedCloseExecutor, CapabilityResult, NotReady, OPERATION, RiskAttestation,
    SCOPE, db_one, exact_uuid, fresh, require_true, scope_digest, utcnow,
)
from ninjatrader_recovery_transport import open_packet


def publish(registry, kind, payload):
    if kind not in {'close_containment', 'launch_absence'}:
        raise NotReady('outage_publisher_scope_invalid')
    if any(type(v) is not str or '|' in v for v in payload.values()):
        raise NotReady('outage_payload_invalid')
    prefix = {'close_containment': 'ralph:close-containment:v1', 'launch_absence': 'ralph:launch-absence:v1'}[kind]
    signature = hmac.new(registry.keys['sql-observer'],
                         (prefix+'|'+'|'.join(payload[k] for k in sorted(payload))).encode(), hashlib.sha256).digest()
    require_true(registry.observer, 'SELECT public.production_capability_publish_'+kind+'(%s::jsonb,%s,%s)',
                 (json.dumps(payload), registry.config['observer_id'], signature))


def publish_context(registry, request, claim, target, hold_identity):
    hold = registry.hold(request.incident_id)
    if (hold['hold_id'], hold['generation']) != hold_identity:
        raise NotReady('maintenance_hold_generation_changed')
    payload = dict(close_intent_id=str(request.durable_intent.intent_id), close_claim_id=str(claim),
                   incident_id=request.incident_id, owner_id=request.owner_id, host='nt-windows',
                   process_id=str(target['pid']), process_started_at=target['started_at'],
                   session_id=str(target['session_id']), hold_id=hold['hold_id'],
                   generation=str(hold['generation']), risk_id=request.risk.evidence_id)
    publish(registry, 'close_containment', payload)


class LaunchGate:
    """No broker reads during outage and no refreshed broker timestamps."""
    def __init__(self, registry, relay, incident_id, close_intent_id):
        self.registry, self.relay, self.incident_id = registry, relay, incident_id
        self.context = db_one(registry.issuer, '''SELECT c.payload FROM production_capability_close_containment c
          JOIN production_capability_intents i ON i.intent_id=c.close_intent_id
          WHERE c.close_intent_id=%s AND i.incident_id=%s AND i.owner_id=%s AND i.execution_state='completed'
          AND EXISTS(SELECT 1 FROM production_capability_receipts r WHERE r.intent_id=i.intent_id AND r.result='unknown')''',
          (exact_uuid(close_intent_id), incident_id, registry.config['owner_id']))[0]
        row = db_one(registry.issuer, '''SELECT market_window_open,firm_risk_approved,copier_coverage_confirmed,
          slippage_within_limit,flatness_confirmed,working_orders_clear,scope_digest,risk_attestation_id,observed_at,
          position_quantity,position_side,working_order_count,source_intent_id
          FROM production_capability_risk_attestations WHERE risk_attestation_id=%s''', (self.context['risk_id'],))
        self.risk = replace(RiskAttestation(*row), evidence_id='outage-risk:'+str(uuid.uuid4()))
        self.grant = None
        self.last_absence = None

    def observe(self):
        fresh(self.risk.observed_at, maximum=60)
        if self.registry.kill_switch(): raise NotReady('kill_switch_active')
        hold = self.registry.hold(self.incident_id)
        if (hold['hold_id'], str(hold['generation'])) != (self.context['hold_id'], self.context['generation']):
            raise NotReady('maintenance_hold_generation_changed')
        snapshot = self.relay.process_snapshot()
        fresh(snapshot['observed_at'], maximum=5)
        if snapshot['processes'] != []: raise NotReady('ninjatrader_absence_required')
        self.last_absence = snapshot
        return self.risk

    def bind_grant(self, grant, proof_id):
        self.grant = grant
        self.publish_absence(proof_id)

    def publish_absence(self, proof_id=None):
        self.observe()
        payload = dict(self.context, proof_id=proof_id or str(uuid.uuid4()), grant_id=str(self.grant.grant_id),
                       observed_at=self.last_absence['observed_at'], absence='no_ninjatrader_processes')
        publish(self.registry, 'launch_absence', payload)

    def verify(self, request):
        try:
            self.publish_absence()
            return self.risk
        except Exception:
            return None

    def target(self, challenge):
        self.observe()
        if challenge['session_id'] != int(self.context['session_id']):
            raise NotReady('outage_session_changed')
        return self.last_absence, {'pid': None, 'started_at': None, 'session_id': challenge['session_id']}


class AttendedLaunchExecutor(AttendedCloseExecutor):
    def publish_before_dispatch(self, request, target, snapshot, ack, execution_claim_id):
        self.gate.publish_absence()

    def after_dispatch(self):
        # This is independent of the launch acknowledgement: SSH re-reads process
        # identity, and a separate UIA probe in the interactive worker observes
        # the new Control Center. Neither source asserts trading readiness.
        deadline = time.monotonic()+max(0, min(25, self.observation_deadline-time.time()))
        while time.monotonic() < deadline:
            self.registry.hold(self.request.incident_id)
            snapshot = self.relay.process_snapshot()
            if len(snapshot['processes']) > 1: raise NotReady('ambiguous_post_start_processes')
            if len(snapshot['processes']) == 1:
                process = snapshot['processes'][0]
                started = datetime.fromisoformat(process['started_at'])
                if (process['session_id'] != self.challenge['session_id'] or started < self.request.grant.issued_at
                        or (str(process['pid']), process['started_at']) == (self.gate.context['process_id'], self.gate.context['process_started_at'])):
                    raise NotReady('post_start_process_identity_mismatch')
                try:
                    report = open_packet(self.relay.packet('windows','read','startup-report'), self.registry.keys['transport'], purpose='startup_report')
                    fresh(datetime.fromtimestamp(report['observed_at'], utcnow().tzinfo), maximum=5)
                    if (report['claim_id'] == self.active_claim and report['pid'] == process['pid']
                            and report['session_id'] == process['session_id']
                            and datetime.fromisoformat(report['started_at']) == started
                            and report['window_state'] == 'visible_responsive' and type(report['hwnd']) is int and report['hwnd'] > 0):
                        self.startup_evidence = {'process': snapshot, 'window': report}
                        return snapshot
                except (NotReady, KeyError, ValueError):
                    pass
            time.sleep(.2)
        raise NotReady('post_start_window_not_verified')

    def execute(self, operation, scope, replay_key, execution_claim_id):
        self.active_claim = str(execution_claim_id)
        self.startup_evidence = None
        outcome = super().execute(operation, scope, replay_key, execution_claim_id)
        self.reconciliation.pop('physical_close', None)
        self.reconciliation['physical_launch'] = 'process_and_window_observed' if self.startup_evidence else 'unverified'
        self.reconciliation['startup_evidence'] = self.startup_evidence
        self.reconciliation['broker_account_copier_feed_readiness'] = 'unverified'
        self.reconciliation['hold_release'] = 'not_permitted'
        return outcome
