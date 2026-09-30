"""Hermetic safety tests for bounded recorded copier tab navigation."""
from datetime import datetime, timezone
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ninjatrader-console'))
import collect_recorded_copier_view_navigation as nav
from record_computer_use import RecordingError

IDENTITY = (42, 3, '638900000000000000', 123)
PARENT = '8,9'
ROOT = '10,11'
MEMBERSHIP = 'a' * 64


class Session:
    def __init__(self):
        self.calls = []
        self._session = {'handle': type('Capture', (), {'is_alive': lambda _self: True})(),
                         'lease_generation': 5}
        self.lease = type('Lease', (), {'status': lambda _self: {'state': 'AGENT_OWNED',
                                                                  'generation': 5, 'rdp_latched': False}})()
        self.fail_safe = False
        self.fail_after_select = False

    def action(self, callback, *args, **kwargs):
        self.calls.append(args[1] if len(args) > 1 and args[1] in ('snapshot', 'select', 'inspect') else 'artifact')
        if self.fail_safe:
            raise RecordingError('lease lost')
        result = callback(*args, **kwargs)
        if self.fail_after_select and args and args[1] == 'select':
            self.fail_safe = True
        return result

    def _check(self):
        if self.fail_safe:
            raise RecordingError('lease lost')


def _item(index, selected, copier=True):
    return {'runtime_id': f'{index},{index+1}', 'tab_token': f'{index:064x}',
            'copier': copier, 'classification': 'proven_copier' if copier else 'unclassified',
            'class_name': 'TabItem', 'selected': selected}


class Bridge:
    def __init__(self, timeout_target=None, mutate=None, timeout_visible=False,
                 timeout_operation='select', unclassified_ids=(), materialize_on_select=True,
                 unsupported_ids=()):
        self.current = '1,2'
        self.items = [_item(1, True), _item(3, False), _item(5, False)]
        self.calls = []
        self.timeout_target = timeout_target
        self.timeout_visible = timeout_visible
        self.timeout_operation = timeout_operation
        self.unclassified_ids = set(unclassified_ids)
        self.materialize_on_select = materialize_on_select
        self.unsupported_ids = set(unsupported_ids)
        self.mutate = mutate
        self.did_timeout = False
        self.snapshot_count = 0
        self.rotate_tokens = False

    def __call__(self, identity, operation, *, parent='', target='', membership='', timeout=6):
        self.calls.append((operation, target))
        if operation == 'snapshot':
            self.snapshot_count += 1
            if self.mutate == 'membership' and self.snapshot_count == 2:
                self.items.append(_item(9, False))
                self.mutate = None
        if operation == self.timeout_operation:
            timeout_matches = (target == self.timeout_target if operation == 'select'
                               else (target or self.current) == self.timeout_target)
            if timeout_matches and not self.did_timeout:
                self.did_timeout = True
                if self.timeout_visible and operation == 'select':
                    self.current = target
                raise nav.NavigationError('native_step_timeout')
        if operation == 'select':
            self.current = target
            if self.materialize_on_select and target in self.unclassified_ids and target not in self.unsupported_ids:
                self.unclassified_ids.remove(target)
                for item in self.items:
                    if item['runtime_id'] == target:
                        item['copier'] = True
                        item['classification'] = 'proven_copier'
        if operation == 'inspect':
            pass
        items = []
        for item in self.items:
            copy = dict(item)
            if self.rotate_tokens:
                copy['tab_token'] = f'{(int(copy["tab_token"], 16) + len(self.calls)):064x}'
            copy['selected'] = copy['runtime_id'] == self.current
            if copy['runtime_id'] in self.unclassified_ids:
                copy['copier'] = False
                copy['classification'] = 'unclassified'
            items.append(copy)
        result = {'ok': True, 'operation': operation, 'process_id': identity[0],
                  'session_id': identity[1], 'start_ticks': identity[2],
                  'window_handle': identity[3], 'root_runtime_id': ROOT,
                  'parent_runtime_id': PARENT, 'membership_digest': MEMBERSHIP,
                  'members': items, 'selected_runtime_id': self.current,
                  'captured_at': datetime.now(timezone.utc).isoformat()}
        if operation == 'inspect':
            result.update(account_token='b'*64, instrument_token='c'*64,
                          reserved_source_match=True, reserved_follower_match=False,
                          reserved_instrument_match=True, filter_state='unknown',
                          addon_version='10.7.3', schema_header_tokens=[],
                          authoritative_topology=False, complete=False)
        return result


