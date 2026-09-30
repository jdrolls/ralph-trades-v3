"""Hermetic tests for fixed, read-only NinjaTrader error observation."""
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import re
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS / 'ninjatrader-console'))
sys.path.insert(0, str(SCRIPTS))
import collect_copier_structure as recorder
import collect_known_nt_error as collector
import inspect_known_nt_error as observer

IDENTITY = (42, 3, '638900000000000000', 123)
WINDOW_CANDIDATE = 57083020
TOKEN = 'a' * 64


def _window(kind, **changes):
    value = {
        'window_kind': kind, 'is_passed_window': False, 'is_scope_root': False,
        'is_visible': True, 'window_enabled': True, 'window_metadata_available': True,
        'window_token': TOKEN, 'title_is_fixed_error': kind == 'error',
        'modal_status': 'unavailable', 'owner_chain_proven': False,
        'button_probe_status': 'not_applicable', 'ok_button_present': False,
        'ok_button_enabled': False, 'classification': 'unknown',
        'account_token': None, 'message_token': None,
    }
    value.update(changes)
    return value


def _observation(windows=None, *, passed_kind='error', passed_scope=False,
                 scope_kind='apex_copier_v10_7_3', scope_verified=True, title_form=None):
    windows = list(windows if windows is not None else [])
    if not windows:
        apex = _window('apex_copier_v10_7_3', is_scope_root=scope_verified)
        error = _window('error', is_passed_window=True, modal_status='unavailable',
                        button_probe_status='inspected', ok_button_present=True,
                        ok_button_enabled=True,
                        classification='known_administrators_only_order_error',
                        account_token=TOKEN, message_token='b' * 64)
        windows = [apex, error] if scope_verified else [error]
    root_status = 'verified' if passed_scope else 'unsupported'
    if root_status != 'verified' and scope_kind == 'ambiguous':
        root_status = 'ambiguous'
    passed = next(w for w in windows if w['is_passed_window'])
    root = next((w for w in windows if w['is_scope_root']), None)
    if title_form is None:
        title_form = ('compact' if scope_kind == 'apex_copier_v10_7_3' else
                      'control_center' if scope_kind == 'control_center' else
                      'ambiguous' if scope_kind == 'ambiguous' else 'none')
    return {
        'version': 1, 'status': 'bounded_read_only_inspection', 'authoritative': False,
        'complete': False, 'process_id': IDENTITY[0], 'session_id': IDENTITY[1],
        'process_start_ticks': IDENTITY[2], 'window_handle': IDENTITY[3],
        'root_kind': passed_kind, 'root_status': root_status,
        'scope_root_kind': scope_kind, 'scope_root_verified': scope_verified,
        'root_is_verified': passed_scope,
        'scope_root_hwnd': 456 if scope_verified else None,
        'scope_root_title_kind': scope_kind,
        'scope_root_title_form': title_form,
        'root_enabled': passed['window_enabled'], 'window_count': len(windows),
        'windows': windows, 'candidate_metadata': None,
        'captured_at': datetime.now(timezone.utc).isoformat(),
    }


def _candidate(**changes):
    value = {
        'window_handle': WINDOW_CANDIDATE, 'native_visible': True,
        'native_process_matches': True, 'native_owner_present': False,
        'native_owner_same_process': False, 'uia_metadata_available': True,
        'uia_process_matches': True, 'uia_window_type_matches': True,
        'uia_hwnd_matches': True, 'uia_name_empty': False, 'uia_name_length': 17,
        'native_title_length': 17,
        'native_title_form': 'compact', 'native_title_boundary': 'end',
        'uia_name_title_form': 'compact', 'uia_name_title_boundary': 'end',
        'native_class_kind': 'apex_copier_window', 'native_class_token': None,
        'uia_class_kind': 'apex_copier_window', 'uia_class_token': None,
        'apex_copier_tab_count': 1, 'apex_copier_tab_with_owning_tab_item_count': 1,
        'compact_title_text_match_count': 1, 'spaced_title_text_match_count': 0,
        'traversed_node_count': 16,
        'tree_probe_status': 'complete', 'tree_failure': 'none',
        'tree_counts_scope': 'complete_tree',
    }
    value.update(changes)
    return value


