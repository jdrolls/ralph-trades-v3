"""Bounded passive Windows UIA discovery; no copier state or write authority."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
from pathlib import Path
import subprocess
import threading

MAX_BYTES = 262144
DEADLINE_SECONDS = 12
CHILD = Path(__file__).resolve().parent / 'ninjatrader-provisioning/Inspect-RalphCopierStructure.ps1'
POWERSHELL = r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
SAFE_IDENTIFIER = re.compile(r'^[A-Za-z_#][A-Za-z0-9_.:#-]{0,127}$')


class PassiveInspectionError(ValueError):
    """Sanitized bounded child/validation failure; never contains UI text."""
    def __init__(self, code: str):
        if code not in {
            'child_timeout', 'child_output_bound', 'child_identity',
            'child_window', 'child_bounds', 'child_time_bound',
            'child_node_bound', 'child_depth_bound', 'child_pattern_bound',
            'child_foreign_process', 'child_repeated_element', 'child_text_bound',
            'child_walk_failure', 'child_output_failure', 'child_failure',
            'child_identity', 'child_identity_revalidation', 'child_automation_init',
            'child_window_binding', 'child_tab_discovery', 'child_scope_discovery',
            'child_account_selector', 'child_instrument_selector', 'child_row_capture',
            'child_raw_view_capture', 'child_serialization',
            'child_window_fromhandle_error', 'child_window_root_missing',
            'child_window_provider_read_error', 'child_window_process_mismatch',
            'child_window_control_type_pane', 'child_window_control_type_custom',
            'child_window_control_type_other',
            'validation_identity', 'validation_structure',
            'validation_redaction', 'validation_bounds', 'validation_patterns',
            'validation_schema', 'validation_date', 'stale_observation',
            'child_stage_initial_identity', 'child_stage_window_inventory',
            'child_stage_error_inspection', 'child_stage_candidate_native_identity',
            'child_stage_candidate_uia_identity', 'child_stage_candidate_title_read',
            'child_stage_candidate_class_read', 'child_stage_candidate_tree',
            'child_stage_candidate_tree_text_bound', 'child_stage_candidate_parent',
            'child_stage_final_identity', 'child_stage_output',
            'initial_snapshot_failed', 'copier_membership', 'snapshot_identity',
            'snapshot_schema', 'snapshot_selection', 'snapshot_timestamp',
            'snapshot_stale', 'membership_changed', 'selection_changed',
            'selection_verification', 'action_reconciliation_failed',
            'action_reconciliation_membership', 'selection_action_refused',
            'action_timeout_unresolved', 'session_action_failed',
            'observation_stale', 'observation_schema', 'capture_unavailable',
            'lease_or_human_owned', 'restore_precondition',
            'restore_timeout_unresolved', 'restore_verification', 'restore_refused',
            'total_time_bound', 'native_step_timeout', 'native_step_unavailable',
            'native_step_refused', 'native_step_schema',
            'native_root_identity', 'native_initial_inventory',
            'native_pinned_parent', 'native_membership', 'native_modal',
            'native_selected_content', 'native_select_dispatch',
            'native_postselection', 'native_observation',
            'observation_output_bound',
            'selected_content_unsupported',
            'child_start', 'validation_dialog', 'validation_owner',
            'native_observer_request', 'native_observer_invoke', 'native_observer_timeout',
            'native_observer_response', 'native_observer_root_binding_unverified',
        }:
            code = 'child_failure'
        self.code = code
        super().__init__(code)


def command(process_id: int, session_id: int, start_ticks: str, window_handle: int) -> list[str]:
    for value, limit in ((process_id, 2147483647), (session_id, 2147483647),
                         (window_handle, 9223372036854775807)):
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError('invalid process/session/window identity')
    if not isinstance(start_ticks, str) or not start_ticks.isascii() or not start_ticks.isdigit() or not 16 <= len(start_ticks) <= 19:
        raise ValueError('invalid process start ticks')
    return [POWERSHELL, '-NoLogo', '-NoProfile', '-NonInteractive', '-File', str(CHILD),
            '-ExpectedProcessId', str(process_id), '-ExpectedSessionId', str(session_id),
            '-ExpectedStartTicks', start_ticks, '-WindowHandle', str(window_handle)]


def read_child(process_id: int, session_id: int, start_ticks: str, window_handle: int) -> bytes:
    """Drain at most MAX_BYTES+1; kill/reap on timeout or oversized output."""
    argv = command(process_id, session_id, start_ticks, window_handle)
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, shell=False) as child:
        output = []
        def drain():
            output.append(child.stdout.read(MAX_BYTES + 1))
            if len(output[0]) > MAX_BYTES:
                child.kill()
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            child.wait(timeout=DEADLINE_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)
            raise PassiveInspectionError('child_timeout') from None
        finally:
            reader.join(timeout=3)
        if reader.is_alive() or not output or len(output[0]) > MAX_BYTES:
            raise PassiveInspectionError('child_output_bound')
        if child.returncode != 0:
            # The fixed PowerShell child uses stage-specific exit codes. The
            # mapping is intentionally coarse and never exposes stderr/UI text.
            code = {
                10: 'child_identity', 20: 'child_window', 30: 'child_bounds',
                40: 'child_time_bound', 41: 'child_foreign_process',
                42: 'child_repeated_element', 43: 'child_text_bound',
                44: 'child_walk_failure', 45: 'child_node_bound',
                46: 'child_depth_bound', 47: 'child_pattern_bound',
                50: 'child_output_bound',
                51: 'child_output_failure',
            }.get(child.returncode, 'child_failure')
            raise PassiveInspectionError(code)
        return output[0]


def validate(raw: bytes, process_id: int, session_id: int, start_ticks: str, window_handle: int) -> dict:
    if len(raw) > MAX_BYTES:
        raise PassiveInspectionError('child_output_bound')
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        raise PassiveInspectionError('validation_schema') from None
    if (type(data) is not dict or data.get('version') != 3 or data.get('traversal_view') != 'control' or data.get('status') != 'diagnostic_sample'
            or data.get('coverage') != 'bounded_prefix' or data.get('sample_limit') != 128
            or type(data.get('truncated')) is not bool
            or data.get('authoritative_topology') is not False or data.get('complete') is not False
            or data.get('process_id') != process_id or data.get('session_id') != session_id
            or data.get('process_start_ticks') != start_ticks or data.get('window_handle') != window_handle):
        raise PassiveInspectionError('validation_identity')
    if set(data) != {'version', 'traversal_view', 'coverage', 'sample_limit', 'truncated', 'status', 'authoritative_topology', 'complete', 'process_id',
                     'session_id', 'process_start_ticks', 'window_handle', 'captured_at', 'nodes'}:
        raise PassiveInspectionError('validation_schema')
    nodes = data.get('nodes')
    if type(nodes) is not list or not 1 <= len(nodes) <= 128:
        raise PassiveInspectionError('validation_schema')
    for index, node in enumerate(nodes):
        if (type(node) is not dict or node.get('index') != index or node.get('process_id') != process_id
                or type(node.get('depth')) is not int or not 0 <= node['depth'] <= 16
                or type(node.get('parent')) is not int
                or (index == 0 and (node['parent'] != -1 or node['depth'] != 0))
                or (index > 0 and (not 0 <= node['parent'] < index
                    or node['depth'] != nodes[node['parent']]['depth'] + 1))):
            raise PassiveInspectionError('validation_structure')
        if set(node) != {'index', 'parent', 'depth', 'process_id', 'control_type', 'known_label',
                         'name_token', 'automation_id_token', 'class_token', 'automation_id',
                         'class_name', 'bounds', 'password', 'enabled', 'offscreen', 'patterns'}:
            raise PassiveInspectionError('validation_schema')
        if node['known_label'] not in (None, 'Apex Copier', 'Apex Trade Copier', 'Control Center', 'ON', 'OFF'):
            raise PassiveInspectionError('validation_schema')
        for key in ('password', 'enabled', 'offscreen'):
            if type(node[key]) is not bool:
                raise PassiveInspectionError('validation_schema')
        for key in ('name_token', 'automation_id_token', 'class_token'):
            value = node[key]
            if node['password']:
                if value is not None or node['known_label'] is not None:
                    raise PassiveInspectionError('validation_redaction')
            elif not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
                raise PassiveInspectionError('validation_redaction')
        for key in ('automation_id', 'class_name'):
            value = node[key]
            if node['password']:
                if value is not None:
                    raise PassiveInspectionError('validation_redaction')
            elif value is not None and (not isinstance(value, str) or not SAFE_IDENTIFIER.fullmatch(value)):
                raise PassiveInspectionError('validation_redaction')
        bounds = node['bounds']
        if (bounds is not None and
                (type(bounds) is not dict or set(bounds) != {'x', 'y', 'width', 'height'}
                or any(type(bounds[key]) not in (int, float) or not math.isfinite(bounds[key])
                       for key in bounds)
                or not -10000 <= bounds['x'] <= 10000 or not -10000 <= bounds['y'] <= 10000
                or not 1 <= bounds['width'] <= 10000 or not 1 <= bounds['height'] <= 10000)):
            raise PassiveInspectionError('validation_bounds')
        if not isinstance(node['control_type'], str) or not re.fullmatch(r'ControlType\.[A-Za-z]{1,40}', node['control_type']):
            raise PassiveInspectionError('validation_patterns')
        if (type(node['patterns']) is not list or len(node['patterns']) > 32 or
                any(not isinstance(p, str) or not re.fullmatch(r'[A-Za-z]{1,40}PatternIdentifiers\.Pattern', p)
                    for p in node['patterns'])):
            raise PassiveInspectionError('validation_patterns')
    return data


def require_private_pipe(fd: int = 1) -> None:
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
        raise RuntimeError('redirect discovery output to the private evidence collector pipe')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--process-id', type=int, required=True)
    parser.add_argument('--session-id', type=int, required=True)
    parser.add_argument('--start-ticks', required=True)
    parser.add_argument('--window-handle', type=int, required=True)
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('must run in the attended Windows interactive session')
    identity = (args.process_id, args.session_id, args.start_ticks, args.window_handle)
    # Only redacted machine-readable structure goes to a private parent pipe.
    # Refuse a terminal to discourage accidentally logging even that structure.
    require_private_pipe()
    data = validate(read_child(*identity), *identity)
    print(json.dumps(data, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError):
        raise SystemExit('passive inspection failed; no topology established') from None
