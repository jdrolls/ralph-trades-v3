"""Real PostgreSQL outage bindings plus local signed relay/worker composition."""
import json
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ninjatrader_recovery_coordinator as c
import ninjatrader_launch_outage as outage
from incident_remediation import dispatch_remediation, RemediationRequest
from test_postgres_runtime_binding import pg_runtime


@pytest.fixture(scope='module')
def launch_runtime(pg_runtime):
    admin = psycopg2.connect(host='127.0.0.1',port=pg_runtime,dbname='ralph',user='postgres',password='postgres')
    with admin.cursor() as cursor:
        cursor.execute((Path(__file__).resolve().parents[1]/'migrate_2026-09-08_attended_launch.sql').read_text())
        # Test-only trusted containment source. No production implementation is
        # installed or inferred from these fixture rows.
        cursor.execute('''CREATE TABLE test_holds(incident text PRIMARY KEY, owner_id text, hold_id text, generation int, active boolean);
          CREATE FUNCTION public.production_capability_verify_maintenance_hold(incident text, owner_name text)
          RETURNS jsonb LANGUAGE sql AS $$ SELECT jsonb_build_object('incident_id',incident,'owner_id',owner_name,
          'host','nt-windows','entry_state','blocked','release_policy','reconcile_only','hold_id',hold_id,
          'generation',generation,'producer_count',2,'observed_at',clock_timestamp()) FROM public.test_holds
          WHERE test_holds.incident=$1 AND owner_id=$2 AND active $$;''')
    admin.commit(); admin.close()
    yield pg_runtime


def setup_close(port):
    connections = [psycopg2.connect(host='127.0.0.1',port=port,dbname='ralph',user=u,password=p)
        for u,p in [('postgres','postgres'),('ralph_production_capability','cap'),('ralph_production_executor','exec'),('ralph_production_observer','observer')]]
    config = dict(owner_id='launch-test',issuer_id='issuer1',observer_id='observer1',issuer_db_role='postgres',
        capability_db_role='ralph_production_capability',executor_db_role='ralph_production_executor',observer_db_role='ralph_production_observer')
    registry=c.Registry(*connections,config,{'issuer':b'x'*32,'sql-observer':b'x'*32,'challenge':b'c'*32,'transport':b't'*32,'observer':b'o'*32})
    incident=str(uuid.uuid4()); hold=str(uuid.uuid4())
    with connections[0].cursor() as cur:
        cur.execute('INSERT INTO test_holds VALUES(%s,%s,%s,1,true)',(incident,config['owner_id'],hold))
    connections[0].commit()
    proposal=dispatch_remediation(RemediationRequest(incident,'ninjatrader_unhealthy','ninjatrader_recovery',{'kind':'ninjatrader','host':'nt-windows'})).proposal
    class Broker:
        def read(self): return SimpleNamespace(observed_at=c.utcnow(),all_accounts_flat=True,working_orders_clear=True,working_orders=())
    class Relay:
        processes=[]
        def process_snapshot(self): return {'observed_at':c.utcnow().isoformat(),'processes':self.processes}
    relay=Relay(); gate=c.LiveCloseGate(registry,Broker(),relay,incident)
    request=registry.issue(proposal,gate,incident)
    class Close:
        def execute(self,operation,scope,replay,claim):
            registry.claim_current(request,claim)
            target={'pid':700,'session_id':3,'started_at':(c.utcnow()-timedelta(seconds=30)).isoformat()}
            assert registry.publisher.publish_close_attempt(close_intent_id=str(request.durable_intent.intent_id),incident_id=incident,
                owner_id=config['owner_id'],host='nt-windows',process_id=700,process_started_at=datetime.fromisoformat(target['started_at']),
                evidence_id='test-custody:'+str(uuid.uuid4()),observed_at=c.utcnow())
            outage.publish_context(registry,request,claim,target,gate.hold_identity)
            return c.OperationalOutcome(c.CapabilityResult.UNKNOWN,operation,c.scope_digest(scope))
    receipt=c.execute_typed_capability(request,issuer_secret=registry.keys['issuer'],kill_switch_active=False,
        intent_store=registry.store,risk_gate=gate,executor=Close())
    assert receipt.result is c.CapabilityResult.UNKNOWN
    context=c.db_one(connections[0],'SELECT payload FROM production_capability_close_containment WHERE close_intent_id=%s',(str(request.durable_intent.intent_id),))[0]
    return registry,proposal,request,relay,context,connections