def _error(**changes):
    defaults = dict(button_probe_status='inspected', ok_button_present=True,
                    ok_button_enabled=True,
                    classification='known_administrators_only_order_error',
                    account_token=TOKEN, message_token='b' * 64)
    defaults.update(changes)
    return _window('error', **defaults)


def test_exact_known_message_shape_and_bounded_near_miss_rejection():
    assert observer.classify_known_message(
        'SimRalph-147, Order can be placed by administrators only') == (
            'known_administrators_only_order_error', 'SimRalph-147')
    assert observer.classify_known_message(
        'SimRalph-147, Order can be placed by administrators only\r\naffected Order: Buy 2 Market') == (
            'known_administrators_only_order_error', 'SimRalph-147')
    near_misses = (
        'SimRalph-147, order can be placed by administrators only',
        'SimRalph-147, Order can be placed by administrators only\naffected Order: Buy 2 Market',
        'SimRalph-147, Order can be placed by administrators only\r\naffected Order: Sell 2 Market',
        'SimRalph-147, Order can be placed by administrators only extra',
        'SimRalph-147, Order can be placed by administrators only\r\n\r\naffected Order: Buy 2 Market',
        'SimRalph-147, Order can be placed by administrators only\r\naffected Order: Buy 2 Market\r\nprivate suffix',
        ' SimRalph-147, Order can be placed by administrators only',
    )
    for message in near_misses:
        assert observer.classify_known_message(message) == ('unknown', None)


@pytest.mark.parametrize(('stderr', 'returncode', 'stdout', 'expected'), [
    (b'known_nt_error_inspection_failed:candidate_tree', 1, b'', 'child_stage_candidate_tree'),
    (b'known_nt_error_inspection_failed:candidate_parent', 1, b'', 'child_stage_candidate_parent'),
    (b'private account text', 1, b'', 'child_failure'),
    (b'known_nt_error_inspection_failed:private', 1, b'', 'child_failure'),
    (b'known_nt_error_inspection_failed:candidate_tree\n', 1, b'', 'child_failure'),
    (b' known_nt_error_inspection_failed:candidate_tree', 1, b'', 'child_failure'),
    (b'known_nt_error_inspection_failed:candidate_tree ', 1, b'', 'child_failure'),
    (b'known_nt_error_inspection_failed:candidate_tree\xff', 1, b'', 'child_failure'),
    (b'known_nt_error_inspection_failed:candidate_tree:private', 1, b'', 'child_failure'),
    (b'known_nt_error_inspection_failed:candidate_tree', 1, b'unexpected stdout', 'child_failure'),
    (b'known_nt_error_inspection_failed:candidate_tree', 0, b'', 'child_failure'),
])
def test_child_failure_stage_accepts_only_exact_fixed_ascii_stderr(monkeypatch, stderr, returncode, stdout, expected):
    class Child:
        def __init__(self):
            self.stdout = BytesIO(stdout)
            self.stderr = BytesIO(stderr)
            self.returncode = returncode
        def wait(self, timeout=None):
            return self.returncode
        def kill(self):
            pass

    monkeypatch.setattr(observer.subprocess, 'Popen', lambda *args, **kwargs: Child())
    with pytest.raises(observer.KnownErrorInspectionError) as caught:
        observer.read_child(*IDENTITY)
    assert caught.value.code == expected
    assert stderr.decode('utf-8', 'replace') not in str(caught.value)


def test_child_failure_stage_map_is_closed_and_recorder_preserves_only_fixed_codes():
    from inspect_copier_structure import PassiveInspectionError
    expected_stages = {
        'initial_identity', 'window_inventory', 'error_inspection', 'candidate_native_identity',
        'candidate_uia_identity', 'candidate_title_read', 'candidate_class_read', 'candidate_tree',
        'candidate_tree_text_bound', 'candidate_parent', 'final_identity', 'output',
    }
    assert observer.FAILURE_STAGE_CODES
    assert {token.rsplit(b':', 1)[1].decode('ascii') for token in observer.FAILURE_STAGE_CODES} == expected_stages
    assert all(value.startswith('child_stage_') for value in observer.FAILURE_STAGE_CODES.values())
    assert len(set(observer.FAILURE_STAGE_CODES.values())) == len(observer.FAILURE_STAGE_CODES)
    for code in observer.FAILURE_STAGE_CODES.values():
        assert PassiveInspectionError(code).code == code
    assert PassiveInspectionError('child_stage_private_text').code == 'child_failure'