def test_visits_existing_members_and_restores_original_with_each_action_brokered():
    session = Session()
    bridge = Bridge()
    observations = []
    values = nav.navigate(session, IDENTITY, observations, bridge)
    assert [x['tab_digest'] for x in values] == [nav._digest_tab(x) for x in bridge.items]
    assert bridge.current == '1,2'
    assert bridge.calls.count(('select', '1,2')) == 1
    assert observations[-1]['restore_outcome'] == 'restored'
    assert observations[-1]['tab_inventory_count'] == 3
    assert observations[-1]['proven_copier_tab_count'] == 3
    assert observations[-1]['skipped_unclassified_tab_count'] == 0
    assert session.calls.count('select') == 3
    assert all(x['complete'] is False and x['authoritative_topology'] is False for x in observations[:-1])


def test_membership_pin_does_not_require_reusing_private_hmac_salts():
    session = Session()
    bridge = Bridge()
    bridge.rotate_tokens = True
    values = nav.navigate(session, IDENTITY, [], bridge)
    assert len(values) == 3
    assert bridge.current == '1,2'


def test_timeout_reconciliation_requires_requested_target_and_never_retries_or_restores():
    session = Session()
    bridge = Bridge(timeout_target='3,4')
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='native_step_timeout'):
        nav.navigate(session, IDENTITY, [], bridge)
    assert bridge.calls == [('snapshot', ''), ('snapshot', ''), ('inspect', '1,2'),
                            ('snapshot', ''), ('select', '3,4'), ('snapshot', '')]
    assert all(operation != 'select' for operation, _ in bridge.calls[5:])
    assert bridge.current == '1,2'



def test_timeout_visible_target_is_not_acknowledged_and_never_triggers_another_select_or_restore():
    session = Session()
    bridge = Bridge(timeout_target='3,4', timeout_visible=True)
    observations = []
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='native_step_timeout'):
        nav.navigate(session, IDENTITY, observations, bridge)
    assert bridge.current == '3,4'  # Reconciliation saw it, but it was not acknowledged.
    timeout_index = bridge.calls.index(('select', '3,4'))
    assert all(operation != 'select' for operation, _ in bridge.calls[timeout_index + 1:])
    assert observations[-1]['restore_outcome'] == 'unresolved'
    assert session._session['view_navigation_select_state'] == 'unknown_after_timeout'
    assert session._session['view_navigation_complete'] is False


def test_restoration_timeout_is_not_acknowledged_or_retried():
    session = Session()
    bridge = Bridge(timeout_target='1,2', timeout_visible=True)
    observations = []
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='native_step_timeout'):
        nav.navigate(session, IDENTITY, observations, bridge)
    assert bridge.current == '1,2'  # Visible after timeout is still unacknowledged.
    timeout_index = len(bridge.calls) - 1
    assert bridge.calls[timeout_index] == ('select', '1,2')
    assert not any(operation in ('select', 'inspect') for operation, _ in bridge.calls[timeout_index + 1:])
    assert observations[-1]['restore_outcome'] == 'unresolved'


def test_inspect_timeout_is_sticky_and_suppresses_restoration():
    session = Session()
    bridge = Bridge(timeout_target='3,4', timeout_operation='inspect')
    observations = []
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='native_step_timeout'):
        nav.navigate(session, IDENTITY, observations, bridge)
    assert bridge.current == '3,4'
    assert not any(operation == 'select' for operation, _ in bridge.calls[bridge.calls.index(('inspect', '3,4')) + 1:])
    assert observations[-1]['restore_outcome'] == 'unresolved'


def test_all_tabitems_are_inventoried_and_realized_content_is_reclassified_after_selection():
    session = Session()
    bridge = Bridge(unclassified_ids={'3,4', '5,6'})
    # Add further TabItems to model the fresh host inventory while their views remain unrealized.
    bridge.items.extend(_item(index, False, copier=False) for index in range(7, 17, 2))
    bridge.unclassified_ids.update(item['runtime_id'] for item in bridge.items[1:])
    observations = []
    visited = nav.navigate(session, IDENTITY, observations, bridge)
    assert len(visited) == 8
    assert bridge.current == '1,2'
    assert sum(operation == 'select' for operation, _ in bridge.calls) == 8
    assert observations[-1]['tab_inventory_count'] == 8
    assert observations[-1]['proven_copier_tab_count'] == 8
    assert observations[-1]['skipped_unclassified_tab_count'] == 0
    assert session._session['view_navigation_tab_inventory_count'] == 8
    assert session._session['view_navigation_proven_copier_tab_count'] == 8
    assert session._session['view_navigation_skipped_unclassified_tab_count'] == 0


def test_non_copier_sibling_stops_scan_and_restores_only_while_custody_is_valid():
    session = Session()
    bridge = Bridge(unclassified_ids={'3,4'}, materialize_on_select=False,
                    unsupported_ids={'3,4'})
    observations = []
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='selected_content_unsupported'):
        nav.navigate(session, IDENTITY, observations, bridge)
    assert bridge.calls[-1] == ('select', '1,2')
    assert bridge.current == '1,2'
    assert [op for op, _ in bridge.calls].count('select') == 2
    assert observations[-1]['restore_outcome'] == 'restored'
    assert observations[-1]['skipped_unclassified_tab_count'] == 2