def test_real_absence_launch_claim_preserves_unknown_and_original_risk(launch_runtime):
    registry,proposal,close,relay,context,connections=setup_close(launch_runtime)
    try:
        gate=outage.LaunchGate(registry,relay,close.incident_id,str(close.durable_intent.intent_id))
        proof_id=str(uuid.uuid4()); request=registry.issue(proposal,gate,close.incident_id,absence_proof_id=proof_id)
        assert request.risk.observed_at==close.risk.observed_at
        assert request.completed_step_idempotency_keys==()
        assert request.authority_request.lifecycle_absence_proof_id==proof_id
        class Launch:
            def execute(self,operation,scope,replay,claim):
                registry.claim_current(request,claim)
                return c.OperationalOutcome(c.CapabilityResult.UNKNOWN,operation,c.scope_digest(scope))
        receipt=c.execute_typed_capability(request,issuer_secret=registry.keys['issuer'],kill_switch_active=False,
            intent_store=registry.store,risk_gate=gate,executor=Launch())
        assert receipt.result is c.CapabilityResult.UNKNOWN
        rows=c.db_one(registry.issuer,"SELECT count(*) FROM production_capability_receipts WHERE intent_id IN (%s,%s) AND result='unknown'",
            (str(close.durable_intent.intent_id),str(request.durable_intent.intent_id)))[0]
        assert rows==2
        assert not registry.store.consume_once(request.durable_intent,request.lease,request)
        # A new grant for the same close is denied independently of replay keys.
        with pytest.raises(c.NotReady):
            registry.issue(proposal,gate,close.incident_id,absence_proof_id=str(uuid.uuid4()))
    finally:
        for connection in connections: connection.close()


def test_changed_hold_process_or_stale_broker_never_authorizes_outage(launch_runtime):
    registry,proposal,close,relay,context,connections=setup_close(launch_runtime)
    try:
        gate=outage.LaunchGate(registry,relay,close.incident_id,str(close.durable_intent.intent_id))
        relay.processes=[{'pid':700}]
        with pytest.raises(c.NotReady,match='absence_required'): gate.observe()
        relay.processes=[]
        gate.risk=replace(gate.risk,observed_at=c.utcnow()-timedelta(seconds=61))
        with pytest.raises(c.NotReady,match='evidence_not_fresh'): gate.observe()
        gate.risk=close.risk
        with registry.issuer.cursor() as cur:
            cur.execute('UPDATE test_holds SET generation=2 WHERE incident=%s',(close.incident_id,))
        registry.issuer.commit()
        with pytest.raises(c.NotReady,match='generation_changed'): gate.observe()
    finally:
        for connection in connections: connection.close()


def test_signed_sql_proof_scope_replay_and_role(launch_runtime):
    registry,proposal,close,relay,context,connections=setup_close(launch_runtime)
    try:
        gate=outage.LaunchGate(registry,relay,close.incident_id,str(close.durable_intent.intent_id))
        request=registry.issue(proposal,gate,close.incident_id,absence_proof_id=str(uuid.uuid4()))
        payload=dict(context,proof_id=str(uuid.uuid4()),grant_id=str(request.grant.grant_id),observed_at=c.utcnow().isoformat(),absence='no_ninjatrader_processes')
        outage.publish(registry,'launch_absence',payload)
        with pytest.raises(c.NotReady): outage.publish(registry,'launch_absence',payload)
        for field,value in [('close_claim_id',str(uuid.uuid4())),('session_id','4'),('process_id','701'),('generation','2'),
                            ('observed_at',(c.utcnow()-timedelta(seconds=6)).isoformat()),('absence','same_process_remains')]:
            changed=dict(payload,proof_id=str(uuid.uuid4()));changed[field]=value
            with pytest.raises(c.NotReady): outage.publish(registry,'launch_absence',changed)
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            c.db_one(registry.capability,'SELECT production_capability_publish_launch_absence(%s::jsonb,%s,%s)',(json.dumps(payload),'observer1',b'x'*32))
        with pytest.raises(c.NotReady):
            c.require_true(registry.observer,'SELECT production_capability_publish_launch_absence(%s::jsonb,%s,%s)',(json.dumps(dict(payload,proof_id=str(uuid.uuid4()))),'observer1',b'x'*32))
        with pytest.raises(psycopg2.Error):
            c.db_one(registry.issuer,'UPDATE production_capability_launch_absence SET observed_at=clock_timestamp() RETURNING proof_id')
    finally:
        for connection in connections: connection.close()


