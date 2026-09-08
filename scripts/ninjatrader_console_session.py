"""Fixed attended recovery composition with the mandatory shared console broker."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
import uuid

from ninjatrader_recovery_transport import TransportError,read_fixed,safe_root

BIN=Path(__file__).resolve().parent
sys.path.insert(0,str(BIN/'ninjatrader-console'))
from nt_ui_lease import LeaseStore
from nt_recovery_drill import ScreenshotCapture,SENSITIVE,_artifacts,assert_protected_root
from record_computer_use import ComputerUseRecorder

ROOT=Path(r'C:\ProgramData\RalphAttendedRecovery')
SHARED=Path(r'C:\ProgramData\RalphSharedConsole')
FILES=('ninjatrader_recovery_worker.py','ninjatrader_recovery_transport.py','ninjatrader_recovery_executor.py',
       'ninjatrader_recovery_packet_io.py','ninjatrader_console_session.py','incident_operational_capability.py',
       'incident_responder_authority.py','incident_remediation.py','ninjatrader-console/nt_ui_lease.py',
       'ninjatrader-console/nt_recovery_drill.py','ninjatrader-console/record_computer_use.py',
       'ninjatrader-console/Test-RalphRecoveryConsole.ps1')


def source_manifest():
    values=json.loads(read_fixed(ROOT,'worker-source-sha256.json'))
    if type(values) is not dict or set(values)!=set(FILES):
        raise TransportError('exact reviewed worker source manifest required')
    for name in FILES:
        expected=values[name]
        if type(expected) is not str or not re.fullmatch('[0-9a-f]{64}',expected):
            raise TransportError('invalid worker source digest')
        path=safe_root(BIN/Path(name).parent)/Path(name).name
        info=path.lstat()
        if path.is_symlink() or getattr(info,'st_file_attributes',0)&0x400 or not path.is_file() or info.st_size>524288:
            raise TransportError('unsafe worker source file')
        with path.open('rb') as source: raw=source.read(524289)
        if len(raw)>524288 or hashlib.sha256(raw).hexdigest()!=expected:
            raise TransportError('worker source differs from protected reviewed manifest')
    return values


def preflight():
    # Prove active console before constructing/probing a LeaseStore. SSH/session0
    # must never reach status(), which can persist a takeover latch.
    if os.name!='nt' or BIN!=ROOT/'bin':
        raise TransportError('protected console installation required')
    result=subprocess.run([r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe',
        '-NoLogo','-NoProfile','-NonInteractive','-File',str(BIN/'ninjatrader-console/Test-RalphRecoveryConsole.ps1')],
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5,check=False)
    if result.returncode or result.stdout!=b'{"console_and_acl_verified":true}':
        raise TransportError('console or code ACL preflight refused')
    assert_protected_root(SimpleNamespace(lease_root=SHARED,evidence_root=SHARED))
    return source_manifest()


@contextmanager
def recorded_session():
    provenance=preflight()
    lease=LeaseStore(SHARED)
    # Only this fixed recovery recorder may begin its challenge with NT absent.
    # It has no effect authority until the worker validates a signed exact
    # operation, fresh Mac custody, and process/window or absence evidence.
    # Generic recorder users and recover-ready keep their Control Center gate.
    if not lease.probe.active_console_ready():
        raise TransportError('native active console is not ready')
    state=lease.status()
    if state.get('state')!='FREE' or state.get('rdp_latched') is not False:
        raise TransportError('shared console is not free')
    name='nt-recovery-'+uuid.uuid4().hex
    recorder=ComputerUseRecorder(SHARED,lease,ScreenshotCapture(interval=.5,stimulus='rustdesk',startup_timeout=5),secret_patterns=[SENSITIVE.pattern])
    def artifacts():
        return session.action(_artifacts,SHARED,session._session['handle'],name)
    session=recorder.session('issue-1616',name,artifacts,True,owner='attended-recovery',heartbeat_interval=.25)
    with session:
        session._session['recovery_source_sha256']=provenance
        session._session['recovery_mode']='attended_console'
        yield session
