"""Real recorder/lease composition with local fake OS probes and pixel source."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'ninjatrader-console'))
import collect_copier_structure as collector
import collect_native_copier_observation as native_collector
from nt_ui_lease import LeaseStore
from record_computer_use import RecordingError

IDENTITY=(42,3,'638900000000000000',123)


@pytest.fixture
def harness(monkeypatch,tmp_path):
    class Probe:
        takeover=False
        def rdp_active(self): return False
        def console_ready(self): return True
        def human_input_fresh(self): return self.takeover
    probe=Probe()
    lease=LeaseStore(tmp_path,probe=probe)
    handles=[]
    class Capture:
        def start(self,path):
            path.write_bytes(b'local-test-frame')
            artifact=tmp_path/'artifacts'/path.stem
            artifact.mkdir(parents=True)
            self.metadata_path=artifact/'metadata.json';self.metadata_path.write_text('{"test":true}')
            self.logs_path=artifact/'lease.log';self.logs_path.write_text('local passive test')
            self.text_path=artifact/'ui-text.txt';self.text_path.write_text('Control Center')
            self.frames=[path];self.alive=True;handles.append(self)
            return self
        def is_alive(self): return self.alive
        def stop(self): self.alive=False
    events=[]
    monkeypatch.setattr(collector,'ROOT',tmp_path)
    monkeypatch.setattr(collector,'native_preflight',lambda identity:events.append(('native',identity)))
    monkeypatch.setattr(collector,'source_digests',lambda:{'test-source':'f'*64})
    monkeypatch.setattr(collector,'LeaseStore',lambda root:lease)
    monkeypatch.setattr(collector,'ScreenshotCapture',lambda **kwargs:Capture())
    def inspect(identity):
        assert lease.status()['state']=='AGENT_OWNED'
        assert handles[0].is_alive()
        events.append(('inspect',identity))
        return b'{"status":"discovery_only","authoritative_topology":false}'
    monkeypatch.setattr(collector,'_inspect',inspect)
    return SimpleNamespace(root=tmp_path,probe=probe,lease=lease,handles=handles,events=events)


def test_real_broker_records_fixed_passive_action_and_releases(harness):
    result=collector.collect(IDENTITY)
    assert result['verdict']=='recorded_diagnostic_sample'
    assert result['authoritative_topology'] is False
    assert harness.events==[('native',IDENTITY),('inspect',IDENTITY)]
    assert harness.lease.status()['state']=='FREE'
    assert not harness.handles[0].alive
    artifact=harness.root/'artifacts'/result['session_id']/'copier-structure.json'
    assert hashlib.sha256(artifact.read_bytes()).hexdigest()==result['structure_sha256']
    receipt=json.loads((harness.root/(result['session_id']+'.evidence.json')).read_text())
    assert receipt['passive_structure_sha256']==result['structure_sha256']
    assert receipt['capture_stopped'] and receipt['artifacts_verified']
    assert receipt['passive_target']['process_id']==42
    assert receipt['passive_result']=='diagnostic_sample'
    assert receipt['passive_coverage']=='bounded_prefix'


def test_scoped_collection_requests_scoped_acl_preflight(harness, monkeypatch):
    calls = []
    monkeypatch.setattr(collector, 'native_preflight', lambda identity, scoped=False: calls.append(scoped))
    monkeypatch.setattr(collector, 'source_digests', lambda *args: {'test-source': 'f' * 64})
    collector.collect(IDENTITY, extra_source_files=collector.SCOPED_SOURCE_FILES)
    assert calls == [True]


def test_native_observer_uses_distinct_manifest_and_recorded_owner(harness, monkeypatch):
    calls = []
    owners = []
    original_acquire = harness.lease.acquire
    monkeypatch.setattr(harness.lease, 'acquire', lambda owner: (owners.append(owner), original_acquire(owner))[1])
    monkeypatch.setattr(collector, 'native_preflight',
                        lambda identity, native_observer=False: calls.append((identity, native_observer)))
    monkeypatch.setattr(collector, 'source_digests', lambda *args: {'native-source': 'e' * 64})
    result = collector.collect(
        IDENTITY,
        inspect_fn=lambda identity: b'{"status":"target_master_absent","authoritative_topology":false}',
        extra_source_files=collector.NATIVE_OBSERVER_SOURCE_FILES,
        owner='copier-native-observation',
        result_kind='native_observer_candidate',
    )
    assert calls == [(IDENTITY, True)]
    assert owners == ['copier-native-observation']
    receipt = json.loads((harness.root / (result['session_id'] + '.evidence.json')).read_text())
    assert receipt['passive_authoritative_topology'] is False
    assert receipt['passive_result'] == 'native_observer_candidate'


def test_native_root_binding_failure_is_one_fixed_sanitized_classification(monkeypatch):
    monkeypatch.setattr(native_collector.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=12, stdout=b'',
                                        stderr=b'native_observer_root_binding_unverified'))
    with pytest.raises(native_collector.inspector.PassiveInspectionError,
                       match='native_observer_root_binding_unverified'):
        native_collector._invoke(IDENTITY, '0' * 32)


@pytest.mark.parametrize('returncode,stdout,stderr', [
    (12, b'', b'root name: secret'),
    (12, b'not-empty', b'native_observer_root_binding_unverified'),
    (1, b'', b'native_observer_root_binding_unverified'),
])
def test_native_root_binding_rejects_unrecognized_child_diagnostics(monkeypatch, returncode, stdout, stderr):
    monkeypatch.setattr(native_collector.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr))
    with pytest.raises(native_collector.inspector.PassiveInspectionError, match='native_observer_invoke'):
        native_collector._invoke(IDENTITY, '0' * 32)


def test_unreviewed_extra_source_manifest_fails_before_preflight(harness, monkeypatch):
    monkeypatch.setattr(collector, 'native_preflight', lambda *_args, **_kwargs: pytest.fail('preflight must not run'))
    with pytest.raises(RecordingError, match='reviewed fixed set'):
        collector.collect(IDENTITY, extra_source_files=('future.py',))


def test_wrong_native_session_fails_before_any_lease_call(harness,monkeypatch):
    def refuse(_): raise RecordingError('wrong console')
    monkeypatch.setattr(collector,'native_preflight',refuse)
    monkeypatch.setattr(collector,'LeaseStore',lambda _:pytest.fail('must not create or probe lease'))
    with pytest.raises(RecordingError): collector.collect(IDENTITY)
    assert not (harness.root/'ui-lease.json').exists()
    assert not harness.handles


def test_existing_human_owner_is_not_recovered_or_acquired(harness):
    harness.probe.takeover=True
    with pytest.raises(RecordingError,match='not available'): collector.collect(IDENTITY)
    assert harness.lease.status()['state']=='HUMAN_OWNED'
    assert not harness.handles


def test_child_error_stops_capture_releases_and_records_failure(harness,monkeypatch):
    def fail(_): raise RuntimeError('private child diagnostic')
    monkeypatch.setattr(collector,'_inspect',fail)
    with pytest.raises(RuntimeError): collector.collect(IDENTITY)
    assert harness.lease.status()['state']=='FREE'
    assert not harness.handles[0].alive
    receipt=json.loads(next(harness.root.glob('*.evidence.json')).read_text())
    assert receipt['passive_result']=='failed'
    assert 'passive_structure_sha256' not in receipt
    assert not list(harness.root.glob('artifacts/*/copier-structure.json'))


def test_sanitized_child_failure_code_is_signed_without_private_error(harness,monkeypatch):
    def fail(_):
        raise collector.inspector.PassiveInspectionError('child_time_bound')
    monkeypatch.setattr(collector,'_inspect',fail)
    with pytest.raises(RecordingError): collector.collect(IDENTITY)
    receipt=json.loads(next(harness.root.glob('*.evidence.json')).read_text())
    assert receipt['passive_failure_code']=='child_time_bound'
    assert 'exception' not in receipt and 'stderr' not in receipt


def test_validation_failure_is_classified_without_raw_payload():
    with pytest.raises(collector.inspector.PassiveInspectionError, match='validation_identity'):
        collector.inspector.validate(b'{"private":"ui text"}', *IDENTITY)


def test_malformed_observation_date_is_classified_without_raw_value(monkeypatch):
    monkeypatch.setattr(collector.inspector, 'read_child', lambda *args: b'bounded')
    monkeypatch.setattr(collector.inspector, 'validate', lambda *args: {'captured_at': 'not-a-date'})
    with pytest.raises(collector.inspector.PassiveInspectionError, match='validation_date'):
        collector._inspect(IDENTITY)


def test_takeover_during_child_prevents_structure_publication(harness,monkeypatch):
    def taken_over(_):
        harness.probe.takeover=True
        return b'{"status":"discovery_only"}'
    monkeypatch.setattr(collector,'_inspect',taken_over)
    with pytest.raises(RecordingError): collector.collect(IDENTITY)
    assert not harness.handles[0].alive
    assert harness.lease.status()['state']=='HUMAN_OWNED'
    assert not list(harness.root.glob('artifacts/*/copier-structure.json'))
    receipt=json.loads(next(harness.root.glob('*.evidence.json')).read_text())
    assert receipt['scrub_verdict']=='not_clean'


def test_secret_scrub_failure_never_returns_discovery(harness,monkeypatch):
    original=collector._inspect
    def sensitive(identity):
        value=original(identity)
        harness.handles[0].text_path.write_text('password=private-test-marker')
        return value
    monkeypatch.setattr(collector,'_inspect',sensitive)
    with pytest.raises(RecordingError): collector.collect(IDENTITY)
    assert harness.lease.status()['state']=='FREE'
    assert not harness.handles[0].alive


def test_cli_sanitizes_errors_and_has_no_path_or_callback_options(harness,monkeypatch,capsys):
    monkeypatch.setattr(collector,'collect',lambda _:(_ for _ in ()).throw(RuntimeError('private UI marker')))
    assert collector.main(['--process-id','42','--session-id','3','--start-ticks',IDENTITY[2],'--window-handle','123'])==2
    assert 'private UI marker' not in capsys.readouterr().out
    with pytest.raises(SystemExit): collector.main(['--command','anything'])


def test_preflight_source_has_no_lease_mutation_or_ui_input():
    source=collector.PREFLIGHT.read_text()
    for forbidden in ('Set-Acl','Set-Content','mouse_event','SendKeys','SetCursorPos','tscon','recover-ready'):
        assert forbidden not in source
    assert 'WTSGetActiveConsoleSessionId' in source
    assert '$target.StartTime.ToUniversalTime().Ticks' in source
    assert 'GetWindowThreadProcessId' in source
    assert '$rule.IdentityReference.Value -notin $allowed' in source
    assert "'S-1-5-18'" in source
    assert '[switch]$Scoped' in source
    assert 'inspect_scoped_copier_discovery.py' in source
    assert 'Inspect-RalphScopedCopierDiscovery.ps1' in source
    assert 'collect_scoped_copier_discovery.py' in source


def test_native_preflight_uses_only_fixed_passive_script(monkeypatch):
    calls=[]
    monkeypatch.setattr(collector,'sys',SimpleNamespace(platform='win32'))
    monkeypatch.setattr(collector,'CODE',collector.SCRIPTS)
    monkeypatch.setattr(collector,'assert_protected_root',lambda _:calls.append('root_checked'))
    def run(argv,**kwargs):
        assert argv[:5]==[collector.inspector.POWERSHELL,'-NoLogo','-NoProfile','-NonInteractive','-File']
        assert argv[5]==str(collector.PREFLIGHT)
        assert kwargs['timeout']==5 and kwargs['stdin']==collector.subprocess.DEVNULL
        calls.append(tuple(argv[-8:]))
        return SimpleNamespace(returncode=0,stdout=b'{"console_and_acl_verified":true}')
    monkeypatch.setattr(collector.subprocess,'run',run)
    collector.native_preflight(IDENTITY)
    assert calls[-1]=='root_checked'
    with pytest.raises(ValueError): collector.native_preflight((42,0,IDENTITY[2],123))
    monkeypatch.setattr(collector.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout=b'{"console_and_acl_verified":false}'))
    with pytest.raises(RecordingError): collector.native_preflight(IDENTITY)


def test_scoped_preflight_passes_scoped_switch_before_any_lease_probe(monkeypatch):
    calls = []
    monkeypatch.setattr(collector, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(collector, 'CODE', collector.SCRIPTS)
    monkeypatch.setattr(collector, 'assert_protected_root', lambda _: calls.append('root_checked'))
    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return SimpleNamespace(returncode=0, stdout=b'{"console_and_acl_verified":true}')
    monkeypatch.setattr(collector.subprocess, 'run', run)
    collector.native_preflight(IDENTITY, scoped=True)
    assert calls[0][-1] == '-Scoped'
    assert calls[-1] == 'root_checked'


def test_recording_hmac_binds_structure_and_exact_target(harness):
    import hmac
    result=collector.collect(IDENTITY)
    evidence=json.loads((harness.root/(result['session_id']+'.evidence.json')).read_text())
    signature=evidence.pop('evidence_hmac_sha256')
    key=(harness.root/'evidence-hmac.key').read_bytes()
    def signed(data): return hmac.new(key,json.dumps(data,sort_keys=True,separators=(',',':')).encode(),hashlib.sha256).hexdigest()
    assert signed(evidence)==signature
    evidence['passive_target']['window_handle']=124
    assert signed(evidence)!=signature


def test_capture_loss_during_inspection_prevents_publication(harness,monkeypatch):
    def lost_capture(_):
        harness.handles[0].alive=False
        return b'{"status":"discovery_only"}'
    monkeypatch.setattr(collector,'_inspect',lost_capture)
    with pytest.raises(RecordingError): collector.collect(IDENTITY)
    assert harness.lease.status()['state']=='FREE'
    assert not list(harness.root.glob('artifacts/*/copier-structure.json'))


@pytest.mark.parametrize('age',[6,-5])
def test_observation_timestamp_cannot_be_stale_or_future(monkeypatch,age):
    data={'captured_at':(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat()}
    monkeypatch.setattr(collector.inspector,'read_child',lambda *args:b'private child bytes')
    monkeypatch.setattr(collector.inspector,'validate',lambda *args:data)
    with pytest.raises(collector.inspector.PassiveInspectionError,match='stale_observation'): collector._inspect(IDENTITY)


def test_takeover_during_save_cannot_sign_success(harness,monkeypatch):
    original=collector._save_structure
    def save_then_takeover(path,raw):
        digest=original(path,raw)
        harness.probe.takeover=True
        return digest
    monkeypatch.setattr(collector,'_save_structure',save_then_takeover)
    with pytest.raises(RecordingError): collector.collect(IDENTITY)
    assert harness.lease.status()['state']=='HUMAN_OWNED'
    assert not harness.handles[0].alive
    receipt=json.loads(next(harness.root.glob('*.evidence.json')).read_text())
    assert receipt['passive_result']=='failed'
    assert receipt['scrub_verdict']=='not_clean'
    assert 'passive_structure_sha256' not in receipt