def test_real_pg_signed_file_relay_launch_and_unknown_receipt(launch_runtime, monkeypatch, tmp_path):
    """Real SQL, HMAC packets, file endpoint, SQLite replay journal and worker
    dispatch. Only the physical Windows launch/window and Mac capture are fakes.
    """
    import ninjatrader_recovery_worker as worker
    import ninjatrader_recovery_packet_io as io
    from ninjatrader_recovery_transport import ClaimJournal, canonical, seal, open_packet, validate_permit, validate_attendance, write_fixed
    registry,proposal,close,oldrelay,context,connections=setup_close(launch_runtime)
    tmp_path.chmod(0o700)
    monkeypatch.setattr(io,'root',lambda:tmp_path)
    monkeypatch.setattr(io,'os',SimpleNamespace(name='nt'))
    journal=ClaimJournal(tmp_path)
    challenge={'nonce':'1'*32,'session_id':3,'worker_pid':900,'issued_at':c.time.time()-1,'expires_at':c.time.time()+110,'host':'nt-windows','mode':'attended_console'}
    class Observer:
        stopped=False
        def poll(self): return 0 if self.stopped else None
    observer=Observer()
    class Relay:
        claim=None; run=str(uuid.uuid4()); processes=[]; launches=0
        def process_snapshot(self): return {'observed_at':c.utcnow().isoformat(),'processes':self.processes}
        def start_observer(self,claim): self.claim=claim; return observer
        def packet(self,host,action,name,data=None,run_id=None):
            if host=='windows':
                if action=='write' and name=='recording-finish':
                    from test_ninjatrader_console_recording import recording_evidence
                    write_fixed(tmp_path,'recording-report.json',canonical(seal(recording_evidence(self.claim,challenge['nonce'],self.permit['intent_id'],'ninjatrader_launch'),registry.keys['transport'],purpose='console_recording')))
                result=io.endpoint(action,name,incoming=data)
                if action=='write' and name=='permit':
                    permit=validate_permit(open_packet(data,registry.keys['transport'],purpose='dispatch'),challenge,c.time.time())
                    self.permit=permit
                    ack=open_packet((tmp_path/'attendance.json').read_bytes(),registry.keys['observer'],purpose='attendance')
                    def safe(): validate_attendance(ack,challenge,permit,c.time.time())
                    journal.consume(permit,c.time.time())
                    probe=SimpleNamespace(process_ids=lambda: [p['pid'] for p in self.processes])
                    report=worker.dispatch_once(permit,probe=probe,custody=(3,1),assert_safe=safe)
                    report.update(recording_session_id='nt-recovery-'+'a'*32,console_lease_generation=12,
                                  recording_phase='dispatch_closed',reported_at=c.time.time(),recording_finish_deadline=permit['expires_at']+45)
                    write_fixed(tmp_path,'dispatch-report.json',canonical(seal(report,registry.keys['transport'],purpose='dispatch_report')))
                    process=self.processes[0]
                    startup={'claim_id':permit['claim_id'],'pid':process['pid'],'session_id':3,'started_at':process['started_at'],
                             'window_state':'visible_responsive','hwnd':123,'observed_at':c.time.time()}
                    write_fixed(tmp_path,'startup-report.json',canonical(seal(startup,registry.keys['transport'],purpose='startup_report')))
                return result
            if action=='write':
                if name=='observer-stop': observer.stopped=True
                return b'{"stored":true}'
            if name=='attendance':
                now=c.time.time()
                ack={'nonce':challenge['nonce'],'session_id':3,'worker_pid':900,'claim_id':self.claim,'issued_at':now,'expires_at':now+2,
                     'capture_sha256':'a'*64,'observer_run_id':self.run,'foreground_pid':5,'foreground_window_id':6,'window_title_sha256':'b'*64,'mode':'attended_console'}
                return canonical(seal(ack,registry.keys['observer'],purpose='attendance'))
            if name=='manifest':
                return canonical(seal({'claim_id':self.claim,'observer_run_id':self.run,'scrub_verdict':'clean','frame_count':1,'frames_sha256':'d'*64},registry.keys['observer'],purpose='capture_manifest'))
            raise AssertionError('unexpected relay route')
    relay=Relay()
    def physical_launch(_):
        relay.launches+=1
        relay.processes=[{'pid':701,'session_id':3,'started_at':c.utcnow().isoformat(),'image':worker.NT_EXECUTABLE}]
        return True
    monkeypatch.setattr(worker.WindowsNinjaTraderPlatform,'launch_normal',physical_launch)
    try:
        gate=outage.LaunchGate(registry,relay,close.incident_id,str(close.durable_intent.intent_id))
        request=registry.issue(proposal,gate,close.incident_id,absence_proof_id=str(uuid.uuid4()))
        executor=outage.AttendedLaunchExecutor(registry,gate,relay,challenge,request)
        receipt=c.execute_typed_capability(request,issuer_secret=registry.keys['issuer'],kill_switch_active=False,
            intent_store=registry.store,risk_gate=gate,executor=executor)
        executor.finalize()
        assert relay.launches==1
        assert executor.reconciliation['console_recording']['payload']['recovery_claim_id']==relay.claim
        assert executor.reconciliation['physical_launch']=='process_and_window_observed'
        assert executor.reconciliation['broker_account_copier_feed_readiness']=='unverified'
        assert executor.reconciliation['hold_release']=='not_permitted'
        assert receipt.result is c.CapabilityResult.UNKNOWN
        assert c.db_one(registry.issuer,'SELECT result FROM production_capability_receipts WHERE intent_id=%s',(str(request.durable_intent.intent_id),))[0]=='unknown'
        permit=open_packet((tmp_path/'permit.json').read_bytes(),registry.keys['transport'],purpose='dispatch')
        with pytest.raises(worker.TransportError): journal.consume(permit,c.time.time())
    finally:
        for connection in connections: connection.close()


