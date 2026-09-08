"""Actual mandatory broker, local journal and signed packet composition."""
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import uuid

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import ninjatrader_console_session as console
import ninjatrader_recovery_worker as worker
from ninjatrader_recovery_transport import canonical,seal,open_packet,TransportError,write_fixed
from nt_ui_lease import LeaseStore
from record_computer_use import RecordingError


@pytest.fixture
def setup(monkeypatch,tmp_path):
    root=tmp_path/'worker';root.mkdir();shared=tmp_path/'shared';shared.mkdir()
    keys={'transport':b't'*32,'observer':b'o'*32,'challenge':b'c'*32}
    for name,key in keys.items(): (root/(name+'.key')).write_bytes(key)
    class Probe:
        taken=False
        def console_ready(self): return True
        def rdp_active(self): return False
        def human_input_fresh(self): return self.taken
    probe=Probe();lease=LeaseStore(shared,probe=probe);handles=[];events=[]
    class Capture:
        def start(self,path):
            path.write_bytes(b'actual-local-capture-fixture')
            target=shared/'artifacts'/path.stem;target.mkdir(parents=True)
            self.metadata_path=target/'metadata.json';self.metadata_path.write_text('{}')
            self.logs_path=target/'lease.log';self.logs_path.write_text('local capture')
            self.text_path=target/'ui-text.txt';self.text_path.write_text('local simulated challenge pixels')
            self.frames=[path];self.alive=True;handles.append(self);events.append('capture')
            return self
        def is_alive(self): return self.alive
        def stop(self): self.alive=False;events.append('stop')
    monkeypatch.setattr(console,'SHARED',shared)
    monkeypatch.setattr(console,'preflight',lambda:{'test-source':'a'*64})
    monkeypatch.setattr(console,'LeaseStore',lambda _:lease)
    monkeypatch.setattr(console,'ScreenshotCapture',lambda **kw:Capture())
    monkeypatch.setattr(worker,'ROOT',root)
    monkeypatch.setattr(worker,'os',SimpleNamespace(name='nt',getpid=os.getpid))
    monkeypatch.setattr(worker,'verify_root_acl',lambda:None)
    monkeypatch.setattr(worker,'InteractiveWindowsProbe',lambda:SimpleNamespace(custody=lambda:(3,100)))
    state={}
    class Window:
        def update(self):
            events.append('update')
            if (root/'dispatch-report.json').exists():
                report=open_packet((root/'dispatch-report.json').read_bytes(),keys['transport'],purpose='dispatch_report')
                finish={'claim_id':state['claim'],'nonce':state['challenge']['nonce'],'recording_session_id':report['recording_session_id']}
                write_fixed(root,'recording-finish.json',canonical(seal(finish,keys['transport'],purpose='recording_finish')))
                return
            if state: return
            ch=open_packet((root/'challenge.json').read_bytes(),keys['challenge'],purpose='challenge')
            now=worker.time.time();claim=str(uuid.uuid4());state.update(claim=claim,challenge=ch)
            permit={name:str(uuid.uuid4()) for name in ('intent_id','grant_id','lease_id','observer_run_id')}
            permit.update(claim_id=claim,operation='ninjatrader_close',host='nt-windows',process_id=700,
                process_started_at='2026-09-08T00:00:00+00:00',session_id=3,nonce=ch['nonce'],gate_evidence_id='gate',issued_at=now,expires_at=now+8)
            ack=dict(nonce=ch['nonce'],session_id=3,worker_pid=os.getpid(),claim_id=claim,issued_at=now,expires_at=now+2,
                capture_sha256='a'*64,observer_run_id=permit['observer_run_id'],foreground_pid=5,foreground_window_id=6,window_title_sha256='b'*64,mode='attended_console')
            write_fixed(root,'permit.json',canonical(seal(permit,keys['transport'],purpose='dispatch')))
            write_fixed(root,'attendance.json',canonical(seal(ack,keys['observer'],purpose='attendance')))
        def destroy(self): events.append('destroy')
    def show(_):
        assert lease.status()['state']=='AGENT_OWNED' and handles[0].alive
        events.append('challenge');return Window()
    def dispatch(permit,**kwargs):
        kwargs['assert_safe']()
        events.append('dispatch')
        return {'claim_id':permit['claim_id'],'operation':permit['operation'],'dispatch_state':'requested'}
    monkeypatch.setattr(worker,'_show_challenge',show)
    monkeypatch.setattr(worker,'dispatch_once',dispatch)
    return SimpleNamespace(root=root,shared=shared,keys=keys,lease=lease,probe=probe,handles=handles,events=events,state=state)