def test_powershell_failure_output_uses_only_fixed_stage_enums():
    source = observer.CHILD.read_text()
    stages = ('initial_identity', 'window_inventory', 'error_inspection',
              'candidate_native_identity', 'candidate_uia_identity', 'candidate_title_read',
              'candidate_class_read', 'candidate_tree', 'candidate_tree_text_bound',
              'candidate_parent', 'final_identity', 'output')
    catch = source.split('} catch {')[-1]
    for stage in stages:
        assert f"'{stage}'" in catch
        assert f"$failureStage='{stage}'" in source
    assert "known_nt_error_inspection_failed:' + $failureStage" in catch
    assert '$_.Exception' not in catch and '$_.ToString()' not in catch


def test_error_passed_as_bootstrap_root_keeps_modal_even_if_apex_scope_is_resolved():
    value = _observation()
    raw = json.dumps(value, separators=(',', ':')).encode()
    parsed = observer.validate(raw, *IDENTITY)
    assert parsed['root_kind'] == 'error'
    assert parsed['root_status'] == 'unsupported' and not parsed['root_is_verified']
    assert parsed['scope_root_verified'] and parsed['scope_root_kind'] == 'apex_copier_v10_7_3'
    assert any(w['window_kind'] == 'error' and w['classification'] ==
               'known_administrators_only_order_error' for w in parsed['windows'])
    assert 'SimRalph-147' not in raw.decode()
    assert not ({'message', 'account', 'class_name', 'class_id', 'runtime_id', 'hwnd'} &
                set(parsed['windows'][0]))


def test_candidate_metadata_is_bound_to_requested_native_handle_and_redacted():
    value = _observation()
    value['candidate_metadata'] = _candidate()
    raw = json.dumps(value, separators=(',', ':')).encode()
    parsed = observer.validate(raw, *IDENTITY, WINDOW_CANDIDATE)
    candidate = parsed['candidate_metadata']
    assert candidate['window_handle'] == WINDOW_CANDIDATE
    assert candidate['native_process_matches'] and candidate['uia_hwnd_matches']
    assert candidate['uia_name_length'] == 17 and not candidate['uia_name_empty']
    assert candidate['apex_copier_tab_count'] == candidate['apex_copier_tab_with_owning_tab_item_count'] == 1
    assert 'ApexCopierv10.7.3' not in raw.decode()
    assert not ({'title', 'name', 'class_name', 'class', 'runtime_id', 'account'} & set(candidate))


def test_candidate_tree_prefix_counts_are_explicitly_not_complete_tree_totals():
    value = _observation()
    value['candidate_metadata'] = _candidate(
        tree_probe_status='bounded_prefix', tree_failure='node_bound',
        tree_counts_scope='processed_prefix', traversed_node_count=16,
        apex_copier_tab_count=1, apex_copier_tab_with_owning_tab_item_count=1)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)
    tree = parsed['candidate_metadata']
    assert tree['tree_counts_scope'] == 'processed_prefix'
    assert tree['tree_probe_status'] == 'bounded_prefix'


def test_candidate_tree_prefix_can_report_zero_fully_processed_nodes():
    value = _observation()
    value['candidate_metadata'] = _candidate(
        tree_probe_status='bounded_prefix', tree_failure='time_bound',
        tree_counts_scope='processed_prefix', traversed_node_count=0,
        apex_copier_tab_count=0, apex_copier_tab_with_owning_tab_item_count=0,
        compact_title_text_match_count=0, spaced_title_text_match_count=0)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)
    assert parsed['candidate_metadata']['traversed_node_count'] == 0


def test_candidate_tree_unavailable_clears_every_tree_count():
    value = _observation()
    value['candidate_metadata'] = _candidate(
        tree_probe_status='unavailable', tree_failure='repeated_runtime_id',
        tree_counts_scope='none', apex_copier_tab_count=None,
        apex_copier_tab_with_owning_tab_item_count=None,
        compact_title_text_match_count=None, spaced_title_text_match_count=None,
        traversed_node_count=None)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)
    assert parsed['candidate_metadata']['tree_failure'] == 'repeated_runtime_id'


