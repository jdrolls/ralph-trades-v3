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
REAL_DISPATCH_ONCE=worker.dispatch_once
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
        def active_console_ready(self): return True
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
        lease_generation=12,recovery_mode='attended_console',recovery_result='complete',recovery_recording_phase='dispatch_closed',scrub_verdict='clean',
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


def native_absent_probe(monkeypatch, *, active=3, current=3, rdp=False):
    """Exercise actual WindowsProbe code with an empty native EnumWindows result."""
    import nt_ui_lease as native
    class Kernel:
        def WTSGetActiveConsoleSessionId(self): return active
        def GetCurrentProcessId(self): return 900
        def ProcessIdToSessionId(self,pid,target): target._obj.value=current;return True
    class User:
        def EnumWindows(self,callback,arg): return True  # NT is absent, no windows.
    monkeypatch.setattr(native,'os',SimpleNamespace(name='nt'))
    monkeypatch.setattr(native.ctypes,'windll',SimpleNamespace(kernel32=Kernel(),user32=User()),raising=False)
    monkeypatch.setattr(native.ctypes,'WINFUNCTYPE',native.ctypes.CFUNCTYPE,raising=False)
    probe=native.WindowsProbe()
    monkeypatch.setattr(probe,'rdp_active',lambda:rdp)
    monkeypatch.setattr(probe,'human_input_fresh',lambda:False)
    return probe


@pytest.mark.parametrize('active,current,rdp,ready',[(3,3,False,True),(3,0,False,False),(0,0,False,False),(4,3,False,False),(3,3,True,False),(0xffffffff,3,False,False)])
def test_actual_native_console_probe_is_independent_of_absent_nt(monkeypatch,active,current,rdp,ready):
    probe=native_absent_probe(monkeypatch,active=active,current=current,rdp=rdp)
    assert probe.active_console_ready() is ready
    assert probe.console_ready() is False


def test_recovery_can_record_with_nt_absent_but_generic_recover_ready_refuses(setup,monkeypatch):
    from nt_ui_lease import LeaseError
    probe=native_absent_probe(monkeypatch)
    # Restore normal filesystem platform handling; the tested bound readiness
    # methods alone keep the native boundary above.
    active=probe.active_console_ready();generic=probe.console_ready()
    import nt_ui_lease as native
    monkeypatch.setattr(native,'os',os)
    setup.probe.active_console_ready=lambda:active
    setup.probe.console_ready=lambda:generic
    # Use the production recorder lifecycle, no NT effect and no fake readiness.
    with console.recorded_session() as session:
        assert session._session['recovery_mode']=='attended_console'
        assert setup.lease.status()['state']=='AGENT_OWNED'
    assert setup.lease.status()['state']=='FREE'
    with pytest.raises(LeaseError): setup.lease.recover_ready()


def test_monitor_does_not_latch_on_nt_absence_and_still_latches_input(setup):
    setup.probe.console_ready=lambda:False
    generation=setup.lease.acquire('test')['generation']
    assert setup.lease.status()['state']=='AGENT_OWNED'
    assert setup.lease.heartbeat(generation)['state']=='AGENT_OWNED'
    setup.probe.taken=True
    assert setup.lease.status()['state']=='HUMAN_OWNED'


def test_slow_finish_after_effect_expiry_records_once_without_extending_permit(setup,monkeypatch):
    """Twenty seconds of relay/finalization latency exceeded the old 8s window."""
    original_read=worker.read_fixed
    real_time=worker.time.time;real_mono=worker.time.monotonic
    clock=SimpleNamespace(offset=0)
    monkeypatch.setattr(worker,'time',SimpleNamespace(time=lambda:real_time()+clock.offset,
        monotonic=lambda:real_mono()+clock.offset,sleep=lambda _:None))
    def read(root,name):
        if name=='recording-finish.json' and clock.offset==0:
            clock.offset=20
            raise FileNotFoundError(name)
        return original_read(root,name)
    monkeypatch.setattr(worker,'read_fixed',read)
    report=worker.run_once()
    assert setup.events.count('dispatch')==1
    permit=open_packet((setup.root/'permit.json').read_bytes(),setup.keys['transport'],purpose='dispatch')
    assert worker.time.time()>permit['expires_at']
    assert report['recording_finish_deadline']==permit['expires_at']+45
    from ninjatrader_recovery_transport import validate_permit
    with pytest.raises(TransportError): validate_permit(permit,setup.state['challenge'],worker.time.time())
    evidence=open_packet((setup.root/'recording-report.json').read_bytes(),setup.keys['transport'],purpose='console_recording')
    assert evidence['recovery_recording_phase']=='dispatch_closed'