def test_absence_reference_never_claims_termination_success():
    from incident_responder_authority import ResponderActionRequest, AuthorityAction, evaluate_responder_authority
    from incident_remediation import StepKind
    incident=str(uuid.uuid4())
    proposal=dispatch_remediation(RemediationRequest(incident,'ninjatrader_unhealthy','ninjatrader_recovery',{'kind':'ninjatrader','host':'nt-windows'})).proposal
    step=next(s for s in proposal.steps if s.kind is StepKind.NORMAL_LAUNCH)
    request=ResponderActionRequest(proposal,step,proposal.affected_scope.as_affected_scope(),proposal.idempotency_key,step.idempotency_key,AuthorityAction.NINJATRADER_LAUNCH)
    assert not evaluate_responder_authority(request).would_authorize
    reference=replace(request,lifecycle_absence_proof_id=str(uuid.uuid4()))
    assert evaluate_responder_authority(reference).would_authorize
    assert reference.completed_step_idempotency_keys==()
    assert not evaluate_responder_authority(replace(reference,completed_step_idempotency_keys=(proposal.steps[1].idempotency_key,))).would_authorize
    assert not evaluate_responder_authority(replace(reference,lifecycle_absence_proof_id='caller says absent')).would_authorize


def test_sql_rejects_retimestamped_risk_and_revoked_hold_before_claim(launch_runtime):
    registry,proposal,close,relay,context,connections=setup_close(launch_runtime)
    try:
        gate=outage.LaunchGate(registry,relay,close.incident_id,str(close.durable_intent.intent_id))
        request=registry.issue(proposal,gate,close.incident_id,absence_proof_id=str(uuid.uuid4()))
        forged=replace(request,risk=replace(request.risk,evidence_id='rejuvenated:'+str(uuid.uuid4()),observed_at=c.utcnow()))
        registry.publish_risk(forged)
        # Valid issuer HMAC and current timestamp still cannot replace original
        # broker observation while NinjaTrader is absent.
        assert not registry.store.consume_once(forged.durable_intent,forged.lease,forged)
        assert registry.store.consume_once(request.durable_intent,request.lease,request)
        with registry.issuer.cursor() as cur:
            cur.execute('UPDATE public.test_holds SET active=false WHERE incident=%s',(close.incident_id,))
        registry.issuer.commit()
        assert registry.store.execution_fence(request.durable_intent,request.lease,request) is None
    finally:
        for connection in connections: connection.close()


def test_worker_rechecks_absence_immediately_before_launch(monkeypatch):
    import ninjatrader_recovery_worker as worker
    snapshots=iter([[],[702]])
    calls=[]
    monkeypatch.setattr(worker.WindowsNinjaTraderPlatform,'launch_normal',lambda self:calls.append('launch'))
    permit={'process_id':None,'process_started_at':None,'operation':'ninjatrader_launch','claim_id':str(uuid.uuid4())}
    with pytest.raises(worker.TransportError,match='appeared'):
        worker.dispatch_once(permit,probe=SimpleNamespace(process_ids=lambda:next(snapshots)),custody=(3,1),assert_safe=lambda:None)
    assert calls==[]


def test_readiness_probe_rejects_old_process_without_touching_window():
    import ninjatrader_recovery_worker as worker
    permit={'issued_at':c.time.time(),'claim_id':str(uuid.uuid4())}
    probe=SimpleNamespace(custody=lambda:(3,1),process_ids=lambda:[700],
        process_identity=lambda *args:c.utcnow()-timedelta(seconds=10))
    with pytest.raises(worker.TransportError,match='predates'):
        worker.observe_startup(permit,probe,(3,1),lambda:None)