@pytest.mark.parametrize('change', [
    {'tree_probe_status': 'bounded_prefix', 'tree_failure': 'none', 'tree_counts_scope': 'processed_prefix'},
    {'tree_probe_status': 'complete', 'tree_failure': 'private exception', 'tree_counts_scope': 'complete_tree'},
    {'tree_probe_status': 'unavailable', 'tree_failure': 'provider_error', 'tree_counts_scope': 'none',
     'apex_copier_tab_count': None, 'apex_copier_tab_with_owning_tab_item_count': None,
     'compact_title_text_match_count': None, 'spaced_title_text_match_count': None},
    {'tree_probe_status': 'unavailable', 'tree_failure': 'raw provider error', 'tree_counts_scope': 'none',
     'apex_copier_tab_count': None, 'apex_copier_tab_with_owning_tab_item_count': None,
     'compact_title_text_match_count': None, 'spaced_title_text_match_count': None,
     'traversed_node_count': None},
])
def test_candidate_tree_status_failure_and_count_consistency_is_fail_closed(change):
    value = _observation()
    value['candidate_metadata'] = _candidate(**change)
    with pytest.raises(observer.KnownErrorInspectionError, match='candidate_schema'):
        observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)


def test_unknown_candidate_classes_are_hmac_tokens_not_raw_names():
    value = _observation()
    value['candidate_metadata'] = _candidate(
        native_class_kind='other', native_class_token=TOKEN,
        uia_class_kind='other', uia_class_token='b' * 64)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)
    assert parsed['candidate_metadata']['native_class_kind'] == 'other'
    assert parsed['candidate_metadata']['uia_class_kind'] == 'other'


@pytest.mark.parametrize(('form', 'boundary', 'length'), [
    ('compact', 'end', 17), ('compact', 'space', 18),
    ('spaced', 'end', 19), ('spaced', 'space_dash_space', 22),
    ('spaced', 'space_open_parenthesis', 21), ('spaced', 'other', 20),
    ('spaced', 'space', 48),
    ('none', 'not_applicable', 48),
])
def test_candidate_title_form_boundary_length_relationships(form, boundary, length):
    value = _observation()
    value['candidate_metadata'] = _candidate(
        uia_name_title_form=form, uia_name_title_boundary=boundary,
        uia_name_length=length, uia_name_empty=False)
    value['candidate_metadata']['native_title_length'] = length
    value['candidate_metadata']['native_title_form'] = form
    value['candidate_metadata']['native_title_boundary'] = boundary
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)
    assert parsed['candidate_metadata']['uia_name_title_form'] == form
    assert parsed['candidate_metadata']['uia_name_title_boundary'] == boundary


@pytest.mark.parametrize(('form', 'boundary', 'length'), [
    ('compact', 'end', 18), ('spaced', 'end', 20),
    ('compact', 'space', 17), ('spaced', 'space_dash_space', 19),
    ('other', 'space', 48), ('none', 'end', 48),
    ('spaced', 'not_applicable', 48), ('compact', 'private suffix text', 18),
])
def test_candidate_title_form_boundary_length_mismatches_rejected(form, boundary, length):
    value = _observation()
    candidate = _candidate(uia_name_title_form=form, uia_name_title_boundary=boundary,
                           uia_name_length=length, uia_name_empty=False)
    candidate.update(native_title_form=form, native_title_boundary=boundary,
                     native_title_length=length)
    value['candidate_metadata'] = candidate
    with pytest.raises(observer.KnownErrorInspectionError, match='candidate_schema'):
        observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)


def test_candidate_title_suffix_and_raw_match_fields_are_rejected():
    value = _observation()
    value['candidate_metadata'] = _candidate(native_title_suffix='acct-123',
                                             uia_name_match='Apex Copier v10.7.3 account')
    with pytest.raises(observer.KnownErrorInspectionError, match='candidate_schema'):
        observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)


@pytest.mark.parametrize('candidate_handle', [0, -1, 0x100000000, True, '57083020'])
def test_candidate_command_rejects_nonexact_or_out_of_range_handles(candidate_handle):
    with pytest.raises(observer.KnownErrorInspectionError, match='candidate_identity'):
        observer.command(*IDENTITY, candidate_handle)