def test_non_copier_sibling_is_not_restored_after_custody_loss():
    session = Session()
    bridge = Bridge(unclassified_ids={'3,4'}, materialize_on_select=False,
                    unsupported_ids={'3,4'})
    session.fail_after_select = True
    observations = []
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError):
        nav.navigate(session, IDENTITY, observations, bridge)
    assert bridge.current == '3,4'
    assert [op for op, _ in bridge.calls].count('select') == 1
    assert observations[-1]['restore_outcome'] != 'restored'
    assert session._session['view_navigation_complete'] is False


def test_windows_bridge_checks_enabled_root_and_owned_modal_before_each_select():
    source = nav.CHILD.read_text()
    gate = source.index('function Assert-SelectionAllowed')
    select = source.index('.Select()')
    assert gate < select
    before = source[gate:select]
    assert '$liveRoot.Current.IsEnabled' in before
    assert '[System.Windows.Automation.WindowPattern]::Pattern' in before
    assert 'owned_modal_window' in before
    assert "Current.Name -cne 'ApexCopierv10.7.3'" in source
    assert 'Assert-UnderPinnedRoot $parent' in source
    assert 'parent_missing_or_ambiguous' in source
    assert source.rindex('Assert-SelectionAllowed', 0, select) < select
    assert 'CloseMainWindow' not in source and '.Close()' not in source and 'SendKeys' not in source


def test_changed_membership_blocks_selection_and_keeps_original_view():
    session = Session()
    bridge = Bridge(mutate='membership')
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='membership_changed'):
        nav.navigate(session, IDENTITY, [], bridge)
    assert not any(operation == 'select' for operation, _ in bridge.calls)
    assert bridge.current == '1,2'


def test_lease_loss_suppresses_restore():
    session = Session()
    bridge = Bridge()
    session.fail_after_select = True
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError):
        nav.navigate(session, IDENTITY, [], bridge)
    assert [operation for operation, _ in bridge.calls].count('select') == 1


def test_manifest_is_exact_and_includes_only_reviewed_navigation_sources():
    assert nav.EXTRA_SOURCE_FILES == nav.recorder.VIEW_NAVIGATION_SOURCE_FILES
    assert nav.EXTRA_SOURCE_FILES[-2:] == (
        'ninjatrader-console/collect_recorded_copier_view_navigation.py',
        'ninjatrader-provisioning/Inspect-RalphCopierViewNavigation.ps1')
    preflight = nav.recorder.PREFLIGHT.read_text()
    assert '[switch]$ViewNavigation' in preflight
    assert "collect_recorded_copier_view_navigation.py" in preflight
    assert "Inspect-RalphCopierViewNavigation.ps1" in preflight


def test_native_preflight_uses_fixed_view_navigation_manifest(monkeypatch):
    from types import SimpleNamespace
    calls = []
    monkeypatch.setattr(nav.recorder, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(nav.recorder, 'SCRIPTS', nav.recorder.CODE)
    monkeypatch.setattr(nav.recorder, 'assert_protected_root', lambda _root: calls.append('root'))
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=b'{"console_and_acl_verified":true}')
    monkeypatch.setattr(nav.recorder.subprocess, 'run', run)
    nav.recorder.native_preflight(IDENTITY, scoped=True, view_navigation=True)
    argv, kwargs = calls[0]
    assert argv[5] == str(nav.recorder.PREFLIGHT)
    assert argv[-2:] == ['-Scoped', '-ViewNavigation']
    assert kwargs['timeout'] == 5 and kwargs['stdin'] == nav.recorder.subprocess.DEVNULL
    assert calls[-1] == 'root'
    with pytest.raises(RecordingError):
        nav.recorder.native_preflight(IDENTITY, view_navigation=True)


def test_power_shell_bridge_contains_no_value_mutators_or_generic_dispatch():
    source = nav.CHILD.read_text()
    for forbidden in ('InvokePattern', '.Invoke()', 'SetValue(', 'Toggle()', 'Scroll(',
                      'mouse_event', 'SendKeys', 'SetCursorPos', 'Start-Process', 'Invoke-Expression'):
        assert forbidden not in source
    assert '.Select()' in source
    assert 'if ($ParentRuntimeId) {' in source
    assert '$root.Current.Name -cne \'ApexCopierv10.7.3\'' in source
    assert '$parent.FindAll([System.Windows.Automation.TreeScope]::Children,$tabCondition)' in source
    assert 'ExpectedMembershipDigest' in source
    assert "$instrumentText -ceq 'ES 12-26' -or $instrumentText -ceq 'ES DEC26'" in source
    assert "'NG OCT26'" not in source
    assert "'SimRalph-Test'" in source
    assert "'SimRalph-147'" in source