def test_worker_records_challenge_dispatch_handoff_and_cleanup(setup):
    result=worker.run_once()
    assert result['dispatch_state']=='requested'
    assert setup.events.index('capture')<setup.events.index('challenge')<setup.events.index('dispatch')<setup.events.index('destroy')<setup.events.index('stop')
    evidence=open_packet((setup.root/'recording-report.json').read_bytes(),setup.keys['transport'],purpose='console_recording')
    assert evidence['recovery_claim_id']==result['claim_id']
    assert evidence['session_id']==result['recording_session_id']
    assert evidence['lease_generation']==result['console_lease_generation']
    assert evidence['recovery_mode']=='attended_console' and evidence['recovery_result']=='complete'
    assert evidence['scrub_verdict']=='clean' and evidence['capture_stopped']
    assert setup.lease.status()['state']=='FREE'


def test_preflight_refuses_before_lease_or_ui(setup,monkeypatch):
    def denied(): raise TransportError('session0')
    monkeypatch.setattr(console,'preflight',denied)
    monkeypatch.setattr(console,'LeaseStore',lambda _:pytest.fail('must not probe lease'))
    with pytest.raises(TransportError): worker.run_once()
    assert setup.events==[]


def test_human_owned_refuses_capture_and_challenge(setup):
    setup.probe.taken=True
    setup.lease.status()
    setup.probe.taken=False
    with pytest.raises(TransportError): worker.run_once()
    assert setup.events==[] and setup.lease.status()['state']=='HUMAN_OWNED'


def test_takeover_before_native_effect_refuses_dispatch_and_cleanup_ui(setup,monkeypatch):
    def dispatch(permit,**kwargs):
        setup.probe.taken=True
        kwargs['assert_safe']()
        pytest.fail('effect must not run')
    monkeypatch.setattr(worker,'dispatch_once',dispatch)
    with pytest.raises(RecordingError): worker.run_once()
    assert 'destroy' not in setup.events and 'stop' in setup.events
    assert setup.lease.status()['state']=='HUMAN_OWNED'
    evidence=open_packet((setup.root/'recording-report.json').read_bytes(),setup.keys['transport'],purpose='console_recording')
    assert evidence['scrub_verdict']=='not_clean'


def test_capture_failure_prevents_any_challenge(setup,monkeypatch):
    monkeypatch.setattr(console,'ScreenshotCapture',lambda **kwargs:SimpleNamespace(start=lambda _:(_ for _ in ()).throw(RuntimeError('capture failed'))))
    with pytest.raises(RecordingError): worker.run_once()
    assert setup.events==[] and setup.lease.status()['state']=='FREE'


def test_source_manifest_requires_exact_files_hash_and_safe_paths(tmp_path,monkeypatch):
    monkeypatch.setattr(console,'ROOT',tmp_path);monkeypatch.setattr(console,'BIN',tmp_path/'bin')
    manifest={}
    for name in console.FILES:
        path=console.BIN/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixture-source')
        manifest[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path/'worker-source-sha256.json').write_text(json.dumps(manifest))
    assert console.source_manifest()==manifest
    (console.BIN/console.FILES[0]).write_text('changed')
    with pytest.raises(TransportError): console.source_manifest()
    (console.BIN/console.FILES[0]).unlink();(console.BIN/console.FILES[0]).symlink_to(tmp_path/'worker-source-sha256.json')
    with pytest.raises(TransportError): console.source_manifest()


def recording_evidence(claim,nonce,intent,operation):
    """Explicit fixture for coordinator field validation, never runtime proof."""
    return dict(recovery_claim_id=claim,recovery_challenge_nonce=nonce,recovery_intent_id=intent,recovery_operation=operation,session_id='nt-recovery-'+'a'*32,
        lease_generation=12,recovery_mode='attended_console',recovery_result='complete',scrub_verdict='clean',
        capture_stopped=True,capture_verified=True,artifacts_verified=True,recording_sha256='b'*64,evidence_hmac_sha256='c'*64)