@pytest.mark.parametrize('change', [
    {'window_handle': WINDOW_CANDIDATE + 1},
    {'native_visible': False},
    {'native_process_matches': False},
    {'uia_process_matches': False},
    {'uia_window_type_matches': False},
    {'uia_hwnd_matches': False},
    {'uia_name_empty': True},
    {'uia_name_length': -1},
    {'uia_name_title_form': ['compact']},
    {'native_title_boundary': ['end']},
    {'apex_copier_tab_with_owning_tab_item_count': 2},
    {'compact_title_text_match_count': 17, 'traversed_node_count': 16},
    {'native_title_form': 'ApexCopierv10.7.3'},
    {'native_class_kind': 'ApexCopierWindow'},
    {'native_class_kind': 'other', 'native_class_token': 'raw class'},
    {'uia_class_kind': 'other', 'uia_class_token': None},
])
def test_candidate_schema_rejects_mismatched_identity_unbounded_counts_and_raw_names(change):
    value = _observation()
    value['candidate_metadata'] = _candidate(**change)
    with pytest.raises(observer.KnownErrorInspectionError):
        observer.validate(json.dumps(value).encode(), *IDENTITY, WINDOW_CANDIDATE)


def test_candidate_metadata_is_required_only_when_exact_candidate_was_requested():
    with pytest.raises(observer.KnownErrorInspectionError, match='candidate_schema'):
        observer.validate(json.dumps(_observation()).encode(), *IDENTITY, WINDOW_CANDIDATE)
    value = _observation(); value['candidate_metadata'] = _candidate()
    with pytest.raises(observer.KnownErrorInspectionError, match='candidate_schema'):
        observer.validate(json.dumps(value).encode(), *IDENTITY)


def test_recorded_inspector_forwards_candidate_handle_and_validates_fresh_payload(monkeypatch):
    value = _observation()
    value['candidate_metadata'] = _candidate()
    calls = []
    monkeypatch.setattr(observer, 'read_child', lambda *identity, candidate_window_handle=None: (
        calls.append((identity, candidate_window_handle)) or json.dumps(value).encode()))
    payload = collector.inspect(IDENTITY, WINDOW_CANDIDATE)
    assert calls == [(IDENTITY, WINDOW_CANDIDATE)]
    parsed = json.loads(payload)
    assert parsed['candidate_metadata']['window_handle'] == WINDOW_CANDIDATE


def test_apex_bootstrap_can_be_verified_without_suppressing_error_candidate():
    apex = _window('apex_copier_v10_7_3', is_passed_window=True, is_scope_root=True)
    err = _error(modal_status='modal', owner_chain_proven=True)
    value = _observation([apex, err], passed_kind='apex_copier_v10_7_3', passed_scope=True)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY)
    assert parsed['root_is_verified'] and parsed['windows'][1]['owner_chain_proven']


@pytest.mark.parametrize(('title', 'form'), [
    ('ApexCopierv10.7.3', 'compact'),
    ('Apex Copier v10.7.3', 'spaced'),
])
def test_resolved_apex_root_emits_only_fixed_exact_title_form(title, form):
    assert title in {'ApexCopierv10.7.3', 'Apex Copier v10.7.3'}
    value = _observation(title_form=form)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY)
    assert parsed['scope_root_title_form'] == form


def test_unproven_nonmodal_error_candidate_is_preserved_as_diagnostic():
    value = _observation([_window('apex_copier_v10_7_3', is_scope_root=True),
                          _error(is_passed_window=True, modal_status='nonmodal', owner_chain_proven=False)])
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY)
    assert parsed['windows'][1]['modal_status'] == 'nonmodal'
    assert not parsed['windows'][1]['owner_chain_proven']


def test_unsupported_root_without_resolved_scope_still_reports_all_visible_candidates():
    value = _observation([_error(is_passed_window=True, modal_status='unavailable')],
                         passed_kind='error', scope_kind='none', scope_verified=False)
    parsed = observer.validate(json.dumps(value).encode(), *IDENTITY)
    assert parsed['root_status'] == 'unsupported'
    assert parsed['scope_root_hwnd'] is None
    assert parsed['windows'][0]['window_kind'] == 'error'


