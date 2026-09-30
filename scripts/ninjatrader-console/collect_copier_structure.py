#!/usr/bin/env python3
"""One fixed passive copier discovery under the mandatory console recorder."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import uuid

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import inspect_copier_structure as inspector
from nt_recovery_drill import ScreenshotCapture, SENSITIVE, _artifacts, assert_console_ready, assert_protected_root
from nt_ui_lease import LeaseStore, _windows_reparse_point
from record_computer_use import ComputerUseRecorder, RecordingError

ROOT = Path(r'C:\ProgramData\RalphSharedConsole')
CODE = ROOT / 'passive-collector' / 'scripts'
PREFLIGHT = Path(__file__).with_name('Test-RalphPassiveCollector.ps1')
SOURCE_FILES = ('inspect_copier_structure.py', 'ninjatrader-provisioning/Inspect-RalphCopierStructure.ps1',
                'ninjatrader-console/collect_copier_structure.py', 'ninjatrader-console/Test-RalphPassiveCollector.ps1',
                'ninjatrader-console/nt_ui_lease.py', 'ninjatrader-console/record_computer_use.py',
                'ninjatrader-console/nt_recovery_drill.py')
SCOPED_SOURCE_FILES = ('inspect_scoped_copier_discovery.py',
                       'ninjatrader-provisioning/Inspect-RalphScopedCopierDiscovery.ps1',
                       'ninjatrader-console/collect_scoped_copier_discovery.py')
VIEW_NAVIGATION_SOURCE_FILES = SCOPED_SOURCE_FILES + (
    'ninjatrader-console/collect_recorded_copier_view_navigation.py',
    'ninjatrader-provisioning/Inspect-RalphCopierViewNavigation.ps1',)
ERROR_INSPECTION_SOURCE_FILES = ('inspect_known_nt_error.py',
                       'ninjatrader-provisioning/Inspect-RalphKnownNtError.ps1',
                       'ninjatrader-console/collect_known_nt_error.py')
NATIVE_OBSERVER_SOURCE_FILES = (
    'inspect_copier_structure.py',
    'copier_native_observer_protocol.py',
    'ninjatrader-console/collect_native_copier_observation.py',
    'ninjatrader-console/nt_ui_lease.py',
    'ninjatrader-console/record_computer_use.py',
    'ninjatrader-console/nt_recovery_drill.py',
    'ninjatrader-console/collect_copier_structure.py',
    'ninjatrader-console/Test-RalphPassiveCollector.ps1',
    'ninjatrader-provisioning/Invoke-RalphCopierNativeObserver.ps1',
    '@addon/RalphCopierNativeObserver.cs',
)
NATIVE_CAPTURE_SOURCE_FILES = NATIVE_OBSERVER_SOURCE_FILES + (
    'ninjatrader-console/collect_native_copier_preaction_capture.py',
    'copier_native_capture_v1.py',
    'copier_observation_store.py',
    'migrate_2026-09-30_1617_native_capture_v1.sql',
    '@addon/RalphNativeCaptureSigner.cs',
)


def native_preflight(identity, *, scoped=False, view_navigation=False, error_inspection=False,
                     native_observer=False, native_capture=False):
    """Must precede even status(): a session-0 lease probe mutates the latch."""
    if error_inspection and (scoped or view_navigation or native_observer or native_capture):
        raise RecordingError('preflight modes are mutually exclusive')
    if native_observer and (scoped or view_navigation or error_inspection or native_capture):
        raise RecordingError('native observer has a separate reviewed source manifest')
    if native_capture and (scoped or view_navigation or error_inspection or native_observer):
        raise RecordingError('native capture has a separate reviewed source manifest')
    inspector.command(*identity)  # Same exact numeric identity validation.
    if sys.platform != 'win32' or SCRIPTS != CODE:
        raise RecordingError('collector requires its protected Windows installation')
    argv = inspector.command(*identity)
    argv[5] = str(PREFLIGHT)
    if scoped:
        argv.append('-Scoped')
    if view_navigation:
        if not scoped:
            raise RecordingError('view navigation requires scoped preflight')
        argv.append('-ViewNavigation')
    if error_inspection:
        argv.append('-ErrorInspection')
    if native_observer:
        argv.append('-NativeObserver')
    if native_capture:
        argv.append('-NativeCapture')
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        raise RecordingError('console or protected-root preflight unavailable') from None
    if result.returncode or result.stdout != b'{"console_and_acl_verified":true}':
        raise RecordingError('console or protected-root preflight refused')
    assert_protected_root(SimpleNamespace(lease_root=ROOT, evidence_root=ROOT))


def source_digests(extra_source_files=()):
    result = {}
    for relative in SOURCE_FILES + tuple(extra_source_files):
        if relative.startswith('@addon/'):
            if SCRIPTS == CODE:
                path = ROOT / 'passive-collector' / 'addons' / Path(relative).name
            else:
                path = SCRIPTS.parent / 'services' / 'nt-webhook' / Path(relative).name
        else:
            path = SCRIPTS / relative
        if path.is_symlink() or _windows_reparse_point(path) or not path.is_file() or path.stat().st_size > 524288:
            raise RecordingError('collector source provenance unavailable')
        result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _inspect(identity):
    raw = inspector.read_child(*identity)  # Fixed child, private anonymous pipe.
    try:
        data = inspector.validate(raw, *identity)
    except inspector.PassiveInspectionError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise inspector.PassiveInspectionError('validation_schema') from None
    try:
        when = datetime.fromisoformat(data['captured_at'].replace('Z', '+00:00'))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise inspector.PassiveInspectionError('validation_date') from None
    if when.tzinfo is None or not 0 <= (datetime.now(timezone.utc)-when).total_seconds() <= 5:
        raise inspector.PassiveInspectionError('stale_observation')
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()


def _save_structure(path, raw):
    if len(raw) > inspector.MAX_BYTES or path.parent.is_symlink() or _windows_reparse_point(path.parent):
        raise RecordingError('passive artifact exceeds protected boundary')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as output:
        output.write(raw); output.flush(); os.fsync(output.fileno())
    return hashlib.sha256(raw).hexdigest()


def _complete(session, digest, result_kind='diagnostic_sample', coverage='bounded_prefix'):
    session._session['passive_structure_sha256'] = digest
    session._session['passive_result'] = result_kind
    session._session['passive_coverage'] = coverage


def collect(identity, *, inspect_fn=None, focus_fn=None, result_kind='diagnostic_sample',
            coverage='bounded_prefix', extra_source_files=(), artifact_name='copier-structure.json',
            owner='copier-passive-discovery', candidate_window_handle=None):
    extras = tuple(extra_source_files)
    if artifact_name not in ('copier-structure.json', 'known-nt-error.json',
                             'known-window-candidate.json', 'native-copier-observer.json'):
        raise RecordingError('collector artifact name is not a reviewed fixed name')
    if candidate_window_handle is not None and (
            result_kind != 'known_error_candidate_metadata' or type(candidate_window_handle) is not int or
            not 1 <= candidate_window_handle <= 0xFFFFFFFF or artifact_name != 'known-window-candidate.json'):
        raise RecordingError('candidate window identity is not a reviewed fixed target')
    if result_kind == 'known_error_candidate_metadata' and candidate_window_handle is None:
        raise RecordingError('candidate window identity is required')
    if artifact_name == 'known-window-candidate.json' and result_kind != 'known_error_candidate_metadata':
        raise RecordingError('candidate artifact requires candidate metadata result')
    if extras and extras not in (SCOPED_SOURCE_FILES, VIEW_NAVIGATION_SOURCE_FILES,
                                 ERROR_INSPECTION_SOURCE_FILES, NATIVE_OBSERVER_SOURCE_FILES,
                                 NATIVE_CAPTURE_SOURCE_FILES):
        raise RecordingError('collector source manifest is not a reviewed fixed set')
    if extras:
        if extras == VIEW_NAVIGATION_SOURCE_FILES:
            native_preflight(identity, scoped=True, view_navigation=True)
        elif extras == ERROR_INSPECTION_SOURCE_FILES:
            native_preflight(identity, error_inspection=True)
        elif extras == NATIVE_OBSERVER_SOURCE_FILES:
            native_preflight(identity, native_observer=True)
        elif extras == NATIVE_CAPTURE_SOURCE_FILES:
            native_preflight(identity, native_capture=True)
        else:
            native_preflight(identity, scoped=True)
    else:
        native_preflight(identity)
    provenance = source_digests(extras) if extras else source_digests()
    if inspect_fn is None:
        inspect_fn = _inspect
    lease = LeaseStore(ROOT)
    # These probes/status calls are only reached in the proven active console.
    assert_console_ready(lease)
    state = lease.status()
    if state.get('state') != 'FREE' or state.get('rdp_latched') is not False:
        raise RecordingError('shared console lease is not available')
    run_id = 'copier-discovery-' + str(uuid.uuid4())
    backend = ScreenshotCapture(interval=.5, stimulus='rustdesk', startup_timeout=5)
    recorder = ComputerUseRecorder(ROOT, lease, backend, secret_patterns=[SENSITIVE.pattern])
    handle = []
    structure = []
    def artifacts():
        if not handle:
            raise RecordingError('capture artifacts unavailable')
        values = session.action(_artifacts, ROOT, handle[0], run_id)
        if structure:
            values['metadata'].append(structure[0])
        return values
    session = recorder.session('issue-1617', run_id, artifacts, True,
                               owner=owner, heartbeat_interval=.25)
    # The existing broker owns capture shutdown and lease release on every exit.
    with session:
        handle.append(session._session['handle'])  # Same artifact access as #1631 helper.
        session._session['passive_target'] = dict(process_id=identity[0],session_id=identity[1],start_ticks=identity[2],window_handle=identity[3])
        if candidate_window_handle is not None:
            session._session['passive_target']['candidate_window_handle'] = candidate_window_handle & 0xFFFFFFFF
        session._session['passive_source_sha256'] = provenance
        session._session['passive_authoritative_topology'] = False
        session._session['passive_result'] = 'failed'
        try:
            if focus_fn is not None:
                # Multi-step diagnostic workflows receive the broker and must
                # wrap every individual native action in session.action().
                focus_fn(session, identity)
            raw = session.action(inspect_fn, identity)
        except inspector.PassiveInspectionError as exc:
            # Signed evidence contains only this fixed classification. Never
            # persist child stderr, exception text, UI text, or partial output.
            session._session['passive_failure_code'] = exc.code
            raise RecordingError('passive inspection failed') from None
        # action() checks BEFORE its callback. This separate action therefore
        # checks lease/capture again after the bounded inspector has returned.
        target = handle[0].metadata_path.with_name(artifact_name)
        digest = session.action(_save_structure, target, raw)
        structure.append(target)
        # Check again after filesystem publication, before marking success.
        session.action(_complete, session, digest, result_kind, coverage)
    evidence = session.evidence
    if (not evidence or evidence.get('scrub_verdict') != 'clean' or evidence.get('capture_stopped') is not True
            or evidence.get('artifacts_verified') is not True or evidence.get('passive_structure_sha256') != digest):
        raise RecordingError('recorded discovery did not finalize cleanly')
    return {'verdict':'recorded_diagnostic_sample', 'session_id':run_id,
            'structure_sha256':digest, 'evidence_hmac_sha256':evidence['evidence_hmac_sha256'],
            'authoritative_topology':False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--process-id',required=True,type=int)
    parser.add_argument('--session-id',required=True,type=int)
    parser.add_argument('--start-ticks',required=True)
    parser.add_argument('--window-handle',required=True,type=int)
    args = parser.parse_args(argv)
    try:
        result = collect((args.process_id,args.session_id,args.start_ticks,args.window_handle))
    except BaseException:
        print('{"verdict":"NOT_READY","reason":"recorded_passive_discovery_failed"}')
        return 2
    print(json.dumps(result,sort_keys=True))  # Digests only; no UI text/structure.
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