def test_old_rdp_mode_is_not_silently_reinterpreted():
    from test_ninjatrader_attended_transport import challenge,NOW
    from ninjatrader_recovery_transport import validate_challenge
    with pytest.raises(TransportError): validate_challenge(dict(challenge(),mode='attended_rdp'),NOW)


@pytest.mark.parametrize('protocol,active_console,accepted',[(0,3,True),(2,3,False),(0,4,False)])
def test_native_custody_requires_actual_console_not_rdp(protocol,active_console,accepted):
    class Function:
        def __call__(self,*args): return active_console
    probe=worker.InteractiveWindowsProbe.__new__(worker.InteractiveWindowsProbe)
    probe.kernel=SimpleNamespace(WTSGetActiveConsoleSessionId=Function())
    class Input:
        def __call__(self,value): value._obj.dwTime=100;return True
    probe.user=SimpleNamespace(GetLastInputInfo=Input())
    probe.session_of=lambda _:3
    probe._query=lambda session,kind,ctype:{8:0,16:protocol,5:'Administrator',7:'NINJATRADER-JDR'}[kind]
    if accepted: assert probe.custody()==(3,100)
    else:
        with pytest.raises(TransportError): probe.custody()


def test_native_preflight_has_no_session_transfer_or_status_probe():
    text=(Path(console.__file__).parent/'ninjatrader-console/Test-RalphRecoveryConsole.ps1').read_text()
    for forbidden in ('tscon','Set-Acl','Set-Content','InvokePattern','SendKeys','recover-ready','ui-lease.py'):
        assert forbidden not in text
    assert 'WTSGetActiveConsoleSessionId' in text
    for path in console.FILES: assert path.replace('/','\\') in text


def test_finish_packet_cannot_complete_another_claim(setup,monkeypatch):
    original=worker.read_fixed
    def read(root,name):
        raw=original(root,name)
        if name=='recording-finish.json':
            body=open_packet(raw,setup.keys['transport'],purpose='recording_finish')
            body['claim_id']=str(uuid.uuid4())
            return canonical(seal(body,setup.keys['transport'],purpose='recording_finish'))
        return raw
    monkeypatch.setattr(worker,'read_fixed',read)
    with pytest.raises(TransportError,match='finish binding'): worker.run_once()
    evidence=open_packet((setup.root/'recording-report.json').read_bytes(),setup.keys['transport'],purpose='console_recording')
    assert evidence['recovery_result']=='failed'
    assert setup.events.count('dispatch')==1 and setup.lease.status()['state']=='FREE'


def test_fixed_recording_routes_reach_actual_cli_and_relay(tmp_path,monkeypatch):
    from io import BytesIO
    import ninjatrader_recovery_packet_io as packets
    from ninjatrader_recovery_coordinator import FixedRelay,NotReady
    monkeypatch.setattr(packets,'root',lambda:tmp_path)
    monkeypatch.setattr(packets,'os',SimpleNamespace(name='nt'))
    output=BytesIO()
    monkeypatch.setattr(packets,'sys',SimpleNamespace(stdin=SimpleNamespace(buffer=BytesIO(b'{"fixed":"test"}')),stdout=SimpleNamespace(buffer=output)))
    assert packets.main(['write','recording-finish'])==0
    assert json.loads((tmp_path/'recording-finish.json').read_bytes())=={'fixed':'test'}
    (tmp_path/'recording-report.json').write_bytes(b'{"report":"test"}')
    assert packets.main(['read','recording-report'])==0
    assert b'{"report":"test"}' in output.getvalue()
    relay=FixedRelay()
    assert relay._packet_command('windows','write','recording-finish')[0]=='ssh'
    assert relay._packet_command('windows','read','recording-report')[0]=='ssh'
    with pytest.raises(NotReady): relay._packet_command('mac','write','recording-finish')
    with pytest.raises(TransportError): packets.endpoint('write','recording-report',incoming=b'{}')
