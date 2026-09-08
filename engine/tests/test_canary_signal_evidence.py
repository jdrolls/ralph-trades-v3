from pathlib import Path
from types import SimpleNamespace
import os

from src.live import canary_signal_evidence as evidence


def seat(**changes):
    return SimpleNamespace(**dict(dict(id=1, role='bench', executor_revision='canary',
        broker_account_name='SimRalph-1', winner_id='winner', instrument_id='MES.v.0',
        strategy_type_id='orb', contract_size=1), **changes))


def test_only_current_process_restart_can_attest_signal(tmp_path, monkeypatch):
    marker=tmp_path/'marker'
    sha='a'*40
    monkeypatch.setattr(evidence, 'PROCESS_COMMIT', sha)
    def write(pid=os.getpid(), commit=sha, activation='restart'):
        marker.write_text(f'artifact_sha={commit}\ncheckout_sha={commit}\nmain_pid={pid}\nactivation={activation}\n')
    write()
    receipt=evidence.exercised_signal_context(seat(), marker_path=marker)
    assert receipt['target_commit']==sha
    assert receipt['process_id']==os.getpid()
    raw=evidence.exercised_signal_context(seat(winner_instrument_id='ZS', instrument_id='ZS.v.0'), marker_path=marker)
    assert raw['instrument_id']=='ZS' and raw['feed_instrument_id']=='ZS.v.0'
    for changes in ({'role':'live'}, {'executor_revision':'stable'}, {'broker_account_name':'Real-1'}):
        assert evidence.exercised_signal_context(seat(**changes), marker_path=marker) is None
    write(pid=os.getpid()+1)
    assert evidence.exercised_signal_context(seat(), marker_path=marker) is None
    write(commit='b'*40)
    assert evidence.exercised_signal_context(seat(), marker_path=marker) is None
    write(activation='hot_reload')
    assert evidence.exercised_signal_context(seat(), marker_path=marker) is None
    marker.unlink()
    assert evidence.exercised_signal_context(seat(), marker_path=marker) is None


def test_dirty_checkout_cannot_supply_process_commit(tmp_path):
    import subprocess
    subprocess.run(['git','init',str(tmp_path)],check=True,capture_output=True)
    def git(*args):
        return subprocess.run(['git','-C',str(tmp_path),*args],check=True,capture_output=True)
    (tmp_path/'code').write_text('original')
    git('add','code')
    git('-c','user.name=Test','-c','user.email=test@example.invalid','commit','-m','initial')
    assert evidence.capture_process_commit(tmp_path)
    (tmp_path/'code').write_text('uncommitted')
    assert evidence.capture_process_commit(tmp_path) is None
