#!/usr/bin/env python3
"""Recorded, bounded view-only navigation across existing copier tabs."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import collect_copier_structure as recorder
import inspect_scoped_copier_discovery as scoped

CHILD = Path(__file__).resolve().parents[1] / 'ninjatrader-provisioning' / 'Inspect-RalphCopierViewNavigation.ps1'
MAX_TABS = 128
STEP_TIMEOUT = 6
NATIVE_FAILURE_STAGES = frozenset({
    'root_identity', 'initial_inventory', 'pinned_parent', 'membership', 'modal',
    'selected_content', 'select_dispatch', 'postselection', 'observation',
})
NATIVE_PHASES = frozenset({
    'initial_snapshot', 'inventory_snapshot', 'selection_dispatch',
    'inspect_selected', 'unknown_reconcile_snapshot',
    'restore_precondition_snapshot', 'restore_selection_dispatch',
    'reconcile_only_snapshot',
})
MAX_TOTAL_SECONDS = 180
RESTORE_RESERVE_SECONDS = 25
EXTRA_SOURCE_FILES = recorder.VIEW_NAVIGATION_SOURCE_FILES
TOKEN = re.compile(r'^[0-9a-f]{64}$')
RUNTIME_ID = re.compile(r'^-?[0-9]+(?:,-?[0-9]+)*$')


class NavigationError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _runtime_command(identity, operation, *, parent='', target='', membership='',
                     root_runtime_id='', selected_runtime_id='', original_runtime_id='', restoring=False):
    base = scoped.command(*identity)
    base[5] = str(CHILD)
    base.extend(['-Operation', operation])
    if parent:
        base.extend(['-ParentRuntimeId', parent])
    if target:
        base.extend(['-TargetRuntimeId', target])
    if membership:
        base.extend(['-ExpectedMembershipDigest', membership])
    if root_runtime_id:
        base.extend(['-ExpectedRootRuntimeId', root_runtime_id])
    if selected_runtime_id:
        base.extend(['-ExpectedSelectedRuntimeId', selected_runtime_id])
    if restoring and operation == 'select':
        base.extend(['-OriginalTabRuntimeId', original_runtime_id, '-RestoreOriginal'])
    return base


def _native(identity, operation, *, parent='', target='', membership='', root_runtime_id='',
            selected_runtime_id='', original_runtime_id='', restoring=False, timeout=STEP_TIMEOUT):
    try:
        result = subprocess.run(_runtime_command(identity, operation, parent=parent,
                               target=target, membership=membership,
                               root_runtime_id=root_runtime_id,
                               selected_runtime_id=selected_runtime_id,
                               original_runtime_id=original_runtime_id,
                               restoring=restoring),
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=timeout, check=False,
                               shell=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise NavigationError('native_step_timeout') from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise NavigationError('native_step_unavailable') from None
    if result.returncode:
        try:
            stage = result.stderr.decode('ascii')
        except (AttributeError, UnicodeDecodeError):
            stage = ''
        prefix = 'view_navigation_failed:'
        if stage.startswith(prefix) and stage[len(prefix):] in NATIVE_FAILURE_STAGES:
            raise NavigationError('native_' + stage[len(prefix):])
        raise NavigationError('native_step_refused')
    try:
        value = json.loads(result.stdout)
    except (TypeError, ValueError, UnicodeDecodeError):
        raise NavigationError('native_step_schema') from None
    if type(value) is not dict or value.get('ok') is not True:
        raise NavigationError('native_step_schema')
    return value


def _fixed_snapshot(value, identity, parent=None):
    expected = {'ok', 'operation', 'process_id', 'session_id', 'start_ticks', 'window_handle',
                'root_runtime_id', 'parent_runtime_id', 'membership_digest', 'members',
                'selected_runtime_id', 'captured_at'}
    diagnostic = {'account_token', 'instrument_token', 'reserved_source_match',
                  'reserved_follower_match', 'reserved_instrument_match',
                  'filter_state', 'addon_version', 'addon_version_verified', 'schema_header_tokens',
                  'authoritative_topology', 'complete'}
    if (not expected.issubset(value) or not (set(value) - expected).issubset(diagnostic) or
            value['ok'] is not True or value['operation'] not in ('snapshot', 'select', 'inspect') or
            value['process_id'] != identity[0] or
            value['session_id'] != identity[1] or value['start_ticks'] != identity[2] or
            value['window_handle'] != scoped._normalized_hwnd(identity[3]) or
            not isinstance(value['root_runtime_id'], str) or not RUNTIME_ID.fullmatch(value['root_runtime_id']) or
            not isinstance(value['parent_runtime_id'], str) or not RUNTIME_ID.fullmatch(value['parent_runtime_id']) or
            (parent is not None and value['parent_runtime_id'] != parent) or
            (('addon_version' in value or 'addon_version_verified' in value) and
             (value.get('addon_version') is not None or value.get('addon_version_verified') is not False)) or
            not isinstance(value['membership_digest'], str) or
            not TOKEN.fullmatch(value['membership_digest']) or
            type(value['members']) is not list or not 1 <= len(value['members']) <= MAX_TABS):
        raise NavigationError('snapshot_identity')
    try:
        captured = datetime.fromisoformat(value['captured_at'].replace('Z', '+00:00'))
        age = (datetime.now(timezone.utc) - captured).total_seconds()
    except (TypeError, ValueError, AttributeError):
        raise NavigationError('snapshot_timestamp') from None
    if captured.tzinfo is None or not 0 <= age <= 5:
        raise NavigationError('snapshot_stale')
    ids = []
    selected = []
    for item in value['members']:
        if (type(item) is not dict or set(item) != {
                'runtime_id', 'tab_token', 'copier', 'classification', 'class_name', 'selected'} or
                not isinstance(item['runtime_id'], str) or not RUNTIME_ID.fullmatch(item['runtime_id']) or
                not isinstance(item['tab_token'], str) or not TOKEN.fullmatch(item['tab_token']) or
                type(item['copier']) is not bool or type(item['selected']) is not bool or
                item['class_name'] != 'TabItem' or
                item['classification'] not in ('proven_copier', 'unclassified') or
                item['copier'] != (item['classification'] == 'proven_copier')):
            raise NavigationError('snapshot_schema')
        ids.append(item['runtime_id'])
        if item['selected']:
            selected.append(item)
    if len(set(ids)) != len(ids) or len(selected) != 1:
        raise NavigationError('snapshot_selection')
    if value['selected_runtime_id'] != selected[0]['runtime_id']:
        raise NavigationError('snapshot_selection')
    return value


def _same_membership(before, after):
    return (before['window_handle'] == after['window_handle'] and
            before['root_runtime_id'] == after['root_runtime_id'] and
            before['parent_runtime_id'] == after['parent_runtime_id'] and
            before['membership_digest'] == after['membership_digest'] and
            [x['runtime_id'] for x in before['members']] ==
            [x['runtime_id'] for x in after['members']])


def _safe_to_restore(session):
    # Match mandatory recorder checks and inspect the capture/RDP/latch again.
    session._check()
    if session._session['handle'].is_alive() is not True:
        raise NavigationError('capture_unavailable')
    state = session.lease.status()
    if state.get('state') != 'AGENT_OWNED' or state.get('generation') != session._session.get('lease_generation') or state.get('rdp_latched') is not False:
        raise NavigationError('lease_or_human_owned')


def _digest_tab(item):
    return hashlib.sha256((item['runtime_id'] + ':' + item['tab_token']).encode()).hexdigest()


def reconcile_only(session, identity, bridge=None):
    """Take one validated snapshot; never select or inspect any tab contents."""
    native = bridge or _native
    phase = 'reconcile_only_snapshot'
    session._session['view_navigation_native_operation'] = 'snapshot'
    session._session['view_navigation_native_phase'] = phase
    session._session['view_navigation_native_call_inflight'] = True
    session._session['view_navigation_native_outcome_unknown'] = True
    session._session['view_navigation_native_call_count'] = int(
        session._session.get('view_navigation_native_call_count', 0))
    session._session['view_navigation_reconcile_only'] = True
    dispatch_entered = False

    def dispatch(*args, **kwargs):
        nonlocal dispatch_entered
        dispatch_entered = True
        session._session['view_navigation_native_call_count'] += 1
        return native(*args, **kwargs)

    try:
        value = session.action(dispatch, identity, 'snapshot', timeout=STEP_TIMEOUT)
        snapshot = _fixed_snapshot(value, identity)
    except NavigationError as exc:
        session._session['view_navigation_failed_operation'] = 'snapshot'
        session._session['view_navigation_failed_phase'] = phase
        session._session['view_navigation_failure_kind'] = (
            'timeout' if exc.code == 'native_step_timeout' else 'native_refusal')
        if exc.code == 'native_step_timeout':
            session._session['view_navigation_native_outcome_unknown'] = True
        raise recorder.inspector.PassiveInspectionError(exc.code) from None
    except Exception:
        session._session['view_navigation_failed_operation'] = 'snapshot'
        session._session['view_navigation_failed_phase'] = phase
        session._session['view_navigation_failure_kind'] = (
            'response_schema' if dispatch_entered else 'custody_refusal')
        raise recorder.inspector.PassiveInspectionError('snapshot_schema') from None
    finally:
        session._session['view_navigation_native_call_inflight'] = False

    selected = next(member for member in snapshot['members'] if member['selected'])
    if not selected['copier']:
        session._session['view_navigation_failed_operation'] = 'snapshot'
        session._session['view_navigation_failed_phase'] = phase
        session._session['view_navigation_failure_kind'] = 'native_refusal'
        raise recorder.inspector.PassiveInspectionError('initial_snapshot_failed') from None
    session._session['view_navigation_authoritative_topology'] = False
    session._session['view_navigation_complete'] = False
    # A later snapshot describes the current view; it cannot resolve the prior
    # timed-out or throwing Select that led the operator to request this read.
    session._session['view_navigation_native_outcome_unknown'] = True
    return {
        'status': 'read_only_reconciliation',
        'prior_action_outcome': 'unknown_unresolved',
        'authoritative_topology': False,
        'complete': False,
        'snapshot_validated': True,
        'root_runtime_id': snapshot['root_runtime_id'],
        'parent_runtime_id': snapshot['parent_runtime_id'],
        'membership_digest': snapshot['membership_digest'],
        'tab_inventory_count': len(snapshot['members']),
        'selected_runtime_id': snapshot['selected_runtime_id'],
        'selected_classification': selected['classification'],
        'members': [{'runtime_id': member['runtime_id'],
                     'classification': member['classification'],
                     'selected': member['selected']}
                    for member in snapshot['members']],
        'proven_copier_tab_count': sum(member['copier'] for member in snapshot['members']),
        'skipped_unclassified_tab_count': sum(
            member['classification'] == 'unclassified' for member in snapshot['members']),
    }


def navigate(session, identity, observations=None, bridge=None):
    """Inspect proven copier views; never infer unseen content from TabItems."""
    native = bridge or _native
    started = time.monotonic()
    timeout_dispatched = False
    select_dispatch_unknown = False
    session._session['view_navigation_native_outcome_unknown'] = False
    pinned_root_runtime_id = ''
    original_runtime_id = ''
    expected_selected_runtime_id = ''
    def action(operation, *, parent='', target='', membership='', restoring=False, phase=''):
        nonlocal timeout_dispatched, select_dispatch_unknown, expected_selected_runtime_id
        dispatch_entered = False
        if phase not in NATIVE_PHASES:
            raise NavigationError('native_phase_invalid')
        remaining = MAX_TOTAL_SECONDS - (time.monotonic() - started)
        if remaining <= 0 or (not restoring and remaining <= RESTORE_RESERVE_SECONDS):
            raise NavigationError('total_time_bound')
        session._session['view_navigation_native_operation'] = operation
        session._session['view_navigation_native_phase'] = phase
        session._session['view_navigation_native_call_inflight'] = True

        def dispatch(*args, **kwargs):
            nonlocal dispatch_entered
            # session.action performs its recorder/lease check before invoking
            # this callback, so these counters mean the native adapter was entered.
            dispatch_entered = True
            session._session['view_navigation_native_call_count'] = int(
                session._session.get('view_navigation_native_call_count', 0)) + 1
            if operation == 'select':
                session._session['view_navigation_select_dispatch_count'] = int(
                    session._session.get('view_navigation_select_dispatch_count', 0)) + 1
                if restoring:
                    session._session['view_navigation_restore_dispatch_count'] = int(
                        session._session.get('view_navigation_restore_dispatch_count', 0)) + 1
            return native(*args, **kwargs)

        try:
            value = session.action(dispatch, identity, operation, parent=parent, target=target,
                                   membership=membership,
                                   root_runtime_id=pinned_root_runtime_id,
                                   selected_runtime_id=expected_selected_runtime_id,
                                   original_runtime_id=original_runtime_id,
                                   restoring=restoring,
                                   timeout=min(STEP_TIMEOUT, remaining))
        except NavigationError as exc:
            if exc.code == 'native_step_timeout':
                # Once an action call times out its side effect is ambiguous.
                # This latch is never cleared by a later snapshot.
                timeout_dispatched = True
                session._session['view_navigation_failed_operation'] = operation
                session._session['view_navigation_failed_phase'] = phase
                session._session['view_navigation_failure_kind'] = 'timeout'
                session._session['view_navigation_native_outcome_unknown'] = True
            elif exc.code == 'native_select_dispatch':
                # UIA may enqueue Select before its provider reports failure.
                # A visible target after reconciliation is not an acknowledgement.
                select_dispatch_unknown = True
                session._session['view_navigation_failed_operation'] = operation
                session._session['view_navigation_failed_phase'] = phase
                session._session['view_navigation_failure_kind'] = 'dispatch_throw'
                session._session['view_navigation_native_outcome_unknown'] = True
            elif exc.code.startswith('native_'):
                session._session['view_navigation_failed_operation'] = operation
                session._session['view_navigation_failed_phase'] = phase
                session._session['view_navigation_failure_kind'] = 'native_refusal'
            raise
        except Exception:
            session._session['view_navigation_failed_operation'] = operation
            session._session['view_navigation_failed_phase'] = phase
            session._session['view_navigation_failure_kind'] = (
                'native_refusal' if dispatch_entered else 'custody_refusal')
            raise
        finally:
            session._session['view_navigation_native_call_inflight'] = False
        if type(value) is not dict or value.get('operation') != operation:
            session._session['view_navigation_failed_operation'] = operation
            session._session['view_navigation_failed_phase'] = phase
            session._session['view_navigation_failure_kind'] = 'response_schema'
            session._session['view_navigation_native_call_inflight'] = False
            raise NavigationError('native_step_schema')
        if operation == 'select':
            expected_selected_runtime_id = target
        session._session['view_navigation_native_call_inflight'] = False
        return value
    try:
        first = _fixed_snapshot(action('snapshot', phase='initial_snapshot'), identity)
    except NavigationError as exc:
        code = (exc.code if exc.code.startswith('native_') and
                exc.code[len('native_'):] in NATIVE_FAILURE_STAGES else 'initial_snapshot_failed')
        raise recorder.inspector.PassiveInspectionError(code) from None
    except Exception:
        raise recorder.inspector.PassiveInspectionError('initial_snapshot_failed') from None
    original = first['selected_runtime_id']
    original_runtime_id = original
    expected_selected_runtime_id = original
    parent = first['parent_runtime_id']
    pinned_root_runtime_id = first['root_runtime_id']
    if not next(item for item in first['members'] if item['selected'])['copier']:
        raise recorder.inspector.PassiveInspectionError('initial_snapshot_failed')
    # Inventory every TabItem under the pinned native Tab parent. Unselected
    # tabs often have no realized content yet, so their label is never used as
    # evidence that they are or are not copier tabs.
    members = list(first['members'])
    if not members or len(members) > MAX_TABS:
        raise NavigationError('copier_membership')
    visited = []
    proven_ids = {item['runtime_id'] for item in members if item['copier']}
    current = original
    unresolved = False
    failure = None
    restored_original = False
    try:
        for member in members:
            target = member['runtime_id']
            fresh = _fixed_snapshot(action('snapshot', parent=parent, phase='inventory_snapshot'), identity, parent)
            if not _same_membership(first, fresh):
                raise NavigationError('membership_changed')
            if fresh['selected_runtime_id'] != current:
                raise NavigationError('selection_changed')
            selected = fresh
            if target != current:
                try:
                    # A single fixed native call contains one Select and its immediate verification.
                    selected = action('select', parent=parent,
                                               target=target, membership=fresh['membership_digest'],
                                               phase='selection_dispatch')
                    selected = _fixed_snapshot(selected, identity, parent)
                    if not _same_membership(first, selected) or selected['selected_runtime_id'] != target:
                        raise NavigationError('selection_verification')
                except Exception as exc:
                    # Any error after dispatch is reconciled before another Select or restoration.
                    # A timed-out request is only resolved when the intended target is now unique.
                    try:
                        reconciled = _fixed_snapshot(action('snapshot', parent=parent, restoring=True,
                                                           phase='unknown_reconcile_snapshot'), identity, parent)
                    except Exception:
                        unresolved = True
                        raise NavigationError('action_reconciliation_failed') from None
                    if not _same_membership(first, reconciled):
                        unresolved = True
                        raise NavigationError('action_reconciliation_membership') from None
                    if timeout_dispatched or select_dispatch_unknown:
                        current = reconciled['selected_runtime_id']
                        unresolved = True
                        # The one bounded snapshot can report state, but neither
                        # a timeout nor a provider throw authorizes more actions.
                        code = 'native_select_dispatch' if select_dispatch_unknown else 'native_step_timeout'
                        raise NavigationError(code) from None
                    if reconciled['selected_runtime_id'] == target:
                        selected = reconciled
                    elif reconciled['selected_runtime_id'] == current and not (
                            isinstance(exc, NavigationError) and exc.code == 'native_step_timeout'):
                        if (isinstance(exc, NavigationError) and exc.code.startswith('native_') and
                                exc.code[len('native_'):] in NATIVE_FAILURE_STAGES):
                            raise exc
                        raise NavigationError('selection_action_refused') from None
                    else:
                        unresolved = True
                        raise NavigationError('action_timeout_unresolved') from None
                current = target
            current_item = next(item for item in selected['members']
                                if item['runtime_id'] == target)
            if not current_item['copier']:
                raise NavigationError('selected_content_unsupported')
            proven_ids.add(target)
            result = _fixed_snapshot(action('inspect', parent=parent,
                                  target=target, membership=fresh['membership_digest'],
                                  phase='inspect_selected'), identity, parent)
            if not _same_membership(first, result) or result['selected_runtime_id'] != target:
                raise NavigationError('observation_stale')
            required = {'account_token', 'instrument_token', 'reserved_source_match',
                        'reserved_follower_match', 'reserved_instrument_match',
                        'filter_state', 'addon_version', 'addon_version_verified', 'schema_header_tokens'}
            if not required.issubset(result):
                raise NavigationError('observation_schema')
            if (not isinstance(result['account_token'], str) or not TOKEN.fullmatch(result['account_token']) or
                    not isinstance(result['instrument_token'], str) or not TOKEN.fullmatch(result['instrument_token']) or
                    any(type(result[key]) is not bool for key in ('reserved_source_match', 'reserved_follower_match', 'reserved_instrument_match')) or
                    result['filter_state'] not in ('empty', 'nonempty_token', 'unknown') or
                    result['addon_version'] is not None or result['addon_version_verified'] is not False or
                    type(result['schema_header_tokens']) is not list or len(result['schema_header_tokens']) > 32 or
                    any(not isinstance(token, str) or not TOKEN.fullmatch(token) for token in result['schema_header_tokens']) or
                    result.get('authoritative_topology') is not False or result.get('complete') is not False):
                raise NavigationError('observation_schema')
            visited.append({'tab_digest': _digest_tab(member),
                            'account_token': result['account_token'],
                            'instrument_token': result['instrument_token'],
                            'reserved_source_match': result['reserved_source_match'],
                            'reserved_follower_match': result['reserved_follower_match'],
                            'reserved_instrument_match': result['reserved_instrument_match'],
                            'filter_state': result['filter_state'],
                            'addon_version': None,
                            'addon_version_verified': False,
                            'schema_header_tokens': result['schema_header_tokens'],
                            'authoritative_topology': False, 'complete': False})
    except NavigationError as exc:
        failure = exc
    except Exception:
        failure = NavigationError('session_action_failed')
    finally:
        # Restore only after a resolved state and while all custody checks still pass.
        if timeout_dispatched or select_dispatch_unknown:
            unresolved = True
            code = 'native_select_dispatch' if select_dispatch_unknown else 'native_step_timeout'
            failure = failure or NavigationError(code)
        elif not unresolved and current != original:
            try:
                _safe_to_restore(session)
                fresh = _fixed_snapshot(action('snapshot', parent=parent, restoring=True,
                                               phase='restore_precondition_snapshot'), identity, parent)
                if not _same_membership(first, fresh) or fresh['selected_runtime_id'] != current:
                    raise NavigationError('restore_precondition')
                try:
                    restored = _fixed_snapshot(action('select', parent=parent, restoring=True,
                                             target=original, membership=fresh['membership_digest'],
                                             phase='restore_selection_dispatch'),
                                             identity, parent)
                except NavigationError as exc:
                    if exc.code in ('native_step_timeout', 'native_select_dispatch'):
                        unresolved = True
                        raise NavigationError(exc.code) from None
                    raise
                if not _same_membership(first, restored) or restored['selected_runtime_id'] != original:
                    raise NavigationError('restore_verification')
                current = original
                restored_original = True
            except NavigationError as exc:
                failure = failure or exc
            except Exception:
                failure = failure or NavigationError('restore_refused')
        if observations is not None:
            observations.extend(visited)
            restore_outcome = ('unresolved' if unresolved else 'restored' if restored_original else
                               'original_view_retained' if current == original else 'not_restored')
            observations.append({'restore_outcome': restore_outcome,
                                 'visited_tab_digests': [item['tab_digest'] for item in visited],
                                 'tab_inventory_count': len(first['members']),
                                 'proven_copier_tab_count': len(proven_ids),
                                 'skipped_unclassified_tab_count': len(first['members']) - len({item['tab_digest'] for item in visited})})
            session._session['view_navigation_visited_tab_digests'] = [item['tab_digest'] for item in visited]
            session._session['view_navigation_restore_outcome'] = restore_outcome
            session._session['view_navigation_tab_inventory_count'] = len(first['members'])
            session._session['view_navigation_proven_copier_tab_count'] = len(proven_ids)
            session._session['view_navigation_skipped_unclassified_tab_count'] = len(first['members']) - len({item['tab_digest'] for item in visited})
            session._session['view_navigation_select_state'] = (
                'unknown_after_dispatch' if select_dispatch_unknown else
                'unknown_after_timeout' if timeout_dispatched else 'resolved'
            )
            session._session['view_navigation_authoritative_topology'] = False
            session._session['view_navigation_complete'] = False
    if failure is not None:
        raise recorder.inspector.PassiveInspectionError(failure.code) from None
    return visited


def _inspect_payload(identity, observations, mode='navigate'):
    value = {'version': 1,
             'status': ('recorded_view_reconciliation' if mode == 'reconcile_only'
                        else 'recorded_view_navigation'),
             'authoritative_topology': False, 'complete': False,
             'operation_mode': mode,
             'process_id': identity[0], 'session_id': identity[1],
             'process_start_ticks': identity[2], 'window_handle': scoped._normalized_hwnd(identity[3]),
             'observations': observations, 'captured_at': datetime.now(timezone.utc).isoformat()}
    raw = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    if len(raw) > scoped.MAX_BYTES:
        raise recorder.inspector.PassiveInspectionError('observation_output_bound')
    return raw


def collect(identity, *, bridge=None, mode='navigate'):
    if mode not in ('navigate', 'reconcile_only'):
        raise ValueError('invalid collector mode')
    observations = []
    def focus(session, target):
        try:
            if mode == 'reconcile_only':
                observations.append(reconcile_only(session, target, bridge=bridge))
            else:
                navigate(session, target, observations, bridge=bridge)
        except recorder.inspector.PassiveInspectionError as exc:
            if mode == 'reconcile_only':
                observations.append({'status': 'read_only_reconciliation_failed',
                                     'prior_action_outcome': 'unknown_unresolved',
                                     'authoritative_topology': False, 'complete': False,
                                     'snapshot_validated': False})
                session._session['view_navigation_reconcile_only'] = True
                session._session['view_navigation_native_outcome_unknown'] = True
                session._session['view_navigation_authoritative_topology'] = False
                session._session['view_navigation_complete'] = False
            elif not any('restore_outcome' in item for item in observations):
                observations.append({'restore_outcome': 'not_attempted', 'visited_tab_digests': [],
                                     'tab_inventory_count': None,
                                     'proven_copier_tab_count': None,
                                     'skipped_unclassified_tab_count': None})
                session._session['view_navigation_visited_tab_digests'] = []
                session._session['view_navigation_restore_outcome'] = 'not_attempted'
                session._session['view_navigation_tab_inventory_count'] = None
                session._session['view_navigation_proven_copier_tab_count'] = None
                session._session['view_navigation_skipped_unclassified_tab_count'] = None
                session._session['view_navigation_select_state'] = 'not_attempted'
                session._session['view_navigation_authoritative_topology'] = False
                session._session['view_navigation_complete'] = False
            raise
    result = recorder.collect(identity,
        inspect_fn=lambda target: _inspect_payload(target, observations, mode),
        focus_fn=focus, result_kind='view_navigation', coverage='bounded_view_navigation',
        extra_source_files=EXTRA_SOURCE_FILES)
    result['verdict'] = ('recorded_copier_view_reconciliation' if mode == 'reconcile_only'
                         else 'recorded_copier_view_navigation')
    result['authoritative_topology'] = False
    result['complete'] = False
    return result


def main(argv=None):
    parser = recorder.argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--process-id', required=True, type=int)
    parser.add_argument('--session-id', required=True, type=int)
    parser.add_argument('--start-ticks', required=True)
    parser.add_argument('--window-handle', required=True, type=int)
    parser.add_argument('--reconcile-only', action='store_true',
                        help='Record one read-only native snapshot without selecting or inspecting tabs')
    args = parser.parse_args(argv)
    try:
        result = collect((args.process_id, args.session_id, args.start_ticks, args.window_handle),
                         mode='reconcile_only' if args.reconcile_only else 'navigate')
        print(json.dumps(result, sort_keys=True))
        return 0
    except BaseException:
        print('{"verdict":"NOT_READY","reason":"recorded_view_navigation_failed"}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
