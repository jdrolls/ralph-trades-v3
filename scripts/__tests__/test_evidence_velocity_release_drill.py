import importlib.util
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
import pytest

spec=importlib.util.spec_from_file_location('release_drill',Path(__file__).resolve().parents[1]/'evidence_velocity_release_drill.py')
d=importlib.util.module_from_spec(spec);sys.modules[spec.name]=d;spec.loader.exec_module(d)
NOW=datetime(2026,9,8,17,tzinfo=timezone.utc)

def receipt():return {'id':1,'run_at':NOW,'status':'degraded','checks':[{'id':i,'blocking':True,'ok':i!=d.CAPACITY_CHECK} for i in sorted(d.CHECKS)]}

def test_scoped_capacity_ack_is_explicit_and_preserves_failed_verdict():
    r=d.scope_gate(receipt(),NOW)
    assert r['failing_checks']==[d.CAPACITY_CHECK] and r['status']=='degraded'

@pytest.mark.parametrize('kind',['stale','future','missing','duplicate','false_string','advisory','other_failure','unknown'])
def test_scope_never_waives_other_safety_evidence(kind):
    r=receipt()
    if kind=='stale':r['run_at']=NOW-timedelta(hours=27)
    if kind=='future':r['run_at']=NOW+timedelta(minutes=6)
    if kind=='missing':r['checks'].pop()
    if kind=='duplicate':r['checks'].append(r['checks'][0])
    if kind=='false_string':r['checks'][0]['ok']='false'
    if kind=='advisory':r['checks'][0]['blocking']=False
    if kind=='other_failure':next(c for c in r['checks'] if c['id']!=d.CAPACITY_CHECK)['ok']=False
    if kind=='unknown':r['checks'][0]['id']='unknown'
    with pytest.raises(RuntimeError):d.scope_gate(r,NOW)

@pytest.mark.parametrize('after',[[{'id':1},{'id':2}],[{'id':3}],[{'id':2,'role':'live'}],[]])
def test_capacity_proof_rejects_any_other_change(after):
    with pytest.raises(RuntimeError):d.assert_release_capacity([{'id':1},{'id':2}],after,1)

def test_capacity_proof_only_accepts_removal_of_exact_existing_seat():
    d.assert_release_capacity([{'id':1},{'id':2}],[{'id':2}],1)
    with pytest.raises(RuntimeError):d.assert_release_capacity([{'id':2}],[{'id':2}],1)

def test_reload_requires_exact_id_and_completion_in_sequence():
    change='strategy_change_detected: added=none removed=[1253]'
    assert d.journal_witness(change,1253,'removed') is None
    assert d.journal_witness('strategies_reloaded: total=1\n'+change,1253,'removed') is None
    assert d.journal_witness(change+'\nstrategies_reloaded: total=1',125,'removed') is None
    assert d.journal_witness(change+'\nstrategies_reloaded: total=1',1253,'removed')
    assert d.journal_witness(change+'\nstrategy_change_detected: added=[9] removed=none\nstrategies_reloaded: total=1',1253,'removed') is None


@pytest.mark.parametrize('kind', ['removed', 'added'])
def test_reload_observer_accepts_real_completion_after_slow_evaluation(monkeypatch, kind):
    clock = [0]
    monkeypatch.setattr(d.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(d.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    change = ('strategy_change_detected: added=[1252] removed=none' if kind == 'added'
              else 'strategy_change_detected: added=none removed=[1252]')

    def run(args, **kwargs):
        from types import SimpleNamespace
        if args[0] == 'journalctl':
            assert args[args.index('--since') + 1] == '2026-09-08T17:26:00Z'
            return SimpleNamespace(stdout=change + ('\nstrategies_reloaded: total=129' if clock[0] >= 345 else ''))
        assert args == ['systemctl', 'is-active', '--quiet', 'ralph-live.service']
        return SimpleNamespace(stdout='')

    monkeypatch.setattr(d.subprocess, 'run', run)
    assert d.wait_reload(1252, kind, '2026-09-08T17:26:00Z') == [change, 'strategies_reloaded: total=129']
    assert clock[0] == 345


def test_reload_observer_still_fails_at_deadline_without_completion(monkeypatch):
    from types import SimpleNamespace
    clock = [0]
    monkeypatch.setattr(d.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(d.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(d.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(
        stdout='strategy_change_detected: added=[1252] removed=none'))
    with pytest.raises(RuntimeError, match='did not complete added reload'):
        d.wait_reload(1252, 'added', '2026-09-08T17:26:00Z')
    assert clock[0] == 600


def test_reload_observer_fails_immediately_if_service_stops(monkeypatch):
    def run(args, **kwargs):
        raise d.subprocess.CalledProcessError(3, args)
    monkeypatch.setattr(d.subprocess, 'run', run)
    with pytest.raises(d.subprocess.CalledProcessError):
        d.wait_reload(1252, 'added', '2026-09-08T17:26:00Z')
