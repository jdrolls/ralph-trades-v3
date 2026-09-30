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
            'copier': copier, 'selected': selected}


class Bridge:
    def __init__(self, timeout_target=None, mutate=None):
        self.current = '1,2'
        self.items = [_item(1, True), _item(3, False), _item(5, False)]
        self.calls = []
        self.timeout_target = timeout_target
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
        if operation == 'select':
            if self.timeout_target == target and not self.did_timeout:
                self.did_timeout = True
                raise nav.NavigationError('native_step_timeout')
            self.current = target
        if operation == 'inspect':
            pass
        items = []
        for item in self.items:
            copy = dict(item)
            if self.rotate_tokens:
                copy['tab_token'] = f'{(int(copy["tab_token"], 16) + len(self.calls)):064x}'
            copy['selected'] = copy['runtime_id'] == self.current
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
    with pytest.raises(nav.recorder.inspector.PassiveInspectionError, match='action_timeout_unresolved'):
        nav.navigate(session, IDENTITY, [], bridge)
    assert bridge.calls == [('snapshot', ''), ('snapshot', ''), ('inspect', '1,2'),
                            ('snapshot', ''), ('select', '3,4'), ('snapshot', '')]
    assert all(operation != 'select' for operation, _ in bridge.calls[5:])
    assert bridge.current == '1,2'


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
    assert '$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$tabCondition)' not in source
    assert '$parent.FindAll([System.Windows.Automation.TreeScope]::Children,$tabCondition)' in source
    assert 'ExpectedMembershipDigest' in source
    assert "$instrumentText -ceq 'ES 12-26' -or $instrumentText -ceq 'ES DEC26'" in source
    assert "'NG OCT26'" not in source
    assert "'SimRalph-Test'" in source
    assert "'SimRalph-147'" in source