@pytest.mark.parametrize('mutate', [
    lambda v: v.update(process_id=43),
    lambda v: v.update(complete=True),
    lambda v: v.update(root_is_verified=True),
    lambda v: v.update(scope_root_hwnd='456'),
    lambda v: v.update(scope_root_title_form='Apex Copier v10.7.3'),
    lambda v: v['windows'][0].update(window_token='raw title'),
    lambda v: v['windows'][1].update(account_token=None),
    lambda v: v['windows'][1].update(is_visible=False),
    lambda v: v['windows'][1].update(window_kind='Error'),
    lambda v: v['windows'].pop(),
])
def test_schema_rejects_identity_authority_raw_or_incomplete_evidence(mutate):
    value = _observation()
    mutate(value)
    with pytest.raises(observer.KnownErrorInspectionError):
        observer.validate(json.dumps(value).encode(), *IDENTITY)


def test_fixed_preflight_manifest_contains_exact_observer_sources():
    assert collector.EXTRA_SOURCE_FILES == recorder.ERROR_INSPECTION_SOURCE_FILES
    assert collector.EXTRA_SOURCE_FILES == (
        'inspect_known_nt_error.py',
        'ninjatrader-provisioning/Inspect-RalphKnownNtError.ps1',
        'ninjatrader-console/collect_known_nt_error.py',
    )
    preflight = recorder.PREFLIGHT.read_text()
    for name in collector.EXTRA_SOURCE_FILES:
        assert name.replace('/', '\\') in preflight
    assert '[switch]$ErrorInspection' in preflight
    assert 'mutually_exclusive_manifest_modes' in preflight
    command = observer.command(*IDENTITY)
    assert command[5] == str(observer.CHILD)
    assert command[-8:] == ['-ExpectedProcessId', '42', '-ExpectedSessionId', '3',
                            '-ExpectedStartTicks', IDENTITY[2], '-WindowHandle', '123']
    assert 'Operation' not in command and 'Message' not in command and 'Path' not in command
    candidate_command = observer.command(*IDENTITY, WINDOW_CANDIDATE)
    assert candidate_command[-6:] == ['-ExpectedStartTicks', IDENTITY[2], '-WindowHandle', '123',
                                      '-CandidateWindowHandle', str(WINDOW_CANDIDATE)]


def test_collector_uses_mandatory_recorder_and_fixed_diagnostic_artifact(monkeypatch):
    calls = []
    monkeypatch.setattr(recorder, 'collect', lambda identity, **kwargs: (
        calls.append((identity, kwargs)) or {
            'verdict': 'recorded_diagnostic_sample', 'authoritative_topology': False,
            'evidence_hmac_sha256': TOKEN}))
    result = collector.collect(IDENTITY, inspect_fn=lambda _: b'ignored')
    identity, options = calls[0]
    assert identity == IDENTITY
    assert options['result_kind'] == 'known_error_inspection'
    assert options['coverage'] == 'bounded_owned_modal_inspection'
    assert options['extra_source_files'] == collector.EXTRA_SOURCE_FILES
    assert options['artifact_name'] == 'known-nt-error.json'
    assert options['inspect_fn'] is not None and 'focus_fn' not in options
    assert result['authoritative'] is False and result['complete'] is False


def test_candidate_collection_records_exact_target_with_fixed_artifact(monkeypatch):
    calls = []
    monkeypatch.setattr(recorder, 'collect', lambda identity, **kwargs: (
        calls.append((identity, kwargs)) or {
            'verdict': 'recorded_diagnostic_sample', 'authoritative_topology': False,
            'evidence_hmac_sha256': TOKEN}))
    result = collector.collect(IDENTITY, candidate_window_handle=WINDOW_CANDIDATE,
                               inspect_fn=lambda _: b'ignored')
    identity, options = calls[0]
    assert identity == IDENTITY
    assert options['result_kind'] == 'known_error_candidate_metadata'
    assert options['coverage'] == 'bounded_candidate_window_metadata'
    assert options['candidate_window_handle'] == WINDOW_CANDIDATE
    assert options['artifact_name'] == 'known-window-candidate.json'
    assert result['verdict'] == 'recorded_candidate_window_metadata'
    assert result['authoritative'] is False and result['complete'] is False


def test_base_recorder_requires_candidate_identity_and_fixed_candidate_artifact_pairing():
    with pytest.raises(recorder.RecordingError, match='candidate window identity is required'):
        recorder.collect(IDENTITY, result_kind='known_error_candidate_metadata')
    with pytest.raises(recorder.RecordingError, match='candidate window identity is not a reviewed fixed target'):
        recorder.collect(IDENTITY, result_kind='known_error_candidate_metadata',
                         candidate_window_handle=WINDOW_CANDIDATE, artifact_name='known-nt-error.json')
    with pytest.raises(recorder.RecordingError, match='candidate artifact requires candidate metadata result'):
        recorder.collect(IDENTITY, artifact_name='known-window-candidate.json')