def test_recording_phase_timeout_cannot_be_renewed_by_finish_packet(setup,monkeypatch):
    original_read=worker.read_fixed
    real_time=worker.time.time;real_mono=worker.time.monotonic
    clock=SimpleNamespace(offset=0)
    monkeypatch.setattr(worker,'time',SimpleNamespace(time=lambda:real_time()+clock.offset,
        monotonic=lambda:real_mono()+clock.offset,sleep=lambda _:None))
    def read(root,name):
        if name=='recording-finish.json':
            clock.offset=60
            raise FileNotFoundError(name)
        return original_read(root,name)
    monkeypatch.setattr(worker,'read_fixed',read)
    with pytest.raises(TransportError,match='finish acknowledgement'): worker.run_once()
    assert setup.events.count('dispatch')==1
    evidence=open_packet((setup.root/'recording-report.json').read_bytes(),setup.keys['transport'],purpose='console_recording')
    assert evidence['recovery_result']=='failed'


def test_absent_nt_recorded_launch_reaches_only_the_bound_native_effect(setup,monkeypatch):
    import nt_ui_lease as native
    actual=native_absent_probe(monkeypatch)
    active,generic=actual.active_console_ready(),actual.console_ready()
    monkeypatch.setattr(native,'os',os)
    setup.probe.active_console_ready=lambda:active
    setup.probe.console_ready=lambda:generic
    original_write=worker.write_fixed
    def write(root,name,data):
        if name=='permit.json':
            body=open_packet(data,setup.keys['transport'],purpose='dispatch')
            body.update(operation='ninjatrader_launch',process_id=None,process_started_at=None)
            data=canonical(seal(body,setup.keys['transport'],purpose='dispatch'))
        return original_write(root,name,data)
    monkeypatch.setattr(worker,'write_fixed',write)
    monkeypatch.setattr(sys.modules[__name__],'write_fixed',write)
    monkeypatch.setattr(worker,'InteractiveWindowsProbe',lambda:SimpleNamespace(custody=lambda:(3,100),process_ids=lambda:[]))
    monkeypatch.setattr(worker,'dispatch_once',REAL_DISPATCH_ONCE)
    monkeypatch.setattr(worker.WindowsNinjaTraderPlatform,'launch_normal',lambda _:setup.events.append('native-launch') or True)
    monkeypatch.setattr(worker,'observe_startup',lambda *args:dict(window_state='unknown'))
    report=worker.run_once()
    assert report['operation']=='ninjatrader_launch'
    assert setup.events.count('native-launch')==1
    assert setup.events.index('capture')<setup.events.index('native-launch')<setup.events.index('stop')
    assert setup.lease.status()['state']=='FREE'


@pytest.mark.parametrize('mutation',[{'recording_phase':'dispatching'}, {'recording_finish_deadline':155}, {'reported_at':200}])
def test_coordinator_refuses_unbound_recording_phase(mutation):
    from ninjatrader_recovery_transport import validate_recording_phase
    report=dict(recording_phase='dispatch_closed',recording_finish_deadline=145,reported_at=99)
    report.update(mutation)
    with pytest.raises(TransportError): validate_recording_phase(report,100,101)


def test_takeover_during_finish_cannot_mark_recording_complete(setup,monkeypatch):
    original=worker.read_fixed
    def read(root,name):
        raw=original(root,name)
        if name=='recording-finish.json': setup.probe.taken=True
        return raw
    monkeypatch.setattr(worker,'read_fixed',read)
    with pytest.raises(RecordingError): worker.run_once()
    assert setup.events.count('dispatch')==1 and 'destroy' not in setup.events
    assert setup.lease.status()['state']=='HUMAN_OWNED'
    evidence=open_packet((setup.root/'recording-report.json').read_bytes(),setup.keys['transport'],purpose='console_recording')
    assert evidence['recovery_result']=='failed'