def test_error_preflight_selects_only_its_exact_manifest(monkeypatch):
    from types import SimpleNamespace
    calls = []
    monkeypatch.setattr(recorder, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(recorder, 'SCRIPTS', recorder.CODE)
    monkeypatch.setattr(recorder, 'assert_protected_root', lambda _root: calls.append('protected_root'))
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=b'{"console_and_acl_verified":true}')
    monkeypatch.setattr(recorder.subprocess, 'run', run)
    recorder.native_preflight(IDENTITY, error_inspection=True)
    argv, kwargs = calls[0]
    assert argv[5] == str(recorder.PREFLIGHT)
    assert argv[-1] == '-ErrorInspection' and '-Scoped' not in argv
    assert kwargs['timeout'] == 5 and kwargs['stdin'] == recorder.subprocess.DEVNULL
    assert calls[-1] == 'protected_root'
    with pytest.raises(recorder.RecordingError, match='mutually exclusive'):
        recorder.native_preflight(IDENTITY, scoped=True, error_inspection=True)
    with pytest.raises(recorder.RecordingError, match='mutually exclusive'):
        recorder.native_preflight(IDENTITY, scoped=True, view_navigation=True, error_inspection=True)


def test_fixed_powershell_observer_is_read_only_and_resolves_known_roots():
    source = observer.CHILD.read_text()
    for forbidden in ('.Invoke()', 'InvokePattern', '.Select()', '.SetFocus()', 'SetValue(',
                      'Toggle()', 'Scroll(', 'SendKeys', 'SetCursorPos', 'mouse_event',
                      'CloseMainWindow', '.Close()', 'Set-Acl', 'Set-Content',
                      'class_id', 'ClassId'):
        assert forbidden not in source
    assert 'EnumWindows' in source and 'Handles.Count >= 256' in source
    assert 'WindowPattern]::Pattern).Current.IsModal' in source
    assert 'GW_OWNER' in source
    assert "'ApexCopierv10.7.3'" in source and "'Apex Copier v10.7.3'" in source
    assert "($title -ceq 'Error')" in source
    assert "-ceq 'OK'" in source
    assert 'scope_root_hwnd' in source and 'scope_root_title_kind' in source
    assert 'scope_root_title_form' in source
    assert 'known_administrators_only_order_error' in source
    assert "affected Order: Buy 2 Market" in source
    assert 'MainWindowHandle' not in source
    assert 'evidence-hmac.key' not in source
    assert 'RandomNumberGenerator' in source and 'app-ui-unknown-v1:' in source
    assert re.search(r'(?im)^\s*\[uint32\]\$pid\s*=', source) is None
    assert '[uint32]$windowProcessId=0' in source
    assert 'RuntimeIdKey' in source and 'repeated_runtime_id' in source
    assert '$nodes + $queue.Count + 1' in source
    assert '$queue.Enqueue($child)' in source
    before_enqueue = source.split('$queue.Enqueue($child)', 1)[0].rsplit('$child=$walker.GetFirstChild($node)', 1)[-1]
    assert 'repeated_runtime_id' in before_enqueue and 'control_bound' in before_enqueue
    assert '$siblingCount -gt 256' in before_enqueue


def test_candidate_observation_uses_fixed_native_uia_checks_and_redacted_counts():
    source = observer.CHILD.read_text()
    assert '[Parameter(Mandatory=$false)]' in source and '$CandidateWindowHandle' in source
    assert 'GetWindowThreadProcessId' in source and 'IsWindowVisible' in source
    assert 'GetWindowTextLength' in source and 'GetWindowText(' in source
    assert 'GetClassName(' in source
    assert '(Read-NativeTitle $candidateRecord.hwnd) -cne' not in source
    assert '$freshNativeTitle.form -cne $candidateMetadata.native_title_form' in source
    assert '$freshNativeTitle.boundary -cne $candidateMetadata.native_title_boundary' in source
    assert "'ApexCopierWindow'" in source and "'ControlCenter'" in source
    assert "'ApexCopierTab'" in source and "'Apex Copier v10.7.3'" in source
    assert 'uia_name_length=' in source and 'apex_copier_tab_with_owning_tab_item_count=' in source
    assert 'compact_title_text_match_count=' in source and 'spaced_title_text_match_count=' in source
    assert 'candidate_changed' in source and 'candidate_repeated_runtime_id' in source
    assert 'candidate_repeated_ancestor' in source and 'candidate_parent_bound' in source
    assert "$candidateStarted.Elapsed.TotalSeconds -ge 2.5" in source
    assert "$candidateTreeStatus='bounded_prefix'" in source
    assert "$candidateTreeCountsScope='processed_prefix'" in source
    assert "$candidateTreeStatus='unavailable'" in source
    assert "$candidateTreeCountsScope='none'" in source
    assert "'candidate_tree_time_bound'" in source and "'candidate_tree_node_bound'" in source
    assert '$candidateNodes + $candidateQueue.Count + 2' in source
    assert 'catch {' in source[source.index('$candidateQueue='):source.index("$failureStage='candidate_class_read'", source.index('$candidateQueue='))]
    assert "StartsWith('ApexCopierv10.7.3',[StringComparison]::Ordinal)" in source
    assert "StartsWith('Apex Copier v10.7.3',[StringComparison]::Ordinal)" in source
    assert "StartsWith(' - ',[StringComparison]::Ordinal)" in source
    assert "StartsWith(' (',[StringComparison]::Ordinal)" in source
    assert source.index("StartsWith(' - '") < source.index("StartsWith(' '")
    assert source.index("StartsWith(' ('") < source.index("StartsWith(' '")
    assert 'title_suffix=' not in source and 'title_token=' not in source
    assert 'tree_probe_status=$candidateTreeStatus' in source
    assert 'candidateRawTitle' not in source[source.index('$result=[ordered]@{'):]
    metadata_block = source.split('$candidateMetadata=[ordered]@{', 1)[1].split('$candidateRecord=', 1)[0]
    for raw_field in ('native_title=$candidateRawTitle', 'native_class=$candidateRawNativeClass',
                      'uia_class=$candidateRawUiaClass', 'uia_name=$candidateRawUiaName',
                      'node_name=$nodeName', 'node_class=$nodeClass'):
        assert raw_field not in metadata_block
    assert 'uia_name=$candidateRawUiaName' not in metadata_block
    for required_field in ('native_title_length=', 'native_title_form=', 'native_title_boundary=',
                           'uia_name_title_form=', 'uia_name_title_boundary=', 'uia_name_length=',
                           'native_class_kind=', 'native_class_token=', 'uia_class_kind=',
                           'uia_class_token=', 'apex_copier_tab_count=',
                           'apex_copier_tab_with_owning_tab_item_count=',
                           'compact_title_text_match_count=', 'spaced_title_text_match_count='):
        assert required_field in metadata_block
    for required_field in ('tree_probe_status=', 'tree_failure=', 'tree_counts_scope='):
        assert required_field in metadata_block
    for forbidden in ('.Invoke()', 'InvokePattern', '.Select()', '.SetFocus()', 'SetValue(',
                      'Toggle()', 'Scroll(', 'SendKeys', 'SetCursorPos', 'mouse_event'):
        assert forbidden not in source


def test_collector_cli_has_only_fixed_numeric_identity_arguments(monkeypatch, capsys):
    monkeypatch.setattr(collector, 'collect', lambda _:
                        (_ for _ in ()).throw(RuntimeError('private window text')))
    assert collector.main(['--process-id', '42', '--session-id', '3', '--start-ticks', IDENTITY[2],
                           '--window-handle', '123']) == 2
    assert 'private window text' not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        collector.main(['--command', 'dismiss'])


def test_candidate_cli_accepts_only_a_numeric_handle_and_passes_it_to_collector(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(collector, 'collect', lambda identity, **kwargs: (
        calls.append((identity, kwargs)) or {'verdict': 'recorded_candidate_window_metadata'}))
    assert collector.main(['--process-id', '42', '--session-id', '3', '--start-ticks', IDENTITY[2],
                           '--window-handle', '123', '--candidate-window-handle', str(WINDOW_CANDIDATE)]) == 0
    assert calls == [(IDENTITY, {'candidate_window_handle': WINDOW_CANDIDATE})]
    output = capsys.readouterr().out
    assert 'ApexCopierv10.7.3' not in output and '57083020' not in output
